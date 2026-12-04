"""Cash contributions and lot-aware allocation shared by research and tracking."""

from __future__ import annotations

from collections import Counter
from decimal import Decimal, ROUND_DOWN
from itertools import groupby
from math import ceil

from backend.core.strategy import TargetWeights

from .factor_execution import _apply_actions, new_account, order_fee, queue_targets, step

LOT = 100
RULES = ("proportional", "underweight", "threshold")


def opening_book(account, stamp, bars):
    book = {**account, "positions": account["positions"].copy(),
            "dividend_receivables": account.get("dividend_receivables", {}).copy()}
    _apply_actions(book, stamp, bars)
    return book


def planned_amount(symbol, stamp, units, price, sell, costs):
    if not units:
        return 0.0
    direction = -1 if sell else 1
    gross = round(units * price * (1 + direction * costs["slippage"]), 2)
    return gross + direction * order_fee(symbol, stamp, gross, sell, costs)


def planned_buys(stamp, holdings, cash, references, goals, costs, avoid=()):
    to_hold = holdings.copy()
    while True:
        choices = []
        for symbol, ref in references.items():
            if symbol in avoid:
                continue
            ordered = to_hold[symbol] - holdings[symbol]
            price = LOT * ref
            gap = goals[symbol] - to_hold[symbol] * ref
            improvement = gap**2 - (gap - price)**2
            extra = (planned_amount(symbol, stamp, ordered + LOT, ref, False, costs)
                     - planned_amount(symbol, stamp, ordered, ref, False, costs))
            if improvement > 0 and extra <= cash + 1e-8:
                choices.append((improvement, symbol, extra))
        if not choices:
            return to_hold
        _, symbol, extra = max(choices)
        to_hold[symbol] += LOT
        cash = round(cash - extra, 2)


def monthly_targets(account, stamp, bars, costs, threshold_mode, weights, threshold):
    book = opening_book(account, stamp, bars)
    refs = {s: (account["marked"][s] - row["dividend"]) / row["split"] for s, row in bars.items()}
    held = {s: book["positions"].get(s, 0) for s in refs}
    cash = book["cash"]
    equity = cash + sum(book["dividend_receivables"].values()) + sum(held[s] * refs[s] for s in refs)
    goals = {s: equity * weights[s] for s in refs}
    chosen = planned_buys(stamp, held, cash, refs, goals, costs)
    if threshold_mode:
        reduced = held.copy()
        proceeds = 0.0
        sold = set()
        for s, ref in refs.items():
            if chosen[s] * ref - goals[s] <= equity * threshold:
                continue
            while reduced[s] >= LOT:
                gap = reduced[s] * ref - goals[s]
                if gap <= max(LOT * ref / 2, equity * threshold):
                    break
                reduced[s] -= LOT
            units = held[s] - reduced[s]
            if units:
                sold.add(s)
                proceeds += planned_amount(s, stamp, units, ref, True, costs)
        if sold:
            alternative = planned_buys(stamp, reduced, cash + proceeds, refs, goals, costs, avoid=sold)
            current_error = sum((chosen[s] * refs[s] - goals[s])**2 for s in refs)
            sell_error = sum((alternative[s] * refs[s] - goals[s])**2 for s in refs)
            if sell_error < current_error:
                chosen = alternative
    if chosen == held:
        return None
    # Round target holdings in the order direction to keep buy increments whole after a split.
    targets = {}
    for s, units in chosen.items():
        if units == held[s]:
            continue
        lots = ceil(units / LOT) if units > held[s] else units // LOT
        targets[s] = (lots * LOT + 1e-6) * refs[s] / equity if lots else 0.0
    return TargetWeights(targets, tuple(s for s in refs if s not in targets))


def portion(amount, weight):
    return float((Decimal(str(amount)) * Decimal(str(weight))).quantize(Decimal(".01"), rounding=ROUND_DOWN))


