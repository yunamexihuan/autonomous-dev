# 验收环境不兼容：SSK 工作副本无 .git，git 验收命令必然失败

- 现象：T0（恢复发布页、分栏设置中心与路由）SSK 验收在同一候选提交 ef7d0d2 上连续失败 3 次，均为 `error: Could not access 'HEAD'`，且被误标为代码失败（CODE_FAILURE），流水线重复派发同一注定失败的验收。
- 根因：SSK 使用文件同步工作副本，不包含 .git（`_assemble_workcopy` 的 `_deny_check` 明确拒绝 .git、凭据与认证材料，属安全边界）。T0 的验收命令含 `git diff --check HEAD -- frontend/src`，在 SSK 上永远取不到 HEAD。SSK 不走 GitHub 拉代码，因此“提交未推送”是错误归因（已撤销；19 个提交后补推仅作资产备份，不修复该问题）。
- 证据：SSK 回传 `ssk-work/vrf-305f7e7173/output/stderr.log` 仅一行该错误，stdout 为空，exit 1；其 work/ 目录经 find 确认无 .git；`&&` 链式证明 rg 段已通过（rg 若失败则 git 不会执行），只有 git 段失败。本地 L0 在同一提交上通过。
- 修复：
  - T0 验收命令改为 `rg -q 'PublicationPage' frontend/src`；原 `git diff --check` 由可信控制层负责，空白检查以任务 base SHA（3c4becc）为基线重做（`git diff --check 3c4becc HEAD -- frontend/src`，exit 0），两部分证据齐全方可认定通过。
  - d469 构建验收同样拆分：`git status` 与 `git archive HEAD` 的用途是确认工作树干净与打包已提交源码；前者放可信层（实测工作树干净），后者由已授权的文件同步机制替代（`build_context` 为全部跟踪文件，SSK 用 `cp -R` 复制已同步源码进隔离临时目录再构建）。
  - 控制层新增确定性验收前提检查：`capabilities.requires_git_metadata()` 扫描验收命令中的 `git` 调用；`runner.task()` 在派发前拦截，含 git 的 SSK 验收命令直接 block（ENV_BLOCKED），零模型调用；`ENV_FAILURE_MARKERS` 增加 `Could not access 'HEAD'` 与 `not a git repository`，归因不再误判为代码失败。
  - allowlist 增加两条 git-free 验收命令（T0 rg、d469 cp 构建）；回归 334/334（含 2 个新单测）。
- 验证：T0-2 以新命令通过 SSK 验收（ci_acceptance exit 0），done；d469 待运行验证。
- 边界：不向 SSK 传输 .git 或长期凭据，不扩大执行权限，不降低验收标准（T0 的 rg 检查与 d469 的 196/196/0、构建、dist 检查全部保留）。验收命令的 git 部分只可移至可信层，不可直接删除而不补证据。
- 提交：local_runner 2473ac0（验收前提检查）、e7e472c（模型池刷新）；同步 v0.5。
