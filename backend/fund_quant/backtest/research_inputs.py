"""Shared input normalization and accounting for public research replays."""
from datetime import date
from decimal import Decimal, ROUND_HALF_UP

from .factor_execution import order_fee

CAPITAL = 50_000

COST = {"commission": .0003, "minimum_fee": 5, "slippage": .0001}

LOT = 100

CENT = Decimal(".01")

TICK = Decimal(".001")

def money(amount):
    return amount.quantize(CENT, rounding=ROUND_HALF_UP)

def quote_rows(rows):
    table = {}
    for row in rows:
        day = date.fromisoformat(row["date"]).isoformat()
        numbers = {key: Decimal(str(row[key])) for key in ("open", "high", "low", "close", "volume")}
        lo, hi = numbers["low"], numbers["high"]
        if day in table or not (0 < lo <= numbers["open"] <= hi and lo <= numbers["close"] <= hi
                                and numbers["volume"] >= 0):
            raise ValueError(f"Invalid or duplicate market quote on {day}.")
        table[day] = numbers
    return table

def account_step(account, weights, day, quotes, previous, distributions, rebalance, *, cost=COST):
    holdings = account["holdings"]
    cash = Decimal(account["cash"])
    due = {stamp: Decimal(value) for stamp, value in account["due"].items()}
    references = {symbol: Decimal(previous[symbol]) for symbol in weights}
    for symbol in weights:
        for pay, per_share in distributions.get(symbol, ()):
            references[symbol] -= per_share
            due[pay] = due.get(pay, Decimal(0)) + money(holdings.get(symbol, 0) * per_share)
    for pay in sorted(due):
        if pay <= day:
            cash += due.pop(pay)
    accrued = sum(due.values(), Decimal(0))
    fills, blocked = [], set()
    total_fees = Decimal(account["fees"])
    if rebalance or account["pending"]:
        equity = cash + accrued + sum(units * references[s] for s, units in holdings.items())
        chosen = weights if rebalance else account["pending"]
        targets = {s: int(equity * Decimal(weights[s]) / (LOT * references[s])) * LOT
                   for s in chosen}
        for side in ("sell", "buy"):
            for symbol in sorted(targets, key=tuple(weights).index):
                current = holdings.get(symbol, 0)
                units = (targets[symbol] - current) if side == "buy" else (current - targets[symbol])
                if side == "buy":
                    units = units // LOT * LOT
                if units <= 0:
                    continue
                raw = quotes[symbol]["open"]
                multiplier = Decimal("1.10") if side == "buy" else Decimal(".90")
                limit = (references[symbol] * multiplier).quantize(TICK, rounding=ROUND_HALF_UP)
                if (raw >= limit if side == "buy" else raw <= limit):
                    blocked.add(symbol)
                    continue
                slip = Decimal(str(cost["slippage"]))
                price = raw * (1 + slip if side == "buy" else 1 - slip)
                while units:
                    gross = money(units * price)
                    fee = Decimal(str(order_fee(symbol, day, float(gross), side == "sell", cost)))
                    if side == "sell" or gross + fee <= cash:
                        break
                    units -= LOT
                if units:
                    cash += (gross - fee) if side == "sell" else -(gross + fee)
                    remaining = current + units if side == "buy" else current - units
                    if remaining:
                        holdings[symbol] = remaining
                    else:
                        holdings.pop(symbol, None)
                    total_fees += fee
                    fills.append({"symbol": symbol, "side": side, "units": units, "gross": str(gross),
                                  "fee": str(money(fee)), "price": str(price)})
    equity = money(cash + accrued + sum(units * quotes[s]["close"] for s, units in holdings.items()))
    peak = max(Decimal(account["peak"]), equity)
    drawdown = max(Decimal(account["drawdown"]), 1 - equity / peak)
    account.update(cash=str(money(cash)), due={d: str(v) for d, v in due.items()},
                   fees=str(money(total_fees)), equity=str(equity), peak=str(peak),
                   drawdown=str(drawdown), pending=sorted(blocked))
    return fills
