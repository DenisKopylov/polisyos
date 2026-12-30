from __future__ import annotations

import time
from collections import Counter
from collections.abc import Mapping
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
from typing import Any, ClassVar

import numpy as np
import pytest

from polisyos.calibration.diagnostics.continuous import evaluate_continuous
from polisyos.calibration.diagnostics.multiclass import evaluate_multiclass
from polisyos.core.artifacts import ArtifactWriteOptions
from polisyos.core.artifacts.store import FileSystemCAS
from polisyos.core.canon import CanonSpec, from_canonical_bytes
from polisyos.core.observability.determinism import DeterminismTier
from polisyos.foundry.methods.backends.circuit_breaker import CircuitBreakerRegistry
from polisyos.foundry.methods.backends.dispatch import MethodDispatcher
from polisyos.foundry.methods.backends.protocol import (
    MethodResult,
    MethodRunner,
    MethodTiming,
    ReproducibilityInfo,
)
from polisyos.foundry.methods.base import (
    ComplexityClass,
    ComputeBackend,
    FidelityLevel,
    MethodMetadata,
    MethodSignature,
    ParameterSpec,
)
from polisyos.foundry.methods.catalog.validation.diagnostics import CalibrationDiagnosticEstimator
from polisyos.foundry.methods.equivalence import (
    ComparatorKind,
    CrossBackendEquivalenceCertificate,
    FieldToleranceSpec,
    InMemoryEquivalenceCertificateRegistry,
    get_default_equivalence_resolver,
    reset_default_equivalence_resolver,
    runtime_envelope_from_results,
    set_default_equivalence_resolver,
)
from polisyos.foundry.methods.exceptions import MethodContractError
from polisyos.foundry.methods.selection_history import (
    ADVISOR_EXECUTION_CONTEXT_PARAM,
    AdvisorExecutionContext,
    MethodExecutionRecord,
    SelectionHistoryStore,
    get_global_selection_history,
)
from polisyos.ir.analytics import (
    TruthfulnessReceipt,
    TruthfulnessScope,
    TruthfulnessTier,
)
from polisyos.ir.analytics.calibration_diagnostics import CalibrationDiagnosticsReport


def _make_signature() -> MethodSignature:
    return MethodSignature(
        name="runtime_selected",
        namespace="tests.dispatch",
        version="1.0.0",
        input_slots=frozenset(),
        output_slots=frozenset(),
        parameters=(),
        fidelity=FidelityLevel.LOW,
        complexity=ComplexityClass.O_N,
        backend=ComputeBackend.JAX,
        supports_jit=True,
        supports_vmap=False,
        supports_grad=False,
    )


def _assert_prometheus_dispatch_counts(
    exposition: str,
    *,
    environment: str,
    expected: Mapping[str, float],
) -> None:
    """Assert dispatch outcome totals while allowing exporter-added labels."""
    from prometheus_client.parser import text_string_to_metric_families

    observed: Counter[str] = Counter()
    for family in text_string_to_metric_families(exposition):
        for sample in family.samples:
            if sample.name != "polisyos_foundry_method_dispatch_total":
                continue
            if sample.labels.get("env") != environment:
                continue
            status = sample.labels.get("status")
            assert status is not None, sample
            observed[status] += sample.value

    assert observed == Counter(expected)


def test_prometheus_dispatch_counter_assertion_detects_missing_and_wrong_values() -> None:
    pytest.importorskip("prometheus_client")
    exposition = "\n".join(
        (
            "# HELP polisyos_foundry_method_dispatch_total Dispatch outcomes",
            "# TYPE polisyos_foundry_method_dispatch_total counter",
            (
                'polisyos_foundry_method_dispatch_total{env="s2d-parser",'
                'status="success",code_function="dispatch_ok"} 2'
            ),
            (
                'polisyos_foundry_method_dispatch_total{env="s2d-parser",'
                'status="error",code_function="dispatch_failed"} 1'
            ),
        )
    )
    expected = {"success": 2.0, "error": 1.0}

    _assert_prometheus_dispatch_counts(
        exposition,
        environment="s2d-parser",
        expected=expected,
    )
    with pytest.raises(AssertionError):
        _assert_prometheus_dispatch_counts(
            exposition.replace(
                'status="error",code_function="dispatch_failed"} 1',
                'status="error",code_function="dispatch_failed"} 2',
            ),
            environment="s2d-parser",
            expected=expected,
        )
    with pytest.raises(AssertionError):
        _assert_prometheus_dispatch_counts(
            exposition.replace(
                (
                    'polisyos_foundry_method_dispatch_total{env="s2d-parser",'
                    'status="error",code_function="dispatch_failed"} 1'
                ),
                "",
            ),
            environment="s2d-parser",
            expected=expected,
        )


class _DummyMethod:
    signature: ClassVar[MethodSignature] = _make_signature()
    metadata: ClassVar[MethodMetadata] = MethodMetadata(description="runtime selection")

    @staticmethod
    def pure_step(state: Any, params: Mapping[str, Any]) -> Any:
        return state


@pytest.mark.parametrize("mismatch", ["fqn", "abi"])
def test_dispatcher_binds_method_signature_before_native_work(
    tmp_path: Path, mismatch: str
) -> None:
    calls: list[str] = []

    class Offset:
        signature = replace(
            _make_signature(),
            name="native_offset",
            backend=ComputeBackend.NUMPY,
            supports_jit=False,
            parameters=(ParameterSpec(name="offset", default=3),),
        )

        @staticmethod
        def pure_step(state: Mapping[str, Any], params: Mapping[str, Any]) -> float:
            calls.append("offset")
            return float(state["value"] + params["offset"])

    class OffsetAlias(Offset):
        pass

    class Difference(Offset):
        signature = replace(Offset.signature, name="native_difference")

        @staticmethod
        def pure_step(state: Mapping[str, Any], params: Mapping[str, Any]) -> float:
            calls.append("difference")
            return float(state["value"] - 10)

    journal = tmp_path / "executions.jsonl"
    history = SelectionHistoryStore(persist_path=journal, auto_persist=True)
    dispatcher = MethodDispatcher(runtime_history=history, enable_runtime_selection=False)
    state = {"value": np.asarray(4.0)}
    signature = replace(Offset.signature)
    result = dispatcher.dispatch(
        method_class=OffsetAlias, signature=signature, state=state, params={}, seed=1
    )
    assert result.output == 7.0
    assert result.reproducibility.backend is ComputeBackend.NUMPY

    if mismatch == "fqn":
        method_class = Difference
        mismatched = signature
    else:
        method_class = Offset
        mismatched = replace(signature, parameters=(ParameterSpec(name="offset", default=90),))

    with pytest.raises(MethodContractError, match="method_class_signature_mismatch"):
        dispatcher.dispatch(
            method_class=method_class, signature=mismatched, state=state, params={}, seed=2
        )
    with pytest.raises(ValueError, match="prepared_method_signature_mismatch"):
        dispatcher.prepare_call(
            method_class=method_class, signature=mismatched, state=state, params={}, seed=2
        )

    assert calls == ["offset"]
    reopened = SelectionHistoryStore(persist_path=journal)
    assert reopened.import_jsonl() == 1
    [record] = reopened.all_records()
    assert record.method_fqn == signature.fqn
    assert record.success is True
    assert record.data_characteristics["backend"] == "numpy"


