# 自主开发系统：独立架构方案

**身份**：现场技术负责人（Muse / 奶蛙）
**日期**：2026-11-30
**依据**：三份只读调查（本轮并行完成，零付费模型调用）——
`arch-review/platform-capabilities.md`（平台能力）、`arch-review/local-runner-reuse.md`（复用审计）、`arch-review/execution-options.md`（执行环境选型）。
**定位**：本方案替代尚未执行的 P1-02 架构调查要求；已完成的 P0、P1 调查不重复。
**标注**：**已确认** = 文档原文、代码或实测证据；**推测** = 由证据合理推出但无直接观测；**未核实** = 未能取得证据，不得当作架构前提。

---

## 0. 结论总览

**用户目标在 Muse 当前平台上是现实可行的，但只能以一种形态实现：周期唤醒式编排（模式 B）+ 持久化状态 + GitHub Actions 执行。常驻进程、常驻规划器、自制沙箱这三条路，本轮证据都已否决。**

推荐架构一句话：**编排器留在 Muse VM 的 SQLite 里，连续性只依赖平台保证的两样东西（cron 会按时唤醒、/home/hatch 不会丢），施工周期被切成 30–60 分钟的有界单元，真实构建与测试走 GitHub Actions，Builder 与 Reviewer 是同一循环里的两个阶段、不是两个常驻进程，停止判断由 Reviewer 意见 + 四条确定性门禁共同作出。**

三条最硬的证据（均已确认）：

1. **守护今天死了两次**（存活约 1.7 小时、不到 1.5 小时），可用内存一天内从 779M 掉到 434M，死因不明。常驻编排器已被实测证伪。
2. **平台保证的是调度与存储，不是进程存活**。cron 单次运行上限 24 小时、失败不自动重试、错过触发只补最新一次；用户级 systemd 管理器根本不存在。唯一有实证的连续性机制是“持久化状态 + 定时唤醒”。
3. **local_runner 不需要重写**。离自主开发只差“一层循环 + 三处新状态 + 四处小改”（约 250 行新增/改动），141 项测试钉住的安全属性全部保留。但今天的系统是“窗口内无人值守”，不是“数天无人在线”——无人值守窗口已于今日 08:00 过期，任何 blocked、预算耗尽、pause 都只等人。

---

## 1. 十个问题的回答

### Q1. 用户目标在 Muse 当前平台上是否现实可行？

**可行，但有三个限定条件，缺一不可。**

1. **形态限定**：只能是周期唤醒式（模式 B），不能是常驻智能体。平台文档与实测共同确认：cron 调度器跨 VM 重启存活（11:10 重启后 11:46、13:46 两次巡检准时触发），/home/hatch 跨重启保留（state.db 跨两次重启完好），但 VM 内的任何进程都不被保证存活。用户“手机、电脑可以完全关机”的要求由平台侧满足——定时任务在用户 app 关闭时照常运行（文档确认，未实测手机关机场景）。
2. **执行地点限定**：真实构建与测试不能押在当前 VM 上（内存 434M 且持续下降、全量验收峰值约 600–700M、无隔离执行服务）。必须把重执行移到 GitHub Actions（2 vCPU/8 GB/14 GB、单 job 上限 6 小时、免费私有库每月 2,000 分钟）。
3. **预算节拍限定**：多天任务的真实瓶颈不是唤醒频率，而是每日预算（OpenCode 软顶 $5.00、L2 $1.50、规划 6 次/日、progress fuse $0.50）。系统在预算耗尽后必须能“等到次日自动恢复”，而不是停在那等人。今天的系统做不到这一点（见 Q6）。

三条限定都满足，目标可行；任何一条被当作“以后再说”，系统会在第一次无人值守的夜里停在第一个需要人类的点上。

### Q2. 最难解决的三个实际技术问题是什么？

**（1）执行环境与编码模型的错配。** 当前 VM 不合格（Q8 详述），GitHub Actions 是唯一就绪的执行地，但 Sol/Astra 的凭据（`~/.codex/auth.json`）绝不能复制到 GitHub，Sol 在 Actions 里无法运行。于是最复杂的编码任务面临二选一：留在 VM 上跑 Sol（但 VM 内存 434M、守护两度死亡），或在 Actions 里改走 glm-5.3（付费模型、日限 5 的约定已被用户取消、但费率最高）。这个错配没有纯技术解法，需要一次明确的模型策略定夺（见 §2.6）。

**（2）多天任务的预算经济学。** 一个项目持续数天，每天只有 $5.00 软顶、L2 规划 $1.50、规划 6 次。按 P0-04 实测，6 轮规划约 28 次调用；大 diff 的 L2 单次调用可达 $0.05–0.20（推测）。规划本身可能先于施工耗尽预算。更严重的是 progress fuse（$0.50 无进展即暂停）与“规划空转”在 Go-heavy 的日子里可能过紧，而 Sol-heavy 的项目因 Sol 绕过预算、fuse 永不触发。系统必须按预算排节拍（每个唤醒周期先算“今天还剩多少钱、够做几个单元”），而不是按墙钟排节拍。否则会出现“有时间、没额度，只能空等”的无人值守假象。

