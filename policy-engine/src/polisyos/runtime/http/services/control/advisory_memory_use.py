"""Prepare and commit one Runtime-owned advisory for the current N4 draft."""

from __future__ import annotations

import hashlib
import json
from datetime import UTC, datetime
from typing import TYPE_CHECKING

from polisyos.core.artifacts import ArtifactRef, load_core_json_artifact
from polisyos.core.artifacts.store import (
    FileSystemCAS,
    _filesystem_read_owner_refusal,
    _stock_filesystem_enforcement_refusal,
)
from polisyos.core.security import TenantContext
from polisyos.runtime.http.resilience import (
    _require_runtime_filesystem_guard,
    run_guarded_dependency_operation,
)
from polisyos.runtime.http.services.control_plane_store import ControlJobLeaseLostError
from polisyos.runtime.quality.design_generation import _N4FirstDraftAdvisory
from polisyos.scientist.methods.search.lessons import LessonQuery
from polisyos.scientist.methods.search.transfer_context import (
    TransferScopeRefusedError,
    anonymize_tenant_id,
)
from polisyos.scientist.orchestration.memory.applicability import MemoryApplicabilityContext
from polisyos.scientist.orchestration.memory.authority import (
    MemoryUseAdmission,
    prepare_verified_memory_advisory,
    verify_memory_advisory_source,
)
from polisyos.scientist.orchestration.memory.retrieval import (
    retrieve_balanced_memories_from_registry,
)

if TYPE_CHECKING:
    from collections.abc import Callable

    from polisyos.core.artifacts import ArtifactStore
    from polisyos.core.llm import PreparedLLMInput
    from polisyos.runtime.http.services.control.job_nl_context import _ControlNLJobContext
    from polisyos.runtime.http.services.control_plane_store import ControlPlaneStore
    from polisyos.runtime.http.services.control_registry_providers import ControlRegistryProviders

_PHASE = "runtime.control.n4.advisory_memory"
_PRE_USE_EVENT = "ADVISORY_MEMORY_PRE_USE_COMMITTED"


