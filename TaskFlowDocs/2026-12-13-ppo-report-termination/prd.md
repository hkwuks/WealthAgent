# 修复 PPO 滚动验证提前终止后误报完整测试期
> Task version: v1
> Status: checking

## Goal

修复 PPO 滚动验证提前终止后误报完整测试期

## Task Kind

- Kind: defect

## Background / Confirmed Facts

- 统一期货强化学习环境的回撤终止可以发生在持仓尚未平掉时。合成价格在观察后跳跌后，`_run_fold` 提前结束，但结果仍记录整个原定测试数据长度且不暴露终止原因或持仓。
- 根因是 `walk_forward.py` 丢弃 `step` 的 `info`，并以计划窗口长度而非实际执行覆盖生成报告；汇总进一步把提前停止的收益混入完整窗口统计。

## Requirements

- 保存真实终止原因、覆盖日期与实际评估数量、期末持仓和待成交状态；明确权益包含持仓盯市，不造平仓。
- 分离提前结束的折与完整折；任一折提前结束时不展示整体聚合数值，避免仅统计幸存折产生偏差。

## Acceptance Criteria

- 合成回撤提前终止案例展示真实结束时间、覆盖数量、终止原因、残余持仓与待单；排除出完整折收益汇总。
- 正常结束的折仍输出指标；存在提前结束时聚合数值为空；期末持仓显式标注盯市口径。
- 聚合结果、原有验证接口及确定性测试通过；不修改实际成交、跟踪账本或训练规则。

## External Facts

- Depends on external facts: no
- Why not: 原因和验收均由 `backend/gold/ml/rl/walk_forward.py` 与 `backend/gold/ml/rl/env.py` 的行为确定。

## In Scope

- PPO 滚动验证结果及其汇总的准确性、自动化回归测试。

## Out of Scope

- 自动平仓、订单撮合、训练奖励、真实资金、研究数据及既有账本迁移。

## Risks / Deferred Items

- 结果字段会扩展；存在提前停止的折时整体统计字段为 null，避免选择性汇总。

## Open Questions

- 无阻塞问题；用户此前授权修复框架准确性并单独提交 PR。
