"""Fund benchmark with one equal-cash subscription per selected fund."""

from backend.core import BacktestConfig, BacktestEngine, Direction, FundNavPoint, Signal, T1ExecutionEngine
from backend.core.strategy import Strategy


class EqualWeightBuyAndHold(Strategy):
    name = "fund_equal_weight_buy_and_hold"

    def __init__(self, fund_codes: list[str]):
        super().__init__()
        self.fund_codes = fund_codes
        self.session_date = None
        self.prices = {}
        self.submitted = False

    def on_data(self, data: FundNavPoint):
        if self.submitted:
            return
        if self.session_date != data.date:
            self.session_date = data.date
            self.prices.clear()
        self.prices[data.fund_code] = data.nav

    def on_session_end(self, session_date):
        if self.submitted or not all(self.prices.get(code, 0) > 0 for code in self.fund_codes):
            return
        budget = self.ctx.portfolio_value / len(self.fund_codes)
        for code in self.fund_codes:
            price = self.prices[code]
            self.ctx.emit(Signal("", self.name, code, Direction.LONG, price, budget / price,
                                 extra={"cash_budget": budget}))
        self.submitted = True


def run_equal_weight_buy_and_hold(fund_codes, points, initial_capital, confirmation_delays, cost_model,
                                  *, distributions=()):
    strategy = EqualWeightBuyAndHold(fund_codes)
    engine = BacktestEngine(BacktestConfig(initial_capital=initial_capital))
    engine.set_strategy(strategy)
    execution = T1ExecutionEngine(confirmation_delays=confirmation_delays)
    execution.set_fund_distributions(distributions)
    engine.set_executor(execution)
    engine.set_cost_model(cost_model)
    engine.set_data(points)
    report = engine.run()
    if report.total_trades != len(fund_codes):
        return None
    return report
