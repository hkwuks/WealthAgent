"""FundQuant API 路由 — 完整实现"""

import uuid
import asyncio
from functools import partial
from datetime import date, datetime, timedelta
from typing import Optional, List, Any
import numpy as np
from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel, Field
from loguru import logger

from .factor_research import router as factor_research_router
from ..fund_quant.core.models import (
    FundSignal, FundQuantResult, BacktestConfig, BacktestResult,
    RiskMetrics, CostModelConfig, FusionSignal, TYPE_COMPAT,
)
from ..fund_quant.core.enums import SignalType, Direction
from ..fund_quant.data.storage import (
    init_db, get_signals, save_backtest_result, get_backtest_result,
    list_backtest_results, get_nav_history, get_fund_meta, save_nav_points,
    get_cash_distributions, save_cash_distributions,
    get_index_nav_prices,
    get_bond_yield_data,
    get_etf_market_data,
    compute_tracking_errors,
)
from ..fund_quant.data.collector import fund_data_collector
from ..fund_quant.backtest.dividend import fund_distribution_events, missing_dividend_coverage
from ..fund_quant.data.quality import data_quality_checker
from ..fund_quant.signal.output import signal_output_service
from ..fund_quant.risk.metrics import risk_metrics_calculator
from ..fund_quant.core.trading import validate_strategy_funds, validated_strategy_params
from ..fund_quant.risk.risk_checks import fund_risk_pipeline as _fund_risk_pipeline

router = APIRouter(prefix="/fund-quant", tags=["基金量化"])
router.include_router(factor_research_router)

# TYPE_COMPAT 定义在 backend.fund_quant.core.models 中


# ── 请求/响应模型 ──

class SelectionRequest(BaseModel):
    fund_type: str = "stock"
    top_n: int = 10
    strategy: str = "multi_factor"  # multi_factor | rating_enhanced
    params: dict = {}


class BacktestRequest(BaseModel):
    strategy_name: str
    fund_codes: List[str]
    start_date: str
    end_date: str
    initial_capital: float = 100000.0
    rebalance_freq: str = "monthly"
    params: dict = {}


class WalkForwardRequest(BaseModel):
    strategy_name: str
    fund_codes: List[str]
    start_date: str
    end_date: str
    initial_capital: float = 100000.0
    params: dict = {}
    validation: dict = {}
    benchmark: Optional[str] = None


class DataCollectRequest(BaseModel):
    fund_codes: List[str]
    years: int = Field(default=5, ge=1, le=30)
    dividends_only: bool = False


class EvaluatePoolRequest(BaseModel):
    fund_codes: List[str]
    force: bool = False


class FactorEvaluateRequest(BaseModel):
    factor_name: str
    fund_codes: List[str]
    start_date: date
    end_date: date


# ── 初始化 ──
init_db()
logger.info("FundQuant 数据库已初始化")


# ── 策略管理 ──

@router.get("/strategy/list")
async def list_strategies():
    """列出可用策略（AuroraCore 统一注册表）"""
    from backend.core.strategy import StrategyRegistry
    import backend.fund_quant.adapter as _adapter  # noqa: F401 — 触发注册
    strategies = []
    for name, cls in StrategyRegistry.list_all().items():
        strategies.append({
            "name": name,
            "type": getattr(cls, "strategy_type", ""),
            "description": getattr(cls, "description", ""),
            "default_params": getattr(cls, "default_params", {}),
            "param_ranges": getattr(cls, "param_ranges", {}),
            "param_choices": getattr(cls, "param_choices", {}),
        })
    return {"success": True, "data": strategies}


@router.get("/strategy/params/{name}")
async def get_strategy_params(name: str):
    """获取 AuroraCore 注册策略的参数（legacy selection 名称经别名映射）。"""
    from backend.core.strategy import StrategyRegistry
    import backend.fund_quant.adapter as _adapter  # noqa: F401
    aurora_aliases = {
        "multi_factor": "multi_factor_aurora",
        "index_selection": "index_selection_aurora",
        "rating_enhanced": "rating_enhanced_aurora",
    }
    lookup_name = aurora_aliases.get(name, name)
    if lookup_name in StrategyRegistry.list_all():
        cls = StrategyRegistry.get(lookup_name)
        return {"success": True, "data": {
            "name": name,
            "type": getattr(cls, "strategy_type", ""),
            "description": getattr(cls, "description", ""),
            "default_params": getattr(cls, "default_params", {}),
            "param_ranges": getattr(cls, "param_ranges", {}),
            "param_choices": getattr(cls, "param_choices", {}),
        }}
    raise HTTPException(status_code=404, detail=f"策略 {name} 未找到")


# ── 因子评价 ──

@router.get("/factor/list")
async def list_factors(domain: Optional[str] = Query("fund"), category: Optional[str] = Query(None)):
    """列出已注册因子及元数据。"""
    from ..core.factor.registry import FactorRegistry
    from ..fund_quant.factors import load_all

    load_all()
    if domain == "gold":
        from ..gold.adapter import GoldDomainAdapter

        GoldDomainAdapter().register_factors()
    return {"success": True, "data": [
        {
            "name": meta.name,
            "display_name": meta.display_name,
            "category": meta.category,
            "domain": meta.domain,
            "description": meta.description,
            "direction": meta.direction,
            "params": meta.params,
            "formula": meta.formula,
            "min_history_days": meta.min_history_days,
            "reference": meta.reference,
            "fund_types": meta.fund_types,
        }
        for meta in FactorRegistry.list(domain=domain, category=category)
    ]}


@router.post("/factor/evaluate")
async def evaluate_factor(req: FactorEvaluateRequest):
    """评价单个基金因子（IC、分组收益、FM、衰减和换手率）。"""
    if not req.fund_codes:
        raise HTTPException(status_code=400, detail="fund_codes 不能为空")
    if req.start_date > req.end_date:
        raise HTTPException(status_code=400, detail="start_date 不能晚于 end_date")

    from ..core.factor.registry import FactorRegistry
    from ..core.factor.evaluation import EvaluationEngine
    from ..fund_quant.data.feed import NavFactorFeed
    from ..fund_quant.factors import load_all

    load_all()
    try:
        factor_cls = FactorRegistry.get(req.factor_name)
    except Exception as exc:
        raise HTTPException(status_code=404, detail=f"因子 {req.factor_name} 未找到") from exc
    meta = factor_cls.meta
    if meta.domain != "fund":
        raise HTTPException(status_code=400, detail="仅支持基金域因子")

    feed = NavFactorFeed()
    report = await asyncio.to_thread(
        EvaluationEngine(feed).run,
        factor_cls(), req.fund_codes, req.start_date, req.end_date,
    )
    return {"success": True, "data": {
        **report.__dict__,
        "evaluation_period": [d.isoformat() for d in report.evaluation_period],
    }}


# ── 选基筛选 ──

@router.post("/selection/screen")
async def selection_screen(req: SelectionRequest):
    """基金筛选"""
    # 策略选择
    from backend.core.strategy import StrategyRegistry
    import backend.fund_quant.adapter as _adapter  # noqa: F401

    if req.strategy in {"multi_factor", "multi_factor_aurora"}:
        strategy = StrategyRegistry.get("multi_factor_aurora")()
        fund_type = TYPE_COMPAT.get(req.fund_type, req.fund_type)
        result = await asyncio.to_thread(
            partial(strategy.screen, fund_type=fund_type, top_n=req.top_n, params=req.params))
        return {"success": True, "data": result}

    if req.strategy in {"index_selection", "index_selection_aurora"}:
        strategy = StrategyRegistry.get("index_selection_aurora")()
        etf_data = await asyncio.to_thread(get_etf_market_data)
        if etf_data:
            strategy._state["liquidity_data"] = etf_data.get("liquidity", {})
            strategy._state["premium_vol_data"] = etf_data.get("premium", {})
        from ..fund_quant.data.storage import get_all_fund_codes, get_nav_history
        tracking = {}
        for code in await asyncio.to_thread(get_all_fund_codes) or []:
            navs = await asyncio.to_thread(get_nav_history, code, limit=120)
            te = await asyncio.to_thread(compute_tracking_errors, code,
                                         [r["nav"] for r in navs if r.get("nav")])
            if te is not None:
                tracking[code] = te
        strategy._state["tracking_errors"] = tracking
        result = await asyncio.to_thread(
            partial(strategy.screen, fund_type="index", top_n=req.top_n, params=req.params))
        return {"success": True, "data": result}

    if req.strategy in {"rating_enhanced", "rating_enhanced_aurora"}:
        from ..fund_quant.adapter import AuroraRatingEnhancedSelection
        strategy = AuroraRatingEnhancedSelection()
        result = await asyncio.to_thread(
            partial(strategy.screen, fund_type=req.fund_type, top_n=req.top_n, params=req.params))
        return {"success": True, "data": result}

    # 其余请求名兜底：任何 selection 名（含 aurora 后缀）都统一走 aurora 适配器
    from ..fund_quant.adapter import AuroraMultiFactorSelection
    strategy = AuroraMultiFactorSelection()

    # 兼容旧值映射
    fund_type = TYPE_COMPAT.get(req.fund_type, req.fund_type)

    # 指数基金使用独立的 5 维度评分策略
    if fund_type == "index":
        from ..fund_quant.adapter import AuroraIndexSelection
        strategy = AuroraIndexSelection()
        # 注入 ETF 市场数据
        etf_data = await asyncio.to_thread(get_etf_market_data)
        if etf_data:
            strategy._state["liquidity_data"] = etf_data.get("liquidity", {})
            strategy._state["premium_vol_data"] = etf_data.get("premium", {})
        # 对每个候选基金计算跟踪误差
        from ..fund_quant.data.storage import get_all_fund_codes, get_nav_history
        tracking = {}
        all_codes = await asyncio.to_thread(get_all_fund_codes) or []
        for code in all_codes:
            navs = await asyncio.to_thread(get_nav_history, code, limit=120)
            nav_vals = [r["nav"] for r in navs if r.get("nav")]
            te = await asyncio.to_thread(compute_tracking_errors, code, nav_vals)
            if te is not None:
                tracking[code] = te
        strategy._state["tracking_errors"] = tracking

        result = await asyncio.to_thread(
            partial(strategy.screen, fund_type="index", top_n=req.top_n, params=req.params))
        return {"success": True, "data": result}

    # 校验请求的 fund_type 是否在策略适用范围内
    # TYPE_COMPAT 会把 "stock"→"equity" 等旧名映射到新名，而 applicable_fund_types
    # 用的是策略原始类型名，两者都校验，避免误判（否则多因子策略永远返回空）
    scorer = strategy.selection_cls()
    applicable = getattr(scorer, "applicable_fund_types", []) or []
    if (req.fund_type not in applicable and fund_type not in applicable):
        # commodity/fof 等无 selection 策略的类型 → 返回空结果而非 400
        return {"success": True, "data": {
            "strategy": scorer.strategy_name,
            "fund_type": fund_type,
            "top_n": req.top_n,
            "rankings": [],
            "total_candidates": 0,
            "message": f"所选类型 '{req.fund_type}' 暂不支持 selection 策略",
        }}

    result = await asyncio.to_thread(partial(strategy.screen, fund_type=fund_type, top_n=req.top_n, params=req.params))
    return {"success": True, "data": result}


@router.post("/selection/score")
async def selection_score(req: SelectionRequest):
    """基金评分"""
    from backend.core.strategy import StrategyRegistry
    import backend.fund_quant.adapter as _adapter  # noqa: F401

    strategy_name = "index_selection_aurora" if TYPE_COMPAT.get(req.fund_type, req.fund_type) == "index" else "multi_factor_aurora"
    strategy = StrategyRegistry.get(strategy_name)()
    result = await asyncio.to_thread(
        partial(strategy.score, fund_type=req.fund_type, params=req.params))
    return {"success": True, "data": result}


# ── 策略资产配置信号（策略为中心，非 per-fund）──

class StrategyAllocationRequest(BaseModel):
    fund_codes: List[str] = []
    capital: float = 100000  # 总资产（用于计算买入金额）
    params: dict = {}

