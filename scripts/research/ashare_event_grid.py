"""离线运行 ashare_event_grid 研究。"""

from __future__ import annotations

import argparse
from pathlib import Path
from backend.fund_quant.factors.studies.ashare_event_grid import analyse


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("db",type=Path)
    parser.add_argument("--output",type=Path,required=True)
    options=parser.parse_args()
    analyse(options.db,options.output)

if __name__=="__main__":
    main()