def _n4_advisory_preparer(
    context: _ControlNLJobContext,
    *,
    domain: str,
    control_store: ControlPlaneStore,
    registry_providers: ControlRegistryProviders,
) -> Callable[[], _N4FirstDraftAdvisory | None] | None:
    """Provide the opt-in only for an initial eligible original generation."""

    request = context.advisory_memory_request
    run = context.core_run_context
    expected = context.admission
    if (
        request is None
        or run is None
        or expected.attempt != 1
        or not expected.matches_job_record(context.job)
        or run.run_manifest.control_job_id != request.control_job_id
        or run.run_manifest.run_id != context.core_run_id
        or (request.job_run_id, request.control_job_id)
        != (expected.job.run_id, expected.job.job_id)
        or (request.tenant_id, request.cell_id, request.actor_subject)
        != (expected.scope.tenant_id, expected.scope.cell_id, expected.scope.actor_subject)
        or expected.scope.status != "established"
        or expected.scope.actor_authenticated is not True
    ):
        return None

    def require_current() -> None:
        current = run_guarded_dependency_operation(
            control_store, lambda: control_store.verify_llm_producer_admission(expected=expected)
        )
        if not expected.same_execution_identity(current):
            raise ControlJobLeaseLostError("advisory_memory_job_admission_changed")

    selector = TenantContext(tenant_id=request.tenant_id, cell_id=request.cell_id)
    run_id = run.run_manifest.run_id
    request_ref = request.authorized_request_ref
    if str(request_ref.artifact_id) != expected.job.payload_ref:
        return None

    def require_cas_owner() -> None:
        backend = (
            run.store
            if type(run.store) is FileSystemCAS
            else _require_runtime_filesystem_guard(run.store).backend
        )
        if (
            _stock_filesystem_enforcement_refusal(backend) is not None
            or _filesystem_read_owner_refusal(
                backend, tenant_id=request.tenant_id, cell_id=request.cell_id
            )
            is not None
        ):
            raise ValueError("advisory_memory_cas_owner_not_established")

    def pre_use_committed() -> bool:
        return any(
            (record.phase, record.event) == (_PHASE, _PRE_USE_EVENT)
            for record in run._read_active_runtime_owner_trace()
        )

    def prepare() -> _N4FirstDraftAdvisory | None:
        require_current()
        profile = registry_providers.advisory_memory_profile_for(selector)
        if profile is None or profile.purpose != request.purpose:
            return None
        created = run_guarded_dependency_operation(
            control_store,
            lambda: control_store.get_job_created_event_payload(request.control_job_id),
        )
        if created.get("nl_request_payload_artifact_ref") != request_ref.model_dump(mode="json"):
            return None
        if pre_use_committed():
            return None

        now = datetime.now(UTC)
        applicability = MemoryApplicabilityContext(
            run_id=run_id,
            tenant_hash=anonymize_tenant_id(request.tenant_id),
            domain=domain,
            task_family="policy",
            now=now,
        )
        selection = MemoryUseAdmission(
            run_id=run_id,
            tenant_id=request.tenant_id,
            cell_id=request.cell_id,
            actor_subject=request.actor_subject,
            authorized_nl_request=request,
            authorized_request_ref=request_ref,
            applicability_context=applicability,
            no_memory_reason="no_applicable_advisory_memory",
        )

        def require_selected_profile() -> None:
            require_current()
            if registry_providers.advisory_memory_profile_for(selector) is not profile:
                raise ValueError("advisory_memory_selected_profile_changed")
            require_cas_owner()

        try:
            # This verifies the exact active input before a registry handle can
            # open, even when the applicability search will find nothing.
            verify_memory_advisory_source(
                run, run_id=run_id, workflow_id=None, admission=selection, application_at=now
            )
            registry = profile.lesson_registry
            read = registry._attach_advisory_read(
                run=run,
                request_ref=request_ref,
                root=profile.lesson_registry_root,
                domain=domain,
                require_current=require_selected_profile,
            )
            decay_policy = profile.decay_policy
            retrieval = retrieve_balanced_memories_from_registry(
                registry,
                LessonQuery(
                    task_family=applicability.task_family,
                    domain=domain,
                    tenant_hash=applicability.tenant_hash,
                    tags=[request.purpose],
                    as_of=now,
                ),
                context=applicability,
                decay_policy=decay_policy,
                limit=1,
                advisory_read=read,
            )
            if not retrieval.retrieved_memories:
                return None
            (selected,) = retrieval.retrieved_memories
            (event,) = (row for row in retrieval.events if row.action == "retrieved")
            admission = MemoryUseAdmission(
                run_id=run_id,
                tenant_id=request.tenant_id,
                cell_id=request.cell_id,
                actor_subject=request.actor_subject,
                authorized_nl_request=request,
                authorized_request_ref=request_ref,
                applicability_context=applicability,
                retrieval_registry=registry,
                selected_memory=selected,
                retrieval_event=event,
                advisory_read=read,
                advisory_decay_policy=decay_policy,
            )
            source = verify_memory_advisory_source(
                run, run_id=run_id, workflow_id=None, admission=admission, application_at=now
            )
        except (KeyError, OSError, TransferScopeRefusedError, ValueError):
            require_current()
            return None
        if source is None:
            return None
        guidance = source.memory.guidance or source.memory.summary

        def commit_use(handle: PreparedLLMInput) -> bool:
            require_current()
            if pre_use_committed():
                return False
            digest = hashlib.sha256(
                json.dumps(
                    handle.kwargs, sort_keys=True, separators=(",", ":"), allow_nan=False
                ).encode()
            ).hexdigest()
            try:
                prepared = prepare_verified_memory_advisory(
                    run,
                    run_id=run_id,
                    workflow_id=None,
                    admission=admission,
                    application_at=datetime.now(UTC),
                    n4_prepared_input_sha256=digest,
                )
            except (KeyError, OSError, TransferScopeRefusedError, ValueError):
                require_current()
                return False
            if (
                prepared is None
                or prepared.source.source_ref != source.source_ref
                or prepared.guidance != guidance
                or not _selected_influence_readback(
                    run.store,
                    prepared.influence_ref,
                    prepared.influence_record.model_dump(mode="json"),
                )
            ):
                return False
            with run._parent_state_transition_lease(run_scoped=False):
                if pre_use_committed():
                    return False
                try:
                    current_source = verify_memory_advisory_source(
                        run,
                        run_id=run_id,
                        workflow_id=None,
                        admission=admission,
                        application_at=datetime.now(UTC),
                    )
                except (KeyError, OSError, TransferScopeRefusedError, ValueError):
                    require_current()
                    return False
                if (
                    current_source is None
                    or current_source.source_ref != prepared.source.source_ref
                    or current_source.memory != prepared.source.memory
                ):
                    return False
                run.emit(
                    _PHASE,
                    _PRE_USE_EVENT,
                    inputs=[request_ref, source.source_ref],
                    outputs=[prepared.influence_ref],
                    metrics={"control_job_attempt": expected.attempt},
                )
            return True

        return _N4FirstDraftAdvisory(guidance, commit_use)

    return prepare


def _selected_influence_readback(
    store: ArtifactStore, ref: ArtifactRef, expected_payload: dict[str, object]
) -> bool:
    """Bind the actual prepared request to its scoped advisory-only artifact."""
    try:
        payload = load_core_json_artifact(store, ref)
    except (KeyError, OSError, ValueError):
        return False
    return payload == expected_payload
