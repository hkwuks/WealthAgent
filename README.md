# WealthAgent · 智能理财 Agent

[![最新版本](https://img.shields.io/github/v/release/hkwuks/WealthAgent)](https://github.com/hkwuks/WealthAgent/releases/latest)
[![许可：AGPL v3](https://img.shields.io/badge/License-AGPL--3.0-blue)](LICENSE)
[更新日志](CHANGELOG.md) · [贡献指南](CONTRIBUTING.md)

查看基金盘中估值与市场行情，用同一套量化引擎研究策略、回测组合和跟踪模拟账户。

**想直接试一个组合？** 从 [基金量化](#-基金量化投资) 开始，可以单独配置黄金 ETF，也可以把它和股票、债券 ETF 放进同一个组合。

**想先验证一个想法？** 打开 [量化研究](#-量化研究)，测试因子或保存自定义策略。两个入口彼此独立，不必先做研究才能回测。

## 📋 目录

- [核心功能](#-核心功能)
- [技术栈](#-技术栈)
- [快速开始](#-快速开始)
- [估值策略](#-估值策略)
- [基金量化投资](#-基金量化投资)
- [量化研究](#-量化研究)
- [黄金期货研究与柜台](#-黄金期货研究与柜台)
- [项目结构](#-项目结构)
- [API 文档](#-api-文档)
- [MCP 集成](#-mcp-集成)
- [Skill 系统](#-skill-系统)
- [数据源](#-数据源)
- [配置说明](#-配置说明)
- [注意事项](#-注意事项)
- [版本与贡献](#-版本与贡献)
- [免责声明](#-免责声明)

---

## 🚀 核心功能

| 入口 | 可以做什么 |
| --- | --- |
| 基金管理与估值 | 按代码添加基金、记录份额，用流式批量估值查看盘中变化。估算值不等于基金公司公布的净值。 |
| 市场数据 | 查看股票、ETF、国内外指数和黄金行情。使用收盘价时请核对交易日期和来源。 |
| 基金量化 | 配置场内 ETF 组合，比较回测与基准，按冻结规则跟踪；场外基金模拟和黄金期货柜台单独记账。 |
| 量化研究 | 挖掘日线因子、评价基金净值、组合策略条件，或验证黄金期货模型。 |

也可以通过 [MCP](#-mcp-集成) 或 [Skill](#-skill-系统) 让 AI 助手查询估值和行情。

---

## 🛠 技术栈

### Backend

| 类别 | 技术 |
|------|------|
| **框架** | [FastAPI](https://fastapi.tiangolo.com/) + Pydantic |
| **ML** | LightGBM · XGBoost · scikit-learn · StatsModels |
| **回测（黄金）** | Walk-Forward · CPCV · Monte Carlo · Triple-Barrier |
| **回测（基金）** | AuroraCore 统一内核 · 场内撮合 · 场外净值确认 · 费用与分红 |
| **风险** | VaR · 波动率 · 回撤 · 风格漂移 · Consecutive Loss · 信号熔断 |
| **数据** | [AkShare](https://akshare.akfamily.xyz/) · [yFinance](https://github.com/ranaroussi/yfinance) · aiohttp · httpx |
| **日志** | Loguru |
| **协议** | MCP (Model Context Protocol) Streamable HTTP |

### Frontend

| 类别 | 技术 |
|------|------|
| **语言** | TypeScript 5 |
| **构建** | Vite 8 |
| **设计** | 原生 DOM 操作 · CSS 自定义属性 |

---

## 🏁 快速开始

### 环境要求

- **Python** ≥ 3.11
- **Node.js** 建议使用 22.12.0（与 CI 一致）
- **网络** — 需要联网获取实时行情

### 后端启动

```bash
# 创建并激活 conda 环境
conda create -n wealth_agent python=3.11
conda activate wealth_agent

# 安装依赖
python -m pip install -r requirements.txt

# 启动服务（MCP 服务器自动随同启动）
uvicorn backend.main:app --reload --host 0.0.0.0 --port 8000
```

✅ 服务启动于 `http://localhost:8000`  
📖 Swagger API 文档：`http://localhost:8000/docs`

### 前端启动

```bash
cd frontend
npm ci
npm run dev
```

✅ 开发服务器默认运行于 `http://localhost:3000`

> **提示**：Vite 已配置代理，`/api` 请求自动转发至后端 `localhost:8000`。

### 第一次使用

打开 [本地界面](http://localhost:3000)。查看估值时，先在**基金管理**中添加基金；只想回测场内组合时，可以直接进入**基金量化 → 组合管理**，无需录入个人持仓。

> 启动示例中的 `0.0.0.0` 会监听所有网卡。仅供本机使用时可改为 `127.0.0.1`，不要将未受保护的服务暴露到公网。

---

## 📐 估值策略

系统根据基金类型和数据可用性，**自动选择最优估值策略**：

| 策略 | 置信度 | 适用基金 |
|------|:------:|----------|
| `real_time_price` — 实时价格 | **100%** | 场内 ETF、LOF |
| `index_based` — 指数跟踪 | **85%** | 指数基金、ETF 联接 |
| `holdings_based` — 持仓加权 | **60–80%** | 主动股票型、混合型 |
| `hybrid_bond` — 债券+股票混合 | **70%** | 偏债混合、二级债基 |
| `hybrid_qdii` — 持仓+指数混合 | **70%** | 主动管理型 QDII |
| `benchmark_only` — 基准参考 | **30%** | 无法获取持仓 / 指数的基金 |

### 计算公式

```
持仓估值： 估算净值 = 昨日净值 × (1 + Σ(持仓占比 × 股票涨跌幅))
指数估值： 估算净值 = 昨日净值 × (1 + 指数涨跌幅)
QDII 混合：估算净值 = 昨日净值 × (1 + 已知持仓贡献 + 剩余仓位 × 参考指数涨跌幅)
```

---

## 🧠 基金量化投资

### 从组合到零投入跟踪

1. 在 **组合管理** 选择场内组合策略或已保存的策略版本。按行填写 ETF 代码和目标权重，核对剩余现金。例如可用沪深 300 ETF、国债 ETF、黄金 ETF 演示三类资产的配置。
2. 填写名义本金，再展开 **回测日期、交易成本与对照策略**，确认起止日期、佣金率、最低佣金和单边滑点。比较策略时使用相同区间和费用。
3. 点击 **运行回测**。先把收益、最大回撤和交易成本与对照策略一起看，再决定是否在支持跟踪的报告上点击 **开启零投入跟踪**。
4. 在 **模拟交易 → 场内组合跟踪** 选择纸面账户，按需更新或停止。跟踪使用冻结规则，不会把历史回测收益记入新账户，也不会向券商下单。

| 分区 | 用途 |
| --- | --- |
| 投资总览 | 查看所选场内账户的资产、持仓、对照曲线与待执行信号。没有账户时显示组合预设，不展示示例收益。 |
| 组合管理 | 配置场内组合、运行回测、查看历史报告。 |
| 策略管理 | 查看基金池策略、信号和场外回测。 |
| 模拟交易 | 分别查看场内组合跟踪、基金模拟账户、黄金期货与柜台。 |
| 收益与风险分析 | 区分模拟组合的表现与单只基金的净值指标。 |

**信号时间不等于成交时间。** 场内日线策略在收盘后生成信号，后续交易时点才模拟成交。即使标的允许日内回转，也不能用收盘后才知道的信息按当天开盘价买入。场外基金按交易属性处理净值、确认和到账，不使用 ETF 开盘价。

### 如何选择策略

| 目标 | 引擎中已注册的策略示例 |
| --- | --- |
| 比较不同基金 | 多因子选基、指数选基、评级增强 |
| 分散组合风险 | 风险平价、层次风险平价（HRP）、最大分散化、最小方差 |
| 随市场变化调整配置 | ETF 轮动、全天候、目标波动率、趋势跟踪 |

具体页面会按标的和用途筛选策略。通过 `GET /api/fund-quant/strategy/list` 可查看引擎注册名称与参数；注册成功不代表支持所有账户或交易方式。

### 回测前先核对什么

- **数据**：检查净值或行情是否覆盖所选日期。多资产比较需要共同可用的历史区间。
- **成本**：场内组合核对佣金、最低收费、滑点和整手限制；场外基金区分份额类别、申赎费率和持有期。
- **风险**：同时查看对照收益、最大回撤与实际持仓。目标权重不等于成交仓位，剩余现金也会影响结果。

---

## 🔬 量化研究

| 页面 | 适合解决的问题 |
| --- | --- |
| ETF / A 股日线 | 哪些因子在历史样本上值得进一步验证？可以挖掘、回测并查看报告。 |
| 基金净值评价 | 如何基于净值序列评价基金，而不把它当作场内行情？ |
| 因子库 | 有哪些可用因子，它们的定义是什么？ |
| 策略与方法 | 如何组合因子与买卖条件，保存有版本的策略，或单独运行研究方法？ |
| 黄金期货研究 | 如何对比黄金期货策略、检验样本外表现或训练模型？ |

要在组合中使用自定义规则，在 **策略与方法** 中保存策略，再到 **基金量化 → 组合管理** 选择相应版本。研究方法的分析结果不等同于可交易策略。

## 🥇 黄金期货研究与柜台

黄金 ETF 使用场内组合流程。黄金期货使用独立的合约、保证金和风控规则，不并入 ETF 账户。

- **量化研究 → 黄金期货研究**：回测、策略比较、样本外验证与 PPO 训练。
- **基金量化 → 模拟交易 → 黄金期货与柜台**：查看行情、信号与柜台状态。手动预览不会提交委托，已提交也不代表已成交，成交以柜台回报为准。

> 离开页面会停止行情和柜台轮询，但不等于关闭定时信号。已启用的定时信号仍会尝试提交委托；如需停止，请将间隔设为关闭。

### 内置策略

| 策略 | 类型 | 核心逻辑 |
|------|------|----------|
| `trend_following` | 趋势跟踪 | 5/20 双均线交叉 + ATR 动态止损 |
| `mean_reversion` | 均值回归 | RSI 超买超卖 + 布林带位置判断 |
| `ml_predictor` | ML 预测 | LightGBM/XGBoost/Ridge 滑动窗口预测 |

### 回测引擎特性

| 特性 | 说明 |
|------|------|
| **成本模型** | 固定滑点 + ATR 动态滑点 + 手续费 |
| **部分成交** | `fill_ratio` 参数模拟流动性不足 |
| **交易延时** | `execution_delay` 参数模拟成交延迟 |
| **Walk-Forward** | 滚动窗口回测，Purging + Embargo 防前视偏差 |
| **CPCV** | 组合清洗交叉验证，计算 PBO 过拟合概率 |
| **Monte Carlo** | Bootstrap 重采样，95% 置信区间风险估计 |
| **Benchmark** | 买入持有基准对比，信息比率 / 跟踪误差 |
| **Triple-Barrier** | López de Prado 三屏障序列标注（ML 策略） |
| **合约展期** | SHFE AU 主力合约前向 / 后向调整 |

### 风控体系

| 检查项 | 🔶 Warning | 🔴 Reject |
|--------|:----------:|:---------:|
| 当日回撤 > 总资产 | 5% | 10% |
| 单日亏损 > 总资产 | 2% | 5% |
| VaR(95%) > 总资产 | 5% | 10% |
| ATR/价格 > | 5% | 10% |
| 信号频率 | 同方向 5 分钟内有信号 → 跳过 |

---

## 📁 项目结构

```
WealthAgent/
├── backend/
│   ├── main.py                   # FastAPI 入口
│   ├── api/                      # HTTP 路由
│   ├── core/                     # 共用量化引擎、因子与撮合
│   ├── fund_quant/               # 基金策略、场内组合、回测与跟踪
│   ├── gold/                     # 黄金期货策略、数据、风控与模型
│   └── mcp_server/               # MCP 服务
├── frontend/src/
│   ├── fundQuantUI.ts            # 基金量化分区与模拟账户切换
│   ├── fundQuant/                # 组合概览与基金功能面板
│   ├── quantResearch/            # 量化研究与共享策略工作台
│   └── goldTradingUI.ts          # 黄金期货研究与柜台界面
├── skills/wealth-agent/          # AI 助手技能
├── tests/
└── README.md
```

---

## 📖 API 文档

启动后端后访问 [http://localhost:8000/docs](http://localhost:8000/docs) 查看完整的 Swagger 交互式文档。

### 基金管理

| 方法 | 端点 | 描述 |
|:----:|:-----|:-----|
| `GET` | `/api/funds` | 获取基金列表 |
| `POST` | `/api/funds/add` | 添加基金 |
| `DELETE` | `/api/funds/{fund_code}` | 删除基金 |
| `GET` | `/api/funds/query/{fund_code}` | 从外部数据源查询基金信息 |
| `GET` | `/api/funds/{fund_code}/nav-history` | 获取净值历史 |

### 估值计算

| 方法 | 端点 | 描述 |
|:----:|:-----|:-----|
| `GET` | `/api/valuation/{fund_code}` | 单个基金估值 |
| `POST` | `/api/valuation/batch` | 批量估值 |
| `POST` | `/api/valuation/batch/stream` | **SSE 流式**批量估值 |
| `GET` | `/api/valuation/{fund_code}/detail` | 估值详情 |
| `GET` | `/api/valuation/{fund_code}/accuracy` | 估值准确性验证 |
| `GET` | `/api/valuation/info/types` | 估值类型说明 |

### 基金量化

| 方法 | 端点 | 描述 |
|:----:|:-----|:-----|
| `GET` | `/api/fund-quant/strategy/list` | 策略列表 |
| `GET` | `/api/fund-quant/strategy/params/{name}` | 策略参数 |
| `POST` | `/api/fund-quant/selection/screen` | 基金筛选 |
| `POST` | `/api/fund-quant/selection/score` | 基金评分 |
| `POST` | `/api/fund-quant/backtest/run` | 运行回测 |
| `GET` | `/api/fund-quant/backtest/list` | 回测记录列表 |
| `POST` | `/api/fund-quant/backtest/compare` | 多策略对比回测 |
| `POST` | `/api/fund-quant/backtest/export/{backtest_id}` | 导出回测结果 |
| `GET` | `/api/fund-quant/signal/latest` | 最新信号 |
| `GET` | `/api/fund-quant/signal/history` | 信号历史（分页） |
| `GET` | `/api/fund-quant/signal/stream` | SSE 信号推送 |
| `GET` | `/api/fund-quant/portfolio/status` | 模拟组合状态 |
| `GET` | `/api/fund-quant/risk/metrics` | 风险指标 |
| `GET` | `/api/fund-quant/data/quality/{fund_code}` | 数据质量报告 |
| `GET` | `/api/fund-quant/nav/{fund_code}` | 量化模块净值历史 |
| `POST` | `/api/fund-quant/data/collect` | 触发数据采集 |
| `GET` | `/api/fund-quant/data/status` | 采集状态 |

### 量化研究与场内跟踪

| 方法 | 端点 | 描述 |
|:----:|:-----|:-----|
| `GET` | `/api/fund-quant/factor-research/workbench` | 查看策略、研究方法与已有版本 |
| `POST` | `/api/fund-quant/factor-research/workbench/definitions` | 保存策略版本 |
| `POST` | `/api/fund-quant/factor-research/workbench/definitions/{strategy_id}/{version}/run` | 运行指定版本 |
| `GET` | `/api/fund-quant/factor-research/reports/{report_id}` | 查看报告 |
| `GET` | `/api/fund-quant/factor-research/tracks` | 列出跟踪账户 |
| `POST` | `/api/fund-quant/factor-research/tracks` | 新建跟踪 |
| `POST` | `/api/fund-quant/factor-research/tracks/{track_id}/run` | 更新跟踪 |
| `POST` | `/api/fund-quant/factor-research/tracks/{track_id}/stop` | 停止跟踪 |

### 黄金期货

| 方法 | 端点 | 描述 |
|:----:|:-----|:-----|
| `GET` | `/api/gold/trading/status` | 系统状态 |
| `GET` | `/api/gold/trading/strategies` | 策略列表 |
| `GET` | `/api/gold/trading/strategies/{strategy_name}` | 策略详情 |
| `POST` | `/api/gold/trading/backtest` | 单策略回测 |
| `POST` | `/api/gold/trading/compare` | 多策略对比 |
| `POST` | `/api/gold/trading/backtest/sensitivity` | 参数敏感性分析 |
| `POST` | `/api/gold/trading/backtest/validation` | 策略验证 |
| `POST` | `/api/gold/trading/backtest/walk-forward` | Walk-Forward 回测 |
| `POST` | `/api/gold/trading/backtest/cpcv` | CPCV 回测 |
| `POST` | `/api/gold/trading/backtest/monte-carlo` | Monte Carlo 模拟 |
| `GET` | `/api/gold/trading/signals` | 交易信号 |
| `POST` | `/api/gold/trading/signal/generate` | 生成信号 |
| `GET` | `/api/gold/trading/risk/status` | 风控状态 |
| `GET` | `/api/gold/trading/market-data` | 市场数据仪表盘 |
| `GET` | `/api/gold/trading/analysis` | 技术分析 |
| `GET` | `/api/gold/trading/feature-importance` | 特征重要性 |
| `POST` | `/api/gold/trading/label/triple-barrier` | Triple-Barrier 标注 |
| `POST` | `/api/gold/trading/sync-data` | 数据同步 |
| `GET` | `/api/gold/trading/bars` | K 线数据 |
| `GET` | `/api/gold/trading/config` | 配置信息 |
| `GET` | `/api/gold/trading/strategy-comparison` | 策略适配度对比 |

### 市场数据

| 方法 | 端点 | 描述 |
|:----:|:-----|:-----|
| `GET` | `/api/market/stock/{stock_code}` | A 股股票行情 |
| `GET` | `/api/market/etf/{etf_code}` | 场内 ETF 行情 |
| `GET` | `/api/market/index/{index_code}` | 国内指数行情 |
| `GET` | `/api/market/global-index/{index_code}` | 全球指数行情 |

---

## 🔌 MCP 集成

系统支持 **MCP (Model Context Protocol) Streamable HTTP** 模式，AI 助手可调用下列工具。

### MCP 配置

```bash
# Claude Code
claude mcp add http wealth-agent http://127.0.0.1:8000/mcp
```

或在 `~/.claude/mcp.json` 中添加：

```json
{
  "mcpServers": {
    "wealth-agent": {
      "type": "http",
      "url": "http://127.0.0.1:8000/mcp"
    }
  }
}
```

> **前提**：后端必须运行在 `http://127.0.0.1:8000`

### MCP 工具一览

**基金 / 市场（12 个）**

| Tool | 功能 |
|:-----|:-----|
| `get_fund_list` | 持仓基金列表 |
| `add_fund` | 添加基金到持仓 |
| `delete_fund` | 删除持仓基金 |
| `get_fund_info` | 基金详细信息 |
| `get_valuation` | 实时估值 |
| `get_batch_valuation` | 批量估值 |
| `get_stock_price` | A 股行情 |
| `get_etf_price` | ETF 行情 |
| `get_index_price` | 国内指数行情 |
| `get_global_index_price` | 海外指数行情 |
| `get_valuation_types` | 估值类型说明 |
| `get_supported_indices` | 支持的指数列表 |

**黄金期货（18 个）**

| Tool | 功能 |
|:-----|:-----|
| `get_gold_status` | 系统状态 |
| `get_gold_strategies` | 策略列表 |
| `get_gold_strategy_detail` | 策略详情 |
| `get_gold_signals` | 交易信号 |
| `generate_gold_signal` | 触发信号生成 |
| `run_gold_strategy_backtest` | 单策略回测 |
| `compare_gold_strategies` | 多策略对比 |
| `run_gold_sensitivity` | 参数敏感性分析 |
| `run_gold_validation` | 策略验证 |
| `run_gold_walk_forward` | Walk-Forward 回测 |
| `run_gold_cpcv` | CPCV 交叉验证 |
| `run_gold_monte_carlo` | Monte Carlo 模拟 |
| `get_gold_risk_status` | 风控状态 |
| `get_gold_market_data` | 市场数据 |
| `get_gold_analysis` | K 线技术分析 |
| `get_gold_feature_importance` | 特征重要性 |
| `run_gold_triple_barrier_label` | Triple-Barrier 标注 |
| `get_gold_config` | 配置信息 |

### MCP Resources

```
fund://{fund_code}              → 基金详细信息
valuation://{fund_code}          → 基金实时估值
market://stock/{stock_code}      → 股票行情
market://etf/{etf_code}          → ETF 行情
market://index/{index_code}      → 国内指数行情
market://global-index/{index_code}     → 海外指数行情
```

### MCP Prompts

| Prompt | 用途 |
|:-------|:-----|
| `analyze_fund` | 分析单只基金投资价值 |
| `portfolio_summary` | 持仓组合总结报告 |
| `market_daily` | 市场日报生成 |

---

## 🧠 Skill 系统

AI 助手可通过 **Skill** 调用已支持的功能，无需手动构造 HTTP 请求。

```
skills/wealth-agent/
└── SKILL.md         # 智能理财 Agent 技能指南
```

| 功能 | 描述 |
|:-----|:-----|
| 🔍 基金查询 | 基金信息、持仓、净值 |
| 📊 实时估值 | 盘中实时估算净值 / 涨跌幅 |
| 📋 持仓管理 | 添加 / 删除 / 查看持仓 |
| 📈 市场数据 | 股票、ETF、指数行情 |
| 🔄 批量估值 | 多基金同时估值 |
| 🥇 黄金期货 | 回测、对比、交易信号 |
| 🛡️ 风控状态 | VaR / 波动率 / 回撤实时监控 |
| 📉 技术分析 | K 线技术指标解读 |

---

## 🌐 数据源

系统整合多数据源，自动选择最优可用数据：

| 数据源 | 数据类型 | 角色 |
|:-------|:---------|:----:|
| 东方财富 | 基金信息 · 持仓 · 净值 | ⭐ 主要 |
| 天天基金 | 基金持仓 | 🔄 备用 |
| AkShare | A 股行情 · ETF · 指数 · 黄金现货 | ⭐ 主要 |
| 新浪财经 | 股票行情 | 🔄 备用 |
| 腾讯财经 | 股票行情 | 🔄 备用 |
| yFinance | 全球指数 · 港股 · COMEX 黄金 | ⭐ 主要 |

---

## ⚙️ 配置说明

- 后端默认配置见 [backend/config.py](backend/config.py)，接口前缀为 `/api`。本地配置、访问令牌、持仓与行情缓存不要提交到仓库。
- 前端开发服务器配置见 [frontend/vite.config.ts](frontend/vite.config.ts)。修改后端端口时，请同步修改代理目标。

---

## ⚠️ 注意事项

| # | 提醒 |
|:--:|:-----|
| 1 | **估值 ≠ 实际净值** — 估算数据仅供参考，以基金公司公布为准 |
| 2 | **持仓滞后** — 持仓数据来自季报，存在时滞，影响估值准确性 |
| 3 | **QDII 时差** — QDII 投资海外市场，估值时间与 A 股不同步 |
| 4 | **历史不代表未来** — 回测基于历史数据，不构成投资建议 |
| 5 | **ML 置信度** — R² 为负时模型预测置信度降低 |
| 6 | **网络依赖** — 需要联网获取实时行情 |
| 7 | **频率限制** — 请合理设置刷新间隔，避免被数据源限制 |
| 8 | **择时信号参考** — 量化信号仅作参考，不构成投资建议 |
| 9 | **AuroraCore 回测** — A/C 份额费率区分需手动指定份额类型 |

---

## 📌 版本与贡献

已发布功能见 [更新日志](CHANGELOG.md)，完整版本及变更对比见 [Releases](https://github.com/hkwuks/WealthAgent/releases)。提交修改前请阅读 [贡献指南](CONTRIBUTING.md) 和 [发版流程](RELEASE.md)。

---

## ⭐ Star History

[查看仓库的 Star 历史](https://www.star-history.com/?repos=hkwuks%2FWealthAgent&type=date)

---

## 📜 免责声明

> 本项目是一个**个人科研项目**，旨在为投资者提供理财决策参考服务。  
> 并不承诺数据的可靠性和准确性，用户在使用时请**自行承担风险**。  
> **估值数据和预测结果仅供参考，不构成任何投资建议。**

---

<p align="center">
  <sub>Built with ⚡ by <a href="https://github.com/hkwuks">hkwuks</a></sub>
  <br>
  <sub>© 2026 智能理财 Agent · WealthAgent</sub>
</p>
