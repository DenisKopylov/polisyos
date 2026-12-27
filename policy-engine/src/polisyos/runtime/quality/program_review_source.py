"""Persist and reopen one candidate-only program-composition review."""

from __future__ import annotations

import hashlib
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, StrictStr, field_validator, model_validator

from polisyos.core import artifacts, canon
from polisyos.core.contracts import AgentPipelineCostEvent
from polisyos.runtime.quality.design_problem import CandidateLever, DesignProblem
from polisyos.runtime.quality.problem_framing import (
    FRAMING_CONTEXT_KEY,
    ProblemFramingRepository,
    problem_framing_selection_ref,
)
from polisyos.runtime.quality.program_composition import (
    CandidateProgramAlternatives,
    CandidateProgramReview,
    candidate_program_review,
)

PROGRAM_REVIEW_SOURCE_KIND = "runtime.quality.program_composition_review"
PROGRAM_REVIEW_SOURCE_SCHEMA = "polisyos.runtime.program_composition_review.v1"
PROGRAM_ALTERNATIVES_REVIEW_SCHEMA = "polisyos.runtime.program_composition_review.v2"
PROGRAM_CHOICE_KEY = "program_review_choice"
PROGRAM_SELECTION_SOURCE_KIND = "runtime.quality.program_composition_selection"
PROGRAM_SELECTION_SOURCE_SCHEMA = "polisyos.runtime.program_composition_selection.v1"
_PRODUCER_VERSION = "1.0"
_FRAMED_REVIEW_PRODUCER_VERSION = "1.1"
_CANON = canon.CanonSpec(forbid_floats=False, exclude_none=False)


def _review_schema(review: CandidateProgramReview) -> artifacts.SchemaInfo:
    """Retain the original wire contract for a single group."""
    if isinstance(review.proposal, CandidateProgramAlternatives):
        return artifacts.SchemaInfo(name=PROGRAM_ALTERNATIVES_REVIEW_SCHEMA, version="2.0")
    return artifacts.SchemaInfo(name=PROGRAM_REVIEW_SOURCE_SCHEMA, version="1.0")


class ProgramReviewSource(BaseModel):
    """Bind a whole-program review and compiler cost events to one run attempt.

    The review remains a candidate and the cost events remain producer receipts.
    Neither establishes a selected program, simulation, or decision authority.
    """

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    schema_version: Literal[
        "polisyos.runtime.program_composition_review.v1",
        "polisyos.runtime.program_composition_review.v2",
    ] = PROGRAM_REVIEW_SOURCE_SCHEMA
    authority_purpose: Literal["candidate_review_only"] = "candidate_review_only"
    job_id: StrictStr = Field(min_length=1)
    run_id: StrictStr = Field(min_length=1)
    core_run_id: StrictStr = Field(min_length=1)
    tenant_id: StrictStr = Field(min_length=1)
    cell_id: StrictStr = Field(min_length=1)
    attempt: int = Field(gt=0, strict=True)
    problem: DesignProblem
    review: CandidateProgramReview
    nl_preflight_cost_events: tuple[AgentPipelineCostEvent, ...] = ()

    @field_validator("nl_preflight_cost_events", mode="before")
    @classmethod
    def _read_cost_events(cls, value: object) -> object:
        return tuple(value) if isinstance(value, list) else value

    @model_validator(mode="after")
    def _review_matches_problem(self) -> ProgramReviewSource:
        if type(self.problem) is not DesignProblem:
            raise ValueError("program_review_problem_type_invalid")
        if type(self.review) is not CandidateProgramReview:
            raise ValueError("program_review_candidate_type_invalid")
        event_ids = {event.event_id for event in self.nl_preflight_cost_events}
        if len(event_ids) != len(self.nl_preflight_cost_events) or any(
            event.control_job_attempt is not None and event.control_job_attempt != self.attempt
            for event in self.nl_preflight_cost_events
        ):
            raise ValueError("program_review_preflight_event_binding_invalid")
        expected = candidate_program_review(self.problem)
        if expected is None or self.review != expected:
            raise ValueError("program_review_candidate_does_not_match_problem")
        if self.schema_version != _review_schema(expected).name:
            raise ValueError("program_review_schema_mismatch")
        if self.review.authority_purpose != "candidate_review_only":
            raise ValueError("program_review_authority_purpose_invalid")
        for name in ("job_id", "run_id", "core_run_id", "tenant_id", "cell_id"):
            if getattr(self, name).strip() != getattr(self, name):
                raise ValueError(f"program_review_{name}_not_canonical")
        return self


