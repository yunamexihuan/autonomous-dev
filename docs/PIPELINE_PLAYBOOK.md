# 本地 24/7 多模型自治研发流水线：架构蓝图与真实踩坑手册

- 日期：2026-11-29（北京时间，下同）
- 范围：`/home/hatch/workspace/local_runner/`（`runner.py` 293 行、`llm_clients.py` 266 行、`db.py` 69 行、`mcp_server.py` 127 行、`watchdog.py` 90 行、`config.json`）、`~/workspace/custom-connectors/custom.local-runner/`、`~/workspace/custom-connectors/custom.opencode-go/`、影子项目 `shadow-trial-01`（`state.db` 项目 id=3，`/tmp/shadow_trial_repo`）
- 视角：亲历执行者与系统维护者。结论只锚定文件名、函数名、报错原文或 `state.db` 数字；未实测的不写成已验证。
- 脱敏：全文不含任何 API Key、私有 Token、凭证原文。账户地址与接口只写通用结构。凭证只写“安全存储 surrogate / `~/.config/local_runner/secrets.env` 文件回退”两种通道名，不写值。
- 本次授权：一次性只读。写本文档是唯一写入动作，未改动任何业务代码，未改动流水线运行状态，未读完整大日志全文，未触碰 `secrets.env` 内容。
- 关键数据快照：`state.db` 共 projects 3 个、tasks 10 个、events 31 条；`model_health` 0 行（写档时无冷却）；影子项目终态 paused，tasks 9 done + 1 skipped（见模块 2 账本）。

## 阅读规则

1. 先跑 `env_probe.json` 再写代码（模块 3.1）。
2. 状态只认 `state.db`；`runner.log`、`verify.log`、`codex.log` 是辅助诊断，不是真源。
3. 主控不直接读业务源码、不直接调 Codex 干业务活、不读原始长日志；只调 MCP 6 个接口（模块 1）。
4. 任何“省了多少钱 / 多快”的说法，以模块 2 的 `events.list_cost`、`duration_sec` 为准；Codex 侧费用不在该表里，不能混算。

---

## 模块 1：核心设计哲学——为什么“靠 Prompt 管多 Agent”必然崩

### 1.1 对比：两种管法在本项目里的实际落点

| 维度 | Prompt 管法（`AGENTS.md` / `MEMORY.md` 写规则） | 本项目落地的硬管法 |
|---|---|---|
| 规则载体 | 自然语言，模型可自行解释、遗忘、让步 | `config.json` + `db.py` 建表 + `runner.py` 状态机，数字写死 |
| 任务边界 | Prompt 里写“只改这几个文件”，靠自觉 | `tasks.allowed_files_json` + `runner.task()` 的 `changes(cwd)` 比对，越界即 `rollback(cwd, base)`，`TASK_ERROR: scope violation` |
| 审计 | 事后口头检查 | L0 硬门禁（0 Token，`runner.py:71` 起）→ L1 按需审计（`runner.py:128` 起）→ L2 批次审计（`runner.py:172` 起），每步写 `events` |
| 预算 | “注意省钱” | `llm_clients.py:171` `Clients.call(go=True)` 先算上界预留 `bound`、先查当日 `list_cost`、超 `max_opencode_list_cost_per_day` 直接 `BUDGET_EXCEEDED`，不发 HTTP |
| 崩盘恢复 | 重开对话、重新交代 | `watchdog.py:supervise()` 拉起 `runner.py`；`runner.py:main()` 启动先把 `status='running'` 的任务回滚到 `HEAD` 并置回 `pending` |
| 可复核 | 靠聊天记录 | `state.db` 4 表（`projects` / `tasks` / `model_health` / `events`）+ `acceptance_step2.py` 5 项验收 |

结论不是“Prompt 无用”，而是分工：Prompt 只定目标与合同（`GOAL.md` 5 段，见 `pipeline-ops` Skill），执行、计数、回滚、熔断必须进代码与数据库。`AGENTS.md` 在本次收尾时已压到 13 行，规则越少、越硬，越不容易被模型绕过。

### 1.2 分层职责表与绝对禁区

