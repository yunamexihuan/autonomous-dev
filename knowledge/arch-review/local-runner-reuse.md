# local_runner 复用价值审计：离“自主开发系统”有多远

- 审计对象：`~/workspace/local_runner/`（runner.py 1440 行、llm_clients.py 817 行、db.py 206 行、mcp_server.py 315 行、watchdog.py 90 行、envcheck.py 113 行、config.json）
- 审计方式：只读。读了上述全部源码的关键路径与 db schema；抽查了 test_p0_03.py、test_p0_04.py、test_p0_05_env.py、test_p1_01a_proxy.py 的类名、测试名与断言主题；跑了一个针对性测试（test_p1_01a_proxy.test_a，OK）确认树的状态，未跑全量套件。
- 已知基线（以对话上下文为准）：141 项测试全过；P0-05 envcheck 预检、GLM 次数锁清理、407 修复（commit `da865dc`）已落地。
- 标注约定：**已确认** = 代码或实测证据；**推测** = 由证据合理推出但无直接观测；**未核实** = 未能取得证据。行号均为本次审计时点的行号。

---

## 1. 结论总览

**不需要完整重写 runner.py。现有 local_runner 距离“自主开发系统”大约是“一层循环 + 三张新状态 + 四处小改”的距离，而不是一次重构。**

已确认的复用基础很扎实：SQLite 状态持久化（db.py，6 次迁移）、单项目互斥（DB 唯一索引 + 激活检查）、预算预留与熔断（llm_clients.py）、任务依赖与重规划（runner.py）、失败证据（tasks.last_evidence）、环境预检（envcheck.py）、守护监督（watchdog.py），以及 141 项回归测试把这些安全属性钉住了。**这些都不应推翻。**

但现有系统是为“有人值守的无人值守窗口”设计的，不是为“数天无人在线”设计的。最关键的三个缺口（全部已确认）：

1. **没有 Reviewer 角色，也没有“足够好就停”的独立判断。** 唯一的评价者是 L1 审计（runner.py:663），它只审 diff、不审目标达成，且小 diff（≤30 行、无测试文件）直接跳过（runner.py:660）；完成信号是规划器的 ALL_DONE 声明 + 四条确定性门禁（runner.py _plan 内），不是独立评价。Builder 自己（经由规划器）宣告完成，无人从目标角度说“够了”。
2. **无人值守窗口已经过期，且没有替代的自主模式。** `config.json` 的 `unattended_until` 是 `2026-11-30T08:00:00+08:00`，以当前时间（11-30 15:20 CST）为准已过期；`unattended()`（runner.py:61）返回 False，于是任何任务在 3 次尝试后都不走 Astra 裁决、直接 blocked 等人（runner.py:599）。任何 blocked 任务、任何预算耗尽、任何 pause 都只等人来 `resolve_blocked` / resume。**今天的系统在无人在线超过一天时必然停在第一个需要人类的点上。**
3. **没有任务内检查点与恢复简报。** 任务是原子的：做到一半崩溃就整段重做（reconcile_after_restart，runner.py:1160）；每次模型调用都重读完整 GOAL.md + ARCHITECTURE.md（llm_clients.py:606-610），规划还附上无上限的 git diff（runner.py:884）；成功验收的证据根本不写入 DB（persist_task_evidence 只在两条错误路径调用，runner.py:519/569）。新模型恢复工作时没有一条“精简、真实、可追溯”的状态可读，必须自己拼凑。

执行环境的结论不在本次审计范围内（P1-01 之二已定：当前 VM 不具备生产执行资格，应定位为临时节点），但审计确认：**执行环境问题与编排器问题是两件事**——编排器逻辑可以在现有 VM 上改、测、验证，执行环境（V3e 沙箱或独立节点）是另一条线。不要把两者绑成一次大重构。

---

## 2. 角色映射表：Builder / Reviewer / Orchestrator

