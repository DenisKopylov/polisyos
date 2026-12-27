"""Preserve proposed program membership before any atom-level NL generation."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, field_validator, model_validator

from polisyos.scientist import DraftCompositionProposal

from .design_problem import DESIGN_PROBLEM_CURRENT_SCHEMA_VERSION, DesignProblem

PROGRAM_COMPOSITION_FIELD = "candidate_program_composition"
PROGRAM_COMPOSITION_HINT = "candidate_program_composition_v1"


class CandidateProgramReview(BaseModel):
    """Represent unresolved composition or source-backed candidate choices only."""

    model_config = ConfigDict(frozen=True, extra="forbid", strict=True)
    authority_purpose: Literal["candidate_review_only"] = "candidate_review_only"
    status: Literal["candidate_relation", "ambiguous", "conditional", "not_established"]
    member_ids: tuple[str, ...]
    source_start: int | None
    source_end: int | None
    proposal: DraftCompositionProposal | None

    @field_validator("member_ids", mode="before")
    @classmethod
    def _read_member_ids(cls, value: object) -> object:
        return tuple(value) if isinstance(value, list) else value

    @model_validator(mode="after")
    def _check_membership(self) -> CandidateProgramReview:
        if not self.member_ids or len(set(self.member_ids)) != len(self.member_ids):
            raise ValueError("program_composition_lever_identity_not_unique")
        if self.proposal is None:
            if (
                self.status != "not_established"
                or self.source_start is not None
                or self.source_end is not None
                or len(self.member_ids) < 2
            ):
                raise ValueError("program_composition_absence_mismatch")
        elif (
            self.status != self.proposal.status
            or self.source_start is None
            or self.source_start < 0
            or self.source_end != self.source_start + len(self.proposal.source_quote)
        ):
            raise ValueError("program_composition_binding_invalid")
        else:
            self.proposal.unresolved_members(self.member_ids)
        return self

    @property
    def relation(self) -> Literal["one_of", "all_of"] | None:
        """Return the proposed relation only when the compiler supplied one."""
        return self.proposal.relation if self.proposal is not None else None

    @property
    def unresolved_member_ids(self) -> tuple[str, ...]:
        """Return the ungrouped remainder of the offered space, in source order."""
        if self.proposal is None:
            return self.member_ids
        return self.proposal.unresolved_members(self.member_ids)

    def complete_options(self) -> tuple[tuple[str, ...], ...]:
        """Return whole candidate options for inspection, never an implicit selection."""
        if self.proposal is None or self.unresolved_member_ids:
            return ()
        return self.proposal.complete_options()


def candidate_program_review(problem: DesignProblem) -> CandidateProgramReview | None:
    """Recompute exact source and ordered membership from the selected problem.

    A single lever with no relation is the ordinary atom path. Multiple levers
    without a declaration do not establish that they can be used separately.
    """
    members = tuple(lever.lever_id for lever in problem.candidate_lever_space.candidate_levers)
    if PROGRAM_COMPOSITION_HINT not in problem.runtime_hints:
        if len(members) == 1:
            return None
        return CandidateProgramReview(
            status="not_established",
            member_ids=members,
            source_start=None,
            source_end=None,
            proposal=None,
        )
    if problem.schema_version != DESIGN_PROBLEM_CURRENT_SCHEMA_VERSION:
        raise ValueError("program_composition_current_problem_required")
    wire = problem.runtime_hints[PROGRAM_COMPOSITION_HINT]
    proposal = DraftCompositionProposal.model_validate(wire)
    if proposal.model_dump(mode="json") != wire:
        raise ValueError("program_composition_noncanonical_proposal")
    start, end = proposal.bind_source_quote(problem.nl_provenance.raw_request)
    return CandidateProgramReview(
        status=proposal.status,
        member_ids=members,
        source_start=start,
        source_end=end,
        proposal=proposal,
    )