def _load_recent_navs(fund_codes: list[str], days: int = 250) -> dict[str, list[dict]]:
    """加载每个基金最近 days 个交易日的净值（按日期升序）— 单次批量查询"""
    if not fund_codes:
        return {}
    from ..fund_quant.data.storage import get_nav_histories
    all_navs = get_nav_histories(fund_codes)
    out: dict[str, list[dict]] = {}
    for code in fund_codes:
        navs = all_navs.get(code, [])
        recent = navs[-days:]
        out[code] = [{"date": r["date"], "nav": r.get("nav", 0)} for r in recent if r.get("nav")]
    return out


def _load_nav_series(fund_codes: list[str], cutoff_date: str | None = None,
                     lookback_days: int = 0) -> dict[str, list[float]]:
    """加载基金净值序列（纯 float 列表），供 _compute_weights 使用 — 单次批量查询

    lookback_days > 0 时只保留最近 lookback_days 个交易日的净值，
    避免优化器使用过多历史数据导致权重趋同。
    """
    if not fund_codes:
        return {}
    from ..fund_quant.data.storage import get_nav_histories
    # cutoff_date 由内存过滤，避免为每个策略各做一次 SQL；全量一次取回后切片
    all_navs = get_nav_histories(fund_codes)
    nav_series: dict[str, list[float]] = {}
    for code in fund_codes:
        navs = all_navs.get(code, [])
        if cutoff_date:
            navs = [r for r in navs if r.get("date", "") <= cutoff_date]
        vals = [float(r["nav"]) for r in navs if r.get("nav") and float(r["nav"]) > 0]
        if vals:
            nav_series[code] = vals[-lookback_days:] if lookback_days > 0 else vals
    return nav_series


def _etf_rotation_current_signal(fund_codes: list[str], params: dict, capital: float = 100000) -> dict:
    """etf_rotation 当前配置：动量评分 → Top-N 权重 + 买入金额"""
    import numpy as np
    momentum_days = int(params.get("momentum_days", 25))
    top_n = int(params.get("top_n", 1))
    buy_th = float(params.get("buy_threshold", 0.0))

    nav_dict = _load_recent_navs(fund_codes, momentum_days + 10)
    scores: dict[str, float] = {}
    for code, records in nav_dict.items():
        vals = [r["nav"] for r in records if r["nav"] > 0]
        if len(vals) < momentum_days + 5:
            continue
        recent = vals[-(momentum_days + 5):]
        arr = np.array(recent, dtype=np.float64)
        log_p = np.log(arr)
        x = np.arange(len(log_p))
        slope, _ = np.polyfit(x, log_p, 1)
        annualized = np.exp(slope * 250) - 1
        y_pred = slope * x + (np.mean(log_p) - slope * np.mean(x))
        ss_res = float(np.sum((log_p - y_pred) ** 2))
        ss_tot = float(np.sum((log_p - np.mean(log_p)) ** 2))
        r2 = max(0.0, min(1.0, 1 - (ss_res / max(ss_tot, 1e-10))))
        scores[code] = annualized * r2

    if not scores:
        return {"strategy": "etf_rotation_aurora", "direction": "hold", "weights": {},
                "confidence": 0, "reason": "净值数据不足", "top_holdings": [], "buy_amounts": {},
                "momentum_rank": []}

    ranked = sorted(scores, key=lambda c: scores[c], reverse=True)
    # 动量排名（全部，供前端展示候选）
    momentum_rank = [{"fund_code": c, "score": round(scores[c], 4), "rank": i + 1}
                     for i, c in enumerate(ranked) if scores[c] != 0]
    top = ranked[:top_n]

    if scores[top[0]] < buy_th:
        return {"strategy": "etf_rotation_aurora", "direction": "hold", "weights": {},
                "confidence": 0, "buy_amounts": {},
                "reason": f"最高动量 {scores[top[0]]:.4f} 低于阈值 {buy_th}，空仓持币",
                "top_holdings": [], "momentum_rank": momentum_rank}

    weight = 1.0 / len(top)
    top_holdings = [{"fund_code": c, "weight": round(weight, 4),
                     "score": round(scores[c], 4)} for c in top]
    buy_amounts = {c: round(capital * weight, 2) for c in top}
    strength = min(abs(scores[top[0]]) * 10, 1.0)
    freshness = _data_freshness(nav_dict)
    conf, conf_note = _confidence_from_freshness(strength, None, freshness)
    return {"strategy": "etf_rotation_aurora", "direction": "buy",
            "weights": {c: round(weight, 4) for c in top},
            "confidence": conf, "confidence_note": conf_note,
            "capital": round(capital, 2),
            "buy_amounts": buy_amounts,
            "reason": f"动量Top{top_n}: {'  '.join(f'{c}({scores[c]:.3f})' for c in top)}",
            "top_holdings": top_holdings, "momentum_rank": momentum_rank}


def _all_weather_current_signal(fund_codes: list[str], params: dict, capital: float = 100000,
                                nav_series: dict | None = None, dated_nav: dict | None = None) -> dict:
    """all_weather 当前配置：通过 aurora 策略 _compute_weights() 获取权重（走统一引擎逻辑）"""
    if len(fund_codes) < 2:
        return {"strategy": "all_weather_aurora", "direction": "hold",
                "weights": {}, "confidence": 0, "reason": "基金池不足2只",
                "top_holdings": [], "buy_amounts": {}}
    try:
        import backend.fund_quant.adapter as _adapter  # noqa: F401
        from backend.core.strategy import StrategyRegistry
        cls = StrategyRegistry.get("all_weather_aurora")
        strategy = cls()
        strategy.params.update(params)
    except Exception as e:
        return {"strategy": "all_weather_aurora", "direction": "hold",
                "weights": {}, "confidence": 0, "reason": f"策略加载失败: {e}",
                "top_holdings": [], "buy_amounts": {}}

    template = strategy.params.get('asset_template', {})
    unknown = [code for code in fund_codes if not template.get(code, {}).get('asset_class')]
    if unknown:
        return {"strategy": "all_weather_aurora", "direction": "hold", "weights": {},
                "confidence": 0, "reason": f"请先确认资产类别: {', '.join(unknown)}",
                "top_holdings": [], "buy_amounts": {}}
    if strategy.params.get('mode') == 'risk_parity' and not nav_series:
        return {"strategy": "all_weather_aurora", "direction": "hold", "weights": {},
                "confidence": 0, "reason": "共同净值数据不足", "top_holdings": [], "buy_amounts": {}}
    weights = strategy._compute_weights(nav_series=nav_series, codes=fund_codes)

    # 基金名称（从策略 asset_template 获取）
    name_map = {}
    for code, info in strategy.params.get("asset_template", {}).items():
        name_map[code] = info.get("name", code)
    top_holdings = [{"fund_code": c, "weight": w, "fund_name": name_map.get(c, c)}
                    for c, w in sorted(weights.items(), key=lambda kv: -kv[1]) if w > 0]
    buy_amounts = {c: round(capital * w, 2) for c, w in weights.items() if w > 0}
    mode = strategy.params.get("mode", "fixed")

    strength, strength_note = _weight_signal_strength(weights, template=(mode == "fixed"))
    if mode == 'fixed':
        conf, conf_note = 0, '固定模板权重，不代表投资信心'
    else:
        conf, conf_note = _confidence_from_freshness(strength, strength_note, _data_freshness(dated_nav or {}))

    return {"strategy": "all_weather_aurora", "direction": "hold",
            "weights": weights, "confidence": conf, "confidence_note": conf_note,
            "capital": round(capital, 2),
            "buy_amounts": buy_amounts, "mode": mode,
            "reason": f"全天候({mode}) 配置",
            "top_holdings": top_holdings}


def _allocation_current_signal_aurora(strategy_name: str, fund_codes: list[str],
                                       params: dict, capital: float = 100000) -> dict:
    """统一配置信号：通过 aurora 策略的 _compute_weights() 获取权重（走统一引擎逻辑）"""
    if len(fund_codes) < 2:
        return {"strategy": strategy_name, "direction": "hold",
                "weights": {}, "confidence": 0, "reason": "基金池不足2只",
                "top_holdings": [], "buy_amounts": {}}
    try:
        import backend.fund_quant.adapter as _adapter  # noqa: F401 — 触发注册
        from backend.core.strategy import StrategyRegistry
        cls = StrategyRegistry.get(strategy_name)
        strategy = cls()
        strategy.params.update(params)
    except Exception as e:
        return {"strategy": strategy_name, "direction": "hold",
                "weights": {}, "confidence": 0, "reason": f"策略加载失败: {e}",
                "top_holdings": [], "buy_amounts": {}}

    nav_series = _load_nav_series(fund_codes, cutoff_date=None,
                                   lookback_days=strategy.params.get("lookback_days", 756))
    valid_codes = [c for c in fund_codes if len(nav_series.get(c, [])) >= 20]
    if len(valid_codes) < 2:
        return {"strategy": strategy_name, "direction": "hold",
                "weights": {}, "confidence": 0, "reason": "净值数据不足",
                "top_holdings": [], "buy_amounts": {}}

    result = strategy._compute_weights(nav_series, valid_codes)
    weights = result or {}
    top_holdings = [{"fund_code": c, "weight": w}
                    for c, w in sorted(weights.items(), key=lambda kv: -kv[1]) if w > 0]
    buy_amounts = {c: round(capital * w, 2) for c, w in weights.items() if w > 0}
    strength, strength_note = _weight_signal_strength(weights)
    freshness = _data_freshness(nav_series)
    conf, conf_note = _confidence_from_freshness(strength, strength_note, freshness)
    return {"strategy": strategy_name,
            "direction": "buy" if weights else "hold",
            "weights": weights, "confidence": conf, "confidence_note": conf_note,
            "capital": round(capital, 2),
            "buy_amounts": buy_amounts,
            "reason": f"{strategy_name} 配置",
            "top_holdings": top_holdings}


# 内存缓存：fund_codes+params 指纹 -> (expire_ts, response)
_alloc_cache: dict[str, tuple[float, dict]] = {}
_ALLOC_TTL = 8.0  # 秒 — 点击切换策略时命中

def _alloc_cache_key(fund_codes: list[str], params: dict, capital: float) -> str:
    import hashlib, json
    raw = json.dumps({"codes": sorted(fund_codes), "params": params, "capital": capital}, sort_keys=True, ensure_ascii=False)
    return hashlib.md5(raw.encode()).hexdigest()

def _data_freshness(data: dict) -> float:
    """数据新鲜度 0~1 = 有效基金覆盖率 × 净值日期新鲜度。

    - 值含 date 字段（如 _load_recent_navs 的 dict 列表）：最近净值距今越近越高（>60 天 → 0.1）
    - 纯 float 序列（无日期，如 aurora nav_series）：新鲜度取中性 0.6
      # ponytail: 无日期也不读库，用中性基准；需要真实日期就把 raw records 传进来
    """
    import numpy as np
    from datetime import date
    if not data:
        return 0.2
    n = len(data)
    covered = 0
    latest = None
    today = date.today()
    for v in data.values():
        if not v:
            continue
        if isinstance(v[0], dict):
            dts = [str(r.get("date", ""))[:10] for r in v if r.get("date")]
            if not dts:
                continue
            try:
                d = date(*map(int, dts[-1].split("-")))  # 数据按日期升序，取最新
                latest = d if latest is None else min(latest, d)
            except (ValueError, TypeError):
                continue
            covered += 1
        elif len(v) >= 30:
            covered += 1
    if covered == 0:
        return 0.2
    coverage = covered / n
    if latest is not None:
        recency = float(np.clip(1 - (today - latest).days / 60.0, 0.1, 1.0))
    else:
        recency = 0.6  # 纯 float 序列，中性基准
    return round(coverage * recency, 2)


def _weight_signal_strength(weights: dict[str, float], template: bool = False) -> tuple[float, str]:
    """信号强度 + note。

    - template=True（固定模板权重，如全天候 fixed 模式）：策略设计即确定 → 强度 1.0
    - 动态权重: max_weight（最大仓位大小，0~1），多只基金时权重越分散→强度越低
    - 空权重: 0 并附原因
    """
    if template:
        return 1.0, "固定模板权重（策略设计）"
    wv = [w for w in weights.values() if w > 0] if weights else []
    if wv:
        max_w = max(wv)
        if len(wv) >= 2:
            max_w *= 1.0 - 0.4 * abs(max_w - sum(wv) / len(wv))
        return round(max_w, 2), None  # note 交给 freshness 组装
    return 0, "未持仓（无权重）"


