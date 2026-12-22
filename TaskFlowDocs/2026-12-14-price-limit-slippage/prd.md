# 修复统一撮合滑点后越过涨跌停价的模拟成交
> Task version: v2
> Status: ready

## Goal

修复统一撮合滑点后越过涨跌停价的模拟成交

## Task Kind

- Kind: defect

## Background / Confirmed Facts

- 统一目标撮合先按原行情价检查涨跌停，再计算叠加滑点后的模拟成交价。
- 合成例子中，跌停价9元、报价9.01元、卖出滑点1%，系统记为8.9199元成交，低于明确的跌停价。

## Requirements

- 用户同意只对 CVE-2026-92786 设临时审计例外；保留其他漏洞审计，待上游发布修复版本后升级并删除例外。

- 统一撮合对叠加滑点后的模拟价格复用现有交易场所价格保护；价格触及或超出既定保护线时拒绝成交并记录原因，保留已有重试语义。
- 明确价格保护是保守模拟，不伪造成交或改变其他策略规则。

## Acceptance Criteria

- 显式上下限、已有推算限价及无显式限价保护均覆盖买卖两侧；穿越边界不改变现金与仓位，卖出重试不丢失。
- 未穿越限价的交易、费用、容量限制和共享入口行为保持正确。
- 专项与完整后端测试通过；PR 仅包含框架、测试及任务记录，不含研究与个人数据。

## External Facts

- Depends on external facts: no
- Why not: `backend/core/target_execution.py` 和 `backend/fund_quant/backtest/factor_execution.py` 已定义本任务的价格和保护逻辑；修复只执行已有边界，不推断交易所具体规则。

## In Scope

- 统一目标权重撮合及其自动化测试。

## Out of Scope

- 真实盘口、精确排队与历史限价数据补全；不更改原模拟账本或研究数据。

## Risks / Deferred Items

- LightGBM 漏洞仍然存在，例外不修复漏洞；避免加载不可信模型。

- 保守拒单可能少计实际上可以限价成交的交易；无完整盘口时不能确认成交。

## Open Questions
