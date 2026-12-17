#!/usr/bin/env python3
"""Run with the installed openpilot Python environment; imports only read APIs."""
import argparse, itertools, json, os, pathlib, signal, sys, threading, time, urllib.error, urllib.request, uuid
sys.path.insert(0,str(pathlib.Path(__file__).resolve().parents[1]))
from schema import BROADCAST_SERVICES, PARAMS, GPS_SERVICES, job as validate_job, snapshot as validate_snapshot
from collector.core import DurableState, Integrator, project, project_location

class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self,*args): return None

class Transport:
    def __init__(self,token):
        self.token=token; self.opener=urllib.request.build_opener(NoRedirect())
    def post(self,path,data):
        # Fixed host and route prefix; no configuration for arbitrary remote hosts.
        req=urllib.request.Request('https://api.pjtnt11.com/v1/car/'+path,
            data=json.dumps(data,allow_nan=False).encode(),method='POST',
            headers={'Authorization':'Bearer '+self.token,'Content-Type':'application/json'})
        with self.opener.open(req,timeout=10) as response:
            body=response.read(65537)
            if len(body)>65536: raise ValueError('Response too large')
            return json.loads(body)

class Collector:
    def __init__(self,state_path,transport,*,accept_update=None,software=None):
        self.state=DurableState(state_path); self.transport=transport; self.integrator=Integrator()
        self.accept_update=accept_update; self.software=software
        self.samples={}; self.location=None; self.location_due=False; self.lock=threading.Lock(); self.stop=threading.Event()
        self.decoder_ready=0; self.decoder_errors=0
        interrupted=self.state.get('active_trip')
        if interrupted:
            interrupted['complete']=True; interrupted['gaps']+=1
            self.state.set('interrupted',self.state.get('interrupted',0)+1)
            # Keep expired recovery data locally; the server rejects trips older than 14 days.
            if interrupted['ended_at'] <= time.time() - 14 * 86400 + 1:
                self.state.set('expired_recovery_trip', interrupted)
            else:
                self.snapshot('recovery',interrupted)
            self.state.set('active_trip',None)
    def snapshot(self,trigger,trip=None):
        # Caller holds lock whenever a worker is running.
        result={'schema_version':1,'id':str(uuid.uuid4()),'captured_at':time.time(),'trigger':trigger,
                'diagnostics':dict(self.samples),'collector':{'version':1,'dropped_snapshots':self.state.get('dropped',0),
                 'outbox_depth':self.state.depth(),'interrupted_trips':self.state.get('interrupted',0),
                 'passive_decoder_ready':self.decoder_ready,'passive_decoder_errors':self.decoder_errors}}
        if trip is not None: result['trip']=dict(trip)
        validate_snapshot(result)
        self.state.enqueue(result); self.location_due=True; return result['id']
    def job(self,j):
        # Recheck every server-supplied command against the local deny-by-default contract.
        validate_job({'type':j['type'],'params':j['params'],'idempotency_key':j['id']})
        result={'lease_token':j['lease_token'],'ok':True}
        with self.lock:
            if j['type']=='snapshot':
                ident=self.snapshot('job',self.integrator.trip); result['data']={'snapshot_id':ident}
                row=self.state.db.execute('SELECT body FROM outbox WHERE id=?',(ident,)).fetchone(); payload=json.loads(row[0])
            elif j['type']=='ping': result['data']={'at':time.time()}
            elif j['type']=='get_message':
                sample=self.samples.get(j['params']['service'])
                if not sample or time.time()-sample['observed_at']>10: result.update(ok=False,error='unavailable')
                else: result['data']=sample
            else:
                from openpilot.common.params import Params
                params=Params(); values={}
                for key in j['params']['keys']:
                    if key not in PARAMS: raise ValueError('Unallowlisted param')
                    value=params.get(key)
                    if value:
                        values[key]=value.decode() if isinstance(value,bytes) else str(value)
                result['data']=values
        if j['type']=='snapshot':
            self.transport.post('ingest',payload)
            with self.lock: self.state.delivered(ident)
        self.transport.post('jobs/'+j['id']+'/result',result)
    def run(self,state_path):
        from openpilot.cereal import messaging
        sm=messaging.SubMaster(list(BROADCAST_SERVICES)+list(GPS_SERVICES),poll='carState')
        reader=None; can=None
        try:
            from collector.toyota import installed_reader
            reader=installed_reader()
            if reader:
                can=messaging.sub_sock('can',conflate=False); self.decoder_ready=1
        except Exception: self.decoder_errors+=1
        worker=threading.Thread(target=self.network_loop,daemon=True); worker.start()
        started_mono=time.monotonic()
        checkpoint=0; last_daily=self.state.get('last_daily',0)
        while not self.stop.is_set():
            cycle=time.monotonic()
            sm.update(200); now=time.time(); mono=time.monotonic()
            with self.lock:
                for service in BROADCAST_SERVICES:
                    if sm.updated[service] and sm.valid[service]:
                        self.samples[service]={'observed_at':now,'values':project(service,sm[service])}
                if reader:
                    # Drain within fixed count/time bounds; never subscribe to sendcan.
                    until=time.monotonic()+0.025
                    for _ in range(128):
                        if time.monotonic()>=until: break
                        event=messaging.recv_one_or_none(can)
                        if event is None: break
                        if not event.valid: continue
                        try:
                            frames=[(c.address,bytes(c.dat),c.src) for c in itertools.islice(event.can,256)]
                            self.samples.update(reader.update(event.logMonoTime,frames,time.monotonic(),time.time()))
                        except Exception: self.decoder_errors=min(100000000,self.decoder_errors+1)
                for service in GPS_SERVICES:
                    if sm.updated[service] and sm.valid[service]:
                        fix=project_location(service,sm[service],now)
                        if fix and (not self.location or fix['captured_at']>=self.location['captured_at']): self.location=fix
                device=self.samples.get('deviceState'); car=self.samples.get('carState')
                fresh=device and now-device['observed_at']<=3
                if fresh:
                    speed=car['values'].get('vEgo') if car and now-car['observed_at']<=0.5 else None
                    completed=self.integrator.step(device['values'].get('started',False),speed,mono,now)
                    if completed: self.snapshot('ignition_off',completed); self.state.set('active_trip',None)
                elif self.integrator.trip:
                    # Keep time coverage honest without inventing a falling ignition edge.
                    self.integrator.step(True,None,mono,now)
                if now-checkpoint>=5:
                    self.state.set('active_trip',self.integrator.trip); checkpoint=now
                if now-last_daily>=86400 and (fresh or mono-started_mono>=30):
                    self.snapshot('daily',self.integrator.trip); last_daily=now; self.state.set('last_daily',now)
            self.stop.wait(max(0,0.2-(time.monotonic()-cycle)))
        worker.join(timeout=12)
    def check_in(self):
        body={'include_update': True} if self.accept_update else {}
        if self.accept_update and self.software:
            try:
                report=self.software()
                if report: body['software']=report
            except Exception:
                # Startup may precede the manager's Git params. Still lease jobs.
                pass
        try:
            result=self.transport.post('jobs/lease',body)
        except urllib.error.HTTPError as error:
            # Older car servers reject the extra field before leasing a job.
            if error.code!=400 or 'software' not in body: raise
            error.close()
            result=self.transport.post('jobs/lease',{'include_update':True})
        if self.accept_update and result.get('pending_update') is not None:
            try:
                self.accept_update(result['pending_update'])
            except Exception:
                # Bad/stale envelopes must not stop diagnostic check-ins.
                pass
        job=result.get('job')
        if job and job['expires_at']>time.time() and job['lease_until']>time.time():
            self.job(job)

    def network_loop(self):
        next_poll=0; next_location=0; location_retry_after=0
        while not self.stop.is_set():
            now=time.time()
            with self.lock: row=self.state.pending(now)
            if row:
                ident,body,attempts=row
                try:
                    self.transport.post('ingest',json.loads(body))
                    with self.lock: self.state.delivered(ident)
                except Exception:
                    with self.lock: self.state.failed(ident,attempts,now)
            with self.lock:
                fix=dict(self.location) if self.location and now-self.location['captured_at']<=60 else None
                due=self.location_due or now>=next_location
            if fix and due and now>=location_retry_after:
                try:
                    self.transport.post('location',fix)
                    with self.lock: self.location_due=False
                    next_location=now+900; location_retry_after=now+30
                except Exception: location_retry_after=now+60
            if now>=next_poll:
                next_poll=now+30
                try: self.check_in()
                except Exception: pass
            self.stop.wait(2)