| 角色 | 职责（按候选架构） | 现状 | 位置 |
|---|---|---|---|
| Orchestrator：持久化目标 | 项目目标落盘 | **已有**：GOAL.md 文件 + projects.goal_path（db.py）；register_project 写 GOAL.md 并提交（mcp_server.py:27-39, 113-151） | mcp_server.py |
| Orchestrator：保存施工状态与检查点 | 状态机、检查点 | **部分已有**：projects/tasks/events/model_health/progress_watch/project_ops/task_replacements/task_deps（db.py 全表）；但**没有检查点概念**——任务只有 pending/running/blocked/done/skipped 五态，无任务内进度；无“项目简报”单点 | db.py、runner.py finish() :400 |
| Orchestrator：调用 Builder/Reviewer/工具 | 调度循环 | **已有（Builder 侧）**：main() 循环 + dispatch_project()（runner.py:1419, 1331）；**缺失（Reviewer 侧）**：循环里没有 review 阶段 | runner.py |
| Orchestrator：模型路由 | 路由与互备 | **已有**：run_coder() / opencode_code()（runner.py:317, 285）、audit()（llm_clients.py:788）、FAILOVER_ELIGIBLE（llm_clients.py:263） | runner.py、llm_clients.py |
| Orchestrator：预算、权限、超时、重试控制 | 硬约束 | **已有且强**：预算预留（llm_clients.py:605 起）、BUDGET_EXCEEDED（:643）、L2 子预算（:654）、重试上限、熔断（见 §3）、allowed_files 契约（llm_clients.py contract()）、env_requires 预检（envcheck.py） | llm_clients.py、envcheck.py |
| Orchestrator：防重复施工 | 幂等与去重 | **部分已有**：单项目互斥（db.py 唯一索引 + mcp_server.py:41 激活检查）、任务去重（_plan 内 existing_live，runner.py _plan）、替换 1:1（task_replacements）；**缺失**：同一任务重复执行无去重键（见 §5 场景 J） | db.py、runner.py |
| Orchestrator：中断后恢复 | 重启恢复 | **部分已有**：watchdog 1 秒重拉 runner（watchdog.py supervise）、main() 启动时 reap_group + reconcile_after_restart（runner.py:1419-1426, 1160）；**缺失**：见 §5 场景 E/F/G/J | watchdog.py、runner.py |
| Orchestrator：保存产物与验收证据 | 证据链 | **部分已有**：失败证据写 tasks.last_evidence（runner.py:391, 519, 569）、事件表、commit_sha（finish()）；**缺失**：成功验收的证据不写入 DB（见 §4 第 8 项） | runner.py、mcp_server.py:193 |
| Orchestrator：强制停止条件 | 熔断与停止 | **已有四种熔断**（见 §3），但全部以“暂停等人”为终点，没有“自主恢复”路径 | runner.py、llm_clients.py:117 |
| Builder：理解目标、调查代码 | 需求理解 | **部分已有**：规划器 _plan() 读 diff + 待办 + 指导做批次规划（runner.py:828）；但 Builder 本人（task() 内的 coder）只拿到固定 prompt + GOAL.md/ARCHITECTURE.md 全文，没有“调查—计划—执行”的自主循环：任务在插入时已定死 prompt，执行中不能改计划（除 arbiter narrow 外） | runner.py _plan、task() :458 |
| Builder：制定与调整施工计划 | 计划权 | **缺失**：计划只由 _plan() 在“队列为空时”制定（dispatch_project 施工优先，runner.py:1331）；Builder 在任务执行中不能发起重规划，只能等 arbiter 或等人 resolve_blocked replan | runner.py |
| Builder：修改代码、执行工具、修复验收问题 | 施工本体 | **已有**：run_coder + opencode_code + apply_patch + verify 循环 + 重试（runner.py:285-356, 458-715） | runner.py |
| Builder：根据新证据调整方案 | 自适应 | **弱**：重试时把上轮错误（detail）追加进 prompt；verify 失败 2 次后走 arbiter；除此之外无方案调整机制 | runner.py task() |
| Reviewer：核查实际产物 | 独立评价 | **部分已有，形态不对**：L1 audit（runner.py:663）审 diff 给 PASS/FAIL + cheating_detected（verdict()，runner.py:53），但它在 Builder 流程内部被调用、不是独立阶段；且 ≤30 行 diff 直接跳过（runner.py:660） | runner.py、llm_clients.py:788 |
| Reviewer：区分阻塞与非必要优化 | 交付判断 | **缺失**：没有“必须修 / 可接受 / 不值得优化”的三分类判断；L1 只有 PASS/FAIL 二值；ALL_DONE 门禁是确定性规则（有 done 任务、无未完成、无未解决 skipped、证据新鲜），不是价值判断 | runner.py _plan |
| Reviewer：决定继续还是接受 | 停止判断 | **缺失**：完成信号是规划器自己的 ALL_DONE 声明；没有任何角色能独立说“够了，停” | runner.py _plan |
| Reviewer：审查测试与构建证据 | 证据审查 | **弱**：L1 只看 diff 文本，不读测试输出；verify 退出码是唯一的客观证据，且成功时的证据不落盘 | runner.py:655-700 |

**混在一起的模块（已确认）：**

- **runner.py（1440 行）是最大的混合体**：编排（main/dispatch/fuse/plan）、Builder（run_coder/opencode_code/apply_patch）、Reviewer 调用（L1、arbiter、scope_ok）、Git 操作（git/rollback/changes）、安全策略（allowed_files、redlines）全在一个文件。不是不能工作——141 项测试证明它工作——但加 Reviewer 阶段时若继续往里塞，文件会更难推理。最小改动原则：**新角色加新函数、不拆文件**（见 §6），只有当 Reviewer 协议稳定后才考虑抽模块。
- **llm_clients.py 混合传输与策略**：request() 是纯传输；但 _call_inner 同时做预算预留、熔断检查、错误分类、冷却写入、预留释放；audit() 同时是“评价者调用入口”和“互备循环”。策略（FAILOVER_ELIGIBLE、BACKOFF、effective_caps）与传输耦合在一个类里。复用时可保留，但新增的 Reviewer 调用应走同一 Clients.call()，不要另起传输。
- **mcp_server.py 混合控制面与激活策略**：6 个 MCP 工具 + activate_project 的准入策略 + write_goal 的 Git 提交。控制面本身很薄，可直接复用；激活策略（activation_blockers，mcp_server.py:41）是单项目互斥的核心，不动。
- **干净的模块（不动）**：db.py（只有 schema + 迁移）、envcheck.py（纯确定性预检）、watchdog.py（纯监督循环）。

---

## 3. 重复的审计与重试机制分析

