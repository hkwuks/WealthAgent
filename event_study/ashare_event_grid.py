"""Reproduce the main-board daily event grid from the public FREE_DATA_v0 snapshot."""
from __future__ import annotations

import argparse
from collections import defaultdict
from pathlib import Path
import json
import warnings

import numpy as np
import pandas as pd

PRIMARY = (
    "shock1", "shock2", "shock3", "volume_up_2", "volume_down_2", "volume_flat_2",
    "failed_up", "up_streak2", "down_recovery", "peer_up", "peer_down",
)
HOLDING = (1, 2, 3, 5)
VALIDATION = "2024-01-01"
LAST = "2026-09-24"
BUDGET = 10_000
LOT = 100
SLIPPAGE = .0001
COMMISSION = .0003
MINIMUM = 5.

def load_panel(db):
    import duckdb

    with duckdb.connect(str(db), read_only=True) as conn:
        conn.execute("SET threads=4")
        conn.execute("CREATE TEMP TABLE cal AS SELECT calendar_date AS day, CAST(row_number() OVER (ORDER BY calendar_date)-1 AS INTEGER) AS d FROM trade_calendar WHERE is_trading_day=1 AND calendar_date >= '2017-09-01' AND calendar_date<=(SELECT max(trade_date) FROM bars)")
        conn.execute("""CREATE TEMP TABLE main AS
            SELECT security_id,list_date,delist_date FROM security_master
            WHERE (exchange='SSE' AND regexp_full_match(symbol, '(600|601|603|605)[0-9]{3}'))
               OR (exchange='SZSE' AND regexp_full_match(symbol, '(000|001|002|003)[0-9]{3}'))""")
        conn.execute("""CREATE TEMP TABLE bars0 AS
            SELECT c.d, b.security_id AS id, b.open, b.high, b.low, b.close, b.preclose,b.volume,b.amount,b.isST,b.tradestatus
            FROM bars b JOIN cal c ON trade_date=c.day JOIN main m USING(security_id)
            WHERE trade_date >= list_date AND (delist_date IS NULL OR trade_date<=delist_date)""")
        conn.execute("""CREATE TEMP TABLE membership AS
            WITH starts AS (
              SELECT min(d) AS d FROM cal WHERE day >= '2018-01-01' GROUP BY date_trunc('month',day)
            ), ranks AS (
              SELECT s.d AS first,b.id,median(b.amount) AS med
              FROM starts s JOIN bars0 b ON b.d BETWEEN s.d-60 AND s.d-1
              JOIN cal start_cal ON start_cal.d=s.d-60 JOIN main m ON m.security_id=b.id
              WHERE b.tradestatus=1 AND b.isST=0 AND b.amount>0 AND m.list_date<=start_cal.day
              GROUP BY s.d,b.id HAVING count(*)>=55
            )
            SELECT first,id,med FROM ranks
            QUALIFY row_number() OVER (PARTITION BY first ORDER BY med DESC,id)<=300""")
        pool_quality = conn.execute("SELECT count(*),min(n),max(n) FROM (SELECT first,count(*) n FROM membership GROUP BY first)").fetchone()
        assert pool_quality[1:] == (300,300),pool_quality
        days = conn.execute("select day from cal order by d").df()["day"].dt.strftime("%Y-%m-%d").to_numpy()
        index = conn.execute("SELECT i.open, i.close FROM index_daily i JOIN cal c ON i.trade_date=c.day WHERE i.baostock_code='sh.000300' ORDER BY c.d").fetchnumpy()
        assert len(index["open"])==len(days)
        symbols = conn.execute("select distinct id from membership order by id").df()["id"].to_numpy()
        delisted = conn.execute("SELECT count(*) FROM main m WHERE delist_date IS NOT NULL AND m.security_id IN (SELECT DISTINCT id FROM membership)").fetchone()[0]
        rows = conn.execute("""WITH in_scope AS (
              SELECT b.*,c.day,min(c.d) OVER (PARTITION BY date_trunc('month',c.day)) AS month_d
              FROM bars0 b JOIN cal c USING(d) WHERE b.id IN (SELECT DISTINCT id FROM membership)
            ), mapped AS (
             SELECT x.*,active.id IS NOT NULL AS eligible,active.med AS liquidity,
               count(*) OVER prior20 AS available20,
               count(CASE WHEN x.tradestatus=1 AND x.volume>0 THEN x.volume END) OVER prior20 AS trade20,
               min(x.d) OVER prior20 AS first20,
               avg(x.volume) OVER prior20 AS avg20,
               stddev_samp(x.close/nullif(x.preclose,0)-1) OVER prior20 AS sigma
             FROM in_scope x LEFT JOIN membership active ON (x.id=active.id AND x.month_d=active.first)
             WINDOW prior20 AS (PARTITION BY x.id ORDER BY x.d ROWS BETWEEN 20 PRECEDING AND 1 PRECEDING)
            )
            SELECT m.id,m.d,m.open,m.high,m.low,m.close,m.preclose,m.tradestatus,m.isST,m.volume,m.eligible,m.liquidity,
                   CASE WHEN available20=20 AND trade20=20 AND first20=d-20 THEN sigma END AS sigma,
                   i.industry,
                   CASE WHEN available20=20 AND trade20=20 AND first20=d-20 THEN volume/nullif(avg20,0) END AS ratio,
                   coalesce(a.back_factor,1.0) AS factor
            FROM mapped m ASOF LEFT JOIN adj_factors a ON m.id=a.security_id AND m.day>=a.ex_date
                          ASOF LEFT JOIN industry i ON m.id=i.security_id AND m.day>i.snap_date
            ORDER BY m.id,m.d""").df()
        audit = dict(months=pool_quality[0],symbols=len(symbols),historically_delisted=delisted,rows=len(rows),
                     start=str(days[0]),end=str(days[-1]),missing_preclose=int(rows["preclose"].isna().sum()),
                     keys=int(rows[["id","d"]].drop_duplicates().shape[0]))
        assert audit["keys"]==audit["rows"]
    assert str(days[-1]) == LAST
    audit["source_columns"] = ["open", "high", "low", "close", "preclose", "volume", "amount",
                               "tradestatus", "isST", "list_date", "delist_date", "back_factor",
                               "trade_calendar", "industry"]
    return rows, days, symbols, index, audit

