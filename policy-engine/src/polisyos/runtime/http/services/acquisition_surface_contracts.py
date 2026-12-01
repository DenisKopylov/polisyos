"""Strict contracts for the read-only DS15 acquisition-growth projection."""

from __future__ import annotations

from enum import StrEnum
from typing import Literal, Self

from pydantic import BaseModel, ConfigDict, Field, model_validator


class _StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class GapClass(StrEnum):
    """Classify a route only from reconciled owner evidence."""

    DATA_GAP = "data_gap"
    STRUCTURAL_GAP = "structural_gap"
    NOT_ESTABLISHED = "not_established"


class AcquisitionGrowthSummary(_StrictModel):
    """Complete N13a denominators projected without relabeling."""

    family_scorecard_count: int = Field(ge=0)
    actual_network_call_count: int = Field(ge=0)
    selected_record_count: int = Field(ge=0)
    metric_resolution_count: int = Field(ge=0)
    backlog_count: int = Field(ge=0)
    structural_route_count: int = Field(ge=0)


class AcquisitionBacklogProjection(_StrictModel):
    """One ranking-only residual with independently reconciled gap shape."""

    variable_id: str
    rank: int
    binding_confidence: float
    ranking_score: float
    route_demand: float
    ranking_method: str
    authority_boundary: str
    voi_owner_fit: str
    voi_owner_integration: str
    voi_owner_ref: str
    gap_class: GapClass
    classification_basis: Literal["independently_reconciled", "not_established"]


class AcquisitionBacklogProjectionV2(_StrictModel):
    """One ranking row with explicit binding evidence and score availability."""

    variable_id: str
    rank: int = Field(ge=1)
    binding_count: int = Field(ge=0)
    gap_kind: Literal["binding_gap", "connector_gap"]
    score_status: Literal["established", "not_established"]
    score_unavailable_reason: Literal["no_binding"] | None
    binding_confidence: float | None = Field(default=None, ge=0.0, le=1.0)
    ranking_score: float | None = Field(default=None, ge=0.0)
    route_demand: float = Field(gt=0.0)
    ranking_method: str
    authority_boundary: str
    voi_owner_fit: str
    voi_owner_integration: str
    voi_owner_ref: str
    gap_class: GapClass
    classification_basis: Literal["independently_reconciled", "not_established"]

    @model_validator(mode="after")
    def _score_state_matches_binding_support(self) -> Self:
        if self.binding_count == 0:
            if (
                self.gap_kind != "binding_gap"
                or self.score_status != "not_established"
                or self.score_unavailable_reason != "no_binding"
                or self.binding_confidence is not None
                or self.ranking_score is not None
            ):
                raise ValueError("unbound_acquisition_score_must_be_not_established")
            return self
        if (
            self.gap_kind != "connector_gap"
            or self.score_status != "established"
            or self.score_unavailable_reason is not None
            or self.binding_confidence is None
            or self.ranking_score is None
        ):
            raise ValueError("bound_acquisition_score_must_be_established")
        expected_score = round(self.binding_confidence * self.route_demand, 12)
        if self.ranking_score != expected_score:
            raise ValueError("acquisition_score_must_match_observed_binding_confidence")
        return self


class StructuralRouteProjection(_StrictModel):
    """One capstone structural route with no data-acquisition action."""

    route_id: str
    route_class: str
    witness_kind: str
    missing_link: str
    gap_class: GapClass
    action_eligibility: Literal["not_applicable", "blocked"]


class EpochQualificationDisclosure(_StrictModel):
    """Fail-closed production qualification for the historical pending epoch."""

    epoch_state: Literal["pending_epoch_activation"]
    status: Literal["not_established"]
    code: Literal["policy_admission_missing"]
    authority_role: Literal["semantic epoch policy-admission qualifier"]
    authority_owner_ref: None = None
    appointment_state: Literal["unappointed"]
    appointment_would_establish: str
    appointment_would_not_establish: tuple[str, ...]

    @model_validator(mode="after")
    def _appointment_effect_is_exact(self) -> Self:
        if self.appointment_would_establish != (
            "authority to qualify native semantic production, append its history head "
            "and permit overlay activation"
        ):
            raise ValueError("qualification_appointment_effect_mismatch")
        if self.appointment_would_not_establish != (
            "gap shape",
            "passport validity",
            "positive delta",
            "re-entry",
        ):
            raise ValueError("qualification_appointment_non_effect_mismatch")
        return self


class N13bHistoryProjection(_StrictModel):
    """Historical execution facts that cannot authorize a current action."""

    attempt_count: int = Field(ge=0)
    raw_response_count: int = Field(ge=0)
    response_admitted_count: int = Field(ge=0)
    terminal_count: int = Field(ge=0)
    quarantine_count: int = Field(ge=0)
    overlay_epoch_count: int = Field(ge=0)
    execution_phase: Literal["executing", "terminal"]
    admission: Literal["not_reached", "not_established"]
    quarantine: Literal["none", "raw_terminal"]
    world_growth: Literal["not_established", "no_growth"]
    reentry: Literal["not_established", "deeper_terminal"]
    epoch_qualification: EpochQualificationDisclosure


class AcquisitionGrowthPayload(_StrictModel):
    """Strict composite read packet for acquisition growth and non-growth truth."""

    schema_version: Literal["policyos.runtime.acquisition_growth_projection.v1"] = (
        "policyos.runtime.acquisition_growth_projection.v1"
    )
    summary: AcquisitionGrowthSummary
    backlog: tuple[AcquisitionBacklogProjection, ...]
    structural_routes: tuple[StructuralRouteProjection, ...]
    carrier_liveness: dict[str, object]
    n13b_history: N13bHistoryProjection


class AcquisitionGrowthPayloadV2(_StrictModel):
    """Versioned growth response that distinguishes unavailable from numeric zero."""

    schema_version: Literal["policyos.runtime.acquisition_growth_projection.v2"] = (
        "policyos.runtime.acquisition_growth_projection.v2"
    )
    summary: AcquisitionGrowthSummary
    backlog: tuple[AcquisitionBacklogProjectionV2, ...]
    structural_routes: tuple[StructuralRouteProjection, ...]
    carrier_liveness: dict[str, object]
    n13b_history: N13bHistoryProjection


__all__ = [
    "AcquisitionBacklogProjection",
    "AcquisitionBacklogProjectionV2",
    "AcquisitionGrowthPayload",
    "AcquisitionGrowthPayloadV2",
    "AcquisitionGrowthSummary",
    "EpochQualificationDisclosure",
    "GapClass",
    "N13bHistoryProjection",
    "StructuralRouteProjection",
]
