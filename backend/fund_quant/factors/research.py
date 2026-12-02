"""Durable factor definitions, research runs and zero-funded forward accounts."""
from __future__ import annotations

from contextlib import contextmanager
from datetime import date, datetime, time, timedelta
import json
from pathlib import Path
import sqlite3
from uuid import uuid4

import pandas as pd

from .research_data import EXCHANGE_TZ, PROJECT, MarketLoader
from .research_evaluation import (
    FAMILIES, PreparedFactor, brief, definition, relative, run_window, settings,
    signal_weights, templates, windows,
)
from ..backtest.factor_execution import metrics, new_account, step


class ResearchService:
    def __init__(self, db: Path | None = None, *, loader=None, clock=None):
        self.db = db if db is not None else PROJECT / "data" / "factor_research" / "research.sqlite3"
        self.loader = loader if loader is not None else MarketLoader()
        self.clock = clock if clock is not None else lambda: datetime.now(EXCHANGE_TZ)
        self.db.parent.mkdir(parents=True, exist_ok=True)
        with self._connect() as con:
            con.executescript("""
                CREATE TABLE IF NOT EXISTS factors (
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

    @staticmethod
    def _coverage(market):
        return {s: dict(days=len(frame), first=frame.index[0].date().isoformat(),
                        last=frame.index[-1].date().isoformat(), source=market.source[s],
                        has_adjusted="adjusted_close" in frame and bool(frame["adjusted_close"].notna().any()),
                        action_days=int(((frame["dividend"] > 0) | (frame["split"] != 1)).sum()))
                for s, frame in market.frames.items()}

    def _market(self, config):
        return self.loader(config["symbols"], end=date.fromisoformat(config["end"]) if config["end"] else None)

    def test(self, key, version, raw):
        item = self.factor(key, version)
        config = settings(raw)
        market = self._market(config)
        early, late = windows(market, config)
        prepared_a = PreparedFactor(item, market, early[-1])
        prepared_b = PreparedFactor(item, market, late[-1])
        a = relative(run_window(market, config, early, prepared_a), run_window(market, config, early))
        b = relative(run_window(market, config, late, prepared_b), run_window(market, config, late))
        missing = sorted(set(prepared_a.missing) | set(prepared_b.missing))
        report = dict(id=uuid4().hex, factor=item, settings=config, search=a, holdout=b,
                      missing_fields=missing, coverage=self._coverage(market),
                      status="verified" if not missing and min(a["observations"], b["observations"]) else "insufficient")
        with self._connect(write=True) as con:
            con.execute("INSERT INTO reports VALUES (?, ?)", (report["id"], self._json(report)))
        return report

    def report(self, key):
        with self._connect() as con:
            return self._row(con.execute("SELECT data FROM reports WHERE id = ?", (key,)).fetchone())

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
        for item in selected:
            result = run_window(market, config, late, PreparedFactor(item, market))
            item["holdout"] = brief(relative(result, control_b))
        return dict(attempted=len(candidates), candidates=selected, excluded=excluded,
                    coverage=self._coverage(market), search_start=early[0].date().isoformat(),
                    search_end=early[-1].date().isoformat(), holdout_start=late[0].date().isoformat(),
                    holdout_end=late[-1].date().isoformat(), cost_basis="price_or_available_actions",
                    selection_basis="search_excess_cash")

    def start(self, report_id):
        report = self.report(report_id)
        if report["status"] != "verified":
            raise ValueError("该报告没有足够样本可用于跟踪")
        now = self.clock().astimezone(EXCHANGE_TZ)
        before = now.date() - timedelta(days=now.time() < time(15, 15))
        config = report["settings"]
        track = dict(id=uuid4().hex, report_id=report_id, factor=report["factor"], settings=config,
                     status="running", created_at=now.isoformat(), after=before.isoformat(),
                     actual_cash=0, live_status="waiting_for_market", session_days=0,
                     account=new_account(config["initial"]),
                     benchmark=new_account(config["initial"]))
        with self._connect(write=True) as con:
            con.execute("INSERT INTO tracks VALUES (?, ?)", (track["id"], self._json(track)))
        return track

    def tracks(self):
        with self._connect() as con:
            out = []
            for row in con.execute("SELECT data FROM tracks ORDER BY rowid DESC"):
                item = self._row(row)
                summary = brief(relative(metrics(item["account"]), metrics(item["benchmark"])))
                out.append({**{k: v for k, v in item.items() if k not in ("account", "benchmark")},
                            "last_day": item["account"]["last_day"], "summary": summary})
            return out

    def _read_track(self, con, key):
        return self._row(con.execute("SELECT data FROM tracks WHERE id = ?", (key,)).fetchone())

    def track(self, key):
        with self._connect() as con:
            item = self._read_track(con, key)
        return {**item, "summary": brief(relative(metrics(item["account"]), metrics(item["benchmark"])))}

    def stop(self, key):
        with self._connect(write=True) as con:
            item = self._read_track(con, key)
            item.update(status="stopped", live_status="stopped")
            con.execute("UPDATE tracks SET data = ? WHERE id = ?", (self._json(item), key))
        return item

    def run(self, key):
        snapshot = self.track(key)
        if snapshot["status"] == "stopped":
            return snapshot
        now = self.clock().astimezone(EXCHANGE_TZ)
        through = now.date() - timedelta(days=now.time() < time(15, 15))
        config = snapshot["settings"]
        if through.isoformat() <= (snapshot["account"]["last_day"] or snapshot["after"]):
            return snapshot
        try:
            market = self.loader(config["symbols"], refresh=True, end=through)
            prepared = PreparedFactor(snapshot["factor"], market)
        except (OSError, ValueError, KeyError) as error:
            self._live_error(key, str(error))
            return self.track(key)
        control = {s: 1 / len(market.symbols) for s in market.symbols}
        with self._connect(write=True) as con:
            item = self._read_track(con, key)
            if item["status"] != "running":
                return item
            since = item["account"]["last_day"] or item["after"]
            through_stamp = pd.Timestamp(through)
            remaining = [d for d in market.calendar if pd.Timestamp(since) < d <= through_stamp]
            item["live_status"] = "waiting_for_market"
            item.pop("error", None)
            for day in remaining:
                rows = {s: market.bars[s].get(day) for s in market.symbols}
                unknown = [s for s, row in rows.items() if row is None and market.frames[s].index[-1] <= day]
                if unknown:
                    item["live_status"] = "waiting_for_data"
                    item["error"] = f"{day.date()} 日线未齐：{'、'.join(unknown)}"
                    break
                decide = item["session_days"] % config["horizon"] == 0
                values = prepared.get(day) if decide else {}
                weights = signal_weights(values, item["factor"], config["top"]) if values else None
                step(item["account"], market, day, config, weights, rows=rows)
                step(item["benchmark"], market, day, config, control if decide else None, rows=rows)
                item["session_days"] += 1
                item["live_status"] = "updated" if all(row is not None for row in rows.values()) else "updated_with_gaps"
            item["source"] = market.source
            con.execute("UPDATE tracks SET data = ? WHERE id = ?", (self._json(item), key))
        return self.track(key)

    def _live_error(self, key, error):
        with self._connect(write=True) as con:
            item = self._read_track(con, key)
            if item["status"] == "running":
                item.update(live_status="waiting_for_data", error=error)
                con.execute("UPDATE tracks SET data = ? WHERE id = ?", (self._json(item), key))

    def run_active(self):
        for item in self.tracks():
            if item["status"] == "running":
                self.run(item["id"])