| 机制 | 位置 | 作用（不可替代的部分） | 是否重复 | 处置建议 |
|---|---|---|---|---|
| L1 audit（diff 审计） | runner.py:659-690、llm_clients.py:788 audit()、verdict() runner.py:53 | 唯一审“代码质量与作弊”的关口；1 次拒绝→重试并带 issues，2 次拒绝→blocked。输出是结构化 verdict（PASS/FAIL、cheating_detected、issues） | 不重复，但覆盖不全 | **保留**。补两点：小 diff 也应有轻量审计或明确记录“跳过原因”；verdict 应结构化持久化（见 §6），不要只留在 last_error 里 |
| scope_ok（越界判定） | runner.py:356 | 决定 out-of-scope 文件能否自动并入 allowed_files；是“范围变更”的裁决，不是质量审计 | 不重复 | **保留**。注意它是一次额外的模型调用（scope-judge），失败模式未被测试充分覆盖（仅 test_p0_03 test_scope_ok_chain_order 覆盖调用顺序） |
| arbiter（Sol/Astra 最终裁决） | runner.py:121 arbitrate()、:83 arbiter_decision()、task() :593-620 | 任务 3 次尝试失败后的最后一招：fix（给突破计划再试一次）/narrow（缩范围）/skip（放弃）。Astra 门禁极严：环境故障拒绝、L1 重复拒绝不触发、终身只用一次（astra_used 不重置，mcp_server.py resolve_blocked 注释） | 不重复，但与 L1 的终点重叠 | **保留，不扩大**（用户已定 Astra 不因 Reviewer 而扩大）。注意：arbiter 的 fix 计划只存在内存 detail 变量里，进程死则丢（见 §5 L）；narrow 是唯一能改任务定义的执行中调整，应保留为 Builder 调整方案的出口之一 |
| structured() JSON 重试 | llm_clients.py:465（2 次） | 只修“模型输出不是合法 JSON”的格式问题，不重试传输失败、不重试业务失败 | 不重复（常被误认为重试机制） | **保留**。它不消耗 planning attempt（reserve 在它之前），不触发互备 |
| dispatch fuse（3 次派发失败→暂停） | runner.py dispatch_project() 异常分支（~1400-1415）、config max_task_dispatch_failures=3 | 捕捉“任务根本派不出去”（脏仓库、预算拒绝、锁、未知异常）这类 dispatch 层故障；与“任务执行失败”不在同一层 | 不重复 | **保留**。注意 407 修复后代理故障不再走这条路（task() 内直接 env_blocked），这是对的——dispatch fuse 不应为环境故障背锅 |
| progress fuse（$0.50 无进展花费→暂停） | llm_clients.py:117 check_progress_fuse()、runner.py:1142 progress_check()、progress_watch 表 | 唯一按“花钱无产出”计量的熔断；窗口按“上次进展”算、跨 UTC 日、跨重启；productive plan 也算进展 | 不重复 | **保留，但阈值需随自主模式调整**（见 §7）。注意它只计量 OpenCode 花费，Codex 路径（Sol）完全绕过预算（effective_caps docstring，llm_clients.py:25-52），Sol -heavy 的项目 fuse 永远不触发——这是成本盲区，不是 fuse 本身的问题 |
| output fuse（连续 2 次无产出规划→暂停） | runner.py _record_plan_attempt() :775、max_plan_no_output_streak=2 | 唯一针对“规划空转”的熔断；transport 失败不计入 streak（只耗 attempt） | 不重复 | **保留**。与 progress fuse 的区别：output fuse 不看钱、只看规划是否产出任务；两者各守一条线 |
| max_consecutive_blocked（连续 3 个 blocked→项目 blocked） | runner.py finish() :400-456、config max_consecutive_blocked=3 | 项目级“连续失败”熔断；blocked_total 是历史计数、consecutive_blocked 是 streak；显式 resolve 可清 streak（除非有 fuse_reason） | 与 dispatch fuse 部分重叠 | **保留**。重叠是表面的：dispatch fuse 统计“派发异常”，consecutive_blocked 统计“任务以 blocked 终结”（含 verify 失败、L1 双拒、环境阻塞）。两者可以同时存在，但恢复语义应统一（见 §6：resume 路径） |
| codex_retries（任务内 2 次重试） | runner.py task() :593 | 任务内 verify 失败 / L1 拒绝的重试预算；3 次尝试后走 arbiter 或 blocked | 不重复 | **保留**。注意：transport 失败（模型调用抛错）不消耗它——task() 的 except Failure 分支直接回 pending/重抛，不经过重试计数。这是正确的（重试预算只应为“代码不行”买单），自主模式下保持 |
| dispatch_failures（任务派发失败计数） | tasks.dispatch_failures（db.py v3 迁移）、runner.py dispatch_project() | 与 codex_retries 不同层：记录 task() 抛异常的次数 | 不重复 | **保留**。注意 finish() 会把它清零（runner.py:414），所以它是“连续派发失败”计数，不是累计 |
| resolve_retries（手动重开 2 次） | tasks.resolve_retries、mcp_server.py:229 resolve_blocked()、config max_resolve_retries=2 | 同一 acceptance 失败不许无限原样重试；超限后只许 replan 或 skip | 不重复 | **保留**。自主模式下需要一条“系统自主 replan”的出路，否则 resolve_retries 耗尽后只能等人（见 §6） |
| model_health 冷却（BACKOFF 300/900/1800/3600） | llm_clients.py:22 BACKOFF、:776 写入、:490 cooldown()、runner.py:1136 codex_cooldown_remaining() | 429 的退避 + main() 空闲 sleep 的驱动（只看 Sol/Astra 两模型） | 机制不重复，但**写入条件过宽** | **保留机制，收紧写入条件**：现在任何错误都写冷却行（407 除外，da865dc 已修），字段名还是 consecutive_429——AUTH_ERROR、REGION_GATE 这类永久错误也会让模型冷却 300 秒以上，且 main() 的 sleep 只看 Sol/Astra，Go 侧冷却不影响循环节奏（P1-01 之三已指出）。建议：只对 FAILOVER_ELIGIBLE 的错误写冷却行；其余错误只记 last_error 不设冷却。改动约 5 行，有测试覆盖（test_p1_01a_proxy test_d 钉住了 407 不写冷却；同类测试可推广） |

