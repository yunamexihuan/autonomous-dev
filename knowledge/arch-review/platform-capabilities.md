# Muse 平台长期运行、定时任务、持久化与恢复能力核查

日期：2026-11-30（北京时间约 15:20）。只读调查：未改任何文件（本报告除外），未调用付费编码模型，未启动/操作机器，未复制凭据，未探测 socket，未绕过平台限制。

结论标注：**已确认** = 文档原文或实测证据；**推测** = 由证据合理推出但无直接观测；**未核实** = 未能取得证据。证据来源注明文件与章节，或实测命令与结果。

---

## 结论总览

**平台保证的是“调度器与 home 存储持续可用”，不是“挂载 VM 或其中任何进程持续存活”。**

实测：VM 在 2026-11-30 11:10 重启过（进程全灭、/etc 丢失），守护在 13:19 又死过一次（无 VM 重启），而 cron 调度器在这两次事件后都准时触发了下一次巡检。跨天连续性只能建立在“持久化状态 + 定时唤醒”之上；常驻进程本身在当前 VM 上没有任何可用的平台级托管——guest systemd 的用户管理器根本没有运行。

---

## 1. 定时任务（cron）的实际语义

### 1.1 轮询，不是监视

- **已确认**（`~/docs/scheduling-and-watching.md`，“How it works: polling, not watching”）：定时检查按设定间隔运行，不连续监视；两次检查之间发生又撤销的变化会被完全错过；检查之间没有任何进程在轮询。事件型自动化同样是轮询，不是实时流。
- **已确认**（同文件）：“Timing is loose: the check fires around its scheduled time, give or take minutes, and sometimes early.” 不得承诺“发生的那一刻”就发现。

### 1.2 一次运行是什么

- **已确认**（同文件，“What a run is”）：默认由后台 worker 独立完成工作，再决定结果是否需要通知用户；一次成功运行只表示工作完成，不表示用户收到了任何消息。没有 quiet-hours 或夜间模式。
- **已确认**（同文件）：“If Muse restarts during a run, the run resumes when it safely can; otherwise it is recorded as stopped and the next scheduled run goes ahead normally.” 即运行中重启时，平台只承诺“能恢复就恢复，否则记为停止，下次照常”。
- **已确认**（`~/docs/chat/scheduling-and-watching.md`，“Choose the mechanism”）：“Crons run agent tasks on a schedule, including reminders, periodic checks, and work that needs tools or judgment.” 每次运行都是一次完整的 agent worker，不是轻量回调。

### 1.3 单次执行时限

- **已确认**（cron 工具 schema，`cron.add` 描述）：“Set `timeout_secs` to the execution time the task may need. For recurring jobs, the runtime raises it to at least the time between scheduled runs, up to 86400 seconds; one-offs default to 86400 seconds.”
  - 含义：周期任务的单次运行有效超时至少等于调度间隔，上限 **86400 秒（24 小时）**；一次性任务默认也是 86400 秒。
  - 推论：**小时级有界施工周期可行；单次运行横跨多天不可行**——多天任务必须把进度写进持久化状态，分多次运行接力。
- **已确认**（`~/docs/scheduling-and-watching.md`，“Check the run history, not the schedule”）：“A run that fails or times out can end with no chat message at all, so its failure may show only there.” 超时或失败的运行可能没有任何聊天消息，真相只在 `cron.runs` 里。

### 1.4 失败、重试与错过触发

- **已确认**（cron 工具 schema）：“Worker-reported incomplete results and already-dispatched artifact actions are never retried automatically.” worker 汇报未完成的结果永不自动重试。
- **已确认**（local-runner-patrol 定义，`cron.view`）: `retry: {max_retries: 0, on_failure: false}`。该巡检失败不重试。
- **已确认**（`~/docs/scheduling-and-watching.md`，“What you can do with jobs”）：因持久原因被阻塞的任务会自行暂停，并在之后的调度时间再试；用户重连被阻塞的 connector 后，任务在下次调度时间再试，或在已错过一次时立即再试。其他阻塞的修复不会自己触发一次运行，要立即跑需用 `cron.run`。
- **已确认**（cron 工具 schema）：“Recurring tasks keep the newest queued occurrence by default.” 周期任务默认只保留最新一次排队 occurrence；旧的 occurrence 可在新一次开始前被取消。
- **已确认**（local-runner-patrol 定义，`cron.view`）: `schedule: {kind: interval, every: 2h, catchup: "latest", alignment: "aligned", timezone: Asia/Shanghai}`。错过触发时按 `catchup: "latest"` 处理，即只补最新一次，不堆积多次运行。
- **已确认**（cron 工具 schema）：runonce 的 `at` 若已过去，会触发一次立即补跑（catch-up run）。
- **推测**：VM 在触发时刻宕机时，该次触发按 `catchup: "latest"` 被折叠为一次补跑或跳过，不会产生积压的运行队列。未做受控测试，见未核实清单。

