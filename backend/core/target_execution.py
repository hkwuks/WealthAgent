"""Target-weight order execution shared by backtests and simulated tracking."""
from math import floor
from copy import deepcopy


class DailyVolumeExceeded(ValueError):
    """The completed day disproves a provisional opening-price fill."""


class AmbiguousBuyPriority(ValueError):
    """Insufficient cash for multiple buys without an explicit ordering."""


def trade_targets(account, day, rows, references, config, *, order_fee, venue_limit, lot_size, liquidity_window=None):
    if liquidity_window is not None and (not isinstance(liquidity_window, str) or not liquidity_window):
        raise ValueError("成交量周期标识无效")
    if liquidity_window is not None and any(
        fill["day"] == day and fill["symbol"] in rows and "liquidity_window" not in fill
        for fill in account["fills"]
    ):
        raise ValueError("同一证券同日不能混合未知周期的成交量")
    pending = account["pending"]
    targets = pending["weights"]
    priority = pending.get("priority", ())
    snapshot = deepcopy(account) if not priority else None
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
    lot_sizes = {symbol: lot_size(symbol) for symbol in rows}
    desired = {}
    sale_blocked = False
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
            if units and units * sizing.get(symbol, 0) > value * weight:
                sale_blocked = True
            desired[symbol] = units
        else:
            desired[symbol] = floor(value * weight / sizing[symbol] / lot) * lot

    for sell in (True, False):
        if not sell and not priority:
            costs = []
            for symbol, row in rows.items():
                if row is None or (pending["attempts"] and not retry_targets):
                    continue
                quantity = desired[symbol] - account["positions"].get(symbol, 0)
                quantity = quantity // lot_sizes[symbol] * lot_sizes[symbol]
                ref = adjusted.get(symbol)
                price = row["open"] * (1 + config["slippage"])
                if (quantity <= 0 or row.get("tradestatus") == 0 or row["volume"] <= 0
                        or venue_limit(symbol, row, ref, False, dated_etf_limits=config.get("dated_etf_limits", False))
                        or venue_limit(symbol, {**row, "open": price}, ref, False,
                                       dated_etf_limits=config.get("dated_etf_limits", False))):
                    continue
                amount = round(quantity * price, 2)
                costs.append(amount + order_fee(symbol, day, amount, False, config))
            if len(costs) > 1 and sum(costs) > account["cash"] + 1e-9:
                account.clear()
                account.update(snapshot)
                raise AmbiguousBuyPriority("多笔买入资金不足且策略未指定优先级，模拟暂停并保留原账本")
        order = sorted(rows) if sell or not priority else list(priority) + sorted(set(rows) - set(priority))
        for symbol in order:
            if symbol not in rows:
                continue
            row = rows[symbol]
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
            elif (venue_limit(symbol, row, ref, sell, dated_etf_limits=config.get("dated_etf_limits", False))
                  or venue_limit(symbol, {**row, "open": row["open"] * (
                      1 - config["slippage"] if sell else 1 + config["slippage"])},
                      ref, sell, dated_etf_limits=config.get("dated_etf_limits", False))):
                reason = "price_limit_or_guard"
            else:
                reason = None
            if reason:
                account["blocked"].append(dict(day=day, signal=pending["signal"], symbol=symbol, reason=reason))
                if sell:
                    sale_blocked = True
                if sell or retry_targets:
                    retry.add(symbol)
                continue
            price = row["open"] * (1 - config["slippage"] if sell else 1 + config["slippage"])
            amount = round(quantity * price, 2)
            fee = order_fee(symbol, day, amount, sell, config)
            if not sell:
                requested = quantity
                lot = lot_sizes[symbol]
                quantity = min(quantity // lot, floor(account["cash"] / price / lot)) * lot
                while quantity > 0:
                    amount = round(quantity * price, 2)
                    fee = order_fee(symbol, day, amount, False, config)
                    if amount + fee <= account["cash"]:
                        break
                    quantity -= lot
                if retry_targets and sale_blocked and quantity < requested:
                    retry.add(symbol)
                if not quantity:
                    account["blocked"].append(dict(day=day, signal=pending["signal"], symbol=symbol,
                                                   reason="cash_or_lot"))
                    continue
            same_day = [fill for fill in account["fills"] if fill["day"] == day and fill["symbol"] == symbol]
            already_filled = sum(fill["quantity"] for fill in same_day
                                 if liquidity_window is None or fill["liquidity_window"] == liquidity_window)
            if already_filled + quantity > row["volume"]:
                raise DailyVolumeExceeded(f"{day} {symbol} 模拟成交超过行情周期总成交量，结果不可用")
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
            if liquidity_window is not None:
                account["fills"][-1]["liquidity_window"] = liquidity_window
    return retry