def _confidence_from_freshness(strength: float, note: str | None,
                               freshness: float) -> tuple[float, str]:
    """组合 confidence = strength × freshness，并拼出可读说明。"""
    conf = round(strength * freshness, 2)
    parts = []
    if strength > 0:
        parts.append(note or f"信号强度 {strength:.0%}（最大权重）")
    else:
        parts.append(note or "无有效权重")
    parts.append(f"数据新鲜度 {freshness:.0%}")
    return conf, "；".join(parts)


if __name__ == "__main__":
    # 自检：置信度公式与各分支
    from datetime import date, timedelta

    def _mk_series(n, uptrend=False):
        base = 0.9 if not uptrend else 1.0
        return [base + (0.01 * i if uptrend else 0.0) for i in range(n)]

    # 1) 动态信号：有权重 → strength=max_weight
    s, note = _weight_signal_strength({"a": 0.6, "b": 0.4})
    assert 0.3 <= s <= 0.6 and note is None, (s, note)

    # 2) 空权重 hold
    s2, note2 = _weight_signal_strength({})
    assert s2 == 0 and "未持仓" in note2, (s2, note2)

    # 3) 模板 fixed → strength=1.0
    s3, note3 = _weight_signal_strength({"a": 0.4}, template=True)
    assert s3 == 1.0 and "固定模板" in note3, (s3, note3)

    # 4) freshness: 有日期 → 覆盖率×新鲜度（近期数据接近 1）
    today = date.today()
    fd = _data_freshness({"a": [
        {"date": (today - timedelta(days=2)).isoformat(), "nav": 1.1},
        {"date": today.isoformat(), "nav": 1.2}]})
    assert 0.8 <= fd <= 1.0, fd

    # 5) freshness: 过期数据（90 天前）→ 低置信
    fd_stale = _data_freshness({"a": [{"date": (today - timedelta(days=90)).isoformat(), "nav": 1.0}]})
    assert fd_stale <= 0.25, fd_stale

    # 6) freshness: 纯 float 序列（数量足够）→ 中性
    fs = _data_freshness({"a": _mk_series(100)})
    assert 0.2 <= fs <= 1.0, fs

    # 7) 空数据
    assert _data_freshness({}) == 0.2

    # 8) 组合公式
    conf, cnote = _confidence_from_freshness(0.6, None, 0.85)
    assert conf == 0.51 and "信号强度 60%" in cnote, (conf, cnote)

    print("置信度自检通过 ✓")

def _etf_rotation_from_nav(nav_dict: dict[str, list[dict]], params: dict, capital: float) -> dict:
    """基于已取回的 nav_dict 计算动量，无额外 DB"""
    import numpy as np
    momentum_days = int(params.get("momentum_days", 25))
    top_n = int(params.get("top_n", 1))
    buy_th = float(params.get("buy_threshold", 0.0))
    scores: dict[str, float] = {}
    for code, records in nav_dict.items():
        vals = [r["nav"] for r in records if r["nav"] > 0]
        if len(vals) < momentum_days + 5:
            continue
        recent = vals[-(momentum_days + 5):]
        arr = np.array(recent, dtype=np.float64)
        log_p = np.log(arr)
        x = np.arange(len(log_p))
        slope, _ = np.polyfit(x, log_p, 1)
        annualized = np.exp(slope * 250) - 1
        y_pred = slope * x + (np.mean(log_p) - slope * np.mean(x))
        ss_res = float(np.sum((log_p - y_pred) ** 2))
        ss_tot = float(np.sum((log_p - np.mean(log_p)) ** 2))
        r2 = max(0.0, min(1.0, 1 - (ss_res / max(ss_tot, 1e-10))))
        scores[code] = annualized * r2
    if not scores:
        return {"strategy": "etf_rotation_aurora", "direction": "hold", "weights": {},
                "confidence": 0, "reason": "净值数据不足", "top_holdings": [], "buy_amounts": {},
                "momentum_rank": []}
    ranked = sorted(scores, key=lambda c: scores[c], reverse=True)
    momentum_rank = [{"fund_code": c, "score": round(scores[c], 4), "rank": i + 1}
                     for i, c in enumerate(ranked) if scores[c] != 0]
    top = ranked[:top_n]
    if scores[top[0]] < buy_th:
        return {"strategy": "etf_rotation_aurora", "direction": "hold", "weights": {},
                "confidence": 0, "buy_amounts": {},
                "reason": f"最高动量 {scores[top[0]]:.4f} 低于阈值 {buy_th}，空仓持币",
                "top_holdings": [], "momentum_rank": momentum_rank}
    weight = 1.0 / len(top)
    top_holdings = [{"fund_code": c, "weight": round(weight, 4), "score": round(scores[c], 4)} for c in top]
    buy_amounts = {c: round(capital * weight, 2) for c in top}
    conf, conf_note = _confidence_from_freshness(min(abs(scores[top[0]]) * 10, 1.0), None,
                                                 _data_freshness(nav_dict))
    return {"strategy": "etf_rotation_aurora", "direction": "buy",
            "weights": {c: round(weight, 4) for c in top},
            "confidence": conf, "confidence_note": conf_note,
            "capital": round(capital, 2), "buy_amounts": buy_amounts,
            "reason": f"动量Top{top_n}: {'  '.join(f'{c}({scores[c]:.3f})' for c in top)}",
            "top_holdings": top_holdings, "momentum_rank": momentum_rank}

def _aurora_from_nav(strategy_name: str, nav_series: dict[str, list[float]], valid_codes: list[str],
                     params: dict, capital: float, dated_nav: dict | None = None) -> dict:
    """基于已取回的 nav_series 计算权重，无额外 DB"""
    try:
        import backend.fund_quant.adapter as _adapter  # noqa: F401
        from backend.core.strategy import StrategyRegistry
        cls = StrategyRegistry.get(strategy_name)
        strategy = cls()
        strategy.params.update(params)
    except Exception as e:
        return {"strategy": strategy_name, "direction": "hold", "weights": {}, "confidence": 0,
                "reason": f"策略加载失败: {e}", "top_holdings": [], "buy_amounts": {}}
    if len(valid_codes) < 2:
        return {"strategy": strategy_name, "direction": "hold", "weights": {}, "confidence": 0,
                "reason": "净值数据不足", "top_holdings": [], "buy_amounts": {}}
    result = strategy._compute_weights(nav_series, valid_codes)
    weights = result or {}
    top_holdings = [{"fund_code": c, "weight": w} for c, w in sorted(weights.items(), key=lambda kv: -kv[1]) if w > 0]
    buy_amounts = {c: round(capital * w, 2) for c, w in weights.items() if w > 0}
    strength, strength_note = _weight_signal_strength(weights)
    freshness = _data_freshness(dated_nav or {})
    conf, conf_note = _confidence_from_freshness(strength, strength_note, freshness)
    return {"strategy": strategy_name, "direction": "buy" if weights else "hold",
            "weights": weights, "confidence": conf, "confidence_note": conf_note,
            "capital": round(capital, 2),
            "buy_amounts": buy_amounts, "reason": f"{strategy_name} 配置", "top_holdings": top_holdings}

@router.post("/strategy/allocation/current")
async def strategy_allocation_current(req: StrategyAllocationRequest):
    """策略资产配置信号 — 单次批量取数 + 结果缓存，命中时 <20ms"""
    import time
    fund_codes = req.fund_codes or []
    capital = req.capital or 100000
    if not fund_codes:
        return {"success": True, "data": {"strategies": [], "fund_codes": []}}

    # 缓存命中直接返回
    ckey = _alloc_cache_key(fund_codes, req.params, capital)
    now = time.monotonic()
    hit = _alloc_cache.get(ckey)
    if hit and hit[0] > now:
        return hit[1]

    # 单次批量取数，全部策略复用
    from ..fund_quant.data.storage import get_nav_histories
    # 8s TTL 内并发请求合并由上层缓存兜住；此处只做一次 IN 查询
    all_navs_raw = await asyncio.to_thread(get_nav_histories, fund_codes)

    # etf_rotation 用最近 35 天
    etf_recent = {c: [{"date": r["date"], "nav": r.get("nav", 0)} for r in (all_navs_raw.get(c, [])[-35:]) if r.get("nav")] for c in fund_codes}
    from backend.core.aligned_nav import align_nav_histories
    dated = {c: [(r['date'], r['nav']) for r in all_navs_raw.get(c, [])
                 if r.get('date') and r.get('nav') and float(r['nav']) > 0] for c in fund_codes}
    nav_series_all = {c: values[-756:] for c, values in align_nav_histories(dated, fund_codes).items()}
    valid_codes_all = [c for c in fund_codes if c in nav_series_all]
    stale = []
    for code in fund_codes:
        try:
            last = date.fromisoformat(dated[code][-1][0])
            if not 0 <= (date.today() - last).days <= 14:
                stale.append(code)
        except (IndexError, ValueError, TypeError):
            stale.append(code)

    signals: list[dict] = []
    # 每个策略独立 try，互不影响
    try:
        if stale:
            raise ValueError(f"净值缺失或超过 14 天未更新: {', '.join(stale)}")
        signals.append(_etf_rotation_from_nav(etf_recent, req.params, capital))
    except Exception as e:
        signals.append({"strategy": "etf_rotation_aurora", "direction": "hold", "weights": {}, "confidence": 0,
                        "reason": f"计算异常: {e}", "top_holdings": [], "buy_amounts": {}, "momentum_rank": []})
    # all_weather 不依赖 nav_series（固定模板），单独处理
    try:
        signals.append(_all_weather_current_signal(fund_codes, req.params, capital,
                                                   None if stale else nav_series_all, all_navs_raw))
    except Exception as e:
        signals.append({"strategy": "all_weather_aurora", "direction": "hold", "weights": {}, "confidence": 0,
                        "reason": f"计算异常: {e}", "top_holdings": [], "buy_amounts": {}})
    for sn in (
        "bl_quadrant_aurora", "black_litterman_aurora", "risk_parity_aurora",
        "dynamic_risk_parity_aurora", "vol_targeting_aurora", "trend_following_aurora",
        "gmv_aurora", "hrp_aurora", "max_diversification_aurora",
    ):
        try:
            if stale:
                raise ValueError(f"净值缺失或超过 14 天未更新: {', '.join(stale)}")
            signals.append(_aurora_from_nav(sn, nav_series_all, valid_codes_all, req.params, capital, all_navs_raw))
        except Exception as e:
            signals.append({"strategy": sn, "direction": "hold", "weights": {}, "confidence": 0,
                            "reason": f"计算异常: {e}", "top_holdings": [], "buy_amounts": {}})

    resp = {"success": True, "data": {"strategies": signals, "fund_codes": fund_codes}}
    _alloc_cache[ckey] = (now + _ALLOC_TTL, resp)
    # 简单 LRU：超过 64 条淘汰最旧
    if len(_alloc_cache) > 64:
        oldest = min(_alloc_cache, key=lambda k: _alloc_cache[k][0])
        _alloc_cache.pop(oldest, None)
    return resp


# ── 回测 ──

