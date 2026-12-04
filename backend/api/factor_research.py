"""Fund-quant factor discovery, verification and paper tracking endpoints."""
from __future__ import annotations

import asyncio
from functools import lru_cache

from fastapi import APIRouter, HTTPException
from loguru import logger
from pydantic import BaseModel

from backend.fund_quant.factors.research import ResearchService
from backend.fund_quant.factors.research_data import DEFAULT_SYMBOLS
from backend.fund_quant.factors.research_evaluation import FAMILIES, templates
from backend.fund_quant.backtest.portfolio_research import catalog as portfolio_catalog

router = APIRouter(prefix="/factor-research", tags=["因子挖掘"])


@lru_cache(maxsize=1)
def service():
    return ResearchService()


class TestRequest(BaseModel):
    factor_id: str
    version: int
    settings: dict


class TrackRequest(BaseModel):
    report_id: str | None = None
    strategy_id: str | None = None
    version: int | None = None


def _result(method, *args):
    try:
        return {"success": True, "data": method(*args)}
    except KeyError as error:
        raise HTTPException(404, "没有找到相应记录") from error
    except ValueError as error:
        raise HTTPException(422, str(error)) from error
    except OSError as error:
        raise HTTPException(503, "公开行情暂不可用，请稍后重试") from error


@router.get("/catalog")
def catalog():
    return {"success": True, "data": {"symbols": DEFAULT_SYMBOLS, "families": FAMILIES,
                                      "templates": templates(FAMILIES)}}


@router.get("/workbench")
def workbench():
    return {"success": True, "data": {"strategies": portfolio_catalog(), "methods": service().methods.catalog(),
                                      "reports": service().workbench_reports(), "tracks": service().tracks("portfolio"),
                                      "saved_strategies": service().strategies(),
                                      "condition_factors": service().strategy_factors()}}


@router.post("/workbench/strategies/{name}")
def test_strategy(name: str, payload: dict):
    return _result(service().portfolio, name, payload)


@router.post("/workbench/definitions", status_code=201)
def save_strategy(payload: dict):
    return _result(service().save_strategy, payload)


@router.post("/workbench/definitions/{strategy_id}/{version}/run")
def run_saved_strategy(strategy_id: str, version: int, payload: dict):
    return _result(service().saved_portfolio, strategy_id, version, payload)


@router.post("/workbench/methods/{name}")
def run_method(name: str, payload: dict):
    return _result(service().method, name, payload)


@router.get("/factors")
def list_factors():
    return _result(service().factors)


@router.post("/factors", status_code=201)
def save_factor(payload: dict):
    return _result(service().save, payload)


@router.post("/discover")
def discover(payload: dict):
    return _result(service().discover, payload)


@router.post("/test")
def test_factor(request: TestRequest):
    return _result(service().test, request.factor_id, request.version, request.settings)


@router.get("/reports/{report_id}")
def get_report(report_id: str):
    return _result(service().report, report_id)


@router.get("/tracks")
def list_tracks():
    return _result(service().tracks)


@router.post("/tracks", status_code=201)
def start_track(request: TrackRequest):
    if request.report_id and request.strategy_id is None and request.version is None:
        return _result(service().start, request.report_id)
    if request.strategy_id and request.report_id is None and request.version is not None and request.version > 0:
        return _result(service().start_strategy, request.strategy_id, request.version)
    raise HTTPException(422, "请选择一份已验证报告或一个已保存的策略版本")


@router.get("/tracks/{track_id}")
def get_track(track_id: str):
    return _result(service().track, track_id)


@router.post("/tracks/{track_id}/run")
def run_track(track_id: str):
    return _result(service().run, track_id)


@router.post("/tracks/{track_id}/stop")
def stop_track(track_id: str):
    return _result(service().stop, track_id)


async def track_loop():
    """Check active accounts at startup and throughout the app lifespan."""
    while True:
        try:
            await asyncio.to_thread(lambda: service().run_active())
        except Exception as error:
            logger.warning("因子跟踪本轮更新失败: {}", error)
        await asyncio.sleep(900)
