"""Dated market inputs used by factor evaluation and simulated execution."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, time, timedelta, timezone
import json
import os
from pathlib import Path
import re
from tempfile import NamedTemporaryFile
from threading import Lock
from urllib.parse import urlencode
from urllib.request import Request, urlopen

import numpy as np
import pandas as pd


PROJECT = Path(__file__).resolve().parents[3]
QUOTE_ENDPOINT = "https://money.finance.sina.com.cn/quotes_service/api/json_v2.php/CN_MarketData.getKLineData"
EXCHANGE_TZ = timezone(timedelta(hours=8))
DEFAULT_SYMBOLS = ("510300", "510500", "515450", "512800", "600036", "600519", "000001", "002415")
BAR_FIELDS = ("open", "high", "low", "close", "volume")
EXECUTION_SOURCE = "free_data_v0_mainboard"
ETF_ACTION_SOURCE = "verified_etf_actions_20261202"
# Exchange notices missing from the modern provider's action table.
DATED_ETF_CONVERSIONS = {"510500": {"2015-04-15": .28032483}}
EXECUTION_FIELDS = ("preclose", "amount", "tradestatus", "is_st",
                    "derived_limit_up", "derived_limit_down")
OPTIONAL_FIELDS = (*EXECUTION_FIELDS, "adjusted_close", "limit_up", "limit_down", "limit_fraction",
                   "dividend", "split", "split_round_up", "pb", "dividend_yield", "earnings_surprise")
DISCLOSURE_FIELDS = ("pb", "dividend_yield", "earnings_surprise")
_MARKET_LOCKS = {}
_MARKET_LOCKS_GUARD = Lock()


def asset_type(symbol: str) -> str:
    if not re.fullmatch(r"\d{6}", symbol) or not symbol.isascii():
        raise ValueError(f"证券代码无效：{symbol}")
    if symbol.startswith(("51", "56", "58", "15")):
        return "etf"
    if symbol.startswith(("00", "30", "60", "68")):
        return "stock"
    raise ValueError(f"当前日线市场不支持该代码：{symbol}")


def validate_symbols(symbols, *, max_symbols: int | None = 12) -> tuple[str, ...]:
    if not isinstance(symbols, (list, tuple, dict)):
        raise ValueError("证券池必须是代码列表")
    symbols = tuple(symbols)
    for symbol in symbols:
        if not isinstance(symbol, str):
            raise ValueError("证券代码必须为字符串")
        asset_type(symbol)
    if not symbols or len(set(symbols)) != len(symbols):
        raise ValueError("证券池必须包含互不重复的证券")
    if max_symbols is not None and len(symbols) > max_symbols:
        raise ValueError(f"最多选择 {max_symbols} 个证券")
    return symbols


def fetch_bars(symbol: str) -> list[dict]:
    exchange = "sh" if symbol.startswith(("5", "6")) else "sz"
    query = urlencode(dict(symbol=exchange + symbol, scale=240, ma="no", datalen=6000))
    request = Request(f"{QUOTE_ENDPOINT}?{query}", headers={"User-Agent": "Mozilla/5.0"})
    with urlopen(request, timeout=12) as response:
        data = json.load(response)
    if not isinstance(data, list) or not data:
        raise ValueError(f"{symbol} 没有可用的公开日线")
    return [{"date": row["day"], **{key: row[key] for key in BAR_FIELDS}} for row in data]


def _available_at_close(published, day) -> bool:
    if not isinstance(published, str):
        return False
    try:
        stamp = datetime.fromisoformat(published)
    except ValueError:
        return False
    if len(published) == 10:
        return stamp.date() < day.date()
    stamp = stamp.replace(tzinfo=EXCHANGE_TZ) if stamp.tzinfo is None else stamp.astimezone(EXCHANGE_TZ)
    return stamp <= datetime.combine(day.date(), time(15), tzinfo=EXCHANGE_TZ)


def _normalize(rows: list[dict]) -> pd.DataFrame:
    frame = pd.DataFrame(rows)
    if frame.empty or not set(("date", *BAR_FIELDS)).issubset(frame.columns):
        raise ValueError("日线缺少日期或开高低收量")
    if not frame["date"].map(lambda v: isinstance(v, str) and bool(re.fullmatch(r"\d{4}-\d{2}-\d{2}", v))).all():
        raise ValueError("日线日期必须为 YYYY-MM-DD")
    days = pd.to_datetime(frame.pop("date"), errors="raise")
    frame.index = pd.DatetimeIndex(days, name="date")
    if frame.index.has_duplicates or not frame.index.is_monotonic_increasing:
        raise ValueError("日线日期有重复或顺序错误")
    columns = [key for key in (*BAR_FIELDS, *OPTIONAL_FIELDS) if key in frame]
    numeric = frame[columns].apply(pd.to_numeric, errors="coerce").astype(float)
    price = numeric[list(BAR_FIELDS)]
    if (not np.isfinite(price).all().all()
            or (price[["open", "high", "low", "close"]] <= 0).any().any()
            or (price["volume"] < 0).any()
            or (price["low"] > price[["open", "close"]].min(axis=1)).any()
            or (price["high"] < price[["open", "close"]].max(axis=1)).any()):
        raise ValueError("日线存在无效价格或成交量")
    if "adjusted_close" in numeric:
        numeric["adjusted_close"] = numeric["adjusted_close"].where(
            np.isfinite(numeric["adjusted_close"]) & (numeric["adjusted_close"] > 0))
    for key in ("tradestatus", "is_st"):
        if key in numeric:
            numeric[key] = numeric[key].where(numeric[key].isin((0, 1)))
    if "limit_fraction" in numeric:
        numeric["limit_fraction"] = numeric["limit_fraction"].where(numeric["limit_fraction"].between(.05, .30))
    disclosures = [field for field in DISCLOSURE_FIELDS if field in numeric]
    if disclosures:
        availability = [_available_at_close(p, day) for day, p in frame["published"].items()] if "published" in frame else False
        for field in disclosures:
            numeric[field] = numeric[field].where(availability) if isinstance(availability, list) else np.nan
    for key, default in (("dividend", 0.0), ("split", 1.0)):
        numeric[key] = numeric[key].fillna(default) if key in numeric else default
    if (not np.isfinite(numeric[["dividend", "split"]]).all().all()
            or (numeric["dividend"] < 0).any() or (numeric["split"] <= 0).any()):
        raise ValueError("分红和份额调整无效")
    if "dividend_pay_date" in frame:
        pay = frame["dividend_pay_date"].astype(object).where(frame["dividend_pay_date"].notna(), None)
        for day, value in pay.items():
            if value is not None and (not isinstance(value, str) or date.fromisoformat(value).isoformat() != value
                                      or value < day.date().isoformat() or numeric.at[day, "dividend"] <= 0):
                raise ValueError("分红发放日无效")
        numeric["dividend_pay_date"] = pay
    return numeric


def _with_execution_snapshot(rows, snapshot, latest_day):
    supplement = [row for row in snapshot if row["date"] <= latest_day]
    if not supplement:
        return rows, False
    _normalize(supplement)
    by_day = {row["date"]: row for row in rows}
    first, last = rows[0]["date"], rows[-1]["date"]
    matched = False
    for extra in supplement:
        day = extra["date"]
        if not first <= day <= last:
            continue
        original = by_day.get(day)
        if original is None:
            if extra["tradestatus"] == 0 and extra["volume"] == 0:
                by_day[day] = extra
                matched = True
            continue
        if (abs(float(original["open"]) - float(extra["open"])) > 1e-8
                or (float(original["volume"]) > 0) != (extra["tradestatus"] == 1)):
            continue
        additions = {key: extra[key] for key in EXECUTION_FIELDS
                     if key in extra and original.get(key) is None}
        if additions:
            by_day[day] = {**original, **additions}
            matched = True
    return sorted(by_day.values(), key=lambda row: row["date"]), matched


def _with_etf_actions(rows, actions):
    by_day = {row["date"]: row for row in rows}
    matched = False
    for action in actions:
        row = by_day.get(action["date"])
        if row is None or any(abs(float(row[key]) - action[key]) > 1e-8 for key in ("open", "close")):
            continue
        if "dividend" in action and row.get("dividend") is None and row.get("dividend_pay_date") is None:
            by_day[action["date"]] = {**row, "dividend": action["dividend"],
                                     "dividend_pay_date": action["dividend_pay_date"]}
            matched = True
        elif "split" in action and row.get("split") is None:
            by_day[action["date"]] = {**row, "split": action["split"],
                                     "split_round_up": action["split_round_up"]}
            matched = True
    return list(by_day.values()), matched


def _with_dated_conversions(rows, conversions):
    matched = False
    for current in range(1, len(rows)):
        row = rows[current]
        ratio = conversions.get(row["date"])
        if ratio is None or row.get("split") is not None:
            continue
        # Only apply exchange conversions to quotes that still use their original units.
        if .85 <= float(row["close"]) * ratio / float(rows[current - 1]["close"]) <= 1.15:
            rows[current] = {**row, "split": ratio, "split_round_up": 0}
            matched = True
    return rows, matched


class DailyMarket:
    def __init__(self, rows: dict[str, list[dict]], *, source=None, benchmark: str | None = None,
                 revisions=None, max_symbols: int | None = 12):
        self.symbols = validate_symbols(rows, max_symbols=max_symbols)
        self.frames = {symbol: _normalize(rows[symbol]) for symbol in self.symbols}
        self.bars = {symbol: frame.to_dict(orient="index") for symbol, frame in self.frames.items()}
        self.source = source if source is not None else {symbol: "provided" for symbol in self.symbols}
        self.revisions = revisions if revisions is not None else {}
        self.benchmark = benchmark or self.symbols[0]
        if self.benchmark not in self.frames:
            raise ValueError("相对价格基准必须在研究池中")
        self.calendar = sorted(set().union(*(frame.index for frame in self.frames.values())))
        self._returns = {}

    def factor_frame(self, symbol, as_of):
        from backend.core.factor.prices import adjust_factor_prices
        frame = adjust_factor_prices(self.frames[symbol].loc[:pd.Timestamp(as_of)])
        anchor = adjust_factor_prices(self.frames[self.benchmark].loc[:pd.Timestamp(as_of)])
        frame["benchmark_close"] = anchor["close"].reindex(frame.index)
        return frame

    def get_factor_input(self, symbols, as_of, lookback):
        values = {}
        for symbol in symbols:
            frame = self.frames[symbol].loc[:pd.Timestamp(as_of)]
            if not frame.empty and frame.index[-1] == pd.Timestamp(as_of):
                values[symbol] = frame["close"].tail(lookback).tolist()
        return values.get(symbols[0], []) if len(symbols) == 1 else values

    def open_return(self, symbol, entry, exit_day):
        cache_key = symbol, entry, exit_day
        if cache_key in self._returns:
            return self._returns[cache_key]
        frame = self.frames[symbol]
        if entry not in frame.index or exit_day not in frame.index:
            return None
        for day in (entry, exit_day):
            row = self.bars[symbol][day]
            if row["volume"] <= 0 or row.get("tradestatus") == 0:
                return None
        units, dividends = 1.0, 0.0
        for action in frame.loc[entry:exit_day].iloc[1:].itertuples():
            dividends += units * action.dividend
            units *= action.split
        result = (units * frame.at[exit_day, "open"] + dividends) / frame.at[entry, "open"] - 1
        self._returns[cache_key] = result
        return result

    def get_forward_returns(self, symbols, from_date, to_date):
        start, end = pd.Timestamp(from_date), pd.Timestamp(to_date)
        entry = next((d for d in self.calendar if d > start), None)
        if entry is None or entry >= end or end not in self.calendar:
            return {}
        return {symbol: value for symbol in symbols
                if (value := self.open_return(symbol, entry, end)) is not None}


class MarketLoader:
    def __init__(self, directory: Path | None = None):
        self.directory = directory if directory is not None else PROJECT / "data" / "factor_research" / "market"

    def __call__(self, symbols, *, refresh=False, end: date | None = None) -> DailyMarket:
        symbols = validate_symbols(symbols)
        now = datetime.now(EXCHANGE_TZ)
        latest = now.date() if now.time() >= time(15, 15) else now.date() - timedelta(days=1)
        latest_day = latest.isoformat()

        def load(symbol):
            key = (str(self.directory.resolve()), symbol)
            with _MARKET_LOCKS_GUARD:
                lock = _MARKET_LOCKS.setdefault(key, Lock())
            with lock:
                return load_locked(symbol)

        def load_locked(symbol):
            path = self.directory / f"{symbol}.json"
            cached = json.loads(path.read_text(encoding="utf-8")) if path.exists() else None
            revision_path = self.directory / "revisions" / f"{symbol}.json"
            revision_state = json.loads(revision_path.read_text(encoding="utf-8")) if revision_path.exists() else {}
            rows = [r for r in cached["rows"] if r["date"] <= latest_day] if cached else []
            source = cached["source"] if cached else ""
            revisions = revision_state.get("revisions", [])
            prior_revision_count = len(revisions)
            changed_cache = False
            if refresh or not rows or (end is not None and rows[-1]["date"] < end.isoformat()):
                incoming = [r for r in fetch_bars(symbol) if r["date"] <= latest_day]
                _normalize(incoming)
                if rows:
                    original = {row["date"]: row for row in rows}
                    newest = rows[-1]["date"]
                    for row in incoming:
                        day = row["date"]
                        before = original.get(day)
                        updated = {**(before or {}), **row}
                        changed = before is None or any(float(before[key]) != float(row[key]) for key in BAR_FIELDS)
                        if before is not None and changed and source != "sina_unadjusted":
                            raise ValueError(f"{symbol} 不同来源历史行情不一致，需核对后再更新")
                        if changed and day <= newest:
                            revisions.append({"sequence": len(revisions) + 1, "date": day,
                                              "before": before, "after": updated})
                        original[day] = updated
                    rows = [original[day] for day in sorted(original)]
                    source = source if source == "sina_unadjusted" else source + "+sina_unadjusted"
                else:
                    rows, source = incoming, "sina_unadjusted"
                changed_cache = True
                self.directory.mkdir(parents=True, exist_ok=True)
                _atomic_cache(path, {"rows": rows, "source": source})
            execution_path = self.directory / "execution" / f"{symbol}.json"
            if rows and asset_type(symbol) == "stock" and execution_path.is_file():
                execution = json.loads(execution_path.read_text(encoding="utf-8"))
                if execution["source"] == EXECUTION_SOURCE and execution["symbol"] == symbol:
                    rows, matched = _with_execution_snapshot(rows, execution["rows"], latest_day)
                    if matched:
                        source += f"+{EXECUTION_SOURCE}_derived_limits"
            action_path = self.directory / "actions" / f"{symbol}.json"
            if rows and asset_type(symbol) == "etf" and action_path.is_file():
                actions = json.loads(action_path.read_text(encoding="utf-8"))
                if actions["source"] == ETF_ACTION_SOURCE and actions["symbol"] == symbol:
                    rows, matched = _with_etf_actions(rows, actions["rows"])
                    if matched:
                        source += f"+{ETF_ACTION_SOURCE}"
            if symbol in DATED_ETF_CONVERSIONS:
                rows, matched = _with_dated_conversions(rows, DATED_ETF_CONVERSIONS[symbol])
                if matched:
                    source += "+dated_exchange_action"
            previous_effective = revision_state.get("effective_rows")
            if previous_effective is not None:
                previous = {row["date"]: row for row in previous_effective}
                newest = previous_effective[-1]["date"] if previous_effective else ""
                new_revisions = {revision["date"]: revision for revision in revisions[prior_revision_count:]}
                fields = (*BAR_FIELDS, *OPTIONAL_FIELDS, "dividend_pay_date", "published")
                def value(row, key):
                    default = 1 if key == "split" else 0 if key == "dividend" else None
                    result = row.get(key, default)
                    return float(result) if result is not None and key not in ("published", "dividend_pay_date") else result
                for row in rows:
                    before = previous.get(row["date"])
                    if row["date"] <= newest and (before is None or any(value(before, k) != value(row, k) for k in fields)):
                        revision = new_revisions.get(row["date"])
                        if revision is None:
                            revision = {"sequence": len(revisions) + 1, "date": row["date"]}
                            revisions.append(revision)
                        revision.update(before=before, after=row.copy())
                        changed_cache = True
            if rows and (changed_cache or previous_effective is None):
                revision_path.parent.mkdir(parents=True, exist_ok=True)
                _atomic_cache(revision_path, {"revisions": revisions, "effective_rows": rows})
            return symbol, rows, source, revisions

        with ThreadPoolExecutor(max_workers=min(len(symbols), 6)) as pool:
            loaded = list(pool.map(load, symbols))
        return DailyMarket(
            {symbol: rows for symbol, rows, _, _ in loaded},
            source={symbol: source for symbol, _, source, _ in loaded},
            revisions={symbol: revisions for symbol, _, _, revisions in loaded},
        )


def _atomic_cache(path: Path, data):
    with NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as handle:
        temporary = Path(handle.name)
        try:
            json.dump(data, handle, ensure_ascii=False, allow_nan=False)
        except Exception:
            handle.close()
            temporary.unlink()
            raise
    try:
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)
