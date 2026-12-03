"""Annual holdout comparisons with shared scenario benchmarks."""
from itertools import groupby

from .research_evaluation import run_window


COST_MULTIPLIER = 2
MIN_YEAR_DAYS = 60


class AnnualValidation:
    def __init__(self, market, benchmark, config, days, equal_weight):
        self.market = market
        self.benchmark = benchmark
        self.config = config
        self.symbol = config["benchmark_symbol"]
        self.stress = {
            **config,
            **{key: config[key] * COST_MULTIPLIER
               for key in ("commission", "minimum_fee", "slippage")},
        }
        self.full = self._period(days, equal_weight)
        self.years = [self._period(list(group)) for _, group in groupby(days, key=lambda day: day.year)]

    def _period(self, days, equal_weight=None):
        benchmark_days = sum(day in self.benchmark.bars[self.symbol] for day in days)
        return (
            days, benchmark_days,
            self._controls(days, benchmark_days, self.config, equal_weight),
            self._controls(days, benchmark_days, self.stress),
        )

    def _controls(self, days, benchmark_days, config, equal_weight=None):
        if equal_weight is None:
            equal_weight = run_window(self.market, config, days)
        buy_hold = None
        if benchmark_days == len(days) and len(days) > 1:
            report = run_window(self.benchmark, config, days, buy_hold_symbol=self.symbol)
            if report["fills"]:
                buy_hold = report
        return equal_weight, buy_hold

    @staticmethod
    def _compare(strategy, controls):
        equal, buy_hold = controls
        equity = strategy["equity"]
        return dict(
            equity=equity, cost=strategy["cost"], max_drawdown=strategy["max_drawdown"],
            equal_weight_equity=equal["equity"], equal_weight_drawdown=equal["max_drawdown"],
            excess_cash=round(equity - equal["equity"], 2),
            buy_hold_equity=buy_hold["equity"] if buy_hold else None,
            buy_hold_drawdown=buy_hold["max_drawdown"] if buy_hold else None,
            excess_buy_hold=round(equity - buy_hold["equity"], 2) if buy_hold else None,
        )

    def _summarize(self, prepared, period, *, strategy=None):
        days, benchmark_days, normal, stress = period
        if strategy is None:
            strategy = run_window(self.market, self.config, days, prepared)
        under_stress = run_window(self.market, self.stress, days, prepared)
        return dict(
            start=days[0].date().isoformat(), end=days[-1].date().isoformat(),
            days=len(days), eligible=len(days) >= max(MIN_YEAR_DAYS, 2 * self.config["horizon"] + 2),
            observations=strategy["observations"], signals=strategy["signals"],
            benchmark_days=benchmark_days,
            **self._compare(strategy, normal),
            stress=self._compare(under_stress, stress),
        )

    def evaluate(self, prepared, holdout):
        return dict(benchmark_symbol=self.symbol, cost_multiplier=COST_MULTIPLIER,
                    benchmark_source=self.benchmark.source[self.symbol],
                    full=self._summarize(prepared, self.full, strategy=holdout),
                    years=[self._summarize(prepared, period) for period in self.years])
