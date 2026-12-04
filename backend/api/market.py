from fastapi import APIRouter, BackgroundTasks, Query, Body
from typing import Optional, List, Dict
from backend.market_data import market_data_service, INDEX_MAPPING, GLOBAL_INDEX_MAPPING, tencent_batch_symbols
from backend.cache_service import data_cache_service
from backend.market_quotes import TENCENT_BATCH_SIZE, positive_price
from backend.api.schemas import (
    MarketDataResponse,
    IndexDataResponse,
    EtfDataResponse,
)
from collections import Counter
from contextlib import aclosing
from datetime import date, datetime
from fastapi.responses import StreamingResponse
import asyncio
import json
from backend.models import AssetType, MarketData
from loguru import logger


router = APIRouter(prefix="/market", tags=["市场数据"])


@router.get(
    "/stock/{stock_code}",
    response_model=MarketDataResponse,
    summary="获取股票实时行情",
    description="获取A股股票的实时价格和涨跌幅，优先使用缓存，缓存时间1分钟"
)
async def get_stock_price(stock_code: str, use_cache: bool = True):
    """
    获取股票实时行情

    - **stock_code**: 股票代码（如 600519, 000858）
    - **use_cache**: 是否使用缓存（默认True）
    """
    try:
        # 尝试从缓存获取
        if use_cache:
            cached_data = await data_cache_service.get_cached_market_data(stock_code, "stock", ttl=60)
            if cached_data:
                logger.debug(f"股票 {stock_code} 使用缓存数据")
                return MarketDataResponse(
                    success=True,
                    message="获取成功（缓存）",
                    data=MarketData(**cached_data)
                )

        data = await market_data_service.get_stock_price(stock_code)

        if not data:
            return MarketDataResponse(
                success=False,
                message=f"未找到股票 {stock_code} 的行情数据",
                data=None
            )

        # 更新缓存
        await data_cache_service.update_market_cache(stock_code, data.model_dump(), "stock")

        return MarketDataResponse(
            success=True,
            message="获取成功",
            data=data
        )
    except Exception as e:
        logger.error(f"获取股票行情失败: {stock_code}, {e}")
        return MarketDataResponse(
            success=False,
            message=f"获取股票行情失败: {str(e)}",
            data=None
        )


@router.get(
    "/etf/{etf_code}",
    response_model=EtfDataResponse,
    summary="获取ETF实时行情",
    description="获取场内ETF的实时价格、涨跌幅、成交量等信息，优先使用缓存，缓存时间1分钟"
)
async def get_etf_price(etf_code: str, use_cache: bool = True):
    """
    获取ETF实时行情

    - **etf_code**: ETF代码（如 510300, 159915）
    - **use_cache**: 是否使用缓存（默认True）
    """
    try:
        # 尝试从缓存获取
        if use_cache:
            cached_data = await data_cache_service.get_cached_market_data(etf_code, "etf", ttl=60)
            if cached_data:
                logger.debug(f"ETF {etf_code} 使用缓存数据")
                return EtfDataResponse(
                    success=True,
                    message="获取成功（缓存）",
                    data=cached_data
                )

        data = await market_data_service.get_etf_realtime_data(etf_code)

        if not data:
            return EtfDataResponse(
                success=False,
                message=f"未找到ETF {etf_code} 的行情数据",
                data=None
            )

        # 更新缓存
        await data_cache_service.update_market_cache(etf_code, data, "etf")

        return EtfDataResponse(
            success=True,
            message="获取成功",
            data=data
        )
    except Exception as e:
        logger.error(f"获取ETF行情失败: {etf_code}, {e}")
        return EtfDataResponse(
            success=False,
            message=f"获取ETF行情失败: {str(e)}",
            data=None
        )


@router.get(
    "/index/{index_code}",
    response_model=IndexDataResponse,
    summary="获取指数实时行情",
    description="获取国内指数（沪深300、中证500等）的实时数据，优先使用缓存，缓存时间1分钟"
)
async def get_index_price(index_code: str, use_cache: bool = True):
    """
    获取指数实时行情

    - **index_code**: 指数代码（如 000300, 000905, 399006）
    - **use_cache**: 是否使用缓存（默认True）
    """
    try:
        # 尝试从缓存获取
        if use_cache:
            cached_data = await data_cache_service.get_cached_market_data(index_code, "index", ttl=60)
            if _valid_market_quote(cached_data):
                logger.debug(f"指数 {index_code} 使用缓存数据")
                return IndexDataResponse(
                    success=True,
                    message="获取成功（缓存）",
                    data=cached_data
                )

        data = await market_data_service.get_index_market_quote(index_code)

        if not _valid_market_quote(data):
            return IndexDataResponse(
                success=False,
                message=f"未找到指数 {index_code} 的行情数据",
                data=None
            )

        # 更新缓存
        await data_cache_service.update_market_cache(index_code, data, "index")

        return IndexDataResponse(
            success=True,
            message="获取成功",
            data=data
        )
    except Exception as e:
        logger.error(f"获取指数行情失败: {index_code}, {e}")
        return IndexDataResponse(
            success=False,
            message=f"获取指数行情失败: {str(e)}",
            data=None
        )


