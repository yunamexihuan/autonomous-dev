# UI 设计资源研究报告：为自主开发系统选型

日期：2026-11-30。方式：三组并行公开调研（GitHub README / 官方文档原文核实）+ 本地实测对照。只研究，未安装、未改代码、未调用付费服务，费用 $0。

目标项目：Video Toolkit 桌面视频处理工作台（Wails v3 + Go 1.25 + React/TS，约 212k 行）。真实场景：视频导入、批量处理、转录与字幕、翻译、任务队列、进度显示、错误恢复、日志、导出。

本地实测补充（2026-11-30 读 `frontend/package.json`）：前端用 **Tailwind CSS v4**、**framer-motion 12**、Radix UI primitives、lucide-react、shadcn 风格基建（clsx、tailwind-merge、class-variance-authority）；**无 playwright / puppeteer / vitest / jsdom**——视觉验收工具链目前为零。这两个事实直接决定了下面若干判断。

证据级别：= 官方 README/官网原文；= 目录站/评测文章转述；= 由已确认事实推出；= 需进一步核实。

---

## 一、结论先行：价值排序

| 排名 | 资源 | 角色定位 | 费用 | 一句话理由 |
|---|---|---|---|---|
| 1 | **Impeccable** | UI 审查主干 | 免费，Apache-2.0 | 唯一同时有确定性检测（62 条规则）、评分评审、持久设计上下文（PRODUCT.md/DESIGN.md）且有 Operate 应用模式的 |
| 2 | **UI UX Pro Max** | 设计系统真源 | 免费，MIT（Premium 另售，不买） | 可检索知识库 + `--persist` 落盘 MASTER.md + tokens，跨轮防漂移；行业规则含 Photo/Video Editor |
| 3 | **Unslop（heydamir 原版）** | 每屏红线审查 | 免费，CC BY 4.0 | 截图先行、9 遍固定顺序、达标就停；三者中最贴合 dashboard/app 屏 |
| 4 | **better-ui + better-motion** | 数值规范层 | 免费，MIT | 圆角/描边/按压/时长全是精确数值；本地已装 better-ui 但版本旧、参考文件缺失，需更新 |
| 5 | **Hallmark** | 底线门 + 机械 lint | 免费，MIT | Floor 不可豁免门 + token 纪律 + sloplint 真浏览器 8 宽度检查；但营销页主题/结构须主动禁用 |
| 6 | **Emil Design Engineering** | 动效规则 + 压测 | 免费，MIT | 动效四问决策框架 + break-ui 最坏数据压测 + learn-taste 沉淀 DESIGN.md；纯提示词，无视觉检查 |
| 7 | **Vercel Agent Skills** | 代码审计门（备选） | 免费，MIT | web-design-guidelines（100+ 条）+ react-best-practices，file:line 出清单；但运行时拉最新规则，需 pin 版本 |
| 8 | **Taste Skill** | 只借模式，不引入 | 免费，MIT | 明确写着 "Not for dashboards or app screens"，与工具型应用目标冲突；只借其“浏览器实测 + 完成门”流程 |
| 9 | **Liro** | 可选免费组件采样 | 免费 93 个组件；Pro $179（不买） | React + Tailwind 组件库，与本项目栈兼容，但只服务“搭建”，无任何审查能力 |

**最关键的共性缺口：9 个资源没有一个能做视觉验收**（看渲染截图、比对一致性）。视觉验收环必须自建（Playwright/无头 Chrome 截图 + 规则门），这是本项目前端目前完全缺失的一环。

---

## 二、逐个资源

### 1. Impeccable（pbakaus/impeccable）——最值得深入

