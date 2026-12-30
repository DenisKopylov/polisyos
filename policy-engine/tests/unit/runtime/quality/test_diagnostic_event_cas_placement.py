"""Prove diagnostic CAS placement and admission custody on the local owners."""

from __future__ import annotations

from pathlib import Path

import pytest

from polisyos.core.artifacts.store import FileSystemCAS
from polisyos.runtime.http.execution_policy import (
    RuntimeExecutionPolicyResolver,
    RuntimePrincipal,
)
from polisyos.runtime.http.services._control_contracts import (
    _ControlJobAdmissionDiagnosticBinding,
)
from polisyos.runtime.http.services.control.run_lifecycle import ControlPlaneService
from polisyos.runtime.http.services.control_plane_store import (
    ControlJobExecutionAdmissionError,
    ControlPlaneStore,
)
from polisyos.runtime.quality.diagnostic_events import (
    DiagnosticEventContractError,
    load_diagnostic_event_type_registry,
)
from polisyos.runtime.quality.event_log import RuntimeDiagnosticEventLog

CAS_WRITE = "polisyos.runtime.diagnostic.cas_write.v1"
PHASE = "polisyos.runtime.diagnostic.phase_transition.v1"
SCOPE_LIMIT = "polisyos.runtime.diagnostic.scope_limited.v1"
PRINCIPAL = RuntimePrincipal(
    subject="local-operator",
    tenant_id="tenant-a",
    cell_id="cell-a",
    roles=frozenset({"analyst"}),
    authenticated=True,
)


@pytest.fixture
def diagnostic_service(tmp_path: Path):
    """Wire the actual enqueue owner without unrelated workers or network setup."""
    database = tmp_path / "control.sqlite3"
    store = ControlPlaneStore(backend="sqlite", sqlite_path=database)
    cas = FileSystemCAS(tmp_path / "cas").for_tenant("tenant-a", cell_id="cell-a")
    service = object.__new__(ControlPlaneService)
    service._control_store = store
    service._artifact_store = cas
    service._diagnostic_event_log = RuntimeDiagnosticEventLog(store=store, artifact_store=cas)
    service._tracer = None
    service._metrics = None
    service._worker = None
    # This focused fixture bypasses __init__; mirror the optional default used by enqueue.
    service._organization_authority = None
    try:
        yield service, database
    finally:
        store.close()


def _enqueue(service: ControlPlaneService, principal: RuntimePrincipal, job_id: str):
    policy = RuntimeExecutionPolicyResolver(
        default_profile="dev",
        worker_backend="embedded",
        state_store_backend="sqlite",
        sqlite_path=":memory:",
        postgres_dsn=None,
    ).resolve(requested_profile="dev", principal=principal)
    return service._enqueue_job(
        job_id=job_id,
        job_kind="workflow_run",
        run_id="diagnostic-local-run",
        pipeline_id=None,
        payload={"case": "local-test"},
        policy=policy,
    )


def test_dev_enqueue_persists_two_exact_cas_facts_and_inline_progress(
    diagnostic_service,
):
    service, database = diagnostic_service
    job = _enqueue(service, PRINCIPAL, "job-established")
    assert job.progress["diagnostic_event_scope_status"] == "established"
    assert job.progress["diagnostic_event_authority"] == "progress_reference_only"
    assert "diagnostic_event_preparation_status" not in job.progress

    reader = ControlPlaneStore(backend="sqlite", sqlite_path=database)
    try:
        log = RuntimeDiagnosticEventLog(store=reader, artifact_store=service._artifact_store)
        records = log.list_events(job_id=job.job_id)
        assert sorted(row.event.event_type for row in records) == [
            CAS_WRITE,
            CAS_WRITE,
            PHASE,
        ]
        assert {row.event.event_id for row in records} == set(job.progress["diagnostic_event_ids"])
        for row in records:
            payload = log.load_payload(row)
            assert payload is not None
            source = reader.get_job_admission_diagnostic_source_event_record(
                event_id=row.event.event_id,
                payload=payload,
            )
            assert source.event_type == "job_created"
            if row.event.event_type == PHASE:
                assert row.payload_ref is None and row.payload_inline is not None
            else:
                expected_ref = (
                    job.payload_ref
                    if row.event.state_after == "payload_persisted"
                    else job.capability_manifest_ref
                )
                assert row.payload_ref == row.payload_sha256
                assert row.payload_ref is not None and row.payload_inline is None
                assert row.event.artifact_refs == (expected_ref,)
                assert payload["artifact_ref"] == expected_ref
    finally:
        reader.close()


