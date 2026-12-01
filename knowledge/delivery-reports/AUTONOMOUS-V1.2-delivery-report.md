# AUTONOMOUS-V1.2 交付报告

日期：2026-11-30 约 18:05 CST。依据：AUTONOMOUS-V1.2 指令（用户转交）。
结论：生产切换已执行并验证；模型路由政策已统一并落代码；真实施工仍
被两项用户授权卡住；尚未产生第一个真实代码成果（项目 4、5 仍 paused，
本轮零模型派发）。

## 1. 新定时任务是否真实触发：已验证

- 切换已执行：确认无在途任务（dashboard：0 running、0 blocked，项目
  4/5 paused）→ 禁用 `local-runner-patrol`（定义保留，可回滚）→ 用
  stop_daemon.sh 停旧守护（watchdog 54829 / runner 54830 已停，0 进程；
  注意：17:46 巡检曾把守护重新拉起，切换前实查为活着，不是 17:35 的
  已死状态）→ 新建 `local-runner-once-30m`（interval 30m，Asia/Shanghai，
  timeout 1800s，下一轮 18:16）。
- 手动触发验证：17:47 cron.run 成功（22 秒结束，无错误、无用户消息，
  静默即正常）。直接跑 `--once`：无锁时 `units=0 progress=False`，
  exit 0；持锁时 `another runner holds the lock; exiting without
  dispatch`，exit 0。单实例互斥、正常退出、持久化状态（dashboard：
  watchdog down / runner down / pending 12，费用 $0.02516 未变）均已验证。
- 平台频率/费用边界：文档未公布最小间隔与单次运行费用；30 分钟与系统
  heartbeat 同频，不属扩大频率；cron 单次上限 86400 秒、失败不重试、
  错过只补最新一次。单次唤醒费用无官方数字，观察头几天，不扩大频率。
- 旧守护不再修复、不再查死亡原因（按指令）。

## 2. 模型路由政策是否已经统一：已统一并落代码

政策文件 `~/workspace/local_runner/MODEL_POLICY_V2.md`，要点：
- 确定性操作不调模型；D1-D5 直接施工保留正常验收；不建通用确定性框架。
- 免费池动态化：`free_pool.py` + `free_model_pool.json`，目录 + 探针
  确认，24 小时新鲜度，run_once 启动时过期即刷新；审计链 = 已确认
  免费模型 → deepseek-v4.1-flash；池缺失/过期时走 config 的
  last-known-good 列表并受实时 /models 预检保护。
- L2 规划 glm-5.3 → deepseek-v4.1-flash（原有代码已是此逻辑，核对无改）。
- Sol 不再仅作救火：tier high 的任务 Sol 优先；Reviewer 免费 → glm
  （$0.50/日）→ 高 tier 争议可用 Sol。Astra 门禁全部不变，autonomous /
  exploration 不自动赋予 Astra 权限。
- 预算不变：$5.00 / $6.50 / L2 $1.50 / 付费 Reviewer $0.50；GLM 每日
  次数锁不恢复。无进展检测对免费模型与 Codex 一视同仁（现有熔断
  与 fuse 均与模型无关）。

## 3. 免费模型池发现依据（2026-11-30 17:55 实测）

- 目录：OpenCode Go list-models，33 个模型；`go.monthly_usage` 为 null
  的 chat 模型 4 个：beam-free、hy4-flash-free、hungerg-free、
  iceman-contributor-free。名称含 free 不是证据，目录 null + 探针
  list_cost 0 才是。
- 探针（只回 `{"ok": true}`，一次调用同时验可用性与结构化输出）：
  beam-free、hy4-flash-free、hungerg-free 均确认免费（list_cost 0，
  JSON 通过）；iceman-contributor-free 持续 HTTP 400 不可用；
  hungerg-free 首次探针曾遇 429（瞬时限流，重试后通过）。
- 池文件已落盘（含 confirmed_at、来源、每模型探针 token 与耗时）；
  审计链：beam → hy4 → hungerg → deepseek。真实任务表现（2026-11-29
  实测）已记入政策文件：hy4 代码分析最详细，beam 简洁，hungerg
  prompt token 开销大。

## 4. GitHub 及 CI 接入状态