- **是什么**：技能 + 确定性引擎 + CLI + Hook + Live 模式的工程化工具，不只是提示词。Apache-2.0，作者 Paul Bakaus。24 条命令（polish、bolder、quieter、critique、audit、harden、onboard、animate、live、generate、shape、init、document、extract 等）；62 条确定性反套路规则（默认 Inter、紫蓝渐变、卡片套卡片等）；自包含引擎二进制；PRODUCT.md / DESIGN.md 两个持久上下文文件；四种模式（Persuade 营销页 / Operate 应用界面 / Read 文档 / Experience 作品集）。
- **状态**：极活跃。119,274 stars、3,980 commits、130 releases；skill v4.12.0（2026-11-28），引擎 0.1.32，最近 push 2026-11-29。代价是版本 churn 快，须 pin 版本；有粗糙边角（如 cramped-padding 对 clamp() 的误报）。
- **真判断还是包装**：四者中最接近“真改善”。62 条规则是确定性检测，不走 LLM、不用 API key，能稳定拦住已知的 AI 套路；critique 是打分式 UX 评审，audit 按 P0–P3 排无障碍/性能/主题/响应式问题。但它只能判定“是否撞上已知套路”，不能判定“设计是否好”——审美走向仍靠 LLM + playbook。
- **真实规范/工具**：`npx impeccable detect src/`、`detect <URL>`、`--json`、`--sarif`、`--github`，退出码 2=有发现、1=扫描失败；设计 Hook 在 agent 每次改 UI 文件后自动扫描；Live 模式打开 dev server，点选元素热换变体、采纳后写回源码（支持 Vite、Next、SvelteKit、Astro、Nuxt、纯 HTML）；另有 Chrome 扩展做可视化覆盖。
- **桌面适用性**：Operate 模式就是给应用界面用的；harden 覆盖错误、i18n、溢出、边界态，onboard 覆盖首次使用与空态——直接对应导入失败、转码错误、空队列、日志等场景。但两条硬边界：① 检测器、Live 模式、generate、Hook 只支持 Web（HTML/CSS + 浏览器），原生审计只读 SwiftUI/Compose/React Native/Flutter 源码；② 对 Muse 的安装说明明确写着：Muse 只有 user-scope 安装，**没有原生 Hook 与子代理**，相关角色从 `reference/degraded/` 内联运行。Wails 前端是 React/TS Web UI，detect 可扫前端源码、也可指到 dev server URL，但 Live 模式能否接 Wails 的 dev server、Hook 在本系统里能否落地，。Go 后端、原生窗口、视频管线它不管。
- **审查与验收**：建议循环：init 写 PRODUCT.md（写清：本地视频处理工具，不是营销站）→ document 把现有视觉沉淀为 DESIGN.md → 每个 UI 里程碑后跑 critique + audit（P0 阻塞）→ detect --sarif 作为门禁。注意本项目既定约束（GitHub Actions 视为无可用额度、预算 $0），SARIF 门禁**不要**依赖 Actions，应放在本地流水线的 verify 步骤里跑。另外：Hook 在无人值守运行时会在模型审批之外执行、首次运行可能下载引擎二进制，接入自主循环前须先审 Hook 与遥测设置（可用 `telemetry off` 关上报）。
- 证据：https://github.com/pbakaus/impeccable ；https://www.impeccable.style/changelog/

### 2. UI UX Pro Max（nextlevelbuilder/ui-ux-pro-max-skill）——设计系统真源

- **是什么**：可检索设计知识库 + Python 检索脚本 + 设计系统生成器 + CLI 安装器，不是单一提示词文件。MIT 开源；另有付费 Premium（品牌/Logo/企业级 token 架构等，不买）。创建 2025-11-30；156,163 stars / 16,465 forks / 332 commits / 41 releases（GitHub 页面数字，星数异常高，未独立核实）；当前 v2.0；7 个 skill 打包（主 skill + design-system、design、ui-styling、brand、banner-design、slides），支持 20+ 种 agent。
- **真判断还是包装**：三者中“工程化”最强：本地 CSV 数据 + Python `search.py`（仅标准库，**不联网、不装包**），BM25 排序 + JSON 条件规则；`--design-system` 可一次生成完整设计系统；`--persist` 落盘为 `design-system/<slug>/MASTER.md` + 可选 `pages/<page>.md` 覆盖、`preview.html`、`tokens.json`（DTCG）/`tokens.css`。但“推理引擎”是检索排序而非模型推理，审美判断仍靠 LLM；它解决的是“无依据、token 不一致、每次重选”，不是“自动有品味”。对自主系统价值最大的一点是**设计系统可落盘、可跨轮复用、可防漂移**。
- **真实规范/工具**：80 种可检索风格（51 激活）、194 种配色、74 组字体搭配、25 种图表类型、22 个技术栈、141 条 UX 指南、194 条行业推理规则、105 个精选图标、17 个 GSAP 动效预设、34 种 landing 结构；三个设计旋钮：variance（视觉差异）、motion（动效等级）、density（密度）。`uipro` CLI（`uipro init --ai <平台>`）；`search.py` 支持 `--domain style/product/typography/ux/icons/chart/stack`、`--stack`、`--tokens dtcg|css`、`--rtl`、`--preview`、`--persist`。
- **桌面适用性**：22 个栈明确含 Desktop：JavaFX、WPF、WinUI 3、Avalonia、Uno Platform、UWP；另有 React、Next.js、shadcn/ui、Vue、Svelte、SwiftUI、Flutter 等。**未列出 Wails、Electron、Tauri、Go**——前端（React + shadcn）部分可直接用，桌面壳部分无现成指导。行业规则中与视频工作台最接近的：**Photo/Video Editor**、Developer Tool / IDE、AI/Chatbot Platform、SaaS；图表 25 种覆盖进度/分析类屏。UX 指南中与工具型应用直接相关的：弹性文本与紧凑 UI（长 token/芯片/badges 不裁剪、可操作的 `+n` 展开、颜色不能是唯一含义）、表单错误处理（清除已修复错误、保留输入、未保存警告、撤销、对话框焦点）、无障碍（对比度 4.5:1、焦点可见、键盘导航）。
- **审查与验收**：关键区分——**视觉验收不是本 skill 自带的，是它所属的 "Website Design Stack" 组合的**。该组合：知识层 = ui-ux-pro-max；品味层 = Anthropic 官方 frontend-design 插件；组件层 = shadcn MCP；**视觉反馈层 = Playwright MCP + Chrome DevTools MCP**（真 Chromium 看屏、点、改尺寸、截图、读控制台、无障碍快照）；自动审查 = `design-review` subagent（7 阶段审计，含 WCAG AA、多视口，按严重度排序）。本 skill 自身只有交付前检查清单与“换肤检查清单”。动效与一致性靠 MASTER.md + pages 覆盖（已存在则 `--persist` 跳过不写，除非 `--force`），这是防自主循环漂移的最实用机制。
- 证据：https://github.com/nextlevelbuilder/ui-ux-pro-max-skill

