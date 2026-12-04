"""Shared validation for batch snapshots and dated index closes."""
from datetime import date, datetime, timedelta, timezone
from math import isfinite
import re

import aiohttp


TENCENT_BATCH_SIZE = 40


def market_date(value) -> date | None:
    digits = re.match(r"^(\d{4})[-/]?(\d{2})[-/]?(\d{2})", str(value))
    if digits:
        try:
            return date(*map(int, digits.groups()))
        except ValueError:
            pass
    return None


def positive_price(value) -> float | None:
    try:
        price = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return price if price > 0 and isfinite(price) else None


def dated_close_quote(code, name, observations, source):
    today = datetime.now(timezone(timedelta(hours=8))).date()
    prices = {}
    for day, value in observations:
        price = positive_price(value)
        if day and day <= today and price is not None:
            prices[day] = price
    if len(prices) < 2:
        return None
    previous, latest = sorted(prices)[-2:]
    if latest < today - timedelta(days=7):
        return None
    return {
        "code": code, "name": name, "price": prices[latest],
        "change": round(prices[latest] - prices[previous], 4),
        "change_percent": round((prices[latest] / prices[previous] - 1) * 100, 4),
        "source": source, "quote_date": latest.isoformat(), "quote_type": "close",
    }


def tencent_quote(symbol, code, parts):
    if len(parts) < 33:
        return None
    # The provider's returned code omits the exchange prefix.
    expected = symbol[2:]
    price, previous = positive_price(parts[3]), positive_price(parts[4])
    day = market_date(parts[30])
    today = datetime.now(timezone(timedelta(hours=8))).date()
    if (
        parts[2].lstrip(".").upper() != expected.lstrip(".").upper()
        or price is None or previous is None or day is None
        or not today - timedelta(days=7) <= day <= today
    ):
        return None
    return {
        "code": code, "name": parts[1], "price": price, "previous_close": previous,
        "change": round(price - previous, 4),
        "change_percent": round((price / previous - 1) * 100, 4),
        "source": "tencent", "quote_date": day.isoformat(),
    }


def is_tencent_quote_symbol(symbol):
    return re.fullmatch(r"(?:sh|sz|bj|hk|us|de|fr|uk|kr|tw|in)\.?[A-Za-z0-9]+", symbol) is not None


async def fetch_tencent_quotes(request, symbols):
    symbols = list(dict.fromkeys(symbol for symbol in symbols if is_tencent_quote_symbol(symbol)))
    rows = {}
    for start in range(0, len(symbols), TENCENT_BATCH_SIZE):
        batch = ",".join(symbols[start:start + TENCENT_BATCH_SIZE])
        content = await request(
            "GET", f"https://qt.gtimg.cn/q={batch}", max_retries=1,
            timeout=aiohttp.ClientTimeout(total=4),
        )
        for symbol, body in re.findall(r'v_([\w.]+)="([^"]*)"', content or ""):
            rows[symbol] = body.split("~")
    return rows
