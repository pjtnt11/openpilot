#!/usr/bin/env python3
"""Unprivileged AGNOS sidecar supervisor; owns only its collector child."""
import fcntl, json, os, pathlib, signal, subprocess, sys, time

def main():
    root=pathlib.Path('/data/pjos-car')
    os.umask(0o077)
    lock=open(root/'supervisor.lock','a')
    try: fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
    except BlockingIOError: return
    stopping=False; child=None; restarts=0
    def stop(*_):
        nonlocal stopping
        stopping=True
        if child and child.poll() is None: child.terminate()
    signal.signal(signal.SIGTERM,stop);signal.signal(signal.SIGINT,stop)
    def status(**values):
        tmp=root/'supervisor-status.tmp'
        tmp.write_text(json.dumps({'supervisor_pid':os.getpid(),'updated_at':time.time(),'restarts':restarts,**values}))
        os.replace(tmp,root/'supervisor-status.json')
    from openpilot.common.hardware import HARDWARE
    command=[sys.executable,str(pathlib.Path(__file__).with_name('run.py')),'--token-file',str(root/'device.token'),'--state-dir',str(root),'--update-device',HARDWARE.get_serial()]
    while not stopping:
        environment=dict(os.environ, PYTHONPATH='/data/openpilot', PYTHONDONTWRITEBYTECODE='1')
        child=subprocess.Popen(command,cwd='/data/openpilot',env=environment,stdin=subprocess.DEVNULL,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,start_new_session=True)
        status(state='running',collector_pid=child.pid)
        code=child.wait();status(state='stopped' if stopping else 'retrying',exit_code=code)
        if stopping: break
        restarts+=1
        until=time.monotonic()+30
        while not stopping and time.monotonic()<until: time.sleep(0.5)

if __name__=='__main__':main()