### 3. Unslop（heydamir/unslop）——每屏红线审查首选

- **是什么**：纯设计师红线审查 Skill（SKILL.md + `references/`），作者设计师 Damir Sokolovsky（X 上 Unslopping 系列作者），CC BY 4.0（商用需署名 + 回链）。创建 2026-10-29；23,838 stars / 1,511 forks / 仅 40 commits——爆红快、历史短，成熟度低于 Hallmark 和 UI UX Pro Max。支持 Claude Code / Codex / Google Antigravity。
- **同名混淆警告**：至少 3 个同名不同项目。`avivgerz-hue/unslop` v2.1.1：72 条规则 linter、WCAG + APCA 对比引擎、10 个预设、CLI + MCP（2026-11-07）；`marcosnovo/unslop-design`：72 个编号修复、`slop-scan.py` / `unslop-score.py` 打 0–100 分、编辑后 hook + GitHub Action（2026-11-03，约 16 stars）。二者都不是 heydamir 原版；若要“可量化门禁”，应明确指名 marcosnovo 分支，不要以为原版自带评分。
- **真判断还是包装**：三者中“设计师判断”味道最浓的一个，但仍是规则编码，不是模型。工作流：先看屏（能跑应用/开浏览器截图就截图，“判断人看到的，而不是只看代码”）→ 按 `references/signals.md` 逐条审计、每条一行为什么、在哪 → 诚实定级（重 slop 走全流程、轻 slop 只抛光、无 slop 就明说只给 2–3 条小建议）→ 写 5 行方向（产品、性格、世界、承载色彩的一两个瞬间、签名细节）→ 按固定顺序做 **9 遍**：间距 → 颜色 → 图标 → 文案 → 字体 → 布局 → 细节 → 视觉 → 动效。顺序本身就是判断：间距先行、文案先于字体/布局、视觉与动效最后。对“去 AI 味”有效；对信息架构、任务流本身无直接帮助。
- **真实规范/工具**：`references/tokens.md` 给每遍的精确值（4px 间距 scale、单 accent、两档字重等）、`signs.md` 检查清单、`visuals.md`、`refs.md`、`effects.md`。工程工具较弱：可选 `scripts/snapshot.mjs`（Playwright 截图）与 `scripts/story.mjs`（故事视频，需 Playwright + ffmpeg）；可交付 `unslop-story/story.html`（原屏独立副本 + 3–5 个可见步骤）。**无组件库、无 token 导出、无 CLI/MCP、无评分**（那些属于上述两个同名项目）。
- **桌面适用性**：三者中最贴合。README 明确适用 React、Vue、Svelte、Tailwind、纯 HTML/CSS，场景含 dashboards、apps、landing pages。视频工作台前端正是 React + TypeScript，导入/队列/进度/转录/字幕等屏本质上是 dashboard + app 屏。可直接用的：9 遍顺序（尤其间距、颜色、图标、文案、动效五遍对工具 UI 收益最大）、“功能、内容、章节顺序不变，只改每个尺寸/颜色/措辞是否 deliberate”、图标统一为单套线图标（如 Lucide）、去 emoji 标签、去无意义循环动效（`animate-pulse/ping`、shimmer、漂浮）。缺失：无 Wails/桌面壳规范，无队列/进度/错误恢复/日志/导出等工具状态的专门规则；文案规则偏营销去 hype，需自行补工具文案（状态、耗时、失败原因、重试）。
- **审查与验收**：闭环：**截图先行 → 逐条审计清单（带文件位置）→ 先提方向、未改代码前可纠偏 → 9 遍按序改 → `story.html` 留前后对比步骤**。若屏已达标，明确说“已够好”而不重做——这对自主循环很重要，可防无限打磨。动效：删无故循环、删 `transition-all`、删卡片 `hover:scale`；只保留解释状态变化的动效（hover 快速颜色/表面变化、按压微缩、菜单淡入上浮几像素、数字 tween），一个缓动曲线。
- 证据：https://github.com/heydamir/unslop ；https://github.com/heydamir/unslop/blob/main/skills/unslop/SKILL.md

### 4. better-ui + better-motion（jakubkrehel/skills）——数值规范层