| 层 | 文件 / 入口 | 干什么 | 绝对禁区 |
|---|---|---|---|
| 主控 Muse | `~/workspace/custom-skills/pipeline-ops/SKILL.md` | 把用户请求写成 5 段 `GOAL.md`，用户确认后调 `register_project` + `control_pipeline(ensure_alive)`，之后只用 `get_dashboard` / `get_blocked_details` / `resolve_blocked` / `update_goal` 跟踪 | 不读业务源码；不直接调 Codex 干业务活；不派多轮协调员子代理写代码；不读 `runner.log` 原文；不把原始长日志贴给用户 |
| MCP 闸门 | `mcp_server.py`（6 个工具）、`custom.local-runner/bin/client.py`（`ALLOWED_TOOLS` 仅 6 个） | 唯一入口。`register_project` / `get_dashboard` / `get_blocked_details` / `resolve_blocked`（仅 `retry` / `skip` / `replan`）/ `control_pipeline`（仅 `start` / `pause` / `resume` / `ensure_alive`）/ `update_goal`。每次 `client.py` 调用拉起一个新 Server 进程，会话结束即退出，不常驻 | 不执行业务逻辑；不绕过白名单加工具；不返回超过 500 字的原始日志（`get_dashboard`、`get_blocked_details` 末尾有 `[:500]` 截断）；`resolve_blocked` 不接受白名单外的动作 |
| 守护进程 | `watchdog.py:supervise()`、`start_daemon.sh`、`status_daemon.sh` | 只做一件事：`runner.py` 死了就拉起来（退出后 `time.sleep(1)` 再拉），`runner.log` 超 2,000,000 字节做滚动截断；`resident()` 用 `*.lock` + `flock` 判断存活 | 不做规划、不做施工、不做审计、不改 `state.db` 业务字段；不用 `systemd --user`（本机不可用，见模块 3.2） |
| SQLite 状态机 | `db.py:connect()`（WAL，`busy_timeout=5000`，`PRAGMA user_version` 1→2 迁移加 `events.reserved_cost`）、`runner.py:main()`（串行循环，空闲 `time.sleep(30)`） | 唯一真源。`projects.tasks_since_audit`、`plan_rounds_today`、`last_audited_sha`、`consecutive_blocked` 全在表里；`task()` / `plan()` 的关键更新包在 `BEGIN IMMEDIATE` 事务里 | 不用内存变量、不用 `tasks.json` 当状态（`db.py` 只在 `user_version=0` 时做一次性旧队列迁移）；不允许多个 `runner.py` 并行写库（`runner.lock` 的 `fcntl.flock(LOCK_EX|LOCK_NB)`） |
| 规划子框（冷启动） | `runner.py:plan()` / `_plan()`、`llm_clients.py:Clients.call(model=CFG["planner_model"], stage="L2", go=True)` | 一次调用同时做两件事：判方向（`ON_TRACK` / `REPAIR` / `ALL_DONE`）+ 吐 6–8 个新任务（`contract()` 校验键与路径）；`tasks_since_audit>=6` 或无待办任务时触发 | 不直接写业务文件；不跳过 `contract()`；`plan_rounds_today` 只在规划成功入队或 `ALL_DONE` 后才 +1（模块 3.3）；不把 L2 的 JSON 当自由文本解析（`structured()` 只认严格 schema，2 次纠错失败即 `INVALID_SCHEMA`） |
| 施工子框（冷启动） | `runner.py:task()`、`llm_clients.py:run_process([codex exec -m <model> -s workspace-write --skip-git-repo-check -o <tmp>], cwd, 600, "codex")` | 按 `allowed_files_json` 写代码，不提交（`Do not commit.`）；写完先过 L0（越界回滚 + `verify_cmd`，120 秒超时记 124），再按需过 L1，最后 `git commit -m "[<task_id>] <title>"` | 不改 `allowed_files` 之外的文件；不改 `HEAD`（改了即越界回滚）；`verify_cmd` 不得含 `contract()` 禁止的模式（`rm -rf`、起服务、`while true`、`sleep infinity`、后台 `&` 等，见 `llm_clients.py:129` 起） |
| 审计子框（冷启动） | `llm_clients.py:Clients.audit()`、L1（`runner.py:128` 起）、L2 批次审计 | L1 只审 diff，不施工；`verdict()` 只认 `{"verdict","cheating_detected","issues"}` 且 `verdict` 仅 `PASS` / `FAIL`；L1 拒一次可重修，拒两次走重型施工或 `blocked` | 审计不直接改代码；不把审计 Prompt 当施工 Prompt 用；L1 失败不得静默放行 |

### 1.3 三条硬边界（本次反复撞出来的）

- **Git 仓库根是边界**：`runner.repo()` 要求 `cwd` 必须是仓库根（`git rev-parse --show-toplevel` 比对），`mcp_server.register_project` 同样校验。非仓库目录直接拒。
- **干净工作区是前置条件**：`task()`、`_plan()` 入口都先查 `changes(cwd)`，脏工作区直接 `Failure("dirty project")`，不继续。
- **连续 3 个 `blocked` 切项目**：`runner.finish()` 里 `consecutive_blocked>=CFG["max_consecutive_blocked"]`（=3）时项目状态置 `blocked`，`main()` 循环不再碰它，等人工 `resolve_blocked`。

---

## 模块 2：低成本多模型编排与真实账本

### 2.1 最终落地的模型分工与升降级链

`config.json`（写档时实测值）：

| 角色 | 模型 | 调用点 | 备注 |
|---|---|---|---|
| L2 规划 | `glm-5.3` | `config.json: planner_model`；`runner.py:230` `route()` 经 `Clients.call(..., go=True)` | OpenCode Go，`max_glm53_calls_per_day=10`；`max_output_tokens=8192` |
| L1 审计 | `deepseek-v4.1-flash`，降级 `codex:gpt-6-luna` | `config.json: auditor_l1_model`、`auditor_l1_fallback_models=["codex:gpt-6-luna"]`；`llm_clients.py:256` `audit()` | `audit()` 先试 L1 模型，失败再试 fallback；`codex:` 前缀表示走 Codex，不走 Go |
| 施工（默认） | `gpt-6.2-sol`（Sol） | `config.json: coder_default`；`runner.py:71` 起 `task()` | Codex，`codex exec -m gpt-6.2-sol -s workspace-write`，600 秒超时 |
| 施工（重型） | `gpt-6.2-astra`（Astra） | `config.json: coder_heavy`；`task()` 里 Sol 自修 2 次仍失败后 `heavy=True`，再失败即 `blocked` | 同上，`-m gpt-6.2-astra` |
| 架构刷新 | `deepseek-v4.1-flash` → `gpt-6-luna`（经 `audit("architecture", ...)`） | `runner.py:172` 起 `_plan()`，仅当 `source_count>=10` 才调模型；<10 个源码文件走 `local_architecture()` 0 Token 本地扫描 | 本次影子试跑源码 <10，架构刷新本应走本地扫描；`events` 里 4 条 `architecture` 记录是修复前的旧路径残留（模块 3.2） |

升降级链（代码级，不是口号）：

- 施工：Sol → Sol 自修（`codex_retries<2`）→ Astra 1 次 → `blocked`（`runner.py:71` 起）。
- L1：deepseek → Luna（`llm_clients.py:256` 起；`audit()` 里对非首选模型先调 `/models` 核对在列表里才用）。
- L2：glm-5.3 → Astra（`runner.py:230` 起 `route()`；仅当 `BUDGET_EXCEEDED` 或 `cooldown(glm-5.3)>3600` 时才降级，否则直接抛错，不静默换模型）。
- 429 / 区域锁：`llm_clients.py:171` 起 `call()` 失败后写 `model_health`，冷却 `BACKOFF=(300, 900, 1800, 3600)` 秒递增；`cooldown()` 未到期直接 `Failure("PLATFORM_ERROR")`，不发请求。

### 2.2 4 条写死在代码里的省钱机制

