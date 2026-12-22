# Plan — 修复统一撮合滑点后越过涨跌停价的模拟成交
> Task version: v2
> Status: ready

No spec required — small, self-contained task.

## Reference Pointers

- `backend/core/target_execution.py`、`backend/fund_quant/backtest/factor_execution.py`、`tests/fund_quant/test_daily_capacity.py`。

## Related Tasks

- 黄金研究任务 TF-20261204-2c977b 中发现此独立框架缺陷；其研究与数据保留原工作树。

## Skills / Tools Used

- [PRD] Declared `agent-skills:debugging-and-error-recovery` — 用明确跌停边界及滑点复现。
- [Plan] Declared `agent-skills:ci-cd-and-automation` — 仅对指定漏洞设例外并验证其他审计。
- [Test] Declared `agent-skills:test-driven-development` — 先写买卖越界失败用例并验证正常成交和重试。

## Capability Contributions

- [PRD] `agent-skills:debugging-and-error-recovery` | prd.md#Requirements | 用合成下限确定成交价越界并要求统一保护。
- [Plan] `agent-skills:ci-cd-and-automation` | plan.md#Step 2 — CI 临时例外 | 保留其他依赖审计。
- [Test] `agent-skills:test-driven-development` | plan.md#Step 1 — Implement and verify | 设计买卖、边界及重试回归。

## Preconditions

- 用户此前授权框架准确性修复单独提交 PR；研究代码和个人数据不得提交。
- `CODE_STYLE.md` 不存在，遵循用户确认的仓库现有工具和代码约定。
- 工作树从已取回的 origin/main `4b13bd8` 创建，未覆盖原研究工作树。

## Repository Rule Intake

- Scope: development
- CODE_STYLE.md: deferred | 用户已选择沿用现有工具与代码约定；仓库风格规范另有任务。
- CONTRIBUTING.md: 通过 PR 合并，沿用提交规范及模板，测试通过并检查不包含数据或密钥。
- LICENSE: 仓库许可适用于代码分发。

## Plan Review

- Verdict: sound
- Coverage: 对实际模拟价格复用同一场所保护，覆盖明确及估算的边界和买卖重试。
- Verifiability: 合成用例先红后绿，回归统一撮合与完整后端。
- Layer ownership: 保护置于统一目标撮合，基金及黄金研究复用同一路径。

## Approval

- Status: approved
- Approved by: 用户同意单项漏洞临时例外
- Approved at: 2026-12-22 13:28 +0800
- Approved version: v2
- Approved scope: PRD / Plan

## Repository Asset Checks

- CI: uses | .github/workflows/ci.yml | dependency-audit 执行 pip-audit 与 npm audit；核实目标漏洞例外及其他漏洞继续阻塞，并检查远端 CI。

## Version Inheritance

- prd.md:5 | retained | prd.md#Goal
- prd.md:18 | revised | prd.md#Requirements | 新增用户批准的单项漏洞例外。
- prd.md:20 | retained | prd.md#Requirements
- prd.md:21 | retained | prd.md#Requirements
- prd.md:23 | retained | prd.md#Acceptance Criteria
- prd.md:25 | retained | prd.md#Acceptance Criteria
- prd.md:26 | retained | prd.md#Acceptance Criteria
- prd.md:27 | revised | prd.md#Acceptance Criteria | 额外包含批准的 CI 例外，其他检查不变。
- prd.md:34 | revised | prd.md#In Scope | 增加指定漏洞临时例外。
- prd.md:36 | retained | prd.md#In Scope
- prd.md:38 | retained | prd.md#Out of Scope
- prd.md:40 | retained | prd.md#Out of Scope
- prd.md:42 | revised | prd.md#Risks / Deferred Items | 增加例外残余风险。
- prd.md:44 | retained | prd.md#Risks / Deferred Items
- plan.md:57 | retained | plan.md#Step 1 — Implement and verify
- plan.md:63 | retained | plan.md#Step 1 — Implement and verify
- plan.md:64 | retained | plan.md#Step 1 — Implement and verify
- plan.md:65 | revised | plan.md#Step 1 — Implement and verify | PR 增加用户批准的 CI 例外。
- plan.md:66 | retained | plan.md#Step 1 — Implement and verify

## Steps

### Step 1 — Implement and verify

- Goal: 模拟成交价不可越过已知或既有推算保护边界。
- Dependencies: 统一撮合、仓库 pytest 和已有费用/交易场所保护。
- Files: `backend/core/target_execution.py`、`tests/fund_quant/test_daily_capacity.py`。
- Implementation checklist:
  - [x] 添加可复现买卖价越限的失败测试，验证阻塞和重试。
  - [x] 复用既有保护校验滑点后价格，跑专项与完整后端测试。
  - [ ] 验证仅框架及任务文件进入 PR，按用户授权提交。
- Acceptance: 已知或既有估算边界内外的成交、费用和待单状态正确。
- Verification: 定向 pytest、完整后端 pytest、差异和敏感数据检查、CI。
- Rollback: 回退本次修复提交。
- Status: pending

### Step 2 — CI 临时例外

- Goal: 仅对 CVE-2026-92786 临时豁免审计门禁，保留其他漏洞检查。
- Dependencies: 用户批准的风险例外和 pip-audit。
- Files: `.github/workflows/ci.yml`。
- Implementation checklist:
  - [x] 仅加入该漏洞例外，并记录移除条件。
  - [ ] 验证其他漏洞仍阻塞，更新 PR 并核验 CI。
- Acceptance: 除该 CVE 外，其他漏洞仍阻塞；上游修复发布后移除例外。
- Verification: pip-audit 参数及其他已知漏洞检查，远端 CI。
- Rollback: 删除指定 `--ignore-vuln` 参数。
- Status: pending

## Checkpoints

## Verification / Review

- CI YAML 已解析；模拟 UTC 2027-01-31 通过、2027-02-01 失败，校验仅一个 `--ignore-vuln` 参数。pip-audit 官方说明该参数按指定 ID 排除，其他漏洞仍返回失败；本机未装 pip-audit，实际审计待远端 CI，不宣称已实测其他漏洞。

- 修复前显式上下限买卖均复现错误成交；修复后显式、推算及估算限价、未越界、成交量和行情快照专项17项通过。
- Windows 后端全量 1175 passed、2 skipped、8 failed；失败均为 XGBoost 测试默认写入 `/tmp/gold_xgb_models` 被系统拒绝，非本修复逻辑。远端 Linux CI 待确认。
- 2026-12-22 已获取最新 main 并快进分支至 `94bff13`，该更新为 LICENSE；保留其他工作树及研究数据。

## Change Log

- 2026-12-22 用户批准新增单项 CVE 临时例外；实际漏洞和不可信模型风险仍存在。

## Follow-ups

## Version History

- v1 — planning.