**结论**：没有哪两个机制是纯粹重复、可以简单删除的。真正的冗余不在机制数量，而在**四个暂停原因共用一个 paused 状态和一个 status_reason 字符串**——dispatch fuse、progress fuse、output fuse、consecutive_blocked、stall 诊断、预算耗尽、规划耗尽，七种原因都落到同一个 `status='paused'` + 一句 reason 上，恢复时无法区分“天亮了自动好”（预算日切）与“必须人来修”（死锁）。自主模式最需要的不是删机制，而是**给暂停原因分级**（可自愈 / 需重规划 / 需人类），见 §6。

---

## 4. 项目记忆逐项评估：SQLite + Git + GOAL.md + ARCHITECTURE.md + 任务证据

评估标准：新模型能否**只读精简状态**恢复工作，而不必重读完整历史。现状是：数据都在，但没有“简报”这一层；每次调用都重读全文。

| # | 记忆项 | 能否承担 | 现状与缺口 |
|---|---|---|---|
| 1 | 原始目标与当前交付标准 | **部分能** | 原始目标在 GOAL.md（5 段式，注册时写入、git 提交，mcp_server.py:27-39）；但**交付标准是散的**：一部分在 GOAL.md，一部分在各任务的 verify_cmd，一部分在 _plan 的 ALL_DONE 四条确定性门禁里。GOAL.md 从不由循环更新（只有手动 update_goal，mcp_server.py:304）。缺：一个“当前交付标准”字段（例如：哪些验收已通过、哪些是已知限制），以及 GOAL.md 随进展更新的规则 |
| 2 | 已确认的需求及重要约束 | **部分能** | 约束存在三处：GOAL.md 正文、任务 prompt、allowed_files；redlines 由 goal_redlines() 从 GOAL.md 派生（runner.py:172-217，hard_forbidden :217）。缺：没有独立的“约束清单”记录；redlines 是字符串匹配派生，不是结构化约束；新模型要理解约束必须读完整 GOAL.md |
| 3 | 当前施工阶段 | **不能直接承担** | 没有 phase/stage 字段。可推导：pending/done/blocked 计数 + last_audited_sha + plan 计数器，但“进行到哪一步”是推导出来的，不是记录下来的。缺：一个 projects.phase（或等价的派生简报字段），例如 `building/reviewing/blocked-on-env/waiting-budget/done` |
| 4 | 已完成的实际成果 | **能** | tasks.status='done' + commit_sha（finish()，runner.py:400）+ Git 历史。任务到提交的链接是完整的。注意：commit_sha 只在 done 时写；进行中的提交不记录（见 §5 J） |
| 5 | 当前正在解决的问题 | **部分能** | tasks.status='running' + last_error（单行文本，会被覆盖）。只有一个任务能 running（单项目互斥），所以“当前问题”就是 running 任务的 last_error。缺：last_error 是扁平字符串，无结构、无历史——上一个问题的上下文只在 events 里 |
| 6 | 尚未解决的阻塞 | **能（覆盖最好的一项）** | tasks.status='blocked' + last_error + last_evidence（JSON，runner.py:391）+ get_blocked_details（mcp_server.py:193）。证据结构完整（stage/command/exit_code/stdout_tail/stderr_tail/out_of_scope_files） |
| 7 | 重要技术决策及依据 | **弱** | ARCHITECTURE.md（≤1500 字符，_plan 生成或 local_architecture 兜底，runner.py:903-911）是代码摘要，不是决策记录；arbiter 决定只记为 events 的 arbiter 阶段摘要；规划方向（ON_TRACK/REPAIR/ALL_DONE）只记为 plan 事件。缺：决策日志（ADR 形态，哪怕只是一张表：决策/依据/时间/替代方案） |
| 8 | 最近一次有效验收结果 | **不能** | **最明确的缺口**：persist_task_evidence 只在两条错误路径调用（scope violation runner.py:519、verify 失败 :569），成功路径不写任何证据；verify 的标准输出只在 logs/verify.log（2MB 轮转，watchdog.py 日志段），不在 DB。L1 的 verdict 也不持久化（只在 FAIL 时把 issues 写进 last_error，runner.py:680）。所以“上次验收怎么过的”在 DB 里查不到，只能翻日志文件。缺：done 任务的验收证据行（verify 退出码、关键测试数、L1 verdict） |
| 9 | 最近一次 Reviewer 意见 | **不能（结构化）** | L1 的 issues 只在 FAIL 时进 last_error（会被下一次覆盖）；arbiter 决定只记为事件摘要。没有 `last_review` 字段，没有 reviewer 意见表。缺：结构化存储最近一次评价（verdict/issues/是否继续/继续目标/接受依据），这正是第八节要求的最小交互协议的落点 |
| 10 | 当前代码版本 | **能** | Git HEAD 是真源；projects.last_audited_sha 记录上次 L2 审计过的 HEAD（runner.py:899, 918）；tasks.commit_sha 记录每个 done 任务的提交。链路完整 |
| 11 | 下一步行动 | **部分能** | 队列层面能：pending 任务按 (created_at, batch_id, seq) + task_deps 决定下一个（dispatch_project，runner.py:1331）。但“项目下一步”在 blocked/pause 时没有答案——只有 status_reason/fuse_reason 一句话。缺：pause 原因分级 + 恢复动作（自愈 / 重规划 / 等人类） |
| 12 | 已消耗预算及剩余预算 | **能（覆盖最好的一项）** | events 的 list_cost/reserved_cost + COMMITTED_COST_SQL 单一可信表达式（llm_clients.py:77）+ effective_caps()（:25，含次日扣透支）+ progress_watch 基线。剩余 = 上限 − committed，现算即可。**但有一个盲区**：Codex 路径（Sol/Astra）完全绕过 OpenCode 预算（effective_caps docstring 明确写了），Sol 的花费在系统里不可见，只能靠外部 Codex 额度——自主模式下 Sol 是主力救火模型，这个盲区需要显式标注，不能假装预算全覆盖 |