@router.get(
    "/global-index/{index_code}",
    response_model=IndexDataResponse,
    summary="获取海外指数实时行情",
    description="获取海外指数（纳斯达克、标普500、恒生等）的实时数据，优先使用缓存，缓存时间1分钟"
)
async def get_global_index_price(index_code: str, use_cache: bool = True):
    """
    获取海外指数实时行情

    - **index_code**: 指数代码（如 nasdaq, sp500, hsi）
    - **use_cache**: 是否使用缓存（默认True）
    """
    try:
        # 尝试从缓存获取
        if use_cache:
            cached_data = await data_cache_service.get_cached_market_data(index_code, "global_index", ttl=60)
            if _valid_market_quote(cached_data):
                logger.debug(f"海外指数 {index_code} 使用缓存数据")
                return IndexDataResponse(
                    success=True,
                    message="获取成功（缓存）",
                    data=cached_data
                )

        data = await market_data_service.get_global_index_realtime_data(index_code)

        if not _valid_market_quote(data):
            return IndexDataResponse(
                success=False,
                message=f"未找到海外指数 {index_code} 的行情数据",
                data=None
            )

        # 更新缓存
        await data_cache_service.update_market_cache(index_code, data, "global_index")

        return IndexDataResponse(
            success=True,
            message="获取成功",
            data=data
        )
    except Exception as e:
        logger.error(f"获取海外指数行情失败: {index_code}, {e}")
        return IndexDataResponse(
            success=False,
            message=f"获取海外指数行情失败: {str(e)}",
            data=None
        )


@router.get(
    "/indices",
    summary="获取支持的指数列表",
    description="获取系统支持的国内指数和海外指数列表"
)
async def get_supported_indices():
    """获取支持的指数列表"""
    domestic_hidden = {
        "hsi", "hshk_dividend", "hshkdividend", "sphklowvol", "sp_hkconnect", "ftai",
        "bond_index", "中债综合指数", "中债总指数", "csi_bond", "csi_dividend",
    }
    return {
        "success": True,
        "message": "获取成功",
        "data": {
            "domestic": {
                code: info["name"] for code, info in INDEX_MAPPING.items() if code not in domestic_hidden
            },
            "global": {
                code: info["name"] for code, info in GLOBAL_INDEX_MAPPING.items() if code != "ftse_cashflow"
            }
        }
    }


@router.post(
    "/cache/clear",
    summary="清除缓存",
    description="清除市场数据缓存"
)
async def clear_cache():
    """清除市场数据缓存"""
    try:
        await data_cache_service.clear_cache("market")
        market_data_service.clear_cache()
        return {"success": True, "message": "缓存清除成功"}
    except Exception as e:
        logger.error(f"清除缓存失败: {e}")
        return {"success": False, "message": f"清除缓存失败: {str(e)}"}


@router.get(
    "/cache/info",
    summary="获取缓存信息",
    description="获取缓存状态信息"
)
async def get_cache_info():
    """获取缓存信息"""
    try:
        info = data_cache_service.get_cache_info()
        return {
            "success": True,
            "message": "获取成功",
            "data": info
        }
    except Exception as e:
        logger.error(f"获取缓存信息失败: {e}")
        return {
            "success": False,
            "message": f"获取缓存信息失败: {str(e)}"
        }


# ==================== 批量查询 API ====================

_MARKET_BATCH_TIMEOUT = 8
_MARKET_TIMEOUT_MESSAGE = "本次查询超时"

_BATCH_PROVIDERS = {
    "stock": ("get_stock_price_batch", "get_stock_price"),
    "etf": ("get_etf_price_batch", "get_etf_realtime_data"),
    "index": ("get_index_price_batch", "get_index_market_quote"),
    "global_index": ("get_global_index_price_batch", "get_global_index_realtime_data"),
}


def _valid_market_quote(data):
    return (
        isinstance(data, dict) and positive_price(data.get("price")) is not None
        and not data.get("fallback_from") and data.get("source") != "chinabond_estimate"
    )