def prior(x, lag=1):
    return np.concatenate((np.full((lag, x.shape[1]), np.nan), x[:-lag]), axis=0)

def events_for(eligible, moves, ratios, high, close, up, down, sectors):
    """Return signal masks, comparison masks and, where appropriate, close-return bins."""
    valid_returns = np.isfinite(moves)
    flat = np.abs(moves) < .003 - 1e-12
    sides = {"up": moves >= .003 - 1e-12, "down": moves <= -.003 + 1e-12, "flat": flat}
    normal = (ratios >= .8) & (ratios <= 1.2)
    bins = np.digitize(np.abs(moves), [.01 - 1e-12, .02 - 1e-12, .04 - 1e-12])
    for side, mask in sides.items():
        for threshold in (2, 3, 5):
            yield f"volume_{side}_{threshold}", eligible & mask & (ratios >= threshold), eligible & mask & normal, bins
    shock = 1 + moves
    calm = eligible & (moves >= -.015 - 1e-12) & (moves < 0)
    for lag, threshold in ((1, -.03), (2, -.05), (3, -.06)):
        if lag > 1:
            shock = shock * (1 + prior(moves, lag - 1))
        yield f"shock{lag}", eligible & (shock - 1 <= threshold + 1e-12), calm, None
    up_close = close >= up - 1e-8
    down_close = close <= down + 1e-8
    touch_up = high >= up - 1e-8
    prev_up = prior(up_close.astype(float)) == 1
    prev_down = prior(down_close.astype(float)) == 1
    yield ("failed_up", eligible & touch_up & ~up_close,
           eligible & ~touch_up & (moves >= .003 - 1e-12), bins)
    yield ("up_streak2", eligible & up_close & prev_up & (prior(up_close.astype(float), 2) == 0),
           eligible & up_close & ~prev_up, None)
    recovered = eligible & ~down_close & (moves > -.03) & (ratios >= 1)
    yield ("down_recovery", recovered & prev_down,
           recovered & ~prev_down & (prior(moves) <= -.06), bins)
    sector_count = int(sectors.max()) + 1
    ids = np.arange(eligible.shape[0])[:, None] * sector_count + np.maximum(sectors, 0)
    known = (sectors >= 0) & eligible
    unaffected_stock = known & ~up_close & ~down_close & (np.abs(moves) < .06)
    for side, own in (("up", up_close), ("down", down_close)):
        labelled = known & own & valid_returns
        counts = np.bincount(ids[labelled], minlength=sector_count * len(eligible))
        sector_signal = counts[ids] > 0
        yield f"peer_{side}", unaffected_stock & sector_signal, unaffected_stock & ~sector_signal, bins