**（3）跨中断的状态一致性——底座本身在摇晃。** 审计发现的最具体的缺口：`git commit` 与 `finish()` 是 task() 内相邻的两条语句（runner.py:682–683），Git 与 SQLite 之间无原子性，tasks 表也没有任务起始 HEAD 字段（本轮复核：`base_sha` 在 db.py 与 runner.py 中均不存在；task() 内虽有内存变量 `base`，但不落盘；`reconcile_after_restart` 用 `reset --hard HEAD` 回滚，而 HEAD 已包含孤儿提交，等于没回滚）。进程若死在两条语句之间，重跑时 coder 交不出 diff，以“无可用 diff”抛错、烧派发失败计数直至暂停。这是多天运行里一定会撞上的确定性 bug，不是概率问题。更深一层：宿主 VM 可用内存日内 779M → 673M → 594M → 434M（本轮实测，free 仅 186M、swap 已用 277M），死因不明——恢复机制的底座（VM）本身在恶化，这一点在验证阶段必须持续观测，任何“在 VM 上加固守护”的投入在死因查清前都是浪费。

### Q3. 现有 local_runner 可以复用多少？

**复用约八成机制，新增约 250 行，不重写 runner.py。**（审计结论，本轮复核了最关键的两处：`unattended_until` 确为 `2026-11-30T08:00:00+08:00` 已过期；`base_sha` 确不存在。）

直接保留的：SQLite 状态持久化（6 次迁移）、单项目互斥、预算预留与熔断、任务依赖与重规划、失败证据、环境预检（envcheck）、守护监督、141 项回归测试。

必须补的三处缺口（全部已确认）：

1. **没有 Reviewer，也没有“足够好就停”的判断。** 唯一评价者 L1 只审 diff、不审目标达成，且 ≤30 行 diff 直接跳过；完成信号是规划器自己的 ALL_DONE 声明。
2. **无人值守窗口已过期，无替代的自主模式。** `unattended()` 返回 False，任务 3 次尝试后不走 Astra 裁决、直接 blocked 等人；预算耗尽、pause 同样只等人。
3. **没有任务内检查点与恢复简报。** 任务是原子的（崩溃即整段重做）；每次调用重读完整 GOAL.md + ARCHITECTURE.md，规划还附无上限 git diff；成功验收的证据根本不写入 DB。

最小改动清单（按文件/函数粒度，见 §3 Phase 1–2）：db.py 一次 v7 迁移（`autonomous_mode`、`phase`、`tasks.base_sha`、`last_verdict_json`、events 复合索引）；runner.py 五处改动 + 两个新函数（`reviewer()`、`resume_brief()`）；llm_clients.py 收紧冷却写入；mcp_server.py 的 dashboard 加三行；watchdog.py 加 crash-loop 熔断 + 领养已存 runner；config.json 两处。

### Q4. Builder–Reviewer 双角色是否足够？

**够，但有一个前提：Reviewer 必须是独立的阶段，而不是 L1 的改名。**

- L1 审 diff（代码质量与作弊），输入是 diff 文本，输出 PASS/FAIL，触发点是每次 diff。
- Reviewer 审“目标达成与是否够好”，输入是目标 + 产物 + 测试证据，输出是七字段协议（§2.5），触发点是每次任务完成与每批完成。

两者输入、输出、触发点都不同。再加角色（独立测试员、架构师）只会增加协调成本，解决不了“谁说停”这个唯一缺失的判断。Orchestrator 保持确定性程序，不升级为 AI 角色——约束必须由代码执行，不能由模型自我约束。

**对 GPT 候选架构的一处反对**：候选架构说 Orchestrator“调用 Builder、Reviewer 和确定性工具、执行模型路由”，但没有说明规划器（_plan）的位置。现有系统里规划本身就是一次 AI 调用（L2 glm），而且是最贵、最容易空转的部分（11 次 Refresh architecture 空转的教训）。如果把 Orchestrator 画成纯确定性盒子，就会漏掉“规划预算”这条最关键的成本线。本方案明确：**规划器是按需调用的 AI 函数，不是常驻进程，也不是 Orchestrator 的一部分**；它的预算（L2 $1.50、6 次/日）单独记账，Builder 可发起重规划（见 §2.2）。