async def _check_cache_batch(codes, kind):
    async with asyncio.TaskGroup() as group:
        tasks = {code: group.create_task(data_cache_service.get_cached_market_data(code, kind)) for code in codes}
    return {code: data for code, task in tasks.items() if _valid_market_quote(data := task.result())}


def _group_quote_codes(codes, kind):
    mapping = {"index": INDEX_MAPPING, "global_index": GLOBAL_INDEX_MAPPING}.get(kind, {})
    groups = {}
    for code in codes:
        identity = (code in mapping, mapping.get(code, {}).get("code", code))
        groups.setdefault(identity, []).append(code)
    return {aliases[0]: aliases for aliases in groups.values()}


async def _market_batch(codes, kind, use_cache):
    loop = asyncio.get_running_loop()
    deadline = loop.time() + _MARKET_BATCH_TIMEOUT
    counts = Counter(codes)
    pending = _group_quote_codes(counts, kind)

    async def settle(code, data=None, message=None, *, cached=False, source_code=None):
        for alias in pending.pop(code):
            quote = data
            if data is not None and alias != source_code and data.get("code") == source_code:
                quote = {**data, "code": alias}
            if quote is not None and not cached:
                await data_cache_service.update_market_cache(alias, quote, kind)
            result = {"code": alias, "success": quote is not None, "data": quote}
            if quote is not None:
                result["cached"] = cached
            else:
                result["message"] = message
            for _ in range(counts[alias]):
                yield result

    if use_cache:
        try:
            async with asyncio.timeout_at(deadline):
                cached = await _check_cache_batch(counts, kind)
        except TimeoutError:
            cached = {}
        for code, aliases in list(pending.items()):
            hit = next((alias for alias in aliases if alias in cached), None)
            if hit is not None:
                async for result in settle(code, cached[hit], cached=True, source_code=hit):
                    yield result

    if not pending:
        return

    batch_name, single_name = _BATCH_PROVIDERS[kind]
    batch_provider = getattr(market_data_service, batch_name)
    single_provider = getattr(market_data_service, single_name)
    slots = asyncio.Semaphore(4)

    async def fetch_batch(group):
        try:
            return await batch_provider(group)
        except Exception:
            return {}

    async def fetch_single(code):
        try:
            options = {} if kind == "stock" else {"skip_tencent": True}
            async with slots:
                data = await single_provider(code, **options)
            if isinstance(data, MarketData):
                data = data.model_dump(mode="json")
            if _valid_market_quote(data):
                return data, None
            return None, "暂无可核验行情"
        except TimeoutError:
            return None, _MARKET_TIMEOUT_MESSAGE
        except Exception:
            return None, "行情获取失败"

    def prioritize(codes):
        if kind == "global_index":
            return sorted(codes, key=lambda code: not GLOBAL_INDEX_MAPPING.get(code, {}).get("sina_daily"))
        if kind == "index":
            return sorted(codes, key=lambda code: not (
                INDEX_MAPPING.get(code, {}).get("type") == "bond"
                or INDEX_MAPPING.get(code, {}).get("csi_close")
            ))
        return codes

    batch_codes = list(tencent_batch_symbols(kind, pending))
    batch_set = set(batch_codes)
    batches = {}
    for start in range(0, len(batch_codes), TENCENT_BATCH_SIZE):
        group = batch_codes[start:start + TENCENT_BATCH_SIZE]
        batches[asyncio.create_task(fetch_batch(group))] = group
    singles = {
        asyncio.create_task(fetch_single(code)): code
        for code in prioritize([code for code in pending if code not in batch_set])
    }
    try:
        while (batches or singles) and (remaining := deadline - loop.time()) > 0:
            done, _ = await asyncio.wait(
                batches.keys() | singles.keys(), timeout=remaining, return_when=asyncio.FIRST_COMPLETED,
            )
            if not done:
                break
            for task in done:
                if task in batches:
                    batch = task.result()
                    missing = []
                    for code in batches.pop(task):
                        data = batch.get(code)
                        if _valid_market_quote(data):
                            async for result in settle(code, data, source_code=code):
                                yield result
                        else:
                            missing.append(code)
                    for code in prioritize(missing):
                        singles[asyncio.create_task(fetch_single(code))] = code
                else:
                    code = singles.pop(task)
                    data, message = task.result()
                    async for result in settle(code, data, message, source_code=code):
                        yield result
    finally:
        unfinished = batches.keys() | singles.keys()
        for task in unfinished:
            task.cancel()
        if unfinished:
            # Provider cleanup must not hold open the response after the deadline.
            asyncio.gather(*unfinished, return_exceptions=True)

    for code in list(pending):
        async for result in settle(code, message=_MARKET_TIMEOUT_MESSAGE):
            yield result


