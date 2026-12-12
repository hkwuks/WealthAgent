"""基金交易属性与策略适用性校验。"""

from copy import deepcopy
from math import isfinite
from typing import Any

from backend.core.strategy import Strategy

from backend.models import MarketType

def _finite_number(value) -> bool:
    if type(value) not in (int, float):
        return False
    try:
        return isfinite(value)
    except OverflowError:
        return False


def validated_strategy_params(strategy: type[Strategy], overrides: dict) -> dict:
    params = deepcopy(strategy.default_params)
    choices = getattr(strategy, "param_choices", {})
    for name, value in overrides.items():
        if name not in params:
            raise ValueError(f"未知策略参数：{name}")
        default = params[name]
        if type(default) is float:
            valid = _finite_number(value)
        elif default == "auto" and name in {"bond_vol_multiplier", "shrinkage"}:
            valid = isinstance(value, str) or _finite_number(value)
        else:
            valid = type(value) is type(default)
        if not valid or (name in choices and value not in choices[name]):
            raise ValueError(f"策略参数格式无效：{name}")
        if name == "asset_template" and any(
            not isinstance(entry, dict) or not isinstance(entry.get("asset_class", "equity"), str)
            or not _finite_number(entry.get("fixed_weight", 0)) or entry.get("fixed_weight", 0) < 0
            for entry in value.values()
        ):
            raise ValueError("资产模板需要有效的资产类别和非负权重")
        if name == "views" and any(
            not isinstance(view, dict)
            or not all(isinstance(view.get(key, ""), str) for key in ("fund_long", "fund_short", "long", "short"))
            or not _finite_number(view.get("excess_return", view.get("excess", 0)))
            for view in value
        ):
            raise ValueError("观点需要有效的基金代码和有限的预期超额收益")
        if type(value) in (int, float):
            bounds = strategy.param_ranges.get(name, {})
            if (not _finite_number(value) or value < bounds.get("min", float("-inf"))
                    or value > bounds.get("max", float("inf"))):
                raise ValueError(f"策略参数超出范围：{name}")
            if (name.endswith(("_days", "_years")) or name == "top_n") and value <= 0:
                raise ValueError(f"策略参数必须大于零：{name}")
            if name == "rebalance_threshold" and not 0 <= value <= 1:
                raise ValueError(f"策略参数超出范围：{name}")
        params[name] = deepcopy(value)
    return params


SUPPORTED_MARKET_TYPES = {"on_exchange", "off_exchange"}
SUPPORTED_TRADE_MODES = {"t0", "t1", "t2"}

# 产品类别及交易所回转规则已核验；未列出的 ETF 不能仅凭行情推断交易时序。
GOLD_T0_ETFS = frozenset({"518880", "518800", "159934", "159937", "518850", "518860"})

# 规则故意保守：交易属性未知时不让回测产生看似精确的错误结果。
STRATEGY_RULES: dict[str, dict[str, set[str]]] = {
    "etf_rotation_aurora": {
        "market_types": {"on_exchange"},
        "trade_modes": {"t0", "t1"},
    },
    "all_weather_aurora": {
        "market_types": SUPPORTED_MARKET_TYPES,
        "trade_modes": SUPPORTED_TRADE_MODES,
    },
}
DEFAULT_RULE = {
    "market_types": SUPPORTED_MARKET_TYPES,
    "trade_modes": SUPPORTED_TRADE_MODES,
}


def off_exchange_delays(trade_mode: str) -> dict[str, int]:
    slow_confirmation = trade_mode == "t2"
    return {
        "subscription_confirm_days": 2 if slow_confirmation else 1,
        "redemption_confirm_days": 2 if slow_confirmation else 1,
        "cash_arrival_days": 7 if slow_confirmation else 3,
    }


def infer_trading_profile(fund_code: str, fund_name: str = "", fund_type: str = "",
                          etf_quote: dict[str, Any] | None = None,
                          purchase_channel: str | None = None) -> dict[str, Any]:
    """用现有东方财富基金/F10/ETF行情接口交叉确认交易属性。"""
    description = f"{fund_name}{fund_type}"
    is_feeder = "联接" in description
    is_etf = not is_feeder and (bool(etf_quote) or "ETF" in description.upper())
    market_type = "off_exchange" if is_feeder else "on_exchange" if is_etf else MarketType.UNKNOWN.value
    if not is_etf and not is_feeder:
        from backend.market_data import determine_market_type
        market_type = determine_market_type(fund_code, fund_name, fund_type).value

    if market_type == "on_exchange":
        verified_gold = fund_code in GOLD_T0_ETFS
        return {
            "market_type": market_type, "trade_mode": "t0" if verified_gold else None,
            "subscription_confirm_days": 0, "redemption_confirm_days": 0,
            "cash_arrival_days": 0,
            "trading_profile_source": "已核验黄金ETF及交易所回转规则" if verified_gold else "场内行情，交易时序待核验",
            "trading_profile_confidence": 0.95 if verified_gold else 0.0,
            "purchase_channel": purchase_channel,
            "trading_profile_needs_confirmation": not verified_gold,
        }
    if market_type == "off_exchange":
        trade_mode = "t2" if "QDII" in description.upper() else "t1"
        return {
            "market_type": market_type, "trade_mode": trade_mode,
            **off_exchange_delays(trade_mode),
            "trading_profile_source": "东方财富基金资料/F10",
            "trading_profile_confidence": 0.7,
            "trading_profile_needs_confirmation": True,
        }
    return {
        "market_type": "unknown", "trade_mode": None,
        "subscription_confirm_days": None, "redemption_confirm_days": None,
        "cash_arrival_days": None,
        "trading_profile_source": "未识别",
        "trading_profile_confidence": 0.0,
        "trading_profile_needs_confirmation": True,
    }


def validate_strategy_funds(strategy_name: str, funds: list[dict[str, Any]]) -> list[dict[str, str]]:
    """返回所有不适用基金及明确调整原因；空列表表示可运行。"""
    rule = STRATEGY_RULES.get(strategy_name, DEFAULT_RULE)
    issues: list[dict[str, str]] = []
    for fund in funds:
        code = str(fund.get("fund_code", ""))
        market_type = fund.get("market_type", "unknown")
        trade_mode = fund.get("trade_mode")
        if fund.get("trading_profile_needs_confirmation", False):
            issues.append({"fund_code": code, "reason": "交易属性来源不足，请在基金管理中确认场内/场外与T+0/T+1/T+2"})
            continue
        if market_type not in SUPPORTED_MARKET_TYPES:
            issues.append({"fund_code": code, "reason": "市场类型未知，请在基金管理中补充场内/场外"})
            continue
        if trade_mode not in SUPPORTED_TRADE_MODES:
            issues.append({"fund_code": code, "reason": "交易时序未知，请在基金管理中补充T+0/T+1/T+2"})
            continue
        if market_type not in rule["market_types"]:
            issues.append({"fund_code": code, "reason": f"策略不支持{market_type}基金，请调整持仓或更换策略"})
        elif trade_mode not in rule["trade_modes"]:
            issues.append({"fund_code": code, "reason": f"策略不支持{trade_mode}交易时序，请调整持仓或更换策略"})
    return issues


def demo() -> None:
    assert validate_strategy_funds("etf_rotation_aurora", [
        {"fund_code": "000001", "market_type": "off_exchange", "trade_mode": "t1"},
    ])
    assert not validate_strategy_funds("etf_rotation_aurora", [
        {"fund_code": "510300", "market_type": "on_exchange", "trade_mode": "t1"},
    ])


if __name__ == "__main__":
    demo()
    print("[trading] ✅ 基金交易属性校验通过")
