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
from polisyos.core.security.audit_sink import ChainedAuditSink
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


class _FakeBackend:
    def write(self, _entry: object) -> None:
        return None

    def flush(self) -> None:
        return None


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
    bundle = registry.build_default_registry_bundle(
        store,
        return_selected_profile=True,
    ).bundle_ref
    observer = _RecordingObserver()
    run_dir = tmp_path / "runs" / "R_observe_actual"

    context = RunContext.start(
        store,
        bundle,
        run_id="R_observe_actual",
        run_dir=run_dir,
        tenant_id="tenant-observe",
        cell_id="cell-observe",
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
    assert isinstance(selection.consumer, ChainedAuditSink)
    assert selection.constructor_call is not None
    assert selection.constructor_call.chain_id == "tenant-observe:cell-observe:R_observe_actual"
    assert selection.constructor_call.local_path == run_dir / "audit.jsonl"
    assert selection.consumer._chain_id == selection.constructor_call.chain_id
    assert selection.consumer._local.path == run_dir / "audit.jsonl"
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


def test_backend_factory_refs_and_consumer_keep_the_selected_backend_identity(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _clear_audit_environment(monkeypatch)
    monkeypatch.setenv("POLISYOS_AUDIT_CHAIN_ENABLED", "1")
    secret_endpoint = "https://private.invalid/audit/token"
    monkeypatch.setenv("POLISYOS_AUDIT_HOT_TIER_URL", secret_endpoint)
    backend = _FakeBackend()
    factory_calls: list[object] = []

    def selected_factory() -> list[object]:
        factory_calls.append(backend)
        return [backend]

    monkeypatch.setattr(audit_sink, "build_default_audit_backends_from_env", selected_factory)
    observer = _RecordingObserver()
    selection = _build_run_audit_sink(
        "R_observe_backend",
        tmp_path,
        tenant_id="tenant-backend",
        cell_id="cell-backend",
        observer=observer,
    )
    try:
        assert selection.backend_factory is selected_factory
        assert factory_calls == [backend]
        assert selection.backends == (backend,)
        assert selection.constructor_call is not None
        assert (
            selection.constructor_call.chain_id == "tenant-backend:cell-backend:R_observe_backend"
        )
        assert selection.constructor_call.local_path == tmp_path / "audit.jsonl"
        assert selection.constructor_call.backends[0] is backend
        assert selection.consumer is not None
        assert isinstance(selection.consumer, ChainedAuditSink)
        assert selection.consumer._replica_backends[0] is backend
        assert secret_endpoint not in repr(selection)
    finally:
        if selection.consumer is not None:
            selection.consumer.close()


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
    assert all(
        call.record is None or call.record.event != "MUST_NOT_BE_WRITTEN" for call in observer.calls
    )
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


def test_suspend_closes_selected_consumer_when_context_reference_is_cleared(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _clear_audit_environment(monkeypatch)
    monkeypatch.setenv("POLISYOS_AUDIT_CHAIN_ENABLED", "1")
    store = FileSystemCAS(tmp_path / "cas")
    bundle = registry.build_default_registry_bundle(store).bundle_ref
    context = RunContext.start(
        store,
        bundle,
        run_id="R_observe_missing_consumer",
        run_dir=tmp_path / "runs" / "R_observe_missing_consumer",
        audit_sink_observer=_RecordingObserver(),
    )
    selected_consumer = context._audit_sink
    assert selected_consumer is not None
    context._audit_sink = None

    with pytest.raises(
        run_context._FinalizeRecoveryError,
        match="run_audit_sink_consumer_changed_before_close",
    ):
        context.suspend_for_resume()

    assert context._active_lease is None
    assert context.audit_sink_calls[-1].operation == "close"
    assert context.audit_sink_calls[-1].status == "called"
    assert context.audit_sink_calls[-1].consumer is selected_consumer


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


@pytest.mark.parametrize("failed_operation", ["add_output", "update_manifest"])
def test_post_trace_audit_failure_requires_resume_reconciliation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    failed_operation: str,
) -> None:
    _clear_audit_environment(monkeypatch)
    monkeypatch.setenv("POLISYOS_AUDIT_CHAIN_ENABLED", "1")
    run_id = f"R_observe_recovery_{failed_operation}"
    store = FileSystemCAS(tmp_path / "cas")
    bundle = registry.build_default_registry_bundle(
        store,
        return_selected_profile=True,
    ).bundle_ref
    observer = _RecordingObserver()
    run_dir = tmp_path / "runs" / run_id
    context = RunContext.start(
        store,
        bundle,
        run_id=run_id,
        run_dir=run_dir,
        audit_sink_observer=observer,
    )
    assert context._audit_sink is not None
    sink = context._audit_sink
    original_emit = sink.emit
    failed_event = (
        "RUN_OUTPUT_ADDED" if failed_operation == "add_output" else "RUN_CONTEXT_SNAPSHOT"
    )
    fail_once = True

    def emit_then_fail_once(record: TraceRecord) -> None:
        nonlocal fail_once
        if record.event == failed_event and fail_once:
            fail_once = False
            raise OSError("one audit consumer failure")
        original_emit(record)

    monkeypatch.setattr(sink, "emit", emit_then_fail_once)
    manifest_before = context.run_manifest.model_copy(deep=True)
    if failed_operation == "add_output":
        with pytest.raises(OSError, match="one audit consumer failure"):
            context.add_output(bundle)
    else:
        with pytest.raises(OSError, match="one audit consumer failure"):
            context.update_manifest(control_job_id="job-recovered-from-trace")

    trace_path = context.trace_path
    assert trace_path is not None
    trace_after_failure = trace_path.read_bytes()
    records = [
        TraceRecord.model_validate_json(line)
        for line in trace_after_failure.decode("utf-8").splitlines()
    ]
    assert any(record.event == failed_event for record in records)
    assert context.run_manifest == manifest_before
    assert context.audit_sink_recovery_required is True

    try:
        if failed_operation == "add_output":
            persisted_owner_updates: list[object] = []
            original_persist = run_context._persist_run_owner_snapshot

            def observe_persist(*args: object, **kwargs: object) -> object:
                persisted_owner_updates.append(args)
                return original_persist(*args, **kwargs)

            monkeypatch.setattr(run_context, "_persist_run_owner_snapshot", observe_persist)
            with pytest.raises(
                run_context._FinalizeRecoveryError,
                match="recovery",
            ):
                context.update_manifest(control_job_id="must-not-be-persisted")
            assert persisted_owner_updates == []
        else:
            with pytest.raises(
                run_context._FinalizeRecoveryError,
                match="recovery",
            ):
                context.add_output(bundle)
        assert trace_path.read_bytes() == trace_after_failure
        assert context.run_manifest == manifest_before
    finally:
        if context._active_lease is not None:
            context.suspend_for_resume()

    assert context._active_lease is None
    recovered = RunContext.resume(
        store,
        run_id=run_id,
        run_dir=run_dir,
        registry_bundle=manifest_before.registry_bundle,
        producer=manifest_before.producer,
        env=manifest_before.env,
        access_scope=None,
        audit_sink_observer=_RecordingObserver(),
    )
    try:
        assert recovered.audit_sink_recovery_required is False
        if failed_operation == "add_output":
            assert bundle in recovered.run_manifest.outputs
        else:
            assert recovered.run_manifest.control_job_id == "job-recovered-from-trace"
    finally:
        recovered.suspend_for_resume()