- **是什么**：纯 Markdown 的 Agent Skill，不是组件库、不是设计系统、没有脚本和代码。仓库 `jakubkrehel/skills`，13,103 stars，185 commits，创建于 2026-07-10，当前 commit `672ae44`；better-ui 本身 2026-11-17 更新，仍活跃。MIT。注意同名混淆：另有 boraoztunc 版、Moddingflow 的 better-design、aladicf 的 better-web-ui，都是不同项目；本地已安装的是 **jakubkrehel 版**（本地 SKILL.md 末尾自注 pinned commit `d574cc8…`）。
- **better-ui**：把模糊的“好看点”换成可判定的数值：嵌套圆角 = 内圆角 + padding、按压缩放 0.96 / 150ms、图标描边随字重 1.5–2.5px、图片描边 `oklch(0 0 0 / 0.1)`；优先级规则：抛光永远不高于“交互先修好”，项目已有的一致约定是偏好、不是问题。另有“检测 → 修复”对照表和 HIGH/MEDIUM/LOW + `Block`/`Approve` 报告格式。**本地副本是旧版**：本地版还含动效章节，而上游 2026-11-17/18 已把动效拆到 better-motion；且本地只有 `SKILL.md` 单文件，上游引用的 `surfaces.md`、`icons.md` 等参考文件本地缺失，链接是断的。
- **better-motion**：同仓库姊妹 Skill，SKILL.md 约 14.3KB，另有 8 个参考文件（transitions、enter-exit、icon-transitions、layout-animation、drag、performance、slow-motion、reporting），2026-11-18 更新。核心价值在第一问：**该不该动，答案经常是否**。高频交互（按键、行 hover、切 tab）瞬时或 ≤150ms；表达性动效只留给低频时刻（首次加载、成功态、空态）。数值表：按尺寸给时长（tooltip 150ms、菜单 250ms、弹窗 350–450ms，退出比进入短）、ease-out、弹簧 `{duration: 0.3, bounce: 0}`、stagger 100ms、退出 150ms / -12px、共享布局 `layoutId`、拖拽吸附、高度用 ResizeObserver 实测。验收方法：**慢放复查**——动效以 1/10 速度重放、逐帧检查，中途反向也要能平滑回退；reduced-motion 门禁。
- **桌面适用性**：高。规则与框架无关。可直接用的：多层面板/卡片的圆角、视频缩略图描边、播放/转录/导出图标的描边与状态一致性、对话框/抽屉的滚动隔离、桌面端 hover 与按压反馈；动效方面：**动效永远不是唯一反馈通道**，每次动效必须同时留静态线索（颜色/图标/文字）——正是转码进度、任务队列、错误恢复场景的要求；菜单/弹窗进出、播放↔暂停图标交叉淡入、面板高度展开、队列拖拽排序，都有现成配方。前端已装 framer-motion 12，better-motion 的 Motion 库配方可直接用，无需翻译到纯 CSS。同系列的 `better-colors`、`better-layout`、`better-accessibility`、`better-interface` 比 better-ui 单独一个更有用。
- **审查与验收**：编码后的一道检查清单：按“检测 → 修复”表扫一遍前端，HIGH 未清则 `Block`；动效验收用“慢放 + 中途反向 + 静态线索”三条。视觉验收本身不提供截图或渲染，须另配浏览器走查或截图对比。有无对照实测证明它提升设计质量——，公开资料里没找到盲测或量化评估。
- 证据：https://github.com/jakubkrehel/skills ；https://github.com/jakubkrehel/skills/blob/main/skills/better-ui/SKILL.md ；https://github.com/jakubkrehel/skills/blob/main/skills/better-motion/SKILL.md

### 5. Hallmark（Nutlope/hallmark）——底线门 + 机械 lint（取部分）

