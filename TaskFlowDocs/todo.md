# Todo

## 拆分研究工作台依赖与独立脚本，清理私有账户信息和过时

- ID: TF-20261203-f2234d
- Status: in_progress
- Priority: normal
- Owner: Unknown
- Source: Codex 对话 2026-12-03
- Kind: internal
- Added: 2026-12-03
- Updated: 2026-12-03
- Goal: 拆分研究工作台依赖与独立脚本，清理私有账户信息和过时代码
- Task: `TaskFlowDocs/2026-12-03-research-script-layout/`
- Initial files: plan.md=3426abc7bcbc5825399d29c49c69c2bce117cdb093203d60c9f0414a0c4a10d0 prd.md=1f4475a16ccd6921b104a16f961e445b09cca51bda316527961dbe93275f8969
- Next action: Complete PRD / Spec / Plan and request approval.

## 修复基金池持久化、策略跟踪中断和启动端口冲突

- ID: TF-20261204-2b0004
- Status: done
- Goal: 修复基金池持久化、策略跟踪中断和启动端口冲突
- Task: `TaskFlowDocs/achieved/2026-12-04-system-reliability/`
- Next action: None — completed and archived.

## 补齐指数批量查询与同标的多源行情兜底

- ID: TF-20261204-fe078f
- Status: done
- Goal: 补齐指数批量查询与同标的多源行情兜底
- Task: `TaskFlowDocs/achieved/2026-12-04-market-data-sources/`
- Next action: None — completed and archived.

## 修通基金量化并接入研究策略

- ID: TF-20261204-2c977b
- Status: promoted
- Priority: normal
- Owner: Unknown
- Source: direct user request
- Kind: capability
- Added: 2026-12-04
- Updated: 2026-12-04
- Goal: 修通基金量化数据、模拟信号、回测和跟踪，并将研究策略接入基金量化及黄金 ETF 模拟跟踪
- Task: `TaskFlowDocs/2026-12-04-quant-strategy-integration/`
- Initial files: plan.md=0670ceac73b961baa962aa41057c5b24c85603d43a7c2a6850fffdf0f5ba01b6 prd.md=d60a3b1e8ac5d786dec5626abaa3aa36a30249af36bd623676e0fa38f4472fa3 spec.md=81bfdf88dea9412645769360490e79311a68e2acd845df302575664735daa4e9
- Next action: 验证基金及黄金入口的浏览器端到端流程，复核回测费用、基准和区间。

## 修复 PPO 滚动验证提前终止后误报完整测试期

- ID: TF-20261213-56fbd5
- Status: in_progress
- Priority: normal
- Owner: Unknown
- Source: 黄金研究发现的统一引擎验证缺陷
- Kind: defect
- Added: 2026-12-13
- Updated: 2026-12-13
- Goal: 修复 PPO 滚动验证提前终止后误报完整测试期
- Task: `TaskFlowDocs/2026-12-13-ppo-report-termination/`
- Initial files: plan.md=5e9b2ea2a23ed588b9e7b89a6e21d819a2c12296909c467161ca9c7d5b5dcf13 prd.md=ef166e8f194bfb549aea665f2e924c60e5688798a6631566a1b911d353c60362
- Next action: 提交框架修复 PR 并核验 CI，保留研究资料在本地。

## 修复统一撮合滑点后越过涨跌停价的模拟成交

- ID: TF-20261214-d27b0b
- Status: in_progress
- Priority: normal
- Owner: Unknown
- Source: 黄金ETF退出容量研究发现
- Kind: defect
- Added: 2026-12-14
- Updated: 2026-12-22
- Goal: 修复统一撮合滑点后越过涨跌停价的模拟成交
- Task: `TaskFlowDocs/2026-12-14-price-limit-slippage/`
- Initial files: plan.md=1d237ad13a5f2514082a3decf8e274d01cafa73594f69f97a3a893e456d83e28 prd.md=0c1ef78ec1c795ef15588b05538930335e8b53e3276632e521879bc32011107b
- Next action: Complete PRD / Spec / Plan and request approval.
