CREATE INDEX idx_events_project_stage ON events(project_id, stage, id)
CREATE UNIQUE INDEX one_active_project ON projects(status) WHERE status='active'
CREATE TABLE events(id INTEGER PRIMARY KEY,ts TEXT DEFAULT CURRENT_TIMESTAMP,
      project_id INTEGER,task_id TEXT,stage TEXT,model TEXT,exit_code INTEGER,duration_sec REAL,
      prompt_tokens INTEGER,completion_tokens INTEGER,cached_tokens INTEGER,list_cost REAL,allowance REAL,summary TEXT, reserved_cost REAL)
CREATE TABLE model_health(model_key TEXT PRIMARY KEY,cooldown_until REAL,
      consecutive_429 INTEGER,region_gate_blocked INTEGER,last_error TEXT,updated_at TEXT DEFAULT CURRENT_TIMESTAMP)
CREATE TABLE progress_watch(
                  project_id INTEGER PRIMARY KEY REFERENCES projects(id),
                  cost_baseline REAL DEFAULT 0,settled_baseline REAL DEFAULT 0,
                  done_baseline INTEGER DEFAULT 0,day TEXT,
                  updated_at TEXT DEFAULT CURRENT_TIMESTAMP, productive_baseline INTEGER DEFAULT 0)
CREATE TABLE project_ops(
                  project_id INTEGER PRIMARY KEY REFERENCES projects(id),
                  op_kind TEXT, pid INTEGER, started_at TEXT)
CREATE TABLE projects(
      id INTEGER PRIMARY KEY,name TEXT,cwd TEXT UNIQUE,goal_path TEXT,arch_path TEXT,
      status TEXT DEFAULT 'active',consecutive_blocked INTEGER DEFAULT 0,
      tasks_since_audit INTEGER DEFAULT 0,plan_rounds_today INTEGER DEFAULT 0,
      last_plan_date TEXT,last_audited_sha TEXT,updated_at TEXT DEFAULT CURRENT_TIMESTAMP, plan_attempts_today INTEGER DEFAULT 0, plan_attempt_date TEXT, plan_productive_today INTEGER DEFAULT 0, plan_no_output_streak INTEGER DEFAULT 0, plan_transport_failures_today INTEGER DEFAULT 0, blocked_total INTEGER DEFAULT 0, status_reason TEXT, fuse_reason TEXT, last_done_event_id INTEGER DEFAULT 0, last_arch_sha TEXT, fuse_pending INTEGER DEFAULT 0, trial_task_id TEXT, autonomous_mode INTEGER DEFAULT 0, phase TEXT, exploration_mode INTEGER DEFAULT 0, explore_not_before REAL DEFAULT 0, delivered_version TEXT, deferred_ideas_json TEXT DEFAULT '[]', explore_head TEXT, plan_refunds_today INTEGER DEFAULT 0, plan_refund_date TEXT)
CREATE TABLE task_deps(
                  task_id TEXT NOT NULL REFERENCES tasks(id),
                  depends_on_task_id TEXT NOT NULL REFERENCES tasks(id),
                  PRIMARY KEY(task_id, depends_on_task_id))
CREATE TABLE task_replacements(
                  old_task_id TEXT NOT NULL REFERENCES tasks(id),
                  new_task_id TEXT NOT NULL REFERENCES tasks(id),
                  PRIMARY KEY(old_task_id, new_task_id))
CREATE TABLE tasks(
      id TEXT PRIMARY KEY,project_id INTEGER REFERENCES projects(id),batch_id TEXT,seq INTEGER,
      title TEXT,tier TEXT,prompt TEXT,allowed_files_json TEXT,verify_cmd TEXT,
      status TEXT DEFAULT 'pending',codex_retries INTEGER DEFAULT 0,astra_used INTEGER DEFAULT 0,
      audit_rejects INTEGER DEFAULT 0,last_error TEXT,commit_sha TEXT,
      created_at TEXT DEFAULT CURRENT_TIMESTAMP,updated_at TEXT DEFAULT CURRENT_TIMESTAMP, resolve_retries INTEGER DEFAULT 0, dispatch_failures INTEGER DEFAULT 0, last_evidence TEXT, replan_requested INTEGER DEFAULT 0, env_requires_json TEXT, base_sha TEXT, last_verdict_json TEXT, review_count INTEGER DEFAULT 0, ci_run_id TEXT, ci_status TEXT, origin TEXT DEFAULT 'plan')
