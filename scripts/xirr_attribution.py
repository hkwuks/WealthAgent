"""使用本地交易流水与调用者提供的期末估值计算 XIRR。

示例：python scripts/xirr_attribution.py data/transactions.json --as-of YYYY-MM-DD --ending-value VALUE
"""
import argparse
import json
from datetime import date
from pathlib import Path

import numpy as np
import pandas as pd

PROJECT = Path(__file__).resolve().parent.parent
NAV_DIR = PROJECT / "data" / "my_portfolio_nav"


def load_nav(code: str) -> pd.Series | None:
    f = NAV_DIR / f"{code}.json"
    if not f.exists():
        return None
    rows = json.loads(f.read_text(encoding="utf-8"))
    if not rows:
        return None
    p = {}
    for r in rows:
        v = r.get("adj_nav") or r.get("unit_nav") or r.get("nav")
        if v:
            p[r["date"]] = float(v)
    s = pd.Series(p).sort_index()
    s.index = pd.to_datetime(s.index)
    return s


def xirr(flows: list[tuple[pd.Timestamp, float]]) -> float:
    """不规则现金流的年化内部收益率，二分法。"""
    if len(flows) < 2:
        return np.nan
    flows = sorted(flows)
    t0 = flows[0][0]
    yrs = np.array([(d - t0).days / 365.25 for d, _ in flows], dtype=float)
    amt = np.array([a for _, a in flows], dtype=float)
    if not (amt.min() < 0 < amt.max()):
        return np.nan

    def npv(r: float) -> float:
        return float(np.sum(amt / np.power(1 + r, yrs)))

    lo, hi = -0.9999, 2.0
    while npv(lo) * npv(hi) > 0:
        hi *= 2
        if hi > 100:
            return np.nan
    for _ in range(300):
        mid = (lo + hi) / 2
        if npv(lo) * npv(mid) <= 0:
            hi = mid
        else:
            lo = mid
    return (lo + hi) / 2


def main(transactions: Path, snap: pd.Timestamp, ending_value: float):
    tx = pd.DataFrame(json.loads(transactions.read_text(encoding="utf-8")))
    tx["date"] = pd.to_datetime(tx["date"])
    tx = tx.loc[tx["date"] <= snap]

    rows_by_year: dict[int, list] = {}
    for _, r in tx.iterrows():
        amt = r["confirm_amount"]
        if amt <= 0:
            continue
        if "买入" in r["type"]:
            rows_by_year.setdefault(r["date"].year, []).append((r["date"], -amt, r["type"]))
        elif r["type"] in ("机构分红", "转托管出") or "卖出" in r["type"]:
            rows_by_year.setdefault(r["date"].year, []).append((r["date"], amt, r["type"]))

    flows = [(d, a) for v in rows_by_year.values() for d, a, _ in v]
    total_in = -sum(amount for _, amount in flows if amount < 0)
    if not total_in:
        raise ValueError("截止日内没有可核算的买入记录")
    total_out = sum(amount for _, amount in flows if amount > 0)
    flows.append((snap, ending_value))
    rate = xirr(flows)
    days = (snap - min(d for d, _ in flows)).days

    print("=" * 76)
    print("资金加权收益率 MWR (XIRR) —— 支付宝口径")
    print("=" * 76)
    print(f"买入现金流合计       {total_in:>12,.2f}")
    print(f"卖出+转出+分红合计   {total_out:>12,.2f}")
    print(f"期末市值({snap.date()}) {ending_value:>12,.2f}")
    print(f"投资跨度             {days:>12} 天 ({days/365.25:.2f} 年)")
    print(f"\n>>> 资金加权年化 MWR = {rate*100:+.2f}%")

    simple = (ending_value + total_out - total_in) / total_in
    print(f"\n简单累计收益率（不考虑时间）= {simple*100:+.2f}%")
    print(f"  校验：期末 + 收回 - 投入 = {ending_value + total_out - total_in:+,.2f} 元")
    print(f"  净投入 {total_in - total_out:,.2f} -> 市值 {ending_value:,.2f}，"
          f"浮盈 {ending_value - total_in + total_out:+,.2f} 元")

    # ── 逐基金 MWR ──────────────────────────────────────────────────
    print("\n" + "=" * 76)
    print("逐只基金 XIRR（仅含≥90天且有净投入的）")
    print("=" * 76)
    print(f"{'代码':8} {'基金':26} {'净投入':>10} {'天数':>6} {'XIRR':>8}")
    per = []
    for code, g in tx.groupby("fund_code"):
        g = g[g["type"] != "转托管出"]
        if g.empty:
            continue
        fl = []
        for _, r in g.iterrows():
            amt = r["confirm_amount"]
            if amt <= 0:
                continue
            fl.append((r["date"], -amt if "买入" in r["type"] else amt))
        net = -sum(a for _, a in fl)
        if net <= 0:
            continue
        start = min(d for d, _ in fl)
        span = (snap - start).days
        if span < 90:
            continue
        # 用最新净值估算期末价值
        nav = load_nav(code)
        if nav is None or nav.empty:
            continue
        nav_s = nav[nav.index <= snap]
        if nav_s.empty:
            continue
        shares = 0.0
        for _, r in g.iterrows():
            if "买入" in r["type"]:
                shares += r["confirm_shares"]
            elif "卖出" in r["type"]:
                shares -= r["confirm_shares"]
        end_val = shares * nav_s.iloc[-1]
        fl.append((snap, end_val))
        rr = xirr(fl)
        name = g["fund_name"].iloc[0]
        per.append({"code": code, "name": name, "net": net, "days": span, "xirr": rr})
        if rr == rr:
            print(f"{code:8} {name[:24]:26} {net:>10,.0f} {span:>6} {rr*100:>+7.2f}%")

    if per:
        df = pd.DataFrame(per)
        df = df[df["xirr"].notna()]
        w = df["net"] / df["net"].sum()
        print(f"\n净投入加权平均 XIRR = {(df['xirr']*w).sum()*100:+.2f}%")
        print(f"正收益基金 {(df['xirr']>0).sum()} 只 / {len(df)} 只")

    out = PROJECT / "reports" / "xirr_report.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps({
        "mwr": rate, "simple": simple,
        "total_in": total_in, "total_out": total_out,
        "final_value": ending_value, "days": days, "per_fund": per,
    }, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
    print(f"\n-> {out}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("transactions", type=Path, help="本地交易流水 JSON")
    parser.add_argument("--as-of", type=date.fromisoformat, required=True, help="估值日期 YYYY-MM-DD")
    parser.add_argument("--ending-value", type=float, required=True, help="期末市值")
    args = parser.parse_args()
    if not np.isfinite(args.ending_value) or args.ending_value < 0:
        parser.error("--ending-value 必须是非负有限数值")
    main(args.transactions, pd.Timestamp(args.as_of), args.ending_value)