### 1.5 调度在 VM 重启面前的实测表现

- **已确认**（`cron.runs local-runner-patrol`，最近 10 次）：19:46、21:46、23:46、01:46、03:46、05:46、07:46、09:46、11:46、13:46（均为 CST）全部按 2 小时间隔触发，横跨了 11:10 的 VM 重启。其中 11:46 的一次状态为 `failed`，但其 `error_text` 是 “The worker reported that the work is not finished”，`result_summary` 显示该次运行实际执行了巡检并汇报了一个 blocked 任务——即“失败”是 worker 汇报工作未完成，不是平台漏触发或执行失败。13:46 的一次 `succeeded`，并拉起了死亡的守护（见 §6）。
- **已确认**（`cron.status local-runner-patrol`，2026-11-30 约 15:20 查询）：`enabled: true`，`last_run_at_local: 13:46:52`，`last_status: succeeded`，`consecutive_failures: 0`，`next_run_at_local: 15:46:29`。
- **已确认**（`cron.view`）：任务定义文件持久化在 home 内，路径 `~/workspace/goals/local-runner-background-task-queue/crons/hourly/local-runner-patrol__interval@2h.md`；`timeout_secs: null`（即用默认值）。

---

## 2. Hook 与 cron 的区别与适用边界

### 2.1 Hook 是什么

- **已确认**（hooks 工具 schema，`hooks.add` 描述）：hook 由两部分组成：(1) `~/hooks/scripts/` 下的 Bash 轮询脚本，以 `silent` 或 `wake` 二选一结尾；(2) `wake` 后启动的 worker agent 的指令。脚本走普通 tracked shell 执行器，与普通 shell 命令相同的环境和代理设置，**但没有 secrets 或 connector 凭据**。
- **已确认**（同 schema）：`poll_interval_secs` 最小 5 秒、最大 604800 秒（7 天），默认 60 秒；`script_timeout_secs` 最大 600 秒（10 分钟），默认 600 秒。脚本须用有界 fetch（如 `curl --max-time 10`），结论不确定时应保持 silent。
- **已确认**（`~/docs/chat/scheduling-and-watching.md`，“Choose the mechanism”）：“Hooks run lightweight polling scripts and wake an agent on a relevant condition. Use them when the detector can check local or public data without an agent turn each time.” 新 hook 默认禁用，须先 `dry_run` 再 `enable`。
- **已确认**（同文件）：“Hooks have no connector credentials. Do not add secrets to a detector.” hook 脚本不能调需要认证的接口，不能接触凭据。
- **已确认**（同文件）：“Both mechanisms poll. Changes can be missed between checks, and schedules can run late. They do not provide continuous observation or block source events.”

### 2.2 适用边界对照

| 维度 | cron | hook |
|---|---|---|
| 触发 | 时间/间隔本身 | 轮询脚本判定的条件 |
| 执行体 | 完整 agent worker（全部工具与判断） | 轻量 Bash 脚本；仅 `wake` 时才启动 agent |
| 单次上限 | 最长 86400 秒（见 §1.3） | 脚本最长 600 秒；wake 后的 agent 运行按 cron 的 agent 运行计 |
| 凭据 | worker 拥有正常运行时注入环境 | **无 connector 凭据、无 secrets** |
| 适用 | 需要判断与工具的定时工作、提醒、检查 | 便宜的条件探测（本地或公开数据），命中时才唤醒 agent |
| 不适用 | 需要连续监视的场景 | 需要认证 API、需要 agent 判断的探测；替代常驻进程 |

### 2.3 本部署的 hook 现状

- **已确认**（`hooks.list`，含禁用）：返回空列表，无任何 hook 定义。
- **已确认**（实测 `ls ~/hooks/definitions/ ~/hooks/scripts/ ~/hooks/state/`）：三个目录均为空，自 2025-11-25 创建后从未写入。hook 机制在平台上存在，但在本部署中完全未被使用。

---

## 3. 什么能跨 VM 替换存活，什么不能

### 3.1 能存活