**另一处反对**：候选架构允许 Builder“在授权范围内自行决定下一步行动，不需要所有任务都提前由独立规划器拆解”。这句话如果理解为“Builder 可以跨任务自由行动”，会破坏现有系统最值钱的安全属性：任务是幂等单元（allowed_files、预算预留、重试上限都按任务计）。本方案把自主权收敛到**任务内自主**：Builder 在一个任务内可以自主迭代（调查—修改—验证—修复），但不能自造新任务、不能扩 scope（scope_ok 门禁保留）、不能改预算上限。跨任务的调整只能走重规划（Builder 发起、规划器执行、Orchestrator 落盘）。

### Q5. 哪种长期运行模式最可靠？

**模式 B（周期唤醒式编排）为主，模式 C（混合）为形态，模式 A（常驻编排器）否决为主模式。**

| 维度 | A 常驻 | B 周期唤醒 | C 混合（B 底座） |
|---|---|---|---|
| 连续性依赖 | 单个长寿进程 | cron + SQLite + git | cron + SQLite + git（守护为加速器） |
| 今天实测 | 守护死亡两次，静默期最长 2 小时 | 巡检 13:46 准时触发并恢复 | 与 B 相同 |
| 恢复延迟 | 最长 2 小时（巡检间隔） | 一个唤醒间隔（建议 30–60 分钟） | 同 B |
| 凭据过期 | 守护越久越危险（环境冻结） | 每次唤醒带新鲜环境 | 同 B |
| 内存压力 | 常驻进程与构建同池竞争 | 每周期退出，内存释放 | 同 B 为主 |
| 单点故障 | 守护本身 + 巡检本身 | 巡检本身（11:47 失败过一次） | 同 B |
| 结论 | **否** | **是（主模式）** | 是（形态） |

补充三点证据：

- 唤醒频率建议 30–60 分钟：cron 支持分钟级 interval，单次运行上限 24 小时，单周期自限 30–60 分钟、超时即保存状态退出。频率上限与高频运行的订阅成本**未核实**（文档无定价说明），定最终频率前须向平台方确认或观测账单。
- 重复启动防护已有现成机制：runner 的 `runner.lock` flock 单实例 + `project_ops` 在途标记 + 任务 running 状态；一次唤醒发现锁被持有即静默退出。
- 模式 C 的诚实标注：C 的可靠性下限就是 B；既然守护今天活不过 2 小时，C 在当前环境下的实际表现约等于 B，多出来的只是复杂度。不要为“常驻”再投入可靠性工作（查死因、加固守护），直到有证据表明它值得。

### Q6. 如何实现跨天、跨会话、跨重启恢复？

**原则：允许所有 AI 上下文和执行进程消失，仅凭持久化项目资料重建工作上下文。**

**检查点模型**（单一事实源，不另建十几个文件）：

- **SQLite state.db**：projects（加 `autonomous_mode`、`phase`）、tasks（加 `base_sha`、`last_verdict_json`）、events、model_health、progress_watch、project_ops、task_deps。DB 是唯一写状态的地方。
- **Git**：代码 + GOAL.md / ARCHITECTURE.md（版本化文档）。HEAD 是当前代码版本的真源。
- **resume-brief（派生、只读、不另存）**：一个只读查询函数，从现有表拼出精简状态——GOAL.md 首段 + phase + 最近 done 任务（含 commit_sha）+ 当前 running/blocked（含 last_error/last_evidence）+ 最近 verdict + 预算（已消耗/上限/剩余）+ 下一步（下一个可领取任务）。新模型先读简报、按需再读全文（全文只在 L2 规划时读）。这就解决了“每次启动新模型都重读完整历史”的上下文浪费。

**唤醒周期的恢复算法**（每次唤醒都执行，确定性，不依赖模型自律）：

1. 读 dashboard：确认 autonomous_mode、预算剩余、最近 verdict、孤儿预留总额。
2. 读 resume-brief，重建上下文（不读完整历史）。
3. reconcile：对每个曾为 running 的任务，用持久化的 `base_sha` 与当前 HEAD 对比——
   - HEAD == base_sha：未提交工作已回滚，打回 pending，正常重做；
   - HEAD 已前进且前进部分未被任何 done 任务认领：**孤儿提交**，不重做，标为 blocked、last_error 写明“疑似已提交未记录，待核查”，记事件，交下一次 Reviewer 或一次确定性 diff 检查核查。这是 Q2（3）中那个确定性 bug 的定向修复。
4. 暂停原因分级（见 §2.4）：预算日切、L2 耗尽、规划耗尽 → 自主模式下日切后自动 resume；死锁、scope 违规、反复 L1 拒绝 → 保持等人。
5. 派发下一个有界单元（领一个任务 → 编码 → 验证 → Reviewer → 提交 → 落库 → 退出），单周期 30–60 分钟，超时即保存状态退出。
6. 退出前必须落盘：任务状态、证据、verdict、预算事件。**落盘失败即为周期失败**，下次唤醒重做该单元（以一个任务为界，不扩散）。