def market_arrays(rows, days, symbols):
    shape = (len(days), len(symbols))
    where = rows.d.to_numpy(), np.searchsorted(symbols, rows.id.to_numpy())

    def matrix(k, fill=np.nan):
        dtype = bool if isinstance(fill, bool) else float
        result = np.full(shape, fill, dtype=dtype)
        result[where] = rows[k].to_numpy()
        return result

    sector = np.full(shape, -1, dtype=np.int16)
    category = rows.industry.mask(rows.industry.isin(["", "-", "--", "未分类"])).astype("category")
    sector[where] = category.cat.codes.to_numpy()
    eligible_pool = matrix("eligible", False)
    opening, high, low, close, previous = (matrix(k) for k in ("open", "high", "low", "close", "preclose"))
    factor, ratio, sigma, liquidity = (matrix(k) for k in ("factor", "ratio", "sigma", "liquidity"))
    status, st, volume = (matrix(k) for k in ("tradestatus", "isST", "volume"))
    rates = np.where((st == 0) | (days[:, None] >= "2026-07-06"), .1, .05)
    tick_round = lambda x: np.floor(x * 100 + .50000001) / 100
    up, down = tick_round(previous * (1 + rates)), tick_round(previous * (1 - rates))
    trade = (status == 1) & (volume > 0) & (opening > 0) & (previous > 0)
    opening_in_range = (opening <= up + 1e-8) & (opening >= down - 1e-8)
    # The day-end range check applies only to knowing an event after the close.
    day_in_range = (high <= up + 1e-8) & (low >= down - 1e-8)
    eligible = eligible_pool & trade & (st == 0) & day_in_range & np.isfinite(sigma)
    buyable = trade & (st == 0) & opening_in_range & (opening < up - 1e-8)
    sellable = trade & opening_in_range & (opening > down + 1e-8)
    moves = np.divide(close, previous, where=previous > 0, out=np.full(shape, np.nan)) - 1
    with warnings.catch_warnings():
        warnings.filterwarnings("ignore", message="All-NaN slice encountered")
        sigma_median = np.nanmedian(np.where(eligible, sigma, np.nan), axis=1)
        liquidity_median = np.nanmedian(np.where(eligible, liquidity, np.nan), axis=1)
    high_vol = sigma > sigma_median[:, None]
    high_liq = liquidity > liquidity_median[:, None]
    audit = {
        "eligible_days": int(eligible.sum()),
        "eligible_with_industry": int((eligible & (sector >= 0)).sum()),
        "industry_categories": int(len(category.cat.categories)),
        "pool_non_st_active_outside_derived_range": int((eligible_pool & trade & (st == 0) & ~day_in_range).sum()),
        "pool_non_st_open_outside_derived_range": int((eligible_pool & trade & (st == 0) & ~opening_in_range).sum()),
        "both_price_edges_are_derived": True,
    }
    return opening, high, low, close, previous, factor, ratio, eligible, buyable, sellable, moves, up, down, high_vol, high_liq, sector, audit

