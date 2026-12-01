# Blocked 任务诊断（2026-12-01，确定性核查，无模型规划）

> 目的：保留本轮诊断结果，避免明日规划重新研究相同问题、重复消耗模型额度。
> 核查方式：直接读代码/配置/DB，不调模型、不重新规划。规划次数当日已达 6/6 上限（后自然恢复，见末尾）。

## 基线

- 视频工作台仓库 HEAD：`2a687767bbfbc63ff2b2c0e055b0c4026838cd3d`
- tsc：0 错误；测试：196/196 通过；前端生产构建：`npm run build` 通过（dist/ 产物已生成，504ms）。
- **注意**：196 测试通过 + tsc 0 错不等于业务功能完整。M1 暴露的缺口即为明证（见下）。

## D3 — [D3-U4a] 四处 beginModuleRun 传 taskId（ASR/Render）

- 状态：**未解决**，保留 blocked。
- 验收：`test "$(grep -c 'taskId:' src/pages/IndependentModulesPage/IndependentModulesPage.tsx)" -ge 4`
- 实测：`taskId:` 仅 **1 处**（IndependentModulesPage.tsx:150，提交路径调 `startModuleDownload({taskId: taskID, ...})`）。
- 四处调用点均不传 taskId、不接返回值：
  - :143 提交（`beginModuleRun("独立任务", [...])`）——接返回值并传给 startModuleDownload（即唯一的 1 处）。
  - :215 Local ASR（`beginModuleRun("Local ASR", ["asr"])`）——随后 `startModuleASR({...})` 不带 taskId。
  - :230 Local translation（`beginModuleRun("Local translation", ["translate"])`）——随后 `startModuleTranslate({...})` 不带 taskId。
  - :273 Local render（`beginModuleRun("Local render", ["burn"])`）——随后 `startModuleRender({...})` 不带 taskId。
- 已修复的部分：可空 `activeModuleTaskID` 已改为 `moduleRun?.taskID ?? ""`（:42），并有 `if (!activeModuleTaskID || !busy) return;` 守卫（:48）。L1 原驳回点（可空值未 narrow）已消除。
- 待做：三个本地处理接 beginModuleRun 返回值并传 taskId 给对应的 start 函数（共需再补 3 处 `taskId:`）。需代码改动，等规划。

## D5 — [D5-U6] 补 @radix-ui/react-tooltip 真实依赖

- 状态：**未解决**，保留 blocked。
- 验收：`npm ls @radix-ui/react-tooltip` 成功 + tsc 无 react-tooltip 报错 + `git diff --name-only HEAD` 恰好 2 个文件。
- 实测：
  - `frontend/package.json` dependencies 中**没有** `@radix-ui/react-tooltip`。
  - `frontend/package-lock.json` 中 0 处提及 react-tooltip。
  - `frontend/src` 中无 react-tooltip 引用。
- 明确修复方案（顾问诊断已给出）：只跑 `npm install @radix-ui/react-tooltip@^1.1.0`，不改 frontend/src（此前 L1 驳回正是因为多改了一个受控源码文件，diff 计 3 个文件而非 2 个）。安装后恰好改 package.json + package-lock.json 共 2 个文件。
- 待做：执行上述安装并验收。需代码改动，等规划（不直接在终端跑 npm install 改代码，改动走流水线）。

## M1 — [M1-U1] 恢复真实 GetUsageSummary（Sol）

- 状态：**未解决**，保留 blocked。**这是测试覆盖缺口的典型例子**。
- 验收：tsc 无 UsageSummary/GetUsageSummary 报错 + 四个前端文件无 `刊例|参考价`。
- 实测：
  - **Go 侧根本没有 `GetUsageSummary` 方法**（`grep -rn GetUsageSummary --include="*.go"` 全仓 0 结果）。前端 `frontend/src/services/productApi.ts:413` 经 `safeCall(TranslateHandler, "GetUsageSummary", ...)` 调用，但 Go 绑定上不存在该方法，运行时调不到真实数据。
  - `internal/presentation/wails/translate_handler.go` 有 `llmAuditPath()` 辅助函数（返回 `configDir/video-toolkit/logs/llm_audit.jsonl`），但没有任何方法使用它。
  - `frontend/src/components/settings/providers/UsageTab.tsx:61` 仍有：`按官方刊例价估算（¥）；未收录的模型按 DeepSeek 参考价计算。`——验收 grep 要求 0 匹配，实测 1 处。
  - 已修复的部分：`translate_handler.go` 的 import 已含 `"strings"`（L1 原驳回点已消除）；tsc 0 错。
- 待做：Go 侧实现真正的 GetUsageSummary（读 llm_audit.jsonl 返回真实用量）+ 去掉 UsageTab 的刊例/参考价文案。需代码改动，等规划。
- **教训**：196 项测试全过、tsc 0 错，不能证明业务调用链完整。后续验收应验证完整业务调用链（前端调用 → Go 绑定方法存在 → 真实数据源），而不只是类型检查和前端测试数量。

## 规划额度

- 2026-12-01 当日规划次数曾达 6/6 上限，D3/D5/M1 的替换任务当日无法规划。
- 后续自然恢复后（plan_attempts_today 回落），流水线自主恢复规划和施工，无需等待 GPT 或用户批准。
- 本文件供明日规划直接复用，不再重复核查上述事实。

## 相关提交（local_runner）

- 752fb91 能力授权实现（289/289）；4c96174 提案文档；41fa4a2 无 diff 任务用 base_sha 验收；7deb888 构建能力加入白名单（现 16 条）。
- 任务 -1/-2/-3/-4 均已 done（SSK 验收通过）。-4 为前端生产构建通过（vite build，dist/ 产物），**不是**完整 Wails 桌面程序构建通过。