- **是什么**：Agent Skill（SKILL.md + `references/` Markdown 规则库 + Node 脚本），不是组件库、不是 SaaS。作者 Nutlope（Hassan El Mghari），标注 “Made by Together AI”，MIT 开源。创建 2026-04-27；63,309 stars / 3,510 forks / 349 commits；当前版本 v2.0.0（v2 于 2026-10-21 落地）；无 GitHub Release/Tag，只有 main 分支。注意版本数字漂移：旧资料常写 20/22/23 个主题，以当前 README 为准是 **50 个主题**。
- **真判断还是包装**：介于两者之间，偏“结构化规则 + 可执行检查”，不只是提示词。三级门——**Floor（不可豁免：对比度、焦点、减弱动效、不编造事实、移动端布局）/ Reflex（模型默认毛病，可有理由豁免并记录）/ Finish（工艺细节，不阻塞）**；`theme.mjs deal/draw` 强制换主题、换页面结构，防止连续生成趋同；`sloplint.mjs` 做机械检查；hero 单独先做、先冷审；最后由 fresh-context subagent 复审。但判断本身仍是写死的规则，模型仍是执行者；它没有设计推理模型，也没有评分模型。能稳定去掉“AI 味”，不能保证“好设计”。
- **真实规范/工具**：50 个主题，每主题 ≤8KB 单文件 + 一张成品图（`references/themes/`，一次构建只读一个）；21 种 macrostructure（整页结构，如 Bento Grid、Long Document、Workbench）；`tokens.css` 为 token 唯一真源，另可导出 Tailwind v4 `@theme`、DTCG `tokens.json`、shadcn/ui 变量；`design.md` 为可锁定的便携设计系统；`.hallmark/log.json` 记录历史选择防重复；755 张开源授权照片库（只列清单、不内置图片文件）。工程工具：`scripts/theme.mjs`、`scripts/sloplint.mjs`（静态 + `--render` 真浏览器 8 宽度检查，需 `puppeteer-core` + Chrome）、`scripts/capture.mjs`、`install-hook.mjs`。四个动词：默认 build、`/hallmark audit <path>`（只报告不改）、`redesign`（保内容与接线、换结构）、`study`（从截图/URL 提炼 DNA）。**不是组件库**：不提供现成 React 组件。
- **桌面适用性**：部分适用，需约束使用。原生定位是网站/新页面，默认只做绿量页面（greenfield），且明确“已有设计不主动碰，除非点名 redesign/audit”。可直接用的：Floor（对比度/焦点/减弱动效/不编造）、token 纪律（所有颜色字体走 `:root` token）、`design.md` 锁定 + 多页一致性、sloplint 机械检查、audit/redesign 流程。`redesign.md` 明确写了多页应用原则：**“一致性是目标，不是多样性”**，每类页面固定一个 macrostructure 家族；其中有 **Workbench** 结构，与工作台形态最接近。主题示例中也有 Dusk（银行对账）、Cobalt（Webhook API）、Dose（家庭用药）这类应用型主题。不可直接套用的：hero 占首屏、每屏约 80 词、营销页结构等规则，对密集工具 UI（队列、进度、日志、导出）是反模式；**无 Wails/Go/Electron、队列、进度、错误恢复等桌面/工具状态规范**（应视为缺失）。
- **审查与验收**：闭环：`audit` 出清单 → `redesign` 重做 → `sloplint --before` 先记录全部链接/字段/处理器/标题，`--kept` 若丢一个即失败 → `sloplint --render` 8 宽度检查 → fresh-context reviewer 终审 → 前后对比交接。动效规则：禁 `transition: all`、禁动画 `width/height/top/left`、必须有 `prefers-reduced-motion` 回退；微交互按 trigger → rules → feedback → loops/modes 建模。融入定位：**“底线门 + token 锁 + 机械 lint”**，而不是审美主脑；每轮 UI 任务后跑 `audit + sloplint --render`，Floor 失败设为阻塞、Reflex 失败设为需记录豁免理由。
- 证据：https://github.com/Nutlope/hallmark

### 6. Emil Design Engineering（emilkowalski/skills）——动效规则 + 压测

- **是什么**：纯 Markdown 提示词包（Agent Skills 格式），不是组件库、不是工程工具。作者 Emil Kowalski，前 Vercel / Linear 设计工程师，Sonner、Vaul 作者。MIT 开源。仓库是 35 个 Markdown 文件，**无脚本、无 hooks、无网络调用**。
- **状态**：非常活跃。约 61,368 stars、3,665 forks、71 commits，创建于 2026-03-16，最近推送 2026-11-29；30 天内约 20 commits。技能数量各来源口径不一（README 列出约 19 个具名技能），核心是 `emil-design-eng`、`animate`、`review-animations`、`improve-animations`、`find-animation-opportunities`、`apple-design`、`break-ui`、`prototype`、`pick-ui-library`、`learn-taste`、`ask-sonner` 等，另有 `remove-animations`、`choreograph`、`gestures` 等新增项。
- **真判断还是包装**：是**专家经验编码成的提示词**，不是视觉感知能力。它给 agent 可执行的硬约束，而非空泛审美：四问动画决策框架（该不该动 → 目的 → 缓动 → 时长）、频率门（每天出现 100+ 次的操作直接禁动画）、缓动/时长区间（UI 动画 <300ms，弹窗/抽屉例外到 500ms）、进场用 ease-out、禁用 ease-in 做进场、按钮 `:active` 缩放、65ch 行宽上限等。作者自己在 README 明确说：AI 不能替代专业知识，只能放大它。结论：能显著减少 agent 的低级选择错误、提升一致性，但**不能让 agent 真正“看见”好不好看**。
- **真实规范/工具**：无组件、无可执行工具。给的是具体常量与规则（自定义缓动曲线、时长带、排版规则、组件交互规则），仓库根目录另有 `ui-cheatsheet.md`、`performance-cheatsheet.md` 两份速查表。`ask-sonner` 是其 toast 库的使用指南。
- **桌面适用性**：面向 web/React/CSS，但 Wails 前端正是 React，可直接用的部分不少：`break-ui`——用最坏数据压测 UI（超长文件名、空列表、巨大计数、单字名），对导入列表、任务队列、日志视图**高度相关**；动效决策框架：进度条、队列状态切换、转录/导出完成提示的动效取舍；`pick-ui-library`：避免 agent 手搓 toast/抽屉或装废弃库；`learn-taste`：把每轮用户纠正沉淀为项目 `DESIGN.md` 规则，越用越贴合本项目。不适用：`mobile-native`、`animate-expo`（手机端）、`write-swift`；**没有任何视频时间线、波形、播放器相关的指导**。
- **审查与验收**：能建**代码级审查环**，不能建视觉验收环。`review-animations` 按规则严格审动效代码并给 verdict；`improve-animations` 只读审计全库动效并输出带优先级的、可直接执行的修复计划；`learn-taste` 形成 DESIGN.md 闭环。但三者都不截图、不看渲染结果——视觉验收仍需另接截图/Playwright 环节。
- 证据：https://github.com/emilkowalski/skills