def _run_aurora_metrics(strategy_name: str, fund_codes: list[str],
                        start_date: str, end_date: str,
                        initial_capital: float, params: dict, confirmation_delays=None) -> dict:
    """轻量级 aurora 回测 — 只返回指标字典，不保存结果（供 param-scan 使用）"""
    from datetime import date
    from backend.core import FundNavPoint

    nav_dict = {}
    for code in fund_codes:
        navs = get_nav_history(code, start_date, end_date)
        if navs:
            nav_dict[code] = [{"date": r["date"], "nav": r.get("nav", 0)}
                              for r in navs if r.get("nav")]
    missing = [code for code in fund_codes if not nav_dict.get(code)]
    if not fund_codes or missing:
        raise ValueError("缺少所选基金的历史净值，无法扫描：" + "、".join(missing))

    all_points: list[FundNavPoint] = []
    for code, records in nav_dict.items():
        for r in records:
            all_points.append(FundNavPoint(
                fund_code=code,
                date=date.fromisoformat(r["date"]),
                nav=r["nav"],
            ))
    all_points.sort(key=lambda p: (p.date, p.fund_code))

    engine = _build_fund_backtest_engine({
        "strategy_name": strategy_name, "initial_capital": initial_capital, "params": params,
        "confirmation_delays": confirmation_delays,
    }, all_points)
    report = engine.run()

    eq = report.equity_curve
    equities = [e.get("equity", 0) for e in eq]
    total_return = (equities[-1] / equities[0] - 1) if equities and equities[0] > 0 else 0
    n_date = len(set(p.date for p in all_points))
    total_days = max(n_date, 1)
    ann_return = (1 + total_return) ** (252 / total_days) - 1
    daily_ret = [(equities[i] - equities[i-1]) / equities[i-1]
                 for i in range(1, len(equities)) if equities[i-1] > 0]
    vol = float(np.std(daily_ret, ddof=1)) * np.sqrt(252) if len(daily_ret) > 1 else 0
    sharpe = ann_return / vol if vol > 0 else 0
    neg_rets = [r for r in daily_ret if r < 0]
    downside_vol = float(np.std(neg_rets, ddof=1)) * np.sqrt(252) if len(neg_rets) > 1 else 1e-6
    sortino = ann_return / downside_vol if downside_vol > 0 else 0
    peak = equities[0] if equities else 1
    mdd = 0.0
    for e in equities:
        if e > peak: peak = e
        dd = (peak - e) / peak if peak > 0 else 0
        mdd = max(mdd, dd)
    wins = sum(1 for r in daily_ret if r > 0)
    win_rate = wins / len(daily_ret) if daily_ret else 0
    calmar = ann_return / mdd if mdd > 0 else 0

    return {
        "sharpe": round(sharpe, 4),
        "total_return": round(total_return, 4),
        "max_drawdown": round(mdd, 4),
        "volatility": round(vol, 4),
        "sortino": round(sortino, 4),
        "calmar": round(calmar, 4),
        "win_rate": round(win_rate, 4),
        "total_trades": report.total_trades,
    }


def _filter_nav_records(records: list[dict], start_date: str, end_date: str) -> list[dict]:
    """限制回测净值到请求区间，防止把区间外数据送入引擎。"""
    return [r for r in records if start_date <= str(r.get("date", "")) <= end_date]


def _equal_weight_benchmark_return(fund_codes: list[str], start_date: str, end_date: str,
                                   dividend_history: dict | None = None) -> float | None:
    """按共同可观测交易日计算基金池等权基准收益。"""
    by_code = {}
    for code in fund_codes:
        values = {
            r["date"]: float(r["nav"])
            for r in get_nav_history(code, start_date, end_date)
            if r.get("nav") and float(r["nav"]) > 0
        }
        if values:
            by_code[code] = values
    if not fund_codes or len(by_code) != len(fund_codes):
        return None

    dates = sorted(set.intersection(*(set(values) for values in by_code.values())))
    if len(dates) < 2:
        return None
    dividends = fund_distribution_events(dividend_history or {})
    cumulative = 1.0
    for previous, current in zip(dates, dates[1:]):
        daily = []
        for code, values in by_code.items():
            cash = sum(event.per_share for event in dividends if event.symbol == code
                       and previous < event.ex_date <= current and event.record_date > dates[0])
            daily.append((values[current] + cash) / values[previous] - 1)
        cumulative *= 1 + float(np.mean(daily))
    return cumulative - 1.0


def _build_fund_backtest_engine(config_dict: dict, all_points):
    from backend.core import BacktestEngine, BacktestConfig, T1ExecutionEngine
    from backend.core.strategy import StrategyRegistry

    strategy_name = config_dict.get("strategy_name", "")
    initial_capital = config_dict.get("initial_capital", 100000)
    # 构建引擎
    import backend.fund_quant.adapter as _adapter  # noqa: F401
    try:
        strategy_cls = StrategyRegistry.get(strategy_name)
    except KeyError:
        raise RuntimeError(f"策略 {strategy_name} 未注册")

    custom_params = config_dict.get("params", {})
    strategy = strategy_cls()
    strategy.params.update(custom_params)
    execution = T1ExecutionEngine(confirmation_delays=config_dict.get("confirmation_delays"))
    dividend_history = config_dict.get("dividend_history")
    if dividend_history is None:
        dividend_history = get_cash_distributions(sorted({point.fund_code for point in all_points}))
    execution.set_fund_distributions(fund_distribution_events(dividend_history))
    execution.set_capital(initial_capital)

    engine = BacktestEngine(BacktestConfig(initial_capital=initial_capital))
    engine.set_strategy(strategy)
    engine.set_executor(execution)
    from ..fund_quant.adapter import FundCostModelAdapter
    engine.set_cost_model(FundCostModelAdapter())
    engine.set_risk(_fund_risk_pipeline(strategy_name))
    engine.set_data(all_points)

    return engine


def _run_backtest_sync(config_dict: dict) -> str:
    """同步回测任务 — 使用 AuroraCore 统一引擎（BacktestEngine）"""
    from datetime import date
    from backend.core import FundNavPoint

    backtest_id = config_dict.get("backtest_id", f"bt_{uuid.uuid4().hex[:12]}")

    strategy_name = config_dict.get("strategy_name", "")
    fund_codes = config_dict.get("fund_codes", [])
    start = config_dict.get("start_date", "2024-01-01")
    end = config_dict.get("end_date", "2025-12-31")
    initial_capital = config_dict.get("initial_capital", 100000)

    # 获取净值数据
    nav_dict = {}
    for code in fund_codes:
        navs = get_nav_history(code, start, end)
        if navs:
            nav_dict[code] = [{"date": r["date"], "nav": r.get("nav", 0)}
                              for r in navs if r.get("nav")]

    missing = [code for code in fund_codes if not nav_dict.get(code)]
    if not fund_codes or missing:
        raise ValueError("缺少所选基金的历史净值，无法回测" + ("：" + "、".join(missing) if missing else ""))

    # 构建 FundNavPoint 列表
    all_points: list[FundNavPoint] = []
    for code, records in nav_dict.items():
        for r in records:
            all_points.append(FundNavPoint(
                fund_code=code,
                date=date.fromisoformat(r["date"]),
                nav=r["nav"],
            ))
    all_points.sort(key=lambda p: (p.date, p.fund_code))

    dividend_history = get_cash_distributions(fund_codes)
    engine = _build_fund_backtest_engine({**config_dict, "dividend_history": dividend_history}, all_points)

    report = engine.run()

    # 从 equity_curve 计算指标
    eq = report.equity_curve
    equities = [e.get("equity", 0) for e in eq]
    total_return = (equities[-1] / equities[0] - 1) if equities and equities[0] > 0 else 0
    n_date = len(set(p.date for p in all_points))
    total_days = max(n_date, 1)
    ann_return = (1 + total_return) ** (252 / total_days) - 1 if total_days > 0 else 0
    daily_ret = [(equities[i] - equities[i-1]) / equities[i-1]
                 for i in range(1, len(equities)) if equities[i-1] > 0]
    vol = float(np.std(daily_ret, ddof=1)) * np.sqrt(252) if len(daily_ret) > 1 else 0
    sharpe = ann_return / vol if vol > 0 else 0

    # Sortino
    neg_rets = [r for r in daily_ret if r < 0]
    downside_vol = float(np.std(neg_rets, ddof=1)) * np.sqrt(252) if len(neg_rets) > 1 else 1e-6
    sortino = ann_return / downside_vol if downside_vol > 0 else 0

    # 最大回撤
    peak = equities[0] if equities else 1
    mdd = 0.0
    for e in equities:
        if e > peak:
            peak = e
        dd = (peak - e) / peak if peak > 0 else 0
        mdd = max(mdd, dd)

    # 胜率
    wins = sum(1 for r in daily_ret if r > 0)
    win_rate = wins / len(daily_ret) if daily_ret else 0

    # Calmar
    calmar = ann_return / mdd if mdd > 0 else 0
    benchmark_return = _equal_weight_benchmark_return(fund_codes, start, end, dividend_history)

    # 保存结果
    from ..fund_quant.core.models import BacktestResult as BResult, BacktestConfig as BConfig
    bt_config = BConfig(
        strategy_name=strategy_name, fund_codes=fund_codes,
        start_date=start, end_date=end,
        initial_capital=initial_capital,
        params=config_dict.get("params", {}),
    )
    result = BResult(
        backtest_id=backtest_id, config=bt_config,
        status="completed",
        total_return=round(total_return, 4),
        annual_return=round(ann_return, 4),
        max_drawdown=round(mdd, 4),
        volatility=round(vol, 4),
        sharpe_ratio=round(sharpe, 4),
        sortino_ratio=round(sortino, 4),
        calmar_ratio=round(calmar, 4),
        win_rate=round(win_rate, 4),
        total_trades=report.total_trades,
        benchmark_return=round(benchmark_return, 4) if benchmark_return is not None else None,
        warnings=_fund_dividend_warnings(dividend_history, fund_codes, all_points) +
                 (["缺少历史时点基金规模、费率和评级资料，相关选基维度使用默认值。"]
                  if strategy_name in ("multi_factor_aurora", "index_selection_aurora", "rating_enhanced_aurora") else []) +
                 (["跟踪误差、流动性和溢价稳定性的历史时点数据未提供，评分使用中性值。"]
                  if strategy_name == "index_selection_aurora" else []),
        equity_curve=eq,
    )
    result.backtest_id = backtest_id
    save_backtest_result(result)
    logger.info(f"AuroraEngine回测 [{backtest_id}] 完成: 收益 {total_return:.2%}")

    return backtest_id


async def _run_backtest_async(config_dict: dict) -> str:
    """异步回测任务 — AuroraCore 统一引擎（线程池执行）"""
    try:
        return await asyncio.to_thread(_run_backtest_sync, config_dict)
    except Exception as error:
        config = BacktestConfig(**{k: v for k, v in config_dict.items() if k != "backtest_id"})
        reason = str(error) if isinstance(error, ValueError) else '回测运行失败，请检查数据与配置'
        result = BacktestResult(backtest_id=config_dict["backtest_id"], config=config, status="failed", warnings=[reason])
        await asyncio.to_thread(save_backtest_result, result)
        return config_dict["backtest_id"]


@router.post("/backtest/run")
async def run_backtest(req: BacktestRequest):
    """运行回测 (在线程池同步执行)"""
    funds = await _load_nav_backtest_funds(req.fund_codes)
    backtest_id = f"bt_{uuid.uuid4().hex[:12]}"
    config = BacktestConfig(
        strategy_name=req.strategy_name,
        fund_codes=req.fund_codes,
        start_date=req.start_date,
        end_date=req.end_date,
        initial_capital=req.initial_capital,
        rebalance_freq=req.rebalance_freq,
        params=req.params,
    )

    # 同步执行（在线程池中避免阻塞事件循环）
    config_dict = config.model_dump()
    config_dict["backtest_id"] = backtest_id
    config_dict["confirmation_delays"] = _fund_execution_delays(funds)
    try:
        await asyncio.to_thread(_run_backtest_sync, config_dict)
    except ValueError as error:
        raise HTTPException(status_code=422, detail=str(error)) from error

    # 获取结果
    result = await asyncio.to_thread(get_backtest_result, backtest_id)

    return {
        "success": True,
        "data": {
            "backtest_id": backtest_id,
            "status": result["status"] if result else "completed",
            "message": "回测完成",
            "config": {
                "strategy": req.strategy_name,
                "fund_codes": req.fund_codes,
                "period": f"{req.start_date} ~ {req.end_date}",
                "initial_capital": req.initial_capital,
            },
        },
    }