def _write_options(source: ProgramReviewSource) -> artifacts.ArtifactWriteOptions:
    """Return the candidate-only manifest profile for one review source."""
    frame_ref = problem_framing_selection_ref(source.problem)
    return artifacts.ArtifactWriteOptions(
        inputs=[artifacts.input_ref_from_artifact_ref(frame_ref, role="framing_selection")]
        if frame_ref is not None
        else [],
        kind=PROGRAM_REVIEW_SOURCE_KIND,
        media_type="application/json",
        schema=_review_schema(source.review),
        producer=artifacts.ProducerInfo(
            component=__name__,
            version=_FRAMED_REVIEW_PRODUCER_VERSION if frame_ref is not None else _PRODUCER_VERSION,
        ),
        canon=artifacts.CanonInfo.from_spec(_CANON),
        tenant_context=artifacts.ArtifactTenantContextInfo(
            tenant_id=source.tenant_id,
            cell_id=source.cell_id,
        ),
        same_input_closure=artifacts.ArtifactSameInputClosureInfo(
            closure_id=(
                f"program-review:{source.tenant_id}:{source.cell_id}:{source.run_id}:"
                f"{source.job_id}:{source.attempt}:{source.core_run_id}"
            ),
            status="candidate_only",
            run_id=source.run_id,
            job_id=source.job_id,
            tenant_id=source.tenant_id,
            cell_id=source.cell_id,
        ),
    )


def _source(
    store: artifacts.ArtifactStore,
    *,
    problem: DesignProblem,
    job_id: str,
    run_id: str,
    core_run_id: str,
    attempt: int,
    tenant_id: str,
    cell_id: str,
    raw_request: str,
    nl_preflight_cost_events: tuple[AgentPipelineCostEvent, ...],
) -> ProgramReviewSource:
    """Validate the raw request and derive the only review accepted for storage."""
    if type(problem) is not DesignProblem:
        raise TypeError("program_review_design_problem_required")
    if type(raw_request) is not str or raw_request != problem.nl_provenance.raw_request:
        raise ValueError("program_review_raw_request_mismatch")
    frame_ref = problem_framing_selection_ref(problem)
    if frame_ref is not None:
        framed = ProblemFramingRepository(store).read_selected_problem(
            frame_ref, tenant_id=tenant_id, cell_id=cell_id, job_id=job_id, run_id=run_id
        )
        if framed != problem:
            raise ValueError("program_review_selected_framing_mismatch")
    review = candidate_program_review(problem)
    if review is None:
        raise ValueError("program_review_candidate_missing")
    return ProgramReviewSource(
        schema_version=_review_schema(review).name,
        problem=problem,
        review=review,
        job_id=job_id,
        run_id=run_id,
        core_run_id=core_run_id,
        attempt=attempt,
        tenant_id=tenant_id,
        cell_id=cell_id,
        nl_preflight_cost_events=nl_preflight_cost_events,
    )


def write_program_review_source(
    store: artifacts.ArtifactStore,
    *,
    problem: DesignProblem,
    job_id: str,
    run_id: str,
    core_run_id: str,
    attempt: int,
    tenant_id: str,
    cell_id: str,
    raw_request: str,
    nl_preflight_cost_events: tuple[AgentPipelineCostEvent, ...] = (),
) -> artifacts.ArtifactRef:
    """Persist and reopen one source-bound candidate composition review."""
    source = _source(
        store,
        problem=problem,
        job_id=job_id,
        run_id=run_id,
        core_run_id=core_run_id,
        attempt=attempt,
        tenant_id=tenant_id,
        cell_id=cell_id,
        raw_request=raw_request,
        nl_preflight_cost_events=nl_preflight_cost_events,
    )
    ref = store.put_json(
        source,
        _write_options(source),
        canon_spec=_CANON,
        return_selected_profile=True,
    )
    read_program_review_source(
        store,
        ref,
        job_id=job_id,
        run_id=run_id,
        core_run_id=core_run_id,
        attempt=attempt,
        tenant_id=tenant_id,
        cell_id=cell_id,
        raw_request=raw_request,
    )
    return ref


