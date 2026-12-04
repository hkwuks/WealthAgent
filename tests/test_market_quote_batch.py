import asyncio
from datetime import date, datetime, timedelta
import json
from unittest.mock import AsyncMock

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest

from backend.api import market
from backend.cache_service import DataCacheService
from backend.fund_valuation import ETF_INDEX_MAPPING, ETF_LINKING_MAPPING, FundValuationService
from backend.market_data import MarketDataService
from backend.market_quotes import dated_close_quote, tencent_quote
from backend.rate_limiter import RateLimiter
from backend.ttl_cache import TtlCache
from backend.valuation_sources import ValuationSignalService


def quote_line(symbol, provider_code=None, days_ago=0):
    fields = [""] * 88
    fields[1:5] = ["测试行情", provider_code or symbol[2:], "100", "98"]
    fields[30] = (date.today() - timedelta(days=days_ago)).strftime("%Y%m%d") + "143000"
    fields[78] = "99"
    return 'v_' + symbol + '="' + "~".join(fields) + '";'


@pytest.fixture
def market_client(monkeypatch):
    service = MarketDataService()
    monkeypatch.setattr(market, "market_data_service", service)
    monkeypatch.setattr(market.data_cache_service, "_cache", TtlCache(default_ttl=60))
    app = FastAPI()
    app.include_router(market.router)
    with TestClient(app) as client:
        yield service, client


@pytest.mark.parametrize(
    "route,provider,single,codes,symbols",
    [
        ("stock", "stock_price_api", "get_stock_price", ["600000", "000001"], ["sh600000", "sz000001"]),
        ("etf", "etf_price_api", "get_etf_realtime_data", ["588000", "159915"], ["sh588000", "sz159915"]),
        ("index", "index_price_api", "get_index_realtime_data", ["000300", "399006"], ["sh000300", "sz399006"]),
        ("global-index", "global_index_api", "get_global_index_realtime_data",
         ["sp500", "nasdaq100"], ["us.INX", "us.NDX"]),
    ],
)
def test_batch_queries_once_and_only_falls_back_for_missing_quote(
    market_client, monkeypatch, route, provider, single, codes, symbols,
):
    service, client = market_client
    batch = AsyncMock(return_value=quote_line(symbols[0]))
    fallback = AsyncMock(return_value={"code": codes[1], "name": "备用源", "price": 101})
    monkeypatch.setattr(getattr(service, provider), "_request_with_retry", batch)
    monkeypatch.setattr(service, single, fallback)
    url = f"/market/{route}/batch"
    response = client.post(url, json=[*codes, codes[0]]).json()
    assert all(row["success"] for row in response["data"])
    assert len(response["data"]) == 3
    assert batch.await_count == 1
    assert batch.await_args.args[1].endswith(",".join(symbols))
    options = {} if route == "stock" else {"skip_tencent": True}
    fallback.assert_awaited_once_with(codes[1], **options)
    if route == "etf":
        assert response["data"][0]["data"]["premium_percent"] == 1.01
    cached = client.post(url, json=codes).json()["data"]
    assert all(row["cached"] for row in cached)
    assert batch.await_count == 1
    client.post(f"{url}?use_cache=false", json=codes)
    assert batch.await_count == 2


def test_market_stream_respects_date_and_does_not_store_close_as_live(market_client, monkeypatch):
    service, client = market_client
    monkeypatch.setattr(service, "get_global_index_price_batch", AsyncMock(return_value={}))
    day = date.today() - timedelta(days=1)
    close = dated_close_quote("dax", "德国 DAX", [(day - timedelta(days=1), 100), (day, 101)], "sina_close")

    async def single(code, *, skip_tencent):
        return close if code == "dax" else None

    monkeypatch.setattr(service, "get_global_index_realtime_data", single)
    history = AsyncMock()
    monkeypatch.setattr(market.data_cache_service, "save_price_history", history)
    response = client.post("/market/global-index/batch/stream", json=["dax", "unknown"])
    assert response.status_code == 200
    rows = [json.loads(line[6:]) for line in response.text.splitlines() if line.startswith("data: ")]
    dax = next(row for row in rows if row.get("code") == "dax")
    assert dax["data"]["source"] == "sina_close"
    assert dax["data"]["quote_date"] == day.isoformat()
    assert rows[-1] == {"total": 2, "success_count": 1, "failed_count": 1}
    history.assert_not_awaited()


