"""Retain the original compiler candidate and scoped human answers with a revision."""

from __future__ import annotations

import json
from decimal import Decimal
from hashlib import sha256
from typing import Annotated, Literal, Self

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, model_validator

from polisyos.core.artifacts import ArtifactRef
from polisyos.runtime.quality.design_problem import (
    DesignProblem,
    _derive_candidate_baseline_goal_intent,
)

_Hash = Annotated[str, Field(pattern=r"^sha256:[0-9a-f]{64}$")]
_ID = Annotated[str, Field(pattern=r"^[a-z][a-z0-9_]{0,127}$")]
_Case = Annotated[str, Field(pattern=r"^[a-zA-Z0-9_-]{1,100}$")]


class _Frozen(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, allow_inf_nan=False)


class FramingAnswer(_Frozen):
    """Select an offered interpretation, decline it, or refuse one evidence need."""

    case_id: _Case
    previous_revision_ref: ArtifactRef
    frame_id: _ID
    frame_scope_ref: _Hash
    unknown_id: _ID
    action: Literal["select", "decline", "refuse_source"]
    option_id: _ID | None = None
    evidence_need_id: _ID | None = Field(default=None, exclude_if=lambda value: value is None)

    @model_validator(mode="after")
    def _bind_choice(self) -> Self:
        if not self.previous_revision_ref.manifest_profile_sha256:
            raise ValueError("framing_selected_revision_required")
        if self.action == "select":
            if self.option_id is None or self.evidence_need_id is not None:
                raise ValueError("framing_exact_option_required")
        elif self.action == "refuse_source":
            if self.option_id is not None or self.evidence_need_id is None:
                raise ValueError("framing_source_refusal_need_required")
        elif self.option_id is not None or self.evidence_need_id is not None:
            raise ValueError("framing_exact_option_required")
        return self


class FramingAnswerRecord(_Frozen):
    """Keep the authenticated author and answer time separate from policy time."""

    answer: FramingAnswer
    actor_subject: str = Field(min_length=1, max_length=256)
    answered_at: AwareDatetime


class FramingTarget(_Frozen):
    """A computed interpretation of the request, never an approved target."""

    option_id: Literal["relative_percent_change", "percentage_point_change"]
    baseline_percent: Decimal
    target_percent: Decimal
    baseline_excerpt: str
    change_excerpt: str
    direction: Literal["increase", "decrease"]


def candidate_targets(question: str) -> tuple[FramingTarget, ...]:
    """Recompute alternatives from the exact question independently of the model."""
    intent = _derive_candidate_baseline_goal_intent(question)
    if intent is None:
        return ()
    baseline, change = intent.baseline.source_span, intent.requested_change.source_span
    if not baseline.binds_to(question) or not change.binds_to(question):
        raise ValueError("framing_numeric_evidence_mismatch")
    return tuple(
        FramingTarget(
            option_id=target.interpretation,
            baseline_percent=intent.baseline.value,
            target_percent=target.value,
            baseline_excerpt=question[baseline.offset_start : baseline.offset_end],
            change_excerpt=question[change.offset_start : change.offset_end],
            direction=intent.direction,
        )
        for target in intent.target_candidates
    )