class _RecordingRunner(MethodRunner):
    def __init__(
        self,
        backend: ComputeBackend,
        *,
        fail: bool = False,
        error: Exception | None = None,
        equivalence_ref: str | None = None,
    ) -> None:
        self._backend = backend
        self._fail = fail
        self._error = error
        self._equivalence_ref = equivalence_ref
        self.calls: list[ComputeBackend] = []

    @property
    def supported_backends(self) -> frozenset[ComputeBackend]:
        return frozenset({self._backend})

    def is_available(self) -> bool:
        return True

    def execute(
        self,
        *,
        method_class: type,
        signature: MethodSignature,
        state: Any,
        params: Mapping[str, Any],
        seed: int,
    ) -> MethodResult:
        self.calls.append(self._backend)
        if self._error is not None:
            raise self._error
        if self._fail:
            raise RuntimeError(f"{self._backend.value} failed")
        return MethodResult(
            output={"backend": self._backend.value},
            timing=MethodTiming(wall_time_ms=1.0),
            reproducibility=ReproducibilityInfo(
                backend=self._backend,
                determinism_tier=DeterminismTier.LIBRARY_DETERMINISTIC,
                seed=seed,
            ),
            cross_backend_equivalence_ref=self._equivalence_ref,
        )


class _ContinuousCalibrationReportRunner(MethodRunner):
    """Run the canonical continuous producer and select one wire representation."""

    def __init__(self, *, representation: str, sidecar: TruthfulnessReceipt) -> None:
        self._representation = representation
        self._sidecar = sidecar

    @property
    def supported_backends(self) -> frozenset[ComputeBackend]:
        return frozenset({ComputeBackend.NUMPY})

    def is_available(self) -> bool:
        return True

    def execute(
        self,
        *,
        method_class: type,
        signature: MethodSignature,
        state: Any,
        params: Mapping[str, Any],
        seed: int,
    ) -> MethodResult:
        del method_class, signature, params
        report = evaluate_continuous(y_true=state["y_true"], intervals=state["intervals"])
        selected: Any = report
        if self._representation in {
            "mapping",
            "malformed",
            "inconsistent",
            "unsupported_version",
            "task_target_mismatch",
        }:
            selected = report.model_dump(mode="json")
        if self._representation == "malformed":
            selected.pop("metrics")
        if self._representation == "unsupported_version":
            selected["schema_version"] = "9.9"
            selected["task"] = "binary"
            selected["target_type"] = "probability"
        if self._representation == "task_target_mismatch":
            selected["task"] = "binary"
            selected["target_type"] = "interval_set"
        raw_selected = selected
        if self._representation == "inconsistent":
            raw_selected = dict(selected)
            raw_metrics = dict(raw_selected["metrics"])
            raw_metrics["ece"] = 0.0
            raw_selected["metrics"] = raw_metrics
        return MethodResult(
            output={"result": raw_selected},
            slot_outputs={"result": selected},
            timing=MethodTiming(wall_time_ms=1.0),
            reproducibility=ReproducibilityInfo(
                backend=ComputeBackend.NUMPY,
                determinism_tier=DeterminismTier.LIBRARY_DETERMINISTIC,
                seed=seed,
            ),
            artifacts={"truthfulness_receipt": self._sidecar.model_dump(mode="json")},
        )


class _FakeSpan:
    def __init__(self, *, attributes: dict[str, Any] | None = None) -> None:
        self.attributes = dict(attributes or {})
        self.exceptions: list[Exception] = []

    def set_attribute(self, key: str, value: Any) -> None:
        self.attributes[key] = value

    def record_exception(self, exc: Exception) -> None:
        self.exceptions.append(exc)


class _FakeTracer:
    def __init__(self) -> None:
        self.spans: list[_FakeSpan] = []

    @contextmanager
    def start_as_current_span(self, name: str, *, attributes: dict[str, Any] | None = None):
        span = _FakeSpan(attributes={"span_name": name, **dict(attributes or {})})
        self.spans.append(span)
        yield span


class _FakeMetricRecorder:
    def __init__(self) -> None:
        self.calls: list[tuple[float, dict[str, Any]]] = []

    def record(self, value: float, attrs: dict[str, Any]) -> None:
        self.calls.append((value, dict(attrs)))


class _FakeMetrics:
    def __init__(self) -> None:
        self.slo_run_cost_usd = _FakeMetricRecorder()
        self.degraded_paths: list[dict[str, Any]] = []
        self.foundry_dispatch_outcomes: list[tuple[str, float]] = []

    def record_foundry_method_dispatch(self, *, status: str, duration_seconds: float) -> None:
        self.foundry_dispatch_outcomes.append((status, duration_seconds))

    def record_degraded_path(
        self,
        *,
        component: str,
        operation: str,
        reason: str,
        error_type: str | None = None,
    ) -> None:
        self.degraded_paths.append(
            {
                "component": component,
                "operation": operation,
                "reason": reason,
                "error_type": error_type,
            }
        )