**关于“不必重读完整历史”（已确认的问题）**：今天每次模型调用都把完整 GOAL.md + 完整 ARCHITECTURE.md 塞进 prompt（llm_clients.py:606-610），规划调用还附上从 last_audited_sha 到 HEAD 的**无上限 git diff**（runner.py:884），L1 审计附上完整的 `git diff --cached`（runner.py:662）。项目越大、历史越长，每次调用的输入就越长——这正是上下文耗尽的加速器。解决不需要新存储：**一个只读的 resume-brief 查询**（见 §6）就能从现有表中拼出精简状态（目标摘要、阶段、最近 done、当前阻塞、最近评价、预算、下一步），新模型先读简报、按需再读全文。缺的是这个查询和“简报优先”的调用约定，不是缺数据。

**events 表无索引（已确认）**：整个 schema 唯一的索引是 one_active_project（db.py v3 迁移）。events 表（审计恢复的主力）没有任何索引；当前规模（数百行）全表扫描无感，但 resume-brief 按 (project_id, stage) 查最近事件时应补一个复合索引，否则多天运行后每次简报都要扫全表。这是 1 行迁移。

---

## 5. 场景 A–M 覆盖表：跨天连续性

| 场景 | 现有代码已覆盖什么 | 缺什么 | 评级 |
|---|---|---|---|
| A. 模型上下文耗尽 | 调用是无状态的：单次 Clients.call 失败只影响该次尝试；transport 失败不消耗 codex_retries（task() 的 except Failure 分支不经过重试计数）；failover 换模型重做（FAILOVER_ELIGIBLE，llm_clients.py:263） | **任务内无检查点**：diff 要么完整应用、要么没有；做到一半的思考、中间结论只存在模型上下文里，丢了就得重做。没有 Builder 工作笔记（journal） | 部分 |
| B. 模型会话中断 | 同 A：编排器不持有模型会话状态，每次调用独立；SQLite 是唯一状态源，进程外无会话可丢 | 无（编排层）。缺的只是 A 的 Builder 笔记 | 已覆盖 |
| C. 429 / 额度耗尽 | 429 → RATE_LIMITED → 互备 + model_health 冷却 BACKOFF（llm_clients.py:22, 776）；main() 空闲 sleep 最长 3600 秒（runner.py:1419-1440）；预算上限调用前拦截（llm_clients.py:643） | 不区分“429 歇 5 分钟”与“额度用到明天”：冷却到期后继续试，试满 3 次派发失败就暂停等人；**没有“等到次日自动恢复”的调度** | 部分 |
| D. OpenCode 当日预算耗尽 | BUDGET_EXCEEDED → task() 抛错 → dispatch_failures → 3 次后项目暂停（runner.py dispatch_project 异常分支）；次日 effective_caps() 会扣掉昨日透支重算上限（llm_clients.py:25） | **暂停后无人自动恢复**：main() 只派发 status='active' 的项目，paused 项目永不自动醒。缺：日切后对“预算原因暂停”的项目自动 resume（只限自主模式、只限预算类原因） | 部分 |
| E. 编排器进程死亡 | watchdog 1 秒重拉 runner（watchdog.py supervise）；main() 启动时 reap_group() + reconcile_after_restart()（runner.py:1419-1426, 1160）；运行任务回 pending、孤儿预留标确定性 | 无 crash-loop 熔断：确定性崩溃（如 DB 损坏）的 runner 会被每秒重拉、无限循环；reconcile 丢弃未提交工作且无 base SHA（见 J） | 部分 |
| F. watchdog 死亡 | systemd 单元优先（start_daemon.sh），但单元随 VM 重启丢失（P0-05 §6 已确认）；兜底是 2 小时巡检的 ensure_alive（mcp_server.py:280）；2026-11-30 两次真实恢复（11:10 重启后 11:11 拉起；13:19 死亡后 13:46 拉起）证明路径可用 | 恢复延迟最长 2 小时；巡检自身失败无告警（11:47 那次失败无记录原因）；**边缘缺陷（推测，机制由代码确认、未实际观测）**：watchdog 死而 runner 活时，新 watchdog 会再起一个 runner，后者抢不到 runner.lock（main() 的 flock 无 try/except，runner.py:1419-1422）→ 每秒崩溃循环，直到旧 runner 退出 | 部分 |
| G. VM 重启 | /home/hatch 持久（btrfs），state.db 在其中；恢复靠巡检 ensure_alive（同 F）；reconcile 处理 running 任务 | 无开机钩子（无 cloud-init、无正式启动钩子，P0-05 §6）；/etc、systemd、apt 安装全丢；**unattended 窗口是墙钟时间**，重启后若已过期，arbiter 永久关闭（见 §1 第 2 点） | 部分 |
| H. 代理凭据过期 | P1-01A §3 已落地：407 单独映射为 PROXY_AUTH_ERROR（llm_clients.py:710, 729），不互备、不冷却、释放预留、/models 预检不再静默吞；任务立即 env_blocked（runner.py task() 代理分支）；恢复靠新 worker 环境拉起新守护 | **无主动探测**：只能等一次模型调用撞上 407 才发现；巡检不探 egress 健康（P1-01 之三 §4.1 设计未实施）；规划路径的代理故障仍消耗一次预留 attempt（P1-01A 已记录的边界） | 部分 |
| I. 编码任务做到一半 | 任务状态机 + reconcile：running 任务回 pending（runner.py:1160-1174）；已花的调用记在 events 里；codex_retries 不因此消耗 | **整段重做**：reconcile 用 `reset --hard HEAD`（rollback，runner.py:37）丢弃全部未提交工作；长任务在 90% 处崩溃要从 0 再来。缺：任务内检查点（按子步骤提交、或 Builder 笔记 + 续写 prompt）——这是多小时任务最大的浪费向量 | 部分 |
| J. 验收完成但状态尚未写入 DB | 窗口极小：git commit 与 finish() 是 task() 内相邻的两条语句（runner.py:682-683）；finish() 自身是事务（BEGIN IMMEDIATE…commit） | **Git 与 SQLite 之间无原子性**，且**无 base SHA 记录**：tasks 表没有任务起始 HEAD 字段（只有 done 时的 commit_sha）。进程若正好死在两条语句之间，reconcile 会把任务打回 pending 并 `reset --hard HEAD`——而 HEAD 已包含那次提交（reset 到 HEAD 不撤销提交），于是重跑时 coder 看到工作已做完、交不出 diff，opencode_code 以“无可用 diff”抛 PLATFORM_ERROR（runner.py:285-315），烧掉派发失败计数直至暂停；即使经 Sol 路径收敛，也会多花一次最贵的调用，且 commit_sha 指向一个空提交。**这是本次审计发现的最具体的恢复缺口**，修法见 §6（持久化 base_sha + reconcile 时的 orphan-commit 检测） | 缺 |
| K. Git 提交成功但交付状态未更新 | 同 J（commit_sha 只由 finish() 写）。ALL_DONE 的证据新鲜检查用“最后 done 任务的 commit_sha”（runner.py _plan 内）——孤儿提交的 SHA 从未被记录，验收证据链断 | 同 J | 缺 |
| L. Reviewer 已给意见但 Builder 未处理 | L1 FAIL 的 issues 经 detail 变量带入下一次重试（task() 循环内）；进程死后重启，task() 从 tasks.last_error 恢复 detail（runner.py:467 `detail = t["last_error"] or ""`）；arbiter narrow 的改动持久化为任务更新（runner.py:640-650）；arbiter skip 记为事件 | **arbiter fix 的突破计划只存在内存**：`detail = "Arbiter breakthrough plan:\n"+...`（runner.py:650）不写入任务行，只留一条 arbiter 事件摘要；进程死则丢。且今天根本没有 Reviewer 角色，只有 L1；“Reviewer 意见”本身没有结构化存储（见 §4 第 9 项） | 部分 |
| M. 长时间无人工在线 | 循环本身不需要人：main() 无限循环、fuse 自动暂停、watchdog 自动重拉 | **四处必须人类的卡点（全部已确认）**：① unattended 窗口已过期 → arbiter 关闭（runner.py:599）；② blocked 任务只等人 resolve_blocked（mcp_server.py:229），系统没有自主 replan 的出路（resolve_retries 耗尽后只剩 replan/skip，也要人点）；③ 预算/规划耗尽的 pause 无自动恢复（见 D）；④ 巡检失败本身无人发现（11:47）。**结论：今天的系统是“窗口内无人值守”，不是“数天无人在线”** | 缺 |

