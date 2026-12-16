"""Integration contracts for DDM-15.7."""

from __future__ import annotations

from importlib import import_module
from typing import TYPE_CHECKING, cast

from polisyos.ddm.contracts.events import (
    AffectedFeature,
    AffectedSlice,
    CalibrationAudit,
    CalibrationValidityProjection,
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

    from polisyos.ddm.integration.model_registry import (
        ModelRegistryReadinessRecord,
        RegistryGateDecision,
    )
    from polisyos.ddm.integration.monitor import DDMWindowResult, DriftAndDegradationMonitor

    type _LazyExport = (
        Callable[..., IncidentPayload]
        | Callable[..., RootCauseBundle]
        | Callable[..., ModelRegistryReadinessRecord]
        | Callable[..., RegistryGateDecision]
        | type[DDMWindowResult]
        | type[DriftAndDegradationMonitor]
        | type[ModelRegistryReadinessRecord]
        | type[RegistryGateDecision]
    )

_LAZY_EXPORTS = {
    "build_incident_payload": (
        "polisyos.ddm.integration.incident",
        "build_incident_payload",
    ),
    "build_model_registry_record": (
        "polisyos.ddm.integration.model_registry",
        "build_model_registry_record",
    ),
    "collect_monitor_incident_evidence": (
        "polisyos.ddm.integration.incident",
        "collect_monitor_incident_evidence",
    ),
    "evaluate_registry_gate": (
        "polisyos.ddm.integration.model_registry",
        "evaluate_registry_gate",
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
    """Load incident, registry, and monitor exports on demand."""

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
    "CalibrationValidityProjection",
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
    "build_incident_payload",
    "build_model_registry_record",
    "collect_monitor_incident_evidence",
    "evaluate_registry_gate",
]
