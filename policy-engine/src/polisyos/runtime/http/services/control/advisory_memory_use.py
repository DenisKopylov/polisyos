"""Prepare and commit one Runtime-owned advisory for the current N4 draft."""

from __future__ import annotations

import hashlib
import json
from datetime import UTC, datetime
from typing import TYPE_CHECKING

from polisyos.core.artifacts import ArtifactRef, FileSystemCAS, load_core_json_artifact
from polisyos.core.security import TenantContext
from polisyos.runtime.http.resilience import (
    _require_runtime_filesystem_guard,
    run_guarded_dependency_operation,
)
from polisyos.runtime.http.services.control_plane_store import ControlJobLeaseLostError
from polisyos.runtime.quality.design_generation import _N4FirstDraftAdvisory
from polisyos.scientist import (
    TransferScopeRefusedError,
    prepare_verified_memory_advisory,
    select_nl_advisory_memory,
    verify_memory_advisory_source,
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
        if not FileSystemCAS.has_scoped_read_owner(
            backend, tenant_id=request.tenant_id, cell_id=request.cell_id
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

        def require_selected_profile() -> None:
            require_current()
            if registry_providers.advisory_memory_profile_for(selector) is not profile:
                raise ValueError("advisory_memory_selected_profile_changed")
            require_cas_owner()

        try:
            selection = select_nl_advisory_memory(
                run,
                request=request,
                registry=profile.lesson_registry,
                registry_root=profile.lesson_registry_root,
                domain=domain,
                decay_policy=profile.decay_policy,
                require_current=require_selected_profile,
                application_at=now,
            )
        except (KeyError, OSError, TransferScopeRefusedError, ValueError):
            require_current()
            return None
        if selection is None:
            return None
        admission, source = selection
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