---

## 6. 最小改动清单（不重写 runner.py）

原则：新角色加新函数、不拆文件；状态加字段、不换存储；恢复加检测、不改主流程。141 项测试全部保留，新增测试只钉新行为。

### 6.1 db.py：一次迁移（v7），约 15 行

- `projects` 加 `autonomous_mode INTEGER DEFAULT 0`（替代墙钟式 `unattended_until`；只有该标志的项目才走自主恢复路径）、`phase TEXT`（当前阶段，派生值也可先由简报查询计算、后持久化）。
- `tasks` 加 `base_sha TEXT`（任务开始时的 HEAD，§5 J 的修复前提）、`last_verdict_json TEXT`（结构化 L1/Reviewer 意见，§4 第 9 项的落点）。
- `events` 加复合索引 `(project_id, stage, id)`（resume-brief 查询用；今天全表扫描，数百行无感，多天后需要）。
- 不动现有表、不改现有列语义；迁移沿用 db.py 现有的 user_version 模式。

### 6.2 runner.py：五处函数级改动 + 两个新函数

1. **`task()`：持久化 base_sha；成功验收写证据；arbiter-fix 落盘。** 开始时 `UPDATE tasks SET base_sha=<当前 HEAD>`；成功路径调用一次 `persist_task_evidence()`（verify 退出码 + 关键行数 + L1 verdict，补 §4 第 8 项的缺）；arbiter fix 的突破计划写入 `tasks.last_error` 而不只是内存 detail（补 §5 L）。
2. **`reconcile_after_restart()`：orphan-commit 检测。** 对每个回滚的 running 任务，比较当前 HEAD 与该任务的 base_sha：若 HEAD 已前进且前进部分未被任何 done 任务认领，不直接打回 pending 重做，而是把任务标为 blocked、last_error 写明“疑似已提交未记录，待核查”，并记事件；核查（diff 是否已含该任务目标）可由下一次 Reviewer 或一次确定性 diff 检查完成。修 §5 J/K 的核心，约 20 行。
3. **`dispatch_project()` + `main()`：暂停原因分级与自主恢复。** 恢复时只看 `status_reason`/`fuse_reason` 的原因分类：预算日切、L2 耗尽、规划耗尽 → 自主模式下日切后自动 resume（activate_project 已有重基线逻辑，mcp_server.py:63，可直接复用）；死锁、scope 违规、反复 L1 拒绝 → 保持等人。`unattended()` 的墙钟判断只保留为“人类窗口”，新增 `autonomous_mode` 判断作为 arbiter 与自主恢复的开关。约 30 行。
4. **`_plan()`：diff 截断 + Builder 可发起重规划。** 规划输入的 diff（runner.py:884）按字符数截断（只留最近 N 行/最近文件清单 + 摘要），防止长项目撑爆上下文；新增一个任务内信号（例如任务以特定结构化失败返回时）让 Builder 请求重规划，而不只依赖 resolve_blocked replan。约 15 行。
5. **新增 `reviewer()` 函数（约 60 行，复用现有件）**：在 `task()` 成功、verify 通过之后、commit 之前插入一次独立评价——调用现成的 `client.audit()` + `structured()` + `verdict()`，但 prompt 改为交付视角（目标差距、阻塞问题、可接受限制、是否继续、继续目标、接受依据，对应第八节的七字段协议），结果写入 `tasks.last_verdict_json` + events。L1 保持为 diff 门禁；Reviewer 是交付门禁。ALL_DONE 的判定改为“Reviewer 接受 + 四条确定性门禁”，不再由规划器单方面宣告。
6. **新增 `resume_brief(db, project_id)` 函数（约 40 行，只读）**：从现有表拼精简状态——GOAL.md 首段 + phase + 最近 done 任务（含 commit_sha）+ 当前 running/blocked（含 last_error/last_evidence）+ 最近 verdict + 预算（committed/上限/剩余）+ 下一步（下一个可领取任务）。Builder/Reviewer/Planner 的调用先读简报，按需再读全文（GOAL.md/ARCHITECTURE.md 全文只在 L2 规划时读）。这是 §4“不必重读完整历史”的落地。

