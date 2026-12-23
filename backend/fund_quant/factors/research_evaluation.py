"""Chronological factor discovery and common-account holdout evaluation."""
from __future__ import annotations

from itertools import combinations
import math
from statistics import mean, median

import numpy as np
import pandas as pd

from backend.core.factor.evaluation import EvaluationEngine
from backend.core.factor.expression import ExpressionFactor
from backend.core.factor.exceptions import FactorNotFound
from backend.core.factor.registry import FactorRegistry
from . import load_all
from .research_data import DEFAULT_SYMBOLS, asset_type, validate_symbols
from ..backtest.factor_execution import metrics, new_account, step


def settings(raw, *, max_symbols=12):
    symbols = list(validate_symbols(raw.get("symbols", DEFAULT_SYMBOLS), max_symbols=max_symbols))
    result = {"symbols": symbols}
    for key, default, lo, hi in (
        ("horizon", 5, 1, 60), ("top", 1, 1, len(symbols)),
        ("initial", 50000, 1000, 1e7), ("commission", .0003, 0, .02),
        ("minimum_fee", 5, 0, 100), ("slippage", .0001, 0, .05),
    ):
        value = raw.get(key, default)
        kinds = (int,) if key in ("horizon", "top") else (int, float)
        if type(value) not in kinds or not lo <= value <= hi:
            raise ValueError(f"{key} 必须在 {lo}–{hi} 之间")
        result[key] = value
    for key in ("start", "end"):
        text = raw.get(key)
        if text is not None:
            try:
                stamp = pd.Timestamp(text)
                if not isinstance(text, str) or stamp.date().isoformat() != text:
                    raise ValueError
            except (TypeError, ValueError):
                raise ValueError(f"{key} 必须为 YYYY-MM-DD") from None
        result[key] = text
    if result["start"] and result["end"] and result["start"] >= result["end"]:
        raise ValueError("开始日期必须早于结束日期")
    validation = raw.get("validation", False)
    if type(validation) is not bool:
        raise ValueError("年度验证选项必须为布尔值")
    if validation:
        benchmark = raw.get("benchmark_symbol", "510300")
        try:
            if not isinstance(benchmark, str) or asset_type(benchmark) != "etf":
                raise ValueError
        except ValueError:
            raise ValueError("买入持有基准必须是有效的场内 ETF 代码") from None
        result.update(validation=True, benchmark_symbol=benchmark)
    return result


def definition(raw):
    label = raw.get("label", "")
    formula = raw.get("formula", "")
    if not isinstance(label, str) or not label.strip() or len(label) > 80:
        raise ValueError("因子名称必须在 1–80 字符之间")
    if not isinstance(formula, str):
        raise ValueError("因子公式必须为文本")
    direction = raw.get("direction", 1)
    mode = raw.get("mode", "rank")
    threshold = raw.get("threshold", 0)
    if mode not in ("rank", "event"):
        raise ValueError("信号类型应为排序或事件")
    if type(direction) is not int or direction not in (-1, 1):
        raise ValueError("方向必须为 1 或 -1")
    if type(threshold) not in (int, float) or not -1e9 <= threshold <= 1e9:
        raise ValueError("触发阈值无效")
    family = raw.get("family", "custom")
    if not isinstance(family, str) or len(family) > 24:
        raise ValueError("因子家族无效")
    item = dict(label=label.strip(), formula=formula.strip(), mode=mode, direction=direction,
                threshold=threshold, family=family)
    factor_for(item)
    return item


def factor_for(item):
    formula = item["formula"]
    if formula.startswith("registered:"):
        load_all()
        try:
            return FactorRegistry.get(formula.removeprefix("registered:"))()
        except FactorNotFound as error:
            raise ValueError("找不到已注册的因子") from error
    return ExpressionFactor(item.get("id", "candidate"), item["label"], formula, item["direction"])


def signal_weights(values, item, top):
    ranked = [(symbol, value * item["direction"]) for symbol, value in values.items()
              if math.isfinite(value)]
    if item["mode"] == "event":
        ranked = [(symbol, score) for symbol, score in ranked if score >= item["threshold"]]
    selected = sorted(ranked, key=lambda pair: (-pair[1], pair[0]))[:top]
    return {symbol: 1 / len(selected) for symbol, _ in selected}


