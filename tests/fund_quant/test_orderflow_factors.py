from backend.fund_quant.factors.studies.orderflow_factors import COST, matching, replay, trade


def test_trade_respects_quote_side_cash_and_visible_size():
    ask = [[53_403_000, 100_000, 100_100, 200, 12_000, 100_000]]
    buy = trade("000001", "2026-07-01", ask, COST, cash=50_000)
    assert buy["quantity"] == 1_200
    assert buy["price"] > 10.01 and -buy["cash_change"] < 50_000
    assert trade("000001", "2026-07-02", ask, COST, shares=1_200) is None


def test_replay_only_sells_on_t_plus_one_and_keeps_blocked_inventory():
    ask = [53_403_000, 100_000, 100_100, 12_000, 12_000, 100_000]
    bid = [34_503_000, 101_000, 101_100, 12_000, 12_000, 100_000]
    days = ["2026-07-01", "2026-07-02", "2026-07-03"]
    panel = {
        days[0]: {"quotes": {"000001": {"buy": [ask], "sell": [bid], "close": 100_000}}},
        days[1]: {"quotes": {"000001": {"buy": [], "sell": [], "close": 100_000}}},
        days[2]: {"quotes": {"000001": {"buy": [], "sell": [bid], "close": 101_000}}},
    }
    inputs = ({days[0]: "000001"}, {days[0]: days[1]}, COST)
    held = replay(panel, days[:2], *inputs)
    assert held["unliquidated"] == 1_200
    assert [fill["side"] for fill in held["fills"]] == ["buy"]
    sold = replay(panel, days, *inputs)
    assert sold["counts"]["late_sell"] == 1
    assert sold["fills"][-1]["day"] == days[2] and sold["unliquidated"] == 0


def test_matched_peer_uses_same_venue_and_non_signal_band():
    day = "2026-07-01"
    factors = {
        "000001": {"exchange": "SZ", "imbalance": .9, "turnover": 1e7},
        "600000": {"exchange": "SH", "imbalance": .5, "turnover": 1e7},
        "000002": {"exchange": "SZ", "imbalance": .9, "turnover": 1e7},
        "000003": {"exchange": "SZ", "imbalance": .5, "turnover": 1.4e7},
    }
    result = matching({day: {"factors": factors}}, [day], "imbalance", (.2, .75))
    assert result[day] == [("000001", "000003"), ("000002", "000003")]
