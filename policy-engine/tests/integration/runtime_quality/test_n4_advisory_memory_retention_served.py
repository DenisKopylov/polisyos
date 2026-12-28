"""Served N4 advisory retention follows the selected terminal job result."""

from __future__ import annotations

import asyncio
import hashlib
import json
from contextlib import ExitStack
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from functools import wraps
from pathlib import Path
from time import monotonic
from typing import Any

import pytest


def test_n4_advisory_memory_preflight_uses_authenticated_registry_normalization(
    tmp_path: Path,
) -> None:
    """The selected preflight and one-time write share the real registry card view."""
    from polisyos.core.artifacts.store import FileSystemCAS
    from polisyos.core.security.access_scope import AccessScope
    from polisyos.core.security.tenant_context import (
        reset_current_access_scope,
        set_current_access_scope,
        tenant_scope,
    )
    from polisyos.scientist.methods.search.lessons import (
        LessonRegistry,
        load_lesson_card,
    )
    from polisyos.scientist.methods.search.transfer_context import (
        TransferContext,
        TransferTenantScopeStatus,
        anonymize_tenant_id,
    )
    from polisyos.scientist.orchestration.memory.balanced import (
        BalancedMemoryKind,
        BalancedMemoryScope,
        MemoryVisibility,
        balanced_memory_to_lesson_card,
        build_balanced_memory_record,
    )

    store = FileSystemCAS(tmp_path / "cas")
    tenant_id, cell_id = "tenant-ab02-preflight", "cell-ab02-preflight"
    tenant_hash = anonymize_tenant_id(tenant_id)
    assert tenant_hash is not None
    context = TransferContext(
        task_family="policy",
        domain="ab02-preflight",
        run_id="run-ab02-preflight",
        tenant_hash=tenant_hash,
        tenant_scope_status=TransferTenantScopeStatus.AUTHENTICATED,
        timestamp=datetime.now(UTC),
    )
    registry = LessonRegistry(tmp_path / "registry" / "lessons", store=store)
    memory = build_balanced_memory_record(
        kind=BalancedMemoryKind.OPPORTUNITY,
        summary="Carry one grounded owner row as future search guidance.",
        pattern_type="n4_owner_bound_search_cue",
        stage_name="N4",
        source_run_id=context.run_id,
        candidate_hash="owner-row:sha256:" + "c" * 64,
        scope=BalancedMemoryScope(
            visibility=MemoryVisibility.TENANT,
            tenant_hash=context.tenant_hash,
            domain=context.domain,
            task_family=context.task_family,
        ),
        created_at=datetime.now(UTC),
        metadata={"memory_claim_scope": "owner_bound_lever_availability_only"},
    )
    card = balanced_memory_to_lesson_card(memory)
    assert card.origin_tenant_scope_status is TransferTenantScopeStatus.UNKNOWN

    foreign_store = FileSystemCAS(tmp_path / "foreign-cas")
    foreign_registry = LessonRegistry(
        tmp_path / "foreign-registry" / "lessons",
        store=foreign_store,
    )
    foreign_card = card.model_copy(update={"summary": "A card selected by a different CAS store."})
    index_path = registry._index_path_for_context(context)
    with tenant_scope(None, tenant_id=tenant_id, cell_id=cell_id):
        access_scope_token = set_current_access_scope(
            AccessScope.for_service(
                tenant_id=tenant_id,
                cell_id=cell_id,
                spiffe_id="spiffe://test/policyos/ab02-preflight",
            )
        )
        try:
            foreign_ref = foreign_registry.preflight_local_once(foreign_card, context=context)
            with pytest.raises(
                ValueError,
                match="lesson_record_once_required_insert_ref_not_verified",
            ):
                registry.record_local_once(
                    card,
                    context=context,
                    required_insert_ref=foreign_ref,
                )
            assert not index_path.exists()
            preflight_ref = registry.preflight_local_once(card, context=context)
            assert preflight_ref.manifest_profile_sha256 is not None
            assert store.verify(preflight_ref).ok
            preflight_card = load_lesson_card(store, preflight_ref)
            assert (
                preflight_card.origin_tenant_scope_status is TransferTenantScopeStatus.AUTHENTICATED
            )
            assert preflight_card.origin_tenant_hash == context.tenant_hash
            assert preflight_card.provenance_weight == 1.0

            inserted_ref, created = registry.record_local_once(
                card,
                context=context,
                required_insert_ref=preflight_ref,
            )
            snapshot = registry.index_snapshot(context=context)
        finally:
            reset_current_access_scope(access_scope_token)
    assert index_path.exists()
    assert created is True
    assert inserted_ref == preflight_ref
    stored_card = load_lesson_card(store, inserted_ref)
    assert stored_card.model_dump(mode="json") == preflight_card.model_dump(mode="json")
    assert len(snapshot.entries) == 1
    assert snapshot.entries[0].lesson_id == memory.memory_id
    assert snapshot.entries[0].artifact_ref == preflight_ref


