import csv
import json

import pandas as pd

from backend.fund_quant.backtest.factor_execution import _venue_limit, new_account, step
from backend.fund_quant.factors.research_data import MarketLoader
from backend.fund_quant.factors.research_evaluation import settings
from scripts.prepare_factor_etf_actions import prepare as prepare_etf_actions
from scripts.prepare_factor_execution import prepare


def test_default_loader_joins_verified_mainboard_execution_fields(tmp_path):
    symbol = "600036"
    dates = [d.date().isoformat() for d in pd.bdate_range("2026-06-23", "2026-07-09")]
    calendar = tmp_path / "calendar.csv"
    calendar.write_text("day\n" + "\n".join(dates), encoding="utf-8")
    rows = []
    side = []
    for day in dates:
        status = int(day != "2026-07-07")
        price = 10.75 if day in ("2026-07-03", "2026-07-06", "2026-07-09") else 10
        close = 10 if day == "2026-07-03" else price
        raw = dict(open=price, high=price, low=min(price, close), close=close, volume=10000 * status)
        extended = {**raw, "open": 10.50, "low": 10.50} if day == "2026-07-09" else raw
        side.append(dict(day=day, symbol=symbol, list_date=dates[0], delist_date="", preclose=10,
                         amount=raw["volume"] * price, tradestatus=status, isST=int(day >= "2026-07-03"),
                         **extended))
        if status:
            rows.append(dict(date=day, **raw))
    quotes = tmp_path / "quotes.csv"
    with quotes.open("w", encoding="utf-8", newline="") as file:
        writer = csv.DictWriter(file, fieldnames=list(side[0]))
        writer.writeheader()
        writer.writerows(side)

    market_dir = tmp_path / "market"
    market_dir.mkdir()
    base = market_dir / f"{symbol}.json"
    raw_cache = json.dumps({"source": "sina_unadjusted", "rows": rows})
    base.write_text(raw_cache, encoding="utf-8")
    load = MarketLoader(market_dir)
    unverified = load([symbol])
    assert prepare(quotes, calendar, market_dir, [symbol]) == len(dates)
    verified = load([symbol])

    signal, entry, suspended = map(pd.Timestamp, ("2026-07-03", "2026-07-06", "2026-07-07"))
    bars = verified.bars[symbol]
    assert verified.source[symbol] == "sina_unadjusted+free_data_v0_mainboard_derived_limits"
    assert base.read_text(encoding="utf-8") == raw_cache
    assert pd.isna(bars[pd.Timestamp(dates[0])]["derived_limit_up"])
    assert pd.isna(bars[pd.Timestamp("2026-07-09")]["derived_limit_up"])
    assert bars[signal]["derived_limit_up"] == 10.50
    assert bars[entry]["derived_limit_up"] == 11.00
    assert bars[entry]["derived_limit_down"] == 9.00
    assert bars[entry]["is_st"] == 1
    assert bars[entry]["amount"] == 107500
    assert _venue_limit(symbol, {**bars[entry], "limit_up": 10.75}, 10, False)
    assert not _venue_limit(symbol, bars[entry], 10, False)

    cfg = settings({"symbols": [symbol]})
    baseline, enriched = new_account(cfg["initial"]), new_account(cfg["initial"])
    for account, market in ((baseline, unverified), (enriched, verified)):
        step(account, market, signal, cfg, {symbol: 1})
        step(account, market, entry, cfg, {})
    assert baseline["blocked"][0]["reason"] == "price_limit_or_guard"
    assert [fill["side"] for fill in enriched["fills"]] == ["buy"]
    step(enriched, verified, suspended, cfg, None)
    assert enriched["blocked"][-1]["reason"] == "suspended"
    assert verified.open_return(symbol, entry, suspended) is None


def _etf_data(tmp_path, symbol, days, dividends, splits):
    rows = [dict(date=day, open=price, high=price, low=price, close=price, volume=1_000)
            for day, price in days]
    raw = tmp_path / f"{symbol}.json"
    raw.write_text(json.dumps({"source": "sina_unadjusted", "rows": rows}), encoding="utf-8")
    research = tmp_path / "verified.json"
    research.write_text(json.dumps({"assets": {symbol: {"bars": rows, "dividends": dividends, "splits": splits}}}),
                        encoding="utf-8")
    assert prepare_etf_actions([research], tmp_path) == {symbol: 1}
    return raw, rows


def test_etf_dividends_are_equity_on_ex_date_and_cash_on_payment(tmp_path):
    raw, rows = _etf_data(tmp_path, "510300", [("2024-01-02", 10), ("2024-01-03", 9.5),
                                               ("2024-01-04", 9.5), ("2024-01-05", 9.5)],
                          [["2024-01-03", "2024-01-05", ".50"]], {})
    market = MarketLoader(tmp_path)(["510300"])
    assert market.source["510300"] == "sina_unadjusted+verified_etf_actions_20261202"
    cfg = settings({"symbols": ["510300"]})
    account = new_account(1000)
    account.update(cash=0, positions={"510300": 100})

    first, ex, exit_day, pay = market.calendar
    step(account, market, first, cfg, None)
    step(account, market, ex, cfg, {})
    assert account["cash"] == 0
    assert account["dividend_receivables"] == {"2024-01-05": 50}
    assert account["curve"][-1]["equity"] > 990
    step(account, market, exit_day, cfg, None)
    assert account["positions"] == {}
    before_pay = account["cash"]
    step(account, market, pay, cfg, None)
    step(account, market, pay, cfg, None)
    assert account["cash"] == before_pay + 50

    assert "dividend" not in json.loads(raw.read_text(encoding="utf-8"))["rows"][1]
    rows[1]["dividend"] = .4
    raw.write_text(json.dumps({"source": "provided", "rows": rows}), encoding="utf-8")
    explicit = MarketLoader(tmp_path)(["510300"])
    assert explicit.bars["510300"][ex]["dividend"] == .4
    assert explicit.source["510300"] == "provided"


def test_verified_510500_split_rounds_up_and_buys_only_whole_lots(tmp_path):
    _etf_data(tmp_path, "510500", [("2022-08-26", 9), ("2022-08-29", 7.86), ("2022-08-30", 7.86)],
              [], {"2022-08-29": "1.14539"})
    market = MarketLoader(tmp_path)(["510500"])
    cfg = settings({"symbols": ["510500"]})
    account = new_account(700)
    account["positions"]["510500"] = 100
    before, effective, following = market.calendar
    step(account, market, before, cfg, {"510500": 1})
    step(account, market, effective, cfg, {})
    assert account["positions"]["510500"] == 115
    assert account["fills"] == []
    step(account, market, following, cfg, None)
    assert [fill["quantity"] for fill in account["fills"]] == [115]
    assert account["positions"] == {}