### 7. Vercel Agent Skills（vercel-labs/agent-skills）——代码审计门（备选）

- **是什么**：Vercel 官方的 Agent Skills 合集，开放 Agent Skills 格式（`SKILL.md` + 可选 `scripts/` + `references/`），README 标注 MIT。35,212 stars、3,071 forks、284 commits，创建于 2025-12-08。README 列出 **8 个技能**：`vercel-optimize`、`react-best-practices`、`web-design-guidelines`、`writing-guidelines`、`react-native-guidelines`、`react-view-transitions`、`composition-patterns`、`deploy-to-vercel`。每次 main 分支变更会发布带发现索引的不可变 GitHub Release。
- **真判断还是包装**：是**可核查的规则清单**，不是品味。`react-best-practices` 是 Vercel 工程沉淀的 40+ 条规则（8 类，按影响分级）；`web-design-guidelines` 是 100+ 条规则，源自 `vercel-labs/web-interface-guidelines`。它**不评价美学**，只审可用性。结论：提升正确性与一致性（无障碍、焦点、表单、减动效偏好等客观缺陷），不提升审美判断。
- **真实规范/工具**：有真实规则库，部分带脚本。`react-best-practices` 会把单条规则文件编译成一份 `AGENTS.md`；`web-design-guidelines` 的规则不在 skill 文件夹内，**每次运行时从 GitHub 拉取最新版**。这意味着永远最新，但也意味着离线不可用、评审结果不锁定版本——对可复现的验收门是个隐患，建议在 pipeline 内固定版本使用。
- **桌面适用性**：部分直接适用，部分无关。直接可用：`react-best-practices`（组件写法、重渲染、包体积——对 Wails React 前端有效；服务端/瀑布流类规则不适用本地应用）；`web-design-guidelines` 的分类几乎全是工具型应用的痛点：键盘可达、可见焦点、表单校验与错误处理、深色模式、触摸目标、长列表虚拟化、URL 反映状态；`composition-patterns`（复合组件、少布尔 prop）适合任务队列/设置面板这类复杂组件；`writing-guidelines` 可管错误文案与文档语气。无关：`vercel-optimize`、`deploy-to-vercel`（不部署到 Vercel）；`react-view-transitions` 能否用于 Wails webview。
- **审查与验收**：最适合做 **pipeline 内的代码审计门**：`web-design-guidelines` 输出带 `file:line` 定位与修复建议的问题清单，可作为 reviewer agent 的固定检查项。但它审的是代码，不是渲染结果；视觉验收要另加“浏览器渲染 + 三宽度截图”步骤。即：**代码审计门 = 现成；视觉验收门 = 仍需自建截图比对环节**。
- 证据：https://github.com/vercel-labs/agent-skills

### 8. Taste Skill（Leonxlnx/taste-skill）——不引入，只借模式

- **是什么**：Agent Skill，MIT，当前版本 2.5.1，123,377 stars，328 commits，创建于 2026-02-19，9 个 releases，仍活跃。定位非常明确：**让 agent 做出 figma.com / x.ai 级别的专业公司网站，而不是通用落地页**。方法论来自对 247 个精选网站的研究（v2）。
- **真判断还是包装**：比纯提示词多三样真东西：① 脚本按库**随机发牌**（20 个研究过的方向、11 种 hero 版式、按行业配的调色板与字体），避免模型每次都选类别默认值；② **真实浏览器实测**而非自评；③ 看截图修前三问题、最多三轮的 look-and-fix 循环。判断力的提升是真实的，但只针对营销页审美。
- **真实规范/工具**：脚本最多：`scripts/start.mjs`（发配色+字体，库 `library/palettes.json` / `type.json`）、`assets/layout/deal.mjs`（发 hero 版式）、`photos.mjs`（经审核的真实照片库）、`icons.mjs`（真实品牌/界面 SVG）、`effects.mjs` / `moments.mjs`（shader 与动效时刻）、`consistency.mjs`（headless Chrome 在 1440/1024/820/768/390 五宽下出 PASS/WARN/FAIL）、`gate.mjs`（完成门，FAIL 未清不许交付，最多三轮）、`perf.mjs`、`shoot.mjs`（截图）、`copy-lint.mjs`。运行要 Node 22+ 和 Chrome/Edge/Chromium，不用 API key、不安装东西。
- **桌面适用性**：**基本不适用。** v2 的 SKILL.md 原文明确写着 **"Not for dashboards or app screens"**；2.5 的 README 仍只列公司网站的业务分类（software / gaming / tech / product / service / place），没有任何仪表盘或应用界面模式。其核心规则（一屏一区、1440×900 定版、hero 入场、真实照片主导、shader 只给 tech/gaming）套到密集工具 UI（任务队列、进度、日志、设置、导出）上会起反作用。唯一可直接借用的不是技能本身，而是它的**模式**：headless Chrome 多宽度检查 + 截图复看 + finish gate。
- **审查与验收**：不建议把它作为本项目的审查器。它的检查器是按营销页规则写的（空视觉、shader 损坏、版式漂移、占位文案等），对工具 UI 会大量误报/漏报。若要借鉴，应只抽 `consistency.mjs` / `gate.mjs` / `shoot.mjs` 的思路，自写一套面向工作台状态（空闲/进行中/失败/完成/空队列）的截图验收。
- 证据：https://github.com/Leonxlnx/taste-skill

