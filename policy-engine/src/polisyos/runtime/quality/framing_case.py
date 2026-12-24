"""Retain the original compiler candidate and scoped human answers with a revision."""

from __future__ import annotations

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
    """Select an offered interpretation or decline to choose one."""

    case_id: _Case
    previous_revision_ref: ArtifactRef
    frame_id: _ID
    frame_scope_ref: _Hash
    unknown_id: _ID
    action: Literal["select", "decline"]
    option_id: _ID | None = None

    @model_validator(mode="after")
    def _bind_choice(self) -> Self:
        if not self.previous_revision_ref.manifest_profile_sha256:
            raise ValueError("framing_selected_revision_required")
        if (self.action == "select") != (self.option_id is not None):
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

    schema_version: Literal["polisyos.problem_framing.case.v1"] = "polisyos.problem_framing.case.v1"
    case_id: _Case
    question_sha256: _Hash
    compiler_input_sha256: _Hash
    compiler_model: str = Field(min_length=1, max_length=256)
    producer_kind: Literal["local_simulation"]
    status: Literal["candidate_unverified"] = "candidate_unverified"
    billing_status: Literal["unrun"] = "unrun"
    compiled_problem: DesignProblem
    targets: tuple[FramingTarget, ...] = Field(max_length=2)
    answers: tuple[FramingAnswerRecord, ...] = Field(default=(), max_length=32)

    @model_validator(mode="after")
    def _bind_compiler_question(self) -> Self:
        question = self.compiled_problem.nl_provenance.raw_request
        if self.question_sha256 != "sha256:" + sha256(question.encode()).hexdigest():
            raise ValueError("framing_compiler_question_mismatch")
        if self.targets != candidate_targets(question):
            raise ValueError("framing_target_recalculation_mismatch")
        if any(entry.answer.case_id != self.case_id for entry in self.answers):
            raise ValueError("framing_answer_wrong_case")
        return self
