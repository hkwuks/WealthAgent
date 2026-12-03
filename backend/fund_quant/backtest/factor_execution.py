"""One dated simulated execution path for factor backtests and forward tracking."""
from __future__ import annotations

from decimal import Decimal, ROUND_HALF_UP
from math import ceil, floor, isfinite

from backend.core.backtest import BacktestEngine
from backend.core.strategy import TargetWeights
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


def _venue_limit(symbol, row, reference, sell, *, dated_etf_limits=False):
    upper, lower = (row.get("limit_up"), row.get("limit_down"))
    # Explicit inputs keep precedence. The local snapshot estimates both edges from dated source data.
    if not any(edge is not None and isfinite(edge) and edge > 0 for edge in (upper, lower)):
        upper, lower = row.get("derived_limit_up"), row.get("derived_limit_down")
    known_up = upper is not None and isfinite(upper) and upper > 0
    known_down = lower is not None and isfinite(lower) and lower > 0
    opening = row["open"]
    if (known_up and opening > upper) or (known_down and opening < lower):
        return True
    if sell and known_down:
        return opening <= lower
    if not sell and known_up:
        return opening >= upper
    if reference is None or reference <= 0:
        return True
    if dated_etf_limits and asset_type(symbol) == "etf":
        fraction = row.get("limit_fraction")
        limit_fraction = Decimal(str(fraction if fraction is not None and isfinite(fraction) else .10))
        limit = Decimal(str(reference)) * (1 - limit_fraction if sell else 1 + limit_fraction)
        edge = float(limit.quantize(Decimal(".001"), rounding=ROUND_HALF_UP))
        return opening <= edge if sell else opening >= edge
    # A conservative price guard when instrument-specific daily limits are absent.
    buffer = 0.0985 if asset_type(symbol) == "etf" else 0.0485
    move = opening / reference - 1
    return move <= -buffer if sell else move >= buffer


def _apply_actions(account, stamp, rows):
    receivables = account.get("dividend_receivables", {})
    for symbol, units in list(account["positions"].items()):
        row = rows[symbol]
        if row is None:
            continue
        if row["dividend"]:
            tax = 0.2 if asset_type(symbol) == "stock" else 0
            cash = round(units * row["dividend"] * (1 - tax), 2)
            pay_date = row.get("dividend_pay_date")
            if pay_date and pay_date > stamp:
                receivables[pay_date] = round(receivables.get(pay_date, 0) + cash, 2)
                account["dividend_receivables"] = receivables
            else:
                account["cash"] = round(account["cash"] + cash, 2)
            account["dividends"] += cash
        if row["split"] != 1:
            if row.get("split_round_up") == 1:
                account["positions"][symbol] = ceil(units * Decimal(str(row["split"])))
            else:
                account["positions"][symbol] = floor(units * row["split"] + 1e-8)
    for day in [day for day in receivables if day <= stamp]:
        account["cash"] = round(account["cash"] + receivables.pop(day), 2)


