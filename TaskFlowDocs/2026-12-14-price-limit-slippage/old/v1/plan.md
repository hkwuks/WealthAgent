# Plan — 修复统一撮合滑点后越过涨跌停价的模拟成交
> Task version: v1
> Status: checking

No spec required — small, self-contained task.

## Reference Pointers

- `backend/core/target_execution.py`、`backend/fund_quant/backtest/factor_execution.py`、`tests/fund_quant/test_daily_capacity.py`。

## Related Tasks

- 黄金研究任务 TF-20261204-2c977b 中发现此独立框架缺陷；其研究与数据保留原工作树。

## Skills / Tools Used

- [PRD] Declared `agent-skills:debugging-and-error-recovery` — 用明确跌停边界及滑点复现。
- [Plan] Declared `agent-skills:incremental-implementation` — 将统一撮合与回归测试组成一个可验证切片。
- [Test] Declared `agent-skills:test-driven-development` — 先写买卖越界失败用例并验证正常成交和重试。

## Capability Contributions

- [PRD] `agent-skills:debugging-and-error-recovery` | prd.md#Requirements | 用合成下限确定成交价越界并要求统一保护。
- [Plan] `agent-skills:incremental-implementation` | plan.md#Step 1 — Implement and verify | 单切片覆盖统一入口及测试。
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
- Approved by: 用户此前授权框架准确性修复并提交PR
- Approved at: 2026-12-22 11:43 +0800
- Approved version: v1
- Approved scope: PRD / Plan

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

## Checkpoints

## Verification / Review

- 修复前显式上下限买卖均复现错误成交；修复后显式、推算及估算限价、未越界、成交量和行情快照专项17项通过。
- Windows 后端全量 1175 passed、2 skipped、8 failed；失败均为 XGBoost 测试默认写入 `/tmp/gold_xgb_models` 被系统拒绝，非本修复逻辑。远端 Linux CI 待确认。
- 2026-12-22 已获取最新 main 并快进分支至 `94bff13`，该更新为 LICENSE；保留其他工作树及研究数据。

## Change Log

## Follow-ups

## Version History

- v1 — planning.
