# Archived Version v1 — Plan — 修复统一撮合滑点后越过涨跌停价的模拟成交
> Task: 2026-12-14-price-limit-slippage
> Version: v1
> Status: superseded
> Archived: 2026-12-22 13:23 +0800
> Superseded by: v2
> Archive mode: file

## Change Summary
保留撮合修复和测试，按用户批准增加 CVE-2026-92786 临时 CI 审计例外及移除条件。

## Archived Materials
- prd.md
- plan.md

## Restore
Read the archived v1 core docs from a new temporary restore root. Do not overwrite the current task root.

## Inheritance Baseline

- prd.md:5 | ## Goal
- prd.md:18 | ## Requirements
- prd.md:20 | - 统一撮合对叠加滑点后的模拟价格复用现有交易场所价格保护；价格触及或超出既定保护线时拒绝成交并记录原因，保留已有重试语义。
- prd.md:21 | - 明确价格保护是保守模拟，不伪造成交或改变其他策略规则。
- prd.md:23 | ## Acceptance Criteria
- prd.md:25 | - 显式上下限、已有推算限价及无显式限价保护均覆盖买卖两侧；穿越边界不改变现金与仓位，卖出重试不丢失。
- prd.md:26 | - 未穿越限价的交易、费用、容量限制和共享入口行为保持正确。
- prd.md:27 | - 专项与完整后端测试通过；PR 仅包含框架、测试及任务记录，不含研究与个人数据。
- prd.md:34 | ## In Scope
- prd.md:36 | - 统一目标权重撮合及其自动化测试。
- prd.md:38 | ## Out of Scope
- prd.md:40 | - 真实盘口、精确排队与历史限价数据补全；不更改原模拟账本或研究数据。
- prd.md:42 | ## Risks / Deferred Items
- prd.md:44 | - 保守拒单可能少计实际上可以限价成交的交易；无完整盘口时不能确认成交。
- plan.md:57 | ### Step 1 — Implement and verify [pending]
- plan.md:63 |   - [x] 添加可复现买卖价越限的失败测试，验证阻塞和重试。
- plan.md:64 |   - [x] 复用既有保护校验滑点后价格，跑专项与完整后端测试。
- plan.md:65 |   - [ ] 验证仅框架及任务文件进入 PR，按用户授权提交。
- plan.md:66 | - Acceptance: 已知或既有估算边界内外的成交、费用和待单状态正确。