class PreparedFactor:
    def __init__(self, item, market, as_of=None):
        self.item, self.market, self.factor = item, market, factor_for(item)
        self.values, self.missing = None, []
        self.point_in_time = False
        if isinstance(self.factor, ExpressionFactor):
            expression = self.factor.expression
            frames = {s: market.factor_frame(s, as_of or market.calendar[-1]) for s in market.symbols}
            self.missing = sorted(field for field in expression.fields
                                  if all(field not in f or not f[field].notna().any() for f in frames.values()))
            self.point_in_time = any(((frame["split"] != 1) | (frame["dividend"] != 0)).any()
                                     for frame in frames.values())
            if not self.point_in_time:
                self.values = {s: expression.series(frame).dropna().to_dict() for s, frame in frames.items()}

    def get(self, day):
        if self.point_in_time:
            values = {}
            for symbol in self.market.symbols:
                frame = self.market.factor_frame(symbol, day)
                if not frame.empty and frame.index[-1] == day:
                    values[symbol] = self.factor.expression.series(frame).iloc[-1]
        elif self.values is not None:
            values = {s: self.values[s][day] for s in self.market.symbols if day in self.values[s]}
        else:
            lookback = self.factor.meta.params.get("lookback", self.factor.meta.min_history_days)
            values = self.factor.compute(list(self.market.symbols), day.date(), int(lookback), self.market)
        return {s: float(value) for s, value in values.items()
                if self.market.bars[s].get(day, {}).get("volume", 0) > 0 and math.isfinite(value)}


def windows(market, config):
    calendar = market.calendar
    end = pd.Timestamp(config["end"]) if config["end"] else calendar[-1]
    default_years = 5 if config.get("validation") else 3
    start = pd.Timestamp(config["start"]) if config["start"] else end - pd.DateOffset(years=default_years)
    days = [day for day in calendar if start <= day <= end]
    gap = config["horizon"] + 1
    cutoff = int(len(days) * .7)
    if config.get("validation"):
        midpoint = len(days) // 2
        minimum = max(60, gap + 3)
        year_boundaries = [i for i in range(minimum + gap, len(days) - minimum + 1)
                           if days[i - 1].year != days[i].year]
        cutoff = min(year_boundaries, key=lambda i: (abs(i - midpoint), i), default=midpoint)
    early, late = days[:max(0, cutoff - gap)], days[cutoff:]
    if min(len(early), len(late)) < gap + 3:
        raise ValueError(f"有效研究期只有 {len(days)} 个交易日，无法分出训练和留出区间")
    return early, late


def block_pvalue(values):
    """Exploratory two-sided test, with four consecutive observations per block."""
    if len(values) < 12:
        return None
    samples = np.asarray(values, dtype=float)
    average = samples.mean()
    centered = samples - average
    starts = np.random.default_rng(20261201).integers(len(samples), size=(399, math.ceil(len(samples) / 4)))
    indices = ((starts[:, :, None] + np.arange(4)) % len(samples)).reshape(399, -1)[:, :len(samples)]
    null_means = centered[indices].mean(axis=1)
    return float((1 + np.sum(np.abs(null_means) >= abs(average))) / 400)