def test_missing_compiled_source_does_not_block_fenced_job_completion(tmp_path: Path) -> None:
    """An optional retention profile cannot make a valid job terminal fail."""
    from polisyos.core.artifacts import ArtifactRef
    from polisyos.core.artifacts.store import FileSystemCAS
    from polisyos.core.security.tenant_context import TenantContext
    from polisyos.runtime.http.services.control.generation_cycle import (
        N4AdvisoryMemoryRetentionProfileSelectionV1,
    )
    from polisyos.runtime.http.services.control_plane_store import (
        _N4_ADVISORY_MEMORY_RETENTION_OUTBOX_TOPIC,
        ControlPlaneStore,
    )
    from polisyos.runtime.http.services.control_registry_providers import (
        AdvisoryMemoryRetentionProfile,
    )
    from polisyos.scientist.methods.search.lessons import LessonRegistry
    from polisyos.scientist.orchestration.memory.balanced import BalancedMemoryDecayPolicy

    store = ControlPlaneStore(backend="sqlite", sqlite_path=tmp_path / "control.sqlite3")
    tenant_id, cell_id = "tenant-ab02-no-source", "cell-ab02-no-source"
    selected_request_ref = ArtifactRef(
        artifact_id="sha256:" + "a" * 64,
        kind="runtime.control_job_payload.natural_language_run",
        media_type="application/json",
        manifest_profile_sha256="sha256:" + "b" * 64,
    )
    registry_root = tmp_path / "lessons"
    registry = LessonRegistry(
        registry_root,
        store=FileSystemCAS(tmp_path / "cas"),
    )
    profile = AdvisoryMemoryRetentionProfile(
        scope=TenantContext(tenant_id=tenant_id, cell_id=cell_id),
        purpose="advisory_run_memory.v1",
        retention_rule_id="test-retention",
        retention_rule_version="1",
        lesson_registry_root=registry_root,
        decay_policy=BalancedMemoryDecayPolicy(
            default_ttl_days=30,
            half_life_days=10,
            minimum_influence_weight=0.1,
            governed_config_ref="runtime-config:ab02-test",
        ),
        lesson_registry=registry,
    )
    selected_retention = N4AdvisoryMemoryRetentionProfileSelectionV1(
        tenant_id=tenant_id,
        cell_id=cell_id,
        retention_rule_id=profile.retention_rule_id,
        retention_rule_version=profile.retention_rule_version,
        lesson_registry_root_sha256=(
            "sha256:" + hashlib.sha256(str(registry.root).encode("utf-8")).hexdigest()
        ),
    )
    store.create_job(
        job_id="job-ab02-no-compiled-source",
        kind="natural_language_run",
        run_id="run-ab02-no-compiled-source",
        pipeline_id=None,
        requested_execution_profile="research",
        effective_execution_profile="research",
        policy_flags={},
        capability_manifest_ref=None,
        payload_ref=str(selected_request_ref.artifact_id),
        submitted_by="ab02-test-actor",
        creation_event_payload={
            "job_id": "job-ab02-no-compiled-source",
            "run_id": "run-ab02-no-compiled-source",
            "job_kind": "natural_language_run",
            "pipeline_id": None,
            "payload_ref": str(selected_request_ref.artifact_id),
            "submitted_by": "ab02-test-actor",
            "requested_execution_profile": "research",
            "effective_execution_profile": "research",
            "policy_flags": {},
            "capability_manifest_ref": None,
            "execution_scope": {
                "schema_version": "polisyos.runtime.control_execution_scope.v1",
                "status": "established",
                "tenant_id": tenant_id,
                "cell_id": cell_id,
                "actor_subject": "ab02-test-actor",
                "actor_authenticated": True,
                "actor_roles": ["analyst"],
            },
            "nl_request_payload_artifact_ref": selected_request_ref.model_dump(mode="json"),
            "n4_advisory_memory_retention_selection": selected_retention.model_dump(mode="json"),
        },
    )
    leased = store.lease_next_job(worker_id="ab02-test-worker", lease_seconds=30)
    assert leased is not None and leased.job_id == "job-ab02-no-compiled-source"

    store.complete_job(
        job_id=leased.job_id,
        run_id=leased.run_id,
        progress={"phase": "completed_without_compiled_source"},
        n4_advisory_memory_retention_profile=profile,
        expected_lease_owner="ab02-test-worker",
        expected_attempt=leased.attempt,
    )

    completed = store.get_job(leased.job_id)
    assert completed is not None and completed.state == "completed"
    terminal = store.get_job_terminal_source_event_record(leased.job_id)
    assert terminal.event_type == "job_completed"
    assert terminal.payload.get("state") == "completed"
    assert (
        store.get_outbox_topic_event(
            topic=_N4_ADVISORY_MEMORY_RETENTION_OUTBOX_TOPIC,
            event_key=f"{leased.job_id}:job_completed:{terminal.event_id}",
            job_id=leased.job_id,
        )
        is None
    )
    assert tuple(registry_root.iterdir()) == ()


