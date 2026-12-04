# Plan — 修复基金池持久化、策略跟踪中断和启动端口冲突
> Task version: v1
> Status: checking

No spec required — small, self-contained task.

## Reference Pointers
- TaskFlowDocs/repository-docs/index.md；README.md 的服务监听规则。

## Related Tasks

## Skills / Tools Used
- [PRD] Declared `debugging-and-error-recovery` — 审查重现、核对 API、跟踪回放及启停失败的根因。
- [Plan] Declared `planning-and-task-breakdown` — 用独立验收把三项修复拆成三个步骤，检查正常路径和失败路径。

- [Test] Declared `python-testing` — 用 pytest 的 tmp_path 和 monkeypatch 隔离文件、行情与故障注入。

## Capability Contributions
- [PRD] `debugging-and-error-recovery` | prd.md#Requirements | 把成功误报、历史缺失停止及外部进程被终止分别落到可观察的故障根因。
- [Plan] `planning-and-task-breakdown` | plan.md#Step 1 — 基金池保存 | 为三个独立实现明确正常入口及故障验收。

- [Test] `python-testing` | plan.md#Step 2 — 策略跟踪 | 用合成交易日与临时 SQLite 验证等待、续跑和账户故障隔离。

## Preconditions
- 起点是远端 main 的 ea2d8a1，已使用 TaskFlow 复用归档工作区。
- 合成文件及报价用于回归测试。

## Plan Review
- Verdict: sound
- Coverage: 三项已批准修复均有测试，保留 0.0.0.0 及六个账户冻结规则。
- Verifiability: 从 API、跟踪运行入口和启停脚本分别检验；兼顾故障与正常流程。
- Layer ownership: 读改写由基金池存储边界控制；入金日复用共享执行；启停边界只处理项目进程。

## Approval
- Status: approved
- Approved by: 用户（当前对话）
- Approved at: 2026-12-04 13:27 +0800
- Approved version: v1
- Approved scope: PRD / Plan

## Steps
### Step 1 — 基金池保存
- Goal: 写失败可见并且并发读改写无覆盖。
- Dependencies: 无。
- Files: backend/api/funds.py、基金管理页面和基金池回归测试。
- Implementation checklist:
  - [x] 保留旧格式，同时统一写事务与异常返回。
  - [x] 验证损坏文件、写入失败和并发请求。
- Acceptance: 并发写均保留，错误可观察，原始文件可恢复。
- Verification: pytest 合成 JSON。
- Rollback: 恢复接口代码，存储文件格式未迁移。
- Status: done

### Step 2 — 策略跟踪
- Goal: 跟踪跨过历史行情缺口，逐账户隔离故障。
- Dependencies: 无。
- Files: 研究跟踪、现金回放、状态标签及测试。
- Implementation checklist:
  - [x] 保存已知报价并标记缺口，顺延完整月度入金交易。
  - [x] 验证尾部等待、后续恢复和账户故障隔离。
- Acceptance: 无缺行情模拟订单，保留冻结策略和真实零投入。
- Verification: pytest 按日期推进合成市场。
- Rollback: 回退代码及新增跟踪记录前先备份 SQLite。
- Status: done

### Step 3 — 服务启停
- Goal: 未知端口占用者继续运行并收到明确冲突报告。
- Dependencies: 无。
- Files: 三个启停入口、共享服务控制和 Bash 文件行尾规则。
- Implementation checklist:
  - [x] 扫描端口并验证脚本登记的进程归属。
  - [x] 验证冲突码、保留监听和正常启停。
- Acceptance: 外部进程不收信号，合法后端和前端保留默认监听。
- Verification: shell 语法和隔离监听进程。
- Rollback: 按需恢复脚本，运行文件独立于业务数据。
- Status: done

## Checkpoints
## Verification / Review
- 全量 Pytest 在 Windows 通过 819 项，POSIX 进程归属测试按条件跳过。原有 scipy 数值警告仍可见。
- Ubuntu WSL 使用两个临时端口实测冲突时退出且外来监听仍可连接；项目进程可重启和正常停止。
- Vite 构建通过。模拟 API 验证浏览器保留缓存并可识别读取失败，交易属性补充只提交目标字段，失败返回时保留旧数据。
- Git 差异检查按项目已有的 CRLF 文件设置通过。脚本显式要求 LF，避免 Windows 检出后无法用 POSIX shell 执行。

## Change Log
- 用户明确批准修复第 1、3、4 项，第 2 项要求保留全网监听并解释身份验证。
## Follow-ups
- 已跨过的历史行情缺口继续在账本显示；若修补旧行情，需另行核对并重算。
## Version History
- v1 — 三项系统故障修复。
