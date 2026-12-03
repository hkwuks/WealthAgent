"""按给定快照日期分析本地持仓成本在历史净值中的分位。"""
import argparse
import json
from datetime import date
from pathlib import Path

import numpy as np
import pandas as pd

from eval_benchmarks import resolve_holdings

PROJECT = Path(__file__).resolve().parent.parent
NAV_DIR = PROJECT / "data" / "my_portfolio_nav"
BENCH_DIR = PROJECT / "data" / "benchmark_nav"


def load(code: str) -> pd.Series | None:
    for d in (NAV_DIR, BENCH_DIR):
        f = d / f"{code}.json"
        if not f.exists():
            continue
        rows = json.loads(f.read_text(encoding="utf-8"))
        if not rows:
            continue
        pairs = {}
        for r in rows:
            v = r.get("adj_nav") or r.get("unit_nav") or r.get("nav")
            if v and float(v) > 0:
                pairs[r["date"]] = float(v)
        s = pd.Series(pairs, dtype="float64").sort_index()
        s.index = pd.to_datetime(s.index)
        return s[~s.index.duplicated(keep="last")]
    return None


def pct_rank(series: np.ndarray, value: float) -> float:
    """value 在 series 中的分位（0=最低，1=最高）。"""
    return float((series <= value).mean())


def main(portfolio: Path, snapshot: pd.Timestamp):
    port = json.loads(portfolio.read_text(encoding="utf-8"))
    idx = json.loads((NAV_DIR / "_index.json").read_text(encoding="utf-8"))
    code_map, missing, _ = resolve_holdings(port["holdings"], idx)

    print("=" * 104)
    print(f"买入价位分位（快照日 {snapshot.date()}）")
    print("=" * 104)
    print(f"{'基金':26} {'收益率':>7} {'隐含成本价':>9} {'快照日净值':>10} "
          f"{'全历史分位':>8} {'近2年分位':>8} {'权重':>6}  解读")
    print("-" * 104)

    rows = []
    for h in port["holdings"]:
        c = code_map.get(h["fund_name"])
        if not c:
            continue
        nav = load(c)
        if nav is None or len(nav) < 60:
            continue
        # 锚定快照日：只能用快照日之前的数据
        hist = nav[nav.index <= snapshot]
        if len(hist) < 30:
            continue
        nav_snap = hist.iloc[-1]
        value, pl = h["amount"], h["holding_return"]
        cost = value - pl
        if cost <= 0:
            continue
        ret = pl / cost
        p = nav_snap * cost / value  # 隐含平均成本价

        full_rank = pct_rank(hist.values, p)
        recent = hist[hist.index >= snapshot - pd.Timedelta(days=730)]
        near_rank = pct_rank(recent.values, p) if len(recent) > 20 else np.nan

        if full_rank >= 0.90:
            note = "买在历史高位"
        elif full_rank >= 0.70:
            note = "偏高"
        elif full_rank <= 0.30:
            note = "偏低"
        else:
            note = "中位"

        rows.append({
            "name": h["fund_name"], "code": c, "cls": h.get("asset_class", ""),
            "value": value, "cost": cost, "pl": pl, "ret": ret,
            "cost_price": float(p), "nav_snapshot": float(nav_snap),
            "rank_full": full_rank, "rank_2y": near_rank,
            "weight": cost, "note": note,
        })

        print(f"{h['fund_name'][:24]:26} {ret*100:>+6.1f}% {p:>9.4f} {nav_snap:>10.4f} "
              f"{full_rank*100:>7.0f}% {near_rank*100:>7.0f}% "
              f"{cost/port['meta']['total_asset']*100:>5.1f}%  {note}")

    df = pd.DataFrame(rows)
    TC = df["weight"].sum()

    print("\n" + "=" * 104)
    print("按分位聚合（成本加权）")
    print("=" * 104)
    g = df.groupby("note").agg(只数=("name", "count"), 成本=("weight", "sum"),
                               盈亏=("pl", "sum"))
    g["成本占比"] = g["成本"] / TC
    g["收益率"] = g["盈亏"] / g["成本"]
    for note, r in g.sort_values("成本", ascending=False).iterrows():
        print(f"  {note:12} {int(r['只数']):>3} 只  成本 {r['成本']:>9,.0f} "
              f"({r['成本占比']*100:>5.1f}%)  盈亏 {r['盈亏']:>+9.2f}  "
              f"收益率 {r['收益率']*100:>+6.2f}%")

    w_rank = np.average(df["rank_full"], weights=df["weight"])
    w_ret = np.average(df["ret"], weights=df["weight"])
    print(f"\n成本加权平均分位: {w_rank*100:.1f}%  "
          f"（50% = 平均买在中位，>70% = 系统性买在偏高位置）")
    print(f"成本加权平均收益率: {w_ret*100:+.2f}%")

    corr = np.corrcoef(df["rank_full"], df["ret"])[0, 1]
    print(f"买入分位与收益率的相关系数: {corr:+.3f}  "
          f"（负值 = 买得越高亏得越多，验证追高是否成立）")

    OUT = PROJECT / "reports" / "timing_inference.json"
    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(json.dumps(rows, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
    print(f"\n-> {OUT}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("portfolio", type=Path, help="本地持仓快照 JSON")
    parser.add_argument("--as-of", type=date.fromisoformat, required=True, help="快照日期 YYYY-MM-DD")
    args = parser.parse_args()
    main(args.portfolio, pd.Timestamp(args.as_of))