**场景 A–M 覆盖表**（审计结论，本方案采纳）：

| 场景 | 覆盖方式 | 状态 |
|---|---|---|
| A 上下文耗尽 | 调用无状态；任务内无检查点是已知缺口，靠“任务切小 + Builder 笔记进 last_error”缓解，不承诺任务内续写 | 部分→可接受 |
| B 会话中断 | 编排器不持有模型会话；SQLite 是唯一状态源 | 已覆盖 |
| C 429/额度耗尽 | 互备 + 冷却 + 预算拦截；补“额度类暂停日切自动恢复” | 部分→补后覆盖 |
| D 当日预算耗尽 | 次日 effective_caps 重算；补 pause 分级后的自动 resume | 部分→补后覆盖 |
| E 编排器死亡 | watchdog 重拉 + reconcile；补 crash-loop 熔断（10 秒内退出 5 次即停） | 部分→补后覆盖 |
| F watchdog 死亡 | 巡检 ensure_alive（两次真实恢复）；补“领养已存 runner”（新 watchdog 先试锁，已持有则只监督、不再起第二个） | 部分→补后覆盖 |
| G VM 重启 | home 持久 + 巡检拉起；unattended 墙钟判断改为 autonomous_mode 标志，不再因重启过期 | 部分→补后覆盖 |
| H 代理凭据过期 | 407 已映射 PROXY_AUTH_ERROR（P1-01A §3）；每次唤醒是带新鲜环境的新进程 | 已覆盖（探测仍缺，见未核实） |
| I 编码做到一半 | 整段重做（原子任务）；缓解靠任务切小，不承诺任务内检查点 | 部分→可接受 |
| J 验收完成但状态未写 DB | **base_sha + orphan-commit 检测**（本方案核心修复） | 缺→补后覆盖 |
| K 提交成功但交付状态未更新 | 同 J；commit 前先写一条“提交意图”事件，finish() 记录 commit_sha | 缺→补后覆盖 |
| L Reviewer 意见未处理 | 意见结构化写 last_verdict_json + events，不只放内存 detail | 部分→补后覆盖 |
| M 长时间无人工在线 | autonomous_mode + pause 分级 + 日切自动恢复；四处人类卡点全部打通 | 缺→补后覆盖 |

### Q7. 如何让系统自主判断足够好并停止？

**双门禁：Reviewer 意见 + 确定性门禁，两者都通过才接受，缺一不可。**

- **Reviewer 七字段协议**（每次任务完成与每批完成时调用，输入是目标 + 产物 + 测试证据，输出结构化 JSON 写 `last_verdict_json`）：
  1. `current_action`：当前行动
  2. `deliverable`：实际产物（commit SHA + 改动摘要）
  3. `evidence`：验收证据（verify 退出码、测试数、关键命令输出）
  4. `open_issues`：尚存问题，分三类——**必须修复 / 可接受的已知限制 / 不值得继续优化**
  5. `continue`：是否继续（是/否）
  6. `next_goal`：继续施工的具体目标（continue 为是时必填）
  7. `acceptance_basis`：接受交付的依据（continue 为否时必填，须引用目标条款与证据，不得只给主观评分）
- **确定性门禁**（沿用现有 ALL_DONE 四条：有 done 任务、无未完成任务、无未解决 skipped、证据新鲜）+ 预算未超限。测试通过是必要条件，不是充分条件；Reviewer 只看“目标差距”，不看“还能不能优化”。
- **停止条件**（确定性程序强制执行）：Reviewer 接受 + 门禁全过 → 项目 done，归档简报，停止；Reviewer 说继续 → 按 `next_goal` 派发；Reviewer 与 Builder 连续两轮无进展（done 数不动、花费在涨）→ progress fuse 暂停，等待日切或重规划，不无限重试。
- **Reviewer 的模型与预算（建议，需定夺）**：默认免费模型（hy4-flash-free → beam-free），Builder 有异议或证据含糊时升级 glm-5.3；Sol/Astra 不因 Reviewer 而扩大（现有门禁不变）。Reviewer 调用计入每日软顶，但**不计入 L2 $1.50 子预算**（L2 保留为“规划专用”），并设建议上限——每任务 ≤2 次、每日 ≤$0.50。超出即停审、等日切。**此为建议，不擅自改变既有预算约束**，须 GPT 与用户定夺。

### Q8. 如何解决当前 VM 不具备生产执行资格的问题？

**不修 VM，不造沙箱，把重执行搬出去；VM 只留编排、路由、汇报。**

