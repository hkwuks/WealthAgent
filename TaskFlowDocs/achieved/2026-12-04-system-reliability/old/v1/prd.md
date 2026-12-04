# 修复基金池持久化、策略跟踪中断和启动端口冲突
> Task version: v1
> Status: checking

## Goal
基金池可靠保存，跟踪可继续，启动脚本安全报告端口冲突。

## Task Kind
- Kind: defect

## Background / Confirmed Facts
- 基金池的保存异常被吞掉，损坏的文件会读成空列表。并发读、改、写之间没有互斥。
- 月度入金篮子的一处历史缺口会阻断后续交易日，单账户未捕获异常会终止整个批次。
- 启停脚本曾根据端口寻找进程并发送终止信号。

## Requirements
- 基金池保存失败要明确返回，损坏文件需要保留，重叠修改需要串行提交。
- 历史缺口须可见，缺资料当日不执行入金订单。最新日期行情尚未到齐时继续等待。
- 批量运行中其他账户独立推进，故障账户保留错误。
- 在启动前报告端口冲突。只停止可核验的本项目服务。维持全网卡默认监听。

## Acceptance Criteria
- 用隔离数据覆盖写盘失败、损坏文件和并发增加。
- 用合成报价验证中间缺口、末尾缺口、顺延月度入金、冻结规则与账户隔离。
- 用隔离进程验证启动及重启遇到外部监听会报错退出，同时监听进程仍然运行。

## External Facts
- Depends on external facts: no
- Why not: 从 `backend/api/funds.py`、`backend/fund_quant/factors/research.py` 与 `start.sh` 的本地故障路径验收。

## In Scope
- 基金池 API、研究跟踪及共享回放、服务启停脚本。
## Out of Scope
- 身份验证、真实账户、远端提交及发布。
## Risks / Deferred Items
- 历史缺口只能按现有记录估值，需在跟踪结果说明。
## Open Questions
- 无。