def realised(mask, span, h, opening, factor, low, buyable, next_sell, market_open, days):
    start, end = span
    d, i = np.where(mask[start:end-h])
    d += start
    entry = d + 1
    due = entry + h
    actual_exit = next_sell[due, i]
    has_exit = actual_exit <= end
    entry_valid = buyable[entry, i]
    buy_price = opening[entry, i] * (1 + SLIPPAGE)
    transfer = np.where(days[entry] < "2022-04-29", .00002, .00001)
    with np.errstate(invalid="ignore", divide="ignore"):
        lots = np.floor(BUDGET / (buy_price * LOT))
        gross = np.round(lots * LOT * buy_price, 2)
        payment = gross + np.round(np.maximum(MINIMUM, gross * COMMISSION), 2) + np.round(gross * transfer, 2)
        lots -= payment > BUDGET
        gross = np.round(lots * LOT * buy_price, 2)
        payment = gross + np.round(np.maximum(MINIMUM, gross * COMMISSION), 2) + np.round(gross * transfer, 2)
    valid = entry_valid & (lots > 0) & has_exit
    skip = dict(candidates=len(d), entry_blocked=int((~entry_valid).sum()),
                lots_unaffordable=int((entry_valid & ~(lots > 0)).sum()),
                exit_not_observed=int((entry_valid & (lots > 0) & ~has_exit).sum()))
    d, i, entry, due, actual_exit, lots, payment = (x[valid] for x in (d,i,entry,due,actual_exit,lots,payment))
    gross_sale = np.round(lots * LOT * opening[actual_exit,i] * factor[actual_exit,i] / factor[entry,i] * (1-SLIPPAGE),2)
    sale_days = days[actual_exit]
    stamp = np.where(sale_days < "2023-08-28",.001,.0005)
    transfer_sale = np.where(sale_days < "2022-04-29",.00002,.00001)
    receipt = gross_sale - np.round(np.maximum(MINIMUM,gross_sale*COMMISSION),2) - np.round(gross_sale*stamp,2) - np.round(gross_sale*transfer_sale,2)
    net = receipt / payment - 1
    adjusted = net - (market_open[actual_exit] / market_open[entry] - 1)
    entry_mark = opening[entry,i] * factor[entry,i]
    low_mark = entry_mark.copy()
    if len(entry):
        for offset in range(int((actual_exit-entry).max())):
            selected = entry + offset < actual_exit
            values = low[entry[selected]+offset,i[selected]] * factor[entry[selected]+offset,i[selected]]
            low_mark[selected] = np.fmin(low_mark[selected],values)
    adverse = low_mark / entry_mark - 1
    return d, i, actual_exit, net, adjusted, adverse, int((actual_exit>due).sum()), skip

def describe(values):
    if len(values) == 0:
        return None
    values = np.asarray(values)
    q10, q90 = np.quantile(values,[.1,.9])
    return dict(n=len(values), mean=float(np.mean(values)), median=float(np.median(values)),
                std=float(np.std(values,ddof=1)) if len(values)>1 else 0.,
                positive=float(np.mean(values>0)), p10=float(q10), p90=float(q90))

def match_events(event, control, days, bins, high_vol, market_regime):
    days_year = np.array([d[:4] for d in days])
    def group(d,i):
        return (int(i), days_year[d], bool(high_vol[d,i]), bool(market_regime[d]),
                int(bins[d,i]) if bins is not None else 0)
    controls = defaultdict(list)
    for day,i,exit_day,_,value in zip(*control[:5]):
        controls[group(day,i)].append((int(day),int(exit_day),float(value)))
    matched, until = [], {}
    for day,i,exit_day,_,value in zip(*event[:5]):
        if day < until.get(i,-1):
            continue
        candidates = [c for c in controls[group(day,i)]
                      if abs(c[0]-day)<=60 and (c[1]<=day+1 or c[0]+1>=exit_day)]
        if len(candidates)<5:
            continue
        candidates.sort(key=lambda c:(abs(c[0]-day),c[0]))
        matched.append((int(day),float(value-np.mean([c[2] for c in candidates[:5]]))))
        until[i] = exit_day
    return matched

def bootstrap(matched, start, end, block):
    if not matched:
        return None, None
    size = end-start+1
    sums, counts = np.zeros(size), np.zeros(size)
    for day,value in matched:
        sums[day-start] += value
        counts[day-start] += 1
    rng = np.random.default_rng(20261202)
    bases = rng.integers(size, size=(2000, int(np.ceil(size/block))))
    ids = ((bases[:,:,None] + np.arange(block)) % size).reshape(2000,-1)[:,:size]
    support = counts[ids].sum(axis=1)
    values = sums[ids].sum(axis=1)[support>0] / support[support>0]
    observed = sums.sum()/counts.sum()
    p = (1 + np.sum(np.abs(values-observed)>=abs(observed)))/(1+len(values))
    return np.quantile(values,[.025,.975]).tolist(), float(p)