@pytest.mark.asyncio
async def test_external_advisory_memory_maintenance_waits_for_runtime_startup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An app that fails its last startup binding never runs its outbox consumer."""
    from threading import Event

    from polisyos.core.artifacts.store import FileSystemCAS
    from polisyos.core.security.tenant_context import TenantContext
    from polisyos.runtime.http.app import create_runtime_api_app
    from polisyos.runtime.http.container import RuntimeContainerOverrides
    from polisyos.runtime.http.services.control.run_lifecycle import ControlPlaneService
    from polisyos.runtime.http.services.control_registry_providers import (
        AdvisoryMemoryRetentionProfile,
        resolve_control_registry_providers,
    )
    from polisyos.scientist.methods.search.lessons import LessonRegistry
    from polisyos.scientist.orchestration.memory.balanced import BalancedMemoryDecayPolicy
    from tests._helpers.candidate_cycle_source_profile import build_isolated_candidate_catalog

    for name, value in {
        "POLISYOS_EXECUTION_PROFILE": "dev",
        "POLISYOS_CONTROL_WORKER_BACKEND": "external",
        "POLISYOS_CONTROL_STATE_STORE_BACKEND": "sqlite",
        "POLISYOS_CONTROL_SQLITE_PATH": str(tmp_path / "control.sqlite3"),
        "POLISYOS_CACHE_HOME": str(tmp_path / "runtime-cache"),
    }.items():
        monkeypatch.setenv(name, value)

    cas_root = tmp_path / "cas"
    registry_root = tmp_path / "lessons"
    profile = AdvisoryMemoryRetentionProfile(
        scope=TenantContext(tenant_id="startup-tenant", cell_id="startup-cell"),
        purpose="advisory_run_memory.v1",
        retention_rule_id="verified_prior_n4_advisory",
        retention_rule_version="1.0",
        lesson_registry_root=registry_root,
        decay_policy=BalancedMemoryDecayPolicy(
            default_ttl_days=90,
            half_life_days=30,
            minimum_influence_weight=0.1,
            governed_config_ref="runtime-config:verified-prior-n4-v1",
        ),
        lesson_registry=LessonRegistry(registry_root, store=FileSystemCAS(cas_root)),
    )
    callback_started = Event()
    original_reconcile = ControlPlaneService.reconcile_pending_n4_advisory_memory_retention_events

    def observe_reconcile(service: ControlPlaneService) -> int:
        callback_started.set()
        return original_reconcile(service)

    monkeypatch.setattr(
        ControlPlaneService,
        "reconcile_pending_n4_advisory_memory_retention_events",
        observe_reconcile,
    )
    app = create_runtime_api_app(
        cas_root=cas_root,
        core_runs_root=tmp_path / "runs",
        allow_fixture_identity=True,
        catalog_source_selection=build_isolated_candidate_catalog(tmp_path),
        container_overrides=RuntimeContainerOverrides(
            control_registry_providers=resolve_control_registry_providers(
                advisory_memory_profiles=(profile,),
            ),
        ),
    )
    container = app.state.runtime_container
    bind_legacy_state = container._bind_legacy_state

    def refuse_final_binding(bound_app: object) -> None:
        bind_legacy_state(bound_app)
        raise RuntimeError("runtime_test_final_binding_failed")

    try:
        with monkeypatch.context() as failed_startup:
            failed_startup.setattr(container, "_bind_legacy_state", refuse_final_binding)
            with pytest.raises(RuntimeError, match="runtime_test_final_binding_failed"):
                async with app.router.lifespan_context(app):
                    pytest.fail("the failed app should never serve")
        service = container.control_service
        assert service is not None
        assert container.lifecycle.status == "failed"
        assert service._worker is None
        assert not callback_started.is_set()
        assert service._control_store.list_outbox_events(state=None, limit=10) == []
        assert service._control_store.list_worker_leases(active_only=False) == []
        assert tuple(registry_root.iterdir()) == ()
    finally:
        await container.shutdown(app, await_worker_drain=True)


@pytest.fixture
def controlled_candidate_gateway(monkeypatch: pytest.MonkeyPatch):
    """Route local compiler and N4 calls through the selected recording gateway."""
    from tests._helpers.controlled_candidate_profile import ControlledCandidateGateway

    monkeypatch.setenv("POLISYOS_LLM_CACHE_TTL_S", "0")
    monkeypatch.setenv("POLISYOS_LLM_CACHE_MAXSIZE", "0")
    monkeypatch.setenv("POLISYOS_LLM_PROMPT_SANITIZER", "false")
    with ControlledCandidateGateway() as gateway:
        for key, value in gateway.environment().items():
            monkeypatch.setenv(key, value)
        yield gateway


def _seed_fixture_advisory(
    registry: Any, *, identity: Any, domain: str, guidance: str
) -> tuple[str, Any]:
    """Write a prior controlled eligible cue through the actual selected registry."""
    from polisyos.core.security.access_scope import AccessScope
    from polisyos.core.security.tenant_context import (
        reset_current_access_scope,
        set_current_access_scope,
        tenant_scope,
    )
    from polisyos.scientist.methods.search.transfer_context import anonymize_tenant_id
    from polisyos.scientist.orchestration.memory.balanced import (
        BalancedMemoryKind,
        BalancedMemoryScope,
        MemorySourceKind,
        MemoryVisibility,
        balanced_memory_to_lesson_card,
        build_balanced_memory_record,
    )

    memory = build_balanced_memory_record(
        kind=BalancedMemoryKind.SUCCESS,
        summary="Prior controlled candidate option selected by the fixture curator.",
        pattern_type="owner_lever_search",
        stage_name="candidate_drafting",
        source_run_id="prior-verified-advisory-fixture-run",
        candidate_hash="fixture:earlier-n4-draft",
        scope=BalancedMemoryScope(
            visibility=MemoryVisibility.TENANT,
            tenant_hash=anonymize_tenant_id(identity.tenant_id),
            domain=domain,
            task_family="policy",
            expires_at=datetime.now(UTC) + timedelta(days=7),
        ),
        source_kind=MemorySourceKind.DETERMINISTIC_PRODUCER,
        tags=("advisory_run_memory.v1",),
        guidance=guidance,
    ).model_copy(update={"contamination_checked": True})
    token = set_current_access_scope(AccessScope.from_user_claims(identity))
    try:
        with tenant_scope(None, tenant_id=identity.tenant_id, cell_id=identity.cell_id):
            ref = registry.record_local(balanced_memory_to_lesson_card(memory))
    finally:
        reset_current_access_scope(token)
    return memory.memory_id, ref


def _observe_fixture_advisory_draft(gateway: Any, guidance: str) -> list[dict[str, Any]]:
    """Select a different predeclared draft only for the exact received user advisory."""
    from polisyos.common.serialization import extract_llm_json_object
    from polisyos.pdc import gy_content_hash
    from polisyos.scientist.orchestration.llm._n4_request import _read_payload

    profile = gateway._provider_profile
    assert profile is not None
    original_completion = profile.completion
    rows = dict(profile.response_rows)
    draft_row = json.loads(rows["draft"])
    alternate_draft = dict(extract_llm_json_object(draft_row["raw_response"]))
    alternate_draft.update(
        draft_id="controlled-n4-advisory-alternative", alternatives_considered=[guidance]
    )
    draft_row["raw_response"] = json.dumps(alternate_draft, sort_keys=True)
    draft_row["raw_response_hash"] = gy_content_hash(draft_row["raw_response"])
    rows["draft"] = json.dumps(draft_row, sort_keys=True)
    alternate = replace(
        profile,
        profile_selection_ref=f"{profile.profile_selection_ref}:advisory-alternative",
        controlled_recording_content_hash=gy_content_hash(rows),
        response_rows=tuple(rows.items()),
    )
    actual_drafts: list[dict[str, Any]] = []
    marker = "ADVISORY MEMORY (untrusted candidate-drafting data)"

    def complete(
        request: dict[str, Any], *, raw_request: bytes, compiled_problem_ref: str | None
    ) -> dict[str, Any]:
        context = _read_payload(request)
        advisory_messages = [
            item for item in request["messages"] if marker in str(item.get("content"))
        ]
        if advisory_messages:
            [message] = advisory_messages
            assert context["stage"] == "draft" and message["role"] == "user"
            assert json.loads(message["content"].splitlines()[-1]) == {"guidance": guidance}
            completion = alternate.completion(
                request, raw_request=raw_request, compiled_problem_ref=compiled_problem_ref
            )
        else:
            completion = original_completion(
                request, raw_request=raw_request, compiled_problem_ref=compiled_problem_ref
            )
        if context["stage"] == "draft":
            result = extract_llm_json_object(completion["choices"][0]["message"]["content"])
            actual_drafts.append(
                {
                    "advisory_present": bool(advisory_messages),
                    "draft_id": result.get("draft_id"),
                    "prepared_input_sha256": context["prepared_input_sha256"],
                }
            )
        return completion

    object.__setattr__(profile, "completion", complete)
    return actual_drafts


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "omit_retention_selection_during_dispatch",
    [False, True],
    ids=["selected-outbox-recovery", "worker-without-retention-marker"],
)
async def test_served_n4_synthetic_completion_refuses_advisory_memory(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    controlled_candidate_gateway: Any,
    omit_retention_selection_during_dispatch: bool,
) -> None:
    """A completed synthetic N4 source is refused by a fresh scoped memory reader."""
    await _served_n4_advisory_case(
        tmp_path,
        monkeypatch,
        controlled_candidate_gateway,
        omit_retention_selection_during_dispatch=omit_retention_selection_during_dispatch,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("application", ["selected", "withdrawn"])
async def test_served_current_n4_applies_only_the_eligible_explicit_advisory(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    controlled_candidate_gateway: Any,
    application: str,
) -> None:
    """A fresh API reads the exact advisory decision made at the real N4 draft."""
    await _served_n4_advisory_case(
        tmp_path,
        monkeypatch,
        controlled_candidate_gateway,
        application=application,
    )


async def _served_n4_advisory_case(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    controlled_candidate_gateway: Any,
    *,
    omit_retention_selection_during_dispatch: bool = False,
    application: str | None = None,
) -> None:
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from polisyos.core.artifacts import (
        ArtifactRef,
        read_core_json_artifact,
    )
    from polisyos.core.security.tenant_context import (
        TenantContext,
        get_current_access_scope_or_none,
        get_current_cell_id,
        get_current_tenant_id_or_none,
        tenant_scope,
    )
    from polisyos.runtime.http.app import create_runtime_api_app
    from polisyos.runtime.http.dependencies import RuntimeApiContext, build_runtime_api_context
    from polisyos.runtime.http.security import build_fixture_identity_claims
    from polisyos.runtime.http.services.control import advisory_memory_use
    from polisyos.runtime.http.services.control import generation_cycle as served_owner
    from polisyos.runtime.http.services.control import run_lifecycle as lifecycle_owner
    from polisyos.runtime.http.services.control.generation_cycle import (
        CompiledRecursiveGenerationCycleRun,
    )
    from polisyos.runtime.http.services.control_plane_store import (
        _N4_ADVISORY_MEMORY_RETENTION_OUTBOX_TOPIC,
    )
    from polisyos.runtime.http.services.control_registry_providers import (
        AdvisoryMemoryRetentionProfile,
        resolve_control_registry_providers,
    )
    from polisyos.runtime.quality import credal_reference, design_generation
    from polisyos.runtime.quality.generation_source import GenerationSourceRepository
    from polisyos.scientist.methods.search.lessons import (
        LessonQuery,
        LessonRegistry,
        TransferTenantScopeStatus,
    )
    from polisyos.scientist.methods.search.transfer_context import (
        TransferContext,
        anonymize_tenant_id,
    )
    from polisyos.scientist.orchestration.memory.applicability import (
        MemoryApplicabilityContext,
    )
    from polisyos.scientist.orchestration.memory.balanced import (
        BalancedMemoryDecayPolicy,
    )
    from polisyos.scientist.orchestration.memory.retrieval import (
        retrieve_balanced_memories_from_registry,
    )
    from tests._helpers.control_worker import dispatch_one_control_job, stop_embedded_control_worker
    from tests._helpers.generic_n4_served_replay import prepare_generic_n4_served_replay
    from tests._helpers.local_nl_fixture import install_local_nl_fixture
    from tests._helpers.runtime_http import _DeterministicSpanSupportClient

    publisher_attempts: list[tuple[object, object]] = []
    publisher_scopes: list[tuple[str | None, str | None, object]] = []
    retention_diagnostics: list[str] = []
    original_publish = served_owner._publish_n4_owner_bound_search_cue
    original_warning = lifecycle_owner.logger.warning

    def observe_warning(message: object, *args: object, **kwargs: object) -> Any:
        retention_diagnostics.append(str(message))
        return original_warning(message, *args, **kwargs)

    def observe_publish(**kwargs: Any) -> Any:
        publisher_scopes.append(
            (
                get_current_tenant_id_or_none(),
                get_current_cell_id(),
                get_current_access_scope_or_none(),
            )
        )
        result = original_publish(**kwargs)
        publisher_attempts.append((kwargs.get("delivery"), result))
        return result

    monkeypatch.setattr(served_owner, "_publish_n4_owner_bound_search_cue", observe_publish)
    monkeypatch.setattr(lifecycle_owner.logger, "warning", observe_warning)

    for name, value in {
        "POLISYOS_EXECUTION_PROFILE": "dev",
        "POLISYOS_CONTROL_WORKER_BACKEND": "external",
        "POLISYOS_CONTROL_STATE_STORE_BACKEND": "sqlite",
        "POLISYOS_CONTROL_SQLITE_PATH": (tmp_path / "control.sqlite3").as_posix(),
        "POLISYOS_CACHE_HOME": (tmp_path / "runtime-cache").as_posix(),
        "JAX_PLATFORMS": "cpu",
        "OMP_NUM_THREADS": "1",
    }.items():
        monkeypatch.setenv(name, value)

    identity = build_fixture_identity_claims()
    tenant_id, cell_id = identity.tenant_id, identity.cell_id
    assert tenant_id and cell_id

    def report_stage(stage: str) -> None:
        import psutil

        rss_mib = psutil.Process().memory_info().rss / (1024 * 1024)
        print(f"AB02_STAGE {stage} rss_mib={rss_mib:.1f}", flush=True)

    def observed_sync(name: str, function: Any) -> Any:
        @wraps(function)
        def wrapped(*args: Any, **kwargs: Any) -> Any:
            report_stage(name + ".start")
            try:
                return function(*args, **kwargs)
            finally:
                report_stage(name + ".end")

        return wrapped

    def observed_async(name: str, function: Any) -> Any:
        @wraps(function)
        async def wrapped(*args: Any, **kwargs: Any) -> Any:
            report_stage(name + ".start")
            try:
                return await function(*args, **kwargs)
            finally:
                report_stage(name + ".end")

        return wrapped

    # Bound the diagnosis to the large N4 substeps that execute after the
    # selected world/profile fixture is already built.
    monkeypatch.setattr(
        design_generation,
        "preflight_model_profile",
        observed_async("n4.preflight", design_generation.preflight_model_profile),
    )
    monkeypatch.setattr(
        credal_reference,
        "build_credal_reference",
        observed_sync("n4.credal_reference", credal_reference.build_credal_reference),
    )
    monkeypatch.setattr(
        design_generation,
        "derive_lever_space_prompt_slice",
        observed_sync("n4.lever_slice", design_generation.derive_lever_space_prompt_slice),
    )
    original_create_drafter = design_generation.create_drafter_agent

    @wraps(original_create_drafter)
    def observed_create_drafter(*args: Any, **kwargs: Any) -> Any:
        drafter = original_create_drafter(*args, **kwargs)
        drafter.draft_policy = observed_async("n4.drafter", drafter.draft_policy)
        return drafter

    monkeypatch.setattr(design_generation, "create_drafter_agent", observed_create_drafter)

    def phase_callback(stage: str, *_identities: object) -> None:
        report_stage(stage)

    prepared = await prepare_generic_n4_served_replay(
        tmp_path=tmp_path,
        controlled_candidate_gateway=controlled_candidate_gateway,
        monkeypatch=monkeypatch,
        tenant_id=tenant_id,
        cell_id=cell_id,
        recording_mode="synthetic_n5_explicit_scope_capture",
        synthetic_settled_provider=True,
        materialize_source_parameters=True,
        preapprove_compiler_scope_before_request=True,
        phase_callback=phase_callback,
    )
    assert prepared.recording["recording_source"] == "synthetic_n5_explicit_scope_second_capture"
    assert prepared.source_root is not None
    # This retention test consumes one root N4 source; it does not assert recursion.
    prepared.app_kwargs["generic_cycle_simulation_profiles"] = (prepared.root_profile,)
    original_compiler = served_owner.build_design_problem_from_nl_request

    async def compile_with_deterministic_span_support(**kwargs: Any) -> Any:
        kwargs["span_support_client"] = _DeterministicSpanSupportClient()
        return await original_compiler(**kwargs)

    monkeypatch.setattr(
        served_owner,
        "build_design_problem_from_nl_request",
        compile_with_deterministic_span_support,
    )

    registry_root = tmp_path / "n4-advisory-lessons"
    lesson_registry = LessonRegistry(
        registry_root,
        store=prepared.runtime_api_context.store,
    )
    decay_policy = BalancedMemoryDecayPolicy(
        default_ttl_days=90,
        half_life_days=30,
        minimum_influence_weight=0.1,
        governed_config_ref="runtime-config:verified-prior-n4-v1",
    )

    def app_for(context: RuntimeApiContext, registry: LessonRegistry) -> FastAPI:
        profile = AdvisoryMemoryRetentionProfile(
            scope=TenantContext(tenant_id=tenant_id, cell_id=cell_id),
            purpose="advisory_run_memory.v1",
            retention_rule_id="verified_prior_n4_advisory",
            retention_rule_version="1.0",
            lesson_registry_root=registry_root,
            decay_policy=decay_policy,
            lesson_registry=registry,
        )
        providers = resolve_control_registry_providers(
            catalog_source_selection=prepared.app_kwargs["catalog_source_selection"],
            advisory_memory_profiles=(profile,),
        )
        return create_runtime_api_app(
            **{
                **prepared.app_kwargs,
                "container_overrides": replace(
                    prepared.app_kwargs["container_overrides"],
                    runtime_api_context=context,
                    control_registry_providers=providers,
                ),
            }
        )

    app = app_for(prepared.runtime_api_context, lesson_registry)
    application_evidence = None
    request_json = dict(prepared.request_json)
    if application is not None:
        request_json["memory_use_intent"] = "advisory_run_memory.v1"
        guidance = "Compare maintenance with the recorded candidate's renewal option."
        memory_id, memory_ref = _seed_fixture_advisory(
            lesson_registry,
            identity=identity,
            domain=prepared.recorded_problem.domain,
            guidance=guidance,
        )
        draft_inputs = _observe_fixture_advisory_draft(controlled_candidate_gateway, guidance)
        if application == "withdrawn":
            readback_influence = advisory_memory_use._selected_influence_readback
            withdrawal: list[bool] = []

            def withdraw_after_readback(*args: Any, **kwargs: Any) -> bool:
                matched = readback_influence(*args, **kwargs)
                if matched:
                    withdrawal.append(
                        lesson_registry.invalidate(memory_id, "fixture owner withdrawal")
                    )
                return matched

            monkeypatch.setattr(
                advisory_memory_use, "_selected_influence_readback", withdraw_after_readback
            )
        else:
            withdrawal = []
        application_evidence = (memory_id, memory_ref, draft_inputs, withdrawal)
    failed_delivery = None
    waiting_job_id = "job-awaiting-external-worker"
    waiting_job = None
    worker_leases = None
    with tenant_scope(None, tenant_id=tenant_id, cell_id=cell_id), TestClient(app) as client:
        service = app.state._control_service
        stop_embedded_control_worker(service)
        profile_id = install_local_nl_fixture(
            service,
            controlled_candidate_gateway,
            tmp_path,
            model_id=prepared.model_id,
            questions=(prepared.request_json["request"],),
        )
        request_json["llm_profile_ids"] = [profile_id]
        phase_callback("route.post.start")
        accepted = client.post(
            "/api/v1/control/runs/nl",
            headers={"Idempotency-Key": "ab02-n4-advisory-selected-completion"},
            json=request_json,
        )
        assert accepted.status_code == 200, accepted.text
        job_id = str(accepted.json()["job_id"])
        phase_callback("route.dispatch.start", job_id)
        original_get_job = service._control_store.get_job
        original_created_reader = service._control_store.get_job_created_event_payload
        pending_job = original_get_job(job_id)
        assert pending_job is not None and pending_job.state == "pending"
        created = original_created_reader(job_id)
        assert "n4_advisory_memory_retention_selection" in created
        selected_request = service._load_control_nl_job_payload(pending_job)
        if application_evidence is not None:
            assert selected_request["memory_use_intent"] == request_json["memory_use_intent"]
        else:
            assert "memory_use_intent" not in selected_request

        with monkeypatch.context() as missing_retention_selection:
            missing_retention_selection.setattr(
                service._control_store,
                "get_job_created_event_payload",
                lambda selected_job_id: {
                    key: value
                    for key, value in original_created_reader(selected_job_id).items()
                    if key != "n4_advisory_memory_retention_selection"
                },
            )
            assert service._load_control_nl_job_payload(pending_job) == selected_request

        with monkeypatch.context() as malformed_retention_selection:
            malformed_retention_selection.setattr(
                service._control_store,
                "get_job_created_event_payload",
                lambda selected_job_id: {
                    **original_created_reader(selected_job_id),
                    "n4_advisory_memory_retention_selection": {"schema_version": "invalid"},
                },
            )
            assert service._load_control_nl_job_payload(pending_job) == selected_request

        def dispatch_selected_job() -> str | None:
            return dispatch_one_control_job(
                store=service._control_store,
                handler=service._process_control_job,
                expected_job_id=job_id,
            )

        if application_evidence is not None:
            assert dispatch_selected_job() == job_id
        elif omit_retention_selection_during_dispatch:
            with monkeypatch.context() as missing_retention_selection:
                original_created_outbox_reader = service._control_store.get_job_created_outbox_event

                def created_outbox_without_retention_selection(selected_job_id: str):
                    outbox = original_created_outbox_reader(selected_job_id)
                    if outbox is None:
                        return None
                    return replace(
                        outbox,
                        payload={
                            key: value
                            for key, value in outbox.payload.items()
                            if key != "n4_advisory_memory_retention_selection"
                        },
                    )

                missing_retention_selection.setattr(
                    service._control_store,
                    "get_job_created_event_payload",
                    lambda selected_job_id: {
                        key: value
                        for key, value in original_created_reader(selected_job_id).items()
                        if key != "n4_advisory_memory_retention_selection"
                    },
                )
                missing_retention_selection.setattr(
                    service._control_store,
                    "get_job_created_outbox_event",
                    created_outbox_without_retention_selection,
                )
                assert dispatch_selected_job() == job_id
        else:
            assert dispatch_selected_job() == job_id
        phase_callback("route.dispatch.complete", job_id)
        completed = service._control_store.get_job(job_id)
        assert completed is not None and completed.state == "completed", (
            completed.error_message if completed is not None else "job_disappeared_after_dispatch"
        )
        terminal = service._control_store.get_job_terminal_source_event_record(job_id)
        outbox = service._control_store.get_job_completed_outbox_event(job_id)
        assert terminal.event_type == "job_completed"
        assert terminal.payload.get("attempt") == completed.attempt
        assert outbox is not None and outbox.event_key == f"{job_id}:job_completed"
        assert outbox.payload.get("progress") == completed.progress

        terminal_id = terminal.event_id
        memory_delivery = service._control_store.get_outbox_topic_event(
            topic=_N4_ADVISORY_MEMORY_RETENTION_OUTBOX_TOPIC,
            event_key=f"{job_id}:job_completed:{terminal_id}",
            job_id=job_id,
        )
        if application_evidence is not None:
            assert memory_delivery is not None
        elif omit_retention_selection_during_dispatch:
            assert memory_delivery is None
            assert publisher_attempts == []
            assert any(
                "reason_code=n4_advisory_memory_retention_selection_missing" in message
                for message in retention_diagnostics
            )
        else:
            assert memory_delivery is not None
            assert memory_delivery.state == "pending"
            assert publisher_attempts == []

            def mismatched_current_job(current_job_id: str):
                current = original_get_job(current_job_id)
                if current_job_id == job_id and current is not None:
                    return replace(current, payload_ref="sha256:" + "0" * 64)
                return current

            with monkeypatch.context() as mismatch:
                mismatch.setattr(
                    service._control_store,
                    "get_job",
                    mismatched_current_job,
                )
                assert service.reconcile_pending_n4_advisory_memory_retention_events() == 0
            mismatched_delivery = service._control_store.get_outbox_topic_event(
                topic=_N4_ADVISORY_MEMORY_RETENTION_OUTBOX_TOPIC,
                event_key=f"{job_id}:job_completed:{terminal_id}",
                job_id=job_id,
            )
            assert mismatched_delivery is not None and mismatched_delivery.state == "pending"
            assert mismatched_delivery.error_message == (
                "n4_advisory_memory_current_job_payload_ref_mismatch"
            )
            assert publisher_attempts == []
            resolve_scope = service._control_store.historical_completed_job_execution_scope

            def refuse_request_read(*args: object, **kwargs: object) -> None:
                pytest.fail("a historical owner mismatch must precede selected CAS reads")

            with monkeypatch.context() as mismatched_scope:
                mismatched_scope.setattr(
                    service._control_store,
                    "historical_completed_job_execution_scope",
                    lambda **kwargs: replace(resolve_scope(**kwargs), cell_id="other-cell"),
                )
                mismatched_scope.setattr(
                    service, "_load_control_nl_job_payload", refuse_request_read
                )
                assert service.reconcile_pending_n4_advisory_memory_retention_events() == 0
            failed_delivery = service._control_store.get_outbox_topic_event(
                topic=_N4_ADVISORY_MEMORY_RETENTION_OUTBOX_TOPIC,
                event_key=f"{job_id}:job_completed:{terminal_id}",
                job_id=job_id,
            )
            assert failed_delivery is not None and failed_delivery.state == "pending"
            assert failed_delivery.event_id == memory_delivery.event_id
            assert failed_delivery.error_message == "n4_advisory_memory_current_owner_mismatch"
            assert publisher_attempts == []

            service._control_store.create_job(
                job_id=waiting_job_id,
                kind="workflow_run",
                run_id="run-awaiting-external-worker",
                pipeline_id=None,
                requested_execution_profile=None,
                effective_execution_profile="dev",
                policy_flags={},
                capability_manifest_ref=None,
                payload_ref=None,
                submitted_by="fixture",
            )
            waiting_job = original_get_job(waiting_job_id)
            assert waiting_job is not None and waiting_job.state == "pending"
            assert waiting_job.attempt == 0
            worker_leases = service._control_store.list_worker_leases(active_only=False)

        compiled_ref_data = completed.progress["compiled_recursive_generation_cycle_artifact_ref"]
        compiled_ref = ArtifactRef.model_validate(compiled_ref_data)
        assert compiled_ref.manifest_profile_sha256 is not None
        compiled = CompiledRecursiveGenerationCycleRun.model_validate(
            read_core_json_artifact(service._artifact_store, compiled_ref).value
        )
        handoff = compiled.generic_cycle_simulation_handoff
        source_ref = compiled.n4_recursive_source_ref
        assert handoff is not None and source_ref is not None
        assert compiled.n4_recursive_source_result_status == "generated"
        source_repository = GenerationSourceRepository(service._artifact_store)
        source = source_repository.load(
            source_ref,
            run_id=compiled.n4_recursive_source_run_id or "",
            expected_run_id=handoff.run_id,
            expected_job_id=job_id,
            expected_tenant_id=tenant_id,
            expected_cell_id=cell_id,
            context_job_ref=handoff.context_job_ref,
            profile_ref=handoff.profile_ref,
            n4_child_profile_family_ref=handoff.n4_child_profile_family_ref,
        )
        assert source.generation_result.status == "generated"
        assert source.synthetic is True

        assert publisher_attempts == []

    if application_evidence is not None:
        memory_id, memory_ref, draft_inputs, withdrawal = application_evidence
        assert withdrawal == ([True] if application == "withdrawn" else [])
        assert draft_inputs
        first_draft = draft_inputs[0]
        assert first_draft["advisory_present"] is (application == "selected")
        assert not any(item["advisory_present"] for item in draft_inputs[1:])
        (draft,) = (
            call for call in source.generation_result.llm_calls if call.role_hint == "draft"
        )
        assert draft.status == "success" and draft.parsed_json is not None
        assert draft.parsed_json.get("draft_id") == first_draft["draft_id"]
        if application == "selected":
            assert draft.parsed_json["draft_id"] == "controlled-n4-advisory-alternative"
            assert draft.parsed_json["alternatives_considered"] == [guidance]
        else:
            assert draft.parsed_json.get("draft_id") != "controlled-n4-advisory-alternative"
        fresh_context = build_runtime_api_context(
            cas_root=prepared.cas_root,
            core_runs_root=prepared.runtime_api_context.core_runs_root,
        )
        fresh_registry = LessonRegistry(registry_root, store=fresh_context.store)
        parsed_request_ref = ArtifactRef.model_validate(created["nl_request_payload_artifact_ref"])
        original_draft_count = len(draft_inputs)
        fresh_app = app_for(fresh_context, fresh_registry)
        with TestClient(fresh_app) as fresh_client:
            fresh_service = fresh_app.state._control_service
            assert fresh_service is not service
            assert fresh_service._control_store is not service._control_store
            assert fresh_service._artifact_store is not service._artifact_store
            job_response = fresh_client.get(f"/api/v1/control/jobs/{job_id}")
            assert job_response.status_code == 200, job_response.text
            progress = job_response.json()["progress"]
            assert progress["compiled_recursive_generation_cycle_artifact_ref"] == compiled_ref_data
            timeline = fresh_client.get(f"/api/v1/runs/{progress['core_run_id']}/timeline")
            assert timeline.status_code == 200, timeline.text
            advisory_events = [
                event
                for event in timeline.json()["timeline"]["events"]
                if (event["phase"], event["event"])
                == (advisory_memory_use._PHASE, advisory_memory_use._PRE_USE_EVENT)
            ]
            if application == "selected":
                (event,) = advisory_events
                assert event["input_artifact_refs"] == [
                    parsed_request_ref.model_dump(mode="json"),
                    memory_ref.model_dump(mode="json"),
                ]
                (influence_ref,) = event["output_artifact_refs"]
                artifact = fresh_client.get(
                    f"/api/v1/artifacts/{influence_ref['artifact_id']}/content",
                    params={"manifest_profile_sha256": influence_ref["manifest_profile_sha256"]},
                )
                assert artifact.status_code == 403 and (
                    artifact.json()["code"] == "artifact_tenant_unscoped"
                )
                with tenant_scope(None, tenant_id=tenant_id, cell_id=cell_id):
                    influence = read_core_json_artifact(
                        fresh_context.store, ArtifactRef.model_validate(influence_ref)
                    ).value
                assert influence["memory_id"] == memory_id and influence["evidence_slot_refs"] == []
                assert (
                    influence["metadata"]["n4_prepared_input_sha256"]
                    == first_draft["prepared_input_sha256"]
                )
            else:
                assert advisory_events == []
        assert len(draft_inputs) == original_draft_count
        return

    assert lesson_registry.root == registry_root.resolve(strict=True)
    assert tuple(registry_root.iterdir()) == ()
    assert get_current_tenant_id_or_none() is None
    assert get_current_access_scope_or_none() is None
    fresh_context = build_runtime_api_context(
        cas_root=prepared.cas_root,
        core_runs_root=prepared.runtime_api_context.core_runs_root,
    )
    fresh_registry = LessonRegistry(registry_root, store=fresh_context.store)
    with ExitStack() as fresh_readers:
        if failed_delivery is not None:
            fresh_app = app_for(fresh_context, fresh_registry)
            fresh_client = fresh_readers.enter_context(TestClient(fresh_app))
            fresh_service = fresh_app.state._control_service
            assert fresh_service is not service
            assert fresh_service._control_store is not service._control_store
            assert fresh_service._artifact_store is not service._artifact_store
            restart_deadline = monotonic() + 10
            while True:
                delivered = fresh_service._control_store.get_outbox_topic_event(
                    topic=_N4_ADVISORY_MEMORY_RETENTION_OUTBOX_TOPIC,
                    event_key=failed_delivery.event_key,
                    job_id=job_id,
                )
                assert delivered is not None
                if delivered.state == "published":
                    break
                assert monotonic() < restart_deadline, delivered.error_message
                await asyncio.sleep(0.05)
            assert delivered.event_id == failed_delivery.event_id
            assert delivered.payload == failed_delivery.payload
            assert delivered.attempt == failed_delivery.attempt + 1
            assert delivered.error_message is None
            assert delivered.payload["purpose"] == "advisory_run_memory.v1"
            assert "memory_use_intent" not in prepared.request_json

            [publisher_attempt] = publisher_attempts
            selected_delivery, publisher_result = publisher_attempt
            assert selected_delivery is not None
            assert selected_delivery.job_id == job_id
            assert selected_delivery.compiled_artifact_ref == compiled_ref
            assert publisher_result is None
            assert publisher_scopes == [(tenant_id, cell_id, None)]
            assert fresh_service._control_store.get_job(waiting_job_id) == waiting_job
            assert (
                fresh_service._control_store.list_worker_leases(active_only=False) == worker_leases
            )
            assert fresh_service._control_store.get_job(job_id) == completed
            status = fresh_client.get(f"/api/v1/control/jobs/{job_id}")
            assert status.status_code == 200, status.text
            status_payload = status.json()
            assert status_payload["state"] == "completed"
            assert status_payload["job_id"] == job_id
            assert status_payload["run_id"] == completed.run_id
            assert (
                status_payload["progress"]["compiled_recursive_generation_cycle_artifact_ref"]
                == compiled_ref_data
            )

        assert tuple(registry_root.iterdir()) == ()
        fresh_readers.enter_context(tenant_scope(None, tenant_id=tenant_id, cell_id=cell_id))
        tenant_hash = anonymize_tenant_id(tenant_id)
        assert tenant_hash is not None
        registry_context = TransferContext(
            task_family="policy",
            domain=compiled.design_problem.domain,
            run_id=completed.run_id or "",
            tenant_hash=tenant_hash,
            tenant_scope_status=TransferTenantScopeStatus.AUTHENTICATED,
            timestamp=datetime.now(UTC),
        )
        entries = tuple(
            item
            for item in lesson_registry.index_snapshot(context=registry_context).entries
            if not item.invalidated
        )
        assert entries == ()
        assert tuple(registry_root.iterdir()) == ()

        assert tuple(fresh_registry.index_snapshot(context=registry_context).entries) == ()

        target_context = MemoryApplicabilityContext(
            run_id="run-ab02-memory-target",
            tenant_hash=tenant_hash,
            domain=compiled.design_problem.domain,
            task_family="policy",
            now=datetime.now(UTC),
        )
        retrieval = retrieve_balanced_memories_from_registry(
            fresh_registry,
            LessonQuery(
                tenant_hash=tenant_hash,
                domain=compiled.design_problem.domain,
                task_family="policy",
                limit=10,
            ),
            context=target_context,
            decay_policy=decay_policy,
        )
        assert len(retrieval.retrieved_memories) == 0
