"""基金域模拟交易引擎 — 继承 core.PaperTradeEngine + 基金特有设置"""
from __future__ import annotations

import json
from copy import deepcopy
from datetime import datetime
import os
import time
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Optional

from backend.core import PaperTradeEngine, PaperTradeSession, RiskPipeline
from ..risk.risk_checks import (
    ConfidenceCheck, CooldownCheck, MinHoldingCheck,
    FundPositionLimitCheck, ConcentrationCheck,
    LiquidityCheck, CashReserveCheck,
)
from ..adapter import FundCostModelAdapter


class FundPaperEngine(PaperTradeEngine):
    """基金域模拟交易引擎 — JSON 持久化 + 基金特有风控/成本"""

    def __init__(self, state_dir: str = "paper_trade_states"):
        super().__init__(state_dir)
        pipeline = RiskPipeline()
        pipeline.add(ConfidenceCheck(min_confidence=0.6))
        pipeline.add(CooldownCheck(cooldown_days=5))
        pipeline.add(MinHoldingCheck(min_days=7))
        pipeline.add(FundPositionLimitCheck(max_position_pct=0.3))
        pipeline.add(ConcentrationCheck(max_pct=0.4))
        pipeline.add(LiquidityCheck(max_redemption_pct=0.2))
        pipeline.add(CashReserveCheck(min_cash_pct=0.05))
        self.set_risk_pipeline(pipeline)
        self.set_cost_model(FundCostModelAdapter())

    def _risk_for_session(self, session, execution):
        pipeline = deepcopy(self._risk_pipeline)
        for check in pipeline.checks:
            if isinstance(check, CooldownCheck):
                check._signal_history = {code: [datetime.fromisoformat(stamp) for stamp in stamps]
                                         for code, stamps in session.risk_state.get("cooldown", {}).items()}
            elif isinstance(check, MinHoldingCheck):
                check._holding_start = dict(execution._entry_dates)
        return pipeline

    def _save_risk_state(self, session, pipeline):
        for check in pipeline.checks:
            if isinstance(check, CooldownCheck):
                session.risk_state["cooldown"] = {code: [stamp.isoformat() for stamp in stamps]
                                                   for code, stamps in check._signal_history.items()}

    def _session_path(self, session_id: str) -> Path:
        return Path(self._state_dir) / f"{session_id}.json"

    def _load_session(self, session_id: str) -> Optional[PaperTradeSession]:
        path = self._session_path(session_id)
        if not path.exists():
            return None
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            return PaperTradeSession(**data)
        except Exception:
            return None

    def _save_session(self, session: PaperTradeSession):
        path = self._session_path(session.session_id)
        data = {
            "session_id": session.session_id,
            "strategy_name": session.strategy_name,
            "symbols": session.symbols,
            "initial_capital": session.initial_capital,
            "cash": session.cash,
            "positions": session.positions,
            "equity_curve": session.equity_curve,
            "trade_log": session.trade_log,
            "last_run_date": session.last_run_date,
            "created_at": session.created_at,
            "status": session.status,
            "params": session.params,
            "pending_orders": session.pending_orders,
            "strategy_state": session.strategy_state,
            "risk_state": session.risk_state,
            "last_decisions": session.last_decisions,
        }
        payload = json.dumps(data, ensure_ascii=False, indent=2)
        temporary = None
        try:
            with NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as handle:
                temporary = Path(handle.name)
                handle.write(payload)
            for attempt in range(5):
                try:
                    os.replace(temporary, path)
                    break
                except PermissionError:
                    if attempt == 4:
                        raise
                    time.sleep(0.02)
        finally:
            if temporary is not None and temporary.exists():
                temporary.unlink()

    def _list_sessions(self) -> list[PaperTradeSession]:
        sessions: list[PaperTradeSession] = []
        if not os.path.isdir(self._state_dir):
            return sessions
        for fname in sorted(os.listdir(self._state_dir)):
            if not fname.endswith(".json"):
                continue
            sid = fname[:-5]
            s = self._load_session(sid)
            if s:
                sessions.append(s)
        return sessions


# Singleton
fund_paper_engine = FundPaperEngine()