- **已确认**（系统运行时说明）：`~`（home 目录）在 VM 重启与替换后保留；`~` 之外（`/usr/local/bin`、`/etc`、`/root`、`/var`）视为临时，会丢失。持久化文件、脚本、用户安装的工具应放在 `~/workspace/` 下。
- **已确认**（实测 `df`）：`/home/hatch` 挂载在 `/dev/mapper/rv`（btrfs，150G，剩 145G）；`/tmp` 是 tmpfs（512M）。home 是独立持久卷，`/tmp` 是内存盘。
- **已确认**（实测）：`~/.config/systemd/user/local-runner.service`（2026-11-29 19:27 创建）在 11:10 VM 重启后仍然存在——home 内的配置文件确实存活。
- **已确认**（`cron.view` + §1.5 运行记录）：cron 任务定义（文件在 `~/workspace/goals/.../crons/` 内）与调度器记录在 VM 重启后继续有效，重启后 11:46、13:46 两次触发均按时发生。
- **已确认**（`~/docs/chat/scheduling-and-watching.md`，“Recovery after replacement”）：“The runtime manages recovery for saved jobs, subagents, crons, artifacts and resumable agent work.” 平台负责恢复的对象明确列出：已保存的任务、子代理、crons、artifacts 与可恢复的 agent 工作。
- **已确认**（`~/docs/self_improvement.md`）：平台自身的后台循环（记忆整理每小时、关系维护每小时、Idea 策划每日、学习每日夜间、梦境每夜、技能评审每日）以 home 下的文件（`MEMORY.md`、`~/memory/`、`~/dreams/`、`~/workspace/custom-skills/`）为持久载体——这是平台用 home 文件做跨运行持久化的现成证据。

### 3.2 不能存活

- **已确认**（P0-05 记录，`~/workspace/P1-01A-delivery-report.md` §1 引用；本轮未重复验证全部）：`/etc` 不持久，`hatch` 用户、systemd 单元、apt 安装随 2026-11-30 11:10 VM 重启丢失。
- **已确认**（实测 `ls /etc/systemd/system/ | grep -i -E "runner|local"`）：`/etc` 下无 local-runner 相关单元。
- **已确认**（实测）：运行中的进程全部随重启死亡；2026-11-30 11:10 重启后守护不在，必须由 11:11 巡检经 `start_daemon.sh`（setsid 后备路径）重新拉起。
- **已确认**（实测）：`/tmp` 为 tmpfs，重启清空；本轮 `ls` 时仅 4.0K 已用。
- **已确认**（P1-01A 报告 §4 修正；本轮引用）：运行时注入的代理环境变量（token 短时轮换）不随进程更新；守护进程的环境在启动时冻结，此后永不刷新。凭据过期只能靠新进程获得新环境，平台不会向运行中的进程推送新凭据。
- **已确认**（`~/docs/chat/scheduling-and-watching.md`，“Recovery after replacement”）：“Custom programs need a startup path that restores their prerequisites after replacement. Persistent unit files and Restart settings alone do not establish that path.” 持久化的单元文件与 Restart 设置本身不构成恢复路径。

### 3.3 一个关键区分：文件存活 ≠ 服务自启

- **已确认**（实测，见 §4）：`~/.config/systemd/user/local-runner.service` 文件在重启后仍在，但服务并未随之启动——文件持久化与服务监督是两回事，不得混淆。

---

## 4. 平台是否提供正式的“长期运行进程”托管

- **未发现**（文档检索）：`~/docs/` 全文检索 `long-running`、`linger`、`survive`、`persistent`、`replacement`，除 `~/docs/chat/scheduling-and-watching.md` 的“Services in this runtime”一节外，没有任何面向用户的“长期运行进程托管”服务或 API 文档。结论标注为“未发现”，而非确认平台绝对没有——检索范围限于本地文档，未向平台方求证。
- **已确认**（`~/docs/chat/scheduling-and-watching.md`，“Services in this runtime”）：文档把 guest systemd 列为监督需要持续运行的程序的机制——“systemd services supervise programs that need to remain running, such as stream listeners, collectors, or local servers. Use the runtime's guest systemd when a sequence of independent checks cannot do the job.” 但同一节明确限定：
  - “The guest has systemd but boots a minimal `default.target`, not the usual `multi-user.target` or a login session.”
  - “Use a user service only when its manager, configuration lookup, runtime directory, bus, and startup after replacement are established.”
  - “Do not assume lingering works or use host operator facilities.”
  - “A tool's environment variables do not establish the manager's environment.”