1. **L2 规划与批次总审二合一**：`runner._plan()` 一次 L2 调用返回方向 + 6–8 个任务；`main()` 只在无待办任务或 `tasks_since_audit>=CFG["batch_audit_trigger_count"]`（=6）时才触发 `plan()`。不是每做完一个任务就审一次。
2. **L1 小改动 0 Token 放行**：`runner.task()` 里 `lines= sum(diff --numstat)`，`lines<=CFG["l1_skip_max_diff_lines"]`（=30）且 diff 文件名不含 `test` / `spec` 时跳过 L1，直接提交。`lines` 里不可解析的计数按 `30+1` 算（防漏审）。
3. **按模型分档费率做预算预留与每日熔断**：`config.json: go_budget_rates_per_million`——deepseek 输入 $0.60 / 输出 $2.40、glm-5.3-flash 输入 $0.30 / 输出 $1.00、glm-5.3 输入 $2.00 / 输出 $5.50、未知模型回退 `go_budget_rate_ceiling_per_million=$10.00`。`Clients.call(go=True)` 先算上界 `bound=(input_bound*input_rate + 8192*output_rate)/1_000_000`，先写 `events.reserved_cost` 占位，再查当日 `list_cost` 累计；`cost+bound>max_opencode_list_cost_per_day`（=$5.00）或 glm-5.3 当日调用数 `>=max_glm53_calls_per_day`（=10）时直接 `BUDGET_EXCEEDED`，HTTP 调用 0 次（`acceptance_step2.py` 路由项有对应断言）。
4. **固定 Prompt 前缀吃缓存**：`Clients.call()` 的 `parts=[SYSTEM] + [GOAL.md, ARCHITECTURE.md] + [dynamic]`，`SYSTEM="Follow the task contract. Return only the requested result."`；`session="ses_"+sha256(cwd)[:16]` 稳定不变，`x-opencode-session` 每次同值。必须诚实说明：本次 `env_probe.json` 里 glm-5.3 一次实测 `usage.prompt_tokens_details.cached_tokens=0`、`opencode.tokens.cache_read=0`，缓存命中收益在本次数据里**未观测到**，不能写成已省钱；固定前缀的价值是可复现、可比对，不是已验证的折扣。

### 2.3 真实账本：直接从 `state.db` 提取（只读查询，`mode=ro`）

全库（`events` 31 条）：`SUM(list_cost)=$0.17729`，`SUM(duration_sec)=1086.7` 秒，平均 41.8 秒/条。

| stage | model | 次数 | 平均耗时（秒） | 合计耗时（秒） | `SUM(list_cost)`（美元） |
|---|---|---|---|---|---|
| probe | glm-5.3 | 2 | 1.24 | 2.5 | 0.00046 |
| probe | deepseek-v4.1-flash | 1 | 1.22 | 1.2 | 0.00001 |
| architecture | deepseek-v4.1-flash | 2 | 0.07 | 0.1 | NULL（失败，未产生计费字段） |
| architecture | gpt-6-luna | 2 | 169.96 | 339.9 | NULL（失败，Codex 侧费用不在本表） |
| L2 | glm-5.3 | 7 | 60.79 | 425.5 | 0.17462 |
| code | gpt-6.2-sol | 6 | 27.17 | 163.0 | NULL（Codex 侧费用不在本表） |
| code | gpt-6.2-astra | 5 | 25.05 | 125.3 | NULL（同上） |
| L1 | deepseek-v4.1-flash | 1 | 29.12 | 29.1 | 0.00220 |
| L0 | — | 5 | — | — | NULL（0 Token 硬门禁） |

影子项目（project_id=3）单独：events 28 条，`SUM(list_cost)=$0.17682`，`SUM(duration_sec)=1083.0` 秒；tasks 7 个（6 done + 1 skipped），`unittest` 9 个全过（`src/text_stats.py`，`tests/test_text_stats.py`）。

L2 的 7 次里 1 次是超时失败（`list_cost` NULL，`duration_sec=60.78`，`summary="TimeoutError: The read operation timed out"`，events id=8）；其余 6 次成功，单次 `list_cost` 分别为 $0.03661、$0.03628、$0.03624、$0.00926、$0.03878、$0.01746。最贵的一次 L2 是 $0.03878（62.86 秒）。

**成本可控的准确表述**：OpenCode Go 侧，影子试跑 7 个任务、6 次成功 L2 + 1 次 L1 的总计费是 $0.17682；按 `config.json` 的日熔断 $5.00 算，当日用量只占 3.5%。但这不是全成本：Sol/Astra/Luna 的 Codex 侧费用不在 `events.list_cost` 里，`list_cost` 为 NULL 不等于免费。$10/月是否够用，取决于 Codex 侧的实际用量与 Go 的月度限额（`CONNECTOR.md`：Go 5 小时限额为月限额的 20%，周限额为 50%），本次数据只能证明 Go 侧单次 L2 约 $0.01–$0.04、L1 约 $0.002，不能外推为整月总账。

---

## 模块 3：真实踩坑全录

每条按“现象 → 真实报错/根因 → 代码级根治 → 验收方法”写。未核实的不写成根因。

### 3.1 环境假设与实测偏差：URL 缺 `/openai`、缺必需请求头、模型不在账户目录、区域锁

- **现象**：任务模板给的 URL 是 `https://opencode.ai/inference/go/v1`；按它调不通。`glm-5.3-flash` 在配置里被当成廉价降级模型；`deepseek-v4.1-flash` Step 1 时 HTTP 400。
- **真实报错 / 根因**：
  - 正确地址是 `https://opencode.ai/inference/go/openai/v1`（`env_probe.json: opencode_go.api_base_url_actual`；`llm_clients.py: BASE`；`custom.opencode-go/bin/client.py:18` 的 `BASE`）。模板缺 `/openai` 段。
  - 缺头即被拦：Python 默认 User-Agent 触发 Cloudflare 1010；必须带 `User-Agent: opencode/1.2.0` 与稳定的 `x-opencode-session`（`client.py:30-32`；`llm_clients.py:33` 起 `request()` 同样写死这两个头；`env_probe.json: headers_required`）。
  - `glm-5.3-flash` 不在账户列表：`list-models` 33 个模型里无此 id；`env_probe.json` 里 `"id": "glm-5.3-flash", "listed": false`。列表里的 flash 只有 deepseek-v4.1-flash、mimo-v2.6-flash、minimax-m3.1-flash、qwen3.8-flash、hy4-flash-free。把它写进降级链等于写了一个不存在的退路。
  - `deepseek-v4.1-flash` Step 1 时 HTTP 400，原因是区域门：模型托管在欧洲/美国之外，需在 Console 隐私设置选 Global（`custom.opencode-go/CONNECTOR.md: Recover from errors`）。2026-11-29 17:47 操作者 `setsid` 剥离环境 probe 返回 HTTP 200，区域锁解除；但“什么操作解除了它”在 `env_probe.json` 里明确写了“cause of change unverified”，不要补编原因。