def run_window(market, config, days, prepared=None, *, buy_hold_symbol=None):
    account = new_account(config["initial"])
    horizon = config["horizon"]
    equal = {s: 1 / len(market.symbols) for s in market.symbols}
    selections = observations = 0
    ic, event_spreads, event_returns, controls = [], [], [], []
    for i, day in enumerate(days):
        weights = None
        if buy_hold_symbol is not None:
            if i == 0:
                weights = {buy_hold_symbol: 1.0}
        elif i % horizon == 0 and i + horizon + 1 < len(days):
            if prepared is None:
                weights = equal
            else:
                values = prepared.get(day)
                observations += len(values)
                # With insufficient data, leave current positions in place on this observation.
                if values:
                    weights = signal_weights(values, prepared.item, config["top"])
                    selections += int(bool(weights))
                    entry, exit_day = days[i + 1], days[i + horizon + 1]
                    forward = {s: value for s in values
                               if (value := market.open_return(s, entry, exit_day)) is not None}
                    directed = {s: values[s] * prepared.item["direction"] for s in forward}
                    if len(set(directed.values())) > 1 and len(set(forward.values())) > 1:
                        snapshot = EvaluationEngine._calc_ic(directed, forward)
                        if snapshot.n:
                            ic.append(snapshot.rank_ic)
                    selected = [forward[s] for s in weights if s in forward]
                    other = [value for s, value in forward.items() if s not in weights]
                    if selected:
                        event_returns.append(mean(selected))
                    if other:
                        controls.append(mean(other))
                    if selected and other:
                        event_spreads.append(mean(selected) - mean(other))
        step(account, market, day, config, weights)
    out = metrics(account)
    spread = mean(event_spreads) if event_spreads else None
    if spread is None and len(market.symbols) == 1 and event_returns and controls:
        spread = mean(event_returns) - mean(controls)
    out.update(start=days[0].date().isoformat(), end=days[-1].date().isoformat(),
               days=len(days), observations=observations, signals=selections,
               rank_ic=mean(ic) if ic else None, ic_periods=len(ic),
               rank_ic_p=block_pvalue(ic),
               event_spread=spread,
               event_p=block_pvalue(event_spreads),
               event_mean=mean(event_returns) if event_returns else None,
               event_median=median(event_returns) if event_returns else None,
               event_win_rate=sum(v > 0 for v in event_returns) / len(event_returns) if event_returns else None,
               event_samples=len(event_returns), control_samples=len(controls),
               event_periods=len(event_spreads))
    return out


def relative(result, benchmark):
    result["benchmark_equity"] = benchmark["equity"]
    result["benchmark_drawdown"] = benchmark["max_drawdown"]
    result["excess_cash"] = round(result["equity"] - benchmark["equity"], 2)
    return result


def brief(result):
    return {k: v for k, v in result.items() if k not in ("curve", "fills", "blocked")}


FAMILIES = ("volume", "momentum", "reversion", "trend", "volatility", "relative", "event", "value", "blend")


def templates(families):
    candidates = []

    def add(label, formula, family, mode="rank", threshold=0, direction=1):
        if family in families:
            candidates.append(dict(label=label, formula=formula, family=family,
                                   mode=mode, threshold=threshold, direction=direction))

    ratio = "volume / mean(lag(volume, 1), 20)"
    for n in (2, 3, 5):
        add(f"{n} 倍放量", ratio, "volume", "event", n)
        add(f"{n} 倍上涨放量", f"where(roc(close, 1) > 0, {ratio}, 0)", "volume", "event", n)
        add(f"{n} 倍下跌放量", f"where(roc(close, 1) < 0, {ratio}, 0)", "volume", "event", n)
    for n in (5, 20, 60, 126):
        add(f"{n} 日动量", f"roc(close, {n})", "momentum")
        add(f"{n} 日反转", f"-roc(close, {n})", "reversion")
        add(f"{n} 日均线偏离", f"close / mean(close, {n}) - 1", "trend")
        add(f"{n} 日低波", f"-std(roc(close, 1), {n})", "volatility")
        add(f"{n} 日相对强弱", f"roc(close, {n}) - roc(benchmark_close, {n})", "relative")
    add("RSI 超卖", "rsi(close, 14)", "reversion", "event", -30, -1)
    add("标准化均值偏离", "(mean(close, 20) - close) / std(close, 20)", "reversion", "event", 2)
    add("MACD", "ema(close, 12) - ema(close, 26) - ema(ema(close, 12) - ema(close, 26), 9)", "trend")
    add("盘中触及涨停后回落", "where(high >= limit_up, close < limit_up, 0)", "event", "event", 1)
    add("跌停后价格恢复", "where(low <= limit_down, close > limit_down, 0)", "event", "event", 1)
    add("业绩超预告", "earnings_surprise", "event", "event", .01)
    add("低市净率", "-pb", "value")
    add("现金股息率", "dividend_yield", "value")
    leaves = ("roc(close, 20)", "-roc(close, 5)", "-std(roc(close, 1), 20)",
              "roc(close, 20) - roc(benchmark_close, 20)")
    for i, (left, right) in enumerate(combinations(leaves, 2), 1):
        add(f"价量组合 {i}", f"({left}) + ({right})", "blend")
    return candidates
