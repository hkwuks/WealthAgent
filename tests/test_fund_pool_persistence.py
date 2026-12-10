import asyncio
from threading import Barrier

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from backend.api import funds


@pytest.fixture
def fund_pool(tmp_path, monkeypatch):
    path = tmp_path / "funds.json"
    monkeypatch.setattr(funds, "FUNDS_FILE_PATH", str(path))
    app = FastAPI()
    app.include_router(funds.router)
    with TestClient(app) as client:
        yield path, client


def fund(code):
    return dict(fund_code=code, fund_name="测试 ETF", fund_type="ETF", total_shares=100,
                trade_mode="t1", trading_profile_needs_confirmation=False)


def test_added_gold_etf_uses_t0_and_unknown_etf_waits_for_review(fund_pool, monkeypatch):
    _, client = fund_pool
    async def etf_quote(*args):
        return {'price': 4}
    monkeypatch.setattr(funds.market_data_service, 'get_etf_realtime_data', etf_quote)
    for code in ('518880', '510300', '000216'):
        payload = {**fund(code), 'trade_mode': None, 'trading_profile_needs_confirmation': True}
        if code == '000216':
            payload.update(fund_name='黄金ETF联接A', fund_type='ETF联接')
        assert client.post('/funds/add', json=payload).json()['success']
    stored = {row['fund_code']: row for row in client.get('/funds').json()['data']['funds']}
    assert stored['518880']['trade_mode'] == 't0'
    assert not stored['518880']['trading_profile_needs_confirmation']
    assert stored['510300']['trade_mode'] is None
    assert stored['510300']['trading_profile_needs_confirmation']
    assert stored['000216']['market_type'] == 'off_exchange'
    assert stored['000216']['trade_mode'] == 't1'


def test_write_error_keeps_existing_pool(fund_pool, monkeypatch):
    path, client = fund_pool
    assert client.post("/funds/add", json=fund("510300")).json()["success"]
    before = path.read_bytes()

    def reject_replace(*args):
        raise OSError("test write failure")

    monkeypatch.setattr(funds.os, "replace", reject_replace)
    for response in (
        client.post("/funds/add", json=fund("511010")),
        client.put("/funds/510300", json={"total_shares": 200}),
        client.delete("/funds/510300"),
        client.post("/funds/clear"),
    ):
        assert response.json()["success"] is False
    assert path.read_bytes() == before
    assert not list(path.parent.glob("*.tmp"))


@pytest.mark.parametrize("invalid", [b'[{"fund_code":', b'{"fund_code":"510300"}'])
def test_invalid_pool_is_neither_empty_nor_overwritten(fund_pool, invalid):
    path, client = fund_pool
    assert client.get("/funds").json()["success"]
    path.write_bytes(invalid)
    assert client.get("/funds").json()["success"] is False
    assert client.post("/funds/add", json=fund("510300")).json()["success"] is False
    assert client.post("/funds/clear").json()["success"] is False
    assert path.read_bytes() == invalid


@pytest.mark.parametrize("codes", [("510300", "511010"), ("510300", "510300")])
def test_overlapping_adds_commit_without_lost_updates(fund_pool, monkeypatch, codes):
    _, client = fund_pool
    overlap = Barrier(2, timeout=5)

    async def etf_quote(*args):
        await asyncio.to_thread(overlap.wait)

    monkeypatch.setattr(funds.market_data_service, "get_etf_realtime_data", etf_quote)

    async def add():
        return await asyncio.gather(*(funds.add_fund({
            **fund(code), "trading_profile_needs_confirmation": True
        }) for code in codes))

    results = asyncio.run(add())
    assert sum(result["success"] for result in results) == len(set(codes))
    stored = client.get("/funds").json()["data"]["funds"]
    assert sorted(entry["fund_code"] for entry in stored) == sorted(set(codes))
