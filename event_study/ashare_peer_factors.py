"""Replay A-share peer momentum, residual strength and dated common-book value."""
from __future__ import annotations

import argparse
from collections import Counter
import json
from pathlib import Path

import numpy as np
import pandas as pd

from backend.fund_quant.backtest.factor_execution import order_fee
from backend.fund_quant.factors.research_evaluation import block_pvalue
from event_study.dividend_bank import asset, simulate as simulate_etf
from backend.fund_quant.backtest.research_inputs import CAPITAL, COST

PEERS = {"bank": "512800", "broker": "512000", "coal": "515220"}
PERIODS = {
    "development": ("2018-01-02", "2023-12-29"),
    "validation": ("2024-01-02", "2026-09-24"),
    "2024": ("2024-01-02", "2024-12-31"),
    "2025": ("2025-01-02", "2025-12-31"),
    "2026": ("2026-01-05", "2026-09-24"),
}
TOP, LOT = 3, 100
POLICIES = ("equal", "momentum", "residual", "matched_equal", "matched_residual", "value", "blend")


def load_market(folder):
    days = pd.read_csv(folder / "peer_calendar.csv")["day"].to_numpy()
    security = pd.read_csv(folder / "peer_security.csv", dtype={"symbol": str}).set_index("symbol")
    codes = list(security.index)
    rows = pd.read_csv(folder / "peer_quotes.csv.gz", usecols=[
        "day", "d", "symbol", "open", "high", "low", "close", "preclose",
        "factor", "volume", "amount", "turnover60", "tradestatus", "isST", "peer", "snap_date",
    ], dtype={"symbol": str})
    snapshot_used = rows.loc[rows["peer"].notna(), ["snap_date", "day"]]
    assert (snapshot_used["snap_date"] < snapshot_used["day"]).all()
    q = rows.set_index(["d", "symbol"])
    assert q.index.is_unique
    market = {}
    for field in ("open", "high", "low", "close", "preclose", "factor", "volume", "amount",
                  "turnover60", "tradestatus", "isST", "peer"):
        market[field] = q[field].unstack().reindex(index=range(len(days)), columns=codes).to_numpy()
    active = (market["tradestatus"] == 1) & (market["volume"] > 0) & (market["preclose"] > 0)
    st = market["isST"]
    rates = np.where((st == 0) | (days[:, None] >= "2026-07-06"), .1, .05)
    tick = lambda x: np.floor(x*100+.50000001)/100
    ceiling = tick(market["preclose"]*(1+rates))
    floor = tick(market["preclose"]*(1-rates))
    opening = market["open"]
    within = active & (opening > 0) & (opening >= floor-1e-8) & (opening <= ceiling+1e-8)
    factor = pd.DataFrame(market["factor"]).ffill().to_numpy()
    previous = np.vstack((factor[:1], factor[:-1]))
    change = factor / previous
    # shortcut: discount small positive corporate actions at 20% until dated cash distributions are available.
    retained = np.ones_like(change)
    small = (change > 1) & (change <= 1.1)
    retained[small] -= .2 * (change[small] - 1) / change[small]
    market.update(buyable=within & (st == 0) & (opening < ceiling-1e-8),
                  sellable=within & (opening > floor+1e-8),
                  close_sellable=active & (market["close"] > floor+1e-8) & (market["close"] <= ceiling+1e-8),
                  delisted=security["delist_date"].fillna("9999-12-31").to_numpy(),
                  execution_factor=factor*np.cumprod(retained,axis=0),
                  days=days, codes=codes)
    selection = pd.read_csv(folder / "peer_selection.csv", dtype={"symbol": str})
    return market, selection, {"raw_quotes":len(rows),"symbols":len(codes),
                               "snapshot_rows":len(snapshot_used)}


def price_signals(market):
    adjusted = market["close"] * market["factor"]
    with np.errstate(invalid="ignore", divide="ignore"):
        returns = np.diff(np.log(adjusted), axis=0, prepend=np.nan)
    eligible = (market["tradestatus"] == 1) & (market["isST"] == 0) & (market["volume"] > 0)
    returns[~eligible] = np.nan
    sector_returns = {}
    for group in PEERS:
        part = np.where(market["peer"] == group, returns, np.nan)
        count = np.isfinite(part).sum(axis=1)[:,None]
        summed = np.nansum(part,axis=1)[:,None]
        own = np.isfinite(part)
        others = count-own
        sector_returns[group] = np.divide(summed-np.where(own,part,0), others,
                                          where=others>=5, out=np.full(returns.shape,np.nan))
    return returns, sector_returns


def known_book(reports, on):
    # Values from a feed that has revised a report are only used after that observed revision.
    usable = [r for r in reports if r["period"] <= r["available"] < on
              and (pd.Timestamp(on)-pd.Timestamp(r["period"])).days<=270]
    return max(usable,key=lambda r:(r["period"],r["available"])) if usable else None


