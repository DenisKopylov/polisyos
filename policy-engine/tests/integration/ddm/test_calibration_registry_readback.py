"""Reopen a real calibration, audit, and finite registry from serialized data."""

from __future__ import annotations

import hashlib
import json
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

import pytest

from polisyos.ddm.calibration import (
    FpTarget,
    Period,
    StationarityRegime,
    build_calibration_audit,
    calibrate_detector,
    check_calibration_validity,
)
from polisyos.ddm.calibration.observations import (
    CalibrationObservationWindow,
    FiniteCalibrationObservationSource,
)
from polisyos.ddm.detectors.track_2_2_shift_adapter import adapt_shift_event
from polisyos.ddm.integration import (
    DriftAndDegradationMonitor,
    MetricDirection,
    MonitoringWindow,
    ReadinessState,
    ShiftDetectedEvent,
)
from polisyos.ddm.integration.model_registry import evaluate_registry_gate
from polisyos.ddm.readiness import MetricBudgetPolicy

if TYPE_CHECKING:
    from pathlib import Path

pytestmark = pytest.mark.integration

_COLD_READER = """
import json
import sys
from datetime import datetime, timedelta
from pathlib import Path

from polisyos.ddm.calibration import CalibrationReport
from polisyos.ddm.calibration.observations import FiniteCalibrationObservationSource
from polisyos.ddm.integration import CalibrationAudit, ModelRegistryReadinessRecord
from polisyos.ddm.integration.model_registry import (
    evaluate_registry_gate,
    rebind_calibration_validity,
)

selected_dir = Path(sys.argv[1])
effective_at = datetime.fromisoformat(sys.argv[2])
report = CalibrationReport.model_validate_json((selected_dir / "report.json").read_bytes())
audit = CalibrationAudit.model_validate_json((selected_dir / "audit.json").read_bytes())
public = ModelRegistryReadinessRecord.model_validate_json(
    (selected_dir / "registry.json").read_bytes()
)
source_path = selected_dir / "observations.json"
source = FiniteCalibrationObservationSource(path=source_path, source_id="selected-window")
missing_source = FiniteCalibrationObservationSource(
    path=selected_dir / "unavailable.json", source_id="selected-window"
)

def rebind(current_report, current_source, now=effective_at):
    return rebind_calibration_validity(
        public,
        report=current_report,
        calibration_audit=audit,
        now=now,
        observed_invalidation_triggers=[],
        observation_source=current_source,
    )

current = rebind(report, source)
decisions = {
    "public": evaluate_registry_gate(public, owner_signoff=True),
    "current": evaluate_registry_gate(current, owner_signoff=True),
    "missing": evaluate_registry_gate(rebind(report, missing_source), owner_signoff=True),
    "foreign": evaluate_registry_gate(
        rebind(report.model_copy(update={"detector_id": "foreign-detector"}), source),
        owner_signoff=True,
    ),
    "wrong_checkpoint": evaluate_registry_gate(
        rebind(report, source, effective_at + timedelta(seconds=1)), owner_signoff=True
    ),
}
original = source_path.read_bytes()
try:
    source_path.write_bytes(original + b"\\n")
    decisions["changed_after_rebind"] = evaluate_registry_gate(current, owner_signoff=True)
finally:
    source_path.write_bytes(original)

print(json.dumps({
    "readiness_state": current.readiness_state.value,
    "last_shift_event": current.last_shift_event,
    "decisions": {name: value.model_dump(mode="json") for name, value in decisions.items()},
    "current_validity": current.calibration_validity.model_dump(mode="json"),
    "current_applicability": current.applicability_binding.model_dump(mode="json"),
    "holdout_windows": report.empirical_stationary_holdout.windows,
    "holdout_upper": audit.empirical_fp_upper_95,
    "threshold": report.threshold,
}))
"""


