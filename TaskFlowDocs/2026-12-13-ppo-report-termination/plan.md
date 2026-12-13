# Plan — 修复 PPO 滚动验证提前终止后误报完整测试期
> Task version: v1
> Status: checking

No spec required — small, self-contained task.

## Reference Pointers

- `backend/gold/ml/rl/walk_forward.py`、`backend/gold/ml/rl/env.py`、`tests/gold/rl/test_walk_forward.py`。
- `CONTRIBUTING.md`、`.github/pull_request_template.md`；代码风格暂依用户已确认的现有代码和项目工具，未新增 CODE_STYLE.md。

## Related Tasks

- 从黄金研究任务 `TF-20261204-2c977b` v2 的提前终止复现拆出，研究资料和本地行情不进入修复分支。

## Skills / Tools Used

- [PRD] Declared `agent-skills:debugging-and-error-recovery` — 复现并定位错误指标来源：合成下跌提前结束却显示100根。
- [Plan] Declared `agent-skills:incremental-implementation` — 将结果口径和聚合验证拆为聚焦改动。
- [Test] Declared `agent-skills:test-driven-development` — 先红后绿验证回撤、残余持仓及完整/部分折混合。

## Capability Contributions

- [PRD] `agent-skills:debugging-and-error-recovery` | prd.md#Acceptance Criteria | 通过合成回撤要求标明终止信息并剔除虚假完整折聚合。
- [Plan] `agent-skills:incremental-implementation` | plan.md#Step 1 — Implement and verify | 将元数据、分组汇总和验证集中在同一薄切片。
- [Test] `agent-skills:test-driven-development` | plan.md#Step 1 — Implement and verify | 增加提前停止、完整混合和无完整折的失败先行测试。

## Preconditions

- 已读取 CONTRIBUTING.md、PR 模板；CODE_STYLE.md 不存在，遵循用户确认的现有工具及约定。
- origin 的 main 已取回并与远端 4aa30f3 对齐；修复分支从该提交建立，主工作树和研究工作树未改。
- PR 模板要求背景、类型、验证、风险和回滚；创建 PR 前逐项填写、检查无数据和个人信息，CI 通过前不合并。

## Repository Rule Intake

- Scope: development
- CODE_STYLE.md: deferred | 用户此前选择遵循现有工具和代码约定；本任务按现有 Python 风格和 pytest 验证，仓库共享风格文件另有独立任务。

## Plan Review

- Verdict: sound
- Coverage: Step 1 覆盖真实时点、残余持仓、完整折统计和无完整折的所有验收。
- Verifiability: 专项测试对比原定和实际结束日、检查混合/全提前终止汇总，完整项目测试覆盖回归。
- Layer ownership: 修复归属 PPO 滚动验证，调用统一执行器读取真实持仓，不模拟未来成交或更改撮合。

## Approval

- Status: approved
- Approved by: 用户此前授权修复框架准确性并提交 PR
- Approved at: 2026-12-13 15:55 +0800
- Approved version: v1
- Approved scope: PRD / Plan

## Steps

### Step 1 — Implement and verify

- Goal: 报告真实评估时长、终止与持仓；存在未完成折时不输出整体统计。
- Dependencies: 已同步 main、确定性复现与 pytest。
- Files: `backend/gold/ml/rl/walk_forward.py`、`tests/gold/rl/test_walk_forward.py`。
- Implementation checklist:
  - [x] 先添加真实提前终止、残余持仓及完整/部分折汇总的失败测试。
  - [x] 实现状态、时间和盯市口径，避免把未完成折放入完整区间统计。
  - [x] 运行专项、完整后端测试并检查差异。
  - [ ] 创建安全、无个人资料的 PR 并核验 CI。
- Acceptance: 报告不混淆测试覆盖、持仓和已经平仓的收益。
- Verification: 复现、pytest 专项与后端全量、审阅 PR 内容。
- Rollback: 回退本次代码和测试提交。
- Status: pending

## Checkpoints

## Verification / Review

- 两个红灯复现分别确认缺少终止状态和混合折幸存者偏差；增加真实提前终止、正常期末持仓及期末未成交委托回归。
- PPO滚动验证及统一期货执行专项 21 项通过；后端全量 1179 passed、2 skipped，2条依赖/数值警告。新增期末未成交委托单测另行通过；CI 将在 PR 上执行完整检查。
- 当前环境没有 Ruff，仓库 CI 未规定 Ruff；`git diff --check` 通过。前端未更改，按 PR 模板标注不适用。
- 代码审查：任一折未完成时整体指标为空，仍保留所有折的实际观察期、终止原因、仓位和待单；无自动平仓、无未来补算。仓库内未发现该 PPO 验证结果的 API/UI 消费方；接口字段 `test_bars` 明确更名为 `planned_input_bars`。

## Change Log

- 2026-12-13 验证中发现仅汇总完成折会形成幸存者偏差，收紧为存在提前停止时不输出整体统计；不改变报告真实数据和不造平仓的验收目标。

## Follow-ups

## Version History

- v1 — planning.