def test_timeout_retry_can_use_verified_equity_index_closes(market_client, monkeypatch):
    service, client = market_client
    primary = AsyncMock(return_value={})
    fallback = AsyncMock()
    monkeypatch.setattr(service, "get_index_price_batch", primary)
    monkeypatch.setattr(service, "get_index_realtime_data", fallback)
    day = date.today() - timedelta(days=1)

    def csi_response(_method, _url, *, params, **_kwargs):
        code = params["indexCode"]
        return json.dumps({"data": [
            {"indexCode": code, "tradeDate": (day - timedelta(days=1)).isoformat(), "close": 100},
            {"indexCode": code, "tradeDate": day.isoformat(), "close": 101},
            {"indexCode": "931632", "tradeDate": day.isoformat(), "close": 999},
        ]})

    provider = AsyncMock(side_effect=csi_response)
    monkeypatch.setattr(service.bond_index_api, "_request_with_retry", provider)
    supported = client.get("/market/indices").json()["data"]["domestic"]
    assert "931238" in supported and "931632" not in supported
    for code in ("931238", "931152"):
        response = client.post("/market/index/batch/stream?use_cache=false", json=[code])
        rows = [json.loads(line[6:]) for line in response.text.splitlines() if line.startswith("data: ")]
        row = next(item for item in rows if item.get("code") == code)
        assert row["success"]
        assert row["data"]["code"] == code
        assert row["data"]["source"] == "csi_close"
        assert row["data"]["price"] == 101
        assert row["data"]["quote_date"] == day.isoformat()
        assert row["data"]["quote_type"] == "close"
    fallback.assert_not_awaited()


def test_one_missing_index_fallback_per_instrument(market_client, monkeypatch):
    service, client = market_client
    batch = AsyncMock(return_value={})
    single = AsyncMock(return_value={"code": "hshk_dividend", "name": "测试指数", "price": 101})
    monkeypatch.setattr(service, "get_index_price_batch", batch)
    monkeypatch.setattr(service, "get_index_market_quote", single)
    codes = ["hshk_dividend", "hshkdividend", "hshkdividend"]
    rows = client.post("/market/index/batch?use_cache=false", json=codes).json()["data"]
    assert [row["code"] for row in rows] == codes
    assert [row["data"]["code"] for row in rows] == codes
    batch.assert_awaited_once_with(["hshk_dividend"])
    single.assert_awaited_once_with("hshk_dividend", skip_tencent=True)


def test_stream_returns_independent_bond_before_slow_primary_batch(market_client, monkeypatch):
    service, client = market_client
    monkeypatch.setattr(market, "_MARKET_BATCH_TIMEOUT", 0.08)

    async def slow_batch(_):
        await asyncio.Event().wait()

    async def independent_bond(code, *, skip_tencent):
        if code == "CBA00101":
            return {"code": code, "name": "测试债券指数", "price": 100, "quote_type": "close"}

    monkeypatch.setattr(service, "get_index_price_batch", slow_batch)
    monkeypatch.setattr(service, "get_index_realtime_data", independent_bond)
    response = client.post("/market/index/batch/stream", json=["000300", "CBA00101", "CBA00401"])
    events = [json.loads(line[6:]) for line in response.text.splitlines() if line.startswith("data: ")]
    rows = {row["code"]: row for row in events if "code" in row}
    assert list(rows)[-1] == "000300"
    assert rows["CBA00101"]["success"]
    assert rows["CBA00401"]["message"] == "暂无可核验行情"
    assert rows["000300"]["message"] == "本次查询超时"
    assert events[-1] == {"total": 3, "success_count": 1, "failed_count": 2}


def test_fast_batch_group_returns_while_other_group_is_stalled(market_client, monkeypatch):
    service, client = market_client
    monkeypatch.setattr(market, "_MARKET_BATCH_TIMEOUT", 0.08)

    async def batch(codes):
        if len(codes) == 40:
            await asyncio.Event().wait()
        return {code: {"code": code, "name": "测试股票", "price": 100} for code in codes}

    monkeypatch.setattr(service, "get_stock_price_batch", batch)
    single = AsyncMock()
    monkeypatch.setattr(service, "get_stock_price", single)
    codes = [f"600{index:03d}" for index in range(41)]
    rows = client.post("/market/stock/batch", json=codes).json()["data"]
    assert rows[0]["code"] == codes[-1] and rows[0]["success"]
    assert len(rows) == 41
    assert all(row["message"] == "本次查询超时" for row in rows[1:])
    single.assert_not_awaited()