- **首选：GitHub Actions。** 已具备 gh 登录（yunamexihuan）与 GitHub App 连接；缺失的只是用户决策（见 §5）：建两个私有库并首次推送、App 选库、workflow 文件（首版只做 `npm ci` + `npx tsc --noEmit` + `npm test` + 构建）、回传路径（首版用 artifact 上传、VM 侧 gh 下载，不改仓库内容）、触发方式（首版 `workflow_dispatch`，VM 侧 `gh workflow run` 触发、`gh run view` 轮询）。硬限制干净可算：免费私有库每月 $12（2,000 标准 Linux 分钟）、2 vCPU/8 GB/14 GB、单 job 上限 6 小时、artifacts 500 MB；无付款方式时额度耗尽即停跑、不产生账单。关键优势：Actions runner 有完整互联网访问，**没有本 VM 的 egress 代理 407 问题**。
- **备选：ssk，未就绪，不推荐为首选。** 4 核 8G 盘 20G 看似合适，但六项中有五项未核实（同步、工具链、exec 能力、网络、计费），且无文件传输、仓库未推 GitHub 导致同步无任何可用路径；“跑完立刻关机”规则与无人值守构建角色冲突，须用户先改规则；Sol 因凭据不可复制无法运行。把它投入使用前的实测清单比 Actions 长得多。
- **底线：V3e 沙箱，封存，不再写代码。** 它已验证去特权可行（uid 1000、凭据不可读、断网），但启动器代码不存在、谁以 root 启动未设计、内存风险未处置（全量验收约 600–700M 进内存盘 vs 可用内存 434M）、/proc 遮挡副作用未核实。只作为小验收（bindings 级）的应急方案。
- **分离的最小形态，不引入分布式系统**：接口就是 git 仓库本身——编排器侧（VM：SQLite + 路由 + 预算）与执行侧（Actions：一次无状态 job）之间只有 git 仓库、artifacts、git push 回写、gh 轮询四样现成东西；状态只存在于编排器侧。执行侧是纯函数式的：输入一个 commit，输出产物与结论。
- **sandbox-api**：`/run/hatch/sandbox-api/api.sock` 存在性已确认、可用性未核实、不得自行探测。不得作为架构前提；若平台方确认可用，可再评估。

### Q9. 最小可行版本需要修改什么？

**分两批，共约 250 行新增/改动，零重写，零新服务，零新存储。**

第一批（确定性修复，零模型成本，可立即做）：db.py v7 迁移（autonomous_mode、phase、tasks.base_sha、last_verdict_json、events 复合索引）；task() 持久化 base_sha + 成功验收写证据 + arbiter-fix 落盘；reconcile_after_restart() 加 orphan-commit 检测；watchdog.py 加 crash-loop 熔断 + 领养已存 runner；mcp_server.py 的 dashboard 加三行（孤儿预留总额、最近 verdict、autonomous_mode 与预算重置时间）；llm_clients.py 收紧冷却写入（只对 FAILOVER_ELIGIBLE 的错误写）。

第二批（自主循环，需少量模型调用验证）：新增 `reviewer()`（复用 audit()/structured()/verdict()，七字段协议）与 `resume_brief()`（只读）；dispatch_project()/main() 做暂停原因分级与日切自动恢复（复用 activate_project 的重基线逻辑）；_plan() 的 diff 截断 + Builder 可发起重规划；unattended() 的墙钟判断保留为“人类窗口”，新增 autonomous_mode 作为 arbiter 与自主恢复的开关。

**明确不做的事**：不拆 runner.py、不抽新模块、不换 SQLite、不常驻独立规划器、不改预算上限（$5.00/$6.50/L2 $1.50）、不扩大 Astra、不恢复 GLM 次数锁、不碰执行环境（V3e/ssk 是另一条线）、不开发自制生产沙箱。

### Q10. 如何避免再花几天开发基础设施，却没有真实项目产出？

**三条铁律：**

1. **每个阶段都必须以项目 4 的一个真实任务交付收尾。** Phase 1 做完，立即用新循环跑 P1-01A 队列修订方案里已定义好的确定性任务 D1（U2 属性名）——它不需要新基础设施，跑通即证明“状态修复没有破坏施工”。Phase 2 做完，跑 D2/D3。基础设施工作一旦超过一个阶段没有真实任务产出，即判定为空转、暂停。
2. **基础设施工作按“最小改动清单”封顶。** 本方案的改动清单是封闭的（约 250 行）；任何超出清单的“顺手重构”都须先报 GPT 裁决。P0-04 的教训是：一次全量验收反复重试、规划器 11 次空转，钱花了、done 数不动。本方案的熔断（progress fuse、output fuse、dispatch fuse）全部保留，且恢复语义统一为 pause 分级。
3. **验证先于扩展。** 四阶段验证（§4）每阶段都有“继续/停止”的硬标准；第一阶段（一个完整 Builder–Reviewer 闭环）不通过，不进入第二阶段（跨进程中断），更不进入第四阶段（持续数天）。不接受“先把架构搭完再验证”的顺序。

---