def _run_fund_walk_forward(req: WalkForwardRequest, confirmation_delays=None):
    from datetime import date
    from backend.core import FundNavPoint
    from backend.core.validation import WalkForwardValidator
    from ..fund_quant.data.storage import get_index_history

    options = {"train_window_days": 1260, "test_window_days": 126, "step_size_days": 21,
               "expanding_window": True, "min_train_trades": 20, "warmup_days": 0}
    unknown = set(req.validation) - set(options)
    if unknown:
        raise ValueError("不支持的验证参数：" + "、".join(sorted(unknown)))
    options.update(req.validation)
    for key in ("train_window_days", "test_window_days", "step_size_days"):
        if type(options[key]) is not int or options[key] <= 0:
            raise ValueError(f"{key} 必须是正整数")
    for key in ("min_train_trades", "warmup_days"):
        if type(options[key]) is not int or options[key] < 0:
            raise ValueError(f"{key} 必须是非负整数")
    if type(options["expanding_window"]) is not bool:
        raise ValueError("expanding_window 必须是布尔值")
    if req.initial_capital <= 0:
        raise ValueError("初始资金必须大于零")

    by_day = {}
    for code in req.fund_codes:
        history = get_nav_history(code, req.start_date, req.end_date)
        if not history:
            raise ValueError(f"{code} 缺少历史净值")
        observed = set()
        for row in history:
            nav = float(row["nav"]) if row.get("nav") is not None else float("nan")
            if not np.isfinite(nav) or nav <= 0:
                raise ValueError(f"{code} 净值无效")
            day = date.fromisoformat(row["date"])
            if day in observed:
                raise ValueError(f"{code} 净值日期重复：{day}")
            observed.add(day)
            by_day.setdefault(day, []).append(FundNavPoint(fund_code=code, date=day, nav=nav))
        if not observed:
            raise ValueError(f"{code} 缺少有效历史净值")
    for day, points in by_day.items():
        if len(points) != len(req.fund_codes):
            raise ValueError(f"{day} 基金净值截面不完整，无法可靠划分验证窗口")
    sessions = [sorted(points, key=lambda point: point.fund_code) for _, points in sorted(by_day.items())]
    if len(sessions) < options["train_window_days"] + options["test_window_days"]:
        raise ValueError("交易日数量不足以划分训练期和测试期")
    dividend_history = get_cash_distributions(req.fund_codes)
    config = {"strategy_name": req.strategy_name, "fund_codes": req.fund_codes,
              "initial_capital": req.initial_capital, "params": req.params,
              "confirmation_delays": confirmation_delays, "dividend_history": dividend_history}
    validator = WalkForwardValidator(train_window=options["train_window_days"],
        test_window=options["test_window_days"], step_size=options["step_size_days"],
        expanding=options["expanding_window"], purge_days=0, complete_only=True)
    result = validator.run(sessions, lambda points: _build_fund_backtest_engine(config, points),
                           warmup_bars=options["warmup_days"])
    if not result["windows"]:
        raise ValueError("没有可用的样本外窗口")
    benchmark_rows = sorted((row["date"], float(row["close"])) for row in
                            (get_index_history(req.benchmark) or []) if row.get("close")) if req.benchmark else []
    benchmark_by_day = dict(benchmark_rows)
    for window in result["windows"]:
        before = benchmark_by_day.get(window["benchmark_anchor"])
        ending = benchmark_by_day.get(window["test_end"])
        reference = ending / before - 1 if before and ending and before > 0 and ending > 0 else None
        window["benchmark_return"] = reference
        window["excess_return"] = window["test_return"] - reference if reference is not None else None
        window["trades_ok"] = window["train_trades"] >= options["min_train_trades"]
    total = len(result["windows"])
    traded = sum(window["test_trades"] for window in result["windows"])
    valid = [window for window in result["windows"] if window["trades_ok"]]
    compared = [window for window in valid if window["benchmark_return"] is not None]
    overlap = options["step_size_days"] < options["test_window_days"]
    result["summary"] = {"total_windows": total, "valid_windows": len(valid),
                         "avg_return": sum(window["test_return"] for window in valid) / len(valid) if valid else None,
                         "avg_sharpe": None, "insufficient": overlap or len(valid) < 3 or traded < 10, "total_trades": traded,
                         "avg_benchmark_return": sum(w["benchmark_return"] for w in compared) / len(compared) if compared else None,
                         "avg_excess_return": sum(w["excess_return"] for w in compared) / len(compared) if compared else None}
    result["config"] = options
    warnings = _fund_dividend_warnings(dividend_history, req.fund_codes,
                                      [point for points in sessions for point in points])
    result["warning"] = "固定参数、无自动选参；测试账户独立重置" + (
        "，测试期未预热" if not options["warmup_days"] else ""
    ) + "；" + " ".join(warnings)
    if req.strategy_name in ("multi_factor_aurora", "index_selection_aurora", "rating_enhanced_aurora"):
        result["warning"] += "；缺少历史时点基金规模、费率和评级资料"
    if overlap:
        result["warning"] += "；测试窗口重叠，不视为独立样本"
    if req.benchmark:
        result["warning"] += "；指数基准不计交易费"
        if any(window["benchmark_return"] is None for window in result["windows"]):
            result["warning"] += "；部分窗口缺少基准历史"
    return result


@router.post("/backtest/walk-forward")
async def walk_forward_backtest(req: WalkForwardRequest):
    if not req.fund_codes or len(set(req.fund_codes)) != len(req.fund_codes) or req.start_date >= req.end_date:
        raise HTTPException(status_code=400, detail="请选择基金并提供有效日期区间")
    funds = await _load_nav_backtest_funds(req.fund_codes)
    try:
        return {"success": True, "data": await asyncio.to_thread(_run_fund_walk_forward, req, _fund_execution_delays(funds))}
    except (ValueError, NotImplementedError) as error:
        raise HTTPException(status_code=422, detail=str(error)) from error


async def get_backtest(backtest_id: str):
    """获取回测结果"""
    result = await asyncio.to_thread(get_backtest_result, backtest_id)
    if not result:
        raise HTTPException(status_code=404, detail="回测结果未找到")

    import json
    payload = dict(result)
    if "result_json" in payload and payload["result_json"]:
        try:
            payload["result"] = json.loads(payload["result_json"])
        except (json.JSONDecodeError, TypeError):
            pass
    if "config_json" in payload and payload["config_json"]:
        try:
            payload["config"] = json.loads(payload["config_json"])
        except (json.JSONDecodeError, TypeError):
            pass

    return {"success": True, "data": payload}


@router.get("/backtest/list")
async def list_backtests(strategy_name: Optional[str] = None, limit: int = 20):
    """列出回测记录"""
    results = await asyncio.to_thread(partial(list_backtest_results, strategy_name=strategy_name, limit=limit))
    return {"success": True, "data": results, "total": len(results)}


@router.post("/backtest/compare")
async def compare_backtests(req: BacktestRequest):
    """多策略对比回测 — 一次提交，并行执行"""
    funds = await _load_nav_backtest_funds(req.fund_codes)
    confirmation_delays = _fund_execution_delays(funds)
    # 需要策略名称列表（逗号分隔）
    strategy_names = [s.strip() for s in req.strategy_name.split(",")]
    backtest_ids = []

    for sn in strategy_names:
        bid = f"bt_{uuid.uuid4().hex[:12]}"
        config = BacktestConfig(
            strategy_name=sn,
            fund_codes=req.fund_codes,
            start_date=req.start_date,
            end_date=req.end_date,
            initial_capital=req.initial_capital,
            rebalance_freq=req.rebalance_freq,
            params=req.params,
        )
        result = BacktestResult(backtest_id=bid, config=config, status="pending")
        await asyncio.to_thread(save_backtest_result, result)
        config_dict = config.model_dump()
        config_dict["backtest_id"] = bid
        config_dict["confirmation_delays"] = confirmation_delays
        asyncio.create_task(_run_backtest_async(config_dict))
        backtest_ids.append({"strategy": sn, "backtest_id": bid})

    return {"success": True, "data": {"comparison_id": f"cmp_{uuid.uuid4().hex[:8]}",
                                       "backtests": backtest_ids}}


@router.post("/backtest/export/{backtest_id}")
async def export_backtest(backtest_id: str, fmt: str = "json"):
    """导出回测结果 (CSV/JSON)"""
    from fastapi.responses import PlainTextResponse
    import json

    result = await asyncio.to_thread(get_backtest_result, backtest_id)
    if not result:
        raise HTTPException(status_code=404, detail="回测结果未找到")

    payload = dict(result)
    if "result_json" in payload and payload["result_json"]:
        try:
            payload["result"] = json.loads(payload["result_json"])
        except (json.JSONDecodeError, TypeError):
            pass

    if fmt == "csv":
        from csv import writer
        from io import StringIO

        equity = (payload.get("result") or payload).get("equity_curve", [])
        buffer = StringIO()
        rows = writer(buffer, lineterminator="\n")
        rows.writerow(("date", "total_value"))
        for e in equity:
            total_value = e.get("equity", e.get("total_value"))
            if e.get("date") and total_value is not None:
                rows.writerow((e["date"], total_value))
        return PlainTextResponse(
            content=buffer.getvalue(),
            media_type="text/csv",
            headers={"Content-Disposition": f"attachment; filename=backtest_{backtest_id}.csv"},
        )

    # 默认JSON
    return {"success": True, "data": payload}


# ── 信号 ──

@router.get("/signal/latest")
async def get_latest_signals(fund_code: Optional[str] = None,
                              signal_type: Optional[str] = None,
                              fund_codes: Optional[str] = None,
                              limit: int = 200):
    """获取最新信号（默认返回足够多，前端按基金去重保留最佳信号）

    fund_codes: 逗号分隔的基金代码白名单。库里有 362 条信号，其中 148 条是
    000001 的历史测试残留；只按时间倒序截断会被它占满，真实持仓信号进不来。
    传白名单让后端先过滤再截断。
    """
    if fund_codes:
        wanted = {c.strip() for c in fund_codes.split(",") if c.strip()}
        raw = await asyncio.to_thread(
            partial(get_signals, fund_code=fund_code, signal_type=signal_type,
                    limit=max(limit * 30, 2000)))
        signals = [s for s in raw if s.get("fund_code") in wanted][:limit]
    else:
        signals = await asyncio.to_thread(
            partial(get_signals, fund_code=fund_code, signal_type=signal_type,
                    limit=limit))
    return {"success": True, "data": signals}


@router.get("/signal/history")
async def get_signal_history(fund_code: Optional[str] = None,
                              signal_type: Optional[str] = None,
                              page: int = 1, limit: int = 20):
    """信号历史 (分页)"""
    offset = (page - 1) * limit
    signals = await asyncio.to_thread(partial(get_signals, fund_code=fund_code, signal_type=signal_type, limit=limit, offset=offset))
    return {"success": True, "data": signals, "page": page, "limit": limit, "total": len(signals)}


@router.get("/signal/stream")
async def signal_stream():
    """SSE信号推送"""
    from fastapi.responses import StreamingResponse
    async def event_stream():
        try:
            async for signal in signal_output_service.stream_signals():
                yield f"data: {signal}\n\n"
        except Exception as e:
            logger.error(f"SSE 推送异常: {e}")
    return StreamingResponse(event_stream(), media_type="text/event-stream")


# ── 批量信号评估 ──

# 策略 applicable_fund_types 用旧值(stock/hybrid/index)，此处映射到 FundType 新值
_APPLICABLE_TO_NEW = {
    "stock": "equity", "hybrid": "equity", "index": "index",
    "bond": "bond", "qdii": "qdii", "commodity": "commodity",
    "balanced": "balanced",
}


def _fund_type_matches(applicable: list, fund_type: str) -> bool:
    """判断策略适用类型列表是否匹配某基金类型（兼容旧值映射）"""
    if not applicable:
        return True
    for a in applicable:
        if _APPLICABLE_TO_NEW.get(a, a) == fund_type:
            return True
    return False


@router.post("/signal/evaluate-pool")
async def evaluate_pool(req: EvaluatePoolRequest):
    """信号批量评估已废弃（timing 策略已删除，不再批量生成信号）"""
    raise HTTPException(status_code=410, detail="timing 择时策略已废弃，不再支持批量信号评估")


# ── 组合 ──

@router.get("/portfolio/status")
async def portfolio_status():
    """模拟组合状态（扩展版 KPI）— 批量取数，避免逐仓位往返"""
    from ..fund_quant.portfolio.tracker import portfolio_tracker
    status = await asyncio.to_thread(portfolio_tracker.get_status)

    # 净值批量取回，供 extended_status 计算年化/回撤
    try:
        codes = list(status.get("positions", {}).keys())
        if codes:
            from ..fund_quant.data.storage import get_nav_histories
            all_navs = await asyncio.to_thread(get_nav_histories, codes)
            nav_history: dict[str, list] = {
                c: [r.get("nav", 0) for r in (all_navs.get(c, []) or []) if r.get("nav")]
                for c in codes
            }
            status = await asyncio.to_thread(portfolio_tracker.get_extended_status, nav_history)
        else:
            status = await asyncio.to_thread(portfolio_tracker.get_extended_status, {})
    except Exception:
        pass

    # 获取信号计数 —— 只统计用户基金池内的，否则 000001 等历史测试残留
    # 会让 KPI 显示「↑216 ↓39」而信号列表面板却是空的一类矛盾。
    try:
        from pathlib import Path
        funds_file = Path(__file__).resolve().parents[2] / "data" / "backend" / "funds.json"
        pool: set[str] = set()
        if funds_file.exists():
            import json as _json
            pool = {f.get("fund_code") for f in _json.loads(funds_file.read_text(encoding="utf-8"))}
        signals = await asyncio.to_thread(partial(get_signals, limit=5000))
        if pool:
            signals = [s for s in signals if s.get("fund_code") in pool]
        buy = sum(1 for s in signals if s.get("direction") == "buy")
        sell = sum(1 for s in signals if s.get("direction") == "sell")
        status["signal_count"] = {"buy": buy, "sell": sell, "hold": 0}
    except Exception:
        pass

    return {"success": True, "data": status}


