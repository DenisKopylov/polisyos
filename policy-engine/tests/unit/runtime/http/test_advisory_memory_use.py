"""Scoped advisory read and pre-use publication through actual local owners."""

from __future__ import annotations

import hashlib
import json
from datetime import UTC, datetime, timedelta

import pytest

from polisyos.core.artifacts import (
    ArtifactTenantContextInfo,
    ArtifactWriteOptions,
    SchemaInfo,
    load_core_json_artifact,
)
from polisyos.core.artifacts.store import FileSystemCAS
from polisyos.core.llm import TracedLLMClient
from polisyos.core.registry import build_default_registry_bundle
from polisyos.core.run import RunContext
from polisyos.core.security import (
    AccessScope,
    TenantContext,
    get_current_access_scope_or_none,
    reset_current_access_scope,
    set_current_access_scope,
)
from polisyos.core.security.identity import PIIAccessLevel, PolicyOSRole
from polisyos.core.security.tenant_context import tenant_scope
from polisyos.runtime.http.resilience import guard_runtime_cas
from polisyos.runtime.http.services.control import advisory_memory_use
from polisyos.runtime.http.services.control.advisory_memory_use import (
    _PHASE,
    _PRE_USE_EVENT,
    _n4_advisory_preparer,
)
from polisyos.runtime.http.services.control.job_nl_context import _ControlNLJobContext
from polisyos.runtime.http.services.control_plane_store import ControlPlaneStore
from polisyos.runtime.http.services.control_registry_providers import (
    AdvisoryMemoryRetentionProfile,
    ControlRegistryProviders,
)
from polisyos.runtime.quality.evaluation_modes import ExecutionIntentBand
from polisyos.scientist.methods.search.lessons import LessonRegistry, _AdvisoryLessonRead
from polisyos.scientist.methods.search.transfer_context import (
    TransferContext,
    TransferTenantScopeStatus,
    anonymize_tenant_id,
)
from polisyos.scientist.orchestration.memory.authority import AuthorizedNLAdvisoryMemoryRequest
from polisyos.scientist.orchestration.memory.balanced import (
    BalancedMemoryDecayPolicy,
    BalancedMemoryKind,
    BalancedMemoryScope,
    MemorySourceKind,
    MemoryVisibility,
    balanced_memory_to_lesson_card,
    build_balanced_memory_record,
)

_PURPOSE = "advisory_run_memory.v1"
_DOMAIN = "transport"
_TENANT = "advisory-test-tenant"
_CELL = "advisory-test-cell"
_ACTOR = "authenticated-run-owner"


def _record_fixture_lesson(registry, *, case):
    source_cell = "unrelated-cell" if case == "foreign-cell" else _CELL
    curator_scope = AccessScope(
        tenant_id=_TENANT,
        cell_id=source_cell,
        principal_type="user",
        user_sub="fixture-curator",
        roles=frozenset({PolicyOSRole.ANALYST}),
        max_pii_tier=PIIAccessLevel.NONE,
        mfa_verified=True,
    )
    token = set_current_access_scope(curator_scope)
    try:
        with tenant_scope(None, tenant_id=_TENANT, cell_id=source_cell):
            memory = build_balanced_memory_record(
                kind=BalancedMemoryKind.SUCCESS,
                summary="Earlier controlled owner search produced a reusable cue.",
                pattern_type="owner_lever_search",
                stage_name="candidate_drafting",
                source_run_id="prior-verified-fixture-run",
                candidate_hash="fixture:earlier-candidate",
                scope=BalancedMemoryScope(
                    visibility=MemoryVisibility.TENANT,
                    tenant_hash=anonymize_tenant_id(_TENANT),
                    domain=_DOMAIN,
                    task_family="policy",
                    expires_at=datetime.now(UTC) + timedelta(days=-1 if case == "expired" else 10),
                ),
                source_kind=MemorySourceKind.DETERMINISTIC_PRODUCER,
                created_at=datetime.now(UTC) - timedelta(days=2),
                tags=(_PURPOSE,),
                guidance="Compare maintenance with the existing equipment renewal option.",
            ).model_copy(update={"contamination_checked": True})
            return memory, registry.record_local(balanced_memory_to_lesson_card(memory))
    finally:
        reset_current_access_scope(token)


