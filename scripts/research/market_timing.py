"""离线运行 market_timing 研究。"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from backend.fund_quant.factors.studies.ashare_peer_factors import load_market
from backend.fund_quant.factors.studies.market_timing import analyse


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("prices", type=Path)
    parser.add_argument("panel", type=Path)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    market, _, _ = load_market(args.panel)
    data = json.loads(args.prices.read_text(encoding="utf-8"))
    args.output.write_text(json.dumps(analyse(data, market), allow_nan=False, indent=2), encoding="utf-8")
