"""Durable factor definitions, research runs and zero-funded forward accounts."""
from __future__ import annotations

from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import contextmanager
from copy import deepcopy
from dataclasses import asdict
from datetime import date, datetime, time, timedelta
import json
from pathlib import Path
import sqlite3
from threading import Lock
from uuid import NAMESPACE_URL, uuid4, uuid5

import pandas as pd

from backend.core.factor.registry import FactorRegistry
from backend.core.target_execution import AmbiguousBuyPriority, DailyVolumeExceeded
from backend.core.trading_calendar import next_exchange_session
from . import load_all
from .research_data import DailyMarket, EXCHANGE_TZ, PROJECT, MarketLoader
from .research_evaluation import (
    FAMILIES, PreparedFactor, brief, definition, factor_for, relative, run_window, settings,
    signal_weights, templates, windows,
)
from .research_validation import AnnualValidation
from .research_methods import ResearchMethods
from ..backtest.factor_execution import _venue_limit, metrics, new_account, step
from ..backtest.strategy_conditions import freeze_conditions
from ..backtest import portfolio_research as portfolios


class ResearchService:
    def __init__(self, db: Path | None = None, *, loader=None, clock=None, methods=None, calendar_loader=None):
        self.db = db if db is not None else PROJECT / "data" / "factor_research" / "research.sqlite3"
        self.loader = loader if loader is not None else MarketLoader()
        self.clock = clock if clock is not None else lambda: datetime.now(EXCHANGE_TZ)
        self.calendar_loader = calendar_loader if calendar_loader is not None else next_exchange_session
        self.methods = methods if methods is not None else ResearchMethods()
        self.db.parent.mkdir(parents=True, exist_ok=True)
        with self._connect() as con:
            con.executescript("""
                CREATE TABLE IF NOT EXISTS factors (
                    id TEXT NOT NULL, version INTEGER NOT NULL, data TEXT NOT NULL,
                    PRIMARY KEY (id, version));
                CREATE TABLE IF NOT EXISTS strategies (
                    id TEXT NOT NULL, version INTEGER NOT NULL, data TEXT NOT NULL,
                    PRIMARY KEY (id, version));
                CREATE TABLE IF NOT EXISTS reports (id TEXT PRIMARY KEY, data TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS tracks (id TEXT PRIMARY KEY, data TEXT NOT NULL);
            """)

    @contextmanager
    def _connect(self, *, write=False):
        con = sqlite3.connect(self.db, timeout=15)
        try:
            if write:
                con.execute("BEGIN IMMEDIATE")
            with con:
                yield con
        finally:
            con.close()

    @staticmethod
    def _json(value):
        return json.dumps(value, ensure_ascii=False, allow_nan=False)

    @staticmethod
    def _row(row):
        if row is None:
            raise KeyError("记录不存在")
        return json.loads(row[0])

    def save(self, raw):
        item = definition(raw)
        given = raw.get("id")
        if given is not None and not isinstance(given, str):
            raise ValueError("因子标识无效")
        key = given or uuid4().hex
        with self._connect(write=True) as con:
            latest = con.execute("SELECT max(version) FROM factors WHERE id = ?", (key,)).fetchone()[0]
            if given and latest is None:
                raise KeyError("因子不存在")
            item.update(id=key, version=(latest or 0) + 1)
            con.execute("INSERT INTO factors VALUES (?, ?, ?)", (key, item["version"], self._json(item)))
        return item

    def factors(self):
        with self._connect() as con:
            return [self._row(r) for r in con.execute(
                "SELECT data FROM factors ORDER BY id, version DESC")]

    def factor(self, key, version):
        with self._connect() as con:
            return self._row(con.execute(
                "SELECT data FROM factors WHERE id = ? AND version = ?", (key, version)).fetchone())

    def strategy_factors(self):
        load_all()
        builtin = [dict(id=f"registered:{m.name}", version=0, label=m.display_name)
                   for m in FactorRegistry.list(domain="fund") if m.category in ("technical", "behavioral")]
        return builtin + [{key: factor[key] for key in ("id", "version", "label")} for factor in self.factors()]

    def _condition_factor(self, factor_id, version):
        if factor_id.startswith("registered:"):
            if version != 0:
                raise ValueError("注册因子版本无效")
            if not any(row["id"] == factor_id and row["version"] == version for row in self.strategy_factors()):
                raise ValueError("该注册因子不适用于日线条件")
            item = {"formula": factor_id, "label": factor_id, "direction": 1}
            factor_for(item)
            return item
        return self.factor(factor_id, version)

    def save_strategy(self, raw):
        label = raw.get("label")
        name = raw.get("template")
        key = raw.get("id")
        if (not isinstance(label, str) or not label.strip() or len(label.strip()) > 80
                or not isinstance(name, str) or (key is not None and not isinstance(key, str))):
            raise ValueError("请输入有效的策略名称和模板")
        overrides = self._parameters(raw.get("parameters", {}))
        if name == "conditions":
            overrides["conditions"] = freeze_conditions(raw.get("conditions"), self._condition_factor)
        elif "conditions" in raw:
            raise ValueError("当前模板不支持因子买卖条件")
        preset = portfolios.resolve(name, overrides)
        given = raw.get("settings", {})
        if not isinstance(given, dict):
            raise ValueError("资金和费率必须是参数对象")
        rules = self._declared_rules(name, preset, raw.get("benchmarks"))
        symbols = sorted({symbol for rule in rules.values() for symbol in rule.weights})
        config = settings({**given, "start": None, "end": None, "symbols": symbols})
        with self._connect(write=True) as con:
            strategy_id = key or uuid4().hex
            latest = con.execute("SELECT max(version) FROM strategies WHERE id=?", (strategy_id,)).fetchone()[0]
            if key is not None and latest is None:
                raise KeyError("策略不存在")
            version = (latest or 0) + 1
            item = dict(id=strategy_id, version=version, label=label.strip(), strategy=name,
                        settings=config, rules={k: asdict(rule) for k, rule in rules.items()})
            if name == "conditions":
                item["condition_schedule_version"] = 1
            item["rules"][name]["label"] = item["label"]
            con.execute("INSERT INTO strategies VALUES (?, ?, ?)", (strategy_id, version, self._json(item)))
        return item

    def strategies(self):
        with self._connect() as con:
            return [self._row(r) for r in con.execute("SELECT data FROM strategies ORDER BY rowid DESC")]

    def strategy(self, key, version):
        with self._connect() as con:
            return self._row(con.execute(
                "SELECT data FROM strategies WHERE id=? AND version=?", (key, version)).fetchone())

    def saved_portfolio(self, key, version, raw):
        item = self.strategy(key, version)
        self._require_condition_schedule(item)
        config = settings({**item["settings"], "start": raw.get("start"), "end": raw.get("end")})
        rules = {name: portfolios.PortfolioPreset(**r) for name, r in item["rules"].items()}
        return self._portfolio_report(item["strategy"], rules, config)

    @staticmethod
    def _coverage(market):
        return {s: dict(days=len(frame), first=frame.index[0].date().isoformat(),
                        last=frame.index[-1].date().isoformat(), source=market.source[s],
                        has_adjusted="adjusted_close" in frame and bool(frame["adjusted_close"].notna().any()),
                        action_days=int(((frame["dividend"] > 0) | (frame["split"] != 1)).sum()))
                for s, frame in market.frames.items()}

    def _market(self, config):
        return self.loader(config["symbols"], end=date.fromisoformat(config["end"]) if config["end"] else None)

    def _validation(self, market, config, late, control):
        if not config.get("validation"):
            return None
        symbol = config["benchmark_symbol"]
        benchmark = market if symbol in market.symbols else self.loader(
            [symbol], end=date.fromisoformat(config["end"]) if config["end"] else None)
        return AnnualValidation(market, benchmark, config, late, control)

    def test(self, key, version, raw):
        item = self.factor(key, version)
        config = settings(raw)
        market = self._market(config)
        early, late = windows(market, config)
        prepared_a = PreparedFactor(item, market, early[-1])
        prepared_b = PreparedFactor(item, market, late[-1])
        a = relative(run_window(market, config, early, prepared_a), run_window(market, config, early))
        control_b = run_window(market, config, late)
        b = relative(run_window(market, config, late, prepared_b), control_b)
        missing = sorted(set(prepared_a.missing) | set(prepared_b.missing))
        report = dict(id=uuid4().hex, factor=item, settings=config, search=a, holdout=b,
                      missing_fields=missing, coverage=self._coverage(market),
                      status="verified" if not missing and min(a["observations"], b["observations"]) else "insufficient")
        validation = self._validation(market, config, late, control_b)
        if validation:
            report["validation"] = validation.evaluate(prepared_b, b)
        with self._connect(write=True) as con:
            con.execute("INSERT INTO reports VALUES (?, ?)", (report["id"], self._json(report)))
        return report

    def report(self, key):
        with self._connect() as con:
            return self._row(con.execute("SELECT data FROM reports WHERE id = ?", (key,)).fetchone())

    def _save_report(self, report):
        with self._connect(write=True) as con:
            con.execute("INSERT INTO reports VALUES (?, ?)", (report["id"], self._json(report)))
        return report

    def method(self, key, raw):
        item, data = self.methods.run(key, raw, self)
        return self._save_report(dict(id=uuid4().hex, kind="method", method=item, result=data,
                                      status="complete", actual_cash=0))

    def workbench_reports(self):
        with self._connect() as con:
            rows = con.execute("""SELECT id, COALESCE(json_extract(data, '$.strategy'),
                json_extract(data, '$.method.label')), json_extract(data, '$.kind'),
                json_extract(data, '$.settings.symbols') FROM reports
                WHERE json_extract(data, '$.kind') IN ('portfolio', 'method') ORDER BY rowid DESC""")
            return [dict(id=key, label=label, kind=kind, symbols=json.loads(symbols) if symbols else [])
                    for key, label, kind, symbols in rows]

    @staticmethod
    def _unverified_condition_schedule(item):
        return (any(rule.get("conditions") for rule in item.get("rules", {}).values())
                and item.get("condition_schedule_version") != 1)

    @staticmethod
    def _require_condition_schedule(item):
        if ResearchService._unverified_condition_schedule(item):
            raise ValueError("旧条件策略的实际判断周期未核对，请先核对并保存新版本")

    @staticmethod
    def _parameters(raw):
        allowed = {"weights", "period", "volatility_days", "target_volatility", "trend_days",
                   "monthly_contribution", "cash_threshold"}
        if not isinstance(raw, dict) or raw.keys() - allowed:
            raise ValueError("策略参数不受支持")
        return dict(raw)

    @staticmethod
    def _declared_rules(name, preset, compare):
        defaults = {
            "vol_300": ["full_300", "half_300"], "vol_500": ["full_500", "half_500"],
            "vol_gold": ["hold_gold", "fixed_gold"],
            "trend_gold": ["hold_gold"], "trend_vol_gold": ["hold_gold", "trend_gold"],
            "dividend_low_vol": ["stock_bond_gold", "dividend"],
            "dividend_low_vol_trend": ["stock_bond_gold", "dividend_low_vol"],
        }
        if compare is None:
            compare = defaults.get(name, [preset.benchmark] if preset.benchmark else [])
        if (not isinstance(compare, list) or len(compare) > 3
                or any(not isinstance(key, str) or key not in portfolios.PRESETS for key in compare)):
            raise ValueError("对照最多为三个已有策略")
        rules = {name: preset}
        for key in dict.fromkeys(compare):
            if key == name:
                continue
            if bool(portfolios.PRESETS[key].cash_mode) != bool(preset.cash_mode):
                raise ValueError("月投策略与对照必须采用相同的入金")
            same_cash = dict(weights=preset.weights, monthly_contribution=preset.monthly_contribution,
                             cash_threshold=preset.cash_threshold) if preset.cash_mode else None
            symbols = [symbol for symbol, weight in preset.weights.items() if weight > 0]
            if key in ("hold_gold", "fixed_gold", "trend_gold") and len(symbols) == 1 and symbols[0] in portfolios.GOLD_ETFS:
                weight = next(iter(portfolios.PRESETS[key].weights.values()))
                same_cash = {"weights": {symbols[0]: weight}}
            rules[key] = portfolios.resolve(key, same_cash)
        return rules

    def portfolio(self, name, raw):
        preset = portfolios.resolve(name, self._parameters(raw.get("parameters", {})))
        rules = self._declared_rules(name, preset, raw.get("benchmarks"))
        symbols = sorted({symbol for rule in rules.values() for symbol in rule.weights})
        return self._portfolio_report(name, rules, settings({**raw, "symbols": symbols}))

    def _portfolio_report(self, name, rules, config):
        if config["start"] is None or config["end"] is None:
            raise ValueError("请选择回测起止日期")
        market = self._market(config)
        start = max(pd.Timestamp(config["start"]), *(frame.index[0] for frame in market.frames.values()))
        end = min(pd.Timestamp(config["end"]), *(frame.index[-1] for frame in market.frames.values()))
        days = [day for day in market.calendar if start <= day <= end]
        if len(days) < 2:
            raise ValueError("各组合共同交易数据不足")

        def compare_rules(window, running_config):
            out = {key: portfolios.summary(portfolios.run_portfolio(market, running_config, rule, window))
                   for key, rule in rules.items()}
            base = out[name]["equity"]
            return {key: {**result, "label": rules[key].label, "difference": round(base - result["equity"], 2)}
                    for key, result in out.items()}

        results = compare_rules(days, config)
        if not any(fill["side"] == "buy" for fill in results[name]["fills"]):
            raise ValueError("区间内没有可执行买入，请检查预热数据、资金或交易限制")
        cost_fields = ("commission", "minimum_fee", "slippage")
        stress_15 = compare_rules(days, {**config, **{field: config[field] * 1.5 for field in cost_fields}})
        stress = compare_rules(days, {**config, **{field: config[field] * 2 for field in cost_fields}})
        annual = []
        for year in sorted({day.year for day in days}):
            window = [day for day in days if day.year == year]
            if len(window) >= 2:
                block = compare_rules(window, config)
                annual.append(dict(year=year, sessions=len(window), results={key: {
                    field: val[field] for field in ("equity", "max_drawdown", "difference")
                } for key, val in block.items()}))
        return self._save_report(dict(id=uuid4().hex, kind="portfolio", strategy=name, settings=config,
                                      condition_schedule_version=1 if any(rule.conditions for rule in rules.values()) else None,
                                      rules={key: asdict(rule) for key, rule in rules.items()},
                                      start=days[0].date().isoformat(), end=days[-1].date().isoformat(),
                                      coverage=self._coverage(market), results=results, stress_15=stress_15,
                                      stress=stress, annual=annual,
                                      status="verified", actual_cash=0))

    def discover(self, raw):
        config = settings(raw)
        families = raw.get("families", list(FAMILIES))
        if not isinstance(families, list) or not families or any(f not in FAMILIES for f in families):
            raise ValueError("请选择至少一个有效的因子家族")
        market = self._market(config)
        early, late = windows(market, config)
        control_a = run_window(market, config, early)
        picks, excluded = [], []
        candidates = templates(families)
        for item in candidates:
            prepared = PreparedFactor(item, market, early[-1])
            if prepared.missing:
                excluded.append({**item, "reason": "missing_fields", "fields": prepared.missing})
                continue
            result = run_window(market, config, early, prepared)
            if result["observations"] < 12 or not result["signals"]:
                excluded.append({**item, "reason": "insufficient_observations",
                                 "observations": result["observations"]})
                continue
            summary = brief(relative(result, control_a))
            p_value = summary["event_p" if item["mode"] == "event" else "rank_ic_p"]
            summary["adjusted_p"] = min(1.0, p_value * len(candidates)) if p_value is not None else None
            picks.append({**item, "score": summary["excess_cash"], "search": summary})
        picks.sort(key=lambda row: (-row["score"], row["label"]))
        selected = picks[:12]
        excluded.extend({**pick, "reason": "outside_top_12"} for pick in picks[12:])
        control_b = run_window(market, config, late)
        validation = self._validation(market, config, late, control_b) if selected else None
        for item in selected:
            prepared = PreparedFactor(item, market, late[-1])
            result = run_window(market, config, late, prepared)
            item["holdout"] = brief(relative(result, control_b))
            if validation:
                item["validation"] = validation.evaluate(prepared, result)
        return dict(attempted=len(candidates), candidates=selected, excluded=excluded,
                    coverage=self._coverage(market), search_start=early[0].date().isoformat(),
                    search_end=early[-1].date().isoformat(), holdout_start=late[0].date().isoformat(),
                    holdout_end=late[-1].date().isoformat(), cost_basis="price_or_available_actions",
                    selection_basis="search_excess_cash")

    def start(self, report_id):
        report = self.report(report_id)
        self._require_condition_schedule(report)
        if report["status"] != "verified":
            raise ValueError("该报告没有足够样本可用于跟踪")
        now = self.clock().astimezone(EXCHANGE_TZ)
        before = now.date() - timedelta(days=now.time() < time(15, 15))
        config = report["settings"]
        if report.get("kind") == "portfolio":
            return self._start_portfolio(report["strategy"], report["rules"], config, now, before,
                                         report_id=report_id,
                                         condition_schedule_version=report.get("condition_schedule_version"))
        track = dict(id=uuid4().hex, report_id=report_id, factor=report["factor"], settings=config,
                     status="running", created_at=now.isoformat(), after=before.isoformat(),
                     actual_cash=0, live_status="waiting_for_market", session_days=0,
                     account=new_account(config["initial"]),
                     benchmark=new_account(config["initial"]))
        with self._connect(write=True) as con:
            con.execute("INSERT INTO tracks VALUES (?, ?)", (track["id"], self._json(track)))
        return track

    @staticmethod
    def _portfolio_state(name, rules, config, now, after, **source):
        return dict(id=uuid4().hex, kind="portfolio", strategy=name, rules=rules, settings=config,
                    status="running", created_at=now.isoformat(), after=after.isoformat(), actual_cash=0,
                    live_status="waiting_for_market", accounts={key: new_account(config["initial"]) for key in rules},
                    **source)

    def _start_portfolio(self, name, rules, config, now, after, **source):
        track = self._portfolio_state(name, rules, config, now, after, **source)
        with self._connect(write=True) as con:
            con.execute("INSERT INTO tracks VALUES (?, ?)", (track["id"], self._json(track)))
        return track

    def start_strategy(self, key, version):
        saved = self.strategy(key, version)
        self._require_condition_schedule(saved)
        now = self.clock().astimezone(EXCHANGE_TZ)
        source = {"id": key, "version": version}
        with self._connect(write=True) as con:
            row = con.execute(
                """SELECT data FROM tracks WHERE json_extract(data, '$.status')='running'
                   AND json_extract(data, '$.saved_strategy.id')=?
                   AND json_extract(data, '$.saved_strategy.version')=?""", (key, version)
            ).fetchone()
            if row is not None:
                item = self._row(row)
                return {k: v for k, v in item.items() if k != "cash_history"}
            track = self._portfolio_state(saved["strategy"], saved["rules"], saved["settings"], now, now.date(),
                                          saved_strategy=source,
                                          condition_schedule_version=saved.get("condition_schedule_version"))
            con.execute("INSERT INTO tracks VALUES (?, ?)", (track["id"], self._json(track)))
            return track

    def tracks(self, kind="factor"):
        with self._connect() as con:
            out = []
            for row in con.execute("SELECT data FROM tracks ORDER BY rowid DESC"):
                item = self._row(row)
                if item.get("kind") == "portfolio":
                    if kind in ("portfolio", "all"):
                        summary = {k: item[k] for k in ("id", "strategy", "status", "live_status", "after")}
                        summary["label"] = item.get("label", item["rules"][item["strategy"]]["label"])
                        summary["symbols"] = sorted({
                            symbol for rule in item["rules"].values() for symbol in rule["weights"]
                        })
                        out.append(summary)
                    continue
                if kind == "portfolio":
                    continue
                summary = brief(relative(metrics(item["account"]), metrics(item["benchmark"])))
                out.append({**{k: v for k, v in item.items() if k not in ("account", "benchmark")},
                            "last_day": item["account"]["last_day"], "summary": summary})
            return out

    def _read_track(self, con, key):
        return self._row(con.execute("SELECT data FROM tracks WHERE id = ?", (key,)).fetchone())

    def track(self, key):
        with self._connect() as con:
            item = self._read_track(con, key)
        if item.get("kind") == "portfolio":
            return self._portfolio_track(item)
        return {**item, "summary": brief(relative(metrics(item["account"]), metrics(item["benchmark"])))}

    @staticmethod
    def _portfolio_track(item):
        from backend.core.evaluation import MetricsCalculator

        results = {key: {**portfolios.summary(account), "label": item["rules"][key]["label"]}
                   for key, account in item["accounts"].items()}
        equity = results[item["strategy"]]["equity"]
        for key, result in results.items():
            result["difference"] = round(equity - result["equity"], 2)
            account = item["accounts"][key]
            sessions = len(result["curve"])
            if sessions >= 252:
                result["annual_return"] = MetricsCalculator.annualize(result["net_return"], sessions)
            if "current_weights_pct" not in result and result["equity"] > 0:
                marks = account.get("marked", {})
                result["current_weights_pct"] = {
                    code: units * marks[code] / result["equity"] * 100
                    for code, units in account["positions"].items() if code in marks
                }
            if item["rules"][key].get("cash_mode") and "invested" not in result:
                result.update(invested=item["settings"]["initial"], profit=0,
                              available_cash=item["settings"]["initial"], deposits=0)
        visible = {k: v for k, v in item.items() if k != "cash_history"}
        return {**visible, "last_day": item["accounts"][item["strategy"]]["last_day"], "results": results}

    def stop(self, key):
        with self._connect(write=True) as con:
            item = self._read_track(con, key)
            item.update(status="stopped", live_status="stopped")
            con.execute("UPDATE tracks SET data = ? WHERE id = ?", (self._json(item), key))
        if item.get("kind") == "portfolio":
            return self._portfolio_track(item)
        return item

    def run(self, key, *, loader=None):
        with self._connect() as con:
            original = con.execute("SELECT data FROM tracks WHERE id = ?", (key,)).fetchone()
        item = self._row(original)
        if item["status"] == "stopped":
            return self.track(key)
        if self._unverified_condition_schedule(item):
            self._live_error(key, "旧条件策略的实际判断周期未核对，保留账本并等待核对",
                             status="waiting_for_schedule_review", expected=original[0])
            return self.track(key)
        now = self.clock().astimezone(EXCHANGE_TZ)
        through = now.date() - timedelta(days=now.time() < time(15, 15))
        portfolio = item.get("kind") == "portfolio"
        account = item["accounts"][item["strategy"]] if portfolio else item["account"]
        if account["last_day"] is None and through.isoformat() <= item["after"]:
            return self.track(key)
        config = item["settings"]
        load = self.loader if loader is None else loader
        try:
            market = load(config["symbols"], refresh=True, end=through)
            if not portfolio:
                prepared = PreparedFactor(item["factor"], market)
        except (OSError, ValueError, KeyError) as error:
            self._live_error(key, str(error), expected=original[0])
            return self.track(key)

        before_correction = self._reconcile_revisions(item, market, now)
        corrected = before_correction is not None
        if not corrected and through.isoformat() <= (account["last_day"] or item["after"]):
            updated = self._json(item)
            if updated != original[0]:
                with self._connect(write=True) as con:
                    con.execute("UPDATE tracks SET data = ? WHERE id = ? AND data = ?", (updated, key, original[0]))
            return self.track(key)

        item["live_status"] = "waiting_for_market"
        item.pop("error", None)
        try:
            if portfolio:
                self._run_portfolio_track(item, market, through)
            else:
                self._run_factor_track(item, market, prepared, through)
        except DailyVolumeExceeded as error:
            self._live_error(key, str(error), status="waiting_for_liquidity", expected=original[0])
            return self.track(key)
        except AmbiguousBuyPriority as error:
            self._live_error(key, str(error), status="waiting_for_priority", expected=original[0])
            return self.track(key)
        if corrected:
            replay_account = item["accounts"][item["strategy"]] if portfolio else item["account"]
            if not replay_account["last_day"] or replay_account["last_day"] < account["last_day"]:
                status, error = item["live_status"], item.get("error", "行情数据不完整")
                item = before_correction
                item.update(live_status=status, error=f"{error}；保留原账本，等待完整重算")
        item["source"] = market.source
        updated = self._json(item)
        if updated != original[0]:
            with self._connect(write=True) as con:
                # Preserve a stop or refresh committed while this account was being calculated.
                con.execute("UPDATE tracks SET data = ? WHERE id = ? AND data = ?", (updated, key, original[0]))
        return self.track(key)

    @staticmethod
    def _reconcile_revisions(item, market, now):
        """Rebuild delayed-data simulations while retaining the superseded ledger."""
        revisions = getattr(market, "revisions", {})
        cursors = item.get("revision_cursors", {})
        portfolio = item.get("kind") == "portfolio"
        account = item["accounts"][item["strategy"]] if portfolio else item["account"]
        last_day = account["last_day"]
        changes = [{"symbol": symbol, **revision}
                   for symbol, entries in revisions.items() for revision in entries
                   if revision["sequence"] > cursors.get(symbol, 0)
                   and last_day is not None and revision["date"] <= last_day]
        before_correction = deepcopy(item) if changes else None
        item["revision_cursors"] = {symbol: max((r["sequence"] for r in entries), default=0)
                                    for symbol, entries in revisions.items()}
        if not changes:
            return None
        previous = {key: before_correction[key] for key in
                    (("accounts", "cash_history") if portfolio else ("account", "benchmark", "session_days"))
                    if key in before_correction}
        item.setdefault("corrections", []).append({"reason": "delayed_market_revision", "recorded_at": now.isoformat(),
                                                  "affected_from": min(r["date"] for r in changes),
                                                  "changes": changes, "superseded": previous})
        initial = item["settings"]["initial"]
        if portfolio:
            item["accounts"] = {key: new_account(initial) for key in item["rules"]}
            item.pop("cash_history", None)
        else:
            item.update(account=new_account(initial), benchmark=new_account(initial), session_days=0)
        return before_correction

    @staticmethod
    def _run_factor_track(item, market, prepared, through):
        config = item["settings"]
        control = {s: 1 / len(market.symbols) for s in market.symbols}
        since = pd.Timestamp(item["account"]["last_day"] or item["after"])
        through_stamp = pd.Timestamp(through)
        for day in (d for d in market.calendar if since < d <= through_stamp):
            rows = {s: market.bars[s].get(day) for s in market.symbols}
            unknown = [s for s, row in rows.items() if row is None and market.frames[s].index[-1] <= day]
            if unknown:
                item.update(live_status="waiting_for_data", error=f"{day.date()} 日线未齐：{'、'.join(unknown)}")
                break
            decide = item["session_days"] % config["horizon"] == 0
            values = prepared.get(day) if decide else {}
            weights = signal_weights(values, item["factor"], config["top"]) if values else None
            step(item["account"], market, day, config, weights, rows=rows)
            step(item["benchmark"], market, day, config, control if decide else None, rows=rows)
            item["session_days"] += 1
            item["live_status"] = "updated" if all(row is not None for row in rows.values()) else "updated_with_gaps"

    def _run_portfolio_track(self, item, market, through):
        since = item["accounts"][item["strategy"]]["last_day"] or item["after"]
        history = item.get("cash_history")
        if history:
            since = max(since, history[-1]["day"])
        start, end = pd.Timestamp(since), pd.Timestamp(through)
        complete = []
        for day in (d for d in market.calendar if start < d <= end):
            missing = [symbol for symbol in market.symbols if day > market.frames[symbol].index[-1]]
            if missing:
                item.update(live_status="waiting_for_data", error=f"{day.date()} 日线未齐：{'、'.join(missing)}")
                break
            complete.append(day)
        needs_calendar = any(not rule.get("cash_mode") and rule.get("period", "year") not in ("once", "daily")
                             for rule in item["rules"].values())
        next_sessions = None
        if complete and needs_calendar:
            try:
                next_sessions = {day: pd.Timestamp(self.calendar_loader(day.date(), as_of=self.clock().date()))
                                 for day in complete}
            except Exception:
                item.update(live_status="waiting_for_calendar", error="交易日历不可用，未补造信号或成交")
                return
            for index, day in enumerate(complete):
                expected = next_sessions[day]
                if expected <= end and (index + 1 == len(complete) or complete[index + 1] != expected):
                    item.update(live_status="waiting_for_data", error=f"{expected.date()} 交易日行情缺失")
                    complete = complete[:index + 1]
                    break
        if complete:
            earlier = {day.date().isoformat() for day in complete if day.date() < self.clock().date()}
            if earlier:
                item["replayed_sessions"] = sorted(set(item.get("replayed_sessions", ())) | earlier)
        if any(rule.get("cash_mode") for rule in item["rules"].values()):
            previous_length = len(history or ())
            self._append_cash_history(item, market, complete)
            if len(item["cash_history"]) > previous_length:
                self._replay_cash(item)
        else:
            for name, state in item["accounts"].items():
                rule = portfolios.PortfolioPreset(**item["rules"][name])
                portfolios.run_portfolio(market, item["settings"], rule, complete, account=state, frozen=item["after"],
                                         next_sessions=next_sessions)
            if complete and item["live_status"] == "waiting_for_market":
                item["live_status"] = "updated"

    @staticmethod
    def _append_cash_history(item, market, days):
        history = item.setdefault("cash_history", [])
        symbols = item["settings"]["symbols"]
        fields = {"date", "open", "high", "low", "close", "volume", "dividend", "split", "dividend_pay_date",
                  "split_round_up", "tradestatus", "limit_fraction", "limit_up", "limit_down",
                  "derived_limit_up", "derived_limit_down"}

        def bars_for(day):
            return {s: {"date": day.date().isoformat(),
                        **{k: v for k, v in row.items() if k in fields and v is not None and not pd.isna(v)}}
                    for s in symbols if (row := market.bars[s].get(day)) is not None}

        if days and not history:
            index = market.calendar.index(days[0])
            anchors, known = [], set()
            for previous in reversed(market.calendar[:index]):
                bars = bars_for(previous)
                anchors.append({"day": previous.date().isoformat(), "observed": False, "bars": bars})
                known.update(bars)
                if len(known) == len(symbols):
                    break
            if len(known) != len(symbols):
                item.update(live_status="waiting_for_data", error="缺少建仓前一交易日参考价")
                return
            history.extend(reversed(anchors))
        started = bool(history and history[-1]["observed"])
        previous_closes = {s: row["close"] for entry in history for s, row in entry["bars"].items()}
        last_complete = next((day for day in reversed(days)
                              if all(day in market.bars[s] for s in symbols)), None)
        for day in days:
            bars = bars_for(day)
            missing = [s for s in symbols if s not in bars]
            if missing and (last_complete is None or day > last_complete):
                item.update(live_status="waiting_for_data", error=f"{day.date()} 日线未齐：{'、'.join(missing)}")
                break
            if not started and not missing:
                started = all(bars[s]["volume"] > 0 and bars[s].get("tradestatus") != 0
                              and not _venue_limit(s, bars[s], (previous_closes[s] - bars[s]["dividend"]) / bars[s]["split"],
                                                   False, dated_etf_limits=True)
                              for s in symbols)
            record = {"day": day.date().isoformat(), "observed": started, "bars": bars}
            if missing:
                # shortcut: Keep ledger gaps visible; reconcile them explicitly if historical data is repaired.
                record["missing_symbols"] = missing
            history.append(record)
            previous_closes.update((s, row["close"]) for s, row in bars.items())
        if started and days and item["live_status"] == "waiting_for_market":
            gaps = [entry for entry in history if entry.get("missing_symbols")]
            if gaps:
                latest = gaps[-1]
                item.update(live_status="updated_with_gaps", error=(
                    f"历史行情缺口 {len(gaps)} 日，最近 {latest['day']}：{'、'.join(latest['missing_symbols'])}"
                ))
            else:
                item["live_status"] = "updated"

    @staticmethod
    def _replay_cash(item):
        history = item.get("cash_history", [])
        observed = {r["day"] for r in history if r["observed"]}
        if not observed:
            return
        config = item["settings"]
        market = DailyMarket({s: [r["bars"][s] for r in history if s in r["bars"]] for s in config["symbols"]})
        days = [day for day in market.calendar if day.date().isoformat() in observed]
        for key, definition in item["rules"].items():
            preset = portfolios.PortfolioPreset(**definition)
            item["accounts"][key] = portfolios.run_portfolio(market, config, preset, days, frozen=item["after"])

    def import_cash_accounts(self, frozen, history, verify):
        """Resume a validated local paper ledger in one transaction."""
        now = self.clock().astimezone(EXCHANGE_TZ)
        mode_names = {"proportional": "cash_proportional", "underweight": "cash_underweight",
                      "threshold": "cash_threshold"}
        with self._connect(write=True) as con:
            result = []
            for budget in frozen["monthly_deposits"]:
                source = f'{frozen["strategy"]}:{frozen["frozen_on"]}:{budget}'
                track_id = uuid5(NAMESPACE_URL, f"wealthagent:local-paper:{source}").hex
                existing = con.execute("SELECT data FROM tracks WHERE id=?", (track_id,)).fetchone()
                if existing is not None:
                    item = self._row(existing)
                    if item.get("local_origin") != source:
                        raise ValueError("目标跟踪标识冲突")
                else:
                    weights = frozen["weights"]
                    overrides = dict(weights=weights, cash_threshold=frozen["threshold"], monthly_contribution=budget)
                    rules = {preset: asdict(portfolios.resolve(preset, overrides)) for preset in mode_names.values()}
                    config = settings({**frozen["costs"], "initial": frozen["initial_per_account"],
                                       "symbols": list(weights)})
                    item = self._portfolio_state("cash_underweight", rules, config, now,
                                                 date.fromisoformat(frozen["frozen_on"]),
                                                 local_origin=source, label=f"股债金新钱再平衡 · 每月 {budget} 元")
                    item.update(id=track_id, cash_history=history)
                    self._replay_cash(item)
                    if item["accounts"]["cash_underweight"]["last_day"]:
                        item["live_status"] = "updated"
                    if verify is not None:
                        verify(budget, mode_names, self._portfolio_track(item))
                    con.execute("INSERT INTO tracks VALUES (?, ?)", (track_id, self._json(item)))
                result.append(self._portfolio_track(self._row((self._json(item),))))
        return result

    def _live_error(self, key, error, *, status="waiting_for_data", expected=None):
        with self._connect(write=True) as con:
            row = con.execute("SELECT data FROM tracks WHERE id = ?", (key,)).fetchone()
            item = self._row(row)
            if expected is not None and row[0] != expected:
                return
            if item["status"] == "running":
                item.update(live_status=status, error=error)
                con.execute("UPDATE tracks SET data = ? WHERE id = ?", (self._json(item), key))

    def run_active(self):
        with self._connect() as con:
            keys = [row[0] for row in con.execute("SELECT id FROM tracks ORDER BY rowid DESC")]
        if not keys:
            return

        markets = {}
        lock = Lock()
        refresh_lock = Lock()

        def load_once(symbols, *, refresh, end):
            market_key = (tuple(symbols), end)
            with lock:
                result = markets.get(market_key)
                fetch = result is None
                if fetch:
                    result = markets[market_key] = Future()
            if fetch:
                try:
                    # Different baskets may refresh the same ticker's on-disk cache.
                    with refresh_lock:
                        market = self.loader(symbols, refresh=refresh, end=end)
                    result.set_result(market)
                except BaseException as error:
                    result.set_exception(error)
            return result.result()

        def update(key):
            try:
                self.run(key, loader=load_once)
            except Exception as error:
                self._live_error(key, str(error), status="update_failed")

        with ThreadPoolExecutor(max_workers=2) as workers:
            list(workers.map(update, keys))
