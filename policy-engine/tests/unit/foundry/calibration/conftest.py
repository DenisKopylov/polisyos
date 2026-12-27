"""Use the requested precision for calibration computations and child readers."""

from __future__ import annotations

import os
from collections.abc import Iterator
from importlib.util import find_spec

import pytest


@pytest.fixture(scope="module", autouse=True)
def _calibration_precision() -> Iterator[None]:
    """Default to float64 even if a sibling suite has already imported JAX."""
    if find_spec("jax") is None:
        yield
        return
    import jax

    with pytest.MonkeyPatch.context() as patch:
        if "JAX_ENABLE_X64" not in os.environ:
            patch.setenv("JAX_ENABLE_X64", "1")
        choice = os.environ["JAX_ENABLE_X64"].lower()
        if choice in {"1", "true", "t", "yes", "y", "on"}:
            enabled = True
        elif choice in {"0", "false", "f", "no", "n", "off"}:
            enabled = False
        else:
            raise ValueError("Invalid JAX_ENABLE_X64 precision setting")
        with jax.experimental.enable_x64(enabled):
            yield