- **代码级根治**：`config.json: auditor_l1_fallback_models` 改为仅 `["codex:gpt-6-luna"]`，删掉 `glm-5.3-flash`；`llm_clients.py:256` 起 `audit()` 对非首选模型先调 `/models` 核对在列表里才用；`llm_clients.py:226` 起把 400 且响应体含 `region` 归类为 `REGION_GATE`，其余 400 归 `PLATFORM_ERROR`，并写 `model_health.region_gate_blocked`。
- **验收方法**：先跑 `env_probe.json` 再写代码。探针必须覆盖：`list-models` 计数（本次 33）、每个要用的模型一次最小 `chat`（glm-5.3 5 秒回 OK；deepseek 复测 200）、`glm-5.3-flash` 的 `listed=false`、响应 `usage` 字段名（`prompt_tokens` / `completion_tokens` / `prompt_tokens_details.cached_tokens` / `completion_tokens_details.reasoning_tokens` / `opencode.list_cost` / `opencode.billing_source=go`）。`env_probe.json` 里 deepseek 条目曾长期滞后旧 400 记录，以 17:47 的 `setsid` probe 为准——探针文件本身也要复核，不能只信第一次写入。

### 3.2 后台守护进程丢代理环境变量（最隐蔽故障）

- **现象**：影子试跑 240 秒 0 任务，卡在 L2 第一步。`events` 里两条 `architecture` 失败：deepseek 0.10 秒、0.05 秒秒拒；Luna 169.86 秒、170.05 秒后失败。glm-5.3 与 gpt-6.2-sol 未出勤。
- **真实报错 / 根因**：
  - deepseek 两次秒拒的真错是 `URLError: [SSL: WRONG_VERSION_NUMBER]`（urllib 直连被拦截，0.05–0.10 秒）；Luna 同因，170 秒后退出 1。根因是守护进程环境里没有 egress 代理变量。
  - 为什么丢：本机 `systemd --user` 不可用（`env_probe.json: resident_24h`：`systemctl --user status` 报 `Failed to connect to bus: No medium found`；`loginctl linger` 报 `Failed to connect to bus: No such file or directory`；PID 1 是 systemd 255，但本 exec 环境无 user bus）。改用 `watchdog.py` + `start_daemon.sh`（`setsid python3 watchdog.py`）后，MCP SDK 的 stdio 子进程只继承白名单（HOME / LOGNAME / PATH / SHELL / TERM / USER），不含代理变量；`/proc` 实测 runner 进程只有 5 个变量。
  - 排障失明叠加：`events` id=4、6 的 `summary` 是 `reserve:0.020665799999999998` 占位符，真报错被预算预留字段覆盖，`runner.log` 里只有 `project 3 Failure` 这类压缩行，看不到原始异常。必须到 `model_health.last_error` 与 `llm_clients.error_summary()` 才能拿到真错。
  - 对照实验（本次实测）：剥离环境复现秒拒；补上代理变量立刻 200；Luna 有代理时 21.6 秒成功。
- **代码级根治**：
  - `custom.local-runner/bin/client.py:20-32`：`PROXY_ENV_VARS=("https_proxy","HTTPS_PROXY","http_proxy","HTTP_PROXY","ALL_PROXY","all_proxy","NO_PROXY","no_proxy")`，共 8 个，`StdioServerParameters(env={k: os.environ[k] ...})` 显式透传给 MCP Server，再由 Server 拉起的守护进程继承。注释明确写了“值不透明透传，永不打印、记日志、存盘”。
  - `llm_clients.py:114` 起 `error_summary()` 保留真实报错，`redact()` 只脱敏（凭证类关键字与 ≥24 字符长 token 替换为 `[redacted]`）；`db.py` v2 迁移给 `events` 加 `reserved_cost REAL` 列，预留金额与真实 `summary` 分列，不再互相覆盖。
  - `runner.py:161` 起 `local_architecture()`：源码 <10 个时不调模型，本地拼目录树与文件清单，0 Token；≥10 个才调 `audit("architecture", ...)`。
  - 重启后新守护进程 watchdog 27471 / runner 27472（后又有 34515/34516、13101/13102、33413/33414 等多次重启），环境里 8 个代理变量全在，冷却已清、迁移已生效。
- **验收方法**：`acceptance_step2.py` 5/5 PASS（真实环境；Codex 沙箱里 4/5 是沙箱限制，见 3.5.1）。另做剥离/补齐对照 probe：无代理 `setsid` 直连应复现 `SSL: WRONG_VERSION_NUMBER`，有代理应 200；`events.summary` 不得再出现 `reserve:` 前缀。

### 3.3 思考模型超时与状态机计数副作用

- **现象**：修复代理后重跑，仍 0 任务。`events` 只有 1 条 L2：glm-5.3，60.78 秒，`summary="TimeoutError: The read operation timed out"`（events id=8）。`projects.plan_rounds_today=6/6` 已耗尽，当日无法再规划。
- **真实报错 / 根因**：60 秒超时在两层：`llm_clients.py` 的 Go 请求超时（旧值 60）与 `custom.opencode-go/bin/client.py:35` 的 `timeout=300`（旧值 60）。glm-5.3 是思考模型，单次 L2 推理常超 60 秒（成功样本 62.86 秒、63.73 秒、76.45 秒、115.76 秒，见模块 2 账本），60 秒上限等于把正常推理判死刑。计数副作用：旧逻辑在规划失败时也扣 `plan_rounds_today`，0 个任务就耗尽全天 6 轮。
- **代码级根治**：两处超时放宽到 300 秒——`llm_clients.py:61` `timeout=CFG.get("go_request_timeout_sec", 300)`，`config.json` 新增 `go_request_timeout_sec: 300`，`client.py:35` 同样 300；`llm_clients.py` 里 `TimeoutError` 明确归类 `PLATFORM_ERROR`（进 `model_health` 冷却，不当成预算问题）。`runner.py:253-255` 的 `UPDATE projects` 把 `plan_rounds_today` 的 +1 写进规划成功提交的事务里（`CASE WHEN last_plan_date=? THEN plan_rounds_today+1 ELSE 1 END`），失败回滚不计数。
- **验收方法**：聚焦测试 7/7、真实环境验收 5/5；重跑后 L2 成功样本 62.9 秒（$0.0388）与 28.4 秒（$0.0175）均 200；`plan_rounds_today` 在失败后不变，成功后才 +1。

