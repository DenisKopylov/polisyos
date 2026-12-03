"""Drift-and-Degradation Monitor for Phase 5 Problem 15.7."""

from __future__ import annotations

from importlib import import_module
from typing import TYPE_CHECKING, cast

from polisyos.ddm.contracts.events import (
    AffectedFeature,
    AffectedSlice,
    CalibrationAudit,
    DataQualitySignal,
    IncidentPayload,
    MetricDirection,
    MonitoringWindow,
    PerformanceDegradationEvent,
    ReadinessState,
    ReadinessStateEvent,
    RootCauseBundle,
    ShiftDetectedEvent,
    ShiftRiskEvent,
)

if TYPE_CHECKING:
    from collections.abc import Callable

    from polisyos.ddm.calibration.multiple_testing import (
        MultipleTestingPlan,
        PairedBinaryShift,
        allocate_conservative_budget,
        paired_binary_shift,
    )
    from polisyos.ddm.integration.model_registry import (
        ModelRegistryReadinessRecord,
        RegistryGateDecision,
    )
    from polisyos.ddm.integration.monitor import DDMWindowResult, DriftAndDegradationMonitor

    type _LazyExport = (
        type[DDMWindowResult]
        | type[DriftAndDegradationMonitor]
        | type[ModelRegistryReadinessRecord]
        | type[RegistryGateDecision]
        | Callable[..., MultipleTestingPlan | PairedBinaryShift]
    )

_LAZY_EXPORTS = {
    "allocate_conservative_budget": (
        "polisyos.ddm.calibration.multiple_testing",
        "allocate_conservative_budget",
    ),
    "paired_binary_shift": (
        "polisyos.ddm.calibration.multiple_testing",
        "paired_binary_shift",
    ),
    "DDMWindowResult": ("polisyos.ddm.integration.monitor", "DDMWindowResult"),
    "DriftAndDegradationMonitor": (
        "polisyos.ddm.integration.monitor",
        "DriftAndDegradationMonitor",
    ),
    "ModelRegistryReadinessRecord": (
        "polisyos.ddm.integration.model_registry",
        "ModelRegistryReadinessRecord",
    ),
    "RegistryGateDecision": (
        "polisyos.ddm.integration.model_registry",
        "RegistryGateDecision",
    ),
}


def __getattr__(name: str) -> _LazyExport:
    """Load orchestration exports only when a caller requests them."""

    try:
        module_name, attribute_name = _LAZY_EXPORTS[name]
    except KeyError as exc:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}") from exc
    value = cast("_LazyExport", getattr(import_module(module_name), attribute_name))
    globals()[name] = value
    return value


__all__ = [
    "AffectedFeature",
    "AffectedSlice",
    "CalibrationAudit",
    "DDMWindowResult",
    "DataQualitySignal",
    "DriftAndDegradationMonitor",
    "IncidentPayload",
    "MetricDirection",
    "ModelRegistryReadinessRecord",
    "MonitoringWindow",
    "PerformanceDegradationEvent",
    "ReadinessState",
    "ReadinessStateEvent",
    "RegistryGateDecision",
    "RootCauseBundle",
    "ShiftDetectedEvent",
    "ShiftRiskEvent",
    "allocate_conservative_budget",
    "paired_binary_shift",
]
