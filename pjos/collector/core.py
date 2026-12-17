"""Bounded local state. No CAN, control publishers, shell, GPS, or arbitrary Params."""
import json, math, sqlite3, time, uuid
from schema import MAX_BODY, SERVICES, fields

class DurableState:
    def __init__(self,path):
        self.db=sqlite3.connect(path,check_same_thread=False)
        self.db.executescript('''PRAGMA journal_mode=WAL; PRAGMA synchronous=FULL;
        CREATE TABLE IF NOT EXISTS state(key TEXT PRIMARY KEY,value TEXT);
        CREATE TABLE IF NOT EXISTS outbox(id TEXT PRIMARY KEY,at REAL,body TEXT,attempts INTEGER DEFAULT 0,next_at REAL DEFAULT 0);
        ''')
    def get(self,key,default=None):
        r=self.db.execute('SELECT value FROM state WHERE key=?',(key,)).fetchone(); return json.loads(r[0]) if r else default
    def set(self,key,value):
        with self.db: self.db.execute('INSERT OR REPLACE INTO state VALUES(?,?)',(key,json.dumps(value)))
    def depth(self): return self.db.execute('SELECT COUNT(*) FROM outbox').fetchone()[0]
    def enqueue(self,payload):
        body=json.dumps(payload,allow_nan=False)
        if len(body.encode())>MAX_BODY: raise ValueError('Snapshot exceeds bound')
        with self.db:
            removed=self.db.execute('DELETE FROM outbox WHERE at<?',(time.time()-14*86400,)).rowcount
            if self.depth()>=256:
                # Prefer losing an old health snapshot to a completed trip.
                old=self.db.execute("SELECT id FROM outbox ORDER BY (json_extract(body,'$.trip.complete')=1) ASC,at LIMIT 1").fetchone()
                self.db.execute('DELETE FROM outbox WHERE id=?',(old[0],)); removed+=1
            if removed: self.db.execute('INSERT OR REPLACE INTO state VALUES(?,?)',('dropped',json.dumps(self.get('dropped',0)+removed)))
            self.db.execute('INSERT OR IGNORE INTO outbox(id,at,body) VALUES(?,?,?)',(payload['id'],payload['captured_at'],body))
            if payload.get('trip',{}).get('complete'):
                self.db.execute('INSERT OR REPLACE INTO state VALUES(?,?)',('active_trip','null'))
        return payload['id']
    def pending(self,now):
        row=self.db.execute('SELECT id,body,attempts FROM outbox WHERE next_at<=? ORDER BY at LIMIT 1',(now,)).fetchone()
        return row
    def delivered(self,ident):
        with self.db: self.db.execute('DELETE FROM outbox WHERE id=?',(ident,))
    def failed(self,ident,attempts,now):
        with self.db: self.db.execute('UPDATE outbox SET attempts=attempts+1,next_at=? WHERE id=?',(now+min(3600,5*2**min(attempts,10)),ident))

class Integrator:
    def __init__(self): self.trip=None; self.previous=None
    def step(self,started,speed,mono,wall):
        completed=None
        if started and self.trip is None:
            self.trip={'id':str(uuid.uuid4()),'started_at':wall,'ended_at':wall,'distance_m':0.0,
                       'observed_seconds':0.0,'elapsed_seconds':0.0,'gaps':0,'complete':False}
            self.previous=None
        if self.trip is not None:
            t=self.trip; t['ended_at']=max(t['started_at'],wall)
            if self.previous is not None:
                oldmono,oldspeed=self.previous; dt=mono-oldmono
                if dt>0:
                    t['elapsed_seconds']+=dt
                    if started and 0<dt<=2 and valid_speed(speed) and valid_speed(oldspeed):
                        t['distance_m']+=(speed+oldspeed)/2*dt; t['observed_seconds']+=dt
                    else: t['gaps']+=1
            if not started:
                t['complete']=True; completed=t; self.trip=None; self.previous=None
            else: self.previous=(mono,speed)
        return completed

def valid_speed(x): return type(x) in (float,int) and math.isfinite(x) and 0<=x<=100

def project(service,message):
    """Project known scalar fields; never call to_dict on a full message."""
    out={}
    if service=='pandaStates':
        items=list(message)[:4]
        if not items: return {}
        # Summarize all pandas, keeping any fault/heartbeat loss.
        out={'faults':sorted({str(f) for p in items for f in p.faults})[:32],
             'heartbeatLost':any(p.heartbeatLost for p in items),
             'ignitionLine':any(p.ignitionLine for p in items),'ignitionCan':any(p.ignitionCan for p in items)}
    elif service=='onroadEvents': out={'names':[str(e.name) for e in list(message)[:32]]}
    else:
        for key,kind in SERVICES[service].items():
            # Toyota never assigns fuelGauge; its default zero is not empty fuel.
            # Retain wire compatibility for older snapshots, stop producing it.
            if service=='carState' and key=='fuelGauge': continue
            try:
                value=getattr(message,key)
                if kind is str: value=str(value)
                elif kind is bool: value=bool(value)
                elif kind is list: value=[str(v) for v in value][:32]
                else: value=float(value)
                fields(service,{key:value}); out[key]=value
            except (AttributeError,ValueError,TypeError): continue
    return fields(service,out)

def project_location(service,message,now=None):
    """One recent accurate fix; no altitude, course, speed, satellites or route."""
    from schema import location
    now=time.time() if now is None else now
    if not message.hasFix: return None
    fix={'latitude':float(message.latitude),'longitude':float(message.longitude),
         'accuracy_m':float(message.horizontalAccuracy),'captured_at':message.unixTimestampMillis/1000,
         'source':service}
    if not now-60 <= fix['captured_at'] <= now+300: return None
    try: return location(fix,now)
    except ValueError: return None