### 3.4 Git 工程边界的 4 连坑

#### 3.4.1 `ARCHITECTURE.md` 无实质变更却重复提交

- **现象**：`git log` 里连续出现 “Refresh architecture” 提交，内容无变化。
- **根因**：`_plan()` 每次都写 `ARCHITECTURE.md` 再提交，未先判断内容是否变化；且旧路径对小仓库也调模型刷新架构，输出不稳定。
- **根治**：`runner.py:161` 起小仓库走确定性 `local_architecture()`（目录树 + 文件清单，同一输入同一输出）；`runner.py:191` 起写盘后只在 `git status --porcelain -- <arch>` 有变化时才 `add` + `commit`。无变化即无提交。
- **验收**：同一 `HEAD` 下连续两次 `plan()` 不应新增 “Refresh architecture” 提交；`test_step4c.py` 聚焦测试覆盖去重。

#### 3.4.2 `__pycache__` 运行期字节码被误判越界

- **现象**：任务 0 被 block，`events` 里多条 L0 `TASK_ERROR: verify scope violation`（全库共 5 条，见模块 2）。
- **根因**：`verify_cmd` 跑 `unittest` 时生成 `__pycache__/*.pyc`，`changes()` 把它当成施工越界文件。
- **根治**：`runner.py:38-45` `changes()` 过滤 `__pycache__` 路径段与 `.pyc` / `.pyo` 后缀；`git add` 只暂存 scope 内文件（`git --literal-pathspecs add -A -- <sorted(dirty)>`，`runner.py:124` 起）。
- **验收**：聚焦测试 12/12、真实环境验收 5/5；重跑后任务 0 重试通过，任务 1 完成。

#### 3.4.3 `verify_cmd` 自身写出 `out/report.json` 被误判为施工越界并引发无效升级

- **现象**：任务 3 `export_report` 的 verify 写 `out/report.json`，被判越界，触发 Sol 自修 → Astra 升级，仍失败，任务 blocked；`events` 里 L0 连续 4 条同一错误。
- **根因**：`task()` 只在 verify 前后比对工作区，不知道哪些新增文件是 verify 自身的产物；且 L2 提示没约束产物落点，模型把报告写进仓库是合理行为，系统却按作弊处理。
- **根治**：`runner.py:71` 起 `task()` 在 verify 前快照 `untracked_before_verify=changes(cwd, untracked_only=True)`，verify 后删除“本轮新增且不在 `allowed_files` 内”的产物（文件或符号链接才删）；`runner.py:172` 起 `_plan()` 的 L2 提示加硬约束——“Every verify_cmd must write any temporary reports or artifacts under /tmp/ and must never write those reports or artifacts inside the repository.”；`db.py` / `runner.py` 的 verify 前 scope 检查配合快照清理。
- **验收**：`test_step4e.py: test_verify_report_is_removed_and_task_commits`——verify 写 `out/report.json` 后任务仍 `done`，`out/report.json` 不存在，`changes()==set()`，提交只含 `export.py`。单测 14/14、真实环境验收 5/5。

#### 3.4.4 `/tmp` 重启丢失历史导致 `last_audited_sha` 失效、`git diff 128` 死循环

- **现象**：虚拟机重启清空 `/tmp` 后仓库重建，`plan()` 因旧 `last_audited_sha` 在新仓库不存在，`git diff 128` 死循环，项目 active 但无法规划。
- **根因**：`/tmp/shadow_trial_repo` 不是持久目录，重启即丢；`_plan()` 未校验 `baseline` 是否存在就直接 `git diff <sha>..HEAD`，git 退出 128，`plan()` 捕获后记 `plan_error` 但循环重试同一失败 SHA。
- **根治**：`runner.py:172` 起 `plan()` 包一层 `try/except CalledProcessError`，记 `plan_error` 事件；`_plan()` 里先 `git cat-file -e <baseline>^{commit}` 校验，失效则 `baseline=None`，回退到根提交（单提交仓库用空树 `4b825dc642cb6eb9a060e54bf8d69288fbee4904`）；`git rev-list --max-parents=0` 取根提交。
- **验收**：`test_step4e.py: test_plan_with_missing_audited_commit_reaches_l2`——用一个不存在的 SHA（`282c52f7...`）做 `last_audited_sha`，`plan()` 仍能走到 L2、`status=done`、`last_audited_sha` 更新为当前 HEAD。重跑后 `plan_error` 0 条、新 128 报错 0 条。

### 3.5 新增一手亲历痛点（模块 3 补充，至少 3 条）

#### 3.5.1 Codex 沙箱连不上 `authd`，沙箱内验收 4/5、真实环境 5/5——同一套测试，两个结果

- **现象**：`acceptance_step2.py` 在 Codex 沙箱里跑是 4/5，操作者在真实环境重跑是 5/5。沙箱里失败的是凭证项（`DIRECT_OK` 断言，`acceptance_step2.py:92` 起要求 `glm-5.3=200` 且 `deepseek-v4.1-flash=200` 或 400+降级）。
- **根因**：Codex 沙箱连不上 `authd` 凭证服务，`llm_clients.request()` 里 `importlib` 加载 connector 的 `add_surrogate_to_request` 在沙箱内抛错，回退 `secrets.env` 又是空模板，于是 `NEED_SECRETS_ENV`。这不是系统故障，是沙箱隔离；但旧断言只认 deepseek 400，200 也算错，放大了误判。
- **根治**：断言改为 200 或 400+降级都算过；沙箱内结论标注“沙箱限制”，以真实环境重跑为准。不要为了让沙箱变绿而放宽生产逻辑。
- **验收**：真实环境 `acceptance_step2.py` 5/5；沙箱 4/5 时先问“是不是凭证服务不可达”，再看代码。

#### 3.5.2 沙箱写不了外部 `custom-connectors/` 文件，代理透传与超时修复必须主控/操作者补位