@pytest.fixture(autouse=True)
def _reset_runtime_globals() -> None:
    MethodDispatcher.reset_instance()
    CircuitBreakerRegistry.reset_instance()
    get_global_selection_history().clear()
    reset_default_equivalence_resolver()
    yield
    MethodDispatcher.reset_instance()
    CircuitBreakerRegistry.reset_instance()
    get_global_selection_history().clear()
    reset_default_equivalence_resolver()


def _history_with_numpy_advantage() -> SelectionHistoryStore:
    history = SelectionHistoryStore()
    now = time.time()
    for idx in range(3):
        history.record(
            MethodExecutionRecord(
                method_fqn=_DummyMethod.signature.fqn,
                timestamp=now + idx,
                latency_ms=120.0,
                success=True,
                data_characteristics={"n_obs": 64, "n_features": 4, "backend": "jax"},
            )
        )
        history.record(
            MethodExecutionRecord(
                method_fqn=_DummyMethod.signature.fqn,
                timestamp=now + idx + 10,
                latency_ms=12.0,
                success=True,
                data_characteristics={"n_obs": 64, "n_features": 4, "backend": "numpy"},
            )
        )
    return history


def test_dispatcher_prefers_profiled_numpy_backend_for_small_workloads() -> None:
    history = _history_with_numpy_advantage()
    dispatcher = MethodDispatcher(runtime_history=history)
    jax_runner = _RecordingRunner(ComputeBackend.JAX)
    numpy_runner = _RecordingRunner(ComputeBackend.NUMPY)
    dispatcher.register_runner(jax_runner)
    dispatcher.register_runner(numpy_runner)

    result = dispatcher.dispatch(
        method_class=_DummyMethod,
        signature=_DummyMethod.signature,
        state={"X": np.ones((64, 4))},
        params={},
        seed=7,
    )

    assert result.output["backend"] == "numpy"
    assert jax_runner.calls == []
    assert numpy_runner.calls == [ComputeBackend.NUMPY]


def test_dispatcher_emits_dispatch_trace_and_cost_attribution(monkeypatch) -> None:
    history = _history_with_numpy_advantage()
    dispatcher = MethodDispatcher(runtime_history=history)
    jax_runner = _RecordingRunner(ComputeBackend.JAX)
    numpy_runner = _RecordingRunner(ComputeBackend.NUMPY)
    dispatcher.register_runner(jax_runner)
    dispatcher.register_runner(numpy_runner)
    tracer = _FakeTracer()
    metrics = _FakeMetrics()
    monkeypatch.setattr("polisyos.foundry.methods.backends.dispatch.get_tracer", lambda: tracer)
    monkeypatch.setattr("polisyos.foundry.methods.backends.dispatch.get_metrics", lambda: metrics)

    result = dispatcher.dispatch(
        method_class=_DummyMethod,
        signature=_DummyMethod.signature,
        state={"X": np.ones((64, 4))},
        params={},
        seed=7,
    )

    assert result.artifacts["dispatch_trace"]["selected_backend"] == "numpy"
    assert (
        result.artifacts["dispatch_trace"]["selection_reason"]
        == "runtime_profile_fallback_preferred"
    )
    assert (
        result.artifacts["dispatch_trace"]["declared_route_budget"]["route_key"]["backend_route"]
        == "jax"
    )
    assert (
        result.artifacts["dispatch_trace"]["observed_route_budget"]["route_key"]["backend_route"]
        == "jax->numpy_fallback"
    )
    assert (
        result.artifacts["dispatch_trace"]["observed_route_budget"]["validation_status"]
        == "degraded"
    )
    assert result.artifacts["cost_attribution"]["backend"] == "numpy"
    assert result.artifacts["cost_attribution"]["estimated_cost_usd"] > 0.0
    assert tracer.spans[0].attributes["span_name"] == "foundry.method.dispatch"
    assert tracer.spans[0].attributes["foundry.dispatch_status"] == "success"
    assert tracer.spans[0].attributes["foundry.determinism_tier"] == "library_deterministic"
    assert metrics.slo_run_cost_usd.calls
    assert metrics.degraded_paths == []
    assert len(metrics.foundry_dispatch_outcomes) == 1
    assert metrics.foundry_dispatch_outcomes[0][0] == "success"
    assert metrics.foundry_dispatch_outcomes[0][1] >= 0.0
    assert "dispatch_contract_degraded:jax->numpy" in result.warnings


def _positive_calibration_sidecar() -> TruthfulnessReceipt:
    return TruthfulnessReceipt(
        runtime_truthfulness_tier=TruthfulnessTier.APPROXIMATE_CALIBRATED,
        truthfulness_scope=TruthfulnessScope.PREDICTIVE_CALIBRATION,
    )


def _continuous_report_state() -> dict[str, Any]:
    y_true = np.arange(40, dtype=float)
    return {
        "predicted_probs": np.full(40, 0.5, dtype=float),
        "observed_outcomes": np.tile(np.asarray([0.0, 1.0]), 20),
        "y_true": y_true,
        "intervals": {0.95: [(float(value - 1), float(value + 1)) for value in y_true]},
    }


def _dispatch_continuous_report(
    *, representation: str, history: SelectionHistoryStore, monkeypatch: pytest.MonkeyPatch
) -> MethodResult:
    def pure_step(state: Mapping[str, Any], params: Mapping[str, Any]) -> dict[str, Any]:
        del params
        report = evaluate_continuous(y_true=state["y_true"], intervals=state["intervals"])
        selected: Any = report
        if representation == "mapping":
            selected = report.model_dump(mode="json")
        return {
            "result": selected,
            "__numpy_artifacts__": {
                "truthfulness_receipt": _positive_calibration_sidecar().model_dump(mode="json")
            },
        }

    monkeypatch.setattr(CalibrationDiagnosticEstimator, "pure_step", staticmethod(pure_step))
    dispatcher = MethodDispatcher(runtime_history=history, enable_runtime_selection=False)
    signature = CalibrationDiagnosticEstimator.signature
    return dispatcher.dispatch(
        method_class=CalibrationDiagnosticEstimator,
        signature=signature,
        state=_continuous_report_state(),
        params={},
        seed=3,
    )


