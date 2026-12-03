"""离线运行 offvenue_feeders 研究。"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from backend.fund_quant.factors.studies.offvenue_feeders import run


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("inputs", type=Path)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    data = json.loads(args.inputs.read_text(encoding="utf-8"))
    args.output.write_text(json.dumps(run(data),allow_nan=False,indent=2),encoding="utf-8")
