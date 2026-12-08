"""Public fund distributions; dates are provider data, not verified trade events."""
from concurrent.futures import ThreadPoolExecutor
from datetime import date
import json
from math import isfinite
import re

import requests


URL = "https://fund.eastmoney.com/Data/funddataIndex_Interface.aspx"


def _fetch_public(url, *, params, timeout):
    try:
        with requests.Session() as session:
            session.trust_env = False
            response = session.get(url, params=params, timeout=timeout)
            response.raise_for_status()
            return response
    except requests.RequestException:
        return requests.get(url, params=params, timeout=timeout)


def fetch_dividends(code, start, end, *, requester=None):
    if not isinstance(code, str) or not re.fullmatch(r"[0-9]{6}", code):
        raise ValueError("基金代码必须是六位数字")
    start, end = date.fromisoformat(start), date.fromisoformat(end)
    if start > end or start.year < 1900 or end.year - start.year > 30:
        raise ValueError("分红查询日期范围无效")
    requester = requester or _fetch_public
    def fetch_year(year):
        events = []
        cache = {}
        def page(number):
            if number not in cache:
                response = requester(URL, params={"dt": "8", "page": str(number), "rank": "BZDM",
                    "sort": "asc", "gs": "", "ftype": "", "year": str(year)}, timeout=(3, 5))
                response.raise_for_status()
                meta = re.search(r"var\s+pageinfo\s*=\s*(\[[^;]+\])", response.text)
                data = re.search(r"var\s+jjfh_data\s*=\s*(\[.*?\])\s*;\s*var\s+jjfh_jjgs", response.text, re.S)
                if not meta or not data:
                    raise ValueError("分红数据源返回格式无效")
                info, rows = json.loads(meta.group(1)), json.loads(data.group(1))
                if len(info) < 3 or not isinstance(rows, list) or any(not isinstance(row, list) or len(row) < 6 for row in rows):
                    raise ValueError("分红数据源缺少必要字段")
                if not 0 <= int(info[0]) <= 10000 or int(info[2]) != number:
                    raise ValueError("分红数据源分页无效")
                if any(not isinstance(row[0], str) or not re.fullmatch(r"[0-9]{6}", row[0]) for row in rows):
                    raise ValueError("分红数据源基金代码无效")
                if any(rows[i][0] > rows[i + 1][0] for i in range(len(rows) - 1)):
                    raise ValueError("分红数据源未按基金代码排序")
                for other_number, (_, other_rows) in cache.items():
                    if rows and other_rows and ((other_number < number and other_rows[-1][0] > rows[0][0]) or
                                                (other_number > number and rows[-1][0] > other_rows[0][0])):
                        raise ValueError("分红数据源跨页顺序不一致")
                cache[number] = (int(info[0]), rows)
            return cache[number]

        total, first_rows = page(1)
        if (total == 0 and first_rows) or (total > 0 and not first_rows):
            raise ValueError("分红数据源分页与记录不一致")
        low, high = 1, total
        while low <= high:
            mid = (low + high) // 2
            _, rows = page(mid)
            if not rows:
                raise ValueError("分红数据源存在空页")
            if rows[-1][0] < code:
                low = mid + 1
            else:
                high = mid - 1
        for number in range(low, total + 1):
            _, rows = page(number)
            if not rows:
                raise ValueError("分红数据源存在空页")
            if rows[0][0] > code:
                break
            for row in rows:
                if row[0] != code:
                    continue
                record, ex_day, amount, paid = row[2:6]
                if not ex_day or not amount:
                    raise ValueError("分红记录缺少除息日期或金额")
                ex = date.fromisoformat(ex_day)
                value = float(amount)
                if not isfinite(value) or value <= 0:
                    raise ValueError("分红金额无效")
                record_date = date.fromisoformat(record) if record else None
                payment_date = date.fromisoformat(paid) if paid else None
                if (record_date and record_date > ex) or (payment_date and payment_date < ex):
                    raise ValueError("分红事件日期顺序无效")
                if start <= ex <= end:
                    events.append({"fund_code": code, "date": ex.isoformat(),
                        "record_date": record_date.isoformat() if record_date else None,
                        "payment_date": payment_date.isoformat() if payment_date else None,
                        "dividend_per_share": value, "source": "eastmoney_fund_distributions",
                        "announcement_date": None})
        return events

    years = range(start.year - 1, end.year + 1)
    with ThreadPoolExecutor(max_workers=min(3, len(years))) as pool:
        events = [event for batch in pool.map(fetch_year, years) for event in batch]
    unique = {(event["date"], event["record_date"], event["payment_date"], event["dividend_per_share"]): event
              for event in events}
    return sorted(unique.values(), key=lambda event: (event["date"], event["record_date"] or ""))
