"""Numerical boundaries of the IR backtest pooling contract."""

from __future__ import annotations

import math
from decimal import Decimal, localcontext
from fractions import Fraction

import pytest

from polisyos.ir.analytics.backtest_pooling import _converted_residual


def test_normalization_preserves_representable_residual_and_refuses_underflow() -> None:
    predicted = 1e308
    observed = math.nextafter(predicted, 0.0)
    with localcontext() as context:
        context.prec = 340
        expected = float((Decimal(predicted) - Decimal(observed)) * Decimal(100))
    assert _converted_residual(predicted, observed, Fraction(100)) == expected
    with pytest.raises(OverflowError, match="normalized backtest residual underflow"):
        _converted_residual(math.nextafter(0.0, 1.0), 0.0, Fraction(1, 100))