@pytest.mark.parametrize(
    "case",
    [
        "selected",
        "withdrawn",
        "withdrawn-after-readback",
        "removed-source",
        "expired",
        "foreign-cell",
        "missing",
        "no-opt-in",
    ],
)
def test_advisory_read_revalidates_current_partition_and_publishes_before_use(
    tmp_path, monkeypatch, case
):
    backend = FileSystemCAS(tmp_path / "cas").with_ambient_ownership_enforcement()
    store = guard_runtime_cas(backend)
    registry = LessonRegistry(tmp_path / "registry", store=store)
    profile = AdvisoryMemoryRetentionProfile(
        scope=TenantContext(tenant_id=_TENANT, cell_id=_CELL),
        purpose=_PURPOSE,
        retention_rule_id="test-owner-cue",
        retention_rule_version="1",
        lesson_registry_root=registry.root,
        lesson_registry=registry,
        decay_policy=BalancedMemoryDecayPolicy(
            default_ttl_days=90,
            half_life_days=30,
            minimum_influence_weight=0.05,
            governed_config_ref="fixture:test-owner-cue",
        ),
    )
    providers = ControlRegistryProviders(
        connectors=None,
        source_profiles=None,
        binding_profiles=None,
        model_profiles=None,
        advisory_memory_profiles=(profile,),
    )
    memory, lesson_ref = (
        (None, None) if case == "missing" else _record_fixture_lesson(registry, case=case)
    )
    control = ControlPlaneStore(backend="sqlite", sqlite_path=tmp_path / "control.sqlite3")
    job_id, worker_id = "current-advisory-job", "current-advisory-worker"
    requested_run = "current-advisory-run"
    intent = {} if case == "no-opt-in" else {"memory_use_intent": _PURPOSE}
    payload = {
        "tenant_id": _TENANT,
        "cell_id": _CELL,
        "run_id": requested_run,
        "nl_request_snapshot": {"request": intent},
        **intent,
    }
    with tenant_scope(None, tenant_id=_TENANT, cell_id=_CELL):
        assert get_current_access_scope_or_none() is None
        request_ref = store.put_json(
            payload,
            ArtifactWriteOptions(
                kind="runtime.control_job_payload.natural_language_run",
                media_type="application/json",
                schema=SchemaInfo(name="polisyos.runtime.ControlJobPayload", version="1.1"),
                tenant_context=ArtifactTenantContextInfo(tenant_id=_TENANT, cell_id=_CELL),
            ),
            return_selected_profile=True,
        )
        stable_fields = {
            "job_id": job_id,
            "run_id": requested_run,
            "pipeline_id": None,
            "payload_ref": str(request_ref.artifact_id),
            "submitted_by": _ACTOR,
            "requested_execution_profile": None,
            "effective_execution_profile": "dev",
            "policy_flags": {},
            "capability_manifest_ref": None,
        }
        control.create_job(
            kind="natural_language_run",
            **stable_fields,
            creation_event_payload={
                **stable_fields,
                "job_kind": "natural_language_run",
                "execution_scope": {
                    "schema_version": "polisyos.runtime.control_execution_scope.v1",
                    "status": "established",
                    "tenant_id": _TENANT,
                    "cell_id": _CELL,
                    "actor_subject": _ACTOR,
                    "actor_authenticated": True,
                    "actor_roles": ["analyst"],
                },
                "nl_request_payload_artifact_ref": request_ref.model_dump(mode="json"),
            },
        )
        job = control.lease_next_job(worker_id=worker_id, lease_seconds=60)
        assert job is not None and job.job_id == job_id and job.attempt == 1
        with control.job_execution_fence(job_id=job_id, worker_id=worker_id, attempt=1):
            admission = control.current_execution_job_admission()
            core = RunContext.start(
                store,
                build_default_registry_bundle(store).bundle_ref,
                run_dir=tmp_path / "core-run",
                run_id="core-current-advisory-run",
                tenant_id=_TENANT,
                cell_id=_CELL,
            )
            core.update_manifest(control_job_id=job_id, execution_profile="dev")

            def pre_use_events():
                return [
                    record
                    for record in core._read_active_runtime_owner_trace()
                    if (record.phase, record.event) == (_PHASE, _PRE_USE_EVENT)
                ]

            try:
                authorized = None
                if case != "no-opt-in":
                    authorized = AuthorizedNLAdvisoryMemoryRequest(
                        control_job_id=job_id,
                        job_run_id=requested_run,
                        tenant_id=_TENANT,
                        cell_id=_CELL,
                        actor_subject=_ACTOR,
                        authorized_request_ref=request_ref,
                    )
                    core.add_input(request_ref)
                context = _ControlNLJobContext(
                    job=job,
                    admission=admission,
                    execution_scope=admission.scope,
                    payload=payload,
                    capability_manifest_ref="",
                    execution_intent_binding={},
                    intent_band=ExecutionIntentBand.CANDIDATE_ONLY,
                    evaluation_safety=None,
                    execution_intent="candidate_only",
                    execution_intent_limitation=None,
                    model_name="model-fixture",
                    compiler_context={},
                    trusted_source_context={},
                    profile_id=None,
                    advisory_memory_request=authorized,
                    core_run_id=core.run_manifest.run_id,
                    core_run_context=core,
                )
                prepare = _n4_advisory_preparer(
                    context, domain=_DOMAIN, control_store=control, registry_providers=providers
                )
                if case == "no-opt-in":
                    assert prepare is None
                    assert pre_use_events() == []
                    return
                assert prepare is not None
                if lesson_ref is not None:
                    unattached = registry.index_snapshot(
                        context=TransferContext(
                            task_family="policy",
                            domain=_DOMAIN,
                            run_id=core.run_manifest.run_id,
                            tenant_hash=anonymize_tenant_id(_TENANT),
                            tenant_scope_status=TransferTenantScopeStatus.AUTHENTICATED,
                        )
                    )
                    assert unattached.entries == []
                    assert unattached.source_scope.tenant_scope_status is (
                        TransferTenantScopeStatus.UNKNOWN
                    )
                with pytest.raises(ValueError, match="advisory_lesson_read_not_issued"):
                    registry._advisory_index_snapshot(
                        object.__new__(_AdvisoryLessonRead), at=datetime.now(UTC)
                    )
                index_files = {path: path.read_bytes() for path in registry.root.rglob("*.json")}
                advisory = prepare()
                assert get_current_access_scope_or_none() is None
                assert {path: path.read_bytes() for path in index_files} == index_files
                if case in {"expired", "foreign-cell", "missing"}:
                    assert advisory is None
                    assert pre_use_events() == []
                    return
                assert advisory is not None and memory is not None and lesson_ref is not None
                assert advisory.guidance == memory.guidance
                handle = TracedLLMClient(object(), model_name="fixture").prepare_producer_input(
                    system="candidate only", user=advisory.guidance
                )
                if case == "withdrawn":
                    assert registry.invalidate(memory.memory_id, "owner withdrew this cue")
                    assert not advisory.commit_use(handle)
                    assert pre_use_events() == []
                    return
                if case == "removed-source":
                    blob, _ = backend._paths(lesson_ref.artifact_id)
                    blob.unlink()
                    assert not advisory.commit_use(handle)
                    assert pre_use_events() == []
                    return
                if case == "withdrawn-after-readback":
                    real_readback = advisory_memory_use._selected_influence_readback
                    provisional_refs = []

                    def withdraw_after_readback(selected_store, ref, expected_payload):
                        result = real_readback(selected_store, ref, expected_payload)
                        assert result
                        provisional_refs.append(ref)
                        assert registry.invalidate(memory.memory_id, "withdrawal before use")
                        return result

                    monkeypatch.setattr(
                        advisory_memory_use, "_selected_influence_readback", withdraw_after_readback
                    )
                    assert not advisory.commit_use(handle)
                    (provisional_ref,) = provisional_refs
                    assert store.verify(provisional_ref).ok
                    assert pre_use_events() == []
                    assert provisional_ref not in core.run_manifest.outputs
                    return
                assert advisory.commit_use(handle)
                assert not advisory.commit_use(handle)
                assert prepare() is None
                (event,) = pre_use_events()
                assert event.refs.inputs == [request_ref, lesson_ref]
                (ref,) = event.refs.outputs
                artifact = load_core_json_artifact(store, ref)
                assert artifact["memory_id"] == memory.memory_id
                assert artifact["metadata"]["evidence_slot_admission"] == "forbidden"
                assert artifact["evidence_slot_refs"] == []
                digest = hashlib.sha256(
                    json.dumps(
                        handle.kwargs, sort_keys=True, separators=(",", ":"), allow_nan=False
                    ).encode()
                ).hexdigest()
                assert artifact["metadata"]["n4_prepared_input_sha256"] == digest
            finally:
                core.finalize(status="ok")
