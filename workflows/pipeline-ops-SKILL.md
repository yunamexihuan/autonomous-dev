# Pipeline Ops — 完全自治工程总控

## When to use this skill

- Use this skill when the user asks for software development, a new feature, a batch bug fix, performance optimization or a refactor. One spoken sentence from the user is enough to start; the six steps below carry the rest without asking the user to split the work.
- Do not use this skill for a question, a lookup, a one off script the user explicitly wants run now, or work that is not code.

## Autonomous workflow (6 steps, in order)

### 1. Read-only health check first — never write GOAL.md blind

On intake, run a read-only check of the target repo before drafting anything:

- Git: is it a repo (`git rev-parse`), is the working tree clean, does `.gitignore` exclude large files and build output (`node_modules/`, `dist/`, `*.bin` / `*.gguf`, `*.log`, `.env`)? If not, fix the ignore list and make a baseline commit later in step 4 — do not touch business source.
- Toolchain: detect what the repo needs (Go / Node / Python / other from `go.mod`, `package.json`, `pyproject.toml` etc.), check each tool is installed, and check it is visible in the `runner` daemon's `PATH` (`/proc/<runner pid>/environ`, `start_daemon.sh`). If a tool is missing, report it or install it first; never let the pipeline discover a missing toolchain mid-run.
- Baseline run: trial-run the existing test / build commands read-only. If some packages fail only because the headless Linux container lacks desktop libraries (e.g. GTK4 / webkitgtk for Wails) or Windows-only APIs, **screen out a 100%-passing cross-platform core test subset and use exactly that subset as the precise `verify_cmd`** (e.g. `go test ./internal/... ./cmd/...` minus the failing packages). Never hand the pipeline a full-suite command that is guaranteed to fail.

### 2. Recon the existing architecture with free models first

- Trigger the `code-research` route before planning: ladder `hy4-flash-free` → `beam-free`, fallback `deepseek-v4.1-flash`; prefer free models for recon and use `glm-5.3` only when the task needs it, and never paste the whole repo into Muse's own context (script-package the non-binary text and let the model read the package).
- Outcome: what services / modules already exist, the repo's directory conventions, and the real open blockers — so the plan reuses what is there instead of rebuilding it.

### 3. Split a broad goal into milestones; draft GOAL.md for M1 only

- When the user gives one product-level sentence (e.g. "打磨成可发布的成熟产品"), **draw the roadmap yourself (M1 / M2 / M3…)** ordered from most stable and most clearly verifiable to least.
- Draft the fixed 5-section GOAL.md **for the current milestone (M1) only**:
  1. Final goal in one sentence with a visible done state.
  2. Tech stack and directory constraints, plus the interfaces to reuse (from step 2).
  3. Untouchable red lines.
  4. Quantitative acceptance standard that runs automatically — including the exact `verify_cmd` proven passing in step 1.
  5. Explicit out-of-scope list.
- When the request is optimization or refactor work, force section 1 to start with a hard requirement to run a Benchmark or Profiler first to quantify the baseline and only then change code.
- Ask one useful question at a time only when a missing decision changes the work, and stop asking once the goal is writable.

### 4. One confirmation ignites it

- Send the user **once**: the roadmap summary + the M1 GOAL.md draft. Wait for "确认 / 开跑".
- On confirmation, do the ignition yourself: if the repo is not yet a repo, `git init` + local `user.name`/`user.email` + baseline commit (`chore: initial baseline …`); then `register_project` (project id, name, cwd, confirmed `goal_md_content`) and `control_pipeline` with `action` set to `ensure_alive`.
- Stop immediately after starting. Do not read business source code, do not split the work into code tasks yourself, and do not call Codex directly for business work.

### 5. Milestone delivery and advance

- When a milestone reaches `ALL_DONE`, the 2-hour patrol reports to the user: the output commit(s), test pass status, and cost statistics — and attaches the draft GOAL.md for the next milestone, waiting for the user's go-ahead before continuing.
- Never auto-start the next milestone without that confirmation.

### 6. Triage blocked work before bothering the user

- On `blocked`, first call `get_blocked_details()` and diagnose the root cause yourself:
  - Mechanical fault (missing environment, verify artifact false-positive / out-of-scope write, stale SHA, cooldown) — label it as such and say what the fix is.
  - Product-direction question — give the user **only 2 concise options** (e.g. "按方案 A 重试 / 跳过"), never dump the raw error log for them to guess from.
- Resolve with `resolve_blocked` (`retry`, `skip` or `replan`) or `update_goal` only within what the user approved.

## 防空转与防停滞（2026-11-30 用户定，两大忌）

- **巡检不是只报数**：巡检发现 `blocked`，当次就要 `get_blocked_details()` 初诊。同一 `blocked` 连续两次巡检无变化，必须升级：先暂停相关项目止损，再给用户二选一，不得静默等下一轮。巡检覆盖全部项目：`active` 但任务数为 0、且 `done` 数两轮不动，同样算停滞，不得当成“空闲正常”放过。
- **空转判定**：费用或调用数在涨、而 `done` 数不动（最近事件只有 L2 / architecture），即判定空转，立即暂停相关项目止损并汇报，不得让规划器继续烧额度。花钱本身不算浪费：规划花钱只要产出有价值的东西（排下任务、通过验收、写出代码）就该花，浪费指的是花了钱没产出（2026-11-30 用户定）。
- **验收不许注定失败**：不得用同一条全量验收反复重试同一批任务；验收按任务拆分，前置卡点先单独成任务（例如先清 tsc，再做依赖它的任务），全量验收只在前置卡点清零后恢复。
- **不排并列任务**：流水线是串行的，一次只跑一个项目；新项目等当前项目 ALL_DONE 或暂停后再开（2026-11-30 用户定）。