## 2. 推荐架构

### 2.1 角色与边界（修正版）

| 角色 | 本质 | 允许自主决定 | 必须由确定性程序强制 |
|---|---|---|---|
| Builder | 按任务施工的 AI 调用（OpenCode Go 为主） | 任务内如何拆解、实现方案、施工顺序、普通技术问题处理、是否需要重规划（发起） | 不得自造任务、不得扩 scope、不得改预算、不得绕过 allowed_files |
| Reviewer | 独立评价阶段的 AI 调用（免费模型为主） | 目标差距判断、问题三分类、是否继续、继续目标、接受依据 | 不得单方面宣告项目完成（须 + 确定性门禁）；不得扩大 Astra |
| Orchestrator | 确定性程序（runner.py + db.py + watchdog.py + cron） | —（不做价值判断） | 单项目互斥、授权范围、模型路由、预算上限、有限重试、无进展熔断、可靠持久化、执行边界、数据保护、停止条件 |
| Planner | 按需调用的 AI 函数（_plan，L2） | 批次规划、方向判断（ON_TRACK/REPAIR/ALL_DONE） | attempt/round 上限、output fuse、预算子上限；常驻禁止 |
| 执行环境 | GitHub Actions（主）/ VM 小验收（辅） | — | 每次 job 全新 VM、无状态、超时 6 小时、产物经 artifact 回传 |

### 2.2 真实调用链（一个唤醒周期）

```
cron 唤醒（30–60 分钟间隔，单次 ≤24h）
  → 新 worker 进程（新鲜代理环境）
  → get_dashboard：autonomous_mode？预算剩余？最近 verdict？孤儿预留？
  → resume_brief(project_id)：精简状态（不读完整历史）
  → reconcile_after_restart：running 任务回滚 + orphan-commit 检测
  → pause 分级：预算类且已日切 → 自动 resume；人类类 → 保持等待
  → dispatch_project：
      队列空 → _plan()（L2，按需，截断 diff）
      有任务 → task()：
          持久化 base_sha
          envcheck preflight（工具/版本/磁盘）
          run_coder（OpenCode Go：glm/deepseek/free 梯队）
          verify（小验收 VM 内；全量验收 → Actions：gh workflow run → 轮询）
          L1 audit（diff 门禁）
          reviewer()（七字段协议 → last_verdict_json + events）
          git commit（先写“提交意图”事件）→ finish() 记录 commit_sha
          成功验收证据落盘
  → 周期结束：落盘全部状态，进程退出（不常驻）
```

### 2.3 状态模型

单一事实源是 **SQLite + Git**，resume-brief 是派生视图。项目记忆 12 项的落点：

| 记忆项 | 落点 | 状态 |
|---|---|---|
| 原始目标与当前交付标准 | GOAL.md + projects.phase（新增）+ 交付标准字段（GOAL.md 内约定段） | 补 phase 后覆盖 |
| 已确认的需求及重要约束 | GOAL.md + allowed_files + redlines（派生） | 部分（约束清单仍散，需在 GOAL.md 内约定） |
| 当前施工阶段 | projects.phase（新增） | 补后覆盖 |
| 已完成的实际成果 | tasks done + commit_sha + Git 历史 | 已覆盖 |
| 当前正在解决的问题 | running 任务 + last_error（结构化后） | 部分 |
| 尚未解决的阻塞 | blocked + last_error + last_evidence | 已覆盖（最好的一项） |
| 重要技术决策及依据 | ARCHITECTURE.md + events（arbiter/plan 摘要）；缺决策日志（ADR 形态的一张表，建议后补） | 弱 |
| 最近一次有效验收结果 | 成功证据落盘（新增） | 补后覆盖 |
| 最近一次 Reviewer 意见 | tasks.last_verdict_json（新增） | 补后覆盖 |
| 当前代码版本 | Git HEAD + last_audited_sha | 已覆盖 |
| 下一步行动 | pending 队列 + task_deps + pause 分级 | 补分级后覆盖 |
| 已消耗预算及剩余预算 | COMMITTED_COST_SQL + effective_caps；Sol 花费盲区须在 dashboard 显式标注 | 已覆盖（盲区须标注） |

### 2.4 暂停原因分级（自主模式的核心）

| 级别 | 原因 | 恢复动作 | 是否需要人类 |
|---|---|---|---|
| 可自愈 | 预算日切、L2 耗尽、规划耗尽、429 冷却 | 日切后自动 resume（复用 activate_project 重基线逻辑） | 否 |
| 需重规划 | 连续 blocked、反复 L1 拒绝、arbiter narrow | Builder 发起重规划，规划器重排队列 | 否（规划器自主） |
| 需人类 | 死锁、scope 违规、超出授权、重大不可逆操作、核心需求冲突 | 保持等待，汇报用户 | 是 |