- **已确认**（实测，`ps -p 1` 与 `systemctl is-system-running`）：PID 1 是 systemd 255，系统管理器状态为 `running`，`systemctl get-default` 返回 `default.target`。系统级 systemd 在工作。
- **已确认**（实测，`systemctl --user` 系列命令）：全部失败，`Failed to connect to bus: No medium found`；`loginctl show-user hatch` 无输出；`ps` 中无 `systemd --user` 进程；无 user bus。**用户管理器在当前 VM 中根本没有运行。**
- **已确认**（实测，单元文件内容）：`~/.config/systemd/user/local-runner.service` 内容为 `[Install] WantedBy=default.target`、`Restart=on-failure`、`RestartSec=10`、`ExecStart=/usr/bin/python3 %h/workspace/local_runner/watchdog.py`——文件本身符合文档要求（绝对路径、home 下持久化、`Restart` 策略），但因用户管理器不存在，它在 11:10 重启后从未被激活，守护不是由它拉起的。
- **结论（已确认）**：文档上存在 guest systemd 监督这一机制，但在本 VM 的实测状态下，用户级 systemd 监督**不可用**（无 manager、无 bus、无 lingering 证据）。除 cron、hook 与上述 systemd 文档外，没有发现其他面向用户的长期进程托管。平台自身后台循环（`~/docs/self_improvement.md` 的记忆/梦境/技能评审）证明平台能调度 agent 工作，不证明用户程序能获得进程托管。

---

## 5. 三种中断：平台层能恢复什么、不能恢复什么

### 5.1 守护死亡（无 VM 重启）

- **已确认**（P1-01A 报告 §5，本轮引用）：守护最后存活观测约 12:56（watchdog 1983 / runner 1985），13:19 实查已死亡；`watchdog.log` 最后写入 11:11:56，无退出行；死因未确认（dmesg 无 OOM 记录，但 dmesg 在本 VM 内可能受限；可用内存当时已降至 673M）。
- **已确认**（`cron.runs` 13:46 运行 + 2026-11-30 14:00 实查）：13:46 巡检 `succeeded`，守护恢复为 watchdog 57516 / runner 57517，pending 4。平台层本身没有做任何恢复；恢复动作是巡检 worker 执行 `control_pipeline ensure_alive`（即运行 `start_daemon.sh`）完成的。
- **已确认**：平台不能恢复的内容：死亡进程的内存状态、未写入磁盘的中间结果、死亡前正在进行的模型调用（调用方需自行按检查点重做）。`reconcile_after_restart`（running 任务回滚为 pending）是 local_runner 自身代码，不是平台能力。
- **推测**：死亡到恢复的间隔等于“死亡时刻到下一次巡检触发”的距离（本次最长约 50 分钟：12:56 存活 → 13:46 恢复）。缩短巡检间隔可缩短该间隔，但不能消除。

### 5.2 VM 重启

- **已确认**（P1-01A 报告 §5 与 §1.5 运行记录）：11:10 VM 重启；进程全灭、/etc 丢失、systemd 单元丢失；但 cron 调度器、home 存储、任务定义全部存活，11:46 与 13:46 巡检按时触发；11:11 巡检经 `start_daemon.sh` 拉起守护。
- **已确认**：平台恢复了调度本身（调度器在 VM 替换后继续工作），没有恢复 VM 内的任何进程——进程恢复必须由巡检这类显式启动路径完成。文档原话（`~/docs/chat/scheduling-and-watching.md`）：“Persistent unit files and Restart settings alone do not establish that path.” 单元文件在、Restart 写了，不等于重启后服务会起来；本轮实测正是如此。
- **未核实**：11:10 重启的原因（平台维护、资源回收或其他）无记录。

### 5.3 代理凭据过期

- **已确认**（P1-01A 报告 §4 修正，本轮引用）：守护进程的环境在启动时冻结；运行时注入的代理变量会轮换，守护收不到轮换后的值；变量名差（如多一个 `JARVIS_TRACE_CONTEXT`）只证明环境变过，**不证明 token 值变化或已经失效**；不得提取、比较或复制凭据值来证明环境变化。
- **已确认**（`~/docs/chat/scheduling-and-watching.md` 与 hooks schema 的环境说明）：工具进程的环境变量不构成管理器的环境；hook 脚本明确没有 secrets 或 connector 凭据。每次 cron 运行都是新的 worker 进程，带运行时注入的新鲜环境——这是巡检 worker 能用新 token 拉起新守护的原因。
- **未发现**（文档检索）：平台没有正式提供的凭据刷新机制（in-place 刷新代理 token 的接口、hook 或文档化流程）。标注为“未发现”，未向平台方求证。
- **已确认**（代码级缓解，非平台能力）：local_runner 提交 `da865dc`（P1-01A §3）把 407 映射为独立的 `PROXY_AUTH_ERROR`，代理故障时阻塞任务并留证据，不再跨模型互备烧额度。这是应用层对平台无刷新机制的补偿，不是平台恢复了凭据。

