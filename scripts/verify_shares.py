"""按调用者提供的截止日核对本地交易流水中的份额。"""
import argparse
import json
from datetime import date
from pathlib import Path

import pandas as pd

TOL = 0.02  # 份额允许误差


def main(transactions: Path, snapshot: pd.Timestamp):
    tx = pd.DataFrame(json.loads(transactions.read_text(encoding="utf-8")))
    tx["date"] = pd.to_datetime(tx["date"])
    pre = tx[tx["date"] <= snapshot]

    print("=" * 100)
    print(f"份额守恒核对（截止 {snapshot.date()}）")
    print("=" * 100)
    print(f"{'代码':8} {'买入份额':>10} {'卖出份额':>10} {'转托管份额':>10} "
          f"{'净份额':>10} {'判定':>10}  基金")
    print("-" * 100)

    bad = []
    ok = []
    for code, g in pre.groupby("fund_code"):
        bought = g[g["type"].str.contains("买入")]["confirm_shares"].sum()
        sold = g[g["type"].str.contains("卖出")]["confirm_shares"].sum()
        trans = g[g["type"] == "转托管出"]["confirm_shares"].sum()
        net = bought - sold - trans
        name = g["fund_name"].iloc[0]
        if sold > 0 and net < -TOL:
            verdict = "** 缺买入 **"
            bad.append((code, name, bought, sold, net))
        elif bought > 0 and net < -TOL:
            verdict = "份额为负"
            bad.append((code, name, bought, sold, net))
        else:
            verdict = "OK"
            ok.append((code, name, bought, sold, trans, net))
        if sold > 0 or net < -TOL:
            print(f"{code:8} {bought:>10.2f} {sold:>10.2f} {trans:>10.2f} "
                  f"{net:>10.2f} {verdict:>10}  {name[:24]}")

    print(f"\n记录完整的基金 {len(ok)} 只，记录残缺 {len(bad)} 只")
    if bad:
        print("\n残缺清单（这些基金的收益无法归因）：")
        for c, n, b, s, net in bad:
            print(f"  {c} {n[:26]:28} 买入 {b:>8.2f} 卖出 {s:>8.2f} 净 {net:>+8.2f}")

    # ── 可归因部分 ────────────────────────────────────────────────
    broken_codes = {c for c, *_ in bad}
    clean = pre[~pre["fund_code"].isin(broken_codes)]
    b = clean[clean["type"].str.contains("买入")]["confirm_amount"].sum()
    s = clean[clean["type"].str.contains("卖出")]["confirm_amount"].sum()
    t = clean[clean["type"] == "转托管出"]["confirm_amount"].sum()
    d = clean[clean["type"] == "机构分红"]["confirm_amount"].sum()
    net_in = b - s - t - d

    broken_sold = pre[pre["fund_code"].isin(broken_codes) &
                      pre["type"].str.contains("卖出")]["confirm_amount"].sum()
    broken_trans = pre[pre["fund_code"].isin(broken_codes) &
                        (pre["type"] == "转托管出")]["confirm_amount"].sum()

    print("\n" + "=" * 100)
    print("可归因范围")
    print("=" * 100)
    print(f"记录完整部分：买入 {b:>12,.2f}  卖出 {s:>12,.2f}  转托管 {t:>10,.2f}  分红 {d:>8,.2f}")
    print(f"                净投入 {net_in:>12,.2f}")
    print(f"残缺部分：卖出 {broken_sold:>10,.2f}  转托管 {broken_trans:>8,.2f}（买入成本缺失）")
    print(f"\n结论：残缺部分合计 {broken_sold + broken_trans:,.2f} 元的卖出/转出无法归因。")
    print("      支付宝账户的完整收益率，用当前数据算不出来。")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("transactions", type=Path, help="本地交易流水 JSON")
    parser.add_argument("--as-of", type=date.fromisoformat, required=True, help="截止日期 YYYY-MM-DD")
    args = parser.parse_args()
    main(args.transactions, pd.Timestamp(args.as_of))
