"""Persist and reopen one candidate-only program-composition review."""

from __future__ import annotations

import hashlib
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, StrictStr, field_validator, model_validator

from polisyos.core import artifacts, canon
from polisyos.core.contracts import AgentPipelineCostEvent
from polisyos.runtime.quality.design_problem import DesignProblem
from polisyos.runtime.quality.program_composition import (
    CandidateProgramReview,
    candidate_program_review,
)

PROGRAM_REVIEW_SOURCE_KIND = "runtime.quality.program_composition_review"
PROGRAM_REVIEW_SOURCE_SCHEMA = "polisyos.runtime.program_composition_review.v1"
_PRODUCER_VERSION = "1.0"
_CANON = canon.CanonSpec(forbid_floats=False, exclude_none=False)


class ProgramReviewSource(BaseModel):
    """Bind a whole-program review and compiler cost events to one run attempt.

    The review remains a candidate and the cost events remain producer receipts.
    Neither establishes a selected program, simulation, or decision authority.
    """

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    schema_version: Literal["polisyos.runtime.program_composition_review.v1"] = (
        PROGRAM_REVIEW_SOURCE_SCHEMA
    )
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
        if self.review.authority_purpose != "candidate_review_only":
            raise ValueError("program_review_authority_purpose_invalid")
        for name in ("job_id", "run_id", "core_run_id", "tenant_id", "cell_id"):
            if getattr(self, name).strip() != getattr(self, name):
                raise ValueError(f"program_review_{name}_not_canonical")
        return self


def _write_options(source: ProgramReviewSource) -> artifacts.ArtifactWriteOptions:
    """Return the candidate-only manifest profile for one review source."""
    return artifacts.ArtifactWriteOptions(
        kind=PROGRAM_REVIEW_SOURCE_KIND,
        media_type="application/json",
        schema=artifacts.SchemaInfo(name=PROGRAM_REVIEW_SOURCE_SCHEMA, version="1.0"),
        producer=artifacts.ProducerInfo(component=__name__, version=_PRODUCER_VERSION),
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
    review = candidate_program_review(problem)
    if review is None:
        raise ValueError("program_review_candidate_missing")
    return ProgramReviewSource(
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
    if (
        artifacts.artifact_ref_for_manifest(manifest) != ref
        or manifest.kind != PROGRAM_REVIEW_SOURCE_KIND
        or manifest.media_type != "application/json"
        or manifest.artifact_schema
        != artifacts.SchemaInfo(name=PROGRAM_REVIEW_SOURCE_SCHEMA, version="1.0")
        or manifest.producer
        != artifacts.ProducerInfo(component=__name__, version=_PRODUCER_VERSION)
        or manifest.canon != artifacts.CanonInfo.from_spec(_CANON)
        or manifest.inputs
        or manifest.tenant_context
        != artifacts.ArtifactTenantContextInfo(tenant_id=tenant_id, cell_id=cell_id)
        or manifest.same_input_closure != _write_options(source).same_input_closure
        or manifest.authority is not None
    ):
        raise ValueError("program_review_source_manifest_binding_mismatch")
    expected = _source(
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
