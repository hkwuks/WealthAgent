import numpy as np

from backend.fund_quant.factors.studies.ashare_peer_factors import known_book, simulate
from backend.fund_quant.backtest.research_inputs import COST


def test_book_available_only_after_known_revision():
    original = {"period": "2024-06-30", "available": "2024-08-20"}
    revised = {"period": "2024-09-30", "available": "2025-03-07"}
    invalid = {"period": "2024-12-31", "available": "2024-12-01"}
    reports = [original, revised, invalid]

    assert known_book(reports, "2025-03-07") == original
    assert known_book(reports, "2025-03-08") == revised
    assert known_book(reports, "2026-03-08") is None


def test_overlap_does_not_turn_over_existing_stock_or_buy_on_terminal_day():
    days = np.array(["2024-01-29", "2024-01-30", "2024-01-31"])
    quotes = np.full((3, 2), 10.0)
    active = np.full((3, 2), True)
    market = {
        "days": days, "codes": ["601398", "601288"],
        "open": quotes, "close": quotes, "execution_factor": np.ones_like(quotes),
        "buyable": active, "sellable": active, "close_sellable": active,
    }
    allocations = {0: ["601398"], 1: ["601398"], 2: ["601288"]}

    retained = simulate(market, allocations, days[0], days[-1], COST, retain_overlap=True)
    reset = simulate(market, allocations, days[0], days[-1], COST)

    assert retained["counts"]["bought"] == retained["counts"]["sold"] == 1
    assert reset["counts"]["bought"] == reset["counts"]["sold"] == 2
    assert retained["final"] > reset["final"]