def read_program_review_source(
    store: artifacts.ArtifactStore,
    ref: artifacts.ArtifactRef,
    *,
    job_id: str,
    run_id: str,
    core_run_id: str,
    attempt: int,
    tenant_id: str,
    cell_id: str,
    raw_request: str,
) -> ProgramReviewSource:
    """Reopen exact bytes and recompute review, profile, and owner bindings."""
    if (
        type(ref) is not artifacts.ArtifactRef
        or ref.kind != PROGRAM_REVIEW_SOURCE_KIND
        or ref.media_type != "application/json"
        or ref.manifest_profile_sha256 is None
    ):
        raise ValueError("program_review_source_ref_profile_mismatch")
    if artifacts.profile_bound_ref(store, ref) != ref:
        raise ValueError("program_review_source_selected_profile_mismatch")
    body = store.get_bytes(ref)
    if "sha256:" + hashlib.sha256(body).hexdigest() != str(ref.artifact_id):
        raise ValueError("program_review_source_artifact_digest_mismatch")
    payload = artifacts.load_core_json_artifact(store, ref, raw_payload_bytes=body)
    source = ProgramReviewSource.model_validate(payload)
    if canon.to_canonical_bytes(source, _CANON) != body:
        raise ValueError("program_review_source_wire_not_canonical")
    manifest = store.get_manifest(ref)
    profile = _write_options(source)
    if (
        artifacts.artifact_ref_for_manifest(manifest) != ref
        or manifest.kind != PROGRAM_REVIEW_SOURCE_KIND
        or manifest.media_type != "application/json"
        or manifest.artifact_schema != _review_schema(source.review)
        or manifest.producer != profile.producer
        or manifest.canon != artifacts.CanonInfo.from_spec(_CANON)
        or manifest.inputs != profile.inputs
        or manifest.tenant_context
        != artifacts.ArtifactTenantContextInfo(tenant_id=tenant_id, cell_id=cell_id)
        or manifest.same_input_closure != profile.same_input_closure
        or manifest.authority is not None
    ):
        raise ValueError("program_review_source_manifest_binding_mismatch")
    expected = _source(
        store,
        problem=source.problem,
        job_id=job_id,
        run_id=run_id,
        core_run_id=core_run_id,
        attempt=attempt,
        tenant_id=tenant_id,
        cell_id=cell_id,
        raw_request=raw_request,
        nl_preflight_cost_events=source.nl_preflight_cost_events,
    )
    if source != expected:
        raise ValueError("program_review_source_owner_or_request_mismatch")
    return source


