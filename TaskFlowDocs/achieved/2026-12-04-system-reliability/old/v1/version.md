# Archived Version v1 — Plan — 修复基金池持久化、策略跟踪中断和启动端口冲突
> Task: 2026-12-04-system-reliability
> Version: v1
> Status: superseded
> Archived: 2026-12-04 14:09 +0800
> Superseded by: v2
> Archive mode: file

## Change Summary
保留第 1 版修复和回归结果。第 2 版处理回测阻塞、基金页面加载和跟踪更新串行。

## Archived Materials
- prd.md
- plan.md

## Restore
Read the archived v1 core docs from a new temporary restore root. Do not overwrite the current task root.

## Inheritance Baseline

- prd.md:5 | ## Goal
- prd.md:16 | ## Requirements
- prd.md:17 | - 基金池保存失败要明确返回，损坏文件需要保留，重叠修改需要串行提交。
- prd.md:18 | - 历史缺口须可见，缺资料当日不执行入金订单。最新日期行情尚未到齐时继续等待。
- prd.md:19 | - 批量运行中其他账户独立推进，故障账户保留错误。
- prd.md:20 | - 在启动前报告端口冲突。只停止可核验的本项目服务。维持全网卡默认监听。
- prd.md:22 | ## Acceptance Criteria
- prd.md:23 | - 用隔离数据覆盖写盘失败、损坏文件和并发增加。
- prd.md:24 | - 用合成报价验证中间缺口、末尾缺口、顺延月度入金、冻结规则与账户隔离。
- prd.md:25 | - 用隔离进程验证启动及重启遇到外部监听会报错退出，同时监听进程仍然运行。
- prd.md:31 | ## In Scope
- prd.md:32 | - 基金池 API、研究跟踪及共享回放、服务启停脚本。
- prd.md:33 | ## Out of Scope
- prd.md:34 | - 身份验证、真实账户、远端提交及发布。
- prd.md:35 | ## Risks / Deferred Items
- prd.md:36 | - 历史缺口只能按现有记录估值，需在跟踪结果说明。
- plan.md:42 | ### Step 1 — 基金池保存 [done]
- plan.md:47 |   - [x] 保留旧格式，同时统一写事务与异常返回。
- plan.md:48 |   - [x] 验证损坏文件、写入失败和并发请求。
- plan.md:49 | - Acceptance: 并发写均保留，错误可观察，原始文件可恢复。
- plan.md:54 | ### Step 2 — 策略跟踪 [done]
- plan.md:59 |   - [x] 保存已知报价并标记缺口，顺延完整月度入金交易。
- plan.md:60 |   - [x] 验证尾部等待、后续恢复和账户故障隔离。
- plan.md:61 | - Acceptance: 无缺行情模拟订单，保留冻结策略和真实零投入。
- plan.md:66 | ### Step 3 — 服务启停 [done]
- plan.md:71 |   - [x] 扫描端口并验证脚本登记的进程归属。
- plan.md:72 |   - [x] 验证冲突码、保留监听和正常启停。
- plan.md:73 | - Acceptance: 外部进程不收信号，合法后端和前端保留默认监听。