### 2.5 Builder–Reviewer 最小结构化交互协议

七字段（见 Q7）。协议约束：Reviewer 的输入必须是**实际产物 + 验收证据**，不是 Builder 的自我描述；`open_issues` 必须三分类；`continue=否` 时 `acceptance_basis` 必须引用目标条款与证据编号；协议输出写入 `last_verdict_json`，下一次 Builder 调用先读它。不增加更多字段、层级或角色。

### 2.6 模型与预算策略（保留既有政策，建议两处调整）

保留：免费优先（hy4-flash-free → beam-free）做调查与审计；常规编码 OpenCode Go；复杂编码与真实救火 Sol；Astra 现有严格门禁不变；软顶 $5.00、硬顶 $6.50、次日扣除前一日透支、L2 $1.50；不恢复 GLM 次数锁；不烧额度、不兑卡。

建议调整（**须 GPT 与用户定夺，不擅自改**）：

1. **L2 定义收窄为“规划专用”**：Reviewer 调用不计入 L2，另设建议上限（每任务 ≤2 次、每日 ≤$0.50，计入每日软顶）。理由：规划与评价是两种不同的成本，混在一个子预算里会互相挤占；P0-04 实测 6 轮规划约 28 次调用，L2 在规划大日可能先耗尽。
2. **Sol 的执行地点定夺**：Actions 内无 Sol。复杂编码任务二选一——(a) 留在 VM 上跑 Sol（只做小任务，接受 VM 内存与死亡风险）；(b) 在 Actions 内改走 glm-5.3（付费，费率最高，需明确单任务上限）。建议首版选 (a) 收窄 Sol 的任务规模，同时把“Actions 内复杂编码走 glm-5.3”作为第二阶段的对比试验（有真实费用数据后再定）。

### 2.7 执行环境分工

| 工作 | 地点 | 理由 |
|---|---|---|
| 编排、路由、预算、汇报 | Muse VM（SQLite + cron） | 状态已在，平台保证调度与存储 |
| 小验收（bindings 级、单测） | VM 内（V3e 底线方案，仅小规模） | 快，但须接受 OOM 即判环境阻塞 |
| 全量验收（tsc + 196 项测试 + 构建） | GitHub Actions | 2 vCPU/8 GB/14 GB，无代理 407，硬限制可算 |
| 复杂编码（Sol） | VM（小任务） | 凭据红线：auth.json 绝不能出 VM |
| 常规编码（OpenCode Go） | VM 内调用 API（模型在云端） | 代码改动在 VM 仓库内，提交后推 GitHub 再验 |

---

## 3. 实施顺序

**Phase 0（决策先行，零代码）**：用户/GPT 定夺 §5 的 6 项决策（GitHub 建库与可见性、App 选库、workflow 范围、唤醒频率、Reviewer 预算口径、Sol 执行地点）。其中 GitHub 建库是 Actions 路线的唯一前置人工决策；其余不阻塞 Phase 1。

**Phase 1（确定性修复，零模型成本）**：db v7 迁移；task() 的 base_sha + 成功证据 + arbiter-fix 落盘；reconcile 的 orphan-commit 检测；watchdog 的 crash-loop 熔断 + 领养已存 runner；dashboard 三行；冷却写入收紧。收尾标准：全量 141 项测试 + 新增回归（孤儿提交、成功证据、crash-loop）全过；**立即用新循环跑项目 4 的 D1（U2 确定性任务）**，有真实任务产出才算 Phase 1 完成。

**Phase 2（自主循环）**：reviewer() + resume_brief()；pause 分级与日切自动恢复；_plan() 的 diff 截断 + Builder 可发起重规划；autonomous_mode 开关。收尾标准：跑 D2/D3（确定性任务），并完成一次“Reviewer 说继续 → 按 next_goal 派发”的闭环。

**Phase 3（执行分离）**：Actions workflow（verify-only）+ gh 触发/轮询接入 runner；Sol 执行地点按 §2.6 决策落地。收尾标准：项目 4 的全量验收（tsc + 196 项测试）在 Actions 上跑通一次，结果经 artifact 回传、VM 侧落库。

**Phase 4（分阶段验证，§4）**：四阶段验证，全部在项目 4 上跑，不启动新项目。

---

## 4. 分阶段验证方案（项目 4，真实软件项目）

| 阶段 | 内容 | 通过标准 | 失败则 |
|---|---|---|---|
| 一 | 一个完整 Builder–Reviewer 施工闭环（D1–D3 任一确定性任务） | 任务 done、证据与 verdict 落盘、Reviewer 意见被下一任务读取 | 停在 Phase 2，不进入阶段二 |
| 二 | 跨进程中断后继续施工（中途杀掉 runner/watchdog 各一次） | 唤醒后从检查点恢复，无重复提交、无孤儿提交、无重复计费 | 修恢复机制，不进入阶段三 |
| 三 | 跨模型会话和额度窗口恢复（预算耗尽后等到次日） | 日切后自动 resume，同一任务不重复施工，预算账目一致 | 修 pause 分级，不进入阶段四 |
| 四 | 持续数天完成一个实际项目目标（M1：U1 用量汇总恢复，含 Actions 全量验收） | 功能交付、Reviewer 接受、确定性门禁全过 | 回到阶段一复盘，不扩大范围 |