# ── 风险 ──

@router.get("/risk/metrics")
async def risk_metrics(fund_code: Optional[str] = None):
    """风险指标"""
    if fund_code:
        nav_data = await asyncio.to_thread(get_nav_history, fund_code)
        if nav_data and len(nav_data) > 5:
            nav_values = [p.get("nav", 0) for p in nav_data if p.get("nav") and p["nav"] > 0]
            if len(nav_values) > 5:
                returns = []
                for i in range(1, len(nav_values)):
                    returns.append((nav_values[i] - nav_values[i-1]) / nav_values[i-1])
                metrics = await asyncio.to_thread(risk_metrics_calculator.calculate, returns)
                return {
                    "success": True,
                    "data": {
                        **metrics.model_dump(),
                        "fund_code": fund_code,
                        "nav_count": len(nav_values),
                        "date_range": f"{nav_data[0]['date']} ~ {nav_data[-1]['date']}",
                    },
                }
    return {"success": True, "data": {}}


# ── 数据质量 ──

@router.get("/data/quality/{fund_code}")
async def data_quality(fund_code: str):
    """获取基金数据质量报告"""
    summary = await asyncio.to_thread(data_quality_checker.get_quality_summary, fund_code)
    return {"success": True, "data": summary}


# ── 数据 ──

@router.get("/nav/{fund_code}")
async def get_quant_nav(fund_code: str):
    """获取基金量化模块的净值历史"""
    nav_data = await asyncio.to_thread(get_nav_history, fund_code)
    if not nav_data:
        raise HTTPException(status_code=404, detail=f"基金 {fund_code} 无净值数据")
    return {"success": True, "data": {"fund_code": fund_code, "nav_history": nav_data}}


@router.post("/data/collect")
async def trigger_collection(req: DataCollectRequest):
    """触发数据采集"""
    today = date.today()
    requested_start = today - timedelta(days=365 * req.years)
    prior = await asyncio.to_thread(get_cash_distributions, req.fund_codes)
    results = []
    for fund_code in req.fund_codes:
        row = {"fund_code": fund_code, "status": "ok", "count": 0}
        if not req.dividends_only:
            try:
                points = await fund_data_collector.fetch_nav_history(
                    fund_code=fund_code, start_date=requested_start.strftime("%Y%m%d"),
                )
                if points:
                    await asyncio.to_thread(save_nav_points, points)
                    row["count"] = len(points)
            except Exception as exc:
                row.update(status="error", message=str(exc))
        try:
            previous = prior.get(fund_code)
            start = min(requested_start.isoformat(), previous["start_date"]) if previous else requested_start.isoformat()
            events = await fund_data_collector.fetch_dividend_history(fund_code, start, today.isoformat())
            await asyncio.to_thread(save_cash_distributions, fund_code, start, today.isoformat(), events)
            row.update(dividend_status="ok", dividend_count=len(events))
        except Exception as exc:
            row.update(dividend_status="error", dividend_message=str(exc))
        results.append(row)
    return {"success": True, "data": results}


@router.get("/data/status")
async def data_status():
    """数据采集状态"""
    from ..fund_quant.data.storage import get_pending_collections
    pending = await asyncio.to_thread(get_pending_collections)
    return {"success": True, "data": {
        "pending_count": len(pending),
        "pending": pending[:50],  # 只返回前50条
    }}


# ═════════════════════════════════════════
# 因子分析
# ═════════════════════════════════════════


@router.get("/factors/list")
async def factor_list(domain: str = "fund"):
    """列出已注册因子"""
    from backend.core.factor import FactorRegistry
    # 之前这里没有 load_all()，Registry 是空的，接口恒返回 []，
    # 量化引擎 Tab 的「已注册因子」显示 0。
    from ..fund_quant.factors import load_all
    load_all()
    metas = FactorRegistry.list(domain=domain)
    return {"success": True, "data": [
        {"name": m.name, "display_name": m.display_name,
         "category": m.category, "domain": m.domain,
         "direction": m.direction, "description": m.description}
        for m in metas
    ]}


@router.get("/factors/audit")
async def factor_audit(domain: str = "fund", years: int = 3):
    """因子全景审计"""
    from datetime import date, timedelta
    from backend.core.factor import FactorRegistry, EvaluationEngine, EvalConfig, FactorAudit

    end = date.today()
    start = end - timedelta(days=years * 365)

    class _AuditFeed:
        def get_forward_returns(self, symbols, from_date, to_date):
            return {}
        def get_factor_input(self, symbols, as_of, lookback):
            return []

    ee = EvaluationEngine(_AuditFeed(), EvalConfig(min_stocks_per_period=1))
    audit = FactorAudit(ee)

    try:
        df = audit.audit_all(domain, [], (start, end))
        return {"success": True, "data": df.to_dict(orient="records")}
    except Exception as e:
        return {"success": True, "data": [], "message": str(e)}


@router.get("/factors/exposure/{fund_code}")
async def fund_factor_exposure(fund_code: str, lookback: int = 365):
    """获取单基金因子暴露度 — 计算各注册因子的当前暴露值"""
    from datetime import date
    import numpy as np
    from backend.core.factor import FactorRegistry
    from ..fund_quant.data.storage import get_nav_history, get_fund_meta

    nav_data = await asyncio.to_thread(get_nav_history, fund_code)
    if not nav_data:
        return {"success": False, "message": f"基金 {fund_code} 净值数据不足"}

    nav_values = [r.get("nav", 0) for r in nav_data if r.get("nav")]
    if len(nav_values) < 20:
        return {"success": False, "message": "净值数据不足20期"}

    nav_arr = np.array(nav_values, dtype=np.float64)
    returns = np.diff(nav_arr) / nav_arr[:-1] if len(nav_arr) >= 2 else np.array([])

    fund_meta = await asyncio.to_thread(get_fund_meta, fund_code)
    fund_name = (fund_meta or {}).get("fund_name", fund_code) if fund_meta else fund_code

    # 取注册因子（必须先 load_all，否则 Registry 为空——这是之前的死代码根源）
    from ..fund_quant.factors import load_all
    from ..fund_quant.factors.nav_feed import feed_from_storage
    from ..fund_quant.factors.normalize import _squash, op_of
    from ..fund_quant.factors import peer
    load_all()

    all_factors = FactorRegistry.list(domain="fund") or FactorRegistry.list(domain="generic")

    feed = feed_from_storage(fund_code)
    if feed is None:
        feed = NavFeed({fund_code: [r.get("nav") for r in nav_data if r.get("nav")]})

    computed: dict[str, float] = {}
    detail: dict[str, str] = {}
    for meta in all_factors:
        try:
            factor_cls = FactorRegistry.get(meta.name)
            raw = factor_cls().compute([fund_code], date.today(),
                                       meta.params.get("lookback", 60), feed)
            v = raw.get(fund_code)
        except Exception as e:
            detail[meta.name] = f"计算失败: {type(e).__name__}"
            continue
        if v is None:
            detail[meta.name] = "数据不足"
            continue
        # 原始值归一化到 0~1 便于前端雷达图；真实值单独返回
        computed[meta.name] = float(np.clip(_squash(v, op_of(meta.name)), 0, 1))
        detail[meta.name] = f"{v:+.6f}"

    # ── 同类百分位：只对真实有分母的因子算，算不出返回 null ──
    ftype = peer.fund_type_of(fund_code)
    tech_names = tuple(n for n in computed if n.startswith("tech_"))
    xs = peer.cross_section(ftype, tech_names, date.today()) if tech_names else {}
    pct_of = {name: peer.percentile(xs[name], fund_code) for name in xs}

    # ── 权重：研究结论（|recent_ic|），淘汰因子 0 权重；退化为等权 ──
    # 量价因子用滚动 IC 权重；基本面因子报告里没有 IC，按 0 处理（不计入总分）。
    raw_w = {}
    for k in computed:
        w = all_factors and next(
            (m.params.get("weight", 0.0) for m in all_factors if m.name == k), 0.0)
        raw_w[k] = float(w or 0.0)
    total_w = sum(raw_w.values())
    weights = ({k: v / total_w for k, v in raw_w.items()} if total_w > 0
               else {k: 1 / len(computed) for k in computed})

    factors_out = {}
    total_score = 0.0
    for k, v in computed.items():
        w = weights.get(k, 0.0)
        factors_out[k] = {
            "value": round(v, 4),
            "weight": round(w, 4),
            # null = 该基金所在同类池不足 MIN_POOL 只，前端不显示这一列
            "rank_pct": pct_of.get(k),
        }
        total_score += v * w
    total_score = round(total_score, 4)

    return {
        "success": True,
        "data": {
            "fund_code": fund_code,
            "fund_name": fund_name,
            "fund_type": ftype,
            "factors": factors_out,
            "total_score": total_score,
            "n_funds_in_category": len(xs.get(tech_names[0], {})) if xs and tech_names else 0,
            "raw_values": detail,   # 归一化前的真实因子值，供调试
        },
    }


@router.get("/factors/history/{fund_code}")
async def fund_factor_history(fund_code: str, months: int = 12):
    """因子暴露历史 —— 每个月末回溯一次，用真实 as_of 截断，不是拿当前值画柱。

    前端的「历史因子暴露变化」折线图用这个接口。
    """
    from datetime import date, timedelta

    from ..fund_quant.data.storage import get_nav_history
    from ..fund_quant.factors import load_all
    from ..fund_quant.factors.nav_feed import feed_from_storage
    from ..fund_quant.factors.normalize import _squash, op_of
    from backend.core.factor import FactorRegistry

    rows = await asyncio.to_thread(get_nav_history, fund_code)
    if not rows or len(rows) < 40:
        return {"success": False, "message": "净值数据不足"}

    feed = feed_from_storage(fund_code)
    if feed is None:
        return {"success": False, "message": "净值数据不足"}

    load_all()
    # 只画存活的量价因子（权重 > 0），淘汰因子画进来是噪声
    metas = [m for m in FactorRegistry.list(domain="fund")
             if m.name.startswith("tech_") and m.params.get("weight", 0) > 0]
    if not metas:
        return {"success": False, "message": "无可用因子"}

    last_date = str(rows[-1].get("date", ""))[:10]
    end = date.fromisoformat(last_date) if last_date else date.today()

    points = []
    for k in range(months - 1, -1, -1):
        as_of = end - timedelta(days=30 * k)
        snap = {}
        for m in metas:
            try:
                raw = FactorRegistry.get(m.name)().compute(
                    [fund_code], as_of, m.params.get("lookback", 60), feed)
            except Exception:
                continue
            v = raw.get(fund_code)
            if v is not None and np.isfinite(v):
                snap[m.name] = round(float(np.clip(_squash(v, op_of(m.name)), 0, 1)), 4)
        if snap:
            points.append({"date": as_of.isoformat(), "factors": snap})

    return {
        "success": True,
        "data": {
            "fund_code": fund_code,
            "series": [{"name": m.name, "display_name": m.display_name,
                        "weight": m.params.get("weight", 0)} for m in metas],
            "points": points,
        },
    }


@router.get("/factors/{name}")
async def factor_detail(name: str):
    """单因子详情"""
    from backend.core.factor import FactorRegistry
    try:
        meta = FactorRegistry.get_meta(name)
        return {"success": True, "data": {
            "name": meta.name, "display_name": meta.display_name,
            "category": meta.category, "domain": meta.domain,
            "description": meta.description, "direction": meta.direction,
            "params": meta.params, "formula": meta.formula,
        }}
    except Exception as e:
        return {"success": False, "message": str(e)}