- **现象**：Codex 能改 `local_runner/` 内 3 个文件（`llm_clients.py`、`db.py`、`runner.py`），但 `custom.opencode-go/bin/client.py`（代理透传、超时 60→300）与 `custom.local-runner/bin/client.py`（8 个代理变量透传）都在沙箱工作区之外，Codex 写不了。
- **根因**：Codex 的 `workspace-write` 沙箱只覆盖派发时指定的工作区；`custom-connectors/` 是另一棵目录，不在沙箱写权限内。任务书里“Codex 修 local_runner，你补沙箱外文件”的分工不是客套，是权限边界的如实记录。
- **根治**：分工写进任务书：Codex 只改 `local_runner/`，沙箱外文件由主控直接改；改完重启守护进程（`watchdog.py` 拉起新 `runner.py`）再验证，不要只改文件不重启。
- **验收**：重启后检查新守护进程环境里 8 个代理变量全在（本次 watchdog 27471 / runner 27472 起多次重启均核对），再跑一次最小 probe（glm-5.3 200）。

#### 3.5.3 凭证双通道不一致：同一模型在不同进程下 200 与 FAIL 并存

- **现象**：Step 2 初期 `secrets.env` 是 76 字节空模板（Key 字段为空，地址还是旧的 `.../go/v1`），主控一度判断“没填 Key 就卡住”；随后操作者直接跑独立进程 probe 返回 `DIRECT_OK`，安全存储凭证在 `setsid` 后台进程下是通的，Step 2 的 FAIL 是旧结论。
- **根因**：两条凭证通道并存且优先级不透明——`llm_clients.request()` 先试 connector surrogate（安全存储），失败才读 `~/.config/local_runner/secrets.env` 文件回退；`env_probe.json` 里 `connector_status` 写的是 surrogate 通、`secrets_env_after` 写的是空模板，两个事实都对，但拼在一起像矛盾。`setsid` 剥离环境才能复现后台守护进程的真实视角，普通 shell 里测通不等于守护进程里通。
- **根治**：探针必须用 `setsid` 剥离环境跑（`operator_setsid_probe: DIRECT_OK glm-5.3-flash=False`）；`request()` 的 `direct=True` 分支失败时明确抛 `NEED_SECRETS_ENV`，不静默吞错；`env_probe.json` 里过期条目（deepseek 旧 400）要同步更新，不能留着旧记录当现状。
- **验收**：`setsid` 下 glm-5.3=200、deepseek=200；`model_health` 为空；`acceptance_step2.py` 凭证项 `DIRECT_OK`。

#### 3.5.4 MCP 是“每次拉新进程 + 500 字截断”，调试不能只看 MCP 返回

- **现象**：`get_dashboard()` 返回只有 5 行，`get_blocked_details()` 只给标题 + 80 字摘要；`client.py` 每次 `call-tool` 都拉起一个新 Server 进程，`list-tools` 也一样。
- **根因**：`custom.local-runner/bin/client.py` 的注释写明“每次调用拉起一个新的 Server 子进程，会话结束即退出”；`mcp_server.py:54` 起 `get_dashboard()` 与 `:72` 起 `get_blocked_details()` 末尾都有 `[:500]` 截断；`ALLOWED_TOOLS` 只有 6 个，不在白名单的工具直接 exit 2。MCP 返回是给主控看的摘要，不是诊断全量。
- **根治**：排障走 `state.db` 只读查询（`SELECT stage, model, duration_sec, list_cost, summary FROM events ORDER BY id`）与 `model_health` 表；`pipeline-ops` Skill 明确写了“Never read the raw `runner.log`”，但没禁止读库——读库是正道，读原始长日志是禁区。
- **验收**：`get_dashboard()` 的当日 `$cost / calls` 与 `state.db` 的 `date(ts)=date('now')` 查询一致；`events` 31 条的明细只能从库里取，MCP 里取不到。

#### 3.5.5 时间基准是 UTC，不是北京时间——每日熔断在 UTC 午夜重置

- **现象**：`plan_rounds_today` 与 `get_dashboard()` 的当日花费都按 UTC 日期算；用户在 Asia/Shanghai，UTC 午夜是北京时间 08:00。
- **根因**：`runner.py:183` `today=datetime.now(timezone.utc).date().isoformat()`；`llm_clients.py:189` 起预算查询用 SQLite `date(ts)=date('now')`（UTC）；`mcp_server.py:54` 起看板同样用 `date(ts)=date('now')`。三处一致用 UTC，逻辑自洽，但与用户体感的“今天”错位 8 小时。
- **根治（本次未改，仅记录）**：不要擅自改成北京时间——改时区会改 `plan_rounds_today` 与熔断的语义，需用户确认。本次手册只记录事实：每日 10 次 glm-5.3 上限与 $5.00 熔断在 UTC 午夜重置；排障时先换算时区再判断“今天还剩几轮”。
- **验收**：`SELECT last_plan_date, plan_rounds_today FROM projects WHERE id=3` 返回 `2026-11-29 / 2`（写档时），与 UTC 日期一致；若按北京时间算同一天，轮次不变。

---

## 模块 4：可移植复刻蓝图（换台机器 / 换套模型，1 小时重搭）

> 诚实说明：本次从 Step 1 到 Step 4 收尾跨越多轮、耗时数小时，**未在 1 小时内实测完成重搭**。下面 5 步是按本次真实路径压缩的检查表，1 小时是目标，不是已验证的用时。重搭时请计时并记录实际用时，不要直接宣称 1 小时。

### 4.1 从 0 到 1 搭建检查表（5 步）

**第 1 步：环境硬探测（先跑 `env_probe.json` 再写代码）**