def test_queued_fallbacks_share_deadline_and_provider_cleanup_does_not_hold_response(monkeypatch):
    async def exercise():
        started = []
        release_cleanup = asyncio.Event()

        async def slow_single(code, *, skip_tencent):
            started.append(code)
            try:
                await asyncio.Event().wait()
            finally:
                await release_cleanup.wait()

        async def get_results():
            return [row async for row in market._market_batch(codes, "index", False)]

        codes = [f"X{index}" for index in range(6)]
        monkeypatch.setattr(market, "_MARKET_BATCH_TIMEOUT", 0.08)
        monkeypatch.setattr(market.market_data_service, "get_index_realtime_data", slow_single)
        try:
            rows = await asyncio.wait_for(get_results(), 0.5)
            assert len(started) == 4
            assert [row["code"] for row in rows] == codes
            assert all(row["message"] == "本次查询超时" for row in rows)
        finally:
            release_cleanup.set()

    asyncio.run(exercise())


def test_quotes_reject_old_data_wrong_symbols_and_zero_values():
    def parts(line):
        return line.split('"')[1].split("~")

    assert tencent_quote("us.NDX", "nasdaq100", parts(quote_line("us.NDX", "IXIC"))) is None
    assert tencent_quote("us.NDX", "nasdaq100", parts(quote_line("us.NDX", days_ago=30))) is None
    today = date.today()
    assert dated_close_quote("bond", "Bond", [(today - timedelta(days=1), 1), (today, 0)], "close") is None


def test_slow_sina_does_not_block_yahoo_fallback(monkeypatch):
    async def exercise():
        service = MarketDataService()
        async def slow_sina(*args):
            await asyncio.Event().wait()
        yahoo = AsyncMock(return_value={"code": "^FTAI", "price": 100, "source": "yfinance_close"})
        monkeypatch.setattr(service.global_index_api, "_get_sina_hk_index_data", slow_sina)
        monkeypatch.setattr(service.global_index_api, "_get_yfinance_index_data", yahoo)
        result = await asyncio.wait_for(
            service.get_global_index_realtime_data("a50", skip_tencent=True), timeout=3,
        )
        assert result["source"] == "yfinance_close"
        yahoo.assert_awaited_once()
    asyncio.run(exercise())


def test_verified_hang_seng_symbol_and_sina_quote_date(monkeypatch):
    async def exercise():
        service = MarketDataService()
        today = date.today()
        fields = ["HSSCHKY", "恒生港股通红利指数", "100", "102"] + ["0"] * 13
        fields.append(today.strftime("%Y/%m/%d"))
        response = 'var hq_str_hkHSSCHKY="' + ",".join(fields) + '";'
        monkeypatch.setattr(service.global_index_api, "_request_with_retry", AsyncMock(return_value=response))
        result = await service.get_index_market_quote("hshkdividend", skip_tencent=True)
        assert result["name"] == "恒生港股通红利指数"
        assert result["quote_date"] == today.isoformat()
        assert result["source"] == "sina"
        assert result["price"] == 102
        fields[0] = "WRONG"
        bad = 'var hq_str_hkHSSCHKY="' + ",".join(fields) + '";'
        monkeypatch.setattr(service.global_index_api, "_request_with_retry", AsyncMock(return_value=bad))
        assert await service.global_index_api._get_sina_hk_index_data("hkHSSCHKY", "test") is None
    asyncio.run(exercise())


@pytest.mark.parametrize("code, global_code", [
    ("ftai", "a50"),
    ("sphklowvol", "sp_hkconnect"), ("sp_hkconnect", "sp_hkconnect"),
])
def test_domestic_aliases_reuse_same_global_index_provider(monkeypatch, code, global_code):
    async def exercise():
        service = MarketDataService()
        quote = {"code": global_code, "price": 100}
        fetch = AsyncMock(return_value=quote)
        monkeypatch.setattr(service.global_index_api, "get_global_index_realtime_data", fetch)
        assert await service.get_index_market_quote(code, skip_tencent=True) == quote
        fetch.assert_awaited_once_with(global_code, skip_tencent=True)
    asyncio.run(exercise())