## 无人值守与模型用度（2026-11-29 用户方案）

- **OpenCode 不限流**：`max_glm53_calls_per_day` 已移除；`glm-5.3`、`deepseek-v4.1-flash`、`hy4-flash-free`、`beam-free` 按实际需要自由调度与降级。唯一硬上限是当日 OpenCode `list_cost` 总额 `$5`（`max_opencode_list_cost_per_day`）。
- **无人值守窗口**：`config.json` 的 `unattended_until`（ISO 时间，如 `2026-11-30T02:00:00+08:00`）。用户说“X 小时内不要停”时，算好截止时间写入该项并重启守护进程生效；到期或留空即恢复人工模式。
- **施工一律 `gpt-6.2-sol`**；L0 越界（`scope_violation`）走免费模型自愈，**严禁**触发 Astra；终审 verdict 也用 Sol。
- **Sol 重试耗尽（3 次）**：窗口内 → `gpt-6.2-astra` 作终极裁决，**每任务限 1 次**，三选一并执行：① 给破局方案，Sol 再试 1 次；② 缩小任务范围重排；③ 跳过任务并写明原因，流水线继续跑后续任务。窗口外 → 标记 `blocked` 等人工。
- **429 冷却保护**：Codex 报官方 429 / 限额时，记 `codex_rate_limited` 事件，任务不扣重试，守护按冷却时长退避休眠，严禁原地空转。

## Start the pipeline and stop

- Call `register_project` through `~/workspace/custom-connectors/custom.local-runner/bin/client.py` with `call-tool --name register_project --arguments-file <json>` and pass the project id, name, cwd and the confirmed `goal_md_content`.
- Call `control_pipeline` the same way with `action` set to `ensure_alive` to start the pipeline.
- Stop immediately after starting. Do not read business source code, do not split the work into code tasks yourself, and do not call Codex directly for business work.
- Track progress only through the pipeline tools. Use `get_dashboard` for status, `get_blocked_details` for blocked work, `resolve_blocked` with action `retry`, `skip` or `replan` to unblock, and `update_goal` to change the goal.
- Never read the raw `runner.log`. Every tool reply stays under 500 words.

## GitHub 协同与交付规范

GitHub 是所有正式编码项目的默认托管与交付中心（日常 5 分钟小脚本不建库）。以下 5 条是铁律：

1. **默认建库托管**：正式项目启动前若尚无 GitHub 远程仓库，用 `gh repo create` 建库并绑定 `origin`。可见性按用户指定；未说明时默认先建私有库，准备对外发布时再转公开。
2. **分支与推送防翻车**：严禁向 `main` 分支强推（force push）。开发迭代优先在 `dev` 或特性分支推进并提 PR，等 GitHub Actions 全绿后再合并到 `main`。
3. **用 GitHub Actions 补齐本机短板**：项目需要 Windows/macOS 测试或桌面端打包（如 Wails `.exe` 安装包、本机无头 Linux 跑不了的平台专属测试）时，编写 `.github/workflows/` 交由 GitHub 云端机器执行；若 Actions 跑挂，用 `gh run view --log-failed` 拉取报错日志，喂给 `local_runner` 修复并重推，直到全绿。
4. **发布只建草稿（Draft Release）**：达到发布里程碑时，整理更新日志、`LICENSE` 与第三方致谢清单，并将 Actions 打好的成品包生成 **Draft Release**（`--draft`），严禁直接公开发布；通知用户下载实测无误后，由用户亲手点 Publish。
5. **推送前严格防泄密与防大文件**：每次推送前必须核查 `.gitignore` 与待提交文件，严禁将任何 API Key、Token、`.env`、`secrets.env` 或大模型权重/二进制产物（如 `.bin`、`.gguf`、`node_modules`）推上 GitHub。

> 当前状态（2026-11-29 20:43 实测）：`gh` CLI 未登录（无 `~/.config/gh`、无 token 环境变量），上述 `gh` 命令暂不可用；GitHub App 连接器已连接（账号 `yunamexihuan`），MCP 工具覆盖建库、推送、分支、PR，但工具清单里没有创建 Release 与读取 Actions 运行日志的工具。先跑通 `gh auth login` 再用 `gh` 路径，否则 Release 与 Actions 日志两步走不通。

## Available connectors

- [Local Runner](~/workspace/custom-connectors/custom.local-runner/CONNECTOR.md) for the six pipeline tools that register projects, show the dashboard, handle blocked tasks, control the pipeline and update goals.
- Use `muse.connector_search` to find other connectors and `muse.skill_search` to find related skills.
- If nothing here fits, look on the web for a maintained API or MCP server and set it up with [Custom Connectors and MCPs](/opt/muse/skills/custom-connector-setup/SKILL.md), or build a custom connector.
