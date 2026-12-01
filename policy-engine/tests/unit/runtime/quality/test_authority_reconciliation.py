from __future__ import annotations

import errno
import threading
import traceback
from dataclasses import replace
from datetime import UTC, datetime
from functools import wraps
from pathlib import Path
from types import SimpleNamespace

import pytest

from polisyos.common.canonical_profile import CanonicalProfileRefusalError
from polisyos.core.artifacts import (
    ArtifactManifest,
    ArtifactOwnershipError,
    VerificationReport,
    artifact_manifest_profile_sha256,
)
from polisyos.core.artifacts._integrity_ops import verify_loaded_artifact
from polisyos.core.artifacts._manifest_lifecycle import ManifestLifecycle
from polisyos.core.artifacts.ids import ArtifactID
from polisyos.core.artifacts.manifest import (
    ArtifactGovernanceInfo,
    ArtifactRef,
    ArtifactTenantContextInfo,
    CanonInfo,
    InputRef,
    ProducerInfo,
    SchemaInfo,
    WarningRecord,
)
from polisyos.core.artifacts.store import FileSystemCAS, PutOptions
from polisyos.core.canon import CanonSpec, from_canonical_bytes, to_canonical_bytes
from polisyos.core.security.tenant_context import tenant_scope
from polisyos.runtime.http.resilience import (
    GuardedDependencyProxy,
    _BlockingDependencyWaitTimeoutError,
    build_runtime_cas_guard,
    guard_runtime_cas,
)
from polisyos.runtime.http.services.control.artifacts import (
    AUTHORITY_ENVELOPE_ARTIFACT_KIND,
    verify_runtime_authority_artifact_identity,
    write_authority_artifact,
    write_runtime_authority_artifact,
)
from polisyos.runtime.http.services.control_plane_store import ControlPlaneStore
from polisyos.runtime.quality.attestation import deserialize_attestation_record
from polisyos.runtime.quality.authority import (
    EvidenceAuthorityEnvelope,
    GovernanceMetadata,
    authority_envelope_ownership_issues,
)
from polisyos.runtime.quality.authority_reconciliation import (
    AuthorityReconciliationError,
    _capture_bytes_read,
    _safe_sha256_hex,
    reconcile_authority_event,
    reconcile_authority_ref,
    resolve_authority_diagnostic_event_ref,
)
from polisyos.runtime.quality.diagnostic_events import DiagnosticEvent
from polisyos.runtime.quality.event_log import (
    RuntimeDiagnosticEventLog,
    _PreparedDiagnosticEventLookup,
)


def _runtime_context(source_ref: str) -> dict[str, object]:
    return {
        "evidence_id": "evidence-policy-grounding",
        "evidence_class": "authority_bearing",
        "authority_role": "producer_authority",
        "provenance_kind": "runtime_emitted",
        "owner": "team-runtime",
        "reader_contract": "runtime_quality.policy_grounding.reader",
        "reader_contract_version": "1.0",
        "tenant_id": "tenant-1",
        "cell_id": "cell-a",
        "run_id": "run-wave-2",
        "job_id": "job-wave-2",
        "trace_id": "trace-wave-2",
        "span_id": "span-policy-grounding",
        "parent_span_id": "span-parent",
        "requested_execution_profile": "production",
        "effective_execution_profile": "production",
        "phase": "policy_grounding",
        "generated_at": "2026-05-15T09:30:00+00:00",
        "as_of_time": "2026-05-15T09:30:00+00:00",
        "same_input_closure": {
            "closure_id": "closure-wave-2",
            "status": "closed",
            "run_id": "run-wave-2",
            "job_id": "job-wave-2",
            "tenant_id": "tenant-1",
            "cell_id": "cell-a",
            "evidence_input_refs": [source_ref],
            "closure_sha256": "1" * 64,
        },
        "input_refs": [source_ref],
        "effective_mode_ref": "sha256:" + "2" * 64,
        "degradation_ledger_ref": "sha256:" + "3" * 64,
        "validation_status": "pass",
        "blocking_status": "non_blocking",
        "governance": GovernanceMetadata(
            classification="internal",
            authority_boundary="runtime",
            pii="none",
            retention_policy="runtime-quality-90d",
            review_status="runtime_verified",
            override_policy="no_override",
            approval_policy="runtime_owner_required",
        ),
    }


def _opts(source_ref: str) -> PutOptions:
    return PutOptions(
        kind="scientist.policy_grounding_matrix",
        media_type="application/json",
        schema=SchemaInfo(name="polisyos.scientist.PolicyGroundingMatrix", version="1.0"),
        producer=ProducerInfo(
            component="polisyos.runtime.quality.policy_grounding_matrix",
            version="2026.05.15+hds-wave2",
        ),
        governance=ArtifactGovernanceInfo(classification="internal"),
        inputs=[
            InputRef.model_validate({"artifact_id": source_ref, "role": "policy_grounding_input"})
        ],
    )


def _stores(tmp_path) -> tuple[FileSystemCAS, RuntimeDiagnosticEventLog]:
    artifact_store = FileSystemCAS(tmp_path / "cas").for_tenant(
        "tenant-1",
        cell_id="cell-a",
    )
    control_store = ControlPlaneStore(
        backend="sqlite",
        sqlite_path=tmp_path / "control.sqlite3",
    )
    event_log = RuntimeDiagnosticEventLog(
        store=control_store,
        artifact_store=artifact_store,
    )
    return artifact_store, event_log


def test_runtime_authority_writer_appends_durable_event_and_reconciles(tmp_path) -> None:
    artifact_store, event_log = _stores(tmp_path)
    source_ref = artifact_store.put_json(
        {"source": "runtime-input"},
        PutOptions(kind="runtime.input", media_type="application/json"),
    )

    result = write_runtime_authority_artifact(
        artifact_store,
        event_log,
        {"status": "pass", "claims": [{"claim_id": "claim-1"}]},
        _opts(str(source_ref.artifact_id)),
        **_runtime_context(str(source_ref.artifact_id)),
    )

    records = event_log.list_events(run_id="run-wave-2", job_id="job-wave-2")
    assert len(records) == 1
    assert records[0].event.payload_ref == str(result.cas_ref.artifact_id)
    assert str(result.cas_ref.artifact_id).startswith("sha256:")

    report = reconcile_authority_ref(
        artifact_store=artifact_store,
        event_log=event_log,
        cas_ref=str(result.cas_ref.artifact_id),
        expected_tenant_id="tenant-1",
        expected_cell_id="cell-a",
        expected_run_id="run-wave-2",
        expected_job_id="job-wave-2",
    )

    assert report.status == "pass"
    assert report.cas_ref == str(result.cas_ref.artifact_id)
    assert report.durable_event_id == records[0].event.event_id


@pytest.mark.parametrize("committed", [True, False], ids=["lost-ack", "still-writing"])
def test_runtime_authority_writer_recovers_only_committed_exact_payload(
    tmp_path, monkeypatch: pytest.MonkeyPatch, committed: bool
) -> None:
    """Read back a late payload without repeating the original CAS write."""
    monkeypatch.setenv("POLISYOS_RUNTIME_CAS_TIMEOUT_SECONDS", "0.2")
    backing = FileSystemCAS(
        tmp_path / "cas", ownership_enforced=True, ownership_requires_scope=True
    )
    store = guard_runtime_cas(backing)
    database = ControlPlaneStore(backend="sqlite", sqlite_path=tmp_path / "control.sqlite3")
    event_log = RuntimeDiagnosticEventLog(store=database, artifact_store=store)
    release = threading.Event()
    finished = threading.Event()
    original = FileSystemCAS.put_json
    payload = {"status": "pass", "claims": [{"claim_id": "lost-final-write-ack"}]}
    writes = []

    @wraps(original)
    def pause_payload(backend, value, options, *args, **kwargs):
        if value != payload:
            return original(backend, value, options, *args, **kwargs)
        writes.append(value)
        try:
            if committed:
                result = original(backend, value, options, *args, **kwargs)
                assert release.wait(timeout=5.0)
                return result
            assert release.wait(timeout=5.0)
            return original(backend, value, options, *args, **kwargs)
        finally:
            finished.set()

    monkeypatch.setattr(FileSystemCAS, "put_json", pause_payload)
    try:
        with tenant_scope(None, tenant_id="tenant-1", cell_id="cell-a"):
            source = store.put_json(
                {"source": "runtime-input"},
                PutOptions(kind="runtime.input", media_type="application/json"),
            )
            source_id = str(source.artifact_id)
            if committed:
                result = write_runtime_authority_artifact(
                    store, event_log, payload, _opts(source_id), **_runtime_context(source_id)
                )
                assert result.cas_ref.manifest_profile_sha256 is not None
                report = reconcile_authority_ref(
                    artifact_store=store,
                    event_log=event_log,
                    cas_ref=result.cas_ref,
                    expected_tenant_id="tenant-1",
                    expected_cell_id="cell-a",
                    expected_run_id="run-wave-2",
                    expected_job_id="job-wave-2",
                )
                assert report.status == "pass"
                assert len(event_log.list_events(run_id="run-wave-2", job_id="job-wave-2")) == 1
            else:
                with pytest.raises(_BlockingDependencyWaitTimeoutError):
                    write_runtime_authority_artifact(
                        store, event_log, payload, _opts(source_id), **_runtime_context(source_id)
                    )
                assert event_log.list_events(run_id="run-wave-2", job_id="job-wave-2") == []
        assert writes == [payload]
        assert not finished.is_set()
    finally:
        release.set()
        if writes:
            assert finished.wait(timeout=1.0)
        store.close()
        database.close()


