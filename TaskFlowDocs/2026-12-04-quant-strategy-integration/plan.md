# Plan — 修通基金量化并接入研究策略
> Task version: v1
> Status: in_progress

## Spec Pointers
- spec.md
## Reference Pointers
- TaskFlowDocs/repository-docs/index.md
- backend/core/strategy.py、backend/fund_quant/factors/research.py、backend/fund_quant/backtest/portfolio_research.py。
## Related Tasks
- 研究策略和行情修复已合并至当前主线。
## Skills / Tools Used
- TaskFlow 管理需求，复用现有研究服务与通用引擎。
## Preconditions
- 用户确认基金模拟工作流和黄金 ETF 范围。
## Plan Review
- Verdict: sound
- Coverage: Step 1 诊断基金链路，Step 2 接入基金策略，Step 3 接入黄金 ETF，Step 4 复核历史结果。
- Verifiability: 逐项检查入口、策略版本、成本、缺数据和结果一致性。
- Layer ownership: 研究服务持久化，通用引擎执行，领域页面承载选择和展示。
## Approval
- Status: approved
- Approved by: user
- Approved at: 2026-12-04 +08:00
- Approved version: v1
- Approved scope: 用户确认的基金量化模拟流程及黄金 ETF 策略接入。
## Steps
### Step 1 — 诊断基金量化
- Goal: 从页面到 API 复现数据、信号、回测与跟踪问题。
- Dependencies: 当前主线及模拟样本。
- Files: frontend/src/fundQuant、backend/api/fund_quant.py。
- Implementation checklist:
  - [x] 核查已有入口、行情加载、信号与纸面跟踪链路。
  - [x] 用实际浏览器复核基金和黄金策略入口。
- Acceptance: 明确故障触发和原因。
- Verification: 公共样本和合成输入。
- Rollback: 无。
- Status: in_progress
### Step 2 — 基金策略接入
- Goal: 用已保存版本完成模拟信号、回测和跟踪。
- Dependencies: Step 1。
- Files: 研究服务、基金量化页面。
- Implementation checklist:
  - [x] 接入策略选择与待执行模拟信号展示。
  - [ ] 修复回测和跟踪入口。
- Acceptance: 使用冻结版本并明确反馈错误。
- Verification: API、浏览器与回归。
- Rollback: 回退提交。
- Status: pending
### Step 3 — 黄金 ETF 接入
- Goal: 黄金量化可选择并模拟运行黄金 ETF 策略。
- Dependencies: Step 2。
- Files: 黄金页面及研究服务。
- Implementation checklist:
  - [x] 复用研究策略与 ETF 执行并限制黄金 ETF 品种。
- Acceptance: 不调用实盘接口，结果与研究端一致。
- Verification: 比较相同版本和参数的结果。
- Rollback: 回退提交。
- Status: pending
### Step 4 — 结果验证
- Goal: 对照真实历史及费用并记录限制。
- Dependencies: Step 2 和 Step 3。
- Files: 测试与 TaskFlow 记录。
- Implementation checklist:
  - [x] 跑公开黄金 ETF 历史样本及回归。
  - [ ] 复核费用、基准、区间和失败状态。
- Acceptance: 回测可重复并披露限制。
- Verification: 测试和实际服务。
- Rollback: 无。
- Status: pending
## Checkpoints
## Verification / Review
- 123 项模拟账户、通用撮合、策略工作台、基金回测与 CTP 委托回归通过；前端构建通过。
- 518880 公开日线 2021-01-04 至 2026-11-30 可完成回测；该数据未复权，不能直接作为投资收益结论。
- 保存策略后跟踪冻结版本，开始后的新交易日收盘产生待执行信号；现有规则不回溯创建当日的信号。
- 浏览器已验证基金及黄金策略选择器可打开；尚需浏览器内完成回测与跟踪端到端验证，和完整评估基金量化现有全部策略。
## Change Log
- 修复基金模拟账户跨日委托、策略状态、按基金净值撮合、成本预算、账户间冷却隔离和页面反馈；回归覆盖重启、并发、多基金、风险和内置策略。
- 基金回测缺失净值时拒绝运行，不再生成伪造净值；修正旧模拟账户列表标识和无反馈问题。
- 修复黄金模拟交易的委托提交结果和成交反馈。
- 用户确认零实盘、黄金 ETF 和完整基金量化流程。
## Follow-ups
- 组合持仓、集中度等风控检查尚缺完整组合上下文，需单独核查；模拟确认仍统一 T+1，基金费率为估算。
- 旧版本已丢失的待确认订单及历史策略状态无法恢复；新建会话只从开始日累积策略历史。
## Version History
- v1 — 基金量化与研究策略接入。