- GitHub provider 已是真实实现（gh CLI，不传 token）；workflow 文件
  在 video-workbench-study 提交 `f678947`（本地，无 remote）。
- 本轮 CI 最小核查（全部落地，有测试）：
  - 验收身份 = 项目 + 提交 + 验收命令的哈希（accept_id），run-name
    为 `verify <commit> <accept_id>`；同提交不同验收配置的任务永不
    串认领；远程已接受但本地未存身份时 claim-first 认领。
  - 受控验收命令集：config.json `ci_verify_allowlist` 为项目 4 的
    12 条待验收命令原文；未列入的命令拒绝触发，扩展须人为决定。
  - 超时：周期 deadline 同时约束 git、gh api（60 秒）、verify（120 秒）
    子进程，下限 5 秒以便干净退出。
  - 信任边界：workflow 文件取自默认分支，候选代码改不了门禁；CI 最小
    权限（contents: read），无 secrets、不暴露模型凭据；本地 root
    verify 仍只是预检/分诊，不作自主验收证据。
- 仍阻塞：私有库未建、首次上传未授权（等用户明确点头）；Actions
  套餐/剩余额度未核实（gh 缺 user scope，404）。不扩大 gh 授权范围，
  请用户从账单页核实（或 `gh auth refresh -h github.com -s user`）。

## 5. 项目 4 真实施工还缺什么

1. 用户授权：建私有库并首次上传源码。只读预检已做（见下），通过。
2. Actions 额度核实（见第 4 节）。
3. 上传后：设 `ci_provider=github` + `github_repo`，确认无在途任务，
   再开项目 4 autonomous_mode（已批准，条件满足即开）；项目 5 继续暂停。
4. 首轮定时 18:16 的无人值守观察（手动触发已成功）。
5. 顺序不变：D1-D5 → 至少一个真正需要模型推理的 M1/M2/M3 → 真实 CI
   验收及跨周期恢复 → 基础可用版本 → 自动进入探索模式。

首次上传只读预检（未建库、未上传）：805 个已追踪文件，总计约 8.1MB，
最大 188KB，无 10MB 以上文件；.gitignore 覆盖 node_modules、dist、
models、*.bin 等，0 个 node_modules/dist 被追踪；凭据扫描只见 APIKey
等字段名与 `<redacted>` 占位，无真实密钥、无 .env、无凭据文件；
21 个提交，工作区干净（仅本次 workflow 修改，已提交 f678947）。
local_runner、数据库、凭据、私人素材均不在该仓库内。

## 6. 是否已产生第一个真实可保留成果：没有

本轮零模型派发，项目 4、5 全程 paused。可保留的成果是基础设施与
政策本身：切换后的定时入口、统一的路由政策、已确认的免费池、已落库
的项目 4 队列、CI 验收身份与受控命令集。第一个真实代码成果须等
第 5 节的条件满足后，D1-D5 施工才产生。

## 7. 其他本轮改动

- AFK 修正（V1.2 §3）：大创意进 deferred_ideas_json（db v9，另加
  explore_head），下一轮优先拆分（split_of），拆完父创意出列；成功轮次
  同样进入冷却；新提交落地可提前结束等待；等待事件写明后续条件
  （冷却到期 / 新提交 / 用户新需求）。15 个想法仍为默认指导，不再是
  每轮硬指标。
- UI（V1.2 §4）：探索与 Reviewer 提示词改为按产品真实使用窗口验收，
  不机械要求手机布局；无渲染证据标未验证。项目现状：前端无任何渲染/
  截图工具（无 playwright/puppeteer/vitest/jsdom，测试为 node:test
  逻辑测试）。可行路径是后续任务：在 CI 里用 ubuntu-latest 预装的
  Chrome 对 vite preview 截图并作为 artifact 上传；截图验收不能替代
  原生 Wails 桌面运行及系统集成验收。
- 代码提交：local_runner `f542e8d`（12 文件，+1002/-72），测试
  191/191（177 V1/V1.1 + 14 新）；video-workbench-study `f678947`
  （workflow）。生产 DB 已随 connect 升至 v9（仅加列，5 项目 / 35 任务
  完好，副本上先验后在真库执行）。
- 卡 1（2026-12-01 04:01 到期）按 V1.2 §7 不动，不主动烧额度。