---

## 6. 模式 A / B / C 对照表

| 维度 | A：常驻编排器 | B：周期唤醒式编排 | C：混合模式 |
|---|---|---|---|
| 平台是否提供托管 | 否。无用户进程托管服务；guest 用户 systemd 管理器未运行（§4 实测） | 是。cron 是平台正式机制，调度器跨 VM 重启存活（§1.5 实测） | 部分。常驻部分无托管，恢复部分靠 cron（即现有 local-runner 形态） |
| 进程死亡后恢复 | 无自动恢复；只能等下次巡检（本次间隔最长约 50 分钟） | 不适用——每次唤醒都是新进程 | 靠巡检 `ensure_alive`（13:46 实测恢复） |
| VM 重启后恢复 | 进程全灭，需巡检拉起；用户 systemd 单元未自启（§4 实测） | 调度与定义存活，下次触发照常（11:46、13:46 实测） | 同 A 的恢复路径 |
| 单次连续工作上限 | 理论上无限（只要进程不死），实际受内存与死亡率制约 | **86400 秒（24 小时）**有效超时上限（§1.3）；超时运行可能无任何消息 | 常驻部分无限（同 A），唤醒部分 24 小时 |
| 唤醒频率 | 不适用 | 间隔示例包含 5m；最小间隔文档未明确（未核实）。本部署巡检为 2h，运行记录显示间隔稳定 | 巡检间隔决定恢复延迟 |
| 重复启动防护 | 无平台防护；需应用层互斥（如 flock，local_runner 已有） | 默认只保留最新一次排队 occurrence（`catchup: latest`）；旧 occurrence 可被取消 | 同 A + 同 B |
| 失败重试 | 无 | 失败不自动重试（max_retries 默认 0）；下次调度时间是重试点；worker 未完成不重试 | 同 B |
| 代理凭据 | 进程环境冻结，过期后无刷新；只能重启进程 | 每次唤醒都是新进程，带新鲜注入环境 | 常驻进程过期，唤醒时拉起的新进程新鲜 |
| 调度成本 | 无额外调度动作，成本在进程本身 | 每次唤醒是一次完整 agent worker；定时本身未见按次计费说明（未核实是否计入用户用量） | 两者之和 |
| 连续性前提 | 进程永不死——**实测已被证伪**（11:10 重启、13:19 死亡） | 全部状态必须在 home/SQLite/文件里，可跨运行恢复；每次唤醒须从精简检查点重建上下文 | 连续性最终仍由持久化状态 + 唤醒保证，常驻只是加速 |
| 结论 | **不可行作为唯一连续性机制** | **唯一有平台实证支撑的连续性机制** | **当前实际运行的形态，也是证据支持的形态** |

---

## 7. 未核实清单

1. cron 间隔的最小值。schema 示例包含 `5m`，但未见文档化的下限；未测试更短间隔是否被接受。
2. VM 在触发时刻宕机时，错过的一次触发是被丢弃还是按 `catchup: "latest"` 补跑一次。`catchup: "latest"` 的字面含义支持后者，但未做受控测试。
3. cron worker 运行是否计入用户的 Muse 用量额度；定时任务本身有无平台侧费用。订阅文档只说用量按计划刷新，未提及 scheduled runs 的计量方式。
4. `loginctl enable-linger` + 用户管理器能否让 guest 用户 systemd 单元在替换后自启。未测试；文档明确警告不要假定 lingering 可用。
5. 11:10 VM 重启的原因；13:19 守护死亡的原因（dmesg 无 OOM 记录，但 dmesg 在本 VM 内可能受限；内存压力是嫌疑之一，未证实）。
6. 运行中 Muse 重启时，运行“在安全时恢复”的具体机制：恢复的是 agent 上下文，还是仅重新排队一次新的运行。文档只说 “resumes when it safely can”，未说明恢复粒度。
7. hook 轮询在 VM 替换后是否与 cron 一样继续工作。本部署无任何 hook，无从观测；目录结构（`~/hooks/definitions/` 等）自 2025-11-25 创建后一直为空。
8. 平台是否正式提供凭据刷新机制：本地文档检索未发现，未向平台方求证，不得当作“平台绝对没有”。
9. 单次 cron 运行内部，若 agent 上下文耗尽或会话中断，平台是否提供上下文续接；未见文档说明。现有证据只支持“新运行从持久化文件恢复”，不支持“上下文自动续接”。