@router.post("/factors/register")
async def factor_register():
    """注册所有域因子"""
    from backend.core.factor import FactorRegistry
    from backend.fund_quant.adapter import FundDomainAdapter
    from backend.gold.adapter import GoldDomainAdapter

    count_before = FactorRegistry.count()
    FundDomainAdapter().register_factors()
    GoldDomainAdapter().register_factors()
    count_after = FactorRegistry.count()

    return {"success": True, "data": {
        "registered": count_after - count_before,
        "total": count_after,
    }}


# ═══════════════════════════════════════════
# FOF 穿透分析
# ═══════════════════════════════════════════

class FofPenetrateRequest(BaseModel):
    fund_code: str
    nav_limit: int = 200


@router.post("/fof/penetrate")
async def fof_penetrate(req: FofPenetrateRequest):
    """FOF 穿透分析 — 估算底层资产配置

    基于子类先验 + OLS 净值回归，生成穿透后权益/固收仓位。
    """
    from ..fund_quant.analysis.fof_penetration import analyze_fof_penetration_full
    from ..fund_quant.data.storage import get_nav_history, get_fund_meta

    # 获取基金元数据（含 fund_type 原始分类）
    meta = await asyncio.to_thread(get_fund_meta, req.fund_code)
    if not meta:
        raise HTTPException(404, detail=f"基金 {req.fund_code} 未找到")
    fund_type_raw = meta.get("fund_type", "")

    # 获取净值
    nav_data = await asyncio.to_thread(get_nav_history, req.fund_code,
                                        limit=req.nav_limit)
    nav_values = [r["nav"] for r in nav_data if r.get("nav")]

    result = await asyncio.to_thread(
        analyze_fof_penetration_full,
        req.fund_code, fund_type_raw, nav_values,
    )

    # 尝试用定期报告数据增强（Level 5）
    if result.confidence < 0.9:
        try:
            from ..fund_quant.analysis.report_parser import enrich_fof_penetration_with_report
            result = await asyncio.to_thread(
                enrich_fof_penetration_with_report, req.fund_code, result)
        except Exception as e:
            logger.debug(f"FOF {req.fund_code} 报告解析跳过: {e}")

    return {"success": True, "data": {
        "fund_code": result.fund_code,
        "fund_type": result.fund_type,
        "subtype": result.subtype,
        "equity_ratio": result.equity_ratio,
        "bond_ratio": result.bond_ratio,
        "method": result.method,
        "confidence": result.confidence,
        "ols_r_squared": result.ols_r_squared,
        "nav_count": len(nav_values),
        "details": result.details,
    }}


# ── 月度收益 ──

@router.get("/portfolio/monthly-returns")
async def monthly_returns(fund_code: str):
    """获取基金月度收益率矩阵"""
    nav_data = await asyncio.to_thread(get_nav_history, fund_code)
    if not nav_data or len(nav_data) < 30:
        return {"success": True, "data": {"matrix": [], "stats": {}}}

    navs = [(p.get("date", ""), p.get("nav", 0)) for p in nav_data if p.get("nav")]
    if len(navs) < 2:
        return {"success": True, "data": {"matrix": [], "stats": {}}}

    # 日收益复利等于末值除以期初参考净值，直接取两端避免累积舍入误差。
    monthly_navs: dict[tuple[int, int], tuple[float, float]] = {}
    for i in range(1, len(navs)):
        _, prev_nav = navs[i - 1]
        curr_date, curr_nav = navs[i]
        if prev_nav <= 0: continue
        try:
            month = (int(curr_date[:4]), int(curr_date[5:7]))
        except (ValueError, IndexError):
            continue
        opening_nav, _ = monthly_navs.get(month, (prev_nav, curr_nav))
        monthly_navs[month] = opening_nav, curr_nav

    matrix = []
    positive = negative = 0
    pos_sum = neg_sum = 0.0
    max_pos = max_neg = 0.0
    for (y, m), (opening_nav, closing_nav) in sorted(monthly_navs.items()):
        month_return = closing_nav / opening_nav - 1
        matrix.append({"year": y, "month": m, "return": round(month_return * 100, 2)})
        if month_return >= 0:
            positive += 1
            pos_sum += month_return
            max_pos = max(max_pos, month_return)
        else:
            negative += 1
            neg_sum += month_return
            max_neg = min(max_neg, month_return)

    stats = {
        "positive_months": positive,
        "total_months": positive + negative,
        "avg_positive": round(pos_sum / positive * 100, 2) if positive else 0,
        "avg_negative": round(neg_sum / negative * 100, 2) if negative else 0,
        "max_positive": round(max_pos * 100, 2),
        "max_negative": round(max_neg * 100, 2),
    }

    return {"success": True, "data": {"matrix": matrix, "stats": stats}}


# ── 归因分析 ──

@router.get("/attribution/brinson")
async def attribution_brinson(fund_codes: str = Query(...), start: str = "2026-01-01", end: str = "2026-06-30"):
    """缺少真实持仓和基准构成时，不提供无法验证的归因结果。"""
    if not any(code.strip() for code in fund_codes.split(",")):
        raise HTTPException(status_code=400, detail="需要至少一个基金代码")
    return {"success": False, "message": "真实持仓和基准构成数据不足，无法计算归因", "data": None}


# ── 回测后分析 ──

class AnalysisRequest(BaseModel):
    backtest_id: str
    n_simulations: int = 1000

@router.post("/backtest/analysis")
async def backtest_analysis(req: AnalysisRequest):
    """对已完成回测运行过拟合/显著性/Monte Carlo/市场状态检测"""
    result = await asyncio.to_thread(get_backtest_result, req.backtest_id)
    if not result:
        raise HTTPException(status_code=404, detail="回测结果未找到")

    # 解析 equity_curve → daily_returns
    import json
    payload = dict(result)
    if "result_json" in payload and payload["result_json"]:
        try:
            payload["result"] = json.loads(payload["result_json"])
        except (json.JSONDecodeError, TypeError):
            pass

    result_data = payload.get("result") or {}
    equity = result_data.get("equity_curve", [])
    if len(equity) < 3:
        raise HTTPException(status_code=400, detail="净值曲线过短，无法分析")

    values = [e.get("equity", e.get("total_value", 0)) for e in equity]
    daily_rets = [(values[i] - values[i-1]) / values[i-1] for i in range(1, len(values)) if values[i-1] > 0]

    sharpe = result_data.get("sharpe_ratio", 0.0)
    total_return = result_data.get("total_return", 0.0)
    total_trades = result_data.get("total_trades", 0)

    # 区间年数
    dates = [e.get("date", "") for e in equity if e.get("date")]
    years = 1.0
    if len(dates) >= 2:
        try:
            d0 = datetime.strptime(dates[0][:10], "%Y-%m-%d")
            d1 = datetime.strptime(dates[-1][:10], "%Y-%m-%d")
            years = max((d1 - d0).days / 365.25, 0.1)
        except (ValueError, IndexError):
            pass

    from ..fund_quant.backtest.analysis_provider import analysis_provider
    analysis = analysis_provider.analyze(
        daily_returns=daily_rets,
        sharpe=sharpe,
        years=years,
        total_return=total_return,
        total_trades=total_trades,
        n_simulations=req.n_simulations,
    )

    return {"success": True, "data": {"backtest_id": req.backtest_id, "analysis": analysis}}


# ── 参数扫描 ──

class ParamScanRequest(BaseModel):
    strategy_name: str
    fund_codes: List[str]
    start_date: str
    end_date: str
    initial_capital: float = 100000.0
    mode: str = "single_param"           # single_param / grid_search / random_search
    param_name: str = ""
    param_values: List[Any] = []
    param_grid: dict = {}
    param_dist: dict = {}
    fixed_params: dict = {}
    n_iter: int = 50

@router.post("/backtest/param-scan")
async def backtest_param_scan(req: ParamScanRequest):
    """参数敏感性扫描 — 单参数/网格搜索/随机搜索（AuroraCore 统一引擎）"""
    funds = await _load_nav_backtest_funds(req.fund_codes)
    confirmation_delays = _fund_execution_delays(funds)
    from backend.core.strategy import StrategyRegistry
    import backend.fund_quant.adapter as _adapter  # noqa: F401

    try:
        StrategyRegistry.get(req.strategy_name)
    except KeyError:
        raise HTTPException(status_code=404, detail=f"策略 {req.strategy_name} 未注册")

    def _run_with_params(params: dict) -> dict:
        try:
            return _run_aurora_metrics(
                req.strategy_name, req.fund_codes, req.start_date, req.end_date,
                req.initial_capital, params, confirmation_delays,
            )
        except ValueError as error:
            raise HTTPException(status_code=422, detail=str(error)) from error

    from ..fund_quant.backtest.param_scanner import ParameterScanner
    scanner = ParameterScanner(_run_with_params)

    if req.mode == "single_param":
        if not req.param_name or not req.param_values:
            raise HTTPException(status_code=400, detail="single_param 需要 param_name + param_values")
        if len(req.param_values) > 200:
            raise HTTPException(status_code=400, detail="参数扫描最多 200 次")
        scan_result = await asyncio.to_thread(scanner.single_param, req.param_name, req.param_values, req.fixed_params)
    elif req.mode == "grid_search":
        if not req.param_grid:
            raise HTTPException(status_code=400, detail="grid_search 需要 param_grid")
        if any(not isinstance(values, list) or not values for values in req.param_grid.values()):
            raise HTTPException(status_code=400, detail="网格的每个参数都需要非空列表")
        import math
        if math.prod(len(values) for values in req.param_grid.values()) > 200:
            raise HTTPException(status_code=400, detail="参数扫描最多 200 次")
        scan_result = await asyncio.to_thread(scanner.grid_search, req.param_grid, req.fixed_params)
    elif req.mode == "random_search":
        if not req.param_dist:
            raise HTTPException(status_code=400, detail="random_search 需要 param_dist")
        if not 1 <= req.n_iter <= 200:
            raise HTTPException(status_code=400, detail="参数扫描次数应在 1 到 200 之间")
        scan_result = await asyncio.to_thread(scanner.random_search, req.param_dist, n_iter=req.n_iter, fixed_params=req.fixed_params)
    else:
        raise HTTPException(status_code=400, detail=f"未知扫描模式: {req.mode}")

    return {
        "success": True,
        "data": {
            "mode": scan_result.mode,
            "param_names": scan_result.param_names,
            "results": scan_result.results,
            "n_iterations": scan_result.n_iterations,
            "sensitivity_score": scan_result.sensitivity_score,
            "stability_region": scan_result.stability_region,
        },
    }


# ── 向量化回测 ──

class VectorizedBacktestRequest(BaseModel):
    fund_codes: List[str]
    start_date: str
    end_date: str
    initial_capital: float = 100000.0
    strategy_name: str = "etf_rotation_aurora"  # etf_rotation_aurora | all_weather_aurora
    params: dict = {}  # 策略参数（如 all_weather 的 mode）

@router.post("/backtest/run-vectorized")
async def run_vectorized_backtest(req: VectorizedBacktestRequest):
    raise HTTPException(status_code=410, detail="向量化结果无法模拟实际策略和交易成本，请使用统一引擎回测")



@router.post("/backtest/aurora-run")
async def run_aurora_backtest(req: VectorizedBacktestRequest):
    """AuroraCore 统一引擎回测（配置策略用）"""
    funds = await _load_nav_backtest_funds(req.fund_codes, require_managed=True)
    return await asyncio.to_thread(_run_aurora_backtest, req, funds)


async def _load_nav_backtest_funds(codes: list[str], *, require_managed: bool = False) -> list[dict]:
    from ..market_data import determine_market_type
    from .funds import load_funds_from_file

    if not codes or len(set(codes)) != len(codes):
        raise HTTPException(status_code=400, detail="请提供不重复的基金代码")
    managed_funds = {f.get("fund_code"): f for f in await load_funds_from_file()}
    missing = [code for code in codes if code not in managed_funds]
    if require_managed and missing:
        raise HTTPException(status_code=400, detail={
            "message": "策略仅允许使用基金管理中的持仓基金",
            "fund_codes": missing,
        })
    funds = []
    for code in codes:
        fund = {"fund_code": code, **managed_funds.get(code, {})}
        if fund.get("market_type") not in {"on_exchange", "off_exchange"}:
            fund["market_type"] = determine_market_type(
                code, fund.get("fund_name") or "", fund.get("fund_type") or "",
            ).value
        funds.append(fund)
    _require_off_exchange_backtest(funds)
    unknown = [f["fund_code"] for f in funds if f["market_type"] != "off_exchange"]
    if unknown:
        raise HTTPException(status_code=400, detail={
            "message": "请先在基金管理中确认场外基金的交易属性",
            "fund_codes": unknown,
        })
    return funds


