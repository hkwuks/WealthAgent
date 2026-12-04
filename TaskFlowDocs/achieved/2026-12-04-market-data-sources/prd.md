# 补齐市场行情批量查询和多源兜底
> Task version: v1
> Status: completed

## Goal
股票、ETF、国内外指数和债券指数批量请求能正常执行，无法获取实时报价时清楚说明来源和日期。

## Task Kind
- Kind: defect

## Background / Confirmed Facts
- 3 月提交 382c2e6 已增加批量 HTTP 路由，服务层没有对应方法。SSE 对每个代码单独调用批量方法，出错后逐只请求。
- 腾讯公开接口能一次返回数个市场的报价。DAX 和 CAC40 可以用新浪带日期日线检查。
- 中证国债是 H11006，H11070 是中证短融 50。中债综合代码当前失败时被填入零占位。标普现有估值兜底可能混用价格分位。

## Requirements
- 四类市场批量端点复用上游分组请求，再对缺项有界并发补缺，尊重缓存开关，不让排队占用单项超时。
- 同标的实报优先；使用近期可核验日线时展示来源和实际收盘日期，旧数据、替代标的与零占位不能算有效报价。
- 增加验证过的新浪海外日线和中证债券收盘来源，恢复中债综合同口径序列。对齐标普500同口径 PE，缺失时返回暂无。

## Acceptance Criteria
- 四类批量 API 正常，模拟证明合并请求、缺项兜底和缓存行为。国内外两路 SSE 返回逐项结果与结尾汇总。
- 用公开样本和合成响应核对 DAX、恒生、沪深300、纳指100、H11006、H11070、中债综合的标的与数据日期。
- 无数据时明确缺失，收盘价不入当前日实时报价序列，PE 缺失不发估值分位信号。

## External Facts
- Depends on external facts: yes
- Source: https://oss-ch.csindex.com.cn/static/html/csindex/public/uploads/researches/files/zh_CN/20261027175034-%E4%B8%AD%E8%AF%81%E5%80%BA%E5%88%B8%E4%BC%B0%E5%80%BC%E6%97%A5%E6%8A%A52026%E5%B9%B410%E6%9C%8827%E6%97%A5.pdf#page=3
- What it settled: 核对中证国债与中证短融50的代码。
- Source: https://qt.gtimg.cn/q=sh000300,sz399006,us.INX,us.NDX
- What it settled: 核对上游批量分隔符、返回报码和时间字段。
- Source: https://gi.finance.sina.com.cn/hq/daily?symbol=DAX&num=2
- What it settled: 验证 DAX 有最近交易日收盘数据。

## In Scope
- 股票、ETF 和指数的批量入口，行情数据源，报价展示与标普估值。

## Out of Scope
- 交易、用户持仓、远端提交或发布。

## Risks / Deferred Items
- 上游都失败时按缺行情处理，公开日线亦按日期验证。

## Open Questions
- 用户已确认同时覆盖股票与 ETF，行情可显示带日期收盘，真实市盈率缺失则显示暂无。
