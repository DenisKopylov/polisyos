"""Runtime authority records for memory influence in serious runs."""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, Literal
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field, model_validator

from polisyos.core.artifacts import (
    ArtifactRef,
    ArtifactWriteOptions,
    InputRef,
    SchemaInfo,
    artifact_ref_for_manifest,
    input_ref_from_artifact_ref,
    load_core_json_artifact,
    read_core_manifest_profile,
)
from polisyos.core.canon import CanonSpec
from polisyos.core.contracts import (
    MEMORY_FORBIDDEN_CURRENT_USES,
    MEMORY_FUTURE_AUTHORITY_USES,
    MEMORY_INFLUENCE_RECORD_KIND,
    MemoryInfluenceRecord,
    assert_memory_influence_not_claim_evidence,
    build_memory_influence_record,
)
from polisyos.scientist.methods.search.lessons import (
    LessonQuery,
    LessonRegistry,
    _AdvisoryLessonRead,
)
from polisyos.scientist.methods.search.transfer_context import (
    TransferContext,
    TransferTenantScopeStatus,
    anonymize_tenant_id,
)
from polisyos.scientist.orchestration.memory.applicability import MemoryApplicabilityContext
from polisyos.scientist.orchestration.memory.balanced import (
    BalancedMemoryApplicability,
    BalancedMemoryDecayPolicy,
    BalancedMemoryRecord,
    MemorySourceStatus,
    MemoryVisibility,
    balanced_memory_from_lesson_card,
    evaluate_balanced_memory_applicability,
)
from polisyos.scientist.orchestration.memory.contamination import (
    MemoryContaminationPolicy,
    detect_memory_contamination,
    lesson_payload_for_contamination,
)
from polisyos.scientist.orchestration.memory.contracts import ReflexiveMemoryEvent
from polisyos.scientist.orchestration.memory.retrieval import (
    BalancedMemoryRetrievedRecord,
    retrieve_balanced_memories_from_registry,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping, Sequence
    from pathlib import Path

    from polisyos.core.artifacts import ArtifactStore, ArtifactTenantContextInfo
    from polisyos.core.run.custody import RunCustodyOwner
    from polisyos.scientist.methods.search.lessons import LessonCard
    from polisyos.scientist.orchestration.engine.checkpoint import CheckpointPublicationBudget

MemoryAuthorityKind = Literal["no_memory_abstention", "memory_use_authority"]
_MEMORY_AUTHORITY_KIND = "scientist.memory_authority_record"
_MEMORY_AUTHORITY_SCHEMA = SchemaInfo(
    name="polisyos.scientist.orchestration.memory.MemoryAuthorityRecord", version="1.0"
)
_NL_MEMORY_REQUEST_KIND = "runtime.control_job_payload.natural_language_run"
_MEMORY_SOURCE_KIND = "scientist.search.lesson_card"


def _memory_influence_artifact_schema() -> SchemaInfo:
    """Return the wire schema used by both publication and replay."""
    return SchemaInfo(name="polisyos.runtime.quality.MemoryInfluenceRecord", version="1.0")


class AuthorizedNLAdvisoryMemoryRequest(BaseModel):
    """Authorized, pre-retrieval opt-in bound to one selected NL job request."""

    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    purpose: Literal["advisory_run_memory.v1"] = "advisory_run_memory.v1"
    control_job_id: str = Field(min_length=1)
    job_run_id: str = Field(min_length=1)
    tenant_id: str = Field(min_length=1)
    cell_id: str = Field(min_length=1)
    actor_subject: str = Field(min_length=1)
    authorized_request_ref: ArtifactRef

    @model_validator(mode="after")
    def _validate_selected_request(self) -> AuthorizedNLAdvisoryMemoryRequest:
        request_ref = self.authorized_request_ref
        if (
            request_ref.kind != _NL_MEMORY_REQUEST_KIND
            or request_ref.media_type != "application/json"
            or request_ref.manifest_profile_sha256 is None
        ):
            raise ValueError("memory_authority_request_not_selected")
        return self


class MemoryUseAdmission(BaseModel):
    """Runtime-selected advisory memory bound to one authorized NL request and run."""

    model_config = ConfigDict(
        arbitrary_types_allowed=True,
        extra="forbid",
        strict=True,
        frozen=True,
    )

    purpose: Literal["advisory_run_memory.v1"] = "advisory_run_memory.v1"
    run_id: str = Field(min_length=1)
    tenant_id: str = Field(min_length=1)
    cell_id: str = Field(min_length=1)
    actor_subject: str = Field(min_length=1)
    authorized_nl_request: AuthorizedNLAdvisoryMemoryRequest | None = None
    retrieval_registry: LessonRegistry | None = Field(default=None, exclude=True, repr=False)
    advisory_read: _AdvisoryLessonRead | None = Field(default=None, exclude=True, repr=False)
    advisory_decay_policy: BalancedMemoryDecayPolicy | None = Field(
        default=None, exclude=True, repr=False
    )
    authorized_request_ref: ArtifactRef
    applicability_context: MemoryApplicabilityContext
    selected_memory: BalancedMemoryRetrievedRecord | None = None
    retrieval_event: ReflexiveMemoryEvent | None = None
    contamination_policy: MemoryContaminationPolicy = Field(
        default_factory=MemoryContaminationPolicy
    )
    no_memory_reason: str | None = None

    @model_validator(mode="after")
    def _validate_runtime_selected_memory(self) -> MemoryUseAdmission:
        request_ref = self.authorized_request_ref
        if (
            request_ref.kind != _NL_MEMORY_REQUEST_KIND
            or request_ref.media_type != "application/json"
            or request_ref.manifest_profile_sha256 is None
        ):
            raise ValueError("memory_authority_request_not_selected")
        if self.applicability_context.run_id != self.run_id:
            raise ValueError("memory_authority_applicability_run_mismatch")
        if self.authorized_nl_request is not None and (
            self.authorized_nl_request.purpose != self.purpose
            or self.authorized_nl_request.tenant_id != self.tenant_id
            or self.authorized_nl_request.cell_id != self.cell_id
            or self.authorized_nl_request.actor_subject != self.actor_subject
            or self.authorized_nl_request.authorized_request_ref != self.authorized_request_ref
        ):
            raise ValueError("memory_authority_authorized_request_binding_mismatch")
        if (self.advisory_read is None) != (self.advisory_decay_policy is None) or (
            self.advisory_read is not None
            and (self.authorized_nl_request is None or self.selected_memory is None)
        ):
            raise ValueError("memory_authority_advisory_reader_not_bound")
        if self.selected_memory is None:
            if self.retrieval_event is not None or not self.no_memory_reason:
                raise ValueError("memory_authority_empty_selection_not_established")
            return self
        source_ref = self.selected_memory.source_artifact_ref
        if (
            source_ref is None
            or source_ref.kind != _MEMORY_SOURCE_KIND
            or source_ref.media_type != "application/json"
            or self.selected_memory.memory.memory_id != self.selected_memory.applicability.memory_id
            or not self.selected_memory.applicability.applies
            or not self.selected_memory.applicability.reasons
            or self.retrieval_event is None
            or self.retrieval_event.action not in {"retrieved", "applied"}
            or self.retrieval_event.run_id != self.run_id
            or self.retrieval_event.lesson_id != self.selected_memory.memory.memory_id
            or self.retrieval_event.applicability.lesson_id != self.selected_memory.memory.memory_id
            or not self.retrieval_event.applicability.applies
        ):
            raise ValueError("memory_authority_selection_not_established")
        if not isinstance(self.retrieval_registry, LessonRegistry):
            raise ValueError("memory_authority_index_owner_not_established")
        if self.no_memory_reason is not None:
            raise ValueError("memory_authority_selected_with_empty_reason")
        return self


@dataclass(frozen=True, slots=True)
class VerifiedMemoryAdvisorySource:
    """Freshly resolved source, applicability and retrieval event for advisory use."""

    request_ref: ArtifactRef
    source_ref: ArtifactRef
    memory: BalancedMemoryRecord
    applicability: BalancedMemoryApplicability
    applicability_evaluated_at: datetime
    retrieval_event: ReflexiveMemoryEvent
    lesson: LessonCard


@dataclass(frozen=True, slots=True)
class PreparedMemoryAdvisory:
    """Persisted ADR-0172 advisory whose current-run source was freshly verified."""

    source: VerifiedMemoryAdvisorySource
    contamination_check: MemoryAuthorityContaminationCheck
    influence_record: MemoryInfluenceRecord
    influence_ref: ArtifactRef
    guidance: str


class MemoryAuthorityContaminationCheck(BaseModel):
    """One contamination check that gates memory influence."""

    model_config = ConfigDict(extra="forbid")

    check_id: str = Field(min_length=1)
    status: Literal["pass", "blocked"]
    contamination_detected: bool
    evidence_ref: str = Field(min_length=1)
    observed_scope: dict[str, Any] | str | None = None

    @model_validator(mode="after")
    def _status_matches_detection(self) -> MemoryAuthorityContaminationCheck:
        if self.status == "pass" and self.contamination_detected:
            raise ValueError("passing contamination check cannot report contamination")
        if self.status == "blocked" and not self.contamination_detected:
            raise ValueError("blocked contamination check must report contamination")
        return self


def _verify_memory_advisory_source(
    run_context: RunCustodyOwner,
    *,
    run_id: str,
    workflow_id: str | None,
    admission: MemoryUseAdmission,
    application_at: datetime,
    require_current_index: bool,
) -> VerifiedMemoryAdvisorySource | None:
    """Fresh-read one Runtime-selected advisory source against its active run owner.

    The selected source and retrieval event must already have been created by the
    normal retrieval owner. This function validates that selection; it never
    promotes arbitrary refs from a request or artifact payload.
    """
    from polisyos.core.run.custody import read_active_run_refs, read_run_artifact_tenant_context

    if type(admission) is not MemoryUseAdmission:
        raise ValueError("memory_authority_admission_not_runtime_typed")
    store = run_context.store
    owner = read_run_artifact_tenant_context(run_context, store)
    control_job_id = run_context.run_manifest.control_job_id
    if (
        owner is None
        or run_context.run_manifest.run_id != run_id
        or (admission.run_id, admission.tenant_id, admission.cell_id)
        != (run_id, owner.tenant_id, owner.cell_id)
        or admission.applicability_context.run_id != run_id
        or admission.applicability_context.workflow_id != workflow_id
    ):
        raise ValueError("memory_authority_scope_mismatch")

    request_ref = admission.authorized_request_ref
    authorized_nl_request = admission.authorized_nl_request
    expected_tenant_hash = anonymize_tenant_id(owner.tenant_id)
    if admission.applicability_context.tenant_hash != expected_tenant_hash:
        raise ValueError("memory_authority_applicability_runtime_binding_mismatch")
    if (
        not isinstance(application_at, datetime)
        or application_at.tzinfo is None
        or application_at.utcoffset() is None
    ):
        raise ValueError("memory_authority_application_time_not_established")
    application_at = application_at.astimezone(UTC)
    if control_job_id is not None:
        if authorized_nl_request is None or authorized_nl_request.control_job_id != control_job_id:
            raise ValueError("memory_authority_authorized_request_binding_mismatch")
        inputs, _ = read_active_run_refs(run_context, store, run_id=run_id)
        if request_ref not in inputs:
            raise ValueError("memory_authority_request_not_active_run_input")
    request_run_id = (
        authorized_nl_request.job_run_id if authorized_nl_request is not None else run_id
    )
    if authorized_nl_request is not None and (
        control_job_id != authorized_nl_request.control_job_id
        or authorized_nl_request.authorized_request_ref != request_ref
        or authorized_nl_request.tenant_id != owner.tenant_id
        or authorized_nl_request.cell_id != owner.cell_id
    ):
        raise ValueError("memory_authority_authorized_request_binding_mismatch")
    try:
        request_manifest, _request_profile = read_core_manifest_profile(store, request_ref)
        request_payload = load_core_json_artifact(store, request_ref)
    except (KeyError, OSError, TypeError, ValueError) as error:
        raise ValueError("memory_authority_request_not_established") from error
    request_scope = request_manifest.tenant_context
    snapshot = (
        request_payload.get("nl_request_snapshot") if isinstance(request_payload, dict) else None
    )
    snapshot_request = snapshot.get("request") if isinstance(snapshot, dict) else None
    if (
        request_manifest.kind != "runtime.control_job_payload.natural_language_run"
        or request_manifest.media_type != "application/json"
        or request_manifest.artifact_schema is None
        or request_manifest.artifact_schema.name != "polisyos.runtime.ControlJobPayload"
        or request_manifest.artifact_schema.version not in {"1.0", "1.1"}
        or request_scope != owner
        or not isinstance(request_payload, dict)
        or request_payload.get("run_id") != request_run_id
        or request_payload.get("tenant_id") != owner.tenant_id
        or request_payload.get("cell_id") != owner.cell_id
        or request_payload.get("memory_use_intent") != admission.purpose
        or not isinstance(snapshot_request, dict)
        or snapshot_request.get("memory_use_intent") != admission.purpose
    ):
        raise ValueError("memory_authority_request_selection_mismatch")

    selected = admission.selected_memory
    if selected is None:
        return None
    source_ref = selected.source_artifact_ref
    if source_ref is None or source_ref.manifest_profile_sha256 is None:
        raise ValueError("memory_authority_source_not_established")
    registry = admission.retrieval_registry
    if not isinstance(registry, LessonRegistry):
        raise ValueError("memory_authority_index_owner_not_established")
    if require_current_index:
        try:
            if admission.advisory_read is None:
                current_index = registry.index_snapshot(
                    context=TransferContext(
                        task_family=admission.applicability_context.task_family,
                        domain=admission.applicability_context.domain,
                        run_id=run_id,
                        tenant_hash=expected_tenant_hash,
                        tenant_scope_status=TransferTenantScopeStatus.AUTHENTICATED,
                        timestamp=application_at,
                    )
                )
            else:
                current_index = registry._advisory_index_snapshot(
                    admission.advisory_read, at=application_at
                )
        except (OSError, RuntimeError, TypeError, ValueError) as error:
            raise ValueError("memory_authority_current_index_not_established") from error
        current_entries = [
            entry
            for entry in current_index.entries
            if entry.lesson_id == selected.memory.memory_id and not entry.invalidated
        ]
        if len(current_entries) != 1 or current_entries[0].artifact_ref != source_ref:
            raise ValueError("memory_authority_current_index_selection_mismatch")
    try:
        source_manifest, _source_profile = read_core_manifest_profile(store, source_ref)
        selected_source_ref = artifact_ref_for_manifest(source_manifest)
        from polisyos.scientist.methods.search.lessons import load_lesson_card

        lesson = load_lesson_card(store, selected_source_ref)
        memory = balanced_memory_from_lesson_card(lesson)
    except (KeyError, OSError, TypeError, ValueError) as error:
        raise ValueError("memory_authority_source_not_established") from error
    if (
        source_manifest.kind != "scientist.search.lesson_card"
        or source_manifest.media_type != "application/json"
        or source_manifest.artifact_schema is None
        or source_manifest.artifact_schema.name != "polisyos.scientist.search.LessonCard"
        or source_manifest.artifact_schema.version not in {"1.0", "2.0"}
        or selected_source_ref.manifest_profile_sha256 is None
        or selected_source_ref.artifact_id != source_ref.artifact_id
        or source_ref.manifest_profile_sha256 != selected_source_ref.manifest_profile_sha256
    ):
        raise ValueError("memory_authority_source_manifest_mismatch")
    if source_manifest.tenant_context != owner:
        same_owner_cas_view = False
        read_owner_scope = getattr(store, "ownership_scope_evidence", None)
        if source_manifest.tenant_context is None and callable(read_owner_scope):
            try:
                owner_scope = read_owner_scope()
            except (OSError, RuntimeError, TypeError, ValueError):
                owner_scope = None
            same_owner_cas_view = isinstance(owner_scope, dict) and owner_scope == owner.model_dump(
                mode="json", exclude_none=True
            )
        global_public_source = (
            source_manifest.tenant_context is None
            and memory.scope.visibility is MemoryVisibility.GLOBAL_PUBLIC
        )
        if not same_owner_cas_view and not global_public_source:
            raise ValueError("memory_authority_source_scope_mismatch")
    if memory != selected.memory:
        raise ValueError("memory_authority_source_content_mismatch")
    if not memory.contamination_checked or memory.contamination_findings:
        raise ValueError("memory_authority_source_mismatch")
    if (
        memory.authority_boundary.source_status is not MemorySourceStatus.VERIFIED
        or memory.authority_boundary.authoritative_for != MEMORY_FUTURE_AUTHORITY_USES
        or not set(MEMORY_FORBIDDEN_CURRENT_USES).issubset(
            memory.authority_boundary.may_not_use_for
        )
    ):
        raise ValueError("memory_authority_source_status_not_verified")

    contamination = detect_memory_contamination(
        lesson_payload_for_contamination(lesson),
        policy=admission.contamination_policy,
    )
    if contamination:
        raise ValueError("memory_authority_contamination_detected")
    applicability_context = admission.applicability_context.model_copy(
        update={"now": application_at}
    )
    applicability = evaluate_balanced_memory_applicability(
        memory, applicability_context, decay_policy=admission.advisory_decay_policy
    )
    if not applicability.applies:
        raise ValueError("memory_authority_source_expired_before_application")
    if (
        applicability.memory_id != selected.applicability.memory_id
        or applicability.memory_kind != selected.applicability.memory_kind
        or applicability.scope != selected.applicability.scope
        or applicability.expires_at != selected.applicability.expires_at
    ):
        raise ValueError("memory_authority_applicability_mismatch")
    event = admission.retrieval_event
    if (
        event is None
        or event.run_id != run_id
        or event.lesson_id != memory.memory_id
        or event.action not in {"retrieved", "applied"}
        or not event.applicability.applies
        or event.applicability.reasons != list(selected.applicability.reasons)
        or event.applicability.scope != selected.applicability.scope
    ):
        raise ValueError("memory_authority_retrieval_event_mismatch")
    return VerifiedMemoryAdvisorySource(
        request_ref=request_ref,
        source_ref=selected_source_ref,
        memory=memory,
        applicability=applicability,
        applicability_evaluated_at=application_at,
        retrieval_event=event,
        lesson=lesson,
    )


def verify_memory_advisory_source(
    run_context: RunCustodyOwner,
    *,
    run_id: str,
    workflow_id: str | None,
    admission: MemoryUseAdmission,
    application_at: datetime,
) -> VerifiedMemoryAdvisorySource | None:
    """Verify an advisory selection against the active current registry index."""
    return _verify_memory_advisory_source(
        run_context,
        run_id=run_id,
        workflow_id=workflow_id,
        admission=admission,
        application_at=application_at,
        require_current_index=True,
    )


def select_nl_advisory_memory(
    run_context: RunCustodyOwner,
    *,
    request: AuthorizedNLAdvisoryMemoryRequest,
    registry: LessonRegistry,
    registry_root: Path,
    domain: str,
    decay_policy: BalancedMemoryDecayPolicy,
    require_current: Callable[[], None],
    application_at: datetime,
) -> tuple[MemoryUseAdmission, VerifiedMemoryAdvisorySource] | None:
    """Select one current advisory from the authorized job's exact registry.

    Args:
        run_context: The selected active Core run owner.
        request: The Runtime-owned authorization for this job request.
        registry: The selected, purpose-bound lesson registry.
        registry_root: The exact local root from the selected registry profile.
        domain: The domain of the current compiled problem.
        decay_policy: The selected registry profile's decay policy.
        require_current: The Runtime check for the current job and profile.
        application_at: The evaluation time for this selection.

    Returns:
        The active admission and verified source when a lesson applies.
    """
    run_id = run_context.run_manifest.run_id
    request_ref = request.authorized_request_ref
    applicability = MemoryApplicabilityContext(
        run_id=run_id,
        tenant_hash=anonymize_tenant_id(request.tenant_id),
        domain=domain,
        task_family="policy",
        now=application_at,
    )
    unselected = MemoryUseAdmission(
        run_id=run_id,
        tenant_id=request.tenant_id,
        cell_id=request.cell_id,
        actor_subject=request.actor_subject,
        authorized_nl_request=request,
        authorized_request_ref=request_ref,
        applicability_context=applicability,
        no_memory_reason="no_applicable_advisory_memory",
    )
    verify_memory_advisory_source(
        run_context,
        run_id=run_id,
        workflow_id=None,
        admission=unselected,
        application_at=application_at,
    )
    read = registry._attach_advisory_read(
        run=run_context,
        request_ref=request_ref,
        root=registry_root,
        domain=domain,
        require_current=require_current,
    )
    retrieval = retrieve_balanced_memories_from_registry(
        registry,
        LessonQuery(
            task_family=applicability.task_family,
            domain=domain,
            tenant_hash=applicability.tenant_hash,
            tags=[request.purpose],
            as_of=application_at,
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
        run_context,
        run_id=run_id,
        workflow_id=None,
        admission=admission,
        application_at=application_at,
    )
    return (admission, source) if source is not None else None


def _verify_retained_memory_advisory_source(
    run_context: RunCustodyOwner,
    *,
    run_id: str,
    workflow_id: str | None,
    admission: MemoryUseAdmission,
    application_at: datetime,
) -> VerifiedMemoryAdvisorySource | None:
    """Reopen the exact source for a same-attempt emitted owner event."""
    return _verify_memory_advisory_source(
        run_context,
        run_id=run_id,
        workflow_id=workflow_id,
        admission=admission,
        application_at=application_at,
        require_current_index=False,
    )


def prepare_verified_memory_advisory(
    run_context: RunCustodyOwner,
    *,
    run_id: str,
    workflow_id: str | None,
    admission: MemoryUseAdmission,
    application_at: datetime,
    publication_budget: CheckpointPublicationBudget | None = None,
    n4_prepared_input_sha256: str | None = None,
) -> PreparedMemoryAdvisory | None:
    """Verify and persist one advisory-only memory influence record for a run."""
    from polisyos.core.run.custody import read_run_artifact_tenant_context

    source = verify_memory_advisory_source(
        run_context,
        run_id=run_id,
        workflow_id=workflow_id,
        admission=admission,
        application_at=application_at,
    )
    if (n4_prepared_input_sha256 is None) != (admission.advisory_read is None) or (
        n4_prepared_input_sha256 is not None
        and re.fullmatch(r"[0-9a-f]{64}", n4_prepared_input_sha256) is None
    ):
        raise ValueError("memory_authority_n4_prepared_input_not_bound")
    if source is None:
        return None
    contamination_check = MemoryAuthorityContaminationCheck(
        check_id="balanced_memory_source_clean",
        status="pass",
        contamination_detected=False,
        evidence_ref=str(source.source_ref.artifact_id),
        observed_scope={
            "tenant_id": admission.tenant_id,
            "cell_id": admission.cell_id,
        },
    )
    influence_record = build_memory_influence_record(
        source.memory,
        run_id=run_id,
        context=admission.applicability_context.model_copy(
            update={"now": source.applicability_evaluated_at}
        ),
        contamination_check_ref=source.retrieval_event.event_id,
        metadata={
            "authorized_request_ref": source.request_ref.model_dump(mode="json"),
            "authorized_nl_request": (
                admission.authorized_nl_request.model_dump(mode="json")
                if admission.authorized_nl_request is not None
                else None
            ),
            "selected_source_ref": source.source_ref.model_dump(mode="json"),
            "retrieval_event": source.retrieval_event.model_dump(mode="json"),
            "applicability": source.applicability.model_dump(mode="json"),
            "applicability_evaluated_at": source.applicability_evaluated_at.isoformat(),
            "contamination_check": contamination_check.model_dump(mode="json"),
            "evidence_slot_admission": "forbidden",
            **(
                {"n4_prepared_input_sha256": n4_prepared_input_sha256}
                if n4_prepared_input_sha256 is not None
                else {}
            ),
        },
    )
    # The typed BalancedMemoryApplicability is the single authority decision.
    # Keep the legacy record builder's contamination and source checks, then
    # persist this canonical decision verbatim rather than a second projection.
    influence_record = influence_record.model_copy(
        update={
            "scope": source.applicability.scope,
            "applicability_reasons": source.applicability.reasons,
            "influence_modes": tuple(mode.value for mode in source.applicability.influence_modes),
        }
    )
    assert_memory_influence_not_claim_evidence(influence_record)
    if publication_budget is not None:
        publication_budget.require_active("workflow_memory_influence")
    influence_ref = run_context.store.put_json(
        influence_record.model_dump(mode="json"),
        ArtifactWriteOptions(
            kind=MEMORY_INFLUENCE_RECORD_KIND,
            media_type="application/json",
            schema=_memory_influence_artifact_schema(),
            tenant_context=read_run_artifact_tenant_context(
                run_context, run_context.store, run_id=run_id
            ),
            inputs=[
                input_ref_from_artifact_ref(
                    source.request_ref,
                    role="authorized_memory_use_request",
                ),
                input_ref_from_artifact_ref(
                    source.source_ref,
                    role="balanced_memory_source",
                ),
            ],
        ),
        canon_spec=CanonSpec(forbid_floats=False),
        return_selected_profile=True,
    )
    if influence_ref.manifest_profile_sha256 is None:
        raise ValueError("memory_influence_producer_not_established")
    if publication_budget is not None:
        publication_budget.require_active("workflow_memory_influence", execution_state="unknown")
    guidance = source.memory.guidance or source.memory.summary
    return PreparedMemoryAdvisory(
        source=source,
        contamination_check=contamination_check,
        influence_record=influence_record,
        influence_ref=influence_ref,
        guidance=guidance,
    )


class MemoryAuthorityRecord(BaseModel):
    """Runtime-owned decision emitted before memory can influence serious output."""

    model_config = ConfigDict(extra="forbid")

    schema_version: Literal["policyos.scientist.memory_authority_record.v1"] = (
        "policyos.scientist.memory_authority_record.v1"
    )
    record_id: str = Field(default_factory=lambda: f"memory-authority-{uuid4().hex}")
    run_id: str = Field(min_length=1)
    tenant_id: str = Field(min_length=1)
    cell_id: str = Field(min_length=1)
    authority_kind: MemoryAuthorityKind
    runtime_owned: bool = True
    memory_used: bool
    replay_surface_empty: bool
    selected_memory_refs: list[str] = Field(default_factory=list)
    retrieval_event_refs: list[str] = Field(default_factory=list)
    applicability_refs: list[str] = Field(default_factory=list)
    prompt_authority_refs: dict[str, str] = Field(min_length=1)
    tool_authority_refs: dict[str, str] = Field(min_length=1)
    contamination_checks: list[MemoryAuthorityContaminationCheck] = Field(min_length=1)
    emission_order: int = Field(ge=0)
    serious_output_influence_order: int = Field(ge=0)
    emitted_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
    no_memory_reason: str | None = None
    empty_replay_surface_accepted_without_runtime_record: bool = False
    reviewer_note: str | None = None

    @model_validator(mode="after")
    def _validate_authority_kind(self) -> MemoryAuthorityRecord:
        if self.authority_kind == "no_memory_abstention":
            if self.memory_used:
                raise ValueError("no_memory_abstention cannot mark memory_used")
            if self.selected_memory_refs or self.retrieval_event_refs or self.applicability_refs:
                raise ValueError("no_memory_abstention cannot carry memory refs")
            if not self.no_memory_reason:
                raise ValueError("no_memory_abstention requires no_memory_reason")
            if self.empty_replay_surface_accepted_without_runtime_record:
                raise ValueError("empty replay surface cannot be accepted without runtime record")
        if self.authority_kind == "memory_use_authority":
            if not self.memory_used:
                raise ValueError("memory_use_authority requires memory_used")
            if not self.selected_memory_refs:
                raise ValueError("memory_use_authority requires selected memory refs")
            if not self.retrieval_event_refs:
                raise ValueError("memory_use_authority requires retrieval event refs")
            if not self.applicability_refs:
                raise ValueError("memory_use_authority requires applicability refs")
            if self.replay_surface_empty:
                raise ValueError("memory_use_authority cannot have empty replay surface")
        return self

    def tenant_scope(self) -> dict[str, str]:
        """Return the tenant/cell scope in the artifact shape used by Wave 35G."""

        return {"tenant_id": self.tenant_id, "cell_id": self.cell_id}

    def to_trace_dict(self) -> dict[str, Any]:
        """Serialize the record with derived trace fields for closeout artifacts."""

        payload = self.model_dump(mode="json")
        payload["tenant_scope"] = self.tenant_scope()
        payload["emitted_before_serious_output_influence"] = (
            self.emission_order < self.serious_output_influence_order
        )
        return payload


def _revalidate_memory_authority_record(
    payload: object, *, run_id: str, tenant_id: str, cell_id: str
) -> MemoryAuthorityRecord:
    """Read a saved state record and match it to the current run ownership."""
    if not isinstance(payload, dict):
        raise ValueError("memory_authority_record_malformed")
    provenance = {"schema_version", "record_id", "emitted_at", "runtime_owned"}
    if (
        not provenance.issubset(payload)
        or not isinstance(payload["record_id"], str)
        or not payload["record_id"].strip()
        or type(payload["runtime_owned"]) is not bool
    ):
        raise ValueError("memory_authority_record_provenance_missing")

    trace_fields = {"tenant_scope", "emitted_before_serious_output_influence"}
    supplied_trace_fields = trace_fields.intersection(payload)
    record = MemoryAuthorityRecord.model_validate(
        {key: value for key, value in payload.items() if key not in trace_fields}
    )
    if (record.run_id, record.tenant_id, record.cell_id) != (run_id, tenant_id, cell_id):
        raise ValueError("memory_authority_scope_mismatch")
    if supplied_trace_fields and (
        supplied_trace_fields != trace_fields
        or payload["tenant_scope"] != record.tenant_scope()
        or payload["emitted_before_serious_output_influence"]
        is not (record.emission_order < record.serious_output_influence_order)
    ):
        raise ValueError("memory_authority_trace_projection_mismatch")
    return record


def _persist_memory_authority_record(
    store: ArtifactStore,
    record: MemoryAuthorityRecord,
    *,
    tenant_context: ArtifactTenantContextInfo | None,
    inputs: Sequence[InputRef] = (),
) -> ArtifactRef:
    return store.put_json(
        record.model_dump(mode="json"),
        ArtifactWriteOptions(
            kind=_MEMORY_AUTHORITY_KIND,
            media_type="application/json",
            schema=_MEMORY_AUTHORITY_SCHEMA,
            tenant_context=tenant_context,
            inputs=list(inputs),
        ),
        canon_spec=CanonSpec(forbid_floats=False),
        return_selected_profile=True,
    )


def _load_memory_authority_artifact(
    store: ArtifactStore,
    reference: ArtifactRef,
    *,
    run_id: str,
    tenant_id: str,
    cell_id: str,
    tenant_context: ArtifactTenantContextInfo | None,
) -> MemoryAuthorityRecord:
    if reference.kind != _MEMORY_AUTHORITY_KIND or reference.manifest_profile_sha256 is None:
        raise ValueError("memory_authority_producer_not_established")
    try:
        manifest = store.get_manifest(reference)
        payload = load_core_json_artifact(store, reference)
    except (KeyError, OSError, ValueError) as error:
        raise ValueError("memory_authority_producer_evidence_unavailable") from error
    if (
        manifest.artifact_schema != _MEMORY_AUTHORITY_SCHEMA
        or manifest.tenant_context != tenant_context
    ):
        raise ValueError("memory_authority_producer_scope_mismatch")
    return _revalidate_memory_authority_record(
        payload, run_id=run_id, tenant_id=tenant_id, cell_id=cell_id
    )


def build_no_memory_abstention_record(
    *,
    run_id: str,
    tenant_id: str,
    cell_id: str,
    replay_surface_empty: bool,
    prompt_authority_refs: Mapping[str, str],
    tool_authority_refs: Mapping[str, str],
    contamination_checks: Sequence[Mapping[str, Any]],
    emission_order: int,
    serious_output_influence_order: int,
    no_memory_reason: str | None = None,
) -> MemoryAuthorityRecord:
    """Build the explicit runtime abstention required before serious output."""

    return MemoryAuthorityRecord(
        run_id=run_id,
        tenant_id=tenant_id,
        cell_id=cell_id,
        authority_kind="no_memory_abstention",
        memory_used=False,
        replay_surface_empty=replay_surface_empty,
        prompt_authority_refs=dict(prompt_authority_refs),
        tool_authority_refs=dict(tool_authority_refs),
        contamination_checks=[
            MemoryAuthorityContaminationCheck.model_validate(row) for row in contamination_checks
        ],
        emission_order=emission_order,
        serious_output_influence_order=serious_output_influence_order,
        no_memory_reason=no_memory_reason
        or (
            "No runtime memory candidate was selected for the serious run; "
            "empty replay surfaces do not count without this runtime abstention record."
        ),
    )


def build_memory_use_authority_record(
    *,
    run_id: str,
    tenant_id: str,
    cell_id: str,
    selected_memory_refs: Sequence[str],
    retrieval_event_refs: Sequence[str],
    applicability_refs: Sequence[str],
    prompt_authority_refs: Mapping[str, str],
    tool_authority_refs: Mapping[str, str],
    contamination_checks: Sequence[Mapping[str, Any]],
    emission_order: int,
    serious_output_influence_order: int,
) -> MemoryAuthorityRecord:
    """Build a memory-use authority handoff emitted before output influence."""

    return MemoryAuthorityRecord(
        run_id=run_id,
        tenant_id=tenant_id,
        cell_id=cell_id,
        authority_kind="memory_use_authority",
        memory_used=True,
        replay_surface_empty=False,
        selected_memory_refs=list(selected_memory_refs),
        retrieval_event_refs=list(retrieval_event_refs),
        applicability_refs=list(applicability_refs),
        prompt_authority_refs=dict(prompt_authority_refs),
        tool_authority_refs=dict(tool_authority_refs),
        contamination_checks=[
            MemoryAuthorityContaminationCheck.model_validate(row) for row in contamination_checks
        ],
        emission_order=emission_order,
        serious_output_influence_order=serious_output_influence_order,
    )


def assert_memory_authority_for_serious_output(
    record: MemoryAuthorityRecord | None,
    *,
    replay_surface_empty: bool,
) -> MemoryAuthorityRecord:
    """Require explicit runtime memory authority before serious output influence."""

    if record is None:
        if replay_surface_empty:
            raise ValueError("empty replay surface is not memory abstention")
        raise ValueError("missing runtime memory authority record")
    if not record.runtime_owned:
        raise ValueError("memory authority record must be runtime owned")
    if record.emission_order >= record.serious_output_influence_order:
        raise ValueError("memory authority record must be emitted before serious output influence")
    blocked = [
        check.check_id
        for check in record.contamination_checks
        if check.status != "pass" or check.contamination_detected
    ]
    if blocked:
        raise ValueError(f"memory contamination checks block authority: {', '.join(blocked)}")
    if record.authority_kind == "no_memory_abstention" and (
        not record.replay_surface_empty or not replay_surface_empty
    ):
        raise ValueError("no_memory_abstention requires an empty replay memory surface")
    if record.authority_kind == "memory_use_authority" and replay_surface_empty:
        raise ValueError("memory_use_authority requires a non-empty replay memory surface")
    return record


__all__ = [
    "MemoryAuthorityContaminationCheck",
    "MemoryAuthorityKind",
    "MemoryAuthorityRecord",
    "assert_memory_authority_for_serious_output",
    "build_memory_use_authority_record",
    "build_no_memory_abstention_record",
]