def _fund_execution_delays(funds: list[dict]) -> dict[str, dict[str, int]]:
    from ..fund_quant.core.trading import off_exchange_delays

    result = {}
    for fund in funds:
        description = f"{fund.get('fund_name') or ''} {fund.get('fund_type') or ''}".upper()
        mode = fund.get("trade_mode") or ("t2" if "QDII" in description else "t1")
        defaults = off_exchange_delays(mode)
        result[fund["fund_code"]] = {
            key: default if fund.get(key) is None else int(fund[key]) for key, default in defaults.items()
        }
    return result


def _require_off_exchange_backtest(funds: list[dict]) -> None:
    listed = [f["fund_code"] for f in funds if f.get("market_type") == "on_exchange"]
    if listed:
        raise HTTPException(status_code=400, detail={
            "message": "净值回测只支持场外基金。场内 ETF 请使用「研究策略模拟与回测」",
            "fund_codes": listed,
        })


def _run_aurora_backtest(req: VectorizedBacktestRequest, funds):
    from ..fund_quant.data.storage import get_nav_histories
    from ..fund_quant.backtest.buy_and_hold import run_equal_weight_buy_and_hold

    _require_off_exchange_backtest(funds)
    issues = validate_strategy_funds(req.strategy_name, funds)
    if issues:
        raise HTTPException(status_code=400, detail={
            "message": "持仓基金不符合当前策略，请调整持仓或更换策略",
            "issues": issues,
        })
    from backend.core import FundNavPoint
    from ..fund_quant.adapter import FundCostModelAdapter

    # 1. 加载多基金净值
    nav_dict = get_nav_histories(req.fund_codes, req.start_date, req.end_date)

    missing = [code for code in req.fund_codes if not any(row.get("nav") for row in nav_dict.get(code, []))]
    if not req.fund_codes or missing:
        raise HTTPException(status_code=400, detail="缺少所选基金的历史净值，无法回测" +
                            ("：" + "、".join(missing) if missing else ""))

    # 2. 按日期交错构造 FundNavPoint 列表
    from datetime import date
    all_points: list[FundNavPoint] = []
    for code, records in nav_dict.items():
        for r in records:
            if not r.get("nav"):
                continue
            all_points.append(FundNavPoint(
                fund_code=code,
                date=date.fromisoformat(r["date"]),
                nav=r["nav"],
            ))
    all_points.sort(key=lambda p: (p.date, p.fund_code))

    from backend.core.strategy import StrategyRegistry

    confirmation_delays = _fund_execution_delays(funds)
    dividend_history = get_cash_distributions(req.fund_codes)
    try:
        params = validated_strategy_params(StrategyRegistry.get(req.strategy_name), req.params) if req.params else {}
        engine = _build_fund_backtest_engine(
            {"strategy_name": req.strategy_name, "initial_capital": req.initial_capital,
             "params": params, "confirmation_delays": confirmation_delays, "dividend_history": dividend_history},
            all_points,
        )
    except (KeyError, RuntimeError) as exc:
        raise HTTPException(status_code=404, detail=f"策略 {req.strategy_name} 未注册") from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    report = engine.run()
    benchmark = run_equal_weight_buy_and_hold(
        req.fund_codes, all_points, req.initial_capital, confirmation_delays, FundCostModelAdapter(),
        distributions=fund_distribution_events(dividend_history),
    )
    n_date = len({p.date for p in all_points})
    return {
        "success": True,
        "data": {
            **_fund_backtest_metrics(report, n_date),
            "benchmark": _fund_backtest_metrics(benchmark, n_date) if benchmark else None,
            "n_trading_days": n_date,
            "n_trades": report.total_trades,
            "funds": req.fund_codes,
            "strategy": req.strategy_name,
            "warnings": _fund_dividend_warnings(dividend_history, req.fund_codes, all_points) +
                        (["缺少历史时点基金规模、费率和评级资料，相关选基维度使用默认值。"]
                         if req.strategy_name in ("multi_factor_aurora", "index_selection_aurora", "rating_enhanced_aurora") else []) +
                        (["跟踪误差、流动性和溢价稳定性的历史时点数据未提供，评分使用中性值。"]
                         if req.strategy_name == "index_selection_aurora" else []),
        },
    }


def _fund_dividend_warnings(history: dict, codes: list[str], points) -> list[str]:
    warnings = ["基金转换和清盘事件尚未纳入。费用按可用资料估算。"]
    if points:
        start = min(point.date for point in points).isoformat()
        end = max(point.date for point in points).isoformat()
        missing = missing_dividend_coverage(history, codes, start, end)
        if missing:
            warnings.append("现金分红历史覆盖不足：" + "、".join(missing))
    return warnings


def _fund_backtest_metrics(report, n_date: int) -> dict:
    eq = report.equity_curve
    equities = [e.get("equity", 0) for e in eq]

    # 5. 计算指标
    total_return = (equities[-1] / equities[0] - 1) if equities and equities[0] > 0 else 0
    total_days = max(n_date, 1)
    ann_return = (1 + total_return) ** (252 / total_days) - 1 if total_days > 0 else 0
    daily_ret = [(equities[i] - equities[i - 1]) / equities[i - 1]
                 for i in range(1, len(equities)) if equities[i - 1] > 0]
    vol = float(np.std(daily_ret, ddof=1)) * np.sqrt(252) if len(daily_ret) > 1 else 0
    sharpe = ann_return / vol if vol > 0 else 0

    # 最大回撤
    peak = equities[0]
    mdd = 0
    for e in equities:
        if e > peak: peak = e
        dd = (peak - e) / peak if peak > 0 else 0
        mdd = max(mdd, dd)

    return {
        "total_return": round(total_return, 4),
        "annual_return": round(ann_return, 4),
        "sharpe_ratio": round(sharpe, 4),
        "max_drawdown": round(mdd, 4),
        "volatility": round(vol, 4),
    }


# ── 模拟交易 (Paper Trader — 统一引擎) ──

class PaperTradeStartRequest(BaseModel):
    strategy_name: str
    fund_codes: List[str]
    initial_capital: float = 100000.0
    params: dict = Field(default_factory=dict)

class PaperTradeRunRequest(BaseModel):
    paper_trade_id: str
    replay_only: bool = False

from ..fund_quant.paper.paper_engine import fund_paper_engine

@router.post("/paper-trade/start")
async def paper_trade_start(req: PaperTradeStartRequest):
    """启动一个新的模拟交易会话（统一引擎）"""
    from backend.core.strategy import StrategyRegistry

    funds = await _load_nav_backtest_funds(req.fund_codes, require_managed=True)
    issues = validate_strategy_funds(req.strategy_name, funds)
    if issues:
        raise HTTPException(status_code=400, detail={
            "message": "持仓基金不符合当前模拟策略", "issues": issues,
        })
    try:
        strategy_cls = StrategyRegistry.get(req.strategy_name)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=f"策略 {req.strategy_name} 未注册") from exc
    try:
        session = await asyncio.to_thread(
            fund_paper_engine.start, strategy_name=req.strategy_name,
            symbols=req.fund_codes, initial_capital=req.initial_capital,
            params=validated_strategy_params(strategy_cls, req.params),
            confirmation_delays=_fund_execution_delays(funds),
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {
        "success": True,
        "data": {
            "paper_trade_id": session.session_id,
            "strategy_name": session.strategy_name,
            "fund_codes": session.symbols,
            "initial_capital": session.initial_capital,
            "status": session.status,
        },
    }

@router.post("/paper-trade/run")
async def paper_trade_run(req: PaperTradeRunRequest):
    """执行一天的模拟交易（统一引擎）"""
    from ..fund_quant.data.storage import get_nav_history

    session = await asyncio.to_thread(fund_paper_engine.get_status, req.paper_trade_id)
    if session is None:
        raise HTTPException(status_code=404, detail="模拟交易会话未找到")
    if session.status != "running":
        return {"success": True, "data": {"status": session.status, "message": "已停止"}}
    confirmation_delays = session.confirmation_delays
    if confirmation_delays is None:
        confirmation_delays = _fund_execution_delays(await _load_nav_backtest_funds(session.symbols))

    # 获取所有基金净值数据
    cash_history, *histories = await asyncio.gather(
        asyncio.to_thread(get_cash_distributions, session.symbols),
        *(asyncio.to_thread(get_nav_history, code) for code in session.symbols),
    )
    distributions = {code: fund_distribution_events({code: history}) for code, history in cash_history.items()}
    nav_data = {code: rows for code, rows in zip(session.symbols, histories) if rows}

    dates = await asyncio.to_thread(fund_paper_engine._nav_by_day, session.symbols, nav_data)
    start = session.last_run_date or session.created_at[:10]
    today = date.today().isoformat()
    candidates = sorted(day for day in dates if day <= today and
                        (day > start if session.last_run_date else day >= start))
    run_day = candidates[0] if candidates and not req.replay_only else session.last_run_date
    updated = session
    if run_day:
        try:
            updated = await asyncio.to_thread(fund_paper_engine.daily_run, req.paper_trade_id, nav_data,
                                              date.fromisoformat(run_day), confirmation_delays=confirmation_delays,
                                              expected_progress=(session.last_run_date, len(session.nav_corrections)),
                                              cash_distributions=distributions)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
    message = "未产生新记录，请确认当天净值、交易日及策略"
    if updated and len(updated.nav_corrections) > len(session.nav_corrections):
        message = "净值或分红数据已更正并重算，原账本已保留"
    elif updated and updated.last_run_date != session.last_run_date:
        message = ("已有委托已处理，等待其余基金净值生成信号"
                   if updated.equity_curve[-1].get("missing_nav") else "已运行")
    return {
        "success": True,
        "data": {
            "paper_trade_id": req.paper_trade_id,
            "status": updated.status if updated else "unknown",
            "equity_count": len(updated.equity_curve) if updated else 0,
            "message": message,
        },
    }

@router.post("/paper-trade/stop")
async def paper_trade_stop(req: PaperTradeRunRequest):
    """停止模拟交易会话"""
    state = await asyncio.to_thread(fund_paper_engine.stop, req.paper_trade_id)
    if state is None:
        raise HTTPException(status_code=404, detail="模拟交易会话未找到")
    return {"success": True, "data": {"paper_trade_id": req.paper_trade_id, "status": "stopped"}}

@router.get("/paper-trade/list")
async def paper_trade_list():
    """列出所有模拟交易会话"""
    summaries = fund_paper_engine.list_sessions()
    return {"success": True, "data": summaries}

@router.get("/paper-trade/status/{paper_trade_id}")
async def paper_trade_status(paper_trade_id: str):
    """获取模拟交易会话状态"""
    session = await asyncio.to_thread(fund_paper_engine.get_status, paper_trade_id)
    if session is None:
        raise HTTPException(status_code=404, detail="模拟交易会话未找到")
    distribution_history = await asyncio.to_thread(get_cash_distributions, session.symbols)
    return {"success": True, "data": {
        "paper_trade_id": session.session_id,
        "strategy_name": session.strategy_name,
        "fund_codes": session.symbols,
        "initial_capital": session.initial_capital,
        "dividend_log": session.dividend_log,
        "pending_dividends": sum(session.execution_state.get("unpaid_dividends", {}).values()),
        "missing_dividend_coverage": missing_dividend_coverage(
            distribution_history, session.symbols, session.created_at[:10], session.last_run_date or date.today().isoformat(),
        ),
        "cash": session.cash if session.cash_available is None else session.cash_available,
        "pending_redemptions": sum(session.execution_state.get("redemption_receivables", {}).values()),
        "positions": {k: v.get("shares", 0) for k, v in session.positions.items()},
        "pending_orders": session.pending_orders,
        "last_decisions": session.last_decisions,
        "trade_log": session.trade_log,
        "equity_curve": session.equity_curve,
        "status": session.status,
        "last_run_date": session.last_run_date,
        "created_at": session.created_at,
        "params": session.params,
        "nav_audit_from": session.nav_audit_from(),
        "nav_corrections": [{key: entry[key] for key in ("recorded_at", "affected_from", "changes")}
                            for entry in session.nav_corrections],
    }}