def test_index_catalog_has_unique_instruments_and_distinguishes_cashflow(market_client):
    _, client = market_client
    catalog = client.get("/market/indices").json()["data"]
    domestic, overseas = catalog["domestic"], catalog["global"]
    assert "ftse_cashflow" in domestic
    assert "自由现金流" in domestic["ftse_cashflow"]
    assert "a50" in overseas and "ftse_cashflow" not in overseas
    assert not set(domestic) & set(overseas)
    for alias in ("bond_index", "中债综合指数", "中债总指数", "csi_bond", "csi_dividend", "ftai"):
        assert alias not in domestic
    assert client.post("/market/index/batch?use_cache=false", json=["ftse_cashflow"]).json()["data"][0]["success"] is False
    assert client.post("/market/global-index/batch?use_cache=false", json=["ftse_cashflow"]).json()["data"][0]["success"] is False


def test_verified_fund_index_and_target_etf_mappings():
    assert {code: ETF_INDEX_MAPPING[code] for code in ("513130", "513180", "513210", "513330")} == {
        "513130": "hstech", "513180": "hstech", "513210": "hsi", "513330": "hsi_internet",
    }
    assert {code: ETF_LINKING_MAPPING[code] for code in ("006479", "000218", "004253", "021674")} == {
        "006479": "159941", "000218": "518800", "004253": "518800", "021674": "517400",
    }
    assert ETF_INDEX_MAPPING["517400"] == "931238"
    assert ETF_INDEX_MAPPING["159545"] == "hshylv"
    assert ETF_LINKING_MAPPING["021457"] == ETF_LINKING_MAPPING["021458"] == "159545"
    assert ETF_LINKING_MAPPING["000071"] == ETF_LINKING_MAPPING["006381"] == "159920"
    assert "000072" not in ETF_LINKING_MAPPING
    assert "000834" not in ETF_LINKING_MAPPING
    assert "513370" not in ETF_INDEX_MAPPING


def test_hk_technology_uses_the_cny_csi_series(monkeypatch):
    async def exercise():
        service = MarketDataService()
        close = AsyncMock(return_value={"code": "931573CNY00", "price": 100, "quote_type": "close"})
        monkeypatch.setattr(service.bond_index_api, "get_csi_index_close", close)
        result = await service.get_index_market_quote("hk_tech", skip_tencent=True)
        close.assert_awaited_once_with("931573CNY00", "中证港股通科技指数（人民币）")
        assert result["code"] == "hk_tech"
    asyncio.run(exercise())


def test_fund_estimation_rejects_previous_day_close(monkeypatch):
    async def exercise():
        old_date = (date.today() - timedelta(days=1)).isoformat()
        fetch = AsyncMock(return_value={"price": 100, "quote_date": old_date, "quote_type": "close"})
        monkeypatch.setattr("backend.fund_valuation.market_data_service.get_index_market_quote", fetch)
        assert await FundValuationService().get_index_realtime_data("hk_tech") is None
        fetch.assert_awaited_once_with("hk_tech")
    asyncio.run(exercise())


def test_sp500_missing_pe_does_not_compute_signal_from_price(monkeypatch):
    service = ValuationSignalService()
    monkeypatch.setattr(service.overseas_api, "_fetch_multpl", lambda: {})
    signal = service.get_signal("sp500")
    assert signal["source"] == "sp500_pe_unavailable"
    assert signal["pe_value"] is None and signal["pe_percentile"] is None
    assert "signal" not in signal


def test_price_history_hides_old_zero_placeholders(market_client, monkeypatch):
    _, client = market_client
    actual = {"timestamp": "2026-12-03", "price": 254.79}
    placeholder = {"timestamp": "2026-12-04", "price": 0}
    monkeypatch.setattr(market.data_cache_service, "get_price_history", AsyncMock(return_value=[actual, placeholder]))
    response = client.get("/market/price-history/H11006").json()
    assert response["data"]["history"] == [actual]


def test_late_background_write_does_not_replace_newer_quote(tmp_path):
    async def exercise():
        cache = DataCacheService(data_dir=tmp_path)
        recent = datetime.now().replace(hour=12, minute=0, second=0, microsecond=0)
        await cache.save_price_history("000300", 101, observed_at=recent)
        await cache.save_price_history("000300", 100, observed_at=recent - timedelta(seconds=1))
        assert await cache.get_price_history("000300") == [
            {"timestamp": recent.isoformat(), "price": 101},
        ]

    asyncio.run(exercise())


def test_cancelling_paced_request_does_not_lose_a_provider_slot():
    async def exercise():
        limiter = RateLimiter(max_concurrent=1, min_interval=0.1)
        async with limiter:
            pass
        waiting = asyncio.create_task(limiter.__aenter__())
        await asyncio.sleep(0)
        waiting.cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiting
        async with asyncio.timeout(0.5):
            async with limiter:
                pass

    asyncio.run(exercise())
