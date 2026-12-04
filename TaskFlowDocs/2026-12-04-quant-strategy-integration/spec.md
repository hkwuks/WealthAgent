# 研究策略接入规范
> Task version: v1

## Objective and Success Criteria
研究策略以 ID 和版本被基金量化与黄金 ETF 模拟复用，可观察信号、回测和跟踪。

## Architecture Boundaries and Responsibilities
研究服务负责策略与冻结版本，AuroraCore 和基金领域撮合负责执行与费用，展示入口复用同一策略库。

## Project Structure / Affected Files
基金量化页面、研究工作台、黄金量化页面和现有研究服务。

## Interfaces, Data Flow, and Contracts
选择保存的策略版本，按冻结定义回测或开始模拟跟踪，并展示最近完成交易日的信号。

## Invariants and Compatibility
不改变历史跟踪的策略版本、账本和实盘接口。沿用现有收盘决策与下个交易日执行规则。

## Validation and Error Semantics
缺数据、品种不适用、未来日期和无信号明确反馈。

## Code and Test Constraints
覆盖保存、跨入口选择、模拟信号、回测、跟踪和费用一致性。

## Design Decisions and Alternatives
黄金 ETF 使用基金领域 ETF 执行规则，AU 期货保持既有领域模型。

## Open Questions
无。
