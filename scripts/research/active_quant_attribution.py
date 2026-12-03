"""离线运行 active_quant_attribution 研究。"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from backend.fund_quant.factors.studies.active_quant_attribution import run


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("active", type=Path)
    parser.add_argument("benchmarks", type=Path)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    output = run(json.loads(args.active.read_text(encoding="utf-8")),
                 json.loads(args.benchmarks.read_text(encoding="utf-8")))
    args.output.write_text(json.dumps(output, ensure_ascii=False, indent=2, allow_nan=False), encoding="utf-8")
