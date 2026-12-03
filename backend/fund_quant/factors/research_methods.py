"""Product entry points for reproducible research on verified public inputs."""
from __future__ import annotations

from collections import Counter
from decimal import Decimal
import json
from statistics import mean

from .research_data import PROJECT


DAILY = {
    "technical": ("技术指标与反转", ["trend", "momentum", "reversion", "volatility"]),
    "volume_events": ("放量、涨跌停与持有期", ["volume", "event"]),
    "cross_section": ("同业相对强弱、价值及多因子", ["relative", "value", "blend"]),
}
ARCHIVES = {
    "share_classes": ("场外 A/C 与联接费率", ("offvenue_feeder_inputs_20261202.json",)),
    "active_funds": ("主动量化与可买基准", ("active_quant_20261202/inputs.json",)),
    "style_attribution": ("银行、红利及低波风格归因",
                          ("active_quant_20261202/inputs.json", "dividend_bank_inputs_20261202.json")),
    "disclosure": ("业绩披露与同行事件",
                   ("ashare_peer_inputs_20261202/peer_quotes.csv.gz", "earnings_inputs_20261202/forecasts.json",
                    "ashare_peer_inputs_20261202/peer_calendar.csv", "ashare_peer_inputs_20261202/peer_security.csv",
                    "ashare_peer_inputs_20261202/peer_selection.csv")),
    "premium": ("ETF 溢价与净值时差", tuple(f"qdii_premium_inputs_20261202/{name}.csv"
                                            for name in ("market", "nav", "ndx", "fx", "warnings"))),
    "qdii_switch": ("纳指 ETF 新资金换入与全额切换",
                    ("qdii_pair_20261202/market.csv", "qdii_pair_20261202/nav.csv",
                     *(f"qdii_premium_inputs_20261202/{name}.csv" for name in ("market", "nav", "ndx", "fx")))),
    "cash_flow_styles": ("自由现金流 ETF 与五种风格基准", ("fcf_expanded_20261202/inputs.json",)),
    "minutes": ("开盘、尾盘、午后与回封路径",
                ("timing_inputs_20261202/minute-features.json", "ashare_peer_inputs_20261202/peer_quotes.csv.gz",
                 "ashare_peer_inputs_20261202/peer_calendar.csv", "ashare_peer_inputs_20261202/peer_security.csv",
                 "ashare_peer_inputs_20261202/peer_selection.csv")),
    "orderflow": ("盘口深度、主动成交和价差", ("orderflow_replay_20261202/panel.json",)),
}
GAPS = {
    "passive_queue": ("被动挂单成交", ["交易所频道序号", "双侧原委托编号", "可核对的价位排队数量"]),
    "two_leg_basis": ("期现两腿成交", ["两腿同刻可交易买卖价量", "合约乘数与费率", "资金及成交条件"]),
    "consensus_surprise": ("相对市场一致预期的业绩意外", ["带历史发布日期的分析师一致预期"]),
    "survivorship": ("全市场 ETF 无存续偏差复验", ["历年带退市与更名记录的 ETF 名册", "完整历史涨跌停价"]),
}