async def _batch_response(codes, kind, use_cache):
    results = [result async for result in _market_batch(codes, kind, use_cache)]
    succeeded = sum(result["success"] for result in results)
    return {"success": True, "message": f"批量获取完成，成功 {succeeded}/{len(codes)}", "data": results}


@router.post("/stock/batch", summary="批量获取股票行情")
async def get_stock_price_batch(stock_codes: List[str] = Body(...), use_cache: bool = True):
    return await _batch_response(stock_codes, "stock", use_cache)


@router.post("/index/batch", summary="批量获取指数行情")
async def get_index_price_batch(index_codes: List[str] = Body(...), use_cache: bool = True):
    return await _batch_response(index_codes, "index", use_cache)


@router.post("/global-index/batch", summary="批量获取海外指数行情")
async def get_global_index_price_batch(index_codes: List[str] = Body(...), use_cache: bool = True):
    return await _batch_response(index_codes, "global_index", use_cache)


@router.post("/etf/batch", summary="批量获取ETF行情")
async def get_etf_price_batch(etf_codes: List[str] = Body(...), use_cache: bool = True):
    return await _batch_response(etf_codes, "etf", use_cache)


def _stream_market_batch(codes, kind, use_cache):
    history = BackgroundTasks()

    def event(name, payload):
        return f"event: {name}\ndata: {json.dumps(payload)}\n\n"

    async def stream():
        total = len(codes)
        yield event("start", {"total": total})
        completed = succeeded = 0
        async with aclosing(_market_batch(codes, kind, use_cache)) as results:
            async for result in results:
                completed += 1
                succeeded += result["success"]
                data = result["data"]
                if (
                    data and not result["cached"] and data.get("quote_type") != "close"
                    and data.get("quote_date") in (None, date.today().isoformat())
                ):
                    history.add_task(
                        data_cache_service.save_price_history, result["code"], data["price"], kind,
                        observed_at=datetime.now(),
                    )
                yield event("index", result)
                if completed % 5 == 0 or completed == total:
                    yield event("progress", {
                        "current": completed, "total": total,
                        "success_count": succeeded, "failed_count": completed - succeeded,
                    })
        yield event("complete", {"total": total, "success_count": succeeded, "failed_count": total - succeeded})

    return StreamingResponse(
        stream(), media_type="text/event-stream", background=history,
        headers={"Cache-Control": "no-cache", "Connection": "keep-alive", "X-Accel-Buffering": "no"},
    )


@router.post("/index/batch/stream", summary="流式批量获取指数行情")
async def get_index_price_batch_stream(index_codes: List[str] = Body(...), use_cache: bool = True):
    return _stream_market_batch(index_codes, "index", use_cache)


@router.post("/global-index/batch/stream", summary="流式批量获取海外指数行情")
async def get_global_index_price_batch_stream(index_codes: List[str] = Body(...), use_cache: bool = True):
    return _stream_market_batch(index_codes, "global_index", use_cache)


# ==================== 历史价格 API ====================

@router.get(
    "/price-history/{code}",
    summary="获取价格历史",
    description="获取指定代码的价格历史记录，默认返回最近30天的数据"
)
async def get_price_history(
    code: str,
    data_type: str = Query("index", description="数据类型: index/stock/etf/global_index"),
    days: int = Query(30, description="获取最近几天的数据", ge=1, le=365)
):
    """
    获取价格历史记录

    - **code**: 代码
    - **data_type**: 数据类型
    - **days**: 天数（1-365）
    """
    try:
        history = [
            row for row in await data_cache_service.get_price_history(code, data_type, days)
            if positive_price(row.get("price")) is not None
        ]
        return {
            "success": True,
            "message": f"获取成功，共 {len(history)} 条记录",
            "data": {
                "code": code,
                "type": data_type,
                "days": days,
                "history": history
            }
        }
    except Exception as e:
        logger.error(f"获取价格历史失败 {code}: {e}")
        return {
            "success": False,
            "message": f"获取价格历史失败: {str(e)}",
            "data": None
        }


@router.post(
    "/price-history/clear",
    summary="清除价格历史缓存",
    description="清除指定代码或全部的历史价格缓存"
)
async def clear_price_history(
    code: Optional[str] = Body(None, description="代码，None表示全部"),
    data_type: Optional[str] = Body(None, description="数据类型，None表示全部")
):
    """清除历史价格缓存"""
    try:
        await data_cache_service.clear_price_history(code, data_type)
        return {
            "success": True,
            "message": "历史价格缓存已清除"
        }
    except Exception as e:
        logger.error(f"清除历史价格缓存失败: {e}")
        return {
            "success": False,
            "message": f"清除失败: {str(e)}"
        }