def test_unestablished_dev_enqueues_without_announcing_cas_authority(
    diagnostic_service,
):
    service, _ = diagnostic_service
    job = _enqueue(service, RuntimePrincipal(), "job-unestablished")
    log = service._diagnostic_event_log
    records = log.list_events(job_id=job.job_id)
    assert sorted(row.event.event_type for row in records) == [
        PHASE,
        SCOPE_LIMIT,
        SCOPE_LIMIT,
    ]
    assert job.progress["diagnostic_event_scope_status"] == "not_established"
    assert job.progress["diagnostic_event_authority"] == "scope_limited"
    assert "diagnostic_event_preparation_status" not in job.progress
    for row in records:
        if row.event.event_type == SCOPE_LIMIT:
            payload = log.load_payload(row)
            assert payload is not None and payload["authority_status"] == "withheld"
            assert payload["withheld_event_type"] == CAS_WRITE
            assert "artifact_ref" not in payload
            assert not row.event.artifact_refs and not row.event.input_refs


def test_append_and_prepare_share_exact_registry_placement(diagnostic_service):
    service, _ = diagnostic_service
    job = _enqueue(service, PRINCIPAL, "job-storage")
    log = service._diagnostic_event_log
    fact = next(
        row for row in log.list_events(job_id=job.job_id) if row.event.event_type == CAS_WRITE
    )
    candidate = fact.event.model_copy(update={"event_id": "evt-placement", "payload_ref": None})
    with pytest.raises(DiagnosticEventContractError, match="requires a CAS payload reference"):
        log.prepare(candidate)

    payload = {"observation": "small scoped diagnostic"}
    automatic = log.append(candidate, payload=payload)
    assert automatic.payload_ref == automatic.payload_sha256 and automatic.payload_ref is not None
    assert automatic.payload_inline is None and log.load_payload(automatic) == payload

    registry = load_diagnostic_event_type_registry()
    chosen = log.prepare(candidate, payload=payload, registry=registry)
    # Caller mutation after preparation must have no effect on selected placement or validation.
    del registry.event_types[CAS_WRITE]
    event, loaded = chosen.publication_values()
    assert event.payload_ref == automatic.payload_ref and loaded == payload


@pytest.mark.parametrize("unestablished", [False, True])
def test_store_rejects_cas_fact_with_foreign_ref_or_unestablished_scope(
    diagnostic_service,
    unestablished: bool,
):
    service, _ = diagnostic_service
    store = service._control_store
    log = service._diagnostic_event_log
    job = _enqueue(service, RuntimePrincipal() if unestablished else PRINCIPAL, "job-basis")
    phase = next(row for row in log.list_events(job_id=job.job_id) if row.event.event_type == PHASE)
    phase_payload = log.load_payload(phase)
    assert phase_payload is not None

    new_job_id = "job-false-cas-fact"
    creation = {**store.get_job_created_event_payload(job.job_id), "job_id": new_job_id}
    basis = store.prepare_job_creation(
        job_id=new_job_id,
        initial_state="pending",
        creation_event_payload=creation,
    )
    binding = _ControlJobAdmissionDiagnosticBinding(
        control_job_id=new_job_id,
        control_run_id=job.run_id,
        source_event_job_state="pending",
        source_event_payload_sha256=basis.source_payload_sha256,
        prepared_at=basis.prepared_at,
        bound_job_record_refs=(job.payload_ref, job.capability_manifest_ref),
    )
    declared = job.payload_ref if unestablished else job.capability_manifest_ref
    false_fact = phase.event.model_copy(
        update={
            "event_id": "evt-false-cas-fact",
            "job_id": new_job_id,
            "event_type": CAS_WRITE,
            "state_after": "payload_persisted",
            "artifact_refs": (declared,),
        }
    )
    prepared = log.prepare(
        false_fact,
        payload={
            "control_job_execution_binding": binding.model_dump(mode="json"),
            "execution_scope": phase_payload["execution_scope"],
            "artifact_ref": declared,
            "artifact_kind": "runtime.control_job_payload.workflow_run",
            "projection_authority": "runtime_event_only",
        },
    )
    suffix = "scope_not_established" if unestablished else "binding_mismatch"
    with pytest.raises(
        ControlJobExecutionAdmissionError,
        match=f"control_job_admission_diagnostic_cas_{suffix}",
    ):
        store.create_job(
            job_id=new_job_id,
            kind="workflow_run",
            run_id=job.run_id,
            pipeline_id=None,
            requested_execution_profile="dev",
            effective_execution_profile="dev",
            policy_flags=job.policy_flags,
            capability_manifest_ref=job.capability_manifest_ref,
            payload_ref=job.payload_ref,
            submitted_by=job.submitted_by,
            creation_event_payload=creation,
            creation_basis=basis,
            prepared_admission_diagnostics=(prepared,),
        )
    assert store.get_job(new_job_id) is None
    assert not log.list_events(job_id=new_job_id)