def combined_start(day, previous, market, config, weights, initial):
    accounts = {}
    for symbol, weight in weights.items():
        account = new_account(portion(initial, weight))
        queue_targets(account, previous, {symbol: 1.0})
        step(account, market, day, {**config, "reference_sizing": False}, None,
             rows={symbol: market.bars[symbol].get(day)})
        accounts[symbol] = account
    return accounts


def pool_start(buckets, initial):
    account = new_account(initial)
    for bucket in buckets.values():
        account["positions"].update(bucket["positions"])
        account["marked"].update(bucket["marked"])
        account["fills"].extend(bucket["fills"])
        account["blocked"].extend(bucket["blocked"])
    account["last_day"] = next(iter(buckets.values()))["last_day"]
    account["cash"] = round(sum(bucket["cash"] for bucket in buckets.values()), 2)
    return account


def snapshot(accounts, mark, day, symbols):
    cash = sum(account["cash"] for account in accounts.values())
    due = sum(sum(account.get("dividend_receivables", {}).values()) for account in accounts.values())
    values = dict.fromkeys(symbols, 0.0)
    for account in accounts.values():
        for s, units in account["positions"].items():
            values[s] += units * mark(s, account, day)
    return cash, due, values


def replay(market, days, budget, rule, cost, *, weights, initial, threshold, liquidate,
           monitor_symbol=None, as_account=False):
    if not days:
        return new_account(initial) if as_account else {}
    if rule not in RULES:
        raise ValueError("未知月度入金规则")
    first_month = (days[0].year, days[0].month)
    contribution_days = (
        day for day in (days[:-1] if liquidate else days)
        if (day.year, day.month) != first_month and all(day in market.bars[s] for s in weights)
    )
    deposits = {next(group) for _, group in groupby(contribution_days, key=lambda d: (d.year, d.month))}
    terminal = days[-1].date().isoformat()
    exit_day = terminal if liquidate else ""
    config = {**cost, "reference_sizing": True, "dated_etf_limits": True, "liquidation_at": exit_day}
    first = market.calendar.index(days[0])
    previous = market.calendar[first-1].date().isoformat() if first else days[0].date().isoformat()
    starting_accounts = combined_start(days[0], previous, market, config, weights, initial)
    reserve = round(initial - sum(a["initial"] for a in starting_accounts.values()), 2)
    accounts = starting_accounts if rule == "proportional" else {"pool": pool_start(starting_accounts, initial)}
    if rule != "proportional":
        accounts["pool"]["cash"] += reserve
        reserve = 0.
    symbols = {key: (tuple(weights) if key == "pool" else (key,)) for key in accounts}
    initial_positions = {s: b["positions"].get(s, 0) for s, b in starting_accounts.items()}
    growth, peak, drawdown = 1., 1., 0.
    last_equity = initial
    cash_weight, bond_below, tracking_error, observation_count = 0., 0, 0., 0
    weight_sums = dict.fromkeys(weights, 0.0)
    curve = []

    for index, day in enumerate(days):
        stamp = day.date().isoformat()
        deposit = budget if day in deposits else 0
        if deposit:
            projected = {}
            for key, account in accounts.items():
                bars = {s: market.bars[s].get(day) for s in symbols[key]}
                projected[key] = opening_book(account, stamp, bars)
            cash, due, values = snapshot(projected, lambda s, account, d: (market.bars[s].get(d) or {}).get("open", account["marked"][s]), day, weights)
            before_deposit = reserve + cash + due + sum(values.values())
        if deposit and rule == "proportional":
            reserve = round(reserve + deposit - sum(portion(deposit, w) for w in weights.values()), 2)
        for key, account in accounts.items():
            if not index:
                continue
            if deposit:
                added = deposit if key == "pool" else portion(deposit, weights[key])
                account["cash"] = round(account["cash"] + added, 2)
                if key == "pool":
                    bars = {s: market.bars[s].get(day) for s in weights}
                    # A partial market session is marked but cannot change the pooled allocation.
                    targets = (monthly_targets(account, stamp, bars, config, rule == "threshold", weights, threshold)
                               if all(bars.values()) and all(s in account["marked"] for s in weights) else None)
                else:
                    targets = {key: 1.0}
                if targets is not None:
                    queue_targets(account, days[index-1].date().isoformat(), targets)
            elif stamp == exit_day:
                queue_targets(account, days[index-1].date().isoformat(), {})
            step(account, market, day, config, None, rows={s: market.bars[s].get(day) for s in symbols[key]})
            account["pending"] = None
            assert account["cash"] >= 0

        cash, due, values = snapshot(accounts, lambda s, account, d: account["marked"][s], day, weights)
        cash = round(cash + reserve, 2)
        equity = round(cash + due + sum(values.values()), 2)
        if deposit:
            growth *= (before_deposit / last_equity) * (equity / (before_deposit + deposit))
        else:
            growth *= equity / last_equity
        peak = max(peak, growth)
        drawdown = max(drawdown, 1 - growth / peak)
        last_equity = equity
        if as_account:
            curve.append({"date": stamp, "equity": equity, "cash": cash, "deposit": deposit})
        if stamp != exit_day:
            observation_count += 1
            cash_weight += cash / equity
            day_weights = {s: value / equity for s, value in values.items()}
            for s in weights:
                weight_sums[s] += day_weights[s]
            if monitor_symbol in weights:
                bond_below += day_weights[monitor_symbol] < weights[monitor_symbol] - threshold
            tracking_error += sum(abs(day_weights[s] - weights[s]) for s in weights) / len(weights)

    fills = [fill for account in accounts.values() for fill in account["fills"]]
    sales = [fill for fill in fills if fill["side"] == "sell" and fill["day"] != exit_day]
    assert not sales or rule == "threshold"
    assert all(fill["quantity"] % LOT == 0 for fill in fills if fill["side"] == "buy")
    premiums = round(sum(fill["slippage"] for fill in fills), 2)
    fees = round(sum(fill["cost"] for fill in fills), 2)
    dividends = round(sum(account["dividends"] for account in accounts.values()), 2)
    invested = initial + budget * len(deposits)
    net_trades = sum(fill["amount"] * (1 if fill["side"] == "sell" else -1) for fill in fills)
    assert equity == round(invested + net_trades + dividends - fees + sum(values.values()), 2)
    observation_count = max(1, observation_count)
    result = {
        "terminal": terminal, "sessions": len(days), "deposits": len(deposits), "invested": invested,
        "initial_positions": initial_positions, "equity": equity, "profit": round(equity - invested, 2),
        "drawdown_pct": round(drawdown * 100, 4), "fees": fees, "slippage": premiums,
        "cash_pct": round(cash_weight / observation_count * 100, 4),
        "average_weights_pct": {s: round(w / observation_count * 100, 4) for s, w in weight_sums.items()},
        "weight_error_pp": round(tracking_error / observation_count * 100, 4),
        "transactions": len(fills), "early_sales": len(sales),
        "early_sale_days": len({f["day"] for f in sales}),
        "blocked": dict(Counter(entry["reason"] for acct in accounts.values() for entry in acct["blocked"])),
    }
    if monitor_symbol in weights:
        result["monitor_underweight_pct"] = round(bond_below / observation_count * 100, 4)
    if as_account or not liquidate:
        result.update(
            holdings={s: sum(a["positions"].get(s, 0) for a in accounts.values()) for s in weights},
            latest_fills=[f for f in fills if f["day"] == terminal],
            available_cash=round(cash, 2),
            dividend_receivables=round(due, 2),
            current_weights_pct={s: round(v / equity * 100, 4) for s, v in values.items()},
        )
    if as_account:
        account = new_account(initial)
        diagnostics = [entry for book in accounts.values() for entry in book["blocked"]]
        account.update(cash=cash, positions={s: n for s, n in result["holdings"].items() if n},
                       last_day=terminal, fills=sorted(fills, key=lambda item: item["day"]),
                       blocked=diagnostics, curve=curve, cash_summary={
                           **result, "cost": round(fees + premiums, 2), "max_drawdown": drawdown,
                           "net_return": growth - 1, "blocked": diagnostics,
                       })
        return account
    return result