class ProgramReviewChoice(BaseModel):
    """Name one complete candidate program from one exact parent review."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    parent_job_id: StrictStr = Field(min_length=1)
    review_ref: artifacts.ArtifactRef
    member_ids: tuple[StrictStr, ...] = Field(min_length=1)

    @field_validator("member_ids", mode="before")
    @classmethod
    def _read_member_ids(cls, value: object) -> object:
        """Accept the JSON array representation while preserving strict IDs."""
        return tuple(value) if isinstance(value, list) else value

    @model_validator(mode="after")
    def _validate_choice(self) -> ProgramReviewChoice:
        if self.parent_job_id.strip() != self.parent_job_id:
            raise ValueError("program_selection_parent_job_id_not_canonical")
        if (
            type(self.review_ref) is not artifacts.ArtifactRef
            or self.review_ref.kind != PROGRAM_REVIEW_SOURCE_KIND
            or self.review_ref.media_type != "application/json"
            or self.review_ref.manifest_profile_sha256 is None
        ):
            raise ValueError("program_selection_review_ref_profile_mismatch")
        if any(not value or value.strip() != value for value in self.member_ids):
            raise ValueError("program_selection_member_id_not_canonical")
        if len(set(self.member_ids)) != len(self.member_ids):
            raise ValueError("program_selection_member_ids_not_unique")
        return self

    def require_complete(self, parent: ProgramReviewSource) -> None:
        """Require this ordered choice to equal one complete parent option."""
        if type(parent) is not ProgramReviewSource or self.parent_job_id != parent.job_id:
            raise ValueError("program_selection_parent_job_mismatch")
        if self.member_ids not in parent.review.complete_options():
            raise ValueError("program_selection_not_a_complete_option")


class ProgramSelectionSource(BaseModel):
    """Bind one explicit whole-option choice to its separate planning attempt."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    schema_version: Literal["polisyos.runtime.program_composition_selection.v1"] = (
        PROGRAM_SELECTION_SOURCE_SCHEMA
    )
    authority_purpose: Literal["candidate_planning_only"] = "candidate_planning_only"
    choice: ProgramReviewChoice
    selected_levers: tuple[CandidateLever, ...] = Field(min_length=1)
    actor_subject_hash: StrictStr = Field(pattern=r"^sha256:[0-9a-f]{64}$")
    job_id: StrictStr = Field(min_length=1)
    run_id: StrictStr = Field(min_length=1)
    core_run_id: StrictStr = Field(min_length=1)
    attempt: int = Field(gt=0, strict=True)
    tenant_id: StrictStr = Field(min_length=1)
    cell_id: StrictStr = Field(min_length=1)
    raw_request_sha256: StrictStr = Field(pattern=r"^sha256:[0-9a-f]{64}$")

    @field_validator("selected_levers", mode="before")
    @classmethod
    def _read_selected_levers(cls, value: object) -> object:
        """Normalize JSON arrays before strict typed lever validation."""
        return tuple(value) if isinstance(value, list) else value

    @model_validator(mode="after")
    def _validate_selected_members(self) -> ProgramSelectionSource:
        if tuple(lever.lever_id for lever in self.selected_levers) != self.choice.member_ids:
            raise ValueError("program_selection_selected_levers_mismatch")
        for name in ("job_id", "run_id", "core_run_id", "tenant_id", "cell_id"):
            value = getattr(self, name)
            if value.strip() != value:
                raise ValueError(f"program_selection_{name}_not_canonical")
        return self


def _reopen_parent_review(
    store: artifacts.ArtifactStore,
    *,
    choice: ProgramReviewChoice,
    parent: ProgramReviewSource,
    tenant_id: str,
    cell_id: str,
) -> ProgramReviewSource:
    """Reopen the selected parent bytes under their original run bindings."""
    choice.require_complete(parent)
    if (tenant_id, cell_id) != (parent.tenant_id, parent.cell_id):
        raise ValueError("program_selection_parent_scope_mismatch")
    reopened = read_program_review_source(
        store,
        choice.review_ref,
        job_id=parent.job_id,
        run_id=parent.run_id,
        core_run_id=parent.core_run_id,
        attempt=parent.attempt,
        tenant_id=parent.tenant_id,
        cell_id=parent.cell_id,
        raw_request=parent.problem.nl_provenance.raw_request,
    )
    if reopened != parent:
        raise ValueError("program_selection_parent_content_mismatch")
    choice.require_complete(reopened)
    return reopened


def _selection_source(
    store: artifacts.ArtifactStore,
    *,
    choice: ProgramReviewChoice,
    parent: ProgramReviewSource,
    actor_subject: str,
    job_id: str,
    run_id: str,
    core_run_id: str,
    attempt: int,
    tenant_id: str,
    cell_id: str,
    raw_request: str,
) -> ProgramSelectionSource:
    """Recompute the selected typed levers from a reopened whole-option parent."""
    source_parent = _reopen_parent_review(
        store,
        choice=choice,
        parent=parent,
        tenant_id=tenant_id,
        cell_id=cell_id,
    )
    if job_id == source_parent.job_id:
        raise ValueError("program_selection_child_job_must_be_distinct")
    if run_id == source_parent.run_id or core_run_id == source_parent.core_run_id:
        raise ValueError("program_selection_child_run_must_be_distinct")
    if (
        type(actor_subject) is not str
        or not actor_subject
        or actor_subject.strip() != actor_subject
    ):
        raise ValueError("program_selection_actor_not_canonical")
    if raw_request != source_parent.problem.nl_provenance.raw_request:
        raise ValueError("program_selection_raw_request_mismatch")
    levers_by_id = {
        lever.lever_id: lever
        for lever in source_parent.problem.candidate_lever_space.candidate_levers
    }
    try:
        selected_levers = tuple(levers_by_id[member_id] for member_id in choice.member_ids)
    except KeyError as exc:
        raise ValueError("program_selection_member_missing_from_parent") from exc
    return ProgramSelectionSource(
        choice=choice,
        selected_levers=selected_levers,
        actor_subject_hash="sha256:" + hashlib.sha256(actor_subject.encode("utf-8")).hexdigest(),
        job_id=job_id,
        run_id=run_id,
        core_run_id=core_run_id,
        attempt=attempt,
        tenant_id=tenant_id,
        cell_id=cell_id,
        raw_request_sha256="sha256:" + hashlib.sha256(raw_request.encode("utf-8")).hexdigest(),
    )