### 9. Liro（原 Layro，liro.dev）——可选免费组件采样

- **是什么**：**商业 React + Tailwind 组件库 + 远程 MCP 服务器**，不是 skill、不是设计规范。2026 年 11 月由 Layro 更名，旧地址/命名空间/`LAYRO_KEY` 仍兼容。官方 MCP 页称 **270+ 个生产级组件**（部分较旧的目录站仍写 258 个，以官网 270 为准）；MCP 端点 `https://liro.dev/api/mcp`（Streamable HTTP），官方注册表 `dev.liro/liro`，版本 1.4.0（2026-11-09 更新）。10 个工具：`search_components`、`get_component`、`get_component_code`、`get_installation`、`get_recipe`、`get_template`、`get_theme`、`list_categories`、`search_templates`、`check_access`。官网自称“受 50+ 开发者信任”——小众单人产品，非大厂背书。
- **真判断还是包装**：两者都不是。它**不教判断**，而是让 agent 不必凭记忆手写 UI——直接搜索、读 props、按 shadcn CLI 把现成组件源码装进仓库。质量来自组件本身，而非 agent 变聪明了。
- **真实规范/工具**：有真实组件与源码。免费账号解锁 **93 个免费组件**（完整源码、亮/暗预览、商用）；Pro Lifetime **$179 一次性**解锁全部 270 个 + 全页屏幕，Complete Bundle **$249** 再加 4 个模板（价格为目录站转述官网定价页，，未在官网定价页逐字核对）。另有整屏 recipe（AI 聊天应用壳、仪表盘、账单页）、`get_theme`（取色 token、用自有 CSS 变量整体换肤）。安装要走其 CLI token，免费组件也要免费账号 token；搜索与读组件详情无需账号。
- **桌面适用性**：有条件适用。组件是 React + TypeScript + Tailwind v4——本项目前端确实用 Tailwind v4，技术上兼容。可直接借鉴的型式：仪表盘、数据表（任务队列）、侧边栏、设置页、AI 聊天面板；官网展示的“代码编辑器屏幕”recipe（文件树 + 标签页 + 聊天面板）与视频工作台布局思路相近。**没有视频类组件**（时间线、波形、播放器、进度细节），核心视频交互仍需手写。另注意：远程 MCP + 账号 token 是外部依赖，token 须妥善保管、不得进仓库。
- **审查与验收**：**完全没有**。Liro 不提供审查、审计、截图或视觉比对能力，只服务“搭建”阶段。
- 证据：https://liro.dev/mcp ；https://mcpservers.org/servers/layropro-com

---

## 三、横向对比：谁解决什么问题

| 能力 | Impeccable | UI UX Pro Max | Unslop | better-ui/motion | Hallmark | Emil | Vercel | Taste | Liro |
|---|---|---|---|---|---|---|---|---|---|
| 设计系统真源（可落盘） | DESIGN.md | MASTER.md + tokens | — | — | design.md | DESIGN.md（learn-taste） | — | — | 主题 token |
| 确定性检查（不走 LLM） | 62 条规则 detect | 检索排序（非推理） | — | — | sloplint 机械检查 | — | — | 多宽度一致性检查 | — |
| 评分/分级评审 | critique 打分 + audit P0–P3 | — | 诚实定级（重/轻/无） | Block/Approve 报告 | Floor/Reflex/Finish 三级门 | review-animations verdict | file:line 清单 | PASS/WARN/FAIL（营销页规则） | — |
| 动效规则 | 有（animate 命令） | GSAP 预设 + motion 旋钮 | 9 遍之末 + 删无故循环 | 最具体（时长/缓动/慢放） | 禁 transition:all 等 | 最系统（四问框架 + 频率门） | 减动效偏好 | shader/动效时刻 | — |
| 视觉验收（看渲染） | Live 点选变体 | 需另配 Playwright MCP | 截图先行 + story.html | 无 | sloplint --render 8 宽度 | 无 | 无 | 截图复看三轮 | 无 |
| 工具型应用适配 | Operate 模式 + harden/onboard | Photo/Video Editor 行业规则 | dashboard/app 明确适用 | 数值规则通用 | Workbench 结构；营销默认须禁用 | break-ui 压测 | 表单/焦点/长列表 | 明确排除 dashboard/app | 仪表盘/表格/侧边栏型式 |
| 持久化防漂移 | PRODUCT.md/DESIGN.md | MASTER.md + pages 覆盖 | — | — |.hallmark/log.json | DESIGN.md 沉淀 | — | — | — |

**重复建设警告**：设计系统真源有 4 个候选（Impeccable DESIGN.md、UI UX Pro Max MASTER.md、Hallmark design.md、Emil learn-taste 的 DESIGN.md）。必须只定一个，否则自主循环会在多份“真源”之间漂移。建议见第四节。

---

## 四、融合方案：推荐的自主循环 UI 验收链

### 角色分工（只取各家最强的部分，不全盘引入）