def decisions(market, selection, valuation):
    returns, group_returns = price_signals(market)
    indices = {s:i for i,s in enumerate(market["codes"])}
    price, values = {g:{} for g in PEERS}, {g:{} for g in PEERS}
    audit = {g:{} for g in PEERS}
    for (g,d), pool in selection.groupby(["peer","entry"],sort=True):
        t = d-1
        signal = market["days"][t]
        recent = slice(t-62,t+1)
        training = slice(t-188,t-62)
        features, rows = {}, []
        for s in pool["symbol"]:
            j = indices[s]
            x, bench = returns[:,j],group_returns[g][:,j]
            ok_fit = np.isfinite(x[training]) & np.isfinite(bench[training])
            ok_now = np.isfinite(x[recent]) & np.isfinite(bench[recent])
            if ok_fit.sum()<110 or ok_now.sum()<55:
                continue
            a,b = x[training][ok_fit],bench[training][ok_fit]
            variance = np.var(b)
            if variance<=1e-10:
                continue
            beta = np.clip(np.mean((a-a.mean())*(b-b.mean()))/variance,0.,2.)
            momentum = float(x[recent][ok_now].sum())
            residual = momentum-float(beta*bench[recent][ok_now].sum())
            features[s] = (momentum,residual)
            book = known_book(valuation.get(s,[]),signal)
            if book:
                before = np.searchsorted(market["days"],book["period"],side="right")-1
                old_factor = market["factor"][max(before,0),j]
                now_factor = market["factor"][t,j]
                if old_factor>0 and .9 <= now_factor/old_factor <= 1.1:
                    pb = market["close"][t,j] / book["bps"]
                    if np.isfinite(pb) and pb>0:
                        rows.append((s,residual,-float(pb)))
        if len(features)<TOP:
            continue
        f = pd.DataFrame.from_dict(features,orient="index",columns=("momentum","residual")).sort_index()
        ranked = lambda vector:list(vector.sort_values(ascending=False,kind="stable").index[:TOP])
        price[g][d] = {"equal":list(f.index),"momentum":ranked(f["momentum"]),"residual":ranked(f["residual"])}
        pair = pd.DataFrame(rows,columns=("code","residual","value")).set_index("code").sort_index()
        audit[g][market["days"][d]] = [len(pool),len(f),len(pair)]
        if len(pair)>=max(5,int(np.ceil(.7*len(f)))):
            values[g][d] = {"matched_equal":list(pair.index),"matched_residual":ranked(pair["residual"]),
                            "value":ranked(pair["value"]),"blend":ranked(pair.rank(pct=True).mean(axis=1))}
        else:
            values[g][d] = dict.fromkeys(POLICIES[3:],[])
    return price, values, audit