- [ ] `python3 --version`、`node --version`、`~/.local/bin/codex --version`（本次 0.172.0；勿用 `/opt` 旧版 0.164.0-alpha.9）、磁盘余量（本次 home 150G、可用 146G）。
- [ ] `systemd --user` 是否可用：`systemctl --user status` 与 `loginctl` 预期失败（本机 `Failed to connect to bus`），确认走 `watchdog.py` 路线。
- [ ] OpenCode Go：`client.py list-models` 计数（本次 33），每个要用的模型一次最小 `chat`；记录正确 `BASE=https://opencode.ai/inference/go/openai/v1`、必需头 `User-Agent: opencode/1.2.0` + `x-opencode-session`、不存在的模型（本次 `glm-5.3-flash` 的 `listed=false`）、区域/训练隐私门（deepseek 需 Global）。
- [ ] Codex：`codex exec -m gpt-6.2-sol -s read-only --skip-git-repo-check -o <tmp> "OK" < /dev/null` 通；确认模型 id（`gpt-6.2-luna` 不存在，Luna 是 `gpt-6-luna`）。
- [ ] 凭证通道：`setsid` 剥离环境 probe，确认 surrogate 直通（`DIRECT_OK`）还是必须填 `secrets.env`；不把 Key 写进任何文档与日志。

**第 2 步：引擎重构（Python + SQLite WAL 硬状态机 + 窄接口 MCP）**

- [ ] 复制 `local_runner/` 骨架：`db.py`（4 表 + WAL + `user_version` 迁移）、`runner.py`（串行 `main()`、30 秒轮询、`runner.lock`）、`llm_clients.py`（`Clients.call` / `audit` / `structured` / `contract` / `redact`）、`watchdog.py` + `start_daemon.sh` / `stop_daemon.sh` / `status_daemon.sh`。
- [ ] `config.json` 按新模型重填：`planner_model`、`auditor_l1_model`、`auditor_l1_fallback_models`、`coder_default`、`coder_heavy`、`max_glm53_calls_per_day`、`max_opencode_list_cost_per_day`、`max_plan_rounds_per_project_per_day`（本次 6）、`l1_skip_max_diff_lines`（30）、`batch_audit_trigger_count`（6）、`go_request_timeout_sec`（300）、`go_budget_rates_per_million` 分档费率。
- [ ] `mcp_server.py` 6 个工具 + `custom.local-runner/bin/client.py` 的 `ALLOWED_TOOLS` 白名单与 8 个代理变量透传（`PROXY_ENV_VARS`）。
- [ ] `pipeline-ops` Skill：5 段 `GOAL.md` 模板（目标一句 + 可见完成态；技术栈与目录约束；红线；可自动跑的量化验收；明确 out of scope），用户确认后才 `register_project`。

**第 3 步：故障注入验收（见 4.2 矩阵，5/5 才算过）**

- [ ] 跑 `acceptance_step2.py`，真实环境 5/5；沙箱 4/5 时先查 `authd` 可达性（模块 3.5.1）。
- [ ] 聚焦单测：`test_step4b.py` / `test_step4c.py` / `test_step4d.py` / `test_step4e.py`（本次分别为 7/7、12/12、未单独列出、14/14）。

**第 4 步：MCP / Skill 接管**

- [ ] `client.py list-tools` 列出 6 个工具；`control_pipeline(ensure_alive)` 拉起 watchdog/runner，`get_dashboard()` pending 0。
- [ ] 主控只用 MCP 6 接口跟进；`AGENTS.md` 压到十余行，只留硬规则。

**第 5 步：零替身影子试跑**

- [ ] 隔离仓库：`/tmp/shadow_trial_repo`（注意 `/tmp` 重启会丢，正式项目不要放 `/tmp`），`git init` + 本地 `user.name` / `user.email` + 初始 `README.md` + 首次提交，工作区干净。
- [ ] `register_project(id="shadow-trial-01", cwd="/tmp/shadow_trial_repo", GOAL.md 精简版)`，目标用纯标准库实现小工具 + `verify_cmd`（如 `python3 -m unittest discover -s tests -v`），产物写 `/tmp`。
- [ ] 轮询 `get_dashboard()` 至终态（done 或 paused 归档），到终态立刻 `control_pipeline(pause)`；从 `state.db` 提取账本（模块 2.3 的查询），不要只看聊天汇报。

### 4.2 必须跑通的故障注入验收矩阵（7 项）

| # | 测什么 | 怎么注入 / 怎么算过 |
|---|---|---|
| 1 | 凭证脱离会话 | `setsid` 剥离环境跑独立进程 probe；`DIRECT_OK` 且 glm-5.3=200、deepseek=200 才算过；沙箱内失败先查 `authd`，不算系统失败 |
| 2 | 越界回滚 | 施工模型改 `allowed_files` 之外的文件；`task()` 应 `TASK_ERROR: scope violation`，`rollback(cwd, base)`，`git status` 干净，任务不提交。`acceptance_step2.py` 越界项：4 次越界均回滚，tracked 恢复 base |
| 3 | 失败升级熔断 | Sol + Sol 自修 2 次 + Astra 1 次仍失败；任务 `blocked`，Git 干净，施工模型序列确为 `[coder_default]*3 + [coder_heavy]`（`acceptance_step2.py:115` 断言） |
| 4 | 429 冷却 / 降级 / 预算拦截 | 模拟 429：`cooldown` 295–300 秒，`codex_retries=0`，任务仍 `pending`，不发请求；模拟 400 region：走 read-only Luna；模拟余额不足 / 配额触顶：`BUDGET_EXCEEDED`，HTTP 调用 0 次（`acceptance_step2.py:130-156` 断言） |
| 5 | kill -9 崩盘自愈 | kill runner 进程；watchdog 1 秒内拉起，`running` 任务回 `pending`，Git 干净。本次实测 PID 33185→33186，1.38 秒 |
| 6 | 失效 SHA 回退 | `last_audited_sha` 填一个不存在的 SHA；`plan()` 不死循环，应回退根提交/空树并走到 L2。`test_step4e.py: test_plan_with_missing_audited_commit_reaches_l2` |
| 7 | 验证产物隔离 | `verify_cmd` 写 `out/report.json`；任务仍 `done`，产物被删，提交只含允许文件。`test_step4e.py: test_verify_report_is_removed_and_task_commits`；另查 `events` 里 L0 `verify scope violation` 不再因 verify 产物新增 |

每项验收都要写进 `acceptance_report_step2.md` 这类文件（本次 7 行，5/5 PASS），不要只口头说“过了”。

---

## 模块 5：坦诚的边界与局限

### 5.1 这套架构不适合什么场景

