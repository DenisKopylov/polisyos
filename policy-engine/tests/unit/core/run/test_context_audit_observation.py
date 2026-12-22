from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import cast

import pytest

from polisyos.core import registry
from polisyos.core.artifacts.protocol import ArtifactStore
from polisyos.core.artifacts.store import FileSystemCAS
from polisyos.core.run import context as run_context
from polisyos.core.run.context import (
    AuditSinkCallObservation,
    AuditSinkObservationPort,
    AuditSinkSelectionObservation,
    RunContext,
    _build_run_audit_sink,
)
from polisyos.core.security import audit_sink
from polisyos.core.trace.record import TraceRecord

_AUDIT_ENV_KEYS = (
    "POLISYOS_AUDIT_CHAIN_ENABLED",
    "POLISYOS_AUDIT_HOT_TIER_URL",
    "POLISYOS_AUDIT_COLD_TIER_BUCKET",
    "POLISYOS_AUDIT_COLD_TIER_PREFIX",
    "POLISYOS_AUDIT_COLD_TIER_REGION",
)


class _RecordingObserver:
    def __init__(self) -> None:
        self.selection: AuditSinkSelectionObservation | None = None
        self.calls: list[AuditSinkCallObservation] = []

    def selected(self, observation: AuditSinkSelectionObservation) -> None:
        self.selection = observation

    def called(self, observation: AuditSinkCallObservation) -> None:
        self.calls.append(observation)


class _RecordingTrace:
    def __init__(self) -> None:
        self.records: list[TraceRecord] = []

    def emit(self, record: TraceRecord) -> None:
        self.records.append(record)


class _FailingAuditSink:
    def __init__(self) -> None:
        self.closed = False

    def emit(self, _record: TraceRecord) -> None:
        raise OSError("audit replica unavailable")

    def close(self) -> None:
        self.closed = True


def _clear_audit_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    for key in _AUDIT_ENV_KEYS:
        monkeypatch.delenv(key, raising=False)


def _minimal_context(
    *,
    trace: _RecordingTrace,
    audit_sink: object | None = None,
    observer: AuditSinkObservationPort | None = None,
    selection: AuditSinkSelectionObservation | None = None,
) -> RunContext:
    return RunContext(
        store=cast("ArtifactStore", object()),
        trace=cast("object", trace),  # type: ignore[arg-type]
        run_manifest=cast("object", SimpleNamespace(run_id="R_observe")),  # type: ignore[arg-type]
        _audit_sink=cast("object", audit_sink),  # type: ignore[arg-type]
        _audit_sink_observer=observer,
        _audit_sink_selection=selection,
    )


