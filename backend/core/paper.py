"""Paper trading engine — domain-agnostic base for live/paper trading"""
from __future__ import annotations

from abc import ABC, abstractmethod
from copy import deepcopy
from dataclasses import asdict, dataclass, field
from datetime import date, datetime, timedelta
from typing import Optional
from threading import RLock
from math import isclose, isfinite
import os
import uuid

from .signal import Signal, Direction, Fill
from .strategy import Strategy, StrategyContext, StrategyRegistry
from .backtest import T1ExecutionEngine, CostModel, NoCost, FundLot, PricedFundOrder, slice_fund_lots
from .risk import RiskPipeline, RiskContext, RiskLevel, mark_fund_risk, fund_signal_verdicts
from .data import FundCashDistribution, FundNavPoint, Bar


@dataclass
class PaperTradeSession:
    """Paper trading session state — persisted to disk"""
    session_id: str
    strategy_name: str
    symbols: list[str]
    initial_capital: float
    cash: float
    positions: dict = field(default_factory=dict)  # symbol -> {shares, avg_price}
    equity_curve: list = field(default_factory=list)
    trade_log: list = field(default_factory=list)
    last_run_date: Optional[str] = None
    created_at: str = ""
    status: str = "running"
    params: dict = field(default_factory=dict)
    pending_orders: list = field(default_factory=list)
    strategy_state: dict = field(default_factory=dict)
    risk_state: dict = field(default_factory=dict)
    last_decisions: list = field(default_factory=list)
    confirmation_delays: dict | None = None
    execution_state: dict = field(default_factory=dict)
    cash_available: float | None = None
    nav_checkpoint: dict | None = None
    nav_observations: dict = field(default_factory=dict)
    nav_corrections: list = field(default_factory=list)
    nav_fee_inputs: dict = field(default_factory=dict)
    cash_distributions: dict = field(default_factory=dict)
    dividend_log: list = field(default_factory=list)

    def nav_audit_from(self) -> str | None:
        checkpoint = self.nav_checkpoint or {}
        cutoff = checkpoint.get("last_run_date")
        first_observed = min(self.nav_fee_inputs, default=None)
        if first_observed is None:
            return None
        if cutoff:
            # A checkpoint that preserved an older ledger can only replay later dates.
            return (date.fromisoformat(cutoff) + timedelta(days=1)).isoformat()
        return min(first_observed, self.created_at[:10] or first_observed)