### 6.3 llm_clients.py：两处小改

1. **`_call_inner()`：冷却写入收紧。** model_health 行只对 FAILOVER_ELIGIBLE 的错误写（407 已排除，da865dc）；AUTH/REGION/INVALID 这类永久错误只记 last_error、不设冷却。约 5 行。
2. **预算盲区标注**：Codex 路径绕过 OpenCode 预算是设计如此（effective_caps docstring），但 dashboard 应显式标注“Sol 花费不在此预算内”，避免自主模式下误以为预算全覆盖。约 3 行（get_dashboard 在 mcp_server.py，见下）。

### 6.4 mcp_server.py：两处

1. **`get_dashboard()`**：加三行——孤儿预留总额（`reserved_cost NOT NULL` 的和）、最近一次 verdict、autonomous_mode 与预算重置时间（UTC 午夜）。巡检靠这三行判断“是否自愈中”。
2. **`control_pipeline()`**：resume 时区分“自主恢复”（仅预算类原因、仅 autonomous_mode 项目）与“手动恢复”；后者行为不变。

### 6.5 watchdog.py + start_daemon.sh：两处小修

1. **watchdog.py `supervise()`：crash-loop 熔断 + 领养已存 runner。** runner 在 10 秒内退出累计 5 次则停止重拉并记事件（等巡检发现，而不是每秒空转）；启动前先试 runner.lock——若已被持有（旧 runner 还活着），只监督、不再起第二个 runner。修 §5 F 的边缘缺陷，约 15 行。
2. **start_daemon.sh**：不动（systemd 优先 + setsid 兜底已是正确分层）。

### 6.6 config.json：两处

- `unattended_until` 保留为人类窗口语义，新增 `autonomous_mode_default: false`（全局默认；单项目以 DB 字段为准）。
- 新增 `resume_brief_max_chars`（简报上限）与可选的 `progress_fuse_threshold_override`（见 §7）。

### 6.7 不需要做的事

- 不拆 runner.py、不抽新模块（除 resume_brief 可先放 runner.py 内）；不换 SQLite、不引入新存储；不常驻独立规划器（§7 另述）；不改预算上限（$5.00/$6.50/L2 $1.50）；不扩大 Astra；不恢复 GLM 次数锁；不碰执行环境（V3e/ssk 是另一条线）。

---

## 7. 其余问题的回答

### 7.1 是否需要独立规划器常驻？——不需要

_plan()（runner.py:828）+ reserve_plan_attempt（:737）+ _record_plan_attempt（:775）已经是一个按需规划器：批次 1–8 个任务、方向 ON_TRACK/REPAIR/ALL_DONE、attempt/round 双上限、output fuse、依赖迁移、替换 1:1 继承、ALL_DONE 四条确定性门禁。常驻一个规划器进程没有任何收益——规划是事件驱动的（队列空了才规划，dispatch_project 的施工优先是正确的），常驻只会多一个要监督、要恢复的进程。真正缺的三点都在 §6 里：Builder 可发起重规划（§6.2 第 4 点）、diff 截断、以及 L2 $1.50 子预算与 6 次 attempt 上限在规划大日是否先耗尽（未核实，需真实项目数据，见 §8）。

### 7.2 单项目互斥、预算预留、熔断、回滚、证据——自主模式下的瓶颈

