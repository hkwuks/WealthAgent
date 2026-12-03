# Plan — 研究代码归位和私有输入脱管
> Task version: v1
> Status: checking

## Reference Pointers

- `CONTRIBUTING.md` 的分支、验证和数据边界。
- `TaskFlowDocs/repository-docs/index.md` 的规则入口。

## Skills / Tools Used

- [PRD] Unaided — no capability applied to this phase; considered: requirements elicitation
- [Plan] Unaided — no capability applied to this phase; considered: work breakdown
- [Test] Unaided — no capability applied to this phase; considered: testing strategy

## Plan Review

- Verdict: sound
- Coverage: Step 1 覆盖目录与调用链，Step 2 覆盖账户输入和敏感检查。
- Verifiability: 运行当前工作台与算法的回归测试、代表性 CLI 检查，以及对 Git 差异和代码引用的扫描。
- Layer ownership: 工作台调用保留后端实现，离线工具保持独立，CI 回归保留在 tests。

## Approval

- Status: approved
- Approved by: user
- Approved at: 2026-12-03 14:20 +0800
- Approved version: v1
- Approved scope: PRD / Plan

## Steps

### Step 1 — 迁移调用链和脚本

- Goal: 清除根目录 event_study，迁移后端依赖和独立脚本。
- Dependencies: 从最新远端 main 验证入口和依赖闭包。
- Files: event_study、backend/fund_quant/factors、scripts/research、tests/fund_quant。
- Implementation checklist:
  - [x] 移动模块并更新导入和启动路径。
  - [x] 验证 API、模块和 CLI。
- Acceptance: 工作台和离线入口均可导入及运行。
- Verification: 针对性 pytest 与 CLI 启动检查。
- Rollback: 回退本分支模块迁移差异。
- Status: done

### Step 2 — 清理私有常量

- Goal: 让账户工具的数据和日期由调用者提供。
- Dependencies: 审计确认硬编码属于个人快照。
- Files: scripts 下的相关账户工具。
- Implementation checklist:
  - [x] 替换已确认的账号快照与数据默认值，清理死代码。
  - [x] 用合成输入和静态扫描检查。
- Acceptance: 本次差异无个人数据，工具仍能按显式输入运行。
- Verification: 编译、CLI 和暂存路径审查。
- Rollback: 回退本分支参数化差异。
- Status: done

## Verification / Review

- 2026-12-03 Step 2: 合成账户输入通过，检查源码仅保留通用字段

- 2026-12-03 Step 1: 27 项回归、模块导入、CLI 和 Ruff 均通过

- 12 个运行模块移到后端 factors/studies。9 个独立研究模块与 12 个原命令行入口移到 scripts/research。
- 工作台 API、资金账户与研究计算相关的 27 项现有回归通过。依赖层仅报告 Starlette 的 httpx 弃用提示。
- 迁移模块导入和 argparse 帮助通过，Ruff 的未用导入与未定义符号检查通过。
- 合成输入验证：截止日只核算之前的流水，XIRR 使用传入的期末估值，覆盖面已移除的账单解析只打印记录数，净值映射使用本地显式字段。
- 清除了写死的账户估值、未使用的余额常量、持仓映射、快照日期和个人化的交易示例。本地真实流水及既有 Git 历史未参与测试。

## Change Log

- 2026-12-03 用户确认项目使用与脚本分开，并清理闲置或泄露隐私的内容。

## Version History

- v1 — 初始化。
