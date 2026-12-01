# D5 连续验收失败与 T0 调度死锁 / 环境恢复 guard / 验收证据链

日期：2026-12-01。来源：local_runner 提交 20d3aac、6301f78；DB v11。
对应产品：视频工作台（项目 4）。状态：已修复并回归验证（314/314）。

## 现象

- D5（[D5-U6-repair-2] 仅补 @radix-ui/react-tooltip 依赖）两次修复均失败，
  每次都是 code OK ×3 → L0 verify exit 1 ×3，从未到达 SSK。
- T0 聚合验收依赖 D5，被 D5 阻塞。
- 17:19 首次报告死锁后约 2 小时、4 轮周期零新事件。
- 01a-M2（M2-U3）因磁盘不足（/tmp 剩 101MB，需 250MB）blocked，
  重启后 /tmp 已恢复，但 guard 仍按陈旧 last_error 阻止重试。

## 根因（两处控制层缺陷 + 一处证据链缺陷）

1. **problem_solve 只取最老 blocked 任务（LIMIT 1）**。17:19 它取了
   01a-M2，其 guard 因“错误文本与上次 problem_solve 相同”而拦截，
   于是直接 return False，不再尝试排在其后的 D5（c28f-0）与 M3
   （c28f-1）。plan 无产出 → diagnose_stall 判死锁并 pause 项目 →
   后续周期对 paused 项目零派发、零事件。
2. **guard 以陈旧 last_error 文本判重**。环境类错误（磁盘不足）的文本
   是陈旧的——/tmp 重启后已恢复，但 last_error 仍写“磁盘不足”，
   所以 guard 永远拦住它，环境好了也得不到重试。
3. **验收证据不可归因**。verify.log 只记无时间戳、无任务 ID 的裸 exit
   码与构建输出；事件只存 "verify exit 1" 一句，不存失败子段 /
   stdout / stderr；advisor 诊断入库时被截断。D5 的根因只能靠复现 +
   推理定，不能直接读证据。

另：D5 失败本身的根因是 coder 未真正完成 npm install（只改
package.json、未更新 lockfile / node_modules），致 npm ls 或 diff 计数
段失败。verify_cmd 本身正确（干净安装复现 exit 0）。

## 修复

- **20d3aac**：problem_solve 改为取全部符合条件的 blocked 任务
  （replan_requested=0 且是某 pending 任务的前置），逐个过 guard，
  跳过被 guard 拦的，对第一个 guard 通过的执行原分类/动作逻辑。
  保持“每周期至多一个 problem-solve 动作”。
- **6301f78（环境 guard）**：新增 `_env_recovered(task, project)`——
  重跑任务 preflight（声明工具 + 磁盘 + 工作区），并核查错误中点名
  的工具（它可能不在 env_requires 里）。两者都通过才算恢复。
  guard 对 env 类错误且文本相同时重查实际环境，恢复了就放行，
  未恢复继续 blocked，并把新鲜 preflight 原因写回 last_error。
  `_problem_solve_one` 的 env 分支同样先重查 preflight，通过才 retry。
  guard 不删，重试上限、预算、L1/SSK 门禁不变。
- **6301f78（证据链）**：新增 `task_evidence` 表（DB v11，append-only），
  每行含 task_id、attempt_id、base 或 commit SHA、acceptance_id
  （CI run id）、起止时间、完整退出码、stdout 与 stderr 分存。
  `persist_task_evidence` 同时写新表与 `last_evidence`。
  `verify.log` 与 `verify.err.log` 每轮写归属头
  （task/attempt/started_at）。task() 传入 attempt_id、base_sha、
  started_at。

## 验证证据

- 回归测试：新增 env guard 3 个（磁盘恢复重试、仍坏则 blocked 并
  记录新鲜原因、工具装好重试）、证据链 5 个（两次尝试都保留、关联
  字段齐全、acceptance_id、日志头、按 attempt 定位）。全量 314/314。
- 生产验证一轮：v11 迁移已应用（user_version 11），verify.log 头已
  生效，M3 替换 code/L1 均 OK。M2 验收 vrf-e6da267842 于 12:46 通过
  （commit e3544c2，基线即 D5 的 539e214，D5 改动被该验收覆盖）。
- 环境恢复自愈逻辑由单元测试验证；生产当时无 env-blocked 任务，
  未做人为故障演练，按用户决定等待真实异常自然检验。

## 边界

- 不删 guard，不让所有 blocked 任务无限重试。
- 不扩建审计框架：task_evidence 是长期资产，继续沿用，不扩建。
- 不擅自兑卡、不削弱 L1/SSK 验收、不重复调已完成 coder 任务。
- $0 新增现金；GitHub Actions 休眠。