def _selection_write_options(source: ProgramSelectionSource) -> artifacts.ArtifactWriteOptions:
    """Return the candidate-only manifest with its exact parent review edge."""
    return artifacts.ArtifactWriteOptions(
        kind=PROGRAM_SELECTION_SOURCE_KIND,
        media_type="application/json",
        schema=artifacts.SchemaInfo(name=PROGRAM_SELECTION_SOURCE_SCHEMA, version="1.0"),
        producer=artifacts.ProducerInfo(component=__name__, version=_PRODUCER_VERSION),
        canon=artifacts.CanonInfo.from_spec(_CANON),
        inputs=[
            artifacts.input_ref_from_artifact_ref(
                source.choice.review_ref,
                role="program_review_source",
            )
        ],
        tenant_context=artifacts.ArtifactTenantContextInfo(
            tenant_id=source.tenant_id,
            cell_id=source.cell_id,
        ),
        same_input_closure=artifacts.ArtifactSameInputClosureInfo(
            closure_id=(
                f"program-selection:{source.tenant_id}:{source.cell_id}:{source.run_id}:"
                f"{source.job_id}:{source.attempt}:{source.core_run_id}"
            ),
            status="candidate_only",
            run_id=source.run_id,
            job_id=source.job_id,
            tenant_id=source.tenant_id,
            cell_id=source.cell_id,
        ),
    )


def write_program_selection_source(
    store: artifacts.ArtifactStore,
    *,
    choice: ProgramReviewChoice,
    parent: ProgramReviewSource,
    actor_subject: str,
    job_id: str,
    run_id: str,
    core_run_id: str,
    attempt: int,
    tenant_id: str,
    cell_id: str,
    raw_request: str,
) -> artifacts.ArtifactRef:
    """Persist one whole-option choice under a new candidate-planning attempt."""
    source = _selection_source(
        store,
        choice=choice,
        parent=parent,
        actor_subject=actor_subject,
        job_id=job_id,
        run_id=run_id,
        core_run_id=core_run_id,
        attempt=attempt,
        tenant_id=tenant_id,
        cell_id=cell_id,
        raw_request=raw_request,
    )
    ref = store.put_json(
        source,
        _selection_write_options(source),
        canon_spec=_CANON,
        return_selected_profile=True,
    )
    read_program_selection_source(
        store,
        ref,
        choice=choice,
        parent=parent,
        actor_subject=actor_subject,
        job_id=job_id,
        run_id=run_id,
        core_run_id=core_run_id,
        attempt=attempt,
        tenant_id=tenant_id,
        cell_id=cell_id,
        raw_request=raw_request,
    )
    return ref


