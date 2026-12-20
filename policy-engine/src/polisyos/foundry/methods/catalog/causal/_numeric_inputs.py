"""Lossless numeric intake for exact causal support and matrix checks."""

from __future__ import annotations

import math

import numpy as np


def lossless_float_array(value: object, *, ndim: int) -> np.ndarray | None:
    """Convert real-valued inputs only when float64 preserves every input value."""
    try:
        source = value if type(value) is np.ndarray else np.asarray(value, dtype=object)
    except (TypeError, ValueError, OverflowError):
        return None
    if source.ndim != ndim:
        return None
    if source.dtype.kind == "f" and source.dtype.itemsize <= 8:
        return source.astype(float, copy=True) if bool(np.isfinite(source).all()) else None
    result = np.empty(source.shape, dtype=float)
    for index in np.ndindex(source.shape):
        cell = source[index]
        if isinstance(cell, np.integer):
            exact_integer = int(cell)
            try:
                converted = float(exact_integer)
            except (OverflowError, ValueError):
                return None
            if not math.isfinite(converted) or int(converted) != exact_integer:
                return None
        elif isinstance(cell, np.floating):
            try:
                converted = float(cell)
            except (OverflowError, ValueError):
                return None
            if not math.isfinite(converted) or cell != type(cell)(converted):
                return None
        elif type(cell) is int:
            try:
                converted = float(cell)
            except (OverflowError, ValueError):
                return None
            if not math.isfinite(converted) or int(converted) != cell:
                return None
        elif type(cell) is float:
            converted = cell
            if not math.isfinite(converted):
                return None
        elif type(cell) in (bool, np.bool_):
            converted = float(cell)
        else:
            return None
        result[index] = converted
    return result