@pytest.mark.parametrize("representation", ["typed", "mapping"])
def test_dispatcher_calibration_receipt_is_representation_invariant_and_reopened(
    representation: str, monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    history = SelectionHistoryStore()
    result = _dispatch_continuous_report(
        representation=representation, history=history, monkeypatch=monkeypatch
    )

    receipt = TruthfulnessReceipt.model_validate(result.artifacts["truthfulness_receipt"])
    assert receipt.runtime_truthfulness_tier is TruthfulnessTier.UNVERIFIED
    assert "measurement_source_not_established" in receipt.degradation_reasons
    report_value = result.output["result"]
    if representation == "typed":
        assert isinstance(report_value, CalibrationDiagnosticsReport)
        serialized_report = report_value.model_dump(mode="json")
    else:
        assert isinstance(report_value, dict)
        serialized_report = report_value
    reopened_report = CalibrationDiagnosticsReport.model_validate(report_value)
    assert reopened_report.metrics.ece == pytest.approx(0.05)
    assert reopened_report.metadata["interval_coverage"]["n_comparisons"] == 1
    assert reopened_report.curves["interval_coverage"][0].mean_observed == 1.0
    assert receipt.diagnostics["candidate_numeric_tier"] == "approximate_calibrated"
    assert receipt.diagnostics["measurement_source_assurance"] == "not_established"

    persisted = {
        "output": {"result": serialized_report},
        "artifacts": dict(result.artifacts),
    }
    store = FileSystemCAS(tmp_path / "method-result-cas")
    result_ref = store.put_json(
        persisted,
        ArtifactWriteOptions(kind="test.foundry.method_result", media_type="application/json"),
        canon_spec=CanonSpec(forbid_floats=False, exclude_none=False),
        return_selected_profile=True,
    )
    fresh_store = FileSystemCAS(store.root)
    assert fresh_store.verify(result_ref).ok
    fresh_payload = from_canonical_bytes(fresh_store.get_bytes(result_ref))
    fresh_receipt = TruthfulnessReceipt.model_validate(
        fresh_payload["artifacts"]["truthfulness_receipt"]
    )
    assert fresh_receipt.model_dump(mode="json") == receipt.model_dump(mode="json")
    fresh_report = CalibrationDiagnosticsReport.model_validate(fresh_payload["output"]["result"])
    assert fresh_report.metrics.ece == pytest.approx(0.05)
    telemetry = history.latest_record_for(CalibrationDiagnosticEstimator.signature.fqn)
    assert telemetry is not None
    assert telemetry.success is True
    assert telemetry.runtime_truthfulness_tier == "unverified"


@pytest.mark.parametrize("representation", ["malformed", "inconsistent"])
def test_dispatcher_expected_calibration_contract_fails_closed(
    representation: str,
) -> None:
    history = SelectionHistoryStore()
    dispatcher = MethodDispatcher(runtime_history=history, enable_runtime_selection=False)
    dispatcher.register_runner(
        _ContinuousCalibrationReportRunner(
            representation=representation,
            sidecar=_positive_calibration_sidecar(),
        )
    )
    result = dispatcher.dispatch(
        method_class=CalibrationDiagnosticEstimator,
        signature=CalibrationDiagnosticEstimator.signature,
        state=_continuous_report_state(),
        params={},
        seed=5,
    )

    receipt = TruthfulnessReceipt.model_validate(result.artifacts["truthfulness_receipt"])
    assert receipt.runtime_truthfulness_tier is TruthfulnessTier.UNVERIFIED
    assert receipt.degradation_reasons == ("calibration_diagnostics_report_not_established",)


@pytest.mark.parametrize("representation", ["unsupported_version", "task_target_mismatch"])
def test_dispatcher_rejects_unsupported_or_cross_task_report_contract(
    representation: str,
) -> None:
    history = SelectionHistoryStore()
    dispatcher = MethodDispatcher(runtime_history=history, enable_runtime_selection=False)
    dispatcher.register_runner(
        _ContinuousCalibrationReportRunner(
            representation=representation,
            sidecar=_positive_calibration_sidecar(),
        )
    )
    result = dispatcher.dispatch(
        method_class=CalibrationDiagnosticEstimator,
        signature=CalibrationDiagnosticEstimator.signature,
        state=_continuous_report_state(),
        params={},
        seed=6,
    )

    receipt = TruthfulnessReceipt.model_validate(result.artifacts["truthfulness_receipt"])
    assert receipt.runtime_truthfulness_tier is TruthfulnessTier.UNVERIFIED
    assert receipt.degradation_reasons == ("calibration_diagnostics_report_not_established",)


class _UncontractedTaskLabelRunner(MethodRunner):
    """Return a self-labeled mapping without a declared output contract."""

    @property
    def supported_backends(self) -> frozenset[ComputeBackend]:
        return frozenset({ComputeBackend.JAX})

    def is_available(self) -> bool:
        return True

    def execute(
        self,
        *,
        method_class: type,
        signature: MethodSignature,
        state: Any,
        params: Mapping[str, Any],
        seed: int,
    ) -> MethodResult:
        del method_class, signature, state, params
        return MethodResult(
            output={"result": {"task": "continuous"}},
            timing=MethodTiming(wall_time_ms=1.0),
            reproducibility=ReproducibilityInfo(
                backend=ComputeBackend.JAX,
                determinism_tier=DeterminismTier.LIBRARY_DETERMINISTIC,
                seed=seed,
            ),
            artifacts={
                "truthfulness_receipt": _positive_calibration_sidecar().model_dump(mode="json")
            },
        )


def test_dispatcher_does_not_infer_calibration_contract_from_task_label() -> None:
    dispatcher = MethodDispatcher(enable_runtime_selection=False)
    dispatcher.register_runner(_UncontractedTaskLabelRunner())
    result = dispatcher.dispatch(
        method_class=_DummyMethod,
        signature=_DummyMethod.signature,
        state={},
        params={},
        seed=4,
    )

    receipt = TruthfulnessReceipt.model_validate(result.artifacts["truthfulness_receipt"])
    assert receipt.runtime_truthfulness_tier is TruthfulnessTier.APPROXIMATE_CALIBRATED

    with pytest.raises(MethodContractError, match="method_class_signature_mismatch"):
        dispatcher.dispatch(
            method_class=CalibrationDiagnosticEstimator,
            signature=_make_signature(),
            state={},
            params={},
            seed=5,
        )


def test_dispatcher_preserves_valid_binary_calibration_receipt() -> None:
    dispatcher = MethodDispatcher(enable_runtime_selection=False)
    probabilities = np.full(40, 0.5, dtype=float)
    outcomes = np.tile(np.asarray([0.0, 1.0]), 20)

    result = dispatcher.dispatch(
        method_class=CalibrationDiagnosticEstimator,
        signature=CalibrationDiagnosticEstimator.signature,
        state={"predicted_probs": probabilities, "observed_outcomes": outcomes},
        params={},
        seed=5,
    )

    report = result.output["result"]
    assert isinstance(report, CalibrationDiagnosticsReport)
    assert report.task == "binary"
    receipt = TruthfulnessReceipt.model_validate(result.artifacts["truthfulness_receipt"])
    assert receipt.runtime_truthfulness_tier is TruthfulnessTier.APPROXIMATE_CALIBRATED
    assert receipt.truthfulness_scope is TruthfulnessScope.PREDICTIVE_CALIBRATION


def test_dispatcher_preserves_valid_multiclass_calibration_report() -> None:
    class MulticlassCalibrationMethod:
        signature = replace(CalibrationDiagnosticEstimator.signature, name="multiclass_calibration")

        @staticmethod
        def pure_step(state: Mapping[str, Any], params: Mapping[str, Any]) -> dict[str, Any]:
            del params
            return {
                "result": evaluate_multiclass(
                    y_true=state["labels"],
                    y_prob=state["probabilities"],
                )
            }

    labels = np.arange(40, dtype=int) % 3
    probabilities = np.eye(3, dtype=float)[labels]
    dispatcher = MethodDispatcher(enable_runtime_selection=False)
    result = dispatcher.dispatch(
        method_class=MulticlassCalibrationMethod,
        signature=MulticlassCalibrationMethod.signature,
        state={"labels": labels, "probabilities": probabilities},
        params={},
        seed=5,
    )

    report = result.output["result"]
    assert isinstance(report, CalibrationDiagnosticsReport)
    assert report.task == "multiclass"
    receipt = TruthfulnessReceipt.model_validate(result.artifacts["truthfulness_receipt"])
    assert receipt == report.to_truthfulness_receipt()
    assert receipt.runtime_truthfulness_tier is TruthfulnessTier.APPROXIMATE_CALIBRATED


@pytest.mark.parametrize("alias_representation", ["typed", "mapping"])
@pytest.mark.parametrize("alias_location", ["output", "artifact"])
def test_dispatcher_telemetry_uses_merged_receipt_not_unselected_alias(
    alias_representation: str, alias_location: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    history = SelectionHistoryStore()
    original_pure_step = CalibrationDiagnosticEstimator.pure_step

    def pure_step_with_report_alias(
        state: Mapping[str, Any], params: Mapping[str, Any]
    ) -> dict[str, Any]:
        output = original_pure_step(state, params)
        alias_report = evaluate_continuous(y_true=state["y_true"], intervals=state["intervals"])
        alias_report_value = (
            alias_report.model_dump(mode="json")
            if alias_representation == "mapping"
            else alias_report
        )
        if alias_location == "output":
            output["report"] = alias_report_value
        else:
            output["__numpy_artifacts__"] = {
                "truthfulness_receipt": _positive_calibration_sidecar().model_dump(mode="json"),
                "aux_diagnostics": alias_report_value,
            }
        return output

    monkeypatch.setattr(
        CalibrationDiagnosticEstimator,
        "pure_step",
        staticmethod(pure_step_with_report_alias),
    )
    dispatcher = MethodDispatcher(runtime_history=history, enable_runtime_selection=False)
    result = dispatcher.dispatch(
        method_class=CalibrationDiagnosticEstimator,
        signature=CalibrationDiagnosticEstimator.signature,
        state=_continuous_report_state(),
        params={},
        seed=7,
    )

    receipt = TruthfulnessReceipt.model_validate(result.artifacts["truthfulness_receipt"])
    assert receipt.runtime_truthfulness_tier is TruthfulnessTier.APPROXIMATE_CALIBRATED
    telemetry = history.latest_record_for(CalibrationDiagnosticEstimator.signature.fqn)
    assert telemetry is not None
    assert telemetry.runtime_truthfulness_tier == "approximate_calibrated"


def test_dispatcher_retries_declared_backend_when_profile_selected_backend_fails() -> None:
    history = _history_with_numpy_advantage()
    dispatcher = MethodDispatcher(runtime_history=history)
    jax_runner = _RecordingRunner(ComputeBackend.JAX)
    numpy_runner = _RecordingRunner(ComputeBackend.NUMPY, fail=True)
    dispatcher.register_runner(jax_runner)
    dispatcher.register_runner(numpy_runner)

    result = dispatcher.dispatch(
        method_class=_DummyMethod,
        signature=_DummyMethod.signature,
        state={"X": np.ones((64, 4))},
        params={},
        seed=9,
    )

    assert result.output["backend"] == "jax"
    assert numpy_runner.calls == [ComputeBackend.NUMPY]
    assert jax_runner.calls == [ComputeBackend.JAX]
    assert result.warnings == ()


def test_dispatcher_preserves_cross_backend_equivalence_ref() -> None:
    dispatcher = MethodDispatcher(enable_runtime_selection=False)
    jax_runner = _RecordingRunner(
        ComputeBackend.JAX,
        equivalence_ref="sha256:" + "a" * 64,
    )
    dispatcher.register_runner(jax_runner)

    result = dispatcher.dispatch(
        method_class=_DummyMethod,
        signature=_DummyMethod.signature,
        state={"X": np.ones((8, 2))},
        params={},
        seed=3,
    )

    assert result.cross_backend_equivalence_ref == "sha256:" + "a" * 64


def test_dispatcher_attaches_resolved_cross_backend_equivalence_certificate() -> None:
    history = _history_with_numpy_advantage()
    numpy_runner = _RecordingRunner(ComputeBackend.NUMPY)
    jax_runner = _RecordingRunner(ComputeBackend.JAX)
    source_result = numpy_runner.execute(
        method_class=_DummyMethod,
        signature=_DummyMethod.signature,
        state={"X": np.ones((8, 2))},
        params={},
        seed=11,
    )
    target_result = jax_runner.execute(
        method_class=_DummyMethod,
        signature=_DummyMethod.signature,
        state={"X": np.ones((8, 2))},
        params={},
        seed=11,
    )
    registry = InMemoryEquivalenceCertificateRegistry()
    registry.register(
        certificate_ref="sha256:" + "b" * 64,
        attestation_ref="sha256:" + "c" * 64,
        certificate=CrossBackendEquivalenceCertificate(
            certificate_id="xbeq:test:dispatch",
            method_fqn=_DummyMethod.signature.fqn,
            runtime_envelope=runtime_envelope_from_results(
                source_result=source_result,
                target_result=target_result,
            ),
            field_specs=(
                FieldToleranceSpec(
                    path="output.backend",
                    comparator=ComparatorKind.EXACT,
                ),
            ),
        ),
    )
    dispatcher = MethodDispatcher(
        runtime_history=history,
        equivalence_resolver=registry,
    )
    dispatcher.register_runner(_RecordingRunner(ComputeBackend.JAX))
    dispatcher.register_runner(_RecordingRunner(ComputeBackend.NUMPY))

    result = dispatcher.dispatch(
        method_class=_DummyMethod,
        signature=_DummyMethod.signature,
        state={"X": np.ones((64, 4))},
        params={},
        seed=11,
    )

    assert result.output["backend"] == "numpy"
    assert result.cross_backend_equivalence_ref == "sha256:" + "b" * 64
    assert result.artifacts["cross_backend_equivalence"]["attestation_ref"] == "sha256:" + "c" * 64


def test_dispatcher_default_singleton_uses_global_equivalence_resolver() -> None:
    history = _history_with_numpy_advantage()
    numpy_runner = _RecordingRunner(ComputeBackend.NUMPY)
    jax_runner = _RecordingRunner(ComputeBackend.JAX)
    source_result = numpy_runner.execute(
        method_class=_DummyMethod,
        signature=_DummyMethod.signature,
        state={"X": np.ones((8, 2))},
        params={},
        seed=21,
    )
    target_result = jax_runner.execute(
        method_class=_DummyMethod,
        signature=_DummyMethod.signature,
        state={"X": np.ones((8, 2))},
        params={},
        seed=21,
    )
    registry = InMemoryEquivalenceCertificateRegistry()
    registry.register(
        certificate_ref="sha256:" + "d" * 64,
        certificate=CrossBackendEquivalenceCertificate(
            certificate_id="xbeq:test:default-path",
            method_fqn=_DummyMethod.signature.fqn,
            runtime_envelope=runtime_envelope_from_results(
                source_result=source_result,
                target_result=target_result,
            ),
            field_specs=(
                FieldToleranceSpec(
                    path="output.backend",
                    comparator=ComparatorKind.EXACT,
                ),
            ),
        ),
    )
    set_default_equivalence_resolver(registry)

    dispatcher = MethodDispatcher.get_instance()
    dispatcher._runtime_history = history
    dispatcher.register_runner(_RecordingRunner(ComputeBackend.JAX))
    dispatcher.register_runner(_RecordingRunner(ComputeBackend.NUMPY))

    result = dispatcher.dispatch(
        method_class=_DummyMethod,
        signature=_DummyMethod.signature,
        state={"X": np.ones((64, 4))},
        params={},
        seed=21,
    )

    assert get_default_equivalence_resolver() is registry
    assert result.output["backend"] == "numpy"
    assert result.cross_backend_equivalence_ref == "sha256:" + "d" * 64


def test_dispatcher_explicit_equivalence_resolver_overrides_global_default() -> None:
    history = _history_with_numpy_advantage()
    numpy_runner = _RecordingRunner(ComputeBackend.NUMPY)
    jax_runner = _RecordingRunner(ComputeBackend.JAX)
    source_result = numpy_runner.execute(
        method_class=_DummyMethod,
        signature=_DummyMethod.signature,
        state={"X": np.ones((8, 2))},
        params={},
        seed=23,
    )
    target_result = jax_runner.execute(
        method_class=_DummyMethod,
        signature=_DummyMethod.signature,
        state={"X": np.ones((8, 2))},
        params={},
        seed=23,
    )
    global_registry = InMemoryEquivalenceCertificateRegistry()
    global_registry.register(
        certificate_ref="sha256:" + "e" * 64,
        certificate=CrossBackendEquivalenceCertificate(
            certificate_id="xbeq:test:global",
            method_fqn="other.method@1.0.0",
            runtime_envelope=runtime_envelope_from_results(
                source_result=source_result,
                target_result=target_result,
            ),
            field_specs=(
                FieldToleranceSpec(
                    path="output.backend",
                    comparator=ComparatorKind.EXACT,
                ),
            ),
        ),
    )
    explicit_registry = InMemoryEquivalenceCertificateRegistry()
    explicit_registry.register(
        certificate_ref="sha256:" + "f" * 64,
        certificate=CrossBackendEquivalenceCertificate(
            certificate_id="xbeq:test:explicit",
            method_fqn=_DummyMethod.signature.fqn,
            runtime_envelope=runtime_envelope_from_results(
                source_result=source_result,
                target_result=target_result,
            ),
            field_specs=(
                FieldToleranceSpec(
                    path="output.backend",
                    comparator=ComparatorKind.EXACT,
                ),
            ),
        ),
    )
    set_default_equivalence_resolver(global_registry)

    dispatcher = MethodDispatcher(
        runtime_history=history,
        equivalence_resolver=explicit_registry,
    )
    dispatcher.register_runner(_RecordingRunner(ComputeBackend.JAX))
    dispatcher.register_runner(_RecordingRunner(ComputeBackend.NUMPY))

    result = dispatcher.dispatch(
        method_class=_DummyMethod,
        signature=_DummyMethod.signature,
        state={"X": np.ones((64, 4))},
        params={},
        seed=23,
    )

    assert result.cross_backend_equivalence_ref == "sha256:" + "f" * 64


def test_dispatcher_preserves_existing_equivalence_ref_when_global_resolver_matches() -> None:
    history = _history_with_numpy_advantage()
    numpy_runner = _RecordingRunner(
        ComputeBackend.NUMPY,
        equivalence_ref="sha256:" + "1" * 64,
    )
    jax_runner = _RecordingRunner(ComputeBackend.JAX)
    source_result = numpy_runner.execute(
        method_class=_DummyMethod,
        signature=_DummyMethod.signature,
        state={"X": np.ones((8, 2))},
        params={},
        seed=25,
    )
    target_result = jax_runner.execute(
        method_class=_DummyMethod,
        signature=_DummyMethod.signature,
        state={"X": np.ones((8, 2))},
        params={},
        seed=25,
    )
    registry = InMemoryEquivalenceCertificateRegistry()
    registry.register(
        certificate_ref="sha256:" + "2" * 64,
        certificate=CrossBackendEquivalenceCertificate(
            certificate_id="xbeq:test:preserve-existing",
            method_fqn=_DummyMethod.signature.fqn,
            runtime_envelope=runtime_envelope_from_results(
                source_result=source_result,
                target_result=target_result,
            ),
            field_specs=(
                FieldToleranceSpec(
                    path="output.backend",
                    comparator=ComparatorKind.EXACT,
                ),
            ),
        ),
    )
    set_default_equivalence_resolver(registry)

    dispatcher = MethodDispatcher(runtime_history=history)
    dispatcher.register_runner(jax_runner)
    dispatcher.register_runner(numpy_runner)

    result = dispatcher.dispatch(
        method_class=_DummyMethod,
        signature=_DummyMethod.signature,
        state={"X": np.ones((64, 4))},
        params={},
        seed=25,
    )

    assert result.output["backend"] == "numpy"
    assert result.cross_backend_equivalence_ref == "sha256:" + "1" * 64


def test_dispatcher_records_degraded_recovery_when_profile_backend_fails(monkeypatch) -> None:
    history = _history_with_numpy_advantage()
    dispatcher = MethodDispatcher(runtime_history=history)
    jax_runner = _RecordingRunner(ComputeBackend.JAX)
    numpy_runner = _RecordingRunner(ComputeBackend.NUMPY, fail=True)
    dispatcher.register_runner(jax_runner)
    dispatcher.register_runner(numpy_runner)
    tracer = _FakeTracer()
    metrics = _FakeMetrics()
    monkeypatch.setattr("polisyos.foundry.methods.backends.dispatch.get_tracer", lambda: tracer)
    monkeypatch.setattr("polisyos.foundry.methods.backends.dispatch.get_metrics", lambda: metrics)

    result = dispatcher.dispatch(
        method_class=_DummyMethod,
        signature=_DummyMethod.signature,
        state={"X": np.ones((64, 4))},
        params={},
        seed=9,
    )

    assert result.output["backend"] == "jax"
    assert "dispatch_backend_mismatch:jax->jax" not in result.warnings
    assert metrics.degraded_paths == [
        {
            "component": "foundry.method.dispatch",
            "operation": _DummyMethod.signature.fqn,
            "reason": "fallback_recovery",
            "error_type": None,
        }
    ]
    assert len(metrics.foundry_dispatch_outcomes) == 1
    assert metrics.foundry_dispatch_outcomes[0][0] == "success"
    assert metrics.foundry_dispatch_outcomes[0][1] >= 0.0


def test_dispatcher_fail_closes_on_unclassified_profile_backend_error(monkeypatch) -> None:
    history = _history_with_numpy_advantage()
    dispatcher = MethodDispatcher(runtime_history=history)
    jax_runner = _RecordingRunner(ComputeBackend.JAX)
    numpy_runner = _RecordingRunner(ComputeBackend.NUMPY, error=KeyError("unexpected lookup"))
    dispatcher.register_runner(jax_runner)
    dispatcher.register_runner(numpy_runner)
    tracer = _FakeTracer()
    metrics = _FakeMetrics()
    monkeypatch.setattr("polisyos.foundry.methods.backends.dispatch.get_tracer", lambda: tracer)
    monkeypatch.setattr("polisyos.foundry.methods.backends.dispatch.get_metrics", lambda: metrics)

    with pytest.raises(KeyError, match="unexpected lookup"):
        dispatcher.dispatch(
            method_class=_DummyMethod,
            signature=_DummyMethod.signature,
            state={"X": np.ones((64, 4))},
            params={},
            seed=9,
        )

    assert numpy_runner.calls == [ComputeBackend.NUMPY]
    assert jax_runner.calls == []
    assert len(metrics.foundry_dispatch_outcomes) == 1
    assert metrics.foundry_dispatch_outcomes[0][0] == "error"
    assert metrics.foundry_dispatch_outcomes[0][1] >= 0.0


def test_dispatcher_records_advisor_execution_context_in_runtime_history() -> None:
    history = SelectionHistoryStore()
    dispatcher = MethodDispatcher(
        runtime_history=history,
        enable_runtime_selection=False,
    )
    jax_runner = _RecordingRunner(ComputeBackend.JAX)
    dispatcher.register_runner(jax_runner)

    result = dispatcher.dispatch(
        method_class=_DummyMethod,
        signature=_DummyMethod.signature,
        state={"X": np.ones((8, 2))},
        params={
            ADVISOR_EXECUTION_CONTEXT_PARAM: AdvisorExecutionContext(
                query_fingerprint="query-abc",
                loss_profile_id="coverage_strict",
                candidate_fqns=(
                    _DummyMethod.signature.fqn,
                    "tests.dispatch.alternative@1.0.0",
                ),
                selected_rank=1,
                selection_propensity=0.5,
                advisor_score_vector={
                    _DummyMethod.signature.fqn: 12.0,
                    "tests.dispatch.alternative@1.0.0": 11.2,
                },
                shadow_loss_estimates={"tests.dispatch.alternative@1.0.0": 0.2},
            ).model_dump(mode="json")
        },
        seed=5,
    )

    assert result.output["backend"] == "jax"
    record = history.latest_record_for(_DummyMethod.signature.fqn)
    assert record is not None
    assert record.query_fingerprint == "query-abc"
    assert record.loss_profile_id == "coverage_strict"
    assert record.candidate_fqns == (
        _DummyMethod.signature.fqn,
        "tests.dispatch.alternative@1.0.0",
    )
    assert record.selected_rank == 1
    assert record.selection_propensity == pytest.approx(0.5)
    assert record.advisor_score_vector["tests.dispatch.alternative@1.0.0"] == pytest.approx(11.2)
    assert record.shadow_loss_estimates["tests.dispatch.alternative@1.0.0"] == pytest.approx(0.2)


def test_dispatcher_records_exact_monotonic_duration(monkeypatch) -> None:
    from types import SimpleNamespace

    from polisyos.foundry.methods.backends import dispatch as dispatch_module

    history = SelectionHistoryStore()
    dispatcher = MethodDispatcher(runtime_history=history)
    runner = _RecordingRunner(ComputeBackend.JAX)
    dispatcher.register_runner(runner)
    tracer = _FakeTracer()
    metrics = _FakeMetrics()
    monkeypatch.setattr(dispatch_module, "get_tracer", lambda: tracer)
    monkeypatch.setattr(dispatch_module, "get_metrics", lambda: metrics)

    wall_clock_time = dispatch_module._time.time
    values = iter((10.0, 10.25, 10.75, 12.5))
    reads: list[float] = []

    def controlled_monotonic_clock() -> float:
        value = next(values)
        reads.append(value)
        return value

    monkeypatch.setattr(
        dispatch_module,
        "_time",
        SimpleNamespace(
            perf_counter=controlled_monotonic_clock,
            time=wall_clock_time,
        ),
    )

    dispatcher.dispatch(
        method_class=_DummyMethod,
        signature=_DummyMethod.signature,
        state={"X": np.ones((8, 2))},
        params={},
        seed=31,
    )

    assert reads == [10.0, 10.25, 10.75, 12.5]
    assert metrics.foundry_dispatch_outcomes == [("success", 2.5)]
    records = history.records_for(_DummyMethod.signature.fqn)
    assert len(records) == 1
    assert records[0].success is True


def test_prometheus_exporter_emits_real_dispatch_counter_series(monkeypatch) -> None:
    from opentelemetry import metrics as otel_metrics
    from opentelemetry.sdk.metrics import MeterProvider

    from polisyos.core.observability import _metrics_registry_base as registry_base
    from polisyos.core.observability._metrics_registry_base import MetricsRegistryBase
    from polisyos.core.observability.config import (
        MetricsExporterType,
        OTelConfig,
        ResourceConfig,
    )
    from polisyos.core.observability.metrics_parts import MetricsRegistry
    from polisyos.foundry.methods.backends import dispatch as dispatch_module

    exporter_module = pytest.importorskip("opentelemetry.exporter.prometheus")
    prometheus_client = pytest.importorskip("prometheus_client")
    reader = None
    provider = None
    try:
        reader = exporter_module.PrometheusMetricReader(disable_target_info=True)
        provider = MeterProvider(metric_readers=[reader])
        config = OTelConfig(
            enabled=True,
            metrics_exporter=MetricsExporterType.NONE,
            environment="s2d-dispatch-exporter",
            service_name="dispatch-exporter-test",
            service_version="test",
        )
        monkeypatch.setattr(registry_base, "get_default_config", lambda: config)
        monkeypatch.setattr(
            registry_base,
            "get_resource_config",
            lambda _: ResourceConfig(
                service_name="dispatch-exporter-test",
                service_version="test",
            ),
        )
        monkeypatch.setattr(otel_metrics, "get_meter", provider.get_meter)
        monkeypatch.setattr(otel_metrics, "set_meter_provider", lambda _: None)
        monkeypatch.setattr(MetricsRegistryBase, "_instance", None)
        monkeypatch.setattr(MetricsRegistryBase, "_initialized", False)
        metrics = MetricsRegistry()
        monkeypatch.setattr(dispatch_module, "get_metrics", lambda: metrics)
        monkeypatch.setattr(dispatch_module, "get_tracer", lambda: _FakeTracer())

        success_dispatcher = MethodDispatcher(
            runtime_history=SelectionHistoryStore(),
            enable_runtime_selection=False,
        )
        success_dispatcher.register_runner(_RecordingRunner(ComputeBackend.JAX))
        success_dispatcher.dispatch(
            method_class=_DummyMethod,
            signature=_DummyMethod.signature,
            state={"X": np.ones((8, 2))},
            params={},
            seed=32,
        )

        CircuitBreakerRegistry.reset_instance()
        error_dispatcher = MethodDispatcher(
            runtime_history=SelectionHistoryStore(),
            enable_runtime_selection=False,
        )
        primary_error = RuntimeError("primary failed")
        fallback_error = RuntimeError("fallback failed")
        primary_runner = _RecordingRunner(ComputeBackend.JAX, error=primary_error)
        fallback_runner = _RecordingRunner(ComputeBackend.NUMPY, error=fallback_error)
        error_dispatcher.register_runner(primary_runner)
        error_dispatcher.register_runner(fallback_runner)
        with pytest.raises(RuntimeError, match="primary failed") as exc_info:
            error_dispatcher.dispatch(
                method_class=_DummyMethod,
                signature=_DummyMethod.signature,
                state={"X": np.ones((8, 2))},
                params={},
                seed=33,
            )
        assert exc_info.value is primary_error
        assert primary_runner.calls == [ComputeBackend.JAX]
        assert fallback_runner.calls == []

        CircuitBreakerRegistry.reset_instance()
        history = _history_with_numpy_advantage()
        numpy_runner = _RecordingRunner(ComputeBackend.NUMPY, fail=True)
        jax_runner = _RecordingRunner(ComputeBackend.JAX)
        fallback_dispatcher = MethodDispatcher(runtime_history=history)
        fallback_dispatcher.register_runner(jax_runner)
        fallback_dispatcher.register_runner(numpy_runner)
        recovered = fallback_dispatcher.dispatch(
            method_class=_DummyMethod,
            signature=_DummyMethod.signature,
            state={"X": np.ones((64, 4))},
            params={},
            seed=34,
        )
        assert recovered.output["backend"] == "jax"
        assert numpy_runner.calls == [ComputeBackend.NUMPY]
        assert jax_runner.calls == [ComputeBackend.JAX]

        exposition = prometheus_client.generate_latest(prometheus_client.REGISTRY).decode("utf-8")

        _assert_prometheus_dispatch_counts(
            exposition,
            environment="s2d-dispatch-exporter",
            expected={"success": 2.0, "error": 1.0},
        )
    finally:
        if provider is not None:
            provider.shutdown()
        elif reader is not None:
            reader.shutdown()
