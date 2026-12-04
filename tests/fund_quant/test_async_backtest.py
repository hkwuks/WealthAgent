import asyncio
from threading import Event
from types import SimpleNamespace

import httpx
import pytest
from fastapi import FastAPI

from backend.api import fund_quant, funds
from backend.core import BacktestEngine
from backend.core.strategy import StrategyRegistry
from backend.fund_quant.backtest.vectorized_engine import VectorizedBacktestEngine
from backend.fund_quant.data import storage


@pytest.mark.parametrize("route", ["aurora-run", "run-vectorized"])
def test_backtest_keeps_other_requests_responsive(route, monkeypatch):
    app = FastAPI()
    app.include_router(fund_quant.router)

    @app.get("/health")
    async def health():
        return {"ok": True}

    ran, finish = Event(), Event()
    calls = []
    codes = ["510300", "511010"]
    records = [{"date": "2025-01-03", "nav": 1.0}]

    async def read_funds():
        return [{"fund_code": code} for code in codes]

    def read_nav(codes, first, last):
        calls.append((codes, first, last))
        return dict.fromkeys(codes, records)

    def run_engine(*args):
        ran.set()
        assert finish.wait(3)
        return SimpleNamespace(
            equity_curve=[{"equity": 10000}], total_trades=0, total_return=0, annual_return=0,
            sharpe_ratio=0, max_drawdown=0, volatility=0, n_trading_days=1,
        )

    monkeypatch.setattr(funds, "load_funds_from_file", read_funds)
    monkeypatch.setattr(storage, "get_nav_histories", read_nav)
    monkeypatch.setattr(fund_quant, "validate_strategy_funds", lambda *args: [])
    monkeypatch.setattr(StrategyRegistry, "get", lambda *args: lambda: SimpleNamespace(params={}))
    monkeypatch.setattr(BacktestEngine, "run", run_engine)
    monkeypatch.setattr(VectorizedBacktestEngine, "run", run_engine)

    async def exercise():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            start, end = "2025-01-02", "2025-01-04"
            backtest = asyncio.create_task(client.post(f"/fund-quant/backtest/{route}", json={
                "fund_codes": codes, "start_date": start, "end_date": end, "initial_capital": 10000,
            }))
            try:
                assert await asyncio.to_thread(ran.wait, 2)
                response = await asyncio.wait_for(client.get("/health"), timeout=1)
                assert response.json() == {"ok": True}
                assert not backtest.done()
            finally:
                finish.set()
                result = await backtest
            assert result.json()["data"]["n_trading_days"] == 1
            assert calls == [(codes, start, end)]

    asyncio.run(exercise())
