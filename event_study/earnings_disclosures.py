"""Match initial earnings forecasts to dated primary exchange announcements."""
from __future__ import annotations

import argparse
from collections import Counter, defaultdict
from datetime import date
import json
from math import isfinite
from pathlib import Path
import re


EXCLUDED = re.compile("更正|修正|更新|补充|说明会|交流会|取消|调整|延期|风险提示|董事会|议案")
DIRECTIONS = {"预增": 1, "略增": 1, "扭亏": 1, "减亏": 1,
              "预减": -1, "略减": -1, "首亏": -1, "增亏": -1}


def report_period(title):
    if not re.search("业绩.{0,4}(预告|预增|预减|预盈|预亏)", title) or EXCLUDED.search(title):
        return None
    year = re.search(r"(20\d{2})年", title)
    if not year:
        return None
    if re.search("半年度|上半年|中期|第二季度|二季度|[1一][—–-]6月", title):
        end = "06-30"
    elif re.search("前三季度|第三季度|三季度|[1一][—–-]9月", title):
        end = "09-30"
    elif re.search("第一季度|一季度|[1一][—–-]3月", title):
        end = "03-31"
    else:
        end = "12-31"
    return f"{year[1]}-{end}"


def direction(row):
    label = row["PREDICT_TYPE"]
    side = DIRECTIONS.get(label)
    if side is None:
        return None
    prefix = "PREDICT_AMT" if label in ("扭亏", "首亏") else "ADD_AMP"
    try:
        bounds = [float(row[f"{prefix}_{end}"]) for end in ("LOWER", "UPPER")]
    except (KeyError, TypeError, ValueError):
        return None
    return side if all(isfinite(v) and v * side > 0 for v in bounds) else None


def normalise(cn, sse, structured):
    primary = defaultdict(list)
    sources = defaultdict(list)
    for row in (*cn, *sse):
        title = re.sub(r"\s+", "", row["title"])
        period = report_period(title)
        if period and row["url"]:
            primary[row["symbol"], period].append(row)
            sources[row["symbol"], row["date"], period].append(row)

    numeric = defaultdict(list)
    for row in structured:
        if row["PREDICT_FINANCE"] == "归属于上市公司股东的净利润":
            numeric[row["SECURITY_CODE"], row["REPORT_DATE"][:10], row["NOTICE_DATE"][:10]].append(row)

    events = []
    declined = Counter()
    for (symbol, period), rows in sorted(primary.items()):
        shown = min(row["date"] for row in rows)
        source = sources[symbol, shown, period]
        confirmed = numeric.get((symbol, period, shown), ())
        if not confirmed:
            declined["missing_exact_date_and_period"] += 1
            continue
        labels = {row["PREDICT_TYPE"] for row in confirmed}
        sides = {direction(row) for row in confirmed}
        if len(sides) != 1 or None in sides:
            declined["ambiguous_or_flat_direction"] += 1
            continue
        side = sides.pop()
        chosen = next((row for row in source if "timestamp" in row), source[0])
        added = sorted({r["added"] for r in source if r.get("added") and r["added"][:10] < shown
                        and (date.fromisoformat(shown)-date.fromisoformat(r["added"][:10])).days <= 3})
        urls = [r["url"] if r["url"].startswith("https://") else "https://static.cninfo.com.cn/"+r["url"]
                for r in source]
        events.append({"symbol": symbol, "date": shown, "period": period, "side": side,
                       "type": sorted(labels), "title": chosen["title"], "url": urls[0],
                       "official_sources": sorted(set(urls)),
                       "sse_added": added[0] if added else None})
    audit = {"official_company_periods": len(primary), "structured_profit_rows": sum(map(len, numeric.values())),
             "matched": len(events), "discarded": dict(declined),
             "sse_earlier_entry": sum(row["sse_added"] is not None for row in events)}
    return events, audit


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("folder", type=Path)
    args = parser.parse_args()
    def read(name):
        return json.loads((args.folder / name).read_text(encoding="utf-8"))
    cn, sse, vendor = (read(name) for name in ("official.json", "sse-official.json", "vendor.json"))
    audit_q1 = read("vendor-2024q1-audit.json")
    if not any(row["REPORT_DATE"].startswith("2024-03-31") for row in vendor):
        vendor += audit_q1["cohort"]
    events, audit = normalise(cn, sse, vendor)
    for name, obj in (("forecasts.json", events), ("normalisation-audit.json", audit)):
        (args.folder / name).write_text(json.dumps(obj, ensure_ascii=False, indent=2), encoding="utf-8")
    print(audit)
