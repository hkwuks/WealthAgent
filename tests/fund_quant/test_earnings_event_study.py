from scripts.research.earnings_disclosures import normalise, report_period
from backend.fund_quant.factors.studies.earnings_event_study import after_disclosure, orders


def test_earnings_date_only_never_enters_the_labelled_session():
    days = ["2025-01-23", "2025-01-24", "2025-01-27", "2025-01-28"]
    assert after_disclosure(days, "2025-01-24") == 2
    assert after_disclosure(days, "2025-01-25") == 2
    row = {"entry": 2, "symbol": "601088", "peers": ["601898"], "other": ["601398"]}
    assert orders(row, "issuer")[0] == 2
    assert orders(row, "crowded")[0] == 3


def test_normalisation_requires_earliest_exact_disclosure_and_ignores_revision():
    first = {"symbol": "601088", "title": "中国神华2024年上半年业绩预告",
             "date": "2024-07-15", "url": "finalpage/example.PDF", "timestamp": "2024-07-15T00:00"}
    revised = {**first, "date": "2024-07-17", "title": first["title"] + "更正公告"}
    numeric = {"SECURITY_CODE": "601088", "REPORT_DATE": "2024-06-30 00:00:00",
               "NOTICE_DATE": revised["date"], "PREDICT_FINANCE": "归属于上市公司股东的净利润",
               "PREDICT_TYPE": "预增", "ADD_AMP_LOWER": 10, "ADD_AMP_UPPER": 20}
    exchange = {k: v for k, v in first.items() if k != "timestamp"}
    exchange["added"] = "2024-07-13 20:14:12"
    exchange["url"] = "https://www.sse.com.cn/example.pdf"

    assert report_period(first["title"]) == "2024-06-30"
    assert report_period(revised["title"]) is None
    assert normalise([first, revised], [exchange], [numeric])[0] == []

    events, _ = normalise([first, revised], [exchange], [{**numeric, "NOTICE_DATE": first["date"]}])
    assert len(events) == 1
    assert events[0]["date"] == first["date"] and events[0]["side"] == 1
    assert events[0]["sse_added"] == exchange["added"]
    uncertain = {**numeric, "NOTICE_DATE": first["date"], "ADD_AMP_LOWER": -4}
    assert normalise([first], [], [uncertain])[0] == []