def test_runtime_authority_writer_preserves_selected_envelope_profile_and_lineage(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    artifact_store, event_log = _stores(tmp_path)
    source_payload = {"source": "profiled-runtime-input"}
    artifact_store.put_json(
        source_payload,
        PutOptions(
            kind="runtime.input",
            media_type="application/json",
            schema=SchemaInfo(name="runtime.input", version="legacy-default"),
        ),
    )
    source_ref = artifact_store.put_json(
        source_payload,
        PutOptions(
            kind="runtime.input",
            media_type="application/json",
            schema=SchemaInfo(name="runtime.input", version="selected-profile"),
        ),
    )
    assert source_ref.manifest_profile_sha256 is not None
    source_input = InputRef(
        artifact_id=source_ref.artifact_id,
        role="policy_grounding_input",
        manifest_profile_sha256=source_ref.manifest_profile_sha256,
    )
    opts = replace(
        _opts(str(source_ref.artifact_id)),
        inputs=[source_input],
    )
    payload = {"status": "pass", "claims": [{"claim_id": "claim-profiled-envelope"}]}
    context = _runtime_context(str(source_ref.artifact_id))
    original_put_json = artifact_store.put_json
    envelope_puts: list[object] = []
    sibling_refs: list[object] = []
    payload_default_refs: list[object] = []

    def _put_with_sibling_view(
        obj, write_options, canon_spec=None, *, return_selected_profile=False
    ):
        if write_options.kind == opts.kind and not payload_default_refs:
            payload_default_refs.append(
                original_put_json(
                    obj,
                    replace(
                        write_options,
                        schema=SchemaInfo(
                            name=write_options.schema.name,
                            version=f"{write_options.schema.version}.default-sibling",
                        ),
                        authority=None,
                    ),
                    canon_spec,
                )
            )
        if write_options.kind == AUTHORITY_ENVELOPE_ARTIFACT_KIND and not sibling_refs:
            sibling_options = replace(
                write_options,
                schema=SchemaInfo(
                    name=write_options.schema.name,
                    version=f"{write_options.schema.version}.sibling",
                ),
            )
            sibling_refs.append(original_put_json(obj, sibling_options, canon_spec))
        ref = original_put_json(
            obj, write_options, canon_spec, return_selected_profile=return_selected_profile
        )
        if write_options.kind == AUTHORITY_ENVELOPE_ARTIFACT_KIND:
            envelope_puts.append(ref)
        return ref

    monkeypatch.setattr(artifact_store, "put_json", _put_with_sibling_view)

    first = write_runtime_authority_artifact(
        artifact_store,
        event_log,
        payload,
        opts,
        **context,
    )

    assert first.authority_envelope_ref.manifest_profile_sha256 is not None
    assert first.cas_ref.manifest_profile_sha256 is not None
    assert first.diagnostic_event_ref.manifest_profile_sha256 is not None
    for selected_ref in (
        first.cas_ref,
        first.authority_envelope_ref,
        first.diagnostic_event_ref,
    ):
        assert selected_ref.manifest_profile_sha256 == artifact_manifest_profile_sha256(
            artifact_store.get_manifest(selected_ref)
        )
    assert len(payload_default_refs) == 1
    assert payload_default_refs[0].artifact_id == first.cas_ref.artifact_id
    assert payload_default_refs[0].manifest_profile_sha256 is None
    assert artifact_store.get_manifest(payload_default_refs[0]).authority is None
    assert artifact_store.verify(first.cas_ref).ok
    selected_readback = verify_runtime_authority_artifact_identity(
        artifact_store,
        artifact_id=first.cas_ref,
        opts=opts,
        expected_context=first.identity_context,
    )
    assert selected_readback.cas_ref == first.cas_ref
    with pytest.raises(ValueError, match="post-write identity readback missing"):
        verify_runtime_authority_artifact_identity(
            artifact_store,
            artifact_id=payload_default_refs[0],
            opts=opts,
            expected_context=first.identity_context,
        )
    assert len(envelope_puts) == len(sibling_refs) == 1
    assert first.authority_envelope_ref == envelope_puts[0]
    assert sibling_refs[0].artifact_id == first.authority_envelope_ref.artifact_id
    assert sibling_refs[0].manifest_profile_sha256 is None
    envelope_manifest = artifact_store.get_manifest(first.authority_envelope_ref)
    assert envelope_manifest.inputs == [source_input]
    payload_manifest = artifact_store.get_manifest(first.cas_ref)
    assert payload_manifest.inputs == [source_input]
    assert payload_manifest.authority is not None
    assert (
        payload_manifest.authority.authority_envelope_manifest_profile_sha256
        == first.authority_envelope_ref.manifest_profile_sha256
    )
    assert (
        payload_manifest.authority.diagnostic_event_manifest_profile_sha256
        == first.diagnostic_event_ref.manifest_profile_sha256
    )
    authority_envelope = from_canonical_bytes(
        artifact_store.get_bytes(first.authority_envelope_ref)
    )
    assert (
        authority_envelope["runtime_event_manifest_profile_sha256"]
        == first.diagnostic_event_ref.manifest_profile_sha256
    )
    event_manifest = artifact_store.get_manifest(first.diagnostic_event_ref)
    assert event_manifest.inputs == [source_input]
    assert artifact_store.verify(first.diagnostic_event_ref).ok

    assert artifact_store.verify(first.authority_envelope_ref).ok

    selected_report = reconcile_authority_ref(
        artifact_store=artifact_store,
        event_log=event_log,
        cas_ref=first.cas_ref,
        expected_tenant_id="tenant-1",
        expected_cell_id="cell-a",
        expected_run_id="run-wave-2",
        expected_job_id="job-wave-2",
    )
    assert selected_report.status == "pass"
    assert (
        selected_report.durable_event_id
        == event_log.list_events(run_id="run-wave-2", job_id="job-wave-2")[0].event.event_id
    )
    with pytest.raises(AuthorityReconciliationError, match="authority_payload_mismatch"):
        reconcile_authority_ref(
            artifact_store=artifact_store,
            event_log=event_log,
            cas_ref=str(first.cas_ref.artifact_id),
        )
    malformed_refs = (
        first.cas_ref.model_copy(update={"media_type": "text/plain"}),
        first.cas_ref.model_copy(update={"kind": "runtime.unrelated"}),
        first.cas_ref.model_copy(update={"manifest_profile_sha256": "sha256:" + "f" * 64}),
    )
    for malformed_ref in malformed_refs:
        assert not artifact_store.has(malformed_ref)
        with pytest.raises(AuthorityReconciliationError) as malformed_error:
            reconcile_authority_ref(
                artifact_store=artifact_store,
                event_log=event_log,
                cas_ref=malformed_ref,
            )
        assert malformed_error.value.code == "authority_payload_mismatch"
        if "tenant" in str(malformed_error.value).lower():
            pytest.fail("denial details must not reveal owner identity")

    invalid_profile_ref = first.cas_ref.model_copy(
        update={"manifest_profile_sha256": "not-a-manifest-profile"}
    )
    with pytest.raises(AuthorityReconciliationError) as invalid_profile_error:
        reconcile_authority_ref(
            artifact_store=artifact_store,
            event_log=event_log,
            cas_ref=invalid_profile_ref,
        )
    assert invalid_profile_error.value.code == "authority_payload_mismatch"

    missing_ref = ArtifactRef(
        artifact_id=ArtifactID("sha256:" + "9" * 64),
        kind=first.cas_ref.kind,
        media_type=first.cas_ref.media_type,
    )
    # Use the unscoped CAS contract to exercise a true FileNotFoundError. A
    # tenant-scoped denial is deliberately not treated as evidence of absence.
    unscoped_missing_store = FileSystemCAS(tmp_path / "unscoped-missing-cas")
    assert not unscoped_missing_store.has(missing_ref)
    with pytest.raises(AuthorityReconciliationError) as missing_error:
        reconcile_authority_ref(
            artifact_store=unscoped_missing_store,
            event_log=event_log,
            cas_ref=missing_ref,
        )
    assert missing_error.value.code == "authority_cas_missing"

    reused = write_runtime_authority_artifact(
        artifact_store,
        event_log,
        payload,
        opts,
        **context,
    )

    assert reused.authority_envelope_ref == first.authority_envelope_ref
    assert reused.cas_ref == first.cas_ref
    assert reused.diagnostic_event_ref == first.diagnostic_event_ref
    assert len(event_log.list_events(run_id="run-wave-2", job_id="job-wave-2")) == 1


def test_runtime_authority_reconciliation_does_not_treat_unowned_views_as_missing(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    artifact_store, event_log = _stores(tmp_path)
    foreign_store = FileSystemCAS(tmp_path / "cas").for_tenant(
        "tenant-2",
        cell_id="cell-b",
    )
    foreign_ref = foreign_store.put_json(
        {"foreign": "owner-view"},
        PutOptions(kind="runtime.foreign_control", media_type="application/json"),
        return_selected_profile=True,
    )
    if foreign_ref.manifest_profile_sha256 is None:
        pytest.fail("the foreign control requires its selected manifest profile")
    if artifact_store.has(foreign_ref.artifact_id):
        pytest.fail("the current tenant must not own the foreign artifact view")

    def _forbid_presence_probe(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("authority reconciliation must resolve a typed manifest view")

    monkeypatch.setattr(artifact_store, "has", _forbid_presence_probe)
    for selector in (foreign_ref.artifact_id, foreign_ref):
        with pytest.raises(AuthorityReconciliationError) as denied:
            reconcile_authority_ref(
                artifact_store=artifact_store,
                event_log=event_log,
                cas_ref=selector,
            )
        if denied.value.code != "authority_payload_mismatch":
            pytest.fail(f"denied view received the wrong classification: {denied.value.code}")
        if "tenant-2" in str(denied.value):
            pytest.fail("denial details must not reveal the foreign owner")

    event = SimpleNamespace(
        event_id="evt-foreign-owner-view",
        payload_ref=str(foreign_ref.artifact_id),
        tenant_id="tenant-1",
        cell_id="cell-a",
        run_id="run-wave-2",
        job_id="job-wave-2",
    )
    record = SimpleNamespace(event=event)

    class _SingleEventLog:
        def list_events(
            self,
            *,
            event_id: str | None = None,
            limit: int = 500,
        ) -> list[SimpleNamespace]:
            if event_id == event.event_id and limit == 2:
                return [record]
            return []

    with pytest.raises(AuthorityReconciliationError) as denied_event:
        reconcile_authority_event(
            artifact_store=artifact_store,
            event_log=_SingleEventLog(),
            event_id=event.event_id,
        )
    if denied_event.value.code != "authority_payload_mismatch":
        pytest.fail(
            f"denied event payload received the wrong classification: {denied_event.value.code}"
        )
    if "tenant-2" in str(denied_event.value):
        pytest.fail("denial details must not reveal the foreign owner")


def test_external_store_read_failures_remain_typed_refusals(tmp_path):
    artifact_store, event_log = _stores(tmp_path)
    source_ref = artifact_store.put_json(
        {"source": "external-read-error-classification-input"},
        PutOptions(kind="runtime.input", media_type="application/json"),
    )
    result = write_runtime_authority_artifact(
        artifact_store,
        event_log,
        {"status": "pass", "claims": [{"claim_id": "external-read-error-control"}]},
        _opts(str(source_ref.artifact_id)),
        **_runtime_context(str(source_ref.artifact_id)),
    )
    payload_manifest = artifact_store.get_manifest(result.cas_ref)
    selected_payload_ref = ArtifactRef(
        artifact_id=payload_manifest.artifact_id,
        kind=payload_manifest.kind,
        media_type=payload_manifest.media_type,
        manifest_profile_sha256=artifact_manifest_profile_sha256(payload_manifest),
    )
    cas_id = str(payload_manifest.artifact_id)
    event_id = str(result.diagnostic_event_ref.artifact_id)
    durable_event_id = event_log.list_events(run_id="run-wave-2", job_id="job-wave-2")[
        0
    ].event.event_id
    owner_marker = "TENANT-OWNER-DETAIL-MUST-NOT-LEAK"

    class _ReadFaultStore:
        def __init__(self, faults):
            self._faults = {key: list(queue) for key, queue in faults.items()}

        def __getattr__(self, name):
            return getattr(artifact_store, name)

        @staticmethod
        def _selector_id(selector):
            return str(getattr(selector, "artifact_id", selector))

        def _raise_if_injected(self, operation, selector):
            queue = self._faults.get((operation, self._selector_id(selector)))
            if queue:
                factory = queue.pop(0)
                if factory is not None:
                    raise factory()

        def get_manifest(self, selector):
            self._raise_if_injected("get_manifest", selector)
            return artifact_store.get_manifest(selector)

        def get_manifest_by_profile(self, artifact_id, profile_sha256):
            self._raise_if_injected("get_manifest_by_profile", artifact_id)
            return artifact_store.get_manifest_by_profile(artifact_id, profile_sha256)

        def get_bytes(self, selector):
            self._raise_if_injected("get_bytes", selector)
            return artifact_store.get_bytes(selector)

        def verify(self, selector):
            self._raise_if_injected("verify", selector)
            return artifact_store.verify(selector)

    def assert_typed_refusal(store, call, expected_kind):
        with pytest.raises(AuthorityReconciliationError) as error:
            call(store)
        assert error.value.code == "authority_payload_mismatch"
        assert error.value.__context__ is None
        assert owner_marker not in str(error.value)
        assert owner_marker not in repr(error.value.details)
        assert owner_marker not in "".join(traceback.format_exception(error.value))
        assert error.value.details["error_kind"] == expected_kind

    cases = (
        (
            {("get_manifest", cas_id): "fault"},
            lambda store: reconcile_authority_ref(
                artifact_store=store, event_log=event_log, cas_ref=cas_id
            ),
        ),
        (
            {("get_manifest_by_profile", cas_id): "fault"},
            lambda store: reconcile_authority_ref(
                artifact_store=store, event_log=event_log, cas_ref=selected_payload_ref
            ),
        ),
        (
            {
                ("get_manifest_by_profile", cas_id): "missing",
                ("get_bytes", cas_id): "fault",
            },
            lambda store: reconcile_authority_ref(
                artifact_store=store,
                event_log=event_log,
                cas_ref=result.cas_ref.model_copy(
                    update={"manifest_profile_sha256": "sha256:" + "f" * 64}
                ),
            ),
        ),
        (
            {("get_manifest", cas_id): "fault"},
            lambda store: reconcile_authority_event(
                artifact_store=store, event_log=event_log, event_id=durable_event_id
            ),
        ),
        (
            {("get_manifest_by_profile", event_id): "fault"},
            lambda store: reconcile_authority_ref(
                artifact_store=store, event_log=event_log, cas_ref=cas_id
            ),
        ),
        (
            {("verify", event_id): "fault"},
            lambda store: reconcile_authority_ref(
                artifact_store=store, event_log=event_log, cas_ref=cas_id
            ),
        ),
        (
            {("get_bytes", event_id): "after_profile_binding"},
            lambda store: reconcile_authority_ref(
                artifact_store=store, event_log=event_log, cas_ref=cas_id
            ),
        ),
    )
    failure_kinds = (
        (lambda marker: lambda: KeyError(marker), "unresolved_lookup"),
        (lambda marker: lambda: OSError(errno.EIO, marker), "read_error"),
        (lambda marker: lambda: RuntimeError(marker), "read_error"),
    )
    for case, call in cases:
        for failure_factory, error_kind in failure_kinds:
            faults = {}
            for key, mode in case.items():
                if mode == "missing":
                    faults[key] = [lambda: FileNotFoundError("selected sidecar absent")]
                elif mode == "after_profile_binding":
                    faults[key] = [None, failure_factory(owner_marker)]
                else:
                    faults[key] = [failure_factory(owner_marker)]
            assert_typed_refusal(_ReadFaultStore(faults), call, error_kind)

    payload_authority = artifact_store.get_manifest(result.cas_ref).authority
    assert payload_authority is not None
    profileless_authority = payload_authority.model_copy(
        update={"diagnostic_event_manifest_profile_sha256": None}
    )
    for failure_factory in (
        lambda marker: lambda: KeyError(marker),
        lambda marker: lambda: OSError(errno.EIO, marker),
        lambda marker: lambda: RuntimeError(marker),
    ):
        with pytest.raises(
            ValueError, match="authority_diagnostic_event_manifest_resolution_failed"
        ) as error:
            resolve_authority_diagnostic_event_ref(
                _ReadFaultStore({("get_manifest", event_id): [failure_factory(owner_marker)]}),
                profileless_authority,
            )
        assert owner_marker not in str(error.value)
        assert owner_marker not in "".join(traceback.format_exception(error.value))


def test_real_filesystem_eio_is_a_typed_authority_refusal(tmp_path, monkeypatch):
    artifact_store, event_log = _stores(tmp_path)
    source_ref = artifact_store.put_json(
        {"source": "filesystem-eio-input"},
        PutOptions(kind="runtime.input", media_type="application/json"),
    )
    result = write_runtime_authority_artifact(
        artifact_store,
        event_log,
        {"status": "pass", "claims": [{"claim_id": "filesystem-eio-control"}]},
        _opts(str(source_ref.artifact_id)),
        **_runtime_context(str(source_ref.artifact_id)),
    )
    manifest_path = artifact_store._manifest_path_for_ref(result.cas_ref.artifact_id, None)
    original_read_text = Path.read_text
    owner_marker = "TENANT-OWNER-DETAIL-MUST-NOT-LEAK"
    calls = 0

    def fail_selected_manifest(path, *args, **kwargs):
        nonlocal calls
        if path == manifest_path:
            calls += 1
            raise OSError(errno.EIO, owner_marker)
        return original_read_text(path, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", fail_selected_manifest)
    with pytest.raises(OSError, match=owner_marker):
        artifact_store.get_manifest(result.cas_ref.artifact_id)
    with pytest.raises(AuthorityReconciliationError) as refusal:
        reconcile_authority_ref(
            artifact_store=artifact_store,
            event_log=event_log,
            cas_ref=str(result.cas_ref.artifact_id),
        )
    assert calls >= 2
    assert refusal.value.code == "authority_payload_mismatch"
    assert refusal.value.__context__ is None
    assert refusal.value.details == {
        "artifact_id": str(result.cas_ref.artifact_id),
        "error_kind": "read_error",
    }
    assert owner_marker not in str(refusal.value)
    assert owner_marker not in repr(refusal.value.details)
    assert owner_marker not in "".join(traceback.format_exception(refusal.value))


def test_malformed_linked_event_bytes_fail_closed_without_error_text(tmp_path):
    artifact_store, event_log = _stores(tmp_path)
    source_ref = artifact_store.put_json(
        {"source": "malformed-linked-event-bytes-input"},
        PutOptions(kind="runtime.input", media_type="application/json"),
    )
    result = write_runtime_authority_artifact(
        artifact_store,
        event_log,
        {"status": "pass", "claims": [{"claim_id": "malformed-linked-event-bytes"}]},
        _opts(str(source_ref.artifact_id)),
        **_runtime_context(str(source_ref.artifact_id)),
    )
    event_id = str(result.diagnostic_event_ref.artifact_id)
    owner_marker = "TENANT-OWNER-DETAIL-MUST-NOT-LEAK"

    class _MalformedEventBytesStore:
        def __init__(self):
            self.byte_reads = 0

        def __getattr__(self, name):
            return getattr(artifact_store, name)

        def get_bytes(self, selector):
            selector_id = str(getattr(selector, "artifact_id", selector))
            if selector_id == event_id:
                self.byte_reads += 1
                if self.byte_reads >= 1:
                    return b"\xff" + owner_marker.encode()
            return artifact_store.get_bytes(selector)

    store = _MalformedEventBytesStore()
    with pytest.raises(AuthorityReconciliationError) as refusal:
        reconcile_authority_ref(
            artifact_store=store,
            event_log=event_log,
            cas_ref=result.cas_ref,
        )
    assert store.byte_reads >= 1
    assert refusal.value.code == "authority_payload_mismatch"
    assert refusal.value.details["error_kind"] == "value_error"
    assert refusal.value.__context__ is None
    assert owner_marker not in str(refusal.value)
    assert owner_marker not in repr(refusal.value.details)
    assert owner_marker not in "".join(traceback.format_exception(refusal.value))


def test_event_log_read_errors_are_typed_and_base_exception_signals_escape(tmp_path):
    artifact_store, event_log = _stores(tmp_path)
    source_ref = artifact_store.put_json(
        {"source": "event-log-error-input"},
        PutOptions(kind="runtime.input", media_type="application/json"),
    )
    result = write_runtime_authority_artifact(
        artifact_store,
        event_log,
        {"status": "pass", "claims": [{"claim_id": "event-log-error-control"}]},
        _opts(str(source_ref.artifact_id)),
        **_runtime_context(str(source_ref.artifact_id)),
    )
    owner_marker = "TENANT-OWNER-DETAIL-MUST-NOT-LEAK"
    durable_event_id = event_log.list_events(run_id="run-wave-2", job_id="job-wave-2")[
        0
    ].event.event_id

    class _ReadFaultEventLog:
        def list_events(self, **kwargs):
            raise OSError(errno.EIO, owner_marker)

    calls = (
        lambda log: reconcile_authority_ref(
            artifact_store=artifact_store, event_log=log, cas_ref=result.cas_ref
        ),
        lambda log: reconcile_authority_event(
            artifact_store=artifact_store, event_log=log, event_id=durable_event_id
        ),
    )
    for call in calls:
        with pytest.raises(AuthorityReconciliationError) as refusal:
            call(_ReadFaultEventLog())
        assert refusal.value.code == "authority_payload_mismatch"
        assert refusal.value.details["error_kind"] == "read_error"
        assert owner_marker not in str(refusal.value)
        assert owner_marker not in repr(refusal.value.details)
        assert owner_marker not in "".join(traceback.format_exception(refusal.value))

    class _InterruptingStore:
        def __getattr__(self, name):
            return getattr(artifact_store, name)

        def get_manifest(self, selector):
            raise KeyboardInterrupt(owner_marker)

    with pytest.raises(KeyboardInterrupt, match=owner_marker):
        reconcile_authority_ref(
            artifact_store=_InterruptingStore(),
            event_log=event_log,
            cas_ref=str(result.cas_ref.artifact_id),
        )


def test_runtime_authority_reader_rejects_same_schema_foreign_tenant_envelope_view(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    artifact_store = FileSystemCAS(tmp_path / "cas")
    control_store = ControlPlaneStore(
        backend="sqlite",
        sqlite_path=tmp_path / "control.sqlite3",
    )
    event_log = RuntimeDiagnosticEventLog(
        store=control_store,
        artifact_store=artifact_store,
    )
    source_ref = artifact_store.put_json(
        {"source": "foreign-manifest-profile-input"},
        PutOptions(kind="runtime.input", media_type="application/json"),
    )
    opts = _opts(str(source_ref.artifact_id))
    context = _runtime_context(str(source_ref.artifact_id))
    original_put_json = artifact_store.put_json
    foreign_refs = []

    def _put_with_foreign_tenant_view(
        obj, write_options, canon_spec=None, *, return_selected_profile=False
    ):
        if write_options.kind == AUTHORITY_ENVELOPE_ARTIFACT_KIND and not foreign_refs:
            foreign_options = replace(
                write_options,
                tenant_context=ArtifactTenantContextInfo(
                    tenant_id="tenant-foreign",
                    cell_id="cell-foreign",
                ),
            )
            foreign_refs.append(original_put_json(obj, foreign_options, canon_spec))
        return original_put_json(
            obj, write_options, canon_spec, return_selected_profile=return_selected_profile
        )

    monkeypatch.setattr(artifact_store, "put_json", _put_with_foreign_tenant_view)
    result = write_runtime_authority_artifact(
        artifact_store,
        event_log,
        {"status": "pass", "claims": [{"claim_id": "claim-foreign-view-control"}]},
        opts,
        **context,
    )

    assert len(foreign_refs) == 1
    foreign_default_ref = foreign_refs[0]
    assert foreign_default_ref.artifact_id == result.authority_envelope_ref.artifact_id
    foreign_default_manifest = artifact_store.get_manifest(foreign_default_ref)
    foreign_profile = artifact_manifest_profile_sha256(foreign_default_manifest)
    foreign_manifest = artifact_store.get_manifest_by_profile(
        foreign_default_ref.artifact_id,
        foreign_profile,
    )
    assert foreign_manifest == foreign_default_manifest
    foreign_ref = ArtifactRef(
        artifact_id=foreign_default_ref.artifact_id,
        kind=foreign_manifest.kind,
        media_type=foreign_manifest.media_type,
        manifest_profile_sha256=foreign_profile,
    )
    assert artifact_store.get_bytes(foreign_ref) == artifact_store.get_bytes(
        result.authority_envelope_ref
    )
    selected_manifest = artifact_store.get_manifest(result.authority_envelope_ref)
    assert foreign_profile != artifact_manifest_profile_sha256(selected_manifest)
    assert selected_manifest.kind == foreign_manifest.kind == AUTHORITY_ENVELOPE_ARTIFACT_KIND
    assert selected_manifest.media_type == foreign_manifest.media_type == "application/json"
    assert selected_manifest.artifact_schema is not None
    assert foreign_manifest.artifact_schema == selected_manifest.artifact_schema
    assert foreign_manifest.tenant_context == ArtifactTenantContextInfo(
        tenant_id="tenant-foreign",
        cell_id="cell-foreign",
    )
    assert selected_manifest.tenant_context == ArtifactTenantContextInfo(
        tenant_id="tenant-1",
        cell_id="cell-a",
    )

    original_get_manifest = artifact_store.get_manifest
    payload_manifest = original_get_manifest(result.cas_ref)
    assert payload_manifest.authority is not None
    linked_authority = payload_manifest.authority.model_copy(
        update={"authority_envelope_manifest_profile_sha256": foreign_profile}
    )
    linked_payload_manifest = payload_manifest.model_copy(update={"authority": linked_authority})

    class _LinkedForeignManifestStore:
        def __getattr__(self, name):
            return getattr(artifact_store, name)

        def get_manifest(self, selector):
            selector_id = str(getattr(selector, "artifact_id", selector))
            if selector_id == str(result.cas_ref.artifact_id):
                return linked_payload_manifest
            return original_get_manifest(selector)

    with pytest.raises(CanonicalProfileRefusalError) as graft:
        verify_runtime_authority_artifact_identity(
            _LinkedForeignManifestStore(),
            artifact_id=result.cas_ref.artifact_id,
            opts=opts,
            expected_context=result.identity_context,
        )
    assert graft.value.code == "canon_profile_selected_manifest_changed"
    registered_graft = artifact_store.put_bytes(
        artifact_store.get_bytes(result.cas_ref),
        replace(
            opts,
            canon=payload_manifest.canon,
            tenant_context=payload_manifest.tenant_context,
            same_input_closure=payload_manifest.same_input_closure,
            authority=linked_authority,
        ),
        return_selected_profile=True,
    )
    assert registered_graft.artifact_id == result.cas_ref.artifact_id
    assert registered_graft.manifest_profile_sha256 != result.cas_ref.manifest_profile_sha256
    assert artifact_store.verify(registered_graft).ok
    with pytest.raises(ValueError, match="existing authority identity mismatch") as foreign:
        verify_runtime_authority_artifact_identity(
            artifact_store,
            artifact_id=registered_graft,
            opts=opts,
            expected_context=result.identity_context,
        )
    assert str(foreign.value.__cause__) == "existing authority envelope manifest identity mismatch"
    assert (
        verify_runtime_authority_artifact_identity(
            artifact_store,
            artifact_id=result.cas_ref,
            opts=opts,
            expected_context=result.identity_context,
        ).cas_ref
        == result.cas_ref
    )


def test_runtime_authority_writer_binds_effective_canon_to_fresh_reader(tmp_path) -> None:
    artifact_store, event_log = _stores(tmp_path)
    source_ref = artifact_store.put_json(
        {"source": "effective-canon-input"},
        PutOptions(kind="runtime.input", media_type="application/json"),
    )
    opts = _opts(str(source_ref.artifact_id))
    context = _runtime_context(str(source_ref.artifact_id))
    selected_spec = CanonSpec(forbid_floats=False)
    selected_canon = CanonInfo.from_spec(selected_spec)

    with pytest.raises(TypeError, match="authority canon_spec must be a CanonSpec"):
        write_runtime_authority_artifact(
            artifact_store,
            event_log,
            {"status": "malformed-canon-spec"},
            opts,
            **context,
            canon_spec={"forbid_floats": False},
        )

    with pytest.raises(ValueError, match="forbid_floats"):
        write_runtime_authority_artifact(
            artifact_store,
            event_log,
            {"status": "malformed-canon-metadata"},
            replace(opts, canon={"forbid_floats": "not-a-boolean"}),
            **context,
            canon_spec=selected_spec,
        )

    profile_spec = CanonSpec(forbid_floats=False, max_depth=256)
    profile_canon = CanonInfo.from_spec(profile_spec)
    before_mismatch = artifact_store.inventory_snapshot()
    assert before_mismatch.verdict == "pass"
    events_before_mismatch = event_log.list_events(run_id="run-wave-2", job_id="job-wave-2")
    with pytest.raises(ValueError, match="canonicalization spec"):
        write_runtime_authority_artifact(
            artifact_store,
            event_log,
            {"status": "mismatched-canon"},
            replace(opts, canon=profile_canon.model_dump(mode="python")),
            **context,
            canon_spec=selected_spec,
        )
    after_mismatch = artifact_store.inventory_snapshot()
    assert after_mismatch.verdict == "pass"
    assert after_mismatch == before_mismatch
    assert (
        event_log.list_events(run_id="run-wave-2", job_id="job-wave-2")
        == events_before_mismatch
        == []
    )

    selected_opts = replace(opts, canon=selected_canon.model_dump(mode="python"))
    payload = {"status": "pass", "claims": [{"claim_id": "custom-canon"}]}
    result = write_runtime_authority_artifact(
        artifact_store,
        event_log,
        payload,
        selected_opts,
        **context,
        canon_spec=selected_spec,
    )
    assert result.identity_context.manifest_canon == selected_canon
    assert artifact_store.get_manifest(result.cas_ref).canon == selected_canon
    assert artifact_store.get_manifest(result.authority_envelope_ref).canon == selected_canon
    assert artifact_store.get_manifest(result.diagnostic_event_ref).canon == selected_canon
    reread = verify_runtime_authority_artifact_identity(
        artifact_store,
        artifact_id=result.cas_ref,
        opts=selected_opts,
        expected_context=result.identity_context,
    )
    assert reread.cas_ref == result.cas_ref

    mismatched_reader_opts = replace(opts, canon=profile_canon)
    with pytest.raises(ValueError, match="canonicalization identity mismatch"):
        verify_runtime_authority_artifact_identity(
            artifact_store,
            artifact_id=result.cas_ref,
            opts=mismatched_reader_opts,
            expected_context=result.identity_context,
        )

    alternate_profile_opts = replace(opts, canon=profile_canon.model_dump(mode="python"))
    alternate_profile_result = write_runtime_authority_artifact(
        artifact_store,
        event_log,
        payload,
        alternate_profile_opts,
        **context,
        canon_spec=profile_spec,
    )
    assert alternate_profile_result.cas_ref.artifact_id == result.cas_ref.artifact_id
    assert alternate_profile_result.cas_ref.manifest_profile_sha256 != (
        result.cas_ref.manifest_profile_sha256
    )
    assert alternate_profile_result.identity_context.manifest_canon == profile_canon
    assert artifact_store.get_manifest(alternate_profile_result.cas_ref).canon == profile_canon
    assert (
        artifact_store.get_manifest(alternate_profile_result.authority_envelope_ref).canon
        == profile_canon
    )
    assert (
        artifact_store.get_manifest(alternate_profile_result.diagnostic_event_ref).canon
        == profile_canon
    )
    assert (
        verify_runtime_authority_artifact_identity(
            artifact_store,
            artifact_id=alternate_profile_result.cas_ref,
            opts=alternate_profile_opts,
            expected_context=alternate_profile_result.identity_context,
        ).cas_ref
        == alternate_profile_result.cas_ref
    )

    persisted_envelope = from_canonical_bytes(
        artifact_store.get_bytes(result.authority_envelope_ref)
    )
    legacy_envelope_payload = dict(persisted_envelope)
    legacy_envelope_payload.pop("runtime_event_manifest_profile_sha256", None)
    legacy_envelope = EvidenceAuthorityEnvelope.model_validate(legacy_envelope_payload)
    assert "runtime_event_manifest_profile_sha256" not in legacy_envelope.model_dump(mode="json")
    assert to_canonical_bytes(legacy_envelope.model_dump(mode="json")) == to_canonical_bytes(
        legacy_envelope_payload
    )


def test_runtime_authority_reader_rejects_default_canon_envelope_view(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    artifact_store, event_log = _stores(tmp_path)
    source_ref = artifact_store.put_json(
        {"source": "forged-canon-profile-input"},
        PutOptions(kind="runtime.input", media_type="application/json"),
    )
    opts = _opts(str(source_ref.artifact_id))
    context = _runtime_context(str(source_ref.artifact_id))
    selected_spec = CanonSpec(forbid_floats=False)
    original_put_json = artifact_store.put_json
    default_refs: list[ArtifactRef] = []

    def _put_with_default_canon_view(
        obj, write_options, canon_spec=None, *, return_selected_profile=False
    ):
        if write_options.kind == AUTHORITY_ENVELOPE_ARTIFACT_KIND and not default_refs:
            default_spec = CanonSpec()
            default_options = replace(
                write_options,
                canon=CanonInfo.from_spec(default_spec),
            )
            default_refs.append(original_put_json(obj, default_options, default_spec))
        return original_put_json(
            obj, write_options, canon_spec, return_selected_profile=return_selected_profile
        )

    monkeypatch.setattr(artifact_store, "put_json", _put_with_default_canon_view)
    result = write_runtime_authority_artifact(
        artifact_store,
        event_log,
        {"status": "pass", "claims": [{"claim_id": "canon-profile-control"}]},
        opts,
        **context,
        canon_spec=selected_spec,
    )
    assert len(default_refs) == 1

    default_manifest = artifact_store.get_manifest(default_refs[0])
    default_profile = artifact_manifest_profile_sha256(default_manifest)
    forged_manifest = artifact_store.get_manifest_by_profile(
        default_refs[0].artifact_id,
        default_profile,
    )
    forged_ref = ArtifactRef(
        artifact_id=default_refs[0].artifact_id,
        kind=forged_manifest.kind,
        media_type=forged_manifest.media_type,
        manifest_profile_sha256=default_profile,
    )
    selected_manifest = artifact_store.get_manifest(result.authority_envelope_ref)
    assert artifact_store.verify(forged_ref).ok
    assert artifact_store.get_bytes(forged_ref) == artifact_store.get_bytes(
        result.authority_envelope_ref
    )
    assert forged_manifest.canon == CanonInfo.from_spec(CanonSpec())
    assert selected_manifest.canon == CanonInfo.from_spec(selected_spec)
    assert forged_manifest.kind == selected_manifest.kind == AUTHORITY_ENVELOPE_ARTIFACT_KIND
    assert forged_manifest.media_type == selected_manifest.media_type == "application/json"
    assert forged_manifest.artifact_schema == selected_manifest.artifact_schema
    assert forged_manifest.tenant_context == selected_manifest.tenant_context
    assert default_profile != artifact_manifest_profile_sha256(selected_manifest)

    original_get_manifest = artifact_store.get_manifest
    payload_manifest = original_get_manifest(result.cas_ref)
    assert payload_manifest.authority is not None
    forged_authority = payload_manifest.authority.model_copy(
        update={"authority_envelope_manifest_profile_sha256": default_profile}
    )
    linked_payload_manifest = payload_manifest.model_copy(update={"authority": forged_authority})

    class _LinkedDefaultCanonManifestStore:
        def __getattr__(self, name):
            return getattr(artifact_store, name)

        def get_manifest(self, selector):
            selector_id = str(getattr(selector, "artifact_id", selector))
            if selector_id == str(result.cas_ref.artifact_id):
                return linked_payload_manifest
            return original_get_manifest(selector)

    with pytest.raises(CanonicalProfileRefusalError) as graft:
        verify_runtime_authority_artifact_identity(
            _LinkedDefaultCanonManifestStore(),
            artifact_id=result.cas_ref.artifact_id,
            opts=opts,
            expected_context=result.identity_context,
        )
    assert graft.value.code == "canon_profile_selected_manifest_changed"
    registered_graft = artifact_store.put_bytes(
        artifact_store.get_bytes(result.cas_ref),
        replace(
            opts,
            canon=payload_manifest.canon,
            tenant_context=payload_manifest.tenant_context,
            same_input_closure=payload_manifest.same_input_closure,
            authority=forged_authority,
        ),
        return_selected_profile=True,
    )
    assert registered_graft.artifact_id == result.cas_ref.artifact_id
    assert registered_graft.manifest_profile_sha256 != result.cas_ref.manifest_profile_sha256
    assert artifact_store.verify(registered_graft).ok
    with pytest.raises(ValueError, match="existing authority identity mismatch") as wrong_canon:
        verify_runtime_authority_artifact_identity(
            artifact_store,
            artifact_id=registered_graft,
            opts=opts,
            expected_context=result.identity_context,
        )
    assert (
        str(wrong_canon.value.__cause__) == "existing authority envelope manifest identity mismatch"
    )
    assert (
        verify_runtime_authority_artifact_identity(
            artifact_store,
            artifact_id=result.cas_ref,
            opts=opts,
            expected_context=result.identity_context,
        ).cas_ref
        == result.cas_ref
    )


def test_runtime_authority_writer_links_cas_writer_attestation(tmp_path) -> None:
    artifact_store, event_log = _stores(tmp_path)
    source_ref = artifact_store.put_json(
        {"source": "runtime-input"},
        PutOptions(kind="runtime.input", media_type="application/json"),
    )

    result = write_runtime_authority_artifact(
        artifact_store,
        event_log,
        {"status": "pass", "claims": [{"claim_id": "claim-1"}]},
        _opts(str(source_ref.artifact_id)),
        **_runtime_context(str(source_ref.artifact_id)),
    )

    envelope = from_canonical_bytes(
        artifact_store.get_bytes(result.authority_envelope_ref.artifact_id)
    )
    attestation_ref = envelope["attestation_ref"]
    attestation = deserialize_attestation_record(
        from_canonical_bytes(artifact_store.get_bytes(attestation_ref))
    )

    assert attestation.trust_boundary_id == "cas_writer"
    assert attestation.producer_identity.owner == "not_established"
    assert attestation.environment_identity.tenant_id == "tenant-1"
    assert attestation.consumer_verification == "not_verified"
    assert attestation.tamper_check_status == "not_checked"
    assert attestation.signature_ref is None
    assert attestation.isolation_status == "unknown"


def test_runtime_authority_writer_rejects_existing_cas_without_durable_event(
    tmp_path,
) -> None:
    artifact_store, event_log = _stores(tmp_path)
    source_ref = artifact_store.put_json(
        {"source": "runtime-input"},
        PutOptions(kind="runtime.input", media_type="application/json"),
    )
    payload = {"status": "pass", "claims": [{"claim_id": "claim-1"}]}
    context = _runtime_context(str(source_ref.artifact_id))
    write_authority_artifact(
        artifact_store,
        payload,
        _opts(str(source_ref.artifact_id)),
        **context,
    )

    with pytest.raises(AuthorityReconciliationError) as error:
        write_runtime_authority_artifact(
            artifact_store,
            event_log,
            payload,
            _opts(str(source_ref.artifact_id)),
            **context,
        )

    assert error.value.code == "authority_orphan_cas"
    assert event_log.list_events(run_id="run-wave-2", job_id="job-wave-2") == []


def test_prepared_diagnostic_replay_requires_exact_linked_event_without_publishing(tmp_path):
    store, event_log = _stores(tmp_path)
    source = store.put_json(
        {"source": "partial-held-result"},
        PutOptions(kind="runtime.input", media_type="application/json"),
    )
    source_id = str(source.artifact_id)
    staged = write_authority_artifact(
        store, {"status": "blocked"}, _opts(source_id), **_runtime_context(source_id)
    )
    event = DiagnosticEvent.model_validate(
        from_canonical_bytes(store.get_bytes(staged.diagnostic_event_ref))
    )
    lookup = _PreparedDiagnosticEventLookup(event_log, event_log.prepare(event), staged.cas_ref)
    assert (
        reconcile_authority_ref(
            artifact_store=store, event_log=lookup, cas_ref=staged.cas_ref
        ).status
        == "pass"
    )
    assert event_log.list_events(event_id=event.event_id) == []
    with pytest.raises(AuthorityReconciliationError) as error:
        reconcile_authority_ref(artifact_store=store, event_log=event_log, cas_ref=staged.cas_ref)
    assert error.value.code == "authority_orphan_cas"
    wrong_event = event.model_copy(update={"state_after": "other"})
    wrong = _PreparedDiagnosticEventLookup(
        event_log, event_log.prepare(wrong_event), staged.cas_ref
    )
    with pytest.raises(AuthorityReconciliationError) as error:
        reconcile_authority_ref(artifact_store=store, event_log=wrong, cas_ref=staged.cas_ref)
    assert error.value.code == "authority_payload_mismatch"
    with pytest.raises(ValueError, match="prepared_candidate_diagnostic_selector_refused"):
        lookup.list_events(event_id=event.event_id, job_id="another-job")

    event_log.append(event)
    with pytest.raises(ValueError, match="prepared_candidate_diagnostic_selector_refused"):
        lookup.list_events(event_id=event.event_id)
    assert (
        reconcile_authority_ref(
            artifact_store=store, event_log=event_log, cas_ref=staged.cas_ref
        ).status
        == "pass"
    )


def test_runtime_authority_writer_refuses_distinct_matching_authority_profiles(tmp_path):
    artifact_store, event_log = _stores(tmp_path)
    source_ref = artifact_store.put_json(
        {"source": "distinct-authority-profile-input"},
        PutOptions(kind="runtime.input", media_type="application/json"),
    )
    payload = {"status": "pass", "claims": [{"claim_id": "distinct-profile"}]}
    opts = _opts(str(source_ref.artifact_id))
    context = _runtime_context(str(source_ref.artifact_id))
    first = write_runtime_authority_artifact(
        artifact_store,
        event_log,
        payload,
        opts,
        **context,
    )
    first_manifest = artifact_store.get_manifest(first.cas_ref)
    assert first_manifest.authority is not None
    alternate_ref = artifact_store.put_bytes(
        artifact_store.get_bytes(first.cas_ref),
        PutOptions(
            kind=first_manifest.kind,
            media_type=first_manifest.media_type,
            schema=first_manifest.artifact_schema,
            producer=first_manifest.producer,
            env=first_manifest.env,
            inputs=first_manifest.inputs,
            canon=first_manifest.canon,
            governance=first_manifest.governance,
            tenant_context=first_manifest.tenant_context,
            same_input_closure=first_manifest.same_input_closure,
            authority=first_manifest.authority,
            warnings=[*first_manifest.warnings, WarningRecord(code="alternate", msg="profile")],
        ),
    )
    assert alternate_ref.artifact_id == first.cas_ref.artifact_id
    assert alternate_ref.manifest_profile_sha256 is not None
    assert alternate_ref.manifest_profile_sha256 != first.cas_ref.manifest_profile_sha256
    alternate_manifest = artifact_store.get_manifest(alternate_ref)
    assert alternate_manifest.authority == first_manifest.authority
    assert alternate_manifest.warnings != first_manifest.warnings

    before_retry = artifact_store.inventory_snapshot(artifact_id=first.cas_ref.artifact_id)
    assert before_retry.verdict == "pass"
    matching_authority_profiles = {
        artifact_manifest_profile_sha256(entry.manifest)
        for entry in before_retry.entries
        if entry.manifest.authority is not None
    }
    assert len(matching_authority_profiles) == 2
    events_before_retry = event_log.list_events(run_id="run-wave-2", job_id="job-wave-2")
    with pytest.raises(ValueError, match="authority_profile_inventory_multiple_matches"):
        write_runtime_authority_artifact(
            artifact_store,
            event_log,
            payload,
            opts,
            **context,
        )
    after_retry = artifact_store.inventory_snapshot(artifact_id=first.cas_ref.artifact_id)
    assert after_retry.verdict == "pass"
    assert after_retry == before_retry
    assert event_log.list_events(run_id="run-wave-2", job_id="job-wave-2") == events_before_retry


def test_runtime_authority_writer_reuses_existing_cas_only_after_reconciliation(
    tmp_path,
) -> None:
    artifact_store, event_log = _stores(tmp_path)
    source_ref = artifact_store.put_json(
        {"source": "runtime-input"},
        PutOptions(kind="runtime.input", media_type="application/json"),
    )
    payload = {"status": "pass", "claims": [{"claim_id": "claim-1"}]}
    context = _runtime_context(str(source_ref.artifact_id))
    first = write_runtime_authority_artifact(
        artifact_store,
        event_log,
        payload,
        _opts(str(source_ref.artifact_id)),
        **context,
    )
    snapshot = artifact_store.inventory_snapshot(artifact_id=first.cas_ref.artifact_id)
    assert snapshot.verdict == "pass"
    first_profile = artifact_manifest_profile_sha256(artifact_store.get_manifest(first.cas_ref))
    same_profile_entries = [
        entry
        for entry in snapshot.entries
        if entry.manifest.authority is not None
        and artifact_manifest_profile_sha256(entry.manifest) == first_profile
    ]
    assert len(same_profile_entries) >= 2
    assert any(isinstance(entry.artifact_ref, ArtifactID) for entry in same_profile_entries)
    assert any(
        isinstance(entry.artifact_ref, ArtifactRef)
        and entry.artifact_ref.manifest_profile_sha256 == first_profile
        for entry in same_profile_entries
    )

    second = write_runtime_authority_artifact(
        artifact_store,
        event_log,
        payload,
        _opts(str(source_ref.artifact_id)),
        **context,
    )

    assert second == first
    records = event_log.list_events(run_id="run-wave-2", job_id="job-wave-2")
    assert len(records) == 1

    other_source = artifact_store.put_json(
        {"source": "other-runtime-input"},
        PutOptions(kind="runtime.input", media_type="application/json"),
    )
    other_source_ref = str(other_source.artifact_id)
    base_context = _runtime_context(str(source_ref.artifact_id))
    mutations: tuple[tuple[PutOptions, dict[str, object]], ...] = (
        (_opts(other_source_ref), {**base_context, "input_refs": [other_source_ref]}),
        (
            _opts(str(source_ref.artifact_id)),
            {**base_context, "tenant_id": "tenant-other"},
        ),
        (_opts(str(source_ref.artifact_id)), {**base_context, "cell_id": "cell-b"}),
        (_opts(str(source_ref.artifact_id)), {**base_context, "run_id": "run-other"}),
        (_opts(str(source_ref.artifact_id)), {**base_context, "job_id": "job-other"}),
        (_opts(str(source_ref.artifact_id)), {**base_context, "trace_id": "trace-other"}),
        (_opts(str(source_ref.artifact_id)), {**base_context, "span_id": "span-other"}),
        (
            _opts(str(source_ref.artifact_id)),
            {**base_context, "parent_span_id": "parent-other"},
        ),
        (
            _opts(str(source_ref.artifact_id)),
            {**base_context, "requested_execution_profile": "diagnostic"},
        ),
        (
            _opts(str(source_ref.artifact_id)),
            {**base_context, "effective_execution_profile": "diagnostic"},
        ),
        (_opts(str(source_ref.artifact_id)), {**base_context, "phase": "other-phase"}),
        (
            _opts(str(source_ref.artifact_id)),
            {**base_context, "generated_at": "2026-05-15T09:31:00+00:00"},
        ),
        (
            _opts(str(source_ref.artifact_id)),
            {**base_context, "as_of_time": "2026-05-15T09:31:00+00:00"},
        ),
        (
            _opts(str(source_ref.artifact_id)),
            {
                **base_context,
                "same_input_closure": {
                    **base_context["same_input_closure"],  # type: ignore[dict-item]
                    "closure_id": "closure-other",
                },
            },
        ),
        (
            _opts(str(source_ref.artifact_id)),
            {**base_context, "effective_mode_ref": "sha256:" + "4" * 64},
        ),
        (
            _opts(str(source_ref.artifact_id)),
            {**base_context, "validation_status": "blocked"},
        ),
        (
            _opts(str(source_ref.artifact_id)),
            {**base_context, "blocking_status": "blocking"},
        ),
        (
            _opts(str(source_ref.artifact_id)),
            {
                **base_context,
                "governance": base_context["governance"].model_copy(  # type: ignore[union-attr]
                    update={"review_status": "runtime_rejected"}
                ),
            },
        ),
        (
            _opts(str(source_ref.artifact_id)),
            {**base_context, "degradation_ledger_ref": "sha256:" + "5" * 64},
        ),
        (
            _opts(str(source_ref.artifact_id)),
            {**base_context, "schema_compatibility_ref": "sha256:" + "6" * 64},
        ),
        (
            _opts(str(source_ref.artifact_id)),
            {**base_context, "semantic_binding_ref": "sha256:" + "7" * 64},
        ),
        (
            _opts(str(source_ref.artifact_id)),
            {**base_context, "redaction_policy_ref": "sha256:" + "8" * 64},
        ),
        (
            _opts(str(source_ref.artifact_id)),
            {**base_context, "event_id": "evt-other"},
        ),
        (
            _opts(str(source_ref.artifact_id)),
            {**base_context, "event_source": "runtime.other"},
        ),
        (
            _opts(str(source_ref.artifact_id)),
            {**base_context, "event_type": "runtime.other.event.v1"},
        ),
        (
            _opts(str(source_ref.artifact_id)),
            {**base_context, "event_subject": "runtime/other"},
        ),
        (
            _opts(str(source_ref.artifact_id)),
            {**base_context, "state_before": "queued"},
        ),
        (
            _opts(str(source_ref.artifact_id)),
            {**base_context, "state_after": "rejected"},
        ),
    )
    for mutated_opts, mutated_context in mutations:
        with pytest.raises(ValueError, match="existing authority identity mismatch"):
            write_runtime_authority_artifact(
                artifact_store,
                event_log,
                payload,
                mutated_opts,
                **mutated_context,
            )


def test_runtime_authority_writer_binds_the_exact_generated_attestation(
    tmp_path,
) -> None:
    artifact_store, event_log = _stores(tmp_path)
    source_ref = artifact_store.put_json(
        {"source": "runtime-input"},
        PutOptions(kind="runtime.input", media_type="application/json"),
    )
    arbitrary_ref = artifact_store.put_json(
        {"not": "a-cas-writer-attestation"},
        PutOptions(kind="runtime.input", media_type="application/json"),
    )
    payload = {"status": "pass", "claims": [{"claim_id": "claim-1"}]}
    context = _runtime_context(str(source_ref.artifact_id))

    with pytest.raises(ValueError, match="attestation identity mismatch"):
        write_runtime_authority_artifact(
            artifact_store,
            event_log,
            payload,
            _opts(str(source_ref.artifact_id)),
            **{
                **context,
                "attestation_ref": str(arbitrary_ref.artifact_id),
            },
        )

    produced = write_runtime_authority_artifact(
        artifact_store,
        event_log,
        payload,
        _opts(str(source_ref.artifact_id)),
        **context,
    )
    reused = write_runtime_authority_artifact(
        artifact_store,
        event_log,
        payload,
        _opts(str(source_ref.artifact_id)),
        **context,
    )
    envelope = from_canonical_bytes(
        artifact_store.get_bytes(produced.authority_envelope_ref.artifact_id)
    )
    attestation_id = ArtifactID.model_validate(envelope["attestation_ref"])
    attestation_manifest = artifact_store.get_manifest(attestation_id)
    assert reused == produced
    assert attestation_manifest.kind == "runtime_quality.trust_boundary_attestation"


def test_runtime_authority_writer_propagates_backend_programmer_faults(
    tmp_path,
) -> None:
    artifact_store, event_log = _stores(tmp_path)
    source_ref = artifact_store.put_json(
        {"source": "runtime-input"},
        PutOptions(kind="runtime.input", media_type="application/json"),
    )

    class FaultingStore:
        def has(self, artifact_id: ArtifactID) -> bool:
            del artifact_id
            raise RuntimeError("backend programmer fault")

        def __getattr__(self, name: str) -> object:
            return getattr(artifact_store, name)

    with pytest.raises(RuntimeError, match="backend programmer fault"):
        write_runtime_authority_artifact(
            FaultingStore(),
            event_log,
            {"status": "pass", "claims": [{"claim_id": "claim-1"}]},
            _opts(str(source_ref.artifact_id)),
            **_runtime_context(str(source_ref.artifact_id)),
        )


def test_runtime_authority_writer_rejects_relabelled_same_bytes(tmp_path) -> None:
    artifact_store, event_log = _stores(tmp_path)
    source_ref = artifact_store.put_json(
        {"source": "runtime-input"},
        PutOptions(kind="runtime.input", media_type="application/json"),
    )
    payload = {"status": "pass", "claims": [{"claim_id": "claim-1"}]}
    context = _runtime_context(str(source_ref.artifact_id))
    wrong_opts = replace(
        _opts(str(source_ref.artifact_id)),
        kind="runtime.wrong-kind",
        schema=SchemaInfo(name="runtime.WrongSchema", version="1.0"),
    )
    write_runtime_authority_artifact(
        artifact_store,
        event_log,
        payload,
        wrong_opts,
        **context,
    )

    before_relabelled_retry = artifact_store.inventory_snapshot()
    assert before_relabelled_retry.verdict == "pass"
    events_before_relabelled_retry = event_log.list_events(
        run_id="run-wave-2",
        job_id="job-wave-2",
    )
    with pytest.raises(
        ValueError,
        match="selected authority artifact ref does not match write options",
    ):
        write_runtime_authority_artifact(
            artifact_store,
            event_log,
            payload,
            _opts(str(source_ref.artifact_id)),
            **context,
        )
    after_relabelled_retry = artifact_store.inventory_snapshot()
    assert after_relabelled_retry.verdict == "pass"
    assert after_relabelled_retry == before_relabelled_retry
    assert (
        event_log.list_events(
            run_id="run-wave-2",
            job_id="job-wave-2",
        )
        == events_before_relabelled_retry
    )


def test_exact_event_identity_reconciliation_is_page_position_independent(tmp_path) -> None:
    artifact_store, event_log = _stores(tmp_path)
    source_ref = artifact_store.put_json(
        {"source": "runtime-input"},
        PutOptions(kind="runtime.input", media_type="application/json"),
    )
    result = write_runtime_authority_artifact(
        artifact_store,
        event_log,
        {"status": "pass", "claims": [{"claim_id": "claim-exact-event"}]},
        _opts(str(source_ref.artifact_id)),
        **_runtime_context(str(source_ref.artifact_id)),
    )
    target = event_log.list_events(run_id="run-wave-2", job_id="job-wave-2")[0]

    class PageCappedEventLog:
        def __init__(self, exact_records: list[object] | None = None) -> None:
            self._exact_records = [target] if exact_records is None else exact_records
            self.queries: list[tuple[str | None, int]] = []

        def list_events(
            self,
            *,
            event_id: str | None = None,
            run_id: str | None = None,
            job_id: str | None = None,
            limit: int = 500,
        ) -> list[object]:
            del run_id, job_id
            self.queries.append((event_id, limit))
            if event_id == target.event.event_id:
                return self._exact_records
            return []

    report = reconcile_authority_ref(
        artifact_store=artifact_store,
        event_log=PageCappedEventLog(),
        cas_ref=str(result.cas_ref.artifact_id),
        expected_run_id="run-wave-2",
        expected_job_id="job-wave-2",
    )

    assert report.status == "pass"
    assert report.durable_event_id == target.event.event_id

    exact_log = PageCappedEventLog()
    event_report = reconcile_authority_event(
        artifact_store=artifact_store,
        event_log=exact_log,
        event_id=target.event.event_id,
    )
    assert event_report.status == "pass"
    assert exact_log.queries == [
        (target.event.event_id, 2),
        (target.event.event_id, 2),
    ]

    with pytest.raises(AuthorityReconciliationError) as event_collision:
        reconcile_authority_event(
            artifact_store=artifact_store,
            event_log=PageCappedEventLog([target, target]),
            event_id=target.event.event_id,
        )
    assert event_collision.value.code == "authority_event_collision"

    duplicate_log = PageCappedEventLog([target, target])
    with pytest.raises(AuthorityReconciliationError) as duplicate_error:
        reconcile_authority_ref(
            artifact_store=artifact_store,
            event_log=duplicate_log,
            cas_ref=str(result.cas_ref.artifact_id),
        )
    assert duplicate_error.value.code == "authority_event_collision"

    changed = replace(
        target,
        event=target.event.model_copy(update={"trace_id": "trace-substituted"}),
    )
    changed_log = PageCappedEventLog([changed])
    with pytest.raises(AuthorityReconciliationError) as changed_error:
        reconcile_authority_ref(
            artifact_store=artifact_store,
            event_log=changed_log,
            cas_ref=str(result.cas_ref.artifact_id),
        )
    assert changed_error.value.code == "authority_payload_mismatch"

    wrong_row = replace(target, payload_ref="sha256:" + "f" * 64)
    wrong_row_log = PageCappedEventLog([wrong_row])
    with pytest.raises(AuthorityReconciliationError) as row_error:
        reconcile_authority_ref(
            artifact_store=artifact_store,
            event_log=wrong_row_log,
            cas_ref=str(result.cas_ref.artifact_id),
        )
    assert row_error.value.code == "authority_payload_mismatch"

    changed_artifact_ref = "sha256:" + "e" * 64
    changed_artifacts = replace(
        target,
        event=target.event.model_copy(update={"artifact_refs": (changed_artifact_ref,)}),
    )
    linked_event_bytes = to_canonical_bytes(changed_artifacts.event.model_dump(mode="json"))
    authority_manifest = artifact_store.get_manifest(result.cas_ref.artifact_id)
    linked_id = ArtifactID.model_validate(authority_manifest.authority.diagnostic_event_ref)

    class ChangedArtifactRefsStore:
        def has(self, artifact_id):
            return artifact_store.has(artifact_id)

        def verify(self, artifact_id):
            return artifact_store.verify(artifact_id)

        def get_bytes(self, artifact_id):
            if artifact_id == linked_id:
                return linked_event_bytes
            return artifact_store.get_bytes(artifact_id)

        def get_manifest(self, artifact_id):
            return artifact_store.get_manifest(artifact_id)

    with pytest.raises(AuthorityReconciliationError) as artifact_refs_error:
        reconcile_authority_ref(
            artifact_store=ChangedArtifactRefsStore(),
            event_log=PageCappedEventLog([changed_artifacts]),
            cas_ref=str(result.cas_ref.artifact_id),
        )
    assert artifact_refs_error.value.code == "authority_payload_mismatch"

    with pytest.raises(AuthorityReconciliationError) as missing_error:
        reconcile_authority_ref(
            artifact_store=artifact_store,
            event_log=PageCappedEventLog([]),
            cas_ref=str(result.cas_ref.artifact_id),
        )
    assert missing_error.value.code == "authority_orphan_cas"

    class WrongKindStore:
        def has(self, artifact_id):
            return artifact_store.has(artifact_id)

        def verify(self, artifact_id):
            return artifact_store.verify(artifact_id)

        def get_bytes(self, artifact_id):
            return artifact_store.get_bytes(artifact_id)

        def get_manifest(self, artifact_id):
            manifest = artifact_store.get_manifest(artifact_id)
            if artifact_id == linked_id:
                return manifest.model_copy(update={"kind": "runtime.wrong-kind"})
            return manifest

    with pytest.raises(AuthorityReconciliationError) as kind_error:
        reconcile_authority_ref(
            artifact_store=WrongKindStore(),
            event_log=PageCappedEventLog(),
            cas_ref=str(result.cas_ref.artifact_id),
        )
    assert kind_error.value.code == "authority_payload_mismatch"


def test_authority_ref_normalization_catches_only_expected_parse_failures(
    tmp_path,
    monkeypatch,
) -> None:
    artifact_store, event_log = _stores(tmp_path)
    for invalid_ref in ("sha256:not-a-digest", "cas://sha256/not-a-digest"):
        with pytest.raises(AuthorityReconciliationError) as invalid_error:
            reconcile_authority_ref(
                artifact_store=artifact_store,
                event_log=event_log,
                cas_ref=invalid_ref,
            )
        assert invalid_error.value.code == "authority_ref_not_cas"

    def programmer_fault(cls, value):
        del cls, value
        raise RuntimeError("artifact id programmer fault")

    monkeypatch.setattr(ArtifactID, "model_validate", classmethod(programmer_fault))
    for parseable_form in ("sha256:" + "1" * 64, "cas://sha256/" + "1" * 64):
        with pytest.raises(RuntimeError, match="artifact id programmer fault"):
            reconcile_authority_ref(
                artifact_store=artifact_store,
                event_log=event_log,
                cas_ref=parseable_form,
            )


def test_cas_artifact_without_durable_event_fails_serious_reconciliation(tmp_path) -> None:
    artifact_store, event_log = _stores(tmp_path)
    source_ref = artifact_store.put_json(
        {"source": "runtime-input"},
        PutOptions(kind="runtime.input", media_type="application/json"),
    )
    result = write_authority_artifact(
        artifact_store,
        {"status": "pass"},
        _opts(str(source_ref.artifact_id)),
        **_runtime_context(str(source_ref.artifact_id)),
    )

    with pytest.raises(AuthorityReconciliationError) as error:
        reconcile_authority_ref(
            artifact_store=artifact_store,
            event_log=event_log,
            cas_ref=str(result.cas_ref.artifact_id),
        )

    assert error.value.code == "authority_orphan_cas"


def test_durable_event_without_cas_artifact_fails_serious_reconciliation(tmp_path) -> None:
    _, event_log = _stores(tmp_path)
    missing_ref = "sha256:" + "9" * 64
    event_log.append(
        DiagnosticEvent(
            event_id="evt-missing-cas",
            event_source="polisyos.runtime.http.nl_pipeline",
            event_type="polisyos.runtime.diagnostic.cas_write.v1",
            event_time=datetime(2026, 5, 15, 9, 30, tzinfo=UTC),
            event_subject="run/run-wave-2/job/job-wave-2/phase/policy_grounding",
            schema_name="polisyos.runtime.quality.diagnostic_event",
            schema_version="1.0",
            trace_id="trace-wave-2",
            span_id="span-policy-grounding",
            parent_span_id="span-parent",
            run_id="run-wave-2",
            job_id="job-wave-2",
            tenant_id="tenant-1",
            cell_id="cell-a",
            producer_component="polisyos.runtime.quality.policy_grounding_matrix",
            producer_version="2026.05.15+hds-wave2",
            execution_profile="production",
            phase="policy_grounding",
            state_before=None,
            state_after="persisted",
            payload_ref=missing_ref,
            artifact_refs=(missing_ref,),
            input_refs=(),
            blocking_status="non_blocking",
            redaction_policy_ref=None,
            duplicate_of=None,
            dedupe_key="job-wave-2:policy_grounding:evidence-policy-grounding:cas_write",
            sampling_decision="always_record",
            sampling_rate=1.0,
        )
    )

    unscoped_artifact_store = FileSystemCAS(tmp_path / "unscoped-event-cas")
    with pytest.raises(AuthorityReconciliationError) as error:
        reconcile_authority_event(
            artifact_store=unscoped_artifact_store,
            event_log=event_log,
            event_id="evt-missing-cas",
        )

    assert error.value.code == "authority_cas_missing"


def test_runtime_authority_reader_rejects_foreign_tenant_event_profile(tmp_path, monkeypatch):
    artifact_store = FileSystemCAS(tmp_path / "cas")
    control_store = ControlPlaneStore(backend="sqlite", sqlite_path=tmp_path / "control.sqlite3")
    event_log = RuntimeDiagnosticEventLog(store=control_store, artifact_store=artifact_store)
    source_ref = artifact_store.put_json(
        {"source": "foreign-event-profile-input"},
        PutOptions(kind="runtime.input", media_type="application/json"),
    )
    opts = _opts(str(source_ref.artifact_id))
    original_put_json = artifact_store.put_json
    foreign_refs = []

    def _put_with_foreign_event_view(
        obj, write_options, canon_spec=None, *, return_selected_profile=False
    ):
        if write_options.kind == "runtime_quality.diagnostic_event" and not foreign_refs:
            foreign_options = replace(
                write_options,
                tenant_context=ArtifactTenantContextInfo(
                    tenant_id="tenant-foreign",
                    cell_id="cell-foreign",
                ),
            )
            foreign_refs.append(original_put_json(obj, foreign_options, canon_spec))
        return original_put_json(
            obj, write_options, canon_spec, return_selected_profile=return_selected_profile
        )

    monkeypatch.setattr(artifact_store, "put_json", _put_with_foreign_event_view)
    result = write_runtime_authority_artifact(
        artifact_store,
        event_log,
        {"status": "pass", "claims": [{"claim_id": "foreign-event-view"}]},
        opts,
        **_runtime_context(str(source_ref.artifact_id)),
    )
    assert len(foreign_refs) == 1
    foreign = foreign_refs[0]
    selected = result.diagnostic_event_ref
    assert foreign.artifact_id == selected.artifact_id
    assert artifact_store.get_bytes(foreign) == artifact_store.get_bytes(selected)
    foreign_manifest = artifact_store.get_manifest(foreign)
    selected_manifest = artifact_store.get_manifest(selected)
    assert foreign_manifest.kind == selected_manifest.kind
    assert foreign_manifest.artifact_schema == selected_manifest.artifact_schema
    assert foreign_manifest.tenant_context != selected_manifest.tenant_context
    assert foreign.manifest_profile_sha256 != selected.manifest_profile_sha256

    payload_manifest = artifact_store.get_manifest(result.cas_ref)
    assert payload_manifest.authority is not None
    foreign_authority = payload_manifest.authority.model_copy(
        update={"diagnostic_event_manifest_profile_sha256": foreign.manifest_profile_sha256}
    )
    foreign_payload_manifest = payload_manifest.model_copy(update={"authority": foreign_authority})

    class _ForeignEventProfileStore:
        def __getattr__(self, name):
            return getattr(artifact_store, name)

        def get_manifest(self, selector):
            selector_id = str(getattr(selector, "artifact_id", selector))
            if selector_id == str(result.cas_ref.artifact_id):
                return foreign_payload_manifest
            return artifact_store.get_manifest(selector)

    with pytest.raises(AuthorityReconciliationError, match="authority_payload_mismatch"):
        reconcile_authority_ref(
            artifact_store=_ForeignEventProfileStore(),
            event_log=event_log,
            cas_ref=str(result.cas_ref.artifact_id),
        )


def test_authority_envelope_rejects_explicit_null_runtime_event_profile() -> None:
    from polisyos.runtime.quality.report_registry import runtime_quality_report_owner_contract

    owner = runtime_quality_report_owner_contract("security_assurance_report")
    assert owner is not None
    envelope = {
        "artifact_kind": owner.artifact_kind,
        "schema_name": owner.schema_name,
        "schema_version": owner.schema_version,
        "phase": owner.phase,
        "producer_component": owner.producer_component,
        "producer_version": owner.producer_version,
        "validation_status": "pass",
        "runtime_event_manifest_profile_sha256": "sha256:" + "a" * 64,
    }
    report_base = {
        "schema_version": "policyos.security_assurance_report.v1",
        "status": "pass",
    }
    # A genuinely absent legacy field remains a bounded compatibility case.
    assert (
        authority_envelope_ownership_issues(
            envelope=envelope,
            report_key="security_assurance_report",
            report=report_base,
        )
        == []
    )

    for report in (
        {**report_base, "runtime_event_manifest_profile_sha256": None},
        {
            **report_base,
            "diagnostic_event": {"runtime_event_manifest_profile_sha256": None},
        },
    ):
        issues = authority_envelope_ownership_issues(
            envelope=envelope,
            report_key="security_assurance_report",
            report=report,
        )
        assert {issue["code"] for issue in issues} == {
            "authority_report_runtime_event_profile_invalid",
            "authority_envelope_runtime_event_profile_mismatch",
        }


def test_runtime_authority_reader_rejects_same_byte_wrong_media_event_profile(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    artifact_store, event_log = _stores(tmp_path)
    source_ref = artifact_store.put_json(
        {"source": "wrong-media-event-profile-input"},
        PutOptions(kind="runtime.input", media_type="application/json"),
    )
    opts = _opts(str(source_ref.artifact_id))
    original_put_json = artifact_store.put_json
    original_put_bytes = artifact_store.put_bytes
    wrong_media_refs: list[ArtifactRef] = []
    wrong_schema_refs: list[ArtifactRef] = []

    def _put_with_invalid_event_views(
        obj, write_options, canon_spec=None, *, return_selected_profile=False
    ):
        if write_options.kind == "runtime_quality.diagnostic_event" and not wrong_media_refs:
            event_bytes = to_canonical_bytes(obj, canon_spec or CanonSpec())
            wrong_media_refs.append(
                original_put_bytes(
                    event_bytes,
                    replace(write_options, media_type="text/plain"),
                )
            )
            wrong_schema_refs.append(
                original_put_bytes(
                    event_bytes,
                    replace(
                        write_options,
                        schema=SchemaInfo(
                            name="polisyos.runtime.quality.unknown_event",
                            version="9.9",
                        ),
                    ),
                )
            )
        return original_put_json(
            obj, write_options, canon_spec, return_selected_profile=return_selected_profile
        )

    monkeypatch.setattr(artifact_store, "put_json", _put_with_invalid_event_views)
    result = write_runtime_authority_artifact(
        artifact_store,
        event_log,
        {"status": "pass", "claims": [{"claim_id": "wrong-media-event-view"}]},
        opts,
        **_runtime_context(str(source_ref.artifact_id)),
    )
    assert len(wrong_media_refs) == len(wrong_schema_refs) == 1
    wrong_media = wrong_media_refs[0]
    wrong_schema = wrong_schema_refs[0]
    selected = result.diagnostic_event_ref
    assert wrong_schema.artifact_id == selected.artifact_id
    assert wrong_schema.manifest_profile_sha256 != selected.manifest_profile_sha256
    assert artifact_store.get_bytes(wrong_schema) == artifact_store.get_bytes(selected)
    assert (
        artifact_store.get_manifest(wrong_schema).artifact_schema
        != artifact_store.get_manifest(selected).artifact_schema
    )
    assert wrong_media.artifact_id == selected.artifact_id
    assert wrong_media.manifest_profile_sha256 != selected.manifest_profile_sha256
    assert artifact_store.get_bytes(wrong_media) == artifact_store.get_bytes(selected)
    wrong_manifest = artifact_store.get_manifest(wrong_media)
    selected_manifest = artifact_store.get_manifest(selected)
    assert wrong_manifest.kind == selected_manifest.kind
    assert wrong_manifest.artifact_schema == selected_manifest.artifact_schema
    assert wrong_manifest.media_type == "text/plain"
    assert selected_manifest.media_type == "application/json"
    assert wrong_manifest.inputs == selected_manifest.inputs
    assert wrong_manifest.producer == selected_manifest.producer
    assert wrong_manifest.tenant_context == selected_manifest.tenant_context
    assert wrong_manifest.same_input_closure == selected_manifest.same_input_closure
    assert wrong_manifest.canon == selected_manifest.canon
    assert wrong_manifest.governance == selected_manifest.governance
    assert wrong_manifest.authority == selected_manifest.authority

    payload_manifest = artifact_store.get_manifest(result.cas_ref)
    assert payload_manifest.authority is not None
    wrong_authority = payload_manifest.authority.model_copy(
        update={"diagnostic_event_manifest_profile_sha256": wrong_media.manifest_profile_sha256}
    )
    wrong_payload_manifest = payload_manifest.model_copy(update={"authority": wrong_authority})

    class _WrongMediaEventProfileStore:
        def __getattr__(self, name):
            return getattr(artifact_store, name)

        def get_manifest(self, selector):
            selector_id = str(getattr(selector, "artifact_id", selector))
            if selector_id == str(result.cas_ref.artifact_id):
                return wrong_payload_manifest
            return artifact_store.get_manifest(selector)

    with pytest.raises(AuthorityReconciliationError, match="authority_payload_mismatch"):
        reconcile_authority_ref(
            artifact_store=_WrongMediaEventProfileStore(),
            event_log=event_log,
            cas_ref=str(result.cas_ref.artifact_id),
        )

    wrong_schema_authority = payload_manifest.authority.model_copy(
        update={"diagnostic_event_manifest_profile_sha256": wrong_schema.manifest_profile_sha256}
    )
    wrong_schema_payload_manifest = payload_manifest.model_copy(
        update={"authority": wrong_schema_authority}
    )

    class _WrongSchemaEventProfileStore:
        def __getattr__(self, name):
            return getattr(artifact_store, name)

        def get_manifest(self, selector):
            selector_id = str(getattr(selector, "artifact_id", selector))
            if selector_id == str(result.cas_ref.artifact_id):
                return wrong_schema_payload_manifest
            return artifact_store.get_manifest(selector)

    with pytest.raises(AuthorityReconciliationError) as schema_error:
        reconcile_authority_ref(
            artifact_store=_WrongSchemaEventProfileStore(),
            event_log=event_log,
            cas_ref=str(result.cas_ref.artifact_id),
        )
    assert schema_error.value.code == "authority_payload_mismatch"


def test_profileless_authority_event_ref_preserves_actual_v2_manifest_view(tmp_path):
    artifact_store, event_log = _stores(tmp_path)
    source_ref = artifact_store.put_json(
        {"source": "historical-v2-event-input"},
        PutOptions(kind="runtime.input", media_type="application/json"),
    )
    result = write_runtime_authority_artifact(
        artifact_store,
        event_log,
        {"status": "pass", "claims": [{"claim_id": "legacy-v2-event"}]},
        _opts(str(source_ref.artifact_id)),
        **_runtime_context(str(source_ref.artifact_id)),
    )
    event_id = result.diagnostic_event_ref.artifact_id
    event_manifest = artifact_store.get_manifest(result.diagnostic_event_ref)
    legacy_event_manifest = event_manifest.model_copy(update={"manifest_schema_version": "v2"})
    event_bytes = artifact_store.get_bytes(result.diagnostic_event_ref)

    legacy_store = FileSystemCAS(tmp_path / "legacy-cas")
    legacy_event_ref = legacy_store.import_exact_view(
        event_bytes,
        ManifestLifecycle.to_bytes(legacy_event_manifest),
        artifact_id=event_id,
    )
    assert legacy_event_ref.manifest_profile_sha256 is None
    assert legacy_store.get_manifest(legacy_event_ref).manifest_schema_version == "v2"
    assert legacy_store.get_bytes(legacy_event_ref) == event_bytes

    payload_manifest = artifact_store.get_manifest(result.cas_ref)
    assert payload_manifest.authority is not None
    legacy_authority = payload_manifest.authority.model_copy(
        update={
            "diagnostic_event_manifest_profile_sha256": None,
        }
    )
    legacy_payload_manifest = payload_manifest.model_copy(
        update={
            "manifest_schema_version": "v2",
            "authority": legacy_authority,
        }
    )
    legacy_payload_ref = legacy_store.import_exact_view(
        artifact_store.get_bytes(result.cas_ref),
        ManifestLifecycle.to_bytes(legacy_payload_manifest),
        artifact_id=result.cas_ref.artifact_id,
    )
    assert legacy_payload_ref.manifest_profile_sha256 is None
    assert legacy_store.get_manifest(legacy_payload_ref).manifest_schema_version == "v2"

    class _HistoricalProfilelessAuthorityStore:
        def __getattr__(self, name):
            return getattr(artifact_store, name)

        @staticmethod
        def _legacy_store_for(selector):
            selector_id = str(getattr(selector, "artifact_id", selector))
            if selector_id in {str(event_id), str(result.cas_ref.artifact_id)}:
                return legacy_store
            return artifact_store

        def has(self, selector):
            return self._legacy_store_for(selector).has(selector)

        def verify(self, selector):
            return self._legacy_store_for(selector).verify(selector)

        def get_manifest(self, selector):
            return self._legacy_store_for(selector).get_manifest(selector)

        def get_manifest_bytes(self, selector):
            return self._legacy_store_for(selector).get_manifest_bytes(selector)

        def get_bytes(self, selector):
            return self._legacy_store_for(selector).get_bytes(selector)

    historical_store = _HistoricalProfilelessAuthorityStore()
    authority = legacy_store.get_manifest(legacy_payload_ref).authority
    assert authority is not None
    assert authority.diagnostic_event_manifest_profile_sha256 is None
    resolved = resolve_authority_diagnostic_event_ref(historical_store, authority)
    assert resolved.artifact_id == event_id
    assert resolved.manifest_profile_sha256 is None
    assert historical_store.get_manifest(resolved).manifest_schema_version == "v2"
    assert historical_store.get_bytes(resolved) == event_bytes

    persisted_event = DiagnosticEvent.model_validate(from_canonical_bytes(event_bytes))
    records = event_log.list_events(event_id=persisted_event.event_id, limit=2)
    assert len(records) == 1
    assert records[0].event == persisted_event
    report = reconcile_authority_ref(
        artifact_store=historical_store,
        event_log=event_log,
        cas_ref=str(result.cas_ref.artifact_id),
    )
    assert report.status == "pass"
    assert report.durable_event_id == persisted_event.event_id
    assert historical_store.get_bytes(resolved) == event_bytes


def test_failed_verification_reports_keep_typed_hashes_without_untrusted_error_text(
    tmp_path,
) -> None:
    artifact_store, event_log = _stores(tmp_path)
    source_ref = artifact_store.put_json(
        {"source": "verification-report-redaction-input"},
        PutOptions(kind="runtime.input", media_type="application/json"),
    )
    result = write_runtime_authority_artifact(
        artifact_store,
        event_log,
        {"status": "pass", "claims": [{"claim_id": "verification-report-redaction"}]},
        _opts(str(source_ref.artifact_id)),
        **_runtime_context(str(source_ref.artifact_id)),
    )
    payload_id = str(result.cas_ref.artifact_id)
    event_id = str(result.diagnostic_event_ref.artifact_id)
    owner_marker = "TENANT-OWNER-DETAIL-MUST-NOT-LEAK"

    def permission_report(artifact_id: str) -> VerificationReport:
        typed_id = ArtifactID.model_validate(artifact_id)

        def load_bytes(_artifact_id: ArtifactID) -> bytes:
            raise PermissionError(owner_marker)

        return verify_loaded_artifact(
            typed_id,
            load_bytes=load_bytes,
            load_manifest=artifact_store.get_manifest,
        )

    class _VerificationReportStore:
        def __init__(self, reports: dict[str, VerificationReport]) -> None:
            self._reports = reports

        def __getattr__(self, name):
            return getattr(artifact_store, name)

        @staticmethod
        def _selector_id(selector) -> str:
            return str(getattr(selector, "artifact_id", selector))

        def verify(self, selector):
            artifact_id = self._selector_id(selector)
            if artifact_id in self._reports:
                return self._reports[artifact_id]
            return artifact_store.verify(selector)

    cases = (
        (payload_id, payload_id),
        (payload_id, result.cas_ref),
        (event_id, payload_id),
    )
    for failed_artifact_id, selected_payload in cases:
        report = permission_report(failed_artifact_id)
        assert not report.ok
        assert report.error == owner_marker
        with pytest.raises(AuthorityReconciliationError) as refusal:
            reconcile_authority_ref(
                artifact_store=_VerificationReportStore({failed_artifact_id: report}),
                event_log=event_log,
                cas_ref=selected_payload,
            )
        error = refusal.value
        assert error.code == "authority_payload_mismatch"
        assert owner_marker not in str(error)
        assert owner_marker not in repr(error.details)
        assert owner_marker not in "".join(traceback.format_exception(error))
        safe_report = error.details["verification"]
        assert safe_report["artifact_id"] == failed_artifact_id
        assert safe_report["expected_sha256_hex"] == failed_artifact_id.removeprefix("sha256:")
        assert "actual_sha256_hex" not in safe_report
        assert "byte_size" not in safe_report
        assert safe_report["status"] == "failed"
        assert safe_report["error_kind"] == "verification_failed"

    payload_artifact_id = result.cas_ref.artifact_id
    payload_bytes = artifact_store.get_bytes(result.cas_ref) + b"tampered"
    digest_mismatch = verify_loaded_artifact(
        payload_artifact_id,
        load_bytes=lambda _artifact_id: payload_bytes,
        load_manifest=artifact_store.get_manifest,
    )
    assert not digest_mismatch.ok
    assert digest_mismatch.actual_sha256_hex is not None
    assert digest_mismatch.error == "sha256 mismatch"
    with pytest.raises(AuthorityReconciliationError) as digest_refusal:
        reconcile_authority_ref(
            artifact_store=_VerificationReportStore({payload_id: digest_mismatch}),
            event_log=event_log,
            cas_ref=result.cas_ref,
        )
    safe_digest_report = digest_refusal.value.details["verification"]
    assert safe_digest_report["expected_sha256_hex"] == payload_artifact_id.hex
    assert safe_digest_report["actual_sha256_hex"] == digest_mismatch.actual_sha256_hex
    assert safe_digest_report["byte_size"] == len(payload_bytes)
    assert safe_digest_report["error_kind"] == "verification_failed"


def test_malformed_artifact_ref_error_text_is_not_exposed(tmp_path) -> None:
    artifact_store, event_log = _stores(tmp_path)
    source_ref = artifact_store.put_json(
        {"source": "malformed-ref-error-redaction-input"},
        PutOptions(kind="runtime.input", media_type="application/json"),
    )
    result = write_runtime_authority_artifact(
        artifact_store,
        event_log,
        {"status": "pass", "claims": [{"claim_id": "malformed-ref-error-redaction"}]},
        _opts(str(source_ref.artifact_id)),
        **_runtime_context(str(source_ref.artifact_id)),
    )
    owner_marker = "MALFORMED-ARTIFACT-REF-OWNER-DETAIL-MUST-NOT-LEAK"
    malformed_ref = result.cas_ref.model_copy(update={"artifact_id": owner_marker})

    with pytest.raises(AuthorityReconciliationError) as refusal:
        reconcile_authority_ref(
            artifact_store=artifact_store,
            event_log=event_log,
            cas_ref=malformed_ref,
        )

    assert refusal.value.code == "authority_payload_mismatch"
    assert refusal.value.details == {"error_kind": "value_error"}
    assert owner_marker not in str(refusal.value)
    assert owner_marker not in repr(refusal.value.details)
    assert owner_marker not in "".join(traceback.format_exception(refusal.value))


def test_candidate_terminal_writer_recovers_saved_cas_event_idempotently(tmp_path) -> None:
    """Resume a saved typed terminal at the writer boundary without repeating work."""
    from polisyos.runtime.http.services.control.artifacts import (
        _recover_candidate_terminal_authority_artifact,
    )
    from polisyos.runtime.quality.acquisition_route_loop import (
        AcquisitionCandidateRouteLoopReceipt,
    )
    from tests._helpers.candidate_terminal_recovery import candidate_terminal_writer_inputs

    store, event_log = _stores(tmp_path)

    def selected(kind: str, digit: str) -> ArtifactRef:
        return ArtifactRef(
            artifact_id=ArtifactID.model_validate("sha256:" + digit * 64),
            kind=kind,
            media_type="application/json",
            manifest_profile_sha256="sha256:" + "f" * 64,
        )

    action = selected("runtime_quality.acquisition_candidate_action_receipt", "1")
    decision = selected("runtime_quality.acquisition_evaluation_decision", "2")
    basis = selected("runtime_quality.acquisition_evaluation_basis", "3")
    reentry = selected("runtime_quality.candidate_source_reentry_receipt", "4")
    terminal = AcquisitionCandidateRouteLoopReceipt(
        receipt_id="candidate-terminal-recovery",
        tenant_id="tenant-1",
        cell_id="cell-a",
        run_id="run-wave-2",
        source_job_id="source-job",
        route_id="sha256:" + "a" * 64,
        action_generation=1,
        job_id="job-wave-2",
        compiled_ref="sha256:" + "b" * 64,
        planner_report_hash="sha256:" + "c" * 64,
        cost_basis_hash="sha256:" + "d" * 64,
        decision_ref="sha256:" + "e" * 64,
        terminal_outcome="candidate_reentry_completed",
        predecessor_receipt_ref="sha256:" + "0" * 64,
        owner_receipt_refs=(str(action.artifact_id), str(decision.artifact_id)),
        candidate_action_ref=action,
        candidate_reentry_ref=reentry,
        evaluation_decision_ref=decision,
        selected_basis_ref=basis,
        selected_evaluation_witness_ref=reentry,
        selected_evaluation=None,
        generated_at=datetime(2026, 8, 28, 12, tzinfo=UTC),
    )
    payload = terminal.model_dump(mode="json")
    opts, context = candidate_terminal_writer_inputs(terminal)
    orphan = write_authority_artifact(store, payload, opts, **context)
    assert event_log.list_events(run_id=terminal.run_id, job_id=terminal.job_id) == []
    recovered = _recover_candidate_terminal_authority_artifact(
        store, event_log, terminal, opts, **context
    )
    assert recovered.cas_ref == orphan.cas_ref
    assert recovered.cas_ref.manifest_profile_sha256 is not None
    assert len(event_log.list_events(run_id=terminal.run_id, job_id=terminal.job_id)) == 1
    repeated = _recover_candidate_terminal_authority_artifact(
        store, event_log, terminal, opts, **context
    )
    assert repeated == recovered
    assert len(event_log.list_events(run_id=terminal.run_id, job_id=terminal.job_id)) == 1
    for changed in (
        {"job_id": "foreign-job"},
        {"event_id": "evt_acquisition_1_loop_terminal_" + "0" * 64},
        {"phase": "wrong_phase"},
        {"same_input_closure": {**context["same_input_closure"], "closure_sha256": "f" * 64}},
    ):
        with pytest.raises(ValueError, match="candidate_terminal_recovery_writer_identity_invalid"):
            _recover_candidate_terminal_authority_artifact(
                store, event_log, terminal, opts, **{**context, **changed}
            )
    assert len(event_log.list_events(run_id=terminal.run_id, job_id=terminal.job_id)) == 1


@pytest.mark.parametrize(
    ("fault", "read_count", "error_kind"),
    [
        ("one_late_read", 2, None),
        ("persistent_timeout", 2, "read_error"),
        ("validation_error", 1, "value_error"),
        ("backend_timeout", 1, "read_error"),
        ("backend_guard_error", 1, "read_error"),
        ("unregistered_guard", 1, "read_error"),
        ("missing_ref", 1, "permission_denied"),
        ("foreign_profile", 1, "permission_denied"),
    ],
)
def test_authority_byte_capture_retries_one_exact_registered_cas_timeout(
    tmp_path, monkeypatch: pytest.MonkeyPatch, fault: str, read_count: int, error_kind: str | None
) -> None:
    """A real guard may retry one exact read after its own wait expires."""
    monkeypatch.setenv("POLISYOS_RUNTIME_CAS_TIMEOUT_SECONDS", "0.1")
    writer = FileSystemCAS(tmp_path / "cas").for_tenant("tenant-a", cell_id="cell-a")
    ref = writer.put_bytes(
        b"authority byte retry",
        PutOptions(kind="test.bytes", media_type="application/octet-stream"),
    )
    foreign_writer = FileSystemCAS(tmp_path / "cas").for_tenant("tenant-b", cell_id="cell-b")
    foreign_ref = foreign_writer.put_bytes(
        b"authority byte retry",
        PutOptions(kind="test.foreign", media_type="application/octet-stream"),
    )
    assert foreign_ref.artifact_id == ref.artifact_id
    missing_ref = ArtifactID.from_sha256_hex("f" * 64)
    selector = (
        missing_ref
        if fault == "missing_ref"
        else foreign_ref
        if fault == "foreign_profile"
        else ref
    )
    selected_kind = getattr(selector, "kind", None)
    backing = FileSystemCAS(
        tmp_path / "cas", ownership_enforced=True, ownership_requires_scope=True
    )
    original_read = FileSystemCAS.get_bytes
    started = []
    finished = []
    release = threading.Event()

    @wraps(original_read)
    def read_with_fault(store, selector):
        # Hold the selected call before it acquires the artifact stripe so a
        # retry can use the real reader while the expired worker is still alive.
        done = threading.Event()
        finished.append(done)
        started.append(getattr(selector, "kind", None))
        try:
            if fault == "one_late_read" and len(started) == 1:
                ref.kind = "mutated-after-first-dispatch"
                assert release.wait(timeout=3.0)
                return b"late result"
            if fault in {"persistent_timeout", "unregistered_guard"}:
                assert release.wait(timeout=3.0)
            if fault == "validation_error":
                raise ValueError("invalid selected bytes")
            if fault == "backend_timeout":
                raise TimeoutError("backend timeout")
            if fault == "backend_guard_error":
                raise _BlockingDependencyWaitTimeoutError(
                    "content_addressed_storage", diagnostic={}
                )
            return original_read(store, selector)
        finally:
            done.set()

    monkeypatch.setattr(FileSystemCAS, "get_bytes", read_with_fault)
    guarded = (
        GuardedDependencyProxy(target=backing, guard=build_runtime_cas_guard())
        if fault == "unregistered_guard"
        else guard_runtime_cas(backing)
    )
    try:
        with tenant_scope(None, tenant_id="tenant-a", cell_id="cell-a"):
            result = _capture_bytes_read(guarded, selector)
        assert started == [selected_kind] * read_count
        if error_kind is None:
            assert result.failure is None
            assert result.value == b"authority byte retry"
            assert not finished[0].is_set()
        else:
            assert result.failure is not None
            assert result.failure.error_kind == error_kind
    finally:
        release.set()
        assert all(event.wait(timeout=1.0) for event in finished)
        guarded.close()


def test_registered_guard_retries_one_get_manifest_wait_timeout(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A fresh guarded manifest read can recover one late stock CAS read."""
    monkeypatch.setenv("POLISYOS_RUNTIME_CAS_TIMEOUT_SECONDS", "0.1")
    writer = FileSystemCAS(tmp_path / "cas").for_tenant("tenant-a", cell_id="cell-a")
    ref = writer.put_bytes(
        b"manifest timeout retry",
        PutOptions(kind="test.manifest", media_type="application/octet-stream"),
    )
    backing = FileSystemCAS(
        tmp_path / "cas", ownership_enforced=True, ownership_requires_scope=True
    )
    guarded = guard_runtime_cas(backing)
    original_read = FileSystemCAS.get_manifest
    calls = 0
    first_started = threading.Event()
    first_release = threading.Event()
    first_finished = threading.Event()

    @wraps(original_read)
    def delayed_manifest_read(store, selector):
        nonlocal calls
        calls += 1
        if calls == 1:
            first_started.set()
            assert first_release.wait(timeout=3.0)
            first_finished.set()
        return original_read(store, selector)

    monkeypatch.setattr(FileSystemCAS, "get_manifest", delayed_manifest_read)
    try:
        with tenant_scope(None, tenant_id="tenant-a", cell_id="cell-a"):
            manifest = guarded.get_manifest(ref)
        assert manifest.kind == ref.kind
        assert calls == 2
        assert first_started.is_set()
        assert not first_finished.is_set()
    finally:
        first_release.set()
    assert first_finished.wait(timeout=1.0)
    guarded.close()


@pytest.mark.parametrize(
    ("reader_form", "profile_case"),
    [
        ("typed", "selected"),
        ("typed", "foreign"),
        ("typed", "malformed"),
        ("raw-explicit", "selected"),
        ("raw-explicit", "foreign"),
        ("raw-explicit", "malformed"),
        ("raw-ref", "selected"),
        ("raw-ref", "foreign"),
        ("raw-ref", "conflict"),
    ],
)
def test_registered_guard_retries_exact_profile_manifest_reads(
    tmp_path, monkeypatch: pytest.MonkeyPatch, reader_form: str, profile_case: str
) -> None:
    """A delayed same-content read keeps its exact selected profile and ownership."""
    monkeypatch.setenv("POLISYOS_RUNTIME_CAS_TIMEOUT_SECONDS", "0.1")
    writer = FileSystemCAS(tmp_path / "cas")
    own = writer.for_tenant("tenant-a", cell_id="cell-a").put_bytes(
        b"same profile retry bytes",
        PutOptions(kind="test.owner", media_type="application/octet-stream"),
        return_selected_profile=True,
    )
    foreign = writer.for_tenant("tenant-b", cell_id="cell-b").put_bytes(
        b"same profile retry bytes",
        PutOptions(kind="test.foreign", media_type="application/octet-stream"),
        return_selected_profile=True,
    )
    assert own.artifact_id == foreign.artifact_id
    assert own.manifest_profile_sha256 != foreign.manifest_profile_sha256
    profile = {
        "selected": own.manifest_profile_sha256,
        "foreign": foreign.manifest_profile_sha256,
        "malformed": "sha256:" + "F" * 64,
        "conflict": foreign.manifest_profile_sha256,
    }[profile_case]
    assert profile is not None
    backing = FileSystemCAS(
        tmp_path / "cas", ownership_enforced=True, ownership_requires_scope=True
    )
    guarded = guard_runtime_cas(backing)
    raw = reader_form != "typed"
    method = "get_raw_manifest_bytes" if raw else "get_manifest_by_profile"
    original = getattr(FileSystemCAS, method)
    calls = []
    first_release = threading.Event()
    first_finished = threading.Event()

    @wraps(original)
    def delayed(store, selector, *args, **kwargs):
        calls.append((selector, args, kwargs))
        if len(calls) == 1 and profile_case != "conflict":
            assert first_release.wait(timeout=3.0)
            try:
                return original(store, selector, *args, **kwargs)
            finally:
                first_finished.set()
        return original(store, selector, *args, **kwargs)

    monkeypatch.setattr(FileSystemCAS, method, delayed)
    selector = str(own.artifact_id)
    args = () if raw else (profile,)
    kwargs = {"manifest_profile_sha256": profile} if raw else {}
    if reader_form == "raw-ref":
        selector = foreign if profile_case == "foreign" else own
        if profile_case != "conflict":
            kwargs = {}
    try:
        with tenant_scope(None, tenant_id="tenant-a", cell_id="cell-a"):
            read = getattr(guarded, method)
            if profile_case == "foreign":
                with pytest.raises(ArtifactOwnershipError):
                    read(selector, *args, **kwargs)
            elif profile_case == "malformed":
                with pytest.raises(_BlockingDependencyWaitTimeoutError):
                    read(selector, *args, **kwargs)
            elif profile_case == "conflict":
                with pytest.raises(ValueError, match="conflicting manifest profile selectors"):
                    read(selector, *args, **kwargs)
            else:
                result = read(selector, *args, **kwargs)
                manifest = ArtifactManifest.model_validate_json(result) if raw else result
                assert manifest.kind == own.kind
                assert artifact_manifest_profile_sha256(manifest) == profile
        assert calls == [(selector, args, kwargs)] * (
            1 if profile_case in {"malformed", "conflict"} else 2
        )
        assert not first_finished.is_set()
    finally:
        first_release.set()
        if profile_case != "conflict":
            assert first_finished.wait(timeout=1.0)
        guarded.close()


def test_read_retry_policy_leaves_custom_backend_and_cas_writes_single_call(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The read-only retry whitelist excludes custom stores and writes."""
    monkeypatch.setenv("POLISYOS_RUNTIME_CAS_TIMEOUT_SECONDS", "0.1")

    class CustomStore:
        def __init__(self) -> None:
            self.reads = 0

        def get_bytes(self, _selector) -> bytes:
            self.reads += 1
            return b"custom"

    custom = CustomStore()
    custom_result = _capture_bytes_read(custom, "sha256:" + "a" * 64)
    assert custom_result.value == b"custom"
    assert custom.reads == 1

    backing = FileSystemCAS(
        tmp_path / "cas", ownership_enforced=True, ownership_requires_scope=True
    )
    guarded = guard_runtime_cas(backing)
    calls = 0
    release = threading.Event()
    finished = threading.Event()

    def one_timed_out_write(*_args, **_kwargs):
        nonlocal calls
        calls += 1
        try:
            assert release.wait(timeout=3.0)
        finally:
            finished.set()

    monkeypatch.setattr(backing, "put_bytes", one_timed_out_write)
    try:
        with (
            tenant_scope(None, tenant_id="tenant-a", cell_id="cell-a"),
            pytest.raises(_BlockingDependencyWaitTimeoutError),
        ):
            guarded.put_bytes(
                b"do not retry writes",
                PutOptions(kind="test", media_type="application/octet-stream"),
            )
        assert calls == 1
    finally:
        release.set()
        assert finished.wait(timeout=1.0)
        guarded.close()


def test_safe_sha256_hex_keeps_none_and_malformed_mapping() -> None:
    class _TextSubclass(str):
        def __str__(self) -> str:
            raise AssertionError("custom string conversion must not run")

        def lower(self) -> str:
            raise AssertionError("custom lowercase conversion must not run")

    assert _safe_sha256_hex(_TextSubclass("A" * 64)) == "a" * 64
    assert _safe_sha256_hex("g" * 64) is None
    assert _safe_sha256_hex(None) is None
    assert _safe_sha256_hex(object()) is None
