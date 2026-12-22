from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest


def test_contract_only_import_does_not_load_ddm_orchestration() -> None:
    """A neutral contract import must not enter DDM orchestration imports."""

    project_root = Path(__file__).parents[3]
    probe = """
import builtins
import importlib
import sys

blocked = {
    "polisyos.ddm.integration.incident",
    "polisyos.ddm.integration.model_registry",
    "polisyos.ddm.integration.monitor",
}
real_import = builtins.__import__

def guarded_import(name, globals=None, locals=None, fromlist=(), level=0):
    if name in blocked:
        raise AssertionError(f"contract import entered orchestration: {name}")
    return real_import(name, globals, locals, fromlist, level)

builtins.__import__ = guarded_import
contracts = importlib.import_module("polisyos.ddm.contracts.events")
assert not blocked.intersection(sys.modules)
integration = importlib.import_module("polisyos.ddm.integration")
assert integration.MonitoringWindow is contracts.MonitoringWindow
assert integration.ShiftDetectedEvent is contracts.ShiftDetectedEvent
assert not blocked.intersection(sys.modules)
print("contract-only")
"""
    result = subprocess.run(
        [sys.executable, "-c", probe],
        cwd=project_root,
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 0, result.stderr or result.stdout
    assert result.stdout.strip().endswith("contract-only")


def test_root_and_integration_facades_forward_one_event_contract_owner() -> None:
    """Legacy and public facades must expose the same event model objects."""

    import polisyos.ddm as ddm
    import polisyos.ddm.integration as integration
    from polisyos.ddm.contracts import events as canonical
    from polisyos.ddm.integration import events as legacy

    contract_names = (
        "AffectedFeature",
        "AffectedSlice",
        "CalibrationAudit",
        "DataQualitySignal",
        "IncidentPayload",
        "MetricDirection",
        "MonitoringWindow",
        "PerformanceDegradationEvent",
        "ReadinessState",
        "ReadinessStateEvent",
        "RootCauseBundle",
        "ShiftDetectedEvent",
        "ShiftRiskEvent",
    )

    for name in contract_names:
        owner = getattr(canonical, name)
        assert getattr(legacy, name) is owner
        assert getattr(integration, name) is owner
        assert getattr(ddm, name) is owner

    calibration_projection = canonical.CalibrationValidityProjection
    assert legacy.CalibrationValidityProjection is calibration_projection
    assert integration.CalibrationValidityProjection is calibration_projection
    assert "CalibrationValidityProjection" in legacy.__all__
    assert "CalibrationValidityProjection" in integration.__all__
    assert set(contract_names) <= set(legacy.__all__)
    assert set(contract_names) <= set(integration.__all__)
    assert set(contract_names) <= set(ddm.__all__)
    assert ddm.DriftAndDegradationMonitor.__module__.startswith("polisyos.ddm.")


def test_event_contract_preserves_validators_and_json_aliases() -> None:
    """Moved event models retain cross-field guards and wire aliases."""

    from datetime import UTC, datetime

    from polisyos.ddm.contracts.events import CalibrationAudit, MonitoringWindow

    with pytest.raises(ValueError, match="window end must not be before start"):
        MonitoringWindow(
            start=datetime(2026, 4, 2, tzinfo=UTC),
            end=datetime(2026, 4, 1, tzinfo=UTC),
            n=1,
        )

    audit = CalibrationAudit.model_validate(
        {
            "calibration_id": "calib-1",
            "detector_id": "detector-1",
            "stationarity_regime_id": "SR-1",
            "horizon": "30d",
            "alpha": 0.05,
            "ert": 10000,
            "empirical_fp_rate": 0.001,
            "empirical_fp_upper_95": 0.01,
            "pass": True,
        }
    )

    assert audit.pass_ is True
    assert audit.model_dump(mode="json", by_alias=True)["pass"] is True


def test_ddm_lazy_exports_resolve_and_cache_only_known_public_names() -> None:
    """Resolve each lazy name to its owner in a fresh interpreter."""

    project_root = Path(__file__).parents[3]
    probe = """
from importlib import import_module
import sys

import polisyos.ddm as ddm
from polisyos.ddm.contracts import events

owners = {
    "DDMWindowResult": "polisyos.ddm.integration.monitor",
    "DriftAndDegradationMonitor": "polisyos.ddm.integration.monitor",
    "ModelRegistryReadinessRecord": "polisyos.ddm.integration.model_registry",
    "RegistryGateDecision": "polisyos.ddm.integration.model_registry",
    "allocate_conservative_budget": "polisyos.ddm.calibration.multiple_testing",
    "paired_binary_shift": "polisyos.ddm.calibration.multiple_testing",
}
assert set(ddm.__all__) - vars(events).keys() == owners.keys()
assert ddm.MonitoringWindow is events.MonitoringWindow
assert not set(owners.values()).intersection(sys.modules)
assert not set(owners).intersection(vars(ddm))

try:
    from polisyos.ddm import unavailable_export
except ImportError as error:
    assert "unavailable_export" in str(error)
else:
    raise AssertionError("unknown name imported successfully")
try:
    ddm.unavailable_export
except AttributeError as error:
    assert str(error) == "module 'polisyos.ddm' has no attribute 'unavailable_export'"
    assert type(error.__cause__) is KeyError
else:
    raise AssertionError("unknown name resolved successfully")
assert "unavailable_export" not in vars(ddm)
assert not set(owners.values()).intersection(sys.modules)

from polisyos.ddm import allocate_conservative_budget
budget_module = sys.modules[owners["allocate_conservative_budget"]]
assert allocate_conservative_budget is budget_module.allocate_conservative_budget
assert "paired_binary_shift" not in vars(ddm)
assert "polisyos.ddm.integration.monitor" not in sys.modules
assert "polisyos.ddm.integration.model_registry" not in sys.modules
try:
    del budget_module.allocate_conservative_budget
    from polisyos.ddm import allocate_conservative_budget as cached_export
    assert cached_export is allocate_conservative_budget
finally:
    budget_module.allocate_conservative_budget = allocate_conservative_budget

for name, owner in owners.items():
    resolved = getattr(ddm, name)
    assert resolved is getattr(import_module(owner), name)
    assert vars(ddm)[name] is resolved
"""
    result = subprocess.run(
        [sys.executable, "-B", "-c", probe],
        cwd=project_root,
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 0, result.stderr or result.stdout
