"""One dated simulated execution path for factor backtests and forward tracking."""
from __future__ import annotations

from math import floor, isfinite

from ..factors.research_data import asset_type


def new_account(capital):
    return dict(initial=capital, cash=capital, positions={}, marked={}, pending=None,
                fills=[], blocked=[], curve=[], dividends=0.0, last_day=None)


def order_fee(symbol, day, amount, sell, config):
    total = round(max(config["minimum_fee"], amount * config["commission"]), 2)
    if asset_type(symbol) == "stock":
        total += round(amount * (0.00002 if day < "2022-04-29" else 0.00001), 2)
        if sell:
            total += round(amount * (0.001 if day < "2023-08-28" else 0.0005), 2)
    return round(total, 2)


def _venue_limit(symbol, row, reference, sell):
    edge = row.get("limit_down" if sell else "limit_up")
    if edge is not None and isfinite(edge) and edge > 0:
        return row["open"] <= edge if sell else row["open"] >= edge
    if reference is None or reference <= 0:
        return True
    # A conservative price guard when instrument-specific daily limits are absent.
    buffer = 0.0985 if asset_type(symbol) == "etf" else 0.0485
    move = row["open"] / reference - 1
    return move <= -buffer if sell else move >= buffer


def _apply_actions(account, rows):
    for symbol, units in list(account["positions"].items()):
        row = rows[symbol]
        if row is None:
            continue
        if row["dividend"]:
            tax = 0.2 if asset_type(symbol) == "stock" else 0
            cash = round(units * row["dividend"] * (1 - tax), 2)
            account["cash"] += cash
            account["dividends"] += cash
        if row["split"] != 1:
            account["positions"][symbol] = floor(units * row["split"] + 1e-8)


def _trade(account, day, rows, references, config):
    pending = account["pending"]
    targets = pending["weights"]
    retry_sales: set[str] = set()
    active = set(pending["sales"]) if pending["attempts"] else set(rows)
    value = account["cash"] + sum(
        units * (rows[symbol]["open"] if rows[symbol] else account["marked"][symbol])
        for symbol, units in account["positions"].items())
    lot_sizes = {symbol: 200 if symbol.startswith("688") else 100 for symbol in rows}
    desired = {}
    for symbol, row in rows.items():
        lot = lot_sizes[symbol]
        units = account["positions"].get(symbol, 0)
        weight = targets.get(symbol, 0)
        if symbol not in active:
            desired[symbol] = units
            continue
        if row is None:
            if units or weight:
                account["blocked"].append(dict(day=day, signal=pending["signal"], symbol=symbol, reason="missing_bar"))
            if units and not weight:
                retry_sales.add(symbol)
            desired[symbol] = units
        else:
            desired[symbol] = floor(value * weight / row["open"] / lot) * lot

    for sell in (True, False):
        for symbol, row in rows.items():
            before = account["positions"].get(symbol, 0)
            if not sell and pending["attempts"]:
                continue
            quantity = before - desired[symbol] if sell else desired[symbol] - before
            if quantity <= 0:
                continue
            ref = references.get(symbol)
            if ref is not None:
                ref = (ref - row["dividend"]) / row["split"]
            if row["volume"] <= 0 or _venue_limit(symbol, row, ref, sell):
                reason = "zero_volume" if row["volume"] <= 0 else "price_limit_or_guard"
                account["blocked"].append(dict(day=day, signal=pending["signal"], symbol=symbol, reason=reason))
                if sell:
                    retry_sales.add(symbol)
                continue
            price = row["open"] * (1 - config["slippage"] if sell else 1 + config["slippage"])
            amount = round(quantity * price, 2)
            fee = order_fee(symbol, day, amount, sell, config)
            if not sell:
                lot = lot_sizes[symbol]
                quantity = min(quantity, floor(account["cash"] / price / lot) * lot)
                while quantity > 0:
                    amount = round(quantity * price, 2)
                    fee = order_fee(symbol, day, amount, False, config)
                    if amount + fee <= account["cash"]:
                        break
                    quantity -= lot
                if not quantity:
                    account["blocked"].append(dict(day=day, signal=pending["signal"], symbol=symbol,
                                                   reason="cash_or_lot"))
                    continue
            cash_change = amount - fee if sell else -amount - fee
            account["cash"] = round(account["cash"] + cash_change, 2)
            remaining = before - quantity if sell else before + quantity
            if remaining:
                account["positions"][symbol] = remaining
            else:
                account["positions"].pop(symbol, None)
            account["fills"].append(dict(day=day, signal=pending["signal"], symbol=symbol,
                                         side="sell" if sell else "buy", quantity=quantity,
                                         quote=row["open"], price=price, cost=fee, amount=amount,
                                         slippage=round(abs(amount - row["open"] * quantity), 2)))
    return retry_sales


def step(account, market, day, config, weights, *, rows=None):
    """Execute the preceding signal, value today's book, then queue today's signal."""
    stamp = day.date().isoformat()
    if account["last_day"] is not None and stamp <= account["last_day"]:
        return
    rows = rows or {symbol: market.bars[symbol].get(day) for symbol in market.symbols}
    references = account["marked"].copy()
    if account["last_day"] is None:
        for symbol in market.symbols:
            close = market.frames[symbol]["close"]
            i = close.index.searchsorted(day) - 1
            if i >= 0:
                references[symbol] = float(close.iat[i])
    _apply_actions(account, rows)
    if account["pending"] is not None:
        retry = _trade(account, stamp, rows, references, config)
        account["pending"]["attempts"] += 1
        if not retry or account["pending"]["attempts"] >= 5:
            account["pending"] = None
        else:
            account["pending"]["sales"] = sorted(retry)
    account["marked"].update((symbol, r["close"]) for symbol, r in rows.items() if r is not None and r["volume"] > 0)
    equity = account["cash"]
    for symbol, units in account["positions"].items():
        mark = account["marked"][symbol] * units * (1 - config["slippage"])
        equity += mark - order_fee(symbol, stamp, mark, True, config)
    account["curve"].append(dict(date=stamp, equity=round(equity, 2), cash=account["cash"]))
    account["last_day"] = stamp
    if weights is not None:
        account["pending"] = dict(signal=stamp, weights=weights, attempts=0)


def metrics(account):
    initial, peak, drawdown = account["initial"], account["initial"], 0.0
    for point in account["curve"]:
        peak = max(peak, point["equity"])
        drawdown = max(drawdown, 1 - point["equity"] / peak)
    equity = account["curve"][-1]["equity"] if account["curve"] else initial
    fills = account["fills"]
    return dict(equity=equity, net_return=equity / initial - 1, max_drawdown=drawdown,
                cost=round(sum(f["cost"] + f["slippage"] for f in fills), 2),
                turnover=sum(f["amount"] for f in fills) / initial, fills=fills,
                blocked=account["blocked"], curve=account["curve"])
