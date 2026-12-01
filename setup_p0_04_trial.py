"""P0-04 §9: set up the single-task trial for project 4 (bindings only).

- Sets projects.trial_task_id to the bindings task.
- Activates project 4 (resume).
- Records a trial_setup event.
Run from ~/workspace/local_runner. Project 5 stays paused.
"""
import mcp_server
from mcp_server import transaction

TRIAL_TASK = "ce060b2b9380470f99b63f3234f8ab8f-0"

with transaction() as db:
    row = db.execute(
        "SELECT id,status,trial_task_id FROM projects WHERE id=4").fetchone()
    print("project 4 before:", dict(row))
    task = db.execute(
        "SELECT id,status,tier FROM tasks WHERE id=?", (TRIAL_TASK,)).fetchone()
    print("trial task:", dict(task))
    assert task is not None and task["status"] == "pending", "trial task must be pending"
    # Only the bindings task is claimable in project 4; confirm no other
    # claimable task exists (the gate would refuse to run otherwise).
    claimable = db.execute("""SELECT id FROM tasks t WHERE t.project_id=4 AND t.status='pending'
      AND NOT EXISTS (SELECT 1 FROM task_deps d JOIN tasks dt ON dt.id=d.depends_on_task_id
                      WHERE d.task_id=t.id AND dt.status<>'done')""").fetchall()
    print("claimable tasks:", [r["id"] for r in claimable])
    assert [r["id"] for r in claimable] == [TRIAL_TASK], "only the bindings task may be claimable"
    db.execute("UPDATE projects SET trial_task_id=? WHERE id=4", (TRIAL_TASK,))
    ok, msg = mcp_server.activate_project(db, 4, "p0-04-trial-setup")
    print("activate project 4:", ok, msg)
    assert ok, f"activation failed: {msg}"
    db.execute("INSERT INTO events(project_id,task_id,stage,summary) VALUES(?,?,?,?)",
               (4, TRIAL_TASK, "trial_setup",
                "P0-04 §9 single-task trial: only bindings task "
                f"{TRIAL_TASK} may run; project pauses when it finishes; "
                "no Astra, no planning, project 5 stays paused"))
    print("project 4 after:", dict(db.execute(
        "SELECT id,status,trial_task_id FROM projects WHERE id=4").fetchone()))
    print("project 5:", dict(db.execute(
        "SELECT id,status FROM projects WHERE id=5").fetchone()))
print("trial setup done")