def _trade(account, day, rows, references, config):
    pending = account["pending"]
    targets = pending["weights"]
    retry: set[str] = set()
    retry_targets = config.get("retry_targets", False)
    active = set(pending["sales"]) if pending["attempts"] else set(rows) - set(pending.get("preserve", ()))
    adjusted = {symbol: (value - row["dividend"]) / row["split"]
                for symbol, row in rows.items() if row is not None and (value := references.get(symbol)) is not None}
    sizing = {}
    for symbol, row in rows.items():
        if row is not None:
            reference = adjusted.get(symbol, row["open"]) if config.get("reference_sizing") else row["open"]
            sizing[symbol] = reference if reference > 0 else row["open"]
        elif symbol in account["marked"]:
            sizing[symbol] = account["marked"][symbol]
    accrued = sum(account.get("dividend_receivables", {}).values()) if config.get("reference_sizing") else 0
    value = account["cash"] + accrued + sum(units * sizing[symbol] for symbol, units in account["positions"].items())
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
            if (units and not weight) or (retry_targets and (units or weight)):
                retry.add(symbol)
            desired[symbol] = units
        else:
            desired[symbol] = floor(value * weight / sizing[symbol] / lot) * lot

    for sell in (True, False):
        for symbol, row in rows.items():
            before = account["positions"].get(symbol, 0)
            if not sell and pending["attempts"] and not retry_targets:
                continue
            quantity = before - desired[symbol] if sell else desired[symbol] - before
            if sell and config.get("reference_sizing") and desired[symbol]:
                lot = lot_sizes[symbol]
                quantity = quantity // lot * lot
            if quantity <= 0:
                continue
            ref = adjusted.get(symbol)
            if row.get("tradestatus") == 0:
                reason = "suspended"
            elif row["volume"] <= 0:
                reason = "zero_volume"
            elif _venue_limit(symbol, row, ref, sell, dated_etf_limits=config.get("dated_etf_limits", False)):
                reason = "price_limit_or_guard"
            else:
                reason = None
            if reason:
                account["blocked"].append(dict(day=day, signal=pending["signal"], symbol=symbol, reason=reason))
                if sell or retry_targets:
                    retry.add(symbol)
                continue
            price = row["open"] * (1 - config["slippage"] if sell else 1 + config["slippage"])
            amount = round(quantity * price, 2)
            fee = order_fee(symbol, day, amount, sell, config)
            if not sell:
                lot = lot_sizes[symbol]
                quantity = min(quantity // lot, floor(account["cash"] / price / lot)) * lot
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
    return retry


def step(account, market, day, config, weights, *, rows=None):
    """Execute the preceding signal, value today's book, then queue today's signal."""
    stamp = day.date().isoformat()
    if account["last_day"] is not None and stamp <= account["last_day"]:
        return
    rows = rows or {symbol: market.bars[symbol].get(day) for symbol in market.symbols}
    BacktestEngine.advance_session(
        lambda: _settle_session(account, market, day, stamp, config, rows),
        lambda targets: queue_targets(account, stamp, targets),
        weights,
    )


def queue_targets(account, stamp, targets):
    target = targets if isinstance(targets, TargetWeights) else TargetWeights(targets)
    account["pending"] = dict(signal=stamp, weights=target.weights, attempts=0, preserve=target.preserve)


def _settle_session(account, market, day, stamp, config, rows):
    references = account["marked"].copy()
    if account["last_day"] is None:
        for symbol in market.symbols:
            close = market.frames[symbol]["close"]
            i = close.index.searchsorted(day) - 1
            if i >= 0:
                references[symbol] = float(close.iat[i])
    _apply_actions(account, stamp, rows)
    if account["pending"] is not None:
        retry = _trade(account, stamp, rows, references, config)
        account["pending"]["attempts"] += 1
        if not retry or account["pending"]["attempts"] >= 5:
            account["pending"] = None
        else:
            account["pending"]["sales"] = sorted(retry)
    account["marked"].update((symbol, r["close"]) for symbol, r in rows.items()
                             if r is not None and r["volume"] > 0 and r.get("tradestatus") != 0)
    equity = account["cash"] + sum(account.get("dividend_receivables", {}).values())
    exit_estimate = 0.0
    for symbol, units in account["positions"].items():
        mark = account["marked"][symbol] * units
        if config.get("liquidation_at") in (None, stamp):
            gross = mark * (1 - config["slippage"])
            fee = order_fee(symbol, stamp, gross, True, config)
            exit_estimate += mark - gross + fee
            mark = gross - fee
        equity += mark
    if config.get("liquidation_at") == stamp:
        account["estimated_exit_cost"] = round(exit_estimate, 2)
    account["curve"].append(dict(date=stamp, equity=round(equity, 2), cash=account["cash"]))
    account["last_day"] = stamp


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
