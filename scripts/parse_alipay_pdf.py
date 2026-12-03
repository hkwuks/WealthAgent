"""解析已在本地移除个人信息首页的基金交易明细 PDF。

原始 PDF 需先删除首页。解析结果写入 Git 忽略的 data 和 reports 目录。
"""
import argparse
import re
from pathlib import Path

import pandas as pd
import pdfplumber

PROJECT = Path(__file__).resolve().parent.parent


def clean(v) -> str:
    if v is None:
        return ""
    return re.sub(r"\s+", "", str(v))


def parse_dt(raw: str, order_no: str = "", confirm_raw: str = "") -> tuple[str | None, str | None]:
    """把 '2026/11/1\\n7 09:29' 还原成 ('2026-11-17', '09:29')。

    边界情况：
      - 日期单元格被截成单行 '2025/05/0'（日数字溢出到别的单元格）
        → 用订单号前 8 位（YYYYMMDD）补齐，这是最可靠的信源
    """
    s = str(raw or "")
    parts = s.split("\n")

    def _fix(y, mo, d):
        d = int(d)
        if d == 0 and order_no and len(order_no) >= 8 and order_no[:8].isdigit():
            d = int(order_no[6:8])
        if d == 0:
            m = re.search(r"(\d{4})/(\d{1,2})/(\d{1,2})", str(confirm_raw))
            if m:
                d = int(m.group(3))
        return f"{y}-{int(mo):02d}-{d:02d}" if d else None

    def _tm(x):
        tm = re.search(r"(\d{1,2}):(\d{2})", x)
        return f"{int(tm.group(1)):02d}:{tm.group(2)}" if tm else None

    if len(parts) < 2:
        m = re.search(r"(\d{4})/(\d{1,2})/(\d{1,2})", s)
        if not m:
            return None, None
        y, mo, d = m.groups()
        return _fix(y, mo, d), _tm(s)

    head, tail = parts[0].strip(), parts[1].strip()
    m = re.match(r"(\d{4})/(\d{1,2})/(\d{1,2})$", head)
    if not m:
        return None, None
    y, mo, dpart = m.groups()
    tpart = re.match(r"\s*(\d{1,2})", tail)
    day = f"{dpart}{tpart.group(1)}" if tpart else dpart
    return _fix(y, mo, day), _tm(tail)


def num(v) -> float:
    s = clean(v).replace(",", "")
    if s in ("", "/", "-"):
        return 0.0
    try:
        return float(s)
    except ValueError:
        return 0.0


HEADER = ["订单号", "交易时间", "交易类型", "基金名称", "组合基金名称",
          "基金代码", "申请金额", "申请份额", "确认金额", "确认份额",
          "手续费", "确认日期"]

# 由第一次扫描填充：代码 -> 该代码出现过的最长（最完整）名称
_NAMES: dict[str, str] = {}


def canon_name(code: str, fallback: str) -> str:
    best = _NAMES.get(code, "")
    return best if len(best) > len(fallback) else fallback


def scan_names(pdf) -> None:
    """第一遍：收集每个基金代码最完整的名称，用于修复被换行截断的名字。"""
    for page in pdf.pages:
        for table in page.extract_tables():
            for row in table:
                if not row or len(row) < 12:
                    continue
                code = clean(row[5])
                name = clean(row[3])
                if re.fullmatch(r"\d{6}", code) and len(name) > len(_NAMES.get(code, "")):
                    _NAMES[code] = name


def main(pdf_path: str):
    recs = []
    with pdfplumber.open(pdf_path) as pdf:
        scan_names(pdf)
        for pi, page in enumerate(pdf.pages, 1):
            for table in page.extract_tables():
                for row in table:
                    if not row or len(row) < 12:
                        continue
                    vals = [clean(c) for c in row]
                    if vals[0] == "订单号" or "交易时间" in vals[:3]:
                        continue
                    if not re.search(r"\d{4}/", str(row[1])):
                        continue
                    order = clean(row[0])
                    d, t = parse_dt(row[1], order, str(row[11]))
                    d2, _ = parse_dt(row[11], order)
                    # 名字被换行拆断时（如 '国泰中证'），用同代码最长的名字回填
                    fname = vals[3]
                    if len(fname) < 6:
                        fname = canon_name(vals[5], fname)
                    recs.append({
                        "page": pi,
                        "date": d,
                        "time": t,
                        "type": vals[2],
                        "fund_name": fname,
                        "fund_code": vals[5],
                        "apply_amount": num(row[6]),
                        "confirm_amount": num(row[8]),
                        "confirm_shares": num(row[9]),
                        "fee": num(row[10]),
                        "confirm_date": d2,
                    })

    if not recs:
        raise ValueError("未找到可解析的交易记录")
    df = pd.DataFrame(recs)
    df = df[df["date"].notna()].copy()
    df = df.sort_values(["date", "time"]).reset_index(drop=True)

    print(f"成功解析 {len(df)} 条记录。")
    df["year"] = df["date"].str[:4]

    out = PROJECT / "data" / "transactions.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    df.to_json(out, orient="records", force_ascii=False, indent=2)
    print(f"\n-> {out}")

    txt = PROJECT / "reports" / "交易汇总.txt"
    txt.parent.mkdir(parents=True, exist_ok=True)
    with open(txt, "w", encoding="utf-8") as f:
        f.write(df.to_string())
    print(f"-> {txt}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("pdf_without_cover", type=Path, help="已删除个人信息首页的本地 PDF")
    args = parser.parse_args()
    main(args.pdf_without_cover)