| 机制 | 自主模式下是否瓶颈 | 判断 |
|---|---|---|
| 单项目互斥（DB 唯一索引 + 激活检查） | 否 | 用户定的一次一个项目；机制本身与自主模式无关，保持 |
| 预算预留（reservation 生命周期） | 否，但有**慢漏**：重启时孤儿预留以 bound 保留、永不过期（reconcile_after_restart，runner.py:1160）；多天多次重启后 committed 成本被抬高。建议 dashboard 显式列出孤儿总额（§6.4），暂不自动释放（无法证明未计费，保守保留是对的） | 观察项 |
| progress fuse $0.50 | **可能是**：对 Go-heavy 的日子，2–3 次失败的 glm 尝试就触发；对 Sol-heavy 的项目，因 Sol 绕过预算，fuse 永不触发。两个方向都不对。建议：阈值按项目阶段/规模可配（config 覆盖），或按“连续失败次数”与“花费”双条件触发；不擅自改默认值，需真实项目数据定阈值 | 需数据 |
| L2 $1.50 子预算 + 6 次 attempt/日 | **可能是**：6 轮规划约 28 次调用（test_p0_04 test_14 实测），L2 单轮约 5 次调用；glm 费率 $2/$5.5 每百万 tokens，大 diff 的 L2 调用单次可达 $0.05–0.20（推测），6 轮存在触顶可能；触顶后 planning_exhausted 暂停等人。自主模式下应允许“规划预算耗尽”走日切自动恢复（§6.2 第 3 点），而不是等人 | 需数据 |
| dispatch fuse 3 次 | 否 | 407 修复后环境故障已绕过它；3 次对真正的派发故障是合理的 |
| max_consecutive_blocked 3 | 否 | 项目级连续失败熔断，3 次合理 |
| codex_retries 2（每任务 3 次尝试） | **是瓶颈，但有意为之**：3 次失败即 blocked 等人；自主模式下出路是 arbiter（被墙钟窗口关了）与自主 replan（不存在）。§6.2 的 autonomous_mode + Builder 可发起重规划就是解法；不建议放宽重试次数（重试同一失败 3 次以上几乎无收益，P0-03 的结论） | 改开关，不改次数 |
| resolve_retries 2 | 否 | 手动重开的上限，自主模式下应由“系统自主 replan”接管，而非放宽手动次数 |
| 回滚（reset --hard + clean -fd） | **是瓶颈（见 §5 I/J）**：丢弃未提交工作 + 无法识别孤儿提交。§6.2 的 base_sha + orphan 检测是定向修复；不要换成更复杂的方案 | 定向修 |
| 证据机制 | 否（失败侧完整），但成功侧缺失（§4 第 8 项） | 补成功证据行 |

### 7.3 Builder–Reviewer 双角色是否足够？

**够，但有一个前提**：Reviewer 必须是独立的阶段（§6.2 第 5 点），而不是 L1 的改名。L1 审 diff、Reviewer 审“目标达成与是否够好”，两者输入不同（diff 文本 vs 目标+产物+测试证据）、输出不同（PASS/FAIL vs 七字段协议）、触发点不同（每次 diff vs 每次任务完成/每批完成）。再加角色（例如独立的“测试员”“架构师”）只会增加协调成本，没有解决“谁说停”这个唯一缺失的判断。Orchestrator 保持确定性程序，不升级为 AI 角色——这是对的，约束必须由代码执行，不能由模型自我约束。

---

## 8. 未核实清单

- Muse 平台侧的长期运行、定时任务、持久化与恢复保证（本次审计只覆盖 local_runner 本地代码；平台能力需另行核实，不得当作架构前提）。
- sandbox-api（`/run/hatch/sandbox-api/api.sock`）能否用于项目构建（P1-01 之二：存在性已确认、可用性未核实、不得自行探测）。
- V3e 沙箱 + /var/tmp 全量验收在 673M 可用内存下是否 OOM（P1-01 之二：未核实，需真实构建验证）。
- watchdog 死而 runner 活时的双 runner 抢锁循环（§5 F）：机制由代码确认（main() 的 flock 无 try/except，runner.py:1419-1422），从未实际观测到，属推测。
- L2 $1.50 子预算与 6 次 attempt 上限在真实规划大日是否先耗尽（需项目 4 的真实运行数据；test_p0_04 test_14 的 28 次调用是 fixture 数据，不是真实费率）。
- progress fuse $0.50 在 Go-heavy 日子是否过紧（需真实运行数据）。
- Codex CLI 路径的 407 可靠签名（P1-01A §3 已确认无证据；Sol 路径的代理故障仍表现为 PLATFORM_ERROR，互备链仍会多走一步）。
- events 表在多天运行后的规模与无索引查询的实际开销（当前数百行无感；§6.1 的索引是预防性措施，未实测过拐点）。
- 2026-11-30 13:19 守护死亡的真正原因（dmesg 无 OOM 记录；内存压力只是嫌疑，未证实）。
- 11:47 巡检运行失败的原因（无记录原因；巡检自身的失败目前没有任何告警通道）。

---

## 附录：审计引用索引

- 循环与调度：runner.py main() :1419、dispatch_project() :1331、task() :458、finish() :400、_plan() :828、plan() :819、reserve_plan_attempt() :737、_record_plan_attempt() :775、reconcile_after_restart() :1160、progress_check() :1142、diagnose_stall() :1268、codex_cooldown_remaining() :1136。
- 路由与评价：runner.py opencode_code() :285、run_coder() :317、arbitrate() :121、scope_ok() :356、verdict() :53、arbiter_decision() :83；llm_clients.py audit() :788、structured() :465、FAILOVER_ELIGIBLE :263、_is_proxy_auth_failure() :276。
- 预算与熔断：llm_clients.py effective_caps() :25、COMMITTED_COST_SQL :77、project_day_cost() :81、project_total_cost() :100、check_progress_fuse() :117、BACKOFF :22；config.json（软顶 5.00、硬顶 6.50、L2 1.50、attempt 6、rounds 6、fuse 0.50、dispatch 3、resolve 2、blocked 3）。
- 状态与控制面：db.py（v1–v6 迁移全表）；mcp_server.py transaction() :21、write_goal() :27、activation_blockers() :41、activate_project() :63、register_project() :113、get_dashboard() :152、get_blocked_details() :193、resolve_blocked() :229、control_pipeline() :280、update_goal() :304；watchdog.py supervise()、resident()、alive()；envcheck.py preflight()；start_daemon.sh。
- 测试抽查：test_p0_03.py（路由、规划契约、progress fuse、队列）、test_p0_04.py（12 项顾问回归 + trial 门禁 + L2 上限 test_14）、test_p0_05_env.py（预检 A–D）、test_p1_01a_proxy.py（407 回归 A–G，10 项）；单测抽查通过：test_a_407_no_cross_model_failover（OK，0.139 秒）。