class FramingCaseContext(_Frozen):
    """Server-owned local compiler result retained for replay without a second call."""

    schema_version: Literal[
        "polisyos.problem_framing.case.v1",
        "polisyos.problem_framing.case.v2",
        "polisyos.problem_framing.case.v3",
    ] = "polisyos.problem_framing.case.v1"
    case_id: _Case
    question_sha256: _Hash
    compiler_input_sha256: _Hash
    compiler_model: str = Field(min_length=1, max_length=256)
    producer_kind: Literal["local_simulation", "gateway"]
    status: Literal["candidate_unverified"] = "candidate_unverified"
    billing_status: Literal["unrun", "unconfirmed"] = "unrun"
    compiler_live_evidence_ref: ArtifactRef | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    compiled_problem: DesignProblem
    targets: tuple[FramingTarget, ...] = Field(max_length=2)
    answers: tuple[FramingAnswerRecord, ...] = Field(default=(), max_length=32)
    compiler_actor_subject: str | None = Field(default=None, min_length=1, max_length=256)
    compiler_language: str | None = Field(
        default=None, pattern=r"^[a-z]{2,8}(?:-[a-zA-Z0-9]{1,8}){0,3}$"
    )
    compiler_parent_revision_ref: ArtifactRef | None = None
    compiler_completed_at: AwareDatetime | None = None
    compiler_output_sha256: _Hash | None = None
    compiler_turn_sha256: _Hash | None = None

    @model_validator(mode="after")
    def _bind_compiler_question(self) -> Self:
        question = self.compiled_problem.nl_provenance.raw_request
        if self.question_sha256 != "sha256:" + sha256(question.encode()).hexdigest():
            raise ValueError("framing_compiler_question_mismatch")
        if self.targets != candidate_targets(question):
            raise ValueError("framing_target_recalculation_mismatch")
        if any(entry.answer.case_id != self.case_id for entry in self.answers):
            raise ValueError("framing_answer_wrong_case")
        turn_fields = (
            self.compiler_actor_subject,
            self.compiler_language,
            self.compiler_completed_at,
            self.compiler_output_sha256,
            self.compiler_turn_sha256,
        )
        if self.schema_version == "polisyos.problem_framing.case.v3":
            if (
                self.producer_kind != "gateway"
                or self.billing_status != "unconfirmed"
                or self.compiler_live_evidence_ref is None
                or not self.compiler_live_evidence_ref.manifest_profile_sha256
            ):
                raise ValueError("framing_live_compiler_evidence_required")
        elif (
            self.producer_kind != "local_simulation"
            or self.billing_status != "unrun"
            or self.compiler_live_evidence_ref is not None
        ):
            raise ValueError("framing_legacy_compiler_scope_invalid")
        if self.schema_version == "polisyos.problem_framing.case.v1":
            if any(value is not None for value in turn_fields) or (
                self.compiler_parent_revision_ref is not None
            ):
                raise ValueError("framing_legacy_compiler_turn_extension_forbidden")
            return self
        if any(value is None for value in turn_fields):
            raise ValueError("framing_compiler_turn_basis_incomplete")
        output_sha256 = framing_compiler_output_sha256(self.compiled_problem)
        if self.compiler_output_sha256 != output_sha256:
            raise ValueError("framing_compiler_output_digest_mismatch")
        turn_sha256 = framing_compiler_turn_sha256(
            case_id=self.case_id,
            question_sha256=self.question_sha256,
            actor_subject=self.compiler_actor_subject,
            language=self.compiler_language,
            parent_revision_ref=self.compiler_parent_revision_ref,
            completed_at=self.compiler_completed_at,
            model=self.compiler_model,
            input_sha256=self.compiler_input_sha256,
            output_sha256=output_sha256,
            producer_kind=self.producer_kind,
            billing_status=self.billing_status,
            live_evidence_ref=self.compiler_live_evidence_ref,
        )
        if self.compiler_turn_sha256 != turn_sha256:
            raise ValueError("framing_compiler_turn_digest_mismatch")
        return self


def framing_compiler_output_sha256(problem: DesignProblem) -> str:
    """Hash the exact validated typed candidate stored by one local compiler turn."""
    payload = json.dumps(
        problem.model_dump(mode="json"),
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
    ).encode("utf-8")
    return "sha256:" + sha256(payload).hexdigest()


def framing_compiler_turn_sha256(
    *,
    case_id: str,
    question_sha256: str,
    actor_subject: str,
    language: str,
    parent_revision_ref: ArtifactRef | None,
    completed_at: AwareDatetime,
    model: str,
    input_sha256: str,
    output_sha256: str,
    producer_kind: Literal["local_simulation", "gateway"],
    billing_status: Literal["unrun", "unconfirmed"],
    live_evidence_ref: ArtifactRef | None = None,
) -> str:
    """Bind one local candidate result to its author, exact request and predecessor."""
    payload = {
        "schema_version": "polisyos.problem_framing.compiler_turn.v1",
        "case_id": case_id,
        "question_sha256": question_sha256,
        "actor_subject": actor_subject,
        "language": language,
        "parent_revision_ref": (
            parent_revision_ref.model_dump(mode="json") if parent_revision_ref is not None else None
        ),
        "completed_at": completed_at.isoformat(),
        "model": model,
        "input_sha256": input_sha256,
        "output_sha256": output_sha256,
        "producer_kind": producer_kind,
        "status": "candidate_unverified",
        "billing_status": billing_status,
    }
    if live_evidence_ref is not None:
        payload["live_evidence_ref"] = live_evidence_ref.model_dump(mode="json")
    raw = json.dumps(
        payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False
    ).encode("utf-8")
    return "sha256:" + sha256(raw).hexdigest()
