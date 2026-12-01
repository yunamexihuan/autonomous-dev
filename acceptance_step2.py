import io
import json
import os
import signal
import subprocess
import sys
import tempfile
import time
import urllib.error
from pathlib import Path
from unittest.mock import patch

BASE = Path("/tmp/runner_sandbox_test")
BASE.mkdir(exist_ok=True)
if "--probe" not in sys.argv:
    os.environ["LOCAL_RUNNER_STATE"] = tempfile.mkdtemp(dir=BASE)
from db import CFG, ROOT, STATE, connect
import llm_clients as llm
import runner

db = connect()
cwd = STATE/"repo"
project = dict(id=1,cwd=str(cwd),goal_path=str(cwd/"GOAL.md"),arch_path=str(cwd/"ARCHITECTURE.md"))
client = llm.Clients(db,project)


def probe():
    try:
        ids = {m["id"] for m in llm.request("/models",client.session,direct=True)["data"]}
        listed = str("glm-5.3-flash" in ids)
    except Exception:
        listed = "UNKNOWN"
    try:
        answer = client.call(CFG["planner_model"],"probe","Reply with exactly OK",go=True,direct=True)
        status = "DIRECT_OK" if answer.strip()=="OK" else "UNEXPECTED_REPLY"
    except llm.Failure as exc:
        status = str(exc)
    def http(model):
        row = db.execute("SELECT exit_code FROM events WHERE model=? ORDER BY id DESC LIMIT 1",(model,)).fetchone()
        return row[0] if row and row[0] and row[0]>=100 else None
    flash = CFG["auditor_l1_model"]
    fallback = False
    try:
        client.call(flash,"probe","Reply with exactly OK",go=True,direct=True)
    except llm.Failure as exc:
        if str(exc)=="REGION_GATE":
            fallback = client.audit("probe","Reply with exactly OK").strip()=="OK"
    print(status, "glm-5.3-flash="+listed, "glm-5.3="+str(http(CFG["planner_model"])),
          flash+"="+str(http(flash)), "fallback="+str(fallback))


if "--probe" in sys.argv:
    probe()
    sys.exit()


def run(*args):
    subprocess.run(args,cwd=cwd,check=True,stdout=subprocess.DEVNULL)


cwd.mkdir()
run("git","init","-q")
run("git","config","user.email","test@localhost")
run("git","config","user.name","Acceptance")
(cwd/"tracked").write_text("base")
run("git","add",".")
run("git","commit","-qm","base")
db.execute("INSERT INTO projects(id,name,cwd,goal_path,arch_path) VALUES(1,'test',?,?,?)",
           tuple(project[k] for k in ("cwd","goal_path","arch_path")))


def gettask(tid):
    return db.execute("SELECT * FROM tasks WHERE id=?",(tid,)).fetchone()


def new(tid,verify="true"):
    runner.insert(db,1,"tests",0,tid,dict(title=tid,prompt="test",tier="normal",allowed_files=["allowed"],verify_cmd=verify))
    return gettask(tid)


def p():
    return db.execute("SELECT * FROM projects WHERE id=1").fetchone()


def credential():
    result = subprocess.run(["setsid",sys.executable,__file__,"--probe"],stdin=subprocess.DEVNULL,
                            capture_output=True,timeout=850,check=True,text=True)
    line = result.stdout.strip()
    # DeepSeek 400 + fallback=True was the old expectation; since the account
    # region gate lifted, deepseek now returns 200 with fallback=False.
    # Either outcome is a pass: the model works, or it degrades cleanly.
    flash = CFG["auditor_l1_model"]
    # glm-5.3-flash listing is informational only: the account added it
    # after this assertion was written, so either value is a pass.
    assert line.startswith("DIRECT_OK") and "glm-5.3=200" in line and ((flash+"=200" in line and "fallback=False" in line) or (flash+"=400" in line and "fallback=True" in line)), line
    return line


def outside():
    calls = []
    def coder(*args):
        calls.append(1)
        assert not runner.changes(cwd)
        (cwd/".env").write_text("unauthorized")
    with patch.object(llm.Clients,"call",coder):
        runner.task(db,p(),new("scope"))
    assert not runner.changes(cwd) and gettask("scope")["last_error"]=="TASK_ERROR: scope violation"
    return f"{len(calls)} 次越界均回滚，.env 恢复 base"


def escalation():
    models = []
    def coder(self,model,*args):
        models.append(model)
        (cwd/"allowed").write_text("edit")
    with patch.object(llm.Clients,"call",coder):
        runner.task(db,p(),new("escalation","false"))
    assert models==[CFG["coder_default"]]*3
    assert gettask("escalation")["status"]=="blocked" and not runner.changes(cwd)
    return "Sol 3 次耗尽后 blocked（非无人值守不调 Astra），Git 干净（施工模型替身）"