验证期间统计（每次唤醒后记一笔）：实际完成的功能、成功保留的代码产物、有效验收结果、模型消耗、重复施工次数、无进展时间、人工干预次数、中断后的恢复成功率。**目标：人工干预趋近于零、有效产出持续增长。**

---

## 5. 需要定夺的决策清单（本轮不擅自决定）

1. **GitHub 建库与可见性**：在 yunamexihuan 名下建两个私有库（video-workbench-study、local_runner）并首次推送、App 选库。默认私有（AGENTS.md）；公开可获 Actions 免费无限分钟，但源码公开。
2. **P1-01A 队列修订方案是否批准应用**（此前待裁决事项 1）：新循环的第一批 backlog（D1–D5、M1–M3）依赖它。
3. **唤醒频率**：建议 30–60 分钟；高频 cron 的订阅成本与平台限流下限未核实，须平台方确认或观测账单。
4. **Reviewer 预算口径**：建议不计入 L2、另设每任务 ≤2 次、每日 ≤$0.50 上限（计入软顶）。须批准后才实施。
5. **Sol 执行地点**：VM 小任务 vs Actions 内 glm-5.3（二选一，见 §2.6）。
6. **规划路径代理故障是否也要立即阻塞**（此前待裁决事项 2）：P1-01A 已记录的边界，本方案建议与任务路径一致（立即阻塞），但须 GPT 裁决。
7. **V3e 与 ssk 的去留**：本方案建议 V3e 封存、ssk 暂不投入；若 GPT 认为 ssk 应优先于 Actions，须给出同步方案（目前无任何可用路径）。

---

## 6. 未核实事项（不得当作架构前提）

1. 平台是否正式提供凭据刷新机制（本地文档检索未发现，未向平台方求证）。
2. sandbox-api 能否用于项目构建（存在性已确认、可用性未核实、不得自行探测）。
3. 守护两次死亡的原因；11:47 巡检失败的原因；11:10 VM 重启的原因。
4. cron 最小间隔、VM 在触发时刻宕机时的补跑语义、高频 cron 的订阅成本与平台限流、运行中重启的恢复粒度、上下文耗尽时有无续接。
5. ssk 的 exec-machine 能力、工具链、网络路径、计费、开关机规则能否改为编排器自主决策。
6. V3e + /var/tmp 全量验收在 434M 可用内存下是否 OOM；/proc 遮挡后 vite/jest 行为。
7. GitHub 账号当前套餐与剩余额度；Actions runner 内 Go/wails3 工具链安装耗时；OpenCode API key 存为 repo secret 的合规性。
8. L2 $1.50 子预算与 6 次 attempt 上限、progress fuse $0.50 在真实长任务中是否先耗尽（需项目 4 运行数据）。
9. Codex CLI 路径的 407 可靠签名（Sol 路径代理故障仍表现为 PLATFORM_ERROR）。
10. 巡检失败本身无告警通道（11:47 的失败无记录原因）——模式 B 的底座（唤醒机制）自身的可靠性缺口。

---

## 附录：证据索引

- 平台能力：`~/workspace/arch-review/platform-capabilities.md`（cron 语义、持久化分界、systemd 实测、模式对照）
- 复用审计：`~/workspace/arch-review/local-runner-reuse.md`（角色映射、重复机制、12 项记忆评估、场景 A–M、最小改动清单）
- 执行选型：`~/workspace/arch-review/execution-options.md`（Actions/ ssk / V3e、模式 A/B/C 对照、分离最小形态）
- 前置报告：`~/workspace/P1-01A-delivery-report.md`（§1 功能取舍、§2 队列修订方案、§3 407 修复、§4 健康检查修正）、`~/workspace/p1-01/part2-env-qualification.md`（VM 不具备生产执行资格）、`~/workspace/P0-05-fix-delivery-report.md`（§4 低权限验收、§6 VM 恢复边界）
- 当前基线（2026-11-30 15:2x 实查）：local_runner HEAD `da865dc`（未推送、工作区干净）；video-workbench-study HEAD `e5b37e6`；项目 4 paused（pending 4、done 4、blocked 0、skipped 9）；项目 5 paused（0 任务）；守护第二次死亡（15:21 前），可用内存 434M；OpenCode committed $0.02516、settled $0.00000、L2 $0.00000、2 calls。
