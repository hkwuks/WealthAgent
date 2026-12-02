"""Bounded, causal factor expressions over a dated market frame."""
from __future__ import annotations

import ast
import math
import operator

import numpy as np
import pandas as pd

from .factor import Factor
from .models import FactorMeta

FIELDS = frozenset({
    "open", "high", "low", "close", "volume", "amount", "adjusted_close",
    "benchmark_close", "pb", "dividend_yield", "earnings_surprise", "limit_up", "limit_down",
})
WINDOWS = frozenset({"lag", "mean", "std", "min", "max", "ema", "rsi", "roc"})
ARITHMETIC = {ast.Add: operator.add, ast.Sub: operator.sub, ast.Mult: operator.mul, ast.Div: operator.truediv}
COMPARISONS = {ast.Gt: operator.gt, ast.GtE: operator.ge, ast.Lt: operator.lt, ast.LtE: operator.le}


class Expression:
    def __init__(self, formula: str):
        if not isinstance(formula, str) or not formula.strip() or len(formula) > 512:
            raise ValueError("公式长度必须在 1–512 字符之间")
        try:
            self.tree = ast.parse(formula.strip(), mode="eval").body
        except (SyntaxError, RecursionError) as error:
            raise ValueError("公式语法无效") from error
        if sum(1 for _ in ast.walk(self.tree)) > 90:
            raise ValueError("公式运算数量超限")
        self.fields: set[str] = set()
        self.lookback = self._validate(self.tree)
        if not self.fields:
            raise ValueError("公式至少需要一个行情字段")

    def _validate(self, node):
        if isinstance(node, ast.Name) and node.id in FIELDS:
            self.fields.add(node.id)
            return 1
        if isinstance(node, ast.Constant) and type(node.value) in (int, float) and abs(node.value) <= 1e9:
            return 1
        if isinstance(node, ast.UnaryOp) and isinstance(node.op, (ast.UAdd, ast.USub)):
            return self._validate(node.operand)
        if isinstance(node, ast.BinOp) and type(node.op) in ARITHMETIC:
            return max(self._validate(node.left), self._validate(node.right))
        if isinstance(node, ast.Compare) and len(node.ops) == 1 and type(node.ops[0]) in COMPARISONS:
            return max(self._validate(node.left), self._validate(node.comparators[0]))
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and not node.keywords:
            name = node.func.id
            if name == "abs" and len(node.args) == 1:
                return self._validate(node.args[0])
            if name == "where" and len(node.args) == 3:
                return max(self._validate(arg) for arg in node.args)
            if name in WINDOWS and len(node.args) == 2:
                value, n = node.args
                if not isinstance(n, ast.Constant) or type(n.value) is not int or not 1 <= n.value <= 252:
                    raise ValueError(f"{name} 窗口必须是 1–252 的整数")
                return self._validate(value) + n.value
        raise ValueError("公式包含不支持的字段、函数或参数")

    def _series(self, value, frame):
        return value if isinstance(value, pd.Series) else pd.Series(value, index=frame.index, dtype=float)

    def _calculate(self, node, frame):
        if isinstance(node, ast.Name):
            return frame.get(node.id, pd.Series(np.nan, index=frame.index))
        if isinstance(node, ast.Constant):
            return float(node.value)
        if isinstance(node, ast.UnaryOp):
            value = self._calculate(node.operand, frame)
            return -value if isinstance(node.op, ast.USub) else value
        if isinstance(node, ast.BinOp):
            left = self._series(self._calculate(node.left, frame), frame)
            right = self._series(self._calculate(node.right, frame), frame)
            if isinstance(node.op, ast.Div):
                right = right.mask(right == 0)
            return ARITHMETIC[type(node.op)](left, right)
        if isinstance(node, ast.Compare):
            left = self._series(self._calculate(node.left, frame), frame)
            right = self._series(self._calculate(node.comparators[0], frame), frame)
            return COMPARISONS[type(node.ops[0])](left, right).where(left.notna() & right.notna())
        name = node.func.id
        value = self._series(self._calculate(node.args[0], frame), frame)
        if name == "abs":
            return value.abs()
        if name == "where":
            yes = self._series(self._calculate(node.args[1], frame), frame)
            no = self._series(self._calculate(node.args[2], frame), frame)
            return yes.where(value.fillna(False).astype(bool), no).where(value.notna())
        n = node.args[1].value
        if name == "lag":
            return value.shift(n)
        if name == "roc":
            return value.pct_change(n, fill_method=None)
        if name == "ema":
            return value.ewm(span=n, min_periods=n, adjust=False).mean()
        if name == "rsi":
            change = value.diff()
            gain = change.clip(lower=0).ewm(alpha=1 / n, min_periods=n, adjust=False).mean()
            loss = (-change.clip(upper=0)).ewm(alpha=1 / n, min_periods=n, adjust=False).mean()
            total = gain + loss
            return (100 * gain / total).mask(total == 0, 50)
        return getattr(value.rolling(n), name)()

    def series(self, frame: pd.DataFrame) -> pd.Series:
        result = self._series(self._calculate(self.tree, frame), frame).astype(float)
        return result.where(np.isfinite(result))


class ExpressionFactor(Factor):
    def __init__(self, name: str, label: str, formula: str, direction: int = 1):
        if type(direction) is not int or direction not in (-1, 1):
            raise ValueError("方向必须为 1 或 -1")
        self.expression = Expression(formula)
        self.meta = FactorMeta(
            name, label, "research", "fund", "日线研究表达式", direction,
            formula=formula.strip(), min_history_days=self.expression.lookback,
        )

    def compute(self, symbols, as_of, lookback, data) -> dict[str, float]:
        result = {}
        cutoff = pd.Timestamp(as_of)
        for symbol in symbols:
            frame = data.factor_frame(symbol, as_of)
            if len(frame) and frame.index[-1] == cutoff:
                value = self.expression.series(frame).iat[-1]
                if math.isfinite(value):
                    result[symbol] = float(value)
        return result