- **强交互 UI 视觉调优**：流水线只认 `verify_cmd` 的退出码与 diff，不认“好看”。浮窗、动效、配色这类主观视觉需求没有自动化验收标准，L1 审 diff 也审不出视觉效果。不要把这类任务塞进 `GOAL.md` 的量化验收里。
- **无自动化 `verify_cmd` 的主观需求**：没有可跑的命令，就没有 L0；没有 L0，`task()` 无法判断做完没做完。需求必须先写成可自动跑的命令（单元测试、lint、构建、脚本断言），否则不要进流水线。
- **缺乏清晰边界的单体巨石仓**：`allowed_files` 写不出来、`verify_cmd` 一跑就全仓构建、一次改动牵连几十个文件的仓库，越界回滚与 L1 跳过机制都会失效。先拆边界、再进流水线。
- **需要实时并行的场景**：`runner.py:main()` 是串行循环，一次一个项目、一个任务，空闲 30 秒轮询。不是并行构建农场，不要指望它同时跑多个重型任务。
- **`/tmp` 里的正式项目**：`/tmp` 重启清空，`last_audited_sha` 会失效（模块 3.4.4）。影子试跑可以放 `/tmp`，正式项目必须放持久目录。

### 5.2 正式接入非 Python 项目（Gradle / Node）时，必须提前防的坑

- **`.gitignore` 与构建产物**：Gradle 的 `build/`、`.gradle/`、Node 的 `node_modules/`、`dist/`、`coverage/` 与 Python 的 `__pycache__` 同类——必须在 `changes()` 的过滤逻辑里先排除，或在仓库 `.gitignore` 里写死，否则每次构建都误判越界。不要等第一次 block 才补。
- **`verify_cmd` 必须写 `/tmp`**：Gradle 测试报告、Node 覆盖率报告、构建产物一律写 `/tmp`，不要写进仓库。`_plan()` 的 L2 提示已有硬约束，但新项目的 `GOAL.md` 与任务 Prompt 里也要重复写一遍。
- **构建命令的超时与后台进程**：Gradle 守护进程、`npm run dev`、`serve` 这类常驻/后台命令会被 `contract()` 的 `verify_cmd` 正则拒绝（`serve|server|runserver|start|dev|watch|http.server|uvicorn|gunicorn|while true|sleep infinity|&`）。`verify_cmd` 只能是一次性、可退出的命令（如 `./gradlew test`、`npm test -- --watchAll=false`），并留足超时（`run_process` 里 verify 是 120 秒，Codex 是 600 秒，Go 是 300 秒，三者不是同一个数）。
- **锁文件与版本漂移**：`package-lock.json` / `gradle.lockfile` 若被构建改写，会进 diff 并计入 L1 的 30 行；`allowed_files` 要么包含它，要么在 `verify_cmd` 后恢复它，不要让它静默进提交。
- **模型分工要重测**：换语言不等于换模型就能直接用。`glm-5.3` 的 L2 超时（60→300 秒）是按 Python 小任务测出来的；Gradle/Node 的 diff 更大、L2 Prompt 更长，超时与分档费率要按新语言重跑 `env_probe.json` 再定，不要沿用 Python 的数字。

### 5.3 其他已知局限（写档时未解决）

- Codex 侧费用不在 `state.db` 里，`$0.17729` 只是 Go 侧账本；整月总成本需另算 Codex 用量。
- `go_budget_rates_per_million` 里 `glm-5.3-flash` 的费率（$0.30/$1.00）仍在 `config.json` 里，但该模型不在账户列表，费率是占位值，不是实测价。
- 缓存收益未观测到（模块 2.2 第 4 条）；固定前缀的价值是可复现，不是已验证的折扣。
- 每日熔断按 UTC 日期算（模块 3.5.5），与北京时间错位 8 小时，改时区需用户确认。
- `runner.log` / `verify.log` 有 2MB 滚动与 30 行截断，排障时以 `state.db` 为准，日志只作辅助。

---

## 附录：文件地图与复核查询

### A. 文件地图（本次实测涉及）

- `local_runner/config.json`（32 行）：模型分工、熔断、费率、超时。
- `local_runner/db.py`（69 行）：4 表 + WAL + `user_version` 迁移。
- `local_runner/runner.py`（293 行）：`repo` / `rollback` / `changes` / `task` / `plan` / `_plan` / `local_architecture` / `main`。
- `local_runner/llm_clients.py`（266 行）：`request` / `run_process` / `redact` / `error_summary` / `Clients.call` / `Clients.audit` / `structured` / `contract`。
- `local_runner/mcp_server.py`（127 行）：6 个 MCP 工具。
- `local_runner/watchdog.py`（90 行）：`resident` / `alive` / `supervise`。
- `local_runner/acceptance_step2.py`（218 行）+ `acceptance_report_step2.md`（7 行，5/5 PASS）。
- `local_runner/env_probe.json`（159 行）：环境硬探测结果。
- `local_runner/test_step4b.py`（148 行）/ `test_step4c.py`（86 行）/ `test_step4d.py`（63 行）/ `test_step4e.py`（76 行）。
- `custom.local-runner/bin/client.py`：`ALLOWED_TOOLS` 6 个 + `PROXY_ENV_VARS` 8 个。
- `custom.opencode-go/bin/client.py`：`BASE=https://opencode.ai/inference/go/openai/v1`，`USER_AGENT=opencode/1.2.0`，`timeout=300`。
- `custom-skills/pipeline-ops/SKILL.md`：5 段 `GOAL.md` + MCP 6 接口跟进规则。

### B. 复核查询（只读，不写库、不触碰凭证）

```sql
-- 只读打开：sqlite3 "file:/home/hatch/workspace/local_runner/state.db?mode=ro"
SELECT COUNT(*), ROUND(SUM(list_cost),5), ROUND(SUM(duration_sec),1) FROM events;
SELECT stage, model, COUNT(*), ROUND(AVG(duration_sec),2), ROUND(SUM(list_cost),5)
FROM events GROUP BY stage, model ORDER BY stage, model;
SELECT id, project_id, title, status FROM tasks ORDER BY id;
SELECT id, status, plan_rounds_today, last_plan_date FROM projects;
```

### C. 版本说明

- 本手册写于 2026-11-29，基于当日 `state.db`（events 31 条）与当日代码快照。若 `config.json`、`llm_clients.py`、`runner.py` 后续有改动，以代码为准，本手册需同步修订版本号与账本快照日期。
