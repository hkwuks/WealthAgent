"""离线运行 qdii_premium 研究。"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from backend.fund_quant.factors.studies.qdii_premium import analyse


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("folder", type=Path)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    args.output.write_text(json.dumps(analyse(args.folder), allow_nan=False, indent=2), encoding="utf-8")
