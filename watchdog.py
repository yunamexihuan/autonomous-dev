import fcntl
import os
import signal
import subprocess
import sys
import time

from db import ROOT, STATE
from llm_clients import reap_group


def resident(name):
    # Locks remain observable across PID namespaces.
    try:
        with (STATE/(name+".lock")).open("r") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_SH | fcntl.LOCK_NB)
            except BlockingIOError:
                return int((STATE/(name+".pid")).read_text())
    except (OSError, ValueError):
        pass


def alive():
    try:
        pid = int((STATE/"watchdog.pid").read_text())
        with open(f"/proc/{pid}/cmdline","rb") as f:
            return pid if os.fsencode(ROOT/"watchdog.py") in f.read().split(b"\0") else None
    except (OSError, ValueError):
        return None


def supervise():
    STATE.mkdir(parents=True,exist_ok=True)
    lock = (STATE/"watchdog.lock").open("a")
    try:
        fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
    except BlockingIOError:
        return
    stopping = False
    def stop(*_):
        nonlocal stopping
        stopping = True
    signal.signal(signal.SIGTERM,stop)
    logs = STATE/"logs"
    logs.mkdir(exist_ok=True)
    pidfile = STATE/"watchdog.pid"
    runnerpid = STATE/"runner.pid"
    pidfile.write_text(str(os.getpid()))
    try:
        with (logs/"watchdog.log").open("a",buffering=1) as events:
            while not stopping:
                path = logs/"runner.log"
                with path.open("ab") as log:
                    proc = subprocess.Popen([sys.executable,str(ROOT/"runner.py")],stdout=log,stderr=log,
                                            start_new_session=True,stdin=subprocess.DEVNULL)
                    runnerpid.write_text(str(proc.pid))
                    print("started",proc.pid,file=events)
                    while proc.poll() is None and not stopping:
                        if path.stat().st_size>2_000_000:
                            # Keep the child's open descriptor valid.
                            path.with_suffix(".log.1").write_bytes(path.read_bytes()[-2_000_000:])
                            log.truncate(0)
                        time.sleep(.2)
                    if proc.poll() is None:
                        proc.terminate()
                    proc.wait()
                    reap_group()
                    print("exited",proc.returncode,file=events)
                if not stopping:
                    time.sleep(1)
    finally:
        runnerpid.unlink(missing_ok=True)
        pidfile.unlink(missing_ok=True)


if __name__=="__main__":
    mode = sys.argv[1:] or ["run"]
    if mode==["run"]:
        supervise()
    elif mode==["status"]:
        print(resident("watchdog") or "stopped")
    elif mode==["stop"]:
        pid = alive()
        if pid:
            os.kill(pid,signal.SIGTERM)
            for _ in range(50):
                if not alive():
                    break
                time.sleep(.1)