if __name__=='__main__':
    parser=argparse.ArgumentParser(); parser.add_argument('--token-file',required=True); parser.add_argument('--state-dir',default='/data/pjos-car')
    parser.add_argument('--update-device',help='Opt in this privately provisioned Comma to parked staging')
    args=parser.parse_args(); token_path=pathlib.Path(args.token_file)
    if token_path.stat().st_mode & 0o077: raise SystemExit('Token file must be mode 0600')
    token=token_path.read_text().strip()
    if not 32<=len(token)<=128: raise SystemExit('Invalid token')
    root=pathlib.Path(args.state_dir); root.mkdir(mode=0o700,parents=True,exist_ok=True)
    transport=Transport(token)
    updates=None
    if args.update_device:
        from update_queue.shared_device import SharedDevice
        from update_queue.worker import offroad
        # Local rollout switch: check-in and status are observable before permitting staging.
        enabled = pathlib.Path('/data/pjos-update/staging-enabled')
        updates=SharedDevice(transport,args.update_device,token,
            offroad=lambda: enabled.is_file() and offroad())
    collector=Collector(str(root/'collector.sqlite3'),transport,accept_update=updates.receive if updates else None,
                        software=updates.software if updates else None)
    signal.signal(signal.SIGTERM,lambda *_:collector.stop.set()); signal.signal(signal.SIGINT,lambda *_:collector.stop.set())
    os.nice(10)
    collector.run(str(root/'collector.sqlite3'))
