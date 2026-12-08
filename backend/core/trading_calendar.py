"""Public exchange sessions for deciding when a daily signal can execute."""
from datetime import date
from functools import lru_cache


@lru_cache(maxsize=1)
def _sessions(as_of: date):
    import requests
    import py_mini_racer
    from akshare.tool.trade_date_hist import hk_js_decode

    response = requests.get("https://finance.sina.com.cn/realstock/company/klc_td_sh.txt", timeout=(3, 5))
    response.raise_for_status()
    decoder = py_mini_racer.MiniRacer()
    decoder.eval(hk_js_decode)
    encoded = response.text.split("=", 1)[1].split(";", 1)[0].replace('"', "")
    return tuple(date.fromisoformat(value[:10]) for value in decoder.call("d", encoded))


def next_exchange_session(day: date, *, as_of: date) -> date:
    sessions = _sessions(as_of)
    if day not in sessions:
        raise ValueError(f"{day} 不在交易日历中")
    following = next((session for session in sessions if session > day), None)
    if following is None:
        raise ValueError(f"交易日历缺少 {day} 之后的交易日")
    return following
