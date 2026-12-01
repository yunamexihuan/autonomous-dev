# 验收能力授权研究（GPT 第二节）

## 现状：白名单逐条审批已成瓶颈

项目 4 的 SSK 受控验收命令白名单（`ci_verify_allowlist`）现有 13 条精确字符串。任务 -1（`npm test -- --run tests/settingsNavigation.test.ts`）经 GPT 批准加进白名单后已验收通过、done。但紧接着任务 -2（`cd frontend && npm test`，全量测试）又因不在白名单里被挡住（CI_VERIFY_NOT_ALLOWED）。每个新任务都得人工加一条，无法自主探索。

## 13 条命令的构成分析

13 条命令其实由少量可信原语组合而成：

| 类别 | 数量 | 模式 |
|---|---|---|
| A. 仅 tsc | 1 | `cd frontend && npx tsc --noEmit` |
| B. npm test | 1 | `cd frontend && npx tsc --noEmit && npm test -- --run tests/<文件>.test.ts` |
| C. tsc + grep 检查 | 7 | `cd frontend && ! npx tsc --noEmit \| grep -q "<文件>" && <检查>` |
| D. mktemp 隔离测试/构建 | 2 | `d=$(mktemp -d /tmp/...) && trap ... && cd "$d/frontend" && npm ci && ...` |
| E. rg 检查 | 1 | `rg -q '<标识>' frontend/src && git diff --check HEAD -- frontend/src` |
| F. 其他 | 1 | `cd frontend && npm ls <包> > /tmp/... && ! npx tsc ...` |

可信原语只有：`npx tsc --noEmit`、`npm test`、`node --test`、`grep -q`、`rg -q`、`test "$(...)" -ge N`、`git diff --check`、`npm ls`、`mktemp -d` 隔离运行。所有参数都是文件路径、包名或数字，没有任意 shell 命令。

## 提案：能力授权（模板 + 受控参数）

不再逐条审批精确字符串，改为授权**命令模板**，参数受控：

1. **tsc 能力**：`cd frontend && npx tsc --noEmit`（精确，已有）。
2. **全量测试能力**：`cd frontend && npm test`（精确）。即任务 -2 的命令。`npm test` 跑的是 package.json 里已审核的 test 脚本（`node --test "tests/*.test.ts"`），无参数，无注入面。
3. **指定测试文件能力**：`cd frontend && npx tsc --noEmit && npm test -- --run tests/<名>.test.ts`，其中 `<名>.test.ts` 必须是仓库里已存在的测试文件（白名单校验时查文件存在性）。即任务 -1 的模式，推广到任意已存在测试文件。
4. **tsc + 文件检查能力**：`cd frontend && ! npx tsc --noEmit | grep -q "<路径>" && <检查>`，其中 `<路径>` 必须在 `frontend/src/` 下，`<检查>` 只允许 `grep -q`、`test "$(grep -c ...)" -ge N`、`node --test <已存在测试文件>` 三种形式。即 C 类 7 条的通用模板。
5. **mktemp 隔离能力**：沿用现有 D 类两条精确命令，不再扩展（隔离运行的 shell 结构复杂，逐条审批更稳妥）。

## 安全边界（不削弱）

- 不允许模型自由生成任意 shell 命令；只有命中上述模板的命令才放行，其余仍走逐条审批。
- 参数白名单化：测试文件名必须已存在于仓库 `tests/` 下；grep 路径必须在 `frontend/src/` 下；不接受 `..`、`/` 开头绝对路径、`;`、`|`（模板内固定位置除外）、`$()`（模板内固定位置除外）、反引号。
- 候选代码不得修改验收规则：模板定义只存在 local_runner 的 config（控制层），不在候选代码可写的 allowed_files 范围内；`package.json` 的 test 脚本改动仍需人工审批（改 test 脚本等于改验收语义）。
- 预算与权限不变：仍只跑 SSK，不新增现金，不扩权。

## 对任务 -2 的影响

若批准能力 2（全量测试能力），任务 -2 的 `cd frontend && npm test` 立即放行，无需再逐条审批。任务 -1 的命令已由能力 3 覆盖。后续 M2、M3、T0 的常规 tsc / 测试验收命令大概率直接命中能力 1–4，不再逐条卡住。

## 请决策

A. 批准上述 5 项能力模板，替换逐条精确匹配（D 类两条仍精确匹配）。
B. 只批准能力 2（`cd frontend && npm test`），其余仍逐条审批。
C. 不改，继续逐条审批。

（本研究未改任何代码，未动白名单，仅为提案。）
