"""Curated lazy facade for analytics IR contracts.

The stable compatibility boundary for broad consumers is still
``polisyos.ir``. This package-level facade is intentionally narrower: it
re-exports the most common analytics contracts without mirroring every symbol
from every analytics module. The export manifest declares the supported
contracts and operations for this facade.
"""

from __future__ import annotations

import importlib
from typing import TYPE_CHECKING

from polisyos.ir.api import ANALYTICS_FACADE_EXPORTS, lazy_dir, resolve_lazy_export

if TYPE_CHECKING:
    from polisyos.ir.analytics.backtest import BacktestReport as BacktestReport
    from polisyos.ir.analytics.backtest import (
        load_backtest_report_candidate as load_backtest_report_candidate,
    )
    from polisyos.ir.analytics.backtest_pooling import (
        BacktestFixedUnitTransform as BacktestFixedUnitTransform,
    )
    from polisyos.ir.analytics.backtest_pooling import (
        BacktestPoolingMeasure as BacktestPoolingMeasure,
    )
    from polisyos.ir.analytics.backtest_pooling import (
        BacktestPoolingMember as BacktestPoolingMember,
    )
    from polisyos.ir.analytics.backtest_pooling import (
        BacktestPoolingPolicy as BacktestPoolingPolicy,
    )
    from polisyos.ir.analytics.backtest_pooling import (
        BacktestPoolingPolicyRef as BacktestPoolingPolicyRef,
    )
    from polisyos.ir.analytics.backtest_pooling import (
        BacktestPoolingProjection as BacktestPoolingProjection,
    )
    from polisyos.ir.analytics.backtest_pooling import (
        SelectedDefinitionRef as SelectedDefinitionRef,
    )
    from polisyos.ir.analytics.backtest_pooling import (
        load_backtest_pooling_policy as load_backtest_pooling_policy,
    )
    from polisyos.ir.analytics.backtest_pooling import (
        pooling_policy_edge as pooling_policy_edge,
    )
    from polisyos.ir.analytics.backtest_pooling import (
        project_backtest_pooling as project_backtest_pooling,
    )
    from polisyos.ir.analytics.backtest_pooling import (
        read_selected_inputs as read_selected_inputs,
    )
    from polisyos.ir.analytics.backtest_pooling import (
        verify_pooling_policy_edge as verify_pooling_policy_edge,
    )
    from polisyos.ir.analytics.partial_identification import (
        BoundMethod as BoundMethod,
    )
    from polisyos.ir.analytics.partial_identification import (
        BoundsBundle as BoundsBundle,
    )
    from polisyos.ir.analytics.partial_identification import (
        BoundSoundnessLevel as BoundSoundnessLevel,
    )

__all__ = sorted(ANALYTICS_FACADE_EXPORTS)


def __getattr__(name: str) -> object:
    if name not in ANALYTICS_FACADE_EXPORTS:
        try:
            module = importlib.import_module(f"{__name__}.{name}")
        except ModuleNotFoundError as exc:
            if exc.name != f"{__name__}.{name}":
                raise
        else:
            globals()[name] = module
            return module
    return resolve_lazy_export(
        name,
        namespace=globals(),
        exports=ANALYTICS_FACADE_EXPORTS,
    )


def __dir__() -> list[str]:
    return lazy_dir(globals(), ANALYTICS_FACADE_EXPORTS)
