# 研究代码归位和私有输入脱管
> Task version: v1
> Status: checking

## 目标

工作台使用的研究计算归入基金量化后端，独立研究和手动验证入口归入 scripts，清理确定的无用逻辑和源码中的个人账户信息。

## Task Kind

- Kind: internal

## 验收

1. 工作台接口、测试和内部依赖使用后端包。删除根目录 event_study，独立入口可从 scripts/research 启动。
2. 通用账户工具以调用者提供的日期、余额、估值和映射为输入。真实样本不进入当前差异。
3. 验证现有研究方法及回归用例，并检查迁移范围的敏感常量和过期引用。

## External Facts

- Depends on external facts: no
- Why not: 路由、依赖、脚本及验证方式可从 `backend/fund_quant/factors/research_methods.py`、`scripts/` 和 `tests/fund_quant/` 确定。

## 范围

当前代码和对应回归测试。历史重写另行决定。