def simulate(market, allocations, start, end, terms, *, retain_overlap=False):
    from backend.core import BacktestConfig, BacktestEngine

    days,codes = market["days"],market["codes"]
    factor = market["execution_factor"]
    index = {s:i for i,s in enumerate(codes)}
    start_i,end_i=np.searchsorted(days,[start,end])
    assert days[start_i]==start and days[end_i]==end
    positions = {}
    cash = float(CAPITAL)
    counts = Counter()
    fees = traded = 0.
    curve = {}
    pending = None
    def advance(t, allocation):
        nonlocal cash, fees, traded, pending
        day = days[t]
        targets_today = allocation()
        if t < end_i and targets_today is not None:
            pending = (t, targets_today)
        if pending and t<end_i:
            decision, targets = pending
            keep = {index[s] for s in targets} if retain_overlap else set()
            for j,(units,anchor,mark) in list(positions.items()):
                if j in keep:
                    continue
                if market["sellable"][t,j]:
                    scale = factor[t,j]/anchor
                    gross = round(units*market["open"][t,j]*scale*(1-terms["slippage"]),2)
                    fee = order_fee(codes[j],day,gross,True,terms)
                    cash += gross-fee
                    fees += fee
                    traded += gross
                    counts["sold"]+=1
                    del positions[j]
                else:
                    counts["sell_blocked"]+=1
            if positions.keys() <= keep:
                targets = [s for s in targets if index[s] not in positions]
                if t-decision<=5 and targets:
                    slot=cash/len(targets)
                    for s in targets:
                        j=index[s]
                        if not market["buyable"][t,j]:
                            counts["buy_blocked"]+=1
                            continue
                        price=market["open"][t,j]*(1+terms["slippage"])
                        units=(int(slot/price)//LOT)*LOT
                        while units:
                            gross=round(units*price,2)
                            fee=order_fee(s,day,gross,False,terms)
                            if gross+fee<=min(cash,slot):
                                break
                            units-=LOT
                        if units:
                            cash-=gross+fee
                            fees+=fee
                            traded+=gross
                            counts["bought"]+=1
                            positions[j]=(units,factor[t,j],gross)
                        else:
                            counts["lot_blocked"]+=1
                    counts["delay_sessions"]+=t-decision
                elif t-decision>5:
                    counts["cancelled_decisions"]+=1
                pending=None
        value=cash
        for j,(units,anchor,mark) in list(positions.items()):
            close=market["close"][t,j]
            if np.isfinite(close) and close>0:
                mark=units*close*factor[t,j]/anchor
            elif market["delisted"][j]<day:
                counts["held_at_delist"]+=1
                del positions[j]
                continue
            if t==end_i:
                gross=round(mark*(1-terms["slippage"]),2)
                fee=order_fee(codes[j],day,gross,True,terms)
                value+=gross-fee
                if market["close_sellable"][t,j]:
                    fees+=fee
                    traded+=gross
                    counts["sold"]+=1
                else:
                    counts["unliquidated_end"]+=1
            else:
                positions[j]=(units,anchor,mark)
                value+=mark
        assert cash>=-1e-7
        curve[day]=round(value,2)
    BacktestEngine(BacktestConfig(initial_capital=CAPITAL)).run_sessions(
        range(start_i, end_i + 1), advance, decide=allocations.get,
    )
    assert counts["bought"] == counts["sold"] + counts["held_at_delist"] + counts["unliquidated_end"]
    equity=pd.Series([CAPITAL,*curve.values()],dtype=float)
    monthly=pd.Series(curve).groupby(lambda s:s[:7]).last()
    monthly=monthly.pct_change().fillna(monthly.iloc[0]/CAPITAL-1)
    changes=equity.pct_change().dropna()
    dd=float((1-equity/equity.cummax()).max())
    years=(pd.Timestamp(end)-pd.Timestamp(start)).days/365.25
    final=curve[end]
    return {"final":final,"max_drawdown":dd,"fees":round(fees,2),"turnover":traded/CAPITAL,
            "sharpe":float(changes.mean()/changes.std()*252**.5) if changes.std()>0 else None,
            "calmar":((final/CAPITAL)**(1/years)-1)/dd if dd else None,
            "counts":dict(counts),"monthly":monthly.to_dict()}


def analyse(folder, etf_file):
    market, selections,audit = load_market(folder)
    books = json.loads((folder/"peer_book.json").read_text(encoding="utf-8"))
    price, values, coverage = decisions(market,selections,books)
    first = json.loads(etf_file.read_text(encoding="utf-8"))["assets"]
    assets = {s:asset(first[s]) for s in PEERS.values()}
    calendars = {s:sorted(v[0]) for s,v in assets.items()}
    out={"groups":{},"audit":audit,"tests":{}}
    for group,etf_code in PEERS.items():
        studies = {}
        for name,(lo,hi) in PERIODS.items():
            studies[name]={}
            for fee,cost in (("base",COST),("double",{k:2*v for k,v in COST.items()})):
                accounts={}
                for policy in POLICIES:
                    source = price if policy in POLICIES[:3] else values
                    allocations={d:v[policy] for d,v in source[group].items()}
                    accounts[policy]=simulate(market,allocations,lo,hi,cost)
                if name!="development":
                    accounts["sector_etf"]=simulate_etf(assets,calendars[etf_code],{"default":{etf_code:"1"}},lo,hi,cost,"hold")
                studies[name][fee]=accounts
        lo, hi = PERIODS["validation"]
        lower_turnover = {}
        for policy in POLICIES:
            source = price if policy in POLICIES[:3] else values
            allocations = {d:v[policy] for d,v in source[group].items()}
            lower_turnover[policy] = simulate(market,allocations,lo,hi,COST,retain_overlap=True)
        out["groups"][group]={"coverage":coverage[group],"ledger":studies,"retain_overlap":lower_turnover}
        for test,a,b in (("residual","residual","momentum"),("value_increment","blend","matched_residual")):
            normal=studies["validation"]["base"]
            delta=pd.Series(normal[a]["monthly"])-pd.Series(normal[b]["monthly"])
            if test=="value_increment":
                participated=[d[:7] for d,r in coverage[group].items() if r[2]>=max(5,int(np.ceil(.7*r[1])))]
                delta=delta.loc[delta.index.isin(participated)]
            p=block_pvalue(list(delta))
            diffs={y:{fee:round(studies[y][fee][a]["final"]-studies[y][fee][b]["final"],2)
                      for fee in ("base","double")} for y in ("validation","2024","2025","2026")}
            out["tests"][f"{group}/{test}"]={"months":len(delta),"monthly_difference":float(delta.mean()) if len(delta) else None,
                                                "p":p,"diffs":diffs}
    ranked=sorted((r["p"] if r["p"] is not None else 1.,n) for n,r in out["tests"].items())
    adjusted=0.
    for i,(p,n) in enumerate(ranked):
        adjusted=max(adjusted,min(1.,p*(len(ranked)-i)))
        r=out["tests"][n]
        r["holm"]=adjusted
        r["passes"]=bool(adjusted<.05 and r["monthly_difference"]>0 and
                         all(r["diffs"]["validation"][fee]>0 for fee in ("base","double")) and
                         all(r["diffs"][year]["base"]>0 for year in ("2024","2025")))
    return out


if __name__ == "__main__":
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("folder",type=Path)
    parser.add_argument("--etfs",type=Path,required=True)
    parser.add_argument("--output",type=Path,required=True)
    args=parser.parse_args()
    args.output.write_text(json.dumps(analyse(args.folder,args.etfs),allow_nan=False,indent=2),encoding="utf-8")