class ResearchMethods:
    def __init__(self, directory=None):
        self.directory = directory or PROJECT / "data" / "factor_research"

    def catalog(self):
        items = [dict(id=key, label=label, mode="daily", missing=[]) for key, (label, _) in DAILY.items()]
        for key, (label, files) in ARCHIVES.items():
            missing = [name for name in files if not (self.directory / name).is_file()]
            items.append(dict(id=key, label=label, mode="archive", missing=missing,
                              input="已核验的公开研究样本"))
        items.extend(dict(id=key, label=label, mode="requires_data", missing=missing)
                     for key, (label, missing) in GAPS.items())
        return items

    def _read(self, name):
        return json.loads((self.directory / name).read_text(encoding="utf-8"))

    def run(self, key, raw, service):
        item = next((row for row in self.catalog() if row["id"] == key), None)
        if item is None:
            raise ValueError("研究方法不存在")
        if item["missing"]:
            raise ValueError("缺少研究输入：" + "、".join(item["missing"]))
        if key in DAILY:
            report = service.discover({**raw, "families": DAILY[key][1], "validation": True})
            return item, dict(analysis="日线信号及费后回测", **report)
        files = ARCHIVES[key][1]
        if key in ("share_classes", "active_funds"):
            data = self._funds(key, files[0], raw)
        elif key == "style_attribution":
            from backend.fund_quant.factors.studies.active_quant_attribution import run

            data = dict(analysis="净值总回报回归", models=run(*(self._read(name) for name in files)))
        elif key == "disclosure":
            from backend.fund_quant.factors.studies.ashare_peer_factors import load_market
            from backend.fund_quant.factors.studies.earnings_event_study import analyse

            panel, _, coverage = load_market((self.directory / files[0]).parent)
            notices = [row for row in self._read(files[1]) if {"symbol", "date", "side", "period"} <= row.keys()]
            if not notices:
                raise ValueError("缺少带日期、证券、方向和财务期间的已规范化公告")
            result = analyse(panel, notices)
            data = dict(analysis="事件窗口、行业配对与费后回放", samples=len(result["events"]),
                        coverage=coverage, **result)
        elif key == "premium":
            from backend.fund_quant.factors.studies.qdii_premium import analyse, dated_premium, from_csv, series

            folder = (self.directory / files[0]).parent
            trades = {row["date"]: {"close": Decimal(row["close"])} for row in from_csv(folder / "market.csv")}
            nav, index, fx = (series(folder, name) for name in ("nav", "ndx", "fx"))
            estimates = dated_premium(trades, nav, index, fx)
            delay = dated_premium(trades, nav, index, fx, wait=3)
            common = sorted(estimates.keys() & delay.keys())
            financial = analyse(folder)
            data = dict(analysis="时点可得溢价与费后定投", samples=len(common), periods=financial["periods"],
                        mean_absolute_timing_gap=mean(abs(estimates[d]["premium"] - delay[d]["premium"])
                                                      for d in common) if common else None,
                        signals=[{**estimates[d], "extra_delay_premium": delay[d]["premium"]} for d in common])
        elif key == "qdii_switch":
            from backend.fund_quant.factors.studies.qdii_pair_switch import analyse

            data = dict(analysis="两只纳指 ETF 费后定投与换仓", result=analyse(
                (self.directory / files[2]).parent, (self.directory / files[0]).parent))
        elif key == "cash_flow_styles":
            data = self._cash_flow(files[0], raw)
        elif key == "minutes":
            from backend.fund_quant.factors.studies.ashare_peer_factors import load_market
            from backend.fund_quant.factors.studies.minute_timing import analyse

            rows = self._read(files[0])
            panel, _, _ = load_market((self.directory / files[1]).parent)
            allowed_days, allowed_symbols = set(panel["days"]), set(panel["codes"])
            eligible = [row for row in rows if row["day"] in allowed_days and row["symbol"] in allowed_symbols]
            financial = analyse(eligible, panel)
            data = dict(analysis="已核分钟成交路径", samples=len(rows),
                        fee_after_replay=financial["periods"], replay_samples=len(eligible),
                        path_counts=dict(Counter(row["path"] for row in rows)),
                        symbols=sorted({row["symbol"] for row in rows}),
                        first=min(row["day"] for row in rows), last=max(row["day"] for row in rows),
                        mean_moves={field: mean(row[field] for row in rows if row[field] is not None)
                                    for field in ("opening_move", "late_move", "pm_move")
                                    if any(row[field] is not None for row in rows)})
        else:
            from backend.fund_quant.factors.studies.orderflow_factors import analyse

            panel = self._read(files[0])
            days = [day for day, following in panel["pairs"]
                    if day in panel["panel"] and following in panel["panel"]]
            training = [day for day in days if day.startswith("2026-04")]
            evaluation = [day for day in days if day.startswith("2026-07")]
            if not training or not evaluation:
                raise ValueError("盘口档案需同时覆盖开发期与留出期")
            # The frozen archive stores audited adjacent pairs and the trading dates for each month.
            calendar = sorted(panel["panel"])
            data = dict(analysis="盘口主动成交配对与费后回放", samples=len(evaluation),
                        results=analyse(panel, calendar))
        data["input_files"] = list(files)
        return item, data

    def _funds(self, key, file, raw):
        from backend.fund_quant.factors.studies.dividend_bank import asset
        from backend.fund_quant.factors.studies.offvenue_feeders import parsed_fund, simulate
        from ..backtest.portfolio_research import PortfolioPreset, run_portfolio, summary
        from .research_evaluation import settings

        data = self._read(file)
        etfs = data["etfs"]
        if "calendar" in data:
            calendar = data["calendar"]
            arms = {code: {code: "1"} for code in data["funds"]}
            benchmark_by_arm = {code: "510300" if code == "003147" else "510500" for code in arms}
        else:
            from backend.fund_quant.factors.studies.offvenue_feeders import LAST, PAIRS

            calendar = [day for day in sorted(asset(etfs["510300"])[0]) if "2022-02-25" <= day <= LAST]
            calendar += data["settlement_after_end"]
            arms = {code: {code: "1"} for code in data["funds"]}
            benchmark_by_arm = {code: etf for a, c, etf in PAIRS.values() for code in (a, c)}
        config = settings({**raw, "symbols": list(etfs)})
        navs = [fund["nav"] for fund in data["funds"].values()]
        eligible = [day for day in calendar if all(day in nav for nav in navs)]
        if len(eligible) < 6:
            raise ValueError("场外净值共同日期不足")
        last = calendar[min(calendar.index(eligible[-1]), len(calendar) - 8)]
        lo = config["start"] or eligible[2]
        hi = config["end"] or last
        days = [day for day in eligible[2:] if lo <= day <= min(hi, last)]
        if len(days) < 2 or any(day not in eligible for day in calendar[calendar.index(days[0]) - 2:
                                                                        calendar.index(days[-1]) + 1]):
            raise ValueError("场外净值或申赎预热日期不完整")
        warmup = calendar[calendar.index(days[0]) - 2:calendar.index(days[-1]) + 1]
        funds = {code: parsed_fund(fund, warmup) for code, fund in data["funds"].items()}
        bets = {}
        for code in sorted(set(benchmark_by_arm.values())):
            market = self._archive_market({code: etfs[code]})
            window = [day for day in market.calendar if days[0] <= day.date().isoformat() <= days[-1]]
            bets[code] = summary(run_portfolio(market, config, PortfolioPreset(code, {code: 1}, "once"), window))
        results = {}
        for code, weights in arms.items():
            base = bets[benchmark_by_arm[code]]
            trials = {label: simulate(funds, calendar, weights, days[0], days[-1],
                                      discount=discount, lag=lag, frequency="hold", capital=config["initial"])
                      for label, discount, lag in (("base", Decimal(".10"), 2), ("pressure", Decimal("1"), 7))}
            results[code] = dict(benchmark=benchmark_by_arm[code], benchmark_equity=base["equity"],
                                 excess=round(trials["base"]["final"] - base["equity"], 2), **trials)
        return dict(analysis="公开净值及申赎费用对照", samples=len(days), first=days[0],
                    last=days[-1], results=results)

    @staticmethod
    def _archive_market(etfs):
        from backend.fund_quant.factors.studies.dividend_bank import asset
        from .research_data import DailyMarket

        raw = {}
        for code, data in etfs.items():
            quotes, dividends, splits = asset(data)
            rows = []
            for day, quote in quotes.items():
                op, close = float(quote["open"]), float(quote["close"])
                events = dividends.get(day, ())
                row = dict(date=day, open=op, close=close, low=min(op, close), high=max(op, close),
                           volume=float(quote["volume"]), dividend=float(sum(v for _, v in events)),
                           split=float(splits.get(day, 1)))
                if len(events) == 1:
                    row["dividend_pay_date"] = events[0][0]
                rows.append(row)
            raw[code] = rows
        return DailyMarket(raw)

    def _cash_flow(self, file, raw):
        from backend.fund_quant.factors.studies.free_cashflow_expanded import BASE, ETF_SYMBOLS, ETF_WINDOWS, INDEX_WINDOWS, index_metrics, sleeve
        import pandas as pd

        from ..backtest.portfolio_research import PortfolioPreset, run_portfolio, summary
        from .research_evaluation import settings

        source = self._read(file)
        market = self._archive_market(source["assets"])
        start, end = next(iter(ETF_WINDOWS.values()))
        config = settings({**raw, "symbols": list(market.symbols)})
        days = [day for day in market.calendar if (config["start"] or start) <= day.date().isoformat()
                <= (config["end"] or end) and all(day in market.bars[code] for code in market.symbols)]
        if len(days) < 2:
            raise ValueError("自由现金流基金的共同上市区间不足")
        weights = {"base": BASE, **{key: sleeve(key) for key in ETF_SYMBOLS[1:]}}
        strategies = {f"持有 {key}": PortfolioPreset(key, {key: 1}, "once") for key in ETF_SYMBOLS}
        strategies.update({f"配置 {key}": PortfolioPreset(key, {c: float(w) for c, w in allocation.items()})
                           for key, allocation in weights.items()})
        results = {}
        for label, rule in strategies.items():
            result = summary(run_portfolio(market, config, rule, days))
            results[label] = {key: result[key] for key in ("equity", "max_drawdown", "cost", "turnover")}
        indices = {code: pd.Series(levels, dtype=float).sort_index() for code, levels in source["indices"].items()}
        return dict(analysis="共同上市区间费后回放及指数历史参考", samples=len(days),
                    results=results, index_only={window: {code: index_metrics(levels, lo, hi)
                    for code, levels in indices.items()} for window, (lo, hi) in INDEX_WINDOWS.items()})