def read_framed_program_selection(
    store: artifacts.ArtifactStore,
    ref: artifacts.ArtifactRef,
    *,
    problem: DesignProblem,
    job_id: str,
    run_id: str,
    tenant_id: str,
    cell_id: str,
) -> ProgramSelectionSource:
    """Verify candidate membership against one independently selected frame.

    This verifies the selected planning inputs, not a current user grant or
    permission to commission a model call. The job owner separately authenticates
    the actor, request and completed attempts on the served selection route.
    """
    frame_ref = problem_framing_selection_ref(problem)
    if (
        frame_ref is None
        or ref.kind != PROGRAM_SELECTION_SOURCE_KIND
        or ref.manifest_profile_sha256 is None
    ):
        raise ValueError("program_selection_selected_frame_required")
    revision_ref = artifacts.ArtifactRef.model_validate(
        problem.nl_provenance.source_context[FRAMING_CONTEXT_KEY]["revision_ref"]
    )
    revision = (
        ProblemFramingRepository(store)
        .read(revision_ref, tenant_id=tenant_id, cell_id=cell_id)
        .revision
    )
    # Decode only to locate the child and its exact parent. The existing
    # owner reader reopens both manifests and recomputes every selected lever.
    child = ProgramSelectionSource.model_validate(artifacts.load_core_json_artifact(store, ref))
    parent = ProgramReviewSource.model_validate(
        artifacts.load_core_json_artifact(store, child.choice.review_ref)
    )
    if parent.problem != problem or (parent.job_id, parent.run_id) != (job_id, run_id):
        raise ValueError("program_selection_selected_frame_mismatch")
    return read_program_selection_source(
        store,
        ref,
        choice=child.choice,
        parent=parent,
        actor_subject=revision.actor_subject,
        job_id=child.job_id,
        run_id=child.run_id,
        core_run_id=child.core_run_id,
        attempt=child.attempt,
        tenant_id=tenant_id,
        cell_id=cell_id,
        raw_request=problem.nl_provenance.raw_request,
    )


def read_program_selection_source(
    store: artifacts.ArtifactStore,
    ref: artifacts.ArtifactRef,
    *,
    choice: ProgramReviewChoice,
    parent: ProgramReviewSource,
    actor_subject: str,
    job_id: str,
    run_id: str,
    core_run_id: str,
    attempt: int,
    tenant_id: str,
    cell_id: str,
    raw_request: str,
) -> ProgramSelectionSource:
    """Reopen and recompute an exact whole-option selection and parent link."""
    if (
        type(ref) is not artifacts.ArtifactRef
        or ref.kind != PROGRAM_SELECTION_SOURCE_KIND
        or ref.media_type != "application/json"
        or ref.manifest_profile_sha256 is None
    ):
        raise ValueError("program_selection_source_ref_profile_mismatch")
    if artifacts.profile_bound_ref(store, ref) != ref:
        raise ValueError("program_selection_source_selected_profile_mismatch")
    body = store.get_bytes(ref)
    if "sha256:" + hashlib.sha256(body).hexdigest() != str(ref.artifact_id):
        raise ValueError("program_selection_source_artifact_digest_mismatch")
    payload = artifacts.load_core_json_artifact(store, ref, raw_payload_bytes=body)
    source = ProgramSelectionSource.model_validate(payload)
    if canon.to_canonical_bytes(source, _CANON) != body:
        raise ValueError("program_selection_source_wire_not_canonical")
    expected = _selection_source(
        store,
        choice=choice,
        parent=parent,
        actor_subject=actor_subject,
        job_id=job_id,
        run_id=run_id,
        core_run_id=core_run_id,
        attempt=attempt,
        tenant_id=tenant_id,
        cell_id=cell_id,
        raw_request=raw_request,
    )
    manifest = store.get_manifest(ref)
    if (
        artifacts.artifact_ref_for_manifest(manifest) != ref
        or manifest.kind != PROGRAM_SELECTION_SOURCE_KIND
        or manifest.media_type != "application/json"
        or manifest.artifact_schema
        != artifacts.SchemaInfo(name=PROGRAM_SELECTION_SOURCE_SCHEMA, version="1.0")
        or manifest.producer
        != artifacts.ProducerInfo(component=__name__, version=_PRODUCER_VERSION)
        or manifest.canon != artifacts.CanonInfo.from_spec(_CANON)
        or manifest.inputs != _selection_write_options(expected).inputs
        or manifest.tenant_context
        != artifacts.ArtifactTenantContextInfo(tenant_id=tenant_id, cell_id=cell_id)
        or manifest.same_input_closure != _selection_write_options(expected).same_input_closure
        or manifest.authority is not None
    ):
        raise ValueError("program_selection_source_manifest_binding_mismatch")
    if source != expected:
        raise ValueError("program_selection_source_owner_or_choice_mismatch")
    return source
