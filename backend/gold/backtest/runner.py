"""Shared gold backtest conversion and reporting for core engines."""
import numpy as np
from backend.core import Bar


def bars_to_core(bars: list) -> list:
    """GoldBarData → core.Bar 转换"""
    return [Bar(
        symbol=b.symbol, exchange=getattr(b, "exchange", "SHFE"),
        timeframe=getattr(b, "period", "1d"),
        datetime=b.datetime, open=float(b.open), high=float(b.high),
        low=float(b.low), close=float(b.close), volume=float(b.volume),
        extra={"trading_day": b.trading_day} if getattr(b, "trading_day", None) else {},
    ) for b in bars]


def run_gold_engine(engine, core_bars, strategy_name, capital, *, risk_free_rate=0.025):
    report = engine.run()

    trades = list(getattr(engine._execution, "_trades", []) or [])
    fills = getattr(engine._execution, "_fills", []) or []
    signals = list(getattr(engine, "_captured_signals", []) or [])
    start_date = core_bars[0].datetime.strftime("%Y-%m-%d") if core_bars else ""
    end_date = core_bars[-1].datetime.strftime("%Y-%m-%d") if core_bars else ""

    # 基准收益率（买入持有）
    benchmark_returns = None
    if len(core_bars) > 1:
        closes = np.array([b.close for b in core_bars])
        benchmark_returns = (closes[1:] - closes[:-1]) / closes[:-1]

    equity = [e["equity"] for e in report.equity_curve]
    from backend.gold.backtest.report import BacktestReport as GoldBacktestReport
    report_data = GoldBacktestReport().generate(
        equity_curve=equity, trades=trades, capital=capital,
        start_date=start_date, end_date=end_date,
        risk_free_rate=risk_free_rate, benchmark_returns=benchmark_returns,
    )

    # BacktestReport.generate() 从 trade 取 commission，但 FuturesExecutionEngine
    # 写在 Fill 上。从 fills 补上 cost 精度。
    total_commission = sum(getattr(f, "commission", 0) for f in fills)
    close_pnls = [t.get("pnl", 0) for t in trades if t.get("type") == "close"]
    net_pnl = sum(close_pnls) - total_commission
    report_data["cost"]["total_commission"] = round(total_commission, 2)
    report_data["cost"]["net_pnl"] = round(net_pnl, 2)

    return {
        "report": report_data,
        "trades": trades,
        "signals": [{"strategy": strategy_name, "direction": s.direction.value, "price": s.price,
                      "volume": s.volume, "stop_loss": s.stop_loss, "reason": s.reason,
                      "created_at": s.created_at.isoformat() if s.created_at else None}
                     for s in signals],
    }