def test_start_observes_actual_sink_factory_consumer_and_close(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _clear_audit_environment(monkeypatch)
    monkeypatch.setenv("POLISYOS_AUDIT_CHAIN_ENABLED", "1")
    store = FileSystemCAS(tmp_path / "cas")
    bundle = registry.build_default_registry_bundle(store).bundle_ref
    observer = _RecordingObserver()
    run_dir = tmp_path / "runs" / "R_observe_actual"

    context = RunContext.start(
        store,
        bundle,
        run_id="R_observe_actual",
        run_dir=run_dir,
        audit_sink_observer=observer,
    )
    context.finalize(status="ok")

    selection = context.audit_sink_selection
    assert selection is observer.selection
    assert selection is not None and selection.enabled is True
    assert selection.status == "constructed"
    assert selection.backend_factory_called is True
    assert selection.backend_factory is not None
    assert selection.provider is not None
    assert selection.consumer is context._audit_sink
    assert selection.constructor_call is not None
    assert selection.constructor_call.local_path == run_dir / "audit.jsonl"
    assert len(selection.config_sha256) == 64
    assert selection.config_sha256 == selection.config_after_sha256
    assert [call.operation for call in context.audit_sink_calls] == ["emit", "emit", "close"]
    assert context.audit_sink_calls[0].record is not None
    assert context.audit_sink_calls[0].record.event == "RUN_STARTED"
    assert context.audit_sink_calls[1].record is not None
    assert context.audit_sink_calls[1].record.event == "RUN_FINALIZED"
    assert context.audit_sink_calls[0].consumer is selection.consumer
    assert context.audit_sink_calls[-1].consumer is selection.consumer
    assert context.audit_sink_observation is not None
    assert context.audit_sink_observation.calls == context.audit_sink_calls


def test_observed_disabled_to_enabled_drift_is_refused_before_trace_output(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _clear_audit_environment(monkeypatch)
    monkeypatch.setenv("POLISYOS_AUDIT_CHAIN_ENABLED", "0")
    store = FileSystemCAS(tmp_path / "cas")
    bundle = registry.build_default_registry_bundle(store).bundle_ref
    observer = _RecordingObserver()
    context = RunContext.start(
        store,
        bundle,
        run_id="R_observe_drift",
        run_dir=tmp_path / "runs" / "R_observe_drift",
        audit_sink_observer=observer,
    )
    trace_path = context.trace_path
    assert trace_path is not None
    before = trace_path.read_bytes()

    monkeypatch.setenv("POLISYOS_AUDIT_CHAIN_ENABLED", "1")
    with pytest.raises(run_context._FinalizeRecoveryError, match="selection_changed_before_emit"):
        context._emit_record("core", "MUST_NOT_BE_WRITTEN")

    assert trace_path.read_bytes() == before
    assert all(call.record is None or call.record.event != "MUST_NOT_BE_WRITTEN" for call in observer.calls)
    context.suspend_for_resume()


def test_changed_consumer_is_refused_before_trace_output(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _clear_audit_environment(monkeypatch)
    observer = _RecordingObserver()
    selection = _build_run_audit_sink(
        "R_observe",
        tmp_path,
        tenant_id=None,
        cell_id=None,
        observer=observer,
    )
    trace = _RecordingTrace()
    context = _minimal_context(trace=trace, observer=observer, selection=selection)
    context._audit_sink = _FailingAuditSink()  # type: ignore[assignment]

    with pytest.raises(run_context._FinalizeRecoveryError, match="selection_changed_before_emit"):
        context._emit_record("core", "MUST_NOT_BE_WRITTEN")

    assert trace.records == []
    assert len(context.audit_sink_calls) == 1
    assert context.audit_sink_calls[0].operation == "close"
    assert context.audit_sink_calls[0].status == "skipped"


def test_observed_audit_emit_failure_propagates_after_canonical_trace_write(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _clear_audit_environment(monkeypatch)
    monkeypatch.setenv("POLISYOS_AUDIT_CHAIN_ENABLED", "1")
    observer = _RecordingObserver()
    selection = _build_run_audit_sink(
        "R_observe",
        tmp_path,
        tenant_id=None,
        cell_id=None,
        observer=observer,
    )
    assert selection.consumer is not None
    trace = _RecordingTrace()
    context = _minimal_context(
        trace=trace,
        audit_sink=selection.consumer,
        observer=observer,
        selection=selection,
    )
    original_emit = selection.consumer.emit

    def fail(_record: TraceRecord) -> None:
        raise OSError("replica failure")

    monkeypatch.setattr(selection.consumer, "emit", fail)
    with pytest.raises(OSError, match="replica failure"):
        context._emit_record("core", "AUDIT_REQUIRED_RECORD")
    monkeypatch.setattr(selection.consumer, "emit", original_emit)

    assert [record.event for record in trace.records] == ["AUDIT_REQUIRED_RECORD"]
    assert context.audit_sink_calls[-1].status == "failed"
    assert context.audit_sink_calls[-1].error_type == "OSError"
    assert context.audit_sink_calls[-1].consumer is selection.consumer
    context._close_audit_sink(suppress=False)


def test_observed_audit_close_failure_propagates(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _clear_audit_environment(monkeypatch)
    monkeypatch.setenv("POLISYOS_AUDIT_CHAIN_ENABLED", "1")
    observer = _RecordingObserver()
    selection = _build_run_audit_sink(
        "R_observe",
        tmp_path,
        tenant_id=None,
        cell_id=None,
        observer=observer,
    )
    assert selection.consumer is not None
    original_close = selection.consumer.close

    def fail() -> None:
        raise OSError("audit close failed")

    monkeypatch.setattr(selection.consumer, "close", fail)
    context = _minimal_context(
        trace=_RecordingTrace(),
        audit_sink=selection.consumer,
        observer=observer,
        selection=selection,
    )
    with pytest.raises(OSError, match="audit close failed"):
        context._close_audit_sink(suppress=True)
    assert context.audit_sink_calls[-1].operation == "close"
    assert context.audit_sink_calls[-1].status == "failed"
    assert context.audit_sink_calls[-1].error_type == "OSError"
    monkeypatch.setattr(selection.consumer, "close", original_close)
    context._close_audit_sink(suppress=False)


def test_observed_enabled_sink_construction_failure_refuses_before_start(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _clear_audit_environment(monkeypatch)
    monkeypatch.setenv("POLISYOS_AUDIT_CHAIN_ENABLED", "1")
    store = FileSystemCAS(tmp_path / "cas")
    bundle = registry.build_default_registry_bundle(store).bundle_ref
    observer = _RecordingObserver()

    def fail_factory() -> list[object]:
        raise OSError("remote backend configuration unavailable")

    monkeypatch.setattr(audit_sink, "build_default_audit_backends_from_env", fail_factory)
    run_dir = tmp_path / "runs" / "R_observe_build_failure"
    with pytest.raises(
        run_context._FinalizeRecoveryError,
        match="run_audit_sink_required_unavailable",
    ):
        RunContext.start(
            store,
            bundle,
            run_id="R_observe_build_failure",
            run_dir=run_dir,
            audit_sink_observer=observer,
        )

    assert observer.selection is not None
    assert observer.selection.status == "failed"
    assert observer.selection.backend_factory_called is True
    assert observer.selection.error_type == "OSError"
    trace_path = run_dir / "trace.jsonl"
    assert not trace_path.exists() or trace_path.read_bytes() == b""


def test_candidate_audit_fanout_failure_keeps_trace_first_best_effort_behavior() -> None:
    trace = _RecordingTrace()
    context = _minimal_context(trace=trace, audit_sink=_FailingAuditSink())

    context._emit_record("core", "CANDIDATE_TRACE_SURVIVES")

    assert [record.event for record in trace.records] == ["CANDIDATE_TRACE_SURVIVES"]
