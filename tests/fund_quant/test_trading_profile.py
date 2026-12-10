import pytest

from backend.fund_quant.core.trading import GOLD_T0_ETFS, infer_trading_profile, validate_strategy_funds


def test_etf_rotation_rejects_off_exchange_fund():
    issues = validate_strategy_funds("etf_rotation_aurora", [{
        "fund_code": "000001", "market_type": "off_exchange", "trade_mode": "t1",
    }])
    assert issues and "调整持仓" in issues[0]["reason"]


def test_etf_rotation_accepts_on_exchange_t1_fund():
    assert not validate_strategy_funds("etf_rotation_aurora", [{
        "fund_code": "510300", "market_type": "on_exchange", "trade_mode": "t1",
    }])



def test_etf_quote_does_not_prove_settlement_rule():
    profile = infer_trading_profile("510300", "沪深300ETF", "ETF", {"price": 4})
    assert profile["market_type"] == "on_exchange"
    assert profile["trade_mode"] is None
    assert profile["trading_profile_needs_confirmation"]
    assert validate_strategy_funds('etf_rotation_aurora', [{'fund_code': '510300', **profile}])


@pytest.mark.parametrize('code', sorted(GOLD_T0_ETFS))
def test_verified_gold_etf_profile_allows_same_day_sale(code):
    profile = infer_trading_profile(code, '黄金ETF', 'ETF', {'price': 4})
    assert profile['market_type'] == 'on_exchange'
    assert profile['trade_mode'] == 't0'
    assert not profile['trading_profile_needs_confirmation']
    assert not validate_strategy_funds('etf_rotation_aurora', [{'fund_code': code, **profile}])


@pytest.mark.parametrize('name,kind', [('黄金ETF联接A', 'ETF'), ('黄金ETF', 'ETF联接')])
def test_gold_etf_feeder_remains_off_exchange_t1_even_with_quote(name, kind):
    profile = infer_trading_profile('000216', name, kind, {'price': 4})
    assert profile['market_type'] == 'off_exchange'
    assert profile['trade_mode'] == 't1'
    assert profile['subscription_confirm_days'] == 1
    assert profile['redemption_confirm_days'] == 1
    assert profile['trading_profile_needs_confirmation']


def test_profile_marks_off_exchange_rules_for_confirmation():
    profile = infer_trading_profile("000001", "普通基金", "混合型")
    assert profile["market_type"] == "off_exchange"
    assert profile["trading_profile_needs_confirmation"]

    issues = validate_strategy_funds("all_weather_aurora", [{"fund_code": "000001"}])
    assert issues and "补充" in issues[0]["reason"]
