"""离线运行 orderflow_factors 研究。"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from backend.fund_quant.factors.studies.orderflow_factors import analyse, extract


if __name__ == "__main__":
    import csv

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("folder", type=Path)
    parser.add_argument("calendar", type=Path)
    args = parser.parse_args()
    with args.calendar.open(encoding="utf-8-sig", newline="") as handle:
        calendar = [row["day"] for row in csv.DictReader(handle)]
    source = json.loads((args.folder/"source.json").read_text(encoding="utf-8"))
    data = extract(args.folder, source)
    (args.folder/"panel.json").write_text(json.dumps(data, allow_nan=False), encoding="utf-8")
    result = analyse(data, calendar)
    (args.folder/"results.json").write_text(json.dumps(result, allow_nan=False, indent=2), encoding="utf-8")