def test_synthetic_calibration_monitor_and_cold_registry_agree_on_finite_scope(
    tmp_path: Path,
) -> None:
    """Prove the exact synthetic FP arithmetic and dependent fresh-read limits."""
    reference_from = datetime(2026, 1, 1, tzinfo=UTC)
    calibration_from = datetime(2026, 2, 1, tzinfo=UTC)
    holdout_from = datetime(2026, 3, 1, tzinfo=UTC)
    holdout_until = datetime(2026, 4, 1, tzinfo=UTC)
    effective_at = datetime(2026, 4, 10, tzinfo=UTC)
    regime = StationarityRegime(
        id="SR-1-model-v1",
        model_id="model",
        model_version="v1",
        reference_period=Period(start=reference_from, end=calibration_from),
        calibration_period=Period(start=calibration_from, end=holdout_from),
        holdout_stationary_period=Period(start=holdout_from, end=holdout_until),
        seasonality_strata=["day_of_week"],
        block_length=2,
        invalidation_triggers=["model_version_change"],
    )
    report = calibrate_detector(
        detector_id="input_mmd_global_v3",
        stationarity_regime=regime,
        fp_target=FpTarget(horizon="30d", alpha=0.05, ert=10000),
        calibration_streams=[[0.10, 0.12, 0.11, 0.13] for _ in range(100)],
        holdout_streams=[[0.05, 0.07, 0.08, 0.09] for _ in range(100)],
    )
    audit = build_calibration_audit(calibration_id="calib-1", report=report)
    checked = check_calibration_validity(
        calibration_id=audit.calibration_id,
        report=report,
        now=effective_at,
        observed_invalidation_triggers=[],
    )
    expected_upper = 1.96**2 / (100 + 1.96**2)
    assert report.threshold == 0.13
    assert report.time_varying_thresholds == [0.10, 0.12, 0.11, 0.13]
    assert report.empirical_stationary_holdout.windows == 100
    assert report.empirical_stationary_holdout.alerts == 0
    assert report.empirical_stationary_holdout.empirical_fp_rate == 0.0
    assert report.empirical_stationary_holdout.confidence_interval_95 == pytest.approx(
        (0.0, expected_upper), abs=1e-12
    )
    assert audit.empirical_fp_upper_95 == pytest.approx(expected_upper, abs=1e-12)
    assert report.expiration.valid_until == holdout_until + timedelta(days=30)
    assert checked.valid

    budget = MetricBudgetPolicy(
        model_id=regime.model_id,
        model_version=regime.model_version,
        metric="accuracy",
        metric_direction=MetricDirection.HIGHER_IS_BETTER,
        reference_value=0.90,
        minimum_acceptable_value=0.80,
    )
    # Select the report's canonical JSON digest independently of the checker.
    report_payload = report.model_dump(mode="json")
    report_digest = hashlib.sha256(
        json.dumps(report_payload, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()
    shift = ShiftDetectedEvent(
        event_id="synthetic-shift",
        timestamp=effective_at,
        model_id=regime.model_id,
        model_version=regime.model_version,
        detector_id=report.detector_id,
        detector_family="fixture",
        signal="input_shift",
        representation="features",
        reference_window=MonitoringWindow(start=reference_from, end=calibration_from, n=100),
        current_window=MonitoringWindow(start=holdout_until, end=effective_at, n=100),
        stationarity_regime_id=regime.id,
        calibration_id=audit.calibration_id,
        test_statistic=0.50,
        p_value=0.02,
        empirical_fp_rate=0.0,
        shift_severity=0.95,
    )
    observation = CalibrationObservationWindow(
        schema_version="polisyos.ddm.finite_observation_window.v1",
        source_id="selected-window",
        profile="finite_replay",
        model_id=regime.model_id,
        model_version=regime.model_version,
        calibration_id=audit.calibration_id,
        detector_id=report.detector_id,
        stationarity_regime_id=regime.id,
        report_digest=report_digest,
        observed_from=holdout_until,
        observed_through=effective_at,
        invalidation_events=(),
        shift_events=(adapt_shift_event(shift),),
        degradation_event=None,
        metric_budget=budget,
        data_quality_signals=(),
        critical_slice_budget_used=None,
    )
    observation_path = tmp_path / "observations.json"
    observation_path.write_text(observation.model_dump_json(), encoding="utf-8")
    monitor = DriftAndDegradationMonitor(
        observation_source=FiniteCalibrationObservationSource(
            path=observation_path, source_id=observation.source_id
        )
    )
    result = monitor.evaluate_window(
        model_id=regime.model_id,
        model_version=regime.model_version,
        shift_events=[shift],
        metric_budget=budget,
        calibration_audit=audit,
        timestamp=effective_at,
        _calibration_report=report,
    )
    assert result.readiness_event.readiness_state is ReadinessState.R2
    assert result.readiness_event.readiness_score == 67
    assert result.root_cause_bundle.model_id == regime.model_id
    assert result.registry_record is not None
    assert result.registry_record.calibration_validity is not None
    assert result.registry_record.calibration_validity.status == "valid"
    assert result.registry_record.calibration_validity.report_digest == report_digest
    assert result.registry_record.applicability_binding is not None
    assert not evaluate_registry_gate(result.registry_record).promotion_allowed

    retained = {
        "report.json": report.model_dump_json(),
        "audit.json": audit.model_dump_json(by_alias=True),
        "registry.json": result.registry_record.model_dump_json(),
        "observations.json": observation.model_dump_json(),
    }
    for name in ("report.json", "audit.json", "registry.json"):
        (tmp_path / name).write_text(retained[name], encoding="utf-8")
    reader = subprocess.run(
        [sys.executable, "-c", _COLD_READER, str(tmp_path), effective_at.isoformat()],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert reader.returncode == 0, reader.stderr
    cold = json.loads(reader.stdout)
    assert cold["readiness_state"] == "R2"
    assert cold["last_shift_event"] == shift.event_id
    assert cold["threshold"] == 0.13
    assert cold["holdout_windows"] == 100
    assert cold["holdout_upper"] == pytest.approx(expected_upper, abs=1e-12)
    assert cold["current_validity"] == result.registry_record.calibration_validity.model_dump(
        mode="json"
    )
    assert cold["current_applicability"] == result.registry_record.applicability_binding.model_dump(
        mode="json"
    )
    decisions = cold["decisions"]
    assert all(not decision["promotion_allowed"] for decision in decisions.values())
    assert {name: decision["reason"] for name, decision in decisions.items()} == {
        "current": "finite_replay_observation_not_production_authority",
        "public": "calibration_validity_not_established",
        "foreign": "calibration_report_binding_not_established",
        "missing": "calibration_report_binding_not_established",
        "wrong_checkpoint": "calibration_report_binding_not_established",
        "changed_after_rebind": "calibration_observation_source_changed_or_unavailable",
    }
    assert {name: (tmp_path / name).read_text(encoding="utf-8") for name in retained} == retained