class PaperTradeEngine(ABC):
    """Paper trading engine — domain-agnostic base class.

    Subclasses implement persistence (_load_session / _save_session / _list_sessions).
    Uses T1ExecutionEngine internally for order execution and position tracking.
    """

    def __init__(self, state_dir: str = "paper_trade_states"):
        self._state_dir = state_dir
        self._session_lock = RLock()
        os.makedirs(state_dir, exist_ok=True)
        self._risk_pipeline = RiskPipeline()
        self._cost_model: CostModel = NoCost()

    # ── Subclass hooks ──

    @abstractmethod
    def _load_session(self, session_id: str) -> Optional[PaperTradeSession]:
        ...

    @abstractmethod
    def _save_session(self, session: PaperTradeSession):
        ...

    @abstractmethod
    def _list_sessions(self) -> list[PaperTradeSession]:
        ...

    # ── Public API ──

    def start(self, strategy_name: str, symbols: list[str],
              initial_capital: float = 100000.0,
              params: dict = None, *, confirmation_delays: dict | None = None) -> PaperTradeSession:
        if not symbols:
            raise ValueError("symbols must not be empty")
        if not isfinite(initial_capital) or initial_capital <= 0:
            raise ValueError("初始资金必须大于零")
        session = PaperTradeSession(
            session_id=uuid.uuid4().hex[:12],
            strategy_name=strategy_name,
            symbols=list(symbols),
            initial_capital=initial_capital,
            cash=initial_capital,
            created_at=datetime.now().isoformat(),
            status="running",
            params=deepcopy(params or {}),
            confirmation_delays=deepcopy(confirmation_delays),
        )
        self._save_session(session)
        return session

    def daily_run(self, session_id: str, nav_data: dict[str, list[dict]],
                  run_date: Optional[date] = None, *, confirmation_delays: dict | None = None,
                  expected_progress: tuple[str | None, int] | None = None,
                  cash_distributions: dict[str, list[FundCashDistribution]] | None = None) -> Optional[PaperTradeSession]:
        """Execute one day of paper trading."""
        with self._session_lock:
            return self._daily_run(session_id, nav_data, run_date, confirmation_delays=confirmation_delays,
                                   expected_progress=expected_progress, cash_distributions=cash_distributions)

    def _daily_run(self, session_id: str, nav_data: dict[str, list[dict]],
                   run_date: Optional[date], *, confirmation_delays: dict | None = None,
                   expected_progress: tuple[str | None, int] | None = None,
                   cash_distributions: dict[str, list[FundCashDistribution]] | None = None) -> Optional[PaperTradeSession]:
        session = self._load_session(session_id)
        if session is None or session.status != "running":
            return session
        if expected_progress is not None and expected_progress != (session.last_run_date, len(session.nav_corrections)):
            return session

        nav_by_day = self._nav_by_day(session.symbols, nav_data)
        correction_count = len(session.nav_corrections)
        distributions = dict(session.cash_distributions)
        for symbol, events in (cash_distributions or {}).items():
            distributions[symbol] = [asdict(event) for event in events]
        session = self._replay_corrections(session, nav_by_day, distributions)
        session.cash_distributions = distributions
        changed = len(session.nav_corrections) != correction_count
        today = run_date or date.today()
        today_str = today.isoformat()
        if not session.last_run_date or session.last_run_date < today_str:
            today_prices = nav_by_day.get(today_str, {})
            if today_prices:
                if session.confirmation_delays is None:
                    session.confirmation_delays = deepcopy(confirmation_delays)
                if session.nav_checkpoint is None or not session.nav_fee_inputs:
                    # A legacy ledger has no record of the fee inputs used before this checkpoint.
                    snapshot = asdict(session)
                    for key in ("nav_checkpoint", "nav_observations", "nav_corrections", "nav_fee_inputs",
                                "cash_distributions"):
                        snapshot.pop(key)
                    session.nav_checkpoint = snapshot
                fee_inputs = self._capture_fee_inputs(session.symbols)
                if self._execute_session(session, today, today_prices, fee_inputs):
                    session.nav_observations[today_str] = today_prices
                    session.nav_fee_inputs[today_str] = fee_inputs
                    changed = True
        if changed:
            self._save_session(session)
        return session

    def _replay_corrections(self, session: PaperTradeSession, nav_by_day: dict,
                            distributions: dict) -> PaperTradeSession:
        audit_from = session.nav_audit_from()
        if audit_from is None:
            return session
        observations = deepcopy(session.nav_observations)
        snapshots = dict(session.nav_fee_inputs)
        changes = []
        fee_inputs = snapshots[min(snapshots)]
        for day in sorted(set(observations) | nav_by_day.keys()):
            if day < audit_from or day > session.last_run_date:
                continue
            # A newly backfilled day inherits the last observed fee schedule as of that day.
            fee_inputs = snapshots.get(day, fee_inputs)
            for symbol, amended in nav_by_day.get(day, {}).items():
                prices = observations.setdefault(day, {})
                previous = prices.get(symbol)
                if previous != amended:
                    changes.append({"date": day, "symbol": symbol, "previous": previous, "revised": amended})
                    prices[symbol] = amended
            if day in observations:
                snapshots[day] = fee_inputs
        for symbol, rows in distributions.items():
            previous = {FundCashDistribution(**row) for row in session.cash_distributions.get(symbol, [])}
            revised = {FundCashDistribution(**row) for row in rows}
            for event in sorted(previous ^ revised, key=lambda event: event.key):
                if audit_from <= event.record_date <= session.last_run_date:
                    changes.append({"date": event.record_date, "symbol": symbol, "kind": "cash_dividend",
                                    "previous": asdict(event) if event in previous else None,
                                    "revised": asdict(event) if event in revised else None})
        if not changes:
            return session
        updated = PaperTradeSession(**deepcopy(session.nav_checkpoint))
        updated.cash_distributions = distributions
        for day, prices in sorted(observations.items()):
            if day < audit_from:
                continue
            if not self._execute_session(updated, date.fromisoformat(day), prices, snapshots[day]):
                raise ValueError("策略当前不可用，无法按修正净值重算模拟账本")
        updated.nav_checkpoint = session.nav_checkpoint
        updated.nav_observations = observations
        updated.nav_fee_inputs = snapshots
        updated.nav_corrections = [*session.nav_corrections, {
            "recorded_at": datetime.now().isoformat(),
            "affected_from": min(item["date"] for item in changes),
            "changes": changes,
            "previous": {
                "cash": session.cash, "cash_available": session.cash_available,
                "positions": session.positions, "pending_orders": session.pending_orders,
                "equity_curve": session.equity_curve, "trade_log": session.trade_log,
                "dividend_log": session.dividend_log, "cash_distributions": session.cash_distributions,
                "execution_state": session.execution_state,
            },
        }]
        return updated

    def _capture_fee_inputs(self, symbols: list[str]) -> dict | None:
        return None

    def _cost_for_inputs(self, inputs: dict | None) -> CostModel:
        return self._cost_model

    def _execute_session(self, session: PaperTradeSession, today: date, today_prices: dict[str, float],
                         fee_inputs: dict | None = None) -> bool:
        today_str = today.isoformat()
        execution = T1ExecutionEngine(confirmation_delays=session.confirmation_delays,
                                      cost_model=self._cost_for_inputs(fee_inputs))
        execution.set_capital(session.cash)
        state = session.execution_state
        execution.set_fund_distributions([FundCashDistribution(**row)
                                          for rows in session.cash_distributions.values() for row in rows])
        execution._distribution_entitlements = dict(state.get("distribution_entitlements", {}))
        execution._unpaid_dividends = dict(state.get("unpaid_dividends", {}))
        execution._session_numbers = dict(state.get("session_numbers", {}))
        execution._redemption_receivables = {int(key): value for key, value in state.get("redemption_receivables", {}).items()}
        execution._priced = {oid: PricedFundOrder(**data) for oid, data in state.get("priced", {}).items()}
        execution._current_prices = dict(state.get("current_prices", {}))
        execution._bar_index = state.get("bar_index", 0)
        for sym, pd in (session.positions or {}).items():
            shares = pd.get("shares", 0) if isinstance(pd, dict) else pd
            if shares > 0:
                from .signal import Position
                execution._positions[sym] = Position(
                    symbol=sym, direction=Direction.LONG,
                    volume=shares, avg_price=pd.get("avg_price", 0) if isinstance(pd, dict) else 0,
                )
        if "fund_lots" in state:
            execution._fund_lots = {symbol: [FundLot(**lot) for lot in lots]
                                    for symbol, lots in state["fund_lots"].items()}
        else:
            self._restore_fund_lots(execution, session.trade_log)

        for item in session.pending_orders:
            fields = dict(item["signal"])
            fields["direction"] = Direction(fields["direction"])
            if fields.get("created_at"):
                fields["created_at"] = datetime.fromisoformat(fields["created_at"])
            signal = Signal(**fields)
            order = execution.submit(signal)
            execution._pending[order.id] = (signal, item["matched_bars"], item["submit_date"])
        for sym, position in session.positions.items():
            if isinstance(position, dict) and position.get("entry_date"):
                execution._entry_dates[sym] = date.fromisoformat(position["entry_date"])

        # Init strategy
        try:
            strategy_cls = StrategyRegistry.get(session.strategy_name)
        except KeyError:
            return False
        strategy = strategy_cls()
        strategy.params.update(session.params)

        from .event import EventBus
        bus = EventBus()
        ctx = StrategyContext(bus)
        ctx.execution = execution
        strategy.on_init(ctx)
        for key, value in session.strategy_state.items():
            setattr(strategy, key, value)

        for symbol in session.symbols:
            if symbol in today_prices:
                execution.on_bar(FundNavPoint(fund_code=symbol, date=today, nav=today_prices[symbol]))
        ctx.portfolio_value = execution.portfolio_value
        signals_published = []
        def _capture(event):
            signals_published.append(event.payload)
        bus._subscribers.setdefault("signal.generated", []).append(_capture)

        missing_nav = [sym for sym in session.symbols if sym not in today_prices]
        if not missing_nav or strategy.requires_complete_session:
            for sym in session.symbols:
                if sym in today_prices:
                    strategy.on_data(FundNavPoint(fund_code=sym, date=today, nav=today_prices[sym]))
        if missing_nav:
            signals_published.clear()
        else:
            strategy.on_session_end(today)

        # Risk + submit
        risk_pipeline = self._risk_for_session(session, execution)
        projected = execution.projected_portfolio()
        previous_equity = session.equity_curve[-1]["equity"] if session.equity_curve else session.initial_capital
        peak = session.risk_state.get("peak_value")
        if peak is None:
            peak = max((point["equity"] for point in session.equity_curve), default=session.initial_capital)
        risk_ctx = RiskContext(
            peak_value=max(peak, session.initial_capital),
            positions=[p.symbol for p in execution.positions()],
            extra={"as_of_date": today, "portfolio": projected, "initial_capital": session.initial_capital,
                   "day_start_equity": previous_equity},
        )
        mark_fund_risk(risk_ctx, execution.portfolio_value)
        session.risk_state["peak_value"] = risk_ctx.peak_value
        session.last_decisions = []
        for signal in signals_published:
            rejection = next((r for r in fund_signal_verdicts(risk_pipeline, risk_ctx, signal)
                              if r.level == RiskLevel.REJECT), None)
            reason = (rejection.reason or "风控未通过") if rejection else None
            session.last_decisions.append({"symbol": signal.symbol, "direction": signal.direction.value,
                                           "status": "rejected" if reason else "pending", "reason": reason})
            if not reason:
                order = execution.submit(signal)
                if order:
                    risk_pipeline.signal_submitted(signal, risk_ctx)
                    if signal.direction == Direction.LONG:
                        value = (signal.price or today_prices[signal.symbol]) * signal.volume
                        projected["cash"] -= value
                        projected["positions"][signal.symbol] = projected["positions"].get(signal.symbol, 0) + value

        session.pending_orders = []
        for signal, matched_bars, submit_date in execution._pending.values():
            fields = asdict(signal)
            fields["direction"] = signal.direction.value
            if signal.created_at:
                fields["created_at"] = signal.created_at.isoformat()
            session.pending_orders.append({"signal": fields, "matched_bars": matched_bars,
                                           "submit_date": submit_date or today_str})
        session.strategy_state = {key: value for key, value in vars(strategy).items()
                                  if key not in ("ctx", "params")}
        self._save_risk_state(session, risk_pipeline)

        # Persist state
        session.cash = execution._capital
        session.cash_available = execution.available_cash
        session.execution_state = {
            "session_numbers": execution._session_numbers,
            "redemption_receivables": execution._redemption_receivables,
            "priced": {oid: asdict(priced) for oid, priced in execution._priced.items()},
            "current_prices": execution._current_prices,
            "bar_index": execution._bar_index,
            "distribution_entitlements": execution._distribution_entitlements,
            "unpaid_dividends": execution._unpaid_dividends,
            "fund_lots": {symbol: [asdict(lot) for lot in lots]
                          for symbol, lots in execution._fund_lots.items()},
        }
        session.positions = {p.symbol: {"shares": p.volume, "avg_price": p.avg_price,
                                         "entry_date": execution._entry_dates[p.symbol].isoformat()
                                         if execution._entry_dates.get(p.symbol) else None}
                             for p in execution.positions()}
        session.equity_curve.append({"date": today_str, "equity": round(execution.portfolio_value, 2),
                                     "cash": round(execution.available_cash, 2), "missing_nav": missing_nav})
        session.trade_log.extend(execution.get_trade_log())
        session.dividend_log.extend(execution.dividend_log)
        session.last_run_date = today_str
        return True

    @staticmethod
    def _restore_fund_lots(execution: T1ExecutionEngine, trade_log: list[dict]) -> None:
        for position in execution.positions():
            lots = []
            for trade in trade_log:
                if trade.get("symbol") != position.symbol or not trade.get("volume"):
                    continue
                volume = trade["volume"]
                if trade.get("action") in ("buy", "add"):
                    lots.append(FundLot(trade.get("date"), volume, trade["price"]))
                elif trade.get("action") == "sell":
                    lots = slice_fund_lots(lots, volume, sum(lot.volume for lot in lots))
            if isclose(sum(lot.volume for lot in lots), position.volume, abs_tol=1e-8):
                execution._fund_lots[position.symbol] = lots
            else:
                execution._fund_lots[position.symbol] = [FundLot(None, position.volume, position.avg_price)]

    def stop(self, session_id: str) -> Optional[PaperTradeSession]:
        with self._session_lock:
            s = self._load_session(session_id)
            if s is None:
                return None
            s.status = "stopped"
            self._save_session(s)
            return s

    def get_status(self, session_id: str) -> Optional[PaperTradeSession]:
        return self._load_session(session_id)

    def list_sessions(self) -> list[dict]:
        sm = []
        for s in self._list_sessions():
            days = len(s.equity_curve)
            init = s.initial_capital
            lv = s.equity_curve[-1]["equity"] if s.equity_curve else init
            tr = (lv - init) / init if init > 0 else 0
            sharp = 0.0
            if len(s.equity_curve) >= 3:
                rets = []
                for i in range(1, len(s.equity_curve)):
                    pv = s.equity_curve[i-1].get("equity", 0)
                    cv = s.equity_curve[i].get("equity", 0)
                    if pv > 0:
                        rets.append(cv / pv - 1)
                if rets:
                    ar = sum(rets) / len(rets)
                    vr = sum((r - ar) ** 2 for r in rets) / len(rets)
                    std = vr ** 0.5
                    if std > 0:
                        sharp = round(ar / std * (252 ** 0.5), 4)
            sm.append({"session_id": s.session_id, "strategy_name": s.strategy_name,
                        "status": s.status, "days_run": days, "total_return": round(tr, 4),
                        "current_value": round(lv, 2), "sharpe": sharp, "last_run": s.last_run_date})
        return sm

    @staticmethod
    def _nav_by_day(symbols: list[str], nav_data: dict[str, list[dict]]) -> dict[str, dict[str, float]]:
        result: dict[str, dict[str, float]] = {}
        for sym in symbols:
            for r in nav_data.get(sym, []):
                rd = r.get("date")
                if isinstance(rd, str):
                    rd = date.fromisoformat(rd)
                if not rd:
                    continue
                nav = r.get("nav") or r.get("adjusted_nav")
                if nav is not None and isfinite(float(nav)) and float(nav) > 0:
                    result.setdefault(rd.isoformat(), {}).setdefault(sym, float(nav))
        return result

    def _risk_for_session(self, session: PaperTradeSession, execution: T1ExecutionEngine) -> RiskPipeline:
        return self._risk_pipeline

    def _save_risk_state(self, session: PaperTradeSession, pipeline: RiskPipeline) -> None:
        pass

    def set_risk_pipeline(self, pipeline: RiskPipeline):
        self._risk_pipeline = pipeline

    def set_cost_model(self, cost_model: CostModel):
        self._cost_model = cost_model