def analyse(db, output):
    rows, days, symbols, index, audit = load_panel(db)
    opening, high, low, close, prev, factor, ratio, eligible, buyable, sellable, moves, up, down, high_vol, high_liq, sector, details = market_arrays(rows, days, symbols)
    del rows
    audit.update(details)
    next_sell = np.minimum.accumulate(np.where(sellable,np.arange(len(days))[:,None],len(days))[::-1],axis=0)[::-1]
    prior_market = pd.Series(index["close"]).shift(1)
    market_regime = (prior_market > prior_market.shift(60)).to_numpy()
    spans = {
        "development": (int(np.searchsorted(days,"2018-01-01")),int(np.searchsorted(days,VALIDATION))-1),
        "validation": (int(np.searchsorted(days,VALIDATION)),len(days)-1),
    }
    next_move = opening[1:] / prev[1:] - 1
    selected = eligible[:-1] & buyable[1:]
    extra = selected & (next_move >= .0485)
    audit["default_extra_blocks_all_eligible"] = int(extra[spans["validation"][0]:].sum())
    audit["exact_timing_entry_candidates"] = int(selected[spans["validation"][0]:].sum())
    from backend.fund_quant.backtest.factor_execution import _venue_limit
    checks = 0
    shifted_dates = np.where(extra[spans["validation"][0]:])
    for ix,j in zip(shifted_dates[0][:100],shifted_dates[1][:100]):
        d=int(ix)+spans["validation"][0]+1
        key=symbols[j].split(":")[-1]
        item={"open":float(opening[d,j])}
        reference=float(prev[d,j])
        assert _venue_limit(key,item,reference,False)
        assert not _venue_limit(key,{**item,"limit_up":float(up[d,j])},reference,False)
        checks+=1
    audit["product_explicit_versus_fallback_checks"] = checks
    print("data audit",audit,flush=True)
    results = {}
    market_open = np.asarray(index["open"])
    for name,case,control,bins in events_for(eligible,moves,ratio,high,close,up,down,sector):
        results[name] = {}
        for period,span in spans.items():
            results[name][period] = {}
            for h in HOLDING:
                args=(span,h,opening,factor,low,buyable,next_sell,market_open,days)
                event = realised(case,*args)
                comparator = realised(control,*args)
                matched = match_events(event,comparator,days,bins,high_vol,market_regime)
                ci,p = bootstrap(matched,*span,20) if h==3 else (None,None)
                ci_long,_ = bootstrap(matched,*span,60) if h==3 else (None,None)
                d,i,sale_day=event[:3]
                entry_day=d+1
                gross=(opening[sale_day,i]*factor[sale_day,i])/(opening[entry_day,i]*factor[entry_day,i])-1
                by_vol = {f"{'high' if b else 'low'}":describe(event[4][high_vol[d,i]==b]) for b in (False,True)}
                by_liq = {f"{'high' if b else 'low'}":describe(event[4][high_liq[d,i]==b]) for b in (False,True)}
                by_regime = {"up":describe(event[4][market_regime[d]]),
                             "other":describe(event[4][~market_regime[d]])}
                years = {y:describe([x for day,x in matched if days[day][:4]==y])
                         for y in sorted({days[day][:4] for day,_ in matched})}
                parts = dict(net=describe(event[3]), gross=describe(gross), round_trip_drag=describe(gross-event[3]),
                             market=describe(event[4]), adverse=describe(event[5]), exits_delayed=event[-2],
                             inventory=event[-1], matched=describe([x for _,x in matched]), matched_days=len({d for d,_ in matched}),
                             ci95=ci, ci95_60=ci_long, p=p, years=years, market_by_vol=by_vol,
                             market_by_liquidity=by_liq, market_by_regime=by_regime)
                results[name][period][str(h)] = parts
        print("completed",name,flush=True)
    # Holm correction applies to the pre-declared primary 3-day hypotheses.
    ordered = sorted((results[name]["validation"]["3"]["p"] if results[name]["validation"]["3"]["p"] is not None else 1.,name)
                     for name in PRIMARY)
    corrected=0.
    for i,(p,name) in enumerate(ordered):
        row=results[name]["validation"]["3"]
        corrected=max(corrected,min(1.,p*(len(PRIMARY)-i)))
        row["holm_p"]=corrected
        row["eligible_for_portfolio"] = bool(
            row["matched"] and row["matched"]["n"]>=200 and row["matched_days"]>=60
            and row["market"]["mean"]>0 and row["matched"]["mean"]>0 and corrected<.05
            and row["ci95_60"][0]>0
            and all(row["years"].get(y) and row["years"][y]["mean"]>0 for y in ("2024","2025")))
    output.write_text(json.dumps({"audit":audit,"results":results,"primary":PRIMARY},indent=2),encoding="utf-8")

def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("db",type=Path)
    parser.add_argument("--output",type=Path,required=True)
    options=parser.parse_args()
    analyse(options.db,options.output)

if __name__=="__main__":
    main()