- **主干——Impeccable**：PRODUCT.md（写清：本地视频处理工具，不是营销站）+ DESIGN.md 作为持久设计契约；每 UI 里程碑跑 critique + audit（P0 阻塞）；`detect --sarif` 放本地流水线 verify 步骤（不用 GitHub Actions，预算 $0）。
- **真源生成——UI UX Pro Max**：先跑一次 `--design-system --persist` 生成 MASTER.md + tokens（DTCG/CSS）作为初始设计系统；此后 MASTER.md 作为冻结参考，**DESIGN.md（Impeccable）为唯一 living 契约**，避免双真源漂移。density 旋钮定高密度、motion 旋钮定低动效（工具应用宜高密度、低动效）。
- **每屏审查——Unslop（heydamir）**：构建后出截图 → 跑 audit → 按 9 遍修 → 以 story.html + 截图作验收证据；已达标就停，防无限打磨。
- **底线门——Hallmark（只取部分）**：Floor（对比度/焦点/减弱动效）失败即阻塞；`sloplint --render` 做 8 宽度机械检查；token 纪律（所有颜色字体走 token）。**禁用**其 50 个营销主题、hero 规则、每屏 80 词等营销页默认值。
- **数值层——better-ui + better-motion**：把圆角/描边/按压/时长/reduced-motion 数值写进项目 token 与审查清单；动效验收用“慢放 + 中途反向 + 静态线索”三条。先把本地 better-ui 更新到拆分后版本并补齐参考文件（本地副本是旧版且 surfaces.md/icons.md 缺失）。
- **动效审查——Emil**：动效四问框架 + `review-animations` / `improve-animations` 审动效代码；`break-ui` 用最坏数据（超长文件名、空列表、巨大计数）压测导入列表、任务队列、日志视图。
- **代码审计门（备选）——Vercel**：`web-design-guidelines` + `react-best-practices` 作 reviewer agent 的固定检查项；**须在 pipeline 内 pin 版本**（它每次运行从 GitHub 拉最新规则，评审结果不锁定版本）。
- **不引入——Taste Skill**：只借其“多宽度浏览器检查 + 截图复看 + 完成门”流程，自写面向工作台状态的截图验收。
- **可选——Liro**：仅作免费组件参考源（仪表盘/数据表/侧边栏型式）；Pro $179 按零新增费用规则不买；MCP token 不得进仓库。

### 每轮 UI 验收链（建议）

```
编码 → 构建前端 → Playwright/无头 Chrome 截图关键屏
（导入、队列、转录、字幕、设置、错误态、空态）
→ Unslop audit + 9 遍修复
→ Hallmark sloplint --render（Floor 失败阻塞）
→ Impeccable critique + audit（P0 阻塞）+ detect --sarif
→ UI UX Pro Max 对照 MASTER.md 查 token/对比度/焦点漂移
→ 留截图 + story.html + 清单作验收证据
```

其中“截图关键屏”是整个链条的前提，也是目前缺失最严重的一环：前端无任何截图/组件测试工具。没有这一步，上面所有审查都只能审代码、审不了渲染。

### 工具型桌面应用自补规范（9 家全缺，需自写）

Wails 桌面壳、任务队列/进度/取消/重试、错误恢复、日志、导出、长任务反馈时序、视频文件导入与大文件处理状态、键盘操作。任何一家都不覆盖这部分，不能指望“装个 skill 就解决”。

---

## 五、未解决的疑问

1. **Impeccable 在 Wails 上的实测**：`detect` 能否扫 Wails 前端源码、Live 模式能否接 Wails dev server、Hook 在 Muse 自主循环里如何等价实现（README 已明说 Muse 无原生 Hook）——均，是采纳前最值得做的实验。
2. **Vercel web-design-guidelines 的版本 pin 方式**：规则每次运行从 GitHub 拉最新版，pipeline 内如何固定版本、离线是否可用——。
3. **UI UX Pro Max 的星数真实性**：156,163 stars 异常高，未独立核实；不影响功能判断，但引用时应标注来源。
4. **Hallmark 最新 commit 的确切日期**：本次只核实到 v2.0.0（2026-10-21 落地），最新提交日期未逐一确认。
5. **Taste Skill 2.5 的范围**：2.5 版是否仍排除 dashboard/app 是按 README 未列新范围作的，未逐字复核 2.5 的 SKILL.md 全文。
6. **Liro 定价**：$179/$249 为目录站转述，未在官网定价页逐字核对；但结论不受影响（按 $0 规则不买）。
7. **视觉验收环的技术路线**：Playwright/无头 Chrome 在 SSK 或本地流水线里能否跑通、Wails webview 能否被无头浏览器复现——，与执行环境评估（SSK 优先）直接相关。
8. **better-ui/motion 是否有量化提升证据**：公开资料里没找到盲测或对照评估，采纳依据是规则本身的具体程度，不是实测效果。
9. **各家规则之间的冲突**：例如动效时长带（Emil <300ms、better-motion 按尺寸 150–450ms、Hallmark 禁 transition:all）细节上有出入，落地时须以项目 DESIGN.md 为准裁决，不能多家并行各说各话。