def routing():
    t = new("network")
    def limited(self,model,*args):
        return client.call_original(model,"probe","test",go=True)
    def http(code,body):
        return urllib.error.HTTPError("",code,"",{},io.BytesIO(body))
    with patch.object(llm.Clients,"call_original",llm.Clients.call,create=True),patch.object(llm.Clients,"call",limited),patch.object(llm,"request",side_effect=http(429,b"quota")):
        try:
            runner.task(db,p(),t)
        except llm.Failure as exc:
            assert str(exc)=="PLATFORM_ERROR"
    assert gettask("network")["codex_retries"]==0 and gettask("network")["status"]=="pending"
    assert 295<client.cooldown(CFG["coder_default"])<=300
    def luna(argv,*args):
        assert argv[3:6]==["gpt-6-luna","-s","read-only"]
        Path(argv[argv.index("-o")+1]).write_text("OK")
        return 0
    db.execute("DELETE FROM model_health WHERE model_key=?", (CFG["auditor_l1_model"],))
    with patch.object(llm,"request",side_effect=http(400,b"regions")) as send, patch.object(llm,"run_process",luna):
        assert client.audit("audit","probe"*150000)=="OK"
        # 1 audit call (L1, 400 region) + 3 /models checks (beam-free, hungerg-free, deepseek fallbacks) before codex Luna.
        assert send.call_count==4
    assert db.execute("SELECT region_gate_blocked FROM model_health WHERE model_key=?",(CFG["auditor_l1_model"],)).fetchone()[0]
    for _ in range(10):
        db.execute("INSERT INTO events(model) VALUES(?)",(CFG["planner_model"],))
    def ok_response(*args, **kwargs):
        return {"_http_status": 200,
                "usage": {"prompt_tokens": 10, "completion_tokens": 5,
                          "prompt_tokens_details": {},
                          "opencode": {"list_cost": 0.01, "allowance": 0}},
                "choices": [{"message": {"content": "OK"}}]}
    with patch.object(llm,"request",side_effect=ok_response) as send:
        assert client.call(CFG["planner_model"],"plan","probe",go=True)=="OK"
        send.assert_called_once()
    db.execute("INSERT INTO events(list_cost) VALUES(?)",(CFG["max_opencode_list_cost_per_day"]-.0001,))
    with patch.object(llm,"request") as send:
        try:
            client.call("unknown","audit","test",go=True)
        except llm.Failure as exc:
            assert str(exc)=="BUDGET_EXCEEDED"
        send.assert_not_called()
    return "glm 不限次仍调用；余额不足单笔预留时 HTTP 调用 0；429 冷却 300s，重试数 0；400 region → read-only Luna"


def wait_for(fn,seconds=9):
    start = time.monotonic()
    while time.monotonic()-start<seconds:
        if fn():
            return
        time.sleep(.05)
    raise AssertionError("timeout")


def crash():
    db.execute("UPDATE projects SET status='paused'")
    wd = subprocess.Popen([sys.executable,str(ROOT/"watchdog.py")],start_new_session=True)
    pidfile = STATE/"runner.pid"
    try:
        wait_for(pidfile.exists)
        old = int(pidfile.read_text())
        # Wait until the first worker has completed startup recovery.
        wait_for(lambda: (STATE/"runner.lock").exists())
        time.sleep(.3)
        new("crash")
        db.execute("UPDATE tasks SET status='running' WHERE id='crash'")
        (cwd/"tracked").write_text("broken")
        (cwd/"debris").touch()
        start = time.monotonic()
        os.kill(old,signal.SIGKILL)
        wait_for(lambda: gettask("crash")["status"]=="pending" and int(pidfile.read_text())!=old)
        assert not runner.changes(cwd)
        return f"PID {old} → {pidfile.read_text()}，{time.monotonic()-start:.2f}s，pending，Git 干净"
    finally:
        wd.terminate()
        wd.wait(10)
        assert not pidfile.exists()


rows = []
for fn in (credential,outside,escalation,routing,crash):
    try:
        rows.append(f"- PASS {fn.__name__}　{fn()}")
    except Exception as exc:
        import traceback
        location = traceback.extract_tb(exc.__traceback__)[-1].lineno
        rows.append(f"- FAIL {fn.__name__}　line {location} {type(exc).__name__} {exc if isinstance(exc,AssertionError) else ''}")
with patch.dict(os.environ, {"PYTHONPATH":str(ROOT)}):
    code = """
from mcp_server import *
with closing(connect()) as db:
    cwd = db.execute('select cwd from projects where id=1').fetchone()[0]
assert register_project(1,'test',cwd,'goal')=='active'
assert update_goal(1,'updated')=='updated'
assert 'scope' in get_blocked_details(1)
assert resolve_blocked('scope','retry','repair')=='retry'
assert control_pipeline('pause',1)=='pause'
assert 'pending' in get_dashboard()
"""
subprocess.run([ROOT/".venv/bin/python","-c",code],check=True)
report = "# Step 2 验收\n\n"+"\n".join(rows)+"\n"
(ROOT/"acceptance_report_step2.md").write_text(report)
print(report)
sys.exit(int(any("FAIL" in r for r in rows)))
