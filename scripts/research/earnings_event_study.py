"""离线运行 earnings_event_study 研究。"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from backend.fund_quant.factors.studies.ashare_peer_factors import load_market
from backend.fund_quant.factors.studies.earnings_event_study import after_disclosure, analyse


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("panel", type=Path)
    parser.add_argument("announcements", type=Path)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    market, _, _ = load_market(args.panel)
    events = json.loads(args.announcements.read_text(encoding="utf-8"))
    result = analyse(market, events)
    early = [{**row, "date": row["sse_added"][:10]} if row.get("sse_added") else row for row in events]
    changed = sum(after_disclosure(market["days"], a["date"]) != after_disclosure(market["days"], b["date"])
                  for a, b in zip(events, early))
    if changed:
        result["earlier_sse_catalog_sensitivity"] = {
            "shifted": changed, "validation": analyse(market, early)["periods"]["validation"],
        }
    args.output.write_text(json.dumps(result, allow_nan=False, indent=2), encoding="utf-8")
