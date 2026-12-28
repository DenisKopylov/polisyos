"""Read one policy-target result locally for a scoped context case.

The projection is an internal, non-authoritative read. It does not add source
rights and cannot be used as model input without a separately admitted grant.
"""

from __future__ import annotations

import hashlib
import json
from fractions import Fraction
from typing import TYPE_CHECKING, Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from polisyos.core.artifacts import ArtifactRef, FileSystemCAS
from polisyos.core.contracts.variable_binding import WindowedRateDefinition
from polisyos.runtime.http.services.policy_bundle_view import PolicyBundleAudience

if TYPE_CHECKING:
    from polisyos.runtime.quality.policy_target_reachability import (
        PolicyTargetProgramReading,
        PolicyTargetRead,
    )


_POLICY_TARGET_DECISION_RULE = "minimum_spend_reaching_target_else_best_eligible_level"


class PolicyTargetContextBinding(BaseModel):
    """Pin a local read to one result, selected program and exact principal."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    result_ref: ArtifactRef
    program_id: str = Field(min_length=1, max_length=128)
    tenant_id: str = Field(min_length=1, max_length=128)
    cell_id: str = Field(min_length=1, max_length=128)
    subject: str = Field(min_length=1)
    audience: PolicyBundleAudience | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    principal_type: Literal["user", "service"] = Field(
        default="user", exclude_if=lambda value: value == "user"
    )
    result_sha256: str = Field(pattern=r"^[a-f0-9]{64}$")

    @model_validator(mode="after")
    def _audience_matches_principal_type(self) -> PolicyTargetContextBinding:
        """Keep machine projections on service bindings and human views on users."""
        if self.audience is None:
            return self
        expected = "service" if self.audience is PolicyBundleAudience.MACHINE else "user"
        if self.principal_type != expected:
            raise ValueError("policy_target_audience_principal_type_mismatch")
        return self


class PolicyTargetCandidateComparison(BaseModel):
    """One candidate row without private artifact locators."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    program_id: str
    spend: str
    conservative_successes: int = Field(ge=0)
    feasible: bool
    reaches_target: bool


class PolicyTargetReaderDetail(BaseModel):
    """Short stable explanation for a reader of the finite comparison."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    kind: Literal["reader_summary"] = "reader_summary"
    decision_summary: Literal["lowest_cost_target_reacher", "best_available_with_gap"]


class PolicyTargetReviewerDetail(BaseModel):
    """Finite-menu comparison needed to review the selected candidate."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    kind: Literal["reviewer_comparison"] = "reviewer_comparison"
    candidate_comparisons: tuple[PolicyTargetCandidateComparison, ...]
    minimum_spend_target_reacher_ids: tuple[str, ...]


class PolicyTargetExpertWorldTarget(BaseModel):
    """One selected-program model-world result and its target comparison."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    world_id: str
    successes: int = Field(ge=0)
    target_reached: bool


class PolicyTargetExpertDetail(BaseModel):
    """Model-world sensitivity summary for an expert reader."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    kind: Literal["expert_world_sensitivity"] = "expert_world_sensitivity"
    minimum_successes: int = Field(ge=0)
    maximum_successes: int = Field(ge=0)
    world_count: int = Field(ge=1)
    world_target_results: tuple[PolicyTargetExpertWorldTarget, ...] = Field(min_length=1)


class PolicyTargetMachineDetail(BaseModel):
    """Canonical measurement and selection keys for a bound service reader."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    kind: Literal["machine_contract"] = "machine_contract"
    metric_id: str
    outcome_slot: str
    denominator: int = Field(gt=0)
    window_days: int = Field(gt=0)
    selection_rule_id: Literal["minimum_spend_reaching_target_else_best_eligible_level"] = (
        "minimum_spend_reaching_target_else_best_eligible_level"
    )


PolicyTargetAudienceDetail = Annotated[
    PolicyTargetReaderDetail
    | PolicyTargetReviewerDetail
    | PolicyTargetExpertDetail
    | PolicyTargetMachineDetail,
    Field(discriminator="kind"),
]


class PolicyTargetAudienceProjection(BaseModel):
    """Optional audience-bound detail for the same candidate-only reading."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    audience: PolicyBundleAudience
    result_sha256: str = Field(pattern=r"^[a-f0-9]{64}$")
    budget: str
    decision_rule: Literal["minimum_spend_reaching_target_else_best_eligible_level"] = (
        "minimum_spend_reaching_target_else_best_eligible_level"
    )
    selection_basis: Literal["minimum_spend_target_reacher", "best_eligible_level"]
    remaining_gap_count: int = Field(ge=0)
    candidate_status: Literal["candidate_only"] = "candidate_only"
    publication_status: Literal["not_issued"] = "not_issued"
    authority: Literal["finite_candidate_comparison_only"] = "finite_candidate_comparison_only"
    event_equivalence: Literal["not_established"] = "not_established"
    detail: PolicyTargetAudienceDetail

    @model_validator(mode="after")
    def _detail_matches_audience(self) -> PolicyTargetAudienceProjection:
        """Require each server-selected audience to carry its own detail type."""
        expected = {
            PolicyBundleAudience.READER: PolicyTargetReaderDetail,
            PolicyBundleAudience.REVIEWER: PolicyTargetReviewerDetail,
            PolicyBundleAudience.EXPERT: PolicyTargetExpertDetail,
            PolicyBundleAudience.MACHINE: PolicyTargetMachineDetail,
        }[self.audience]
        if not isinstance(self.detail, expected):
            raise ValueError("policy_target_audience_detail_mismatch")
        return self


class PolicyTargetContextWorld(BaseModel):
    """One exact simulated result for the selected target program."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    world_id: str
    result_ref: ArtifactRef
    successes: int = Field(ge=0)
    denominator: int = Field(gt=0)


class PolicyTargetContextInputWorld(BaseModel):
    """One exact model-world input selected by the policy-target owner."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    world_id: str
    world_ref: ArtifactRef


class PolicyTargetContextProjection(BaseModel):
    """Read-only candidate context with the complete bound measurement coordinates."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    result_ref: ArtifactRef
    space_ref: ArtifactRef
    decision_ref: ArtifactRef
    result_sha256: str = Field(pattern=r"^[a-f0-9]{64}$")
    cohort_alternative_id: str
    program_id: str
    channel: str
    capacity_required: int = Field(ge=0)
    delivery_days: int = Field(ge=1)
    spend: str
    resource_id: str
    resource_unit: str
    currency: str
    target_metric: str
    outcome_slot: str
    target_unit: str
    population_ref: str
    target: str
    required_successes: int = Field(ge=0)
    denominator: int = Field(gt=0)
    conservative_successes: int = Field(ge=0)
    input_worlds: tuple[PolicyTargetContextInputWorld, ...] = Field(min_length=1)
    worlds: tuple[PolicyTargetContextWorld, ...] = Field(min_length=1)
    window: WindowedRateDefinition
    authority: Literal["finite_candidate_comparison_only"] = "finite_candidate_comparison_only"
    event_equivalence: Literal["not_established"] = "not_established"
    audience_projection: PolicyTargetAudienceProjection | None = Field(
        default=None, exclude_if=lambda value: value is None
    )


class PolicyTargetContextWindow(BaseModel):
    """Source-defined measurement window without its private coverage locator."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    title: str = Field(min_length=1, max_length=240)
    cohort_event: str
    start_event: str
    end_event: str
    window_days: int = Field(gt=0, le=3660)
    channels: tuple[str, ...] = Field(min_length=1)
    time_zone: str = Field(min_length=1)


class PolicyTargetContextWorldSummary(BaseModel):
    """One selected program result without its private CAS reference."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    world_id: str
    successes: int = Field(ge=0)
    denominator: int = Field(gt=0)


class PolicyTargetContextLocalReading(BaseModel):
    """User-facing local comparison fields, with no artifact or coverage links."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    cohort_alternative_id: str
    program_id: str
    channel: str
    capacity_required: int = Field(ge=0)
    delivery_days: int = Field(ge=1)
    spend: str
    resource_id: str
    resource_unit: str
    currency: str
    target_metric: str
    outcome_slot: str
    target_unit: str
    target: str
    required_successes: int = Field(ge=0)
    denominator: int = Field(gt=0)
    conservative_successes: int = Field(ge=0)
    worlds: tuple[PolicyTargetContextWorldSummary, ...] = Field(min_length=1)
    window: PolicyTargetContextWindow
    authority: Literal["finite_candidate_comparison_only"] = "finite_candidate_comparison_only"
    event_equivalence: Literal["not_established"] = "not_established"
    audience_projection: PolicyTargetAudienceProjection | None = Field(
        default=None, exclude_if=lambda value: value is None
    )


def policy_target_result_sha256(result: PolicyTargetRead) -> str:
    """Hash the full canonical read so same-ref content changes fail closed."""
    payload = json.dumps(
        result.model_dump(mode="json"),
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode()
    return hashlib.sha256(payload).hexdigest()


def read_policy_target_context(
    *,
    cas: FileSystemCAS,
    binding: PolicyTargetContextBinding,
) -> PolicyTargetContextProjection:
    """Reopen a complete result and return one verified finite-program projection."""
    from polisyos.runtime.quality.policy_target_reachability import read_policy_target

    result = read_policy_target(cas, binding.result_ref)
    return _project_policy_target_result(result, binding)


def local_policy_target_reading(
    projection: PolicyTargetContextProjection,
) -> PolicyTargetContextLocalReading:
    """Return only reviewed values, never private CAS or coverage references."""
    return PolicyTargetContextLocalReading(
        cohort_alternative_id=projection.cohort_alternative_id,
        program_id=projection.program_id,
        channel=projection.channel,
        capacity_required=projection.capacity_required,
        delivery_days=projection.delivery_days,
        spend=projection.spend,
        resource_id=projection.resource_id,
        resource_unit=projection.resource_unit,
        currency=projection.currency,
        target_metric=projection.target_metric,
        outcome_slot=projection.outcome_slot,
        target_unit=projection.target_unit,
        target=projection.target,
        required_successes=projection.required_successes,
        denominator=projection.denominator,
        conservative_successes=projection.conservative_successes,
        worlds=tuple(
            PolicyTargetContextWorldSummary(
                world_id=world.world_id,
                successes=world.successes,
                denominator=world.denominator,
            )
            for world in projection.worlds
        ),
        window=PolicyTargetContextWindow.model_validate(
            projection.window.model_dump(exclude={"coverage_ref"}), strict=True
        ),
        authority=projection.authority,
        event_equivalence=projection.event_equivalence,
        audience_projection=projection.audience_projection,
    )


def _audience_projection(
    result: PolicyTargetRead,
    binding: PolicyTargetContextBinding,
    selected: PolicyTargetProgramReading,
) -> PolicyTargetAudienceProjection | None:
    """Build configured role detail after independently recomputing the choice."""
    audience = binding.audience
    if audience is None:
        return None

    if (
        len(result.readings) != len(result.total_program_ids)
        or len({row.program_id for row in result.readings}) != len(result.readings)
        or set(result.total_program_ids) != {row.program_id for row in result.readings}
    ):
        raise ValueError("policy_target_context_program_census_mismatch")

    budget = result.current_limits.budget
    target = Fraction(result.target)
    eligible = tuple(
        row
        for row in result.readings
        if row.hard_limits_pass and not row.operational_limits and row.spend <= budget
    )
    if not eligible:
        raise ValueError("policy_target_context_no_eligible_program")
    reaching = tuple(row for row in eligible if row.conservative_level.exact() >= target)
    minimum_spend = min((row.spend for row in reaching), default=None)
    minimum_spend_target_reacher_ids = tuple(
        sorted(row.program_id for row in reaching if row.spend == minimum_spend)
    )
    best = min(
        eligible,
        key=lambda row: (-row.conservative_level.exact(), row.spend, row.program_id),
    )

    if result.reaches_target is not bool(reaching):
        raise ValueError("policy_target_context_decision_mismatch")
    if result.least_spend_program_ids != minimum_spend_target_reacher_ids:
        raise ValueError("policy_target_context_decision_mismatch")
    if result.best_program_id != best.program_id:
        raise ValueError("policy_target_context_decision_mismatch")
    if result.remaining_gap_count != max(
        0, result.required_successes - best.conservative_level.successes
    ):
        raise ValueError("policy_target_context_decision_mismatch")

    if reaching:
        if selected.program_id not in minimum_spend_target_reacher_ids:
            raise ValueError("policy_target_context_program_not_selected_by_rule")
        selection_basis: Literal["minimum_spend_target_reacher", "best_eligible_level"] = (
            "minimum_spend_target_reacher"
        )
    else:
        if selected.program_id != best.program_id:
            raise ValueError("policy_target_context_program_not_selected_by_rule")
        selection_basis = "best_eligible_level"

    selected_gap = max(
        0,
        result.required_successes - selected.conservative_level.successes,
    )
    if audience is PolicyBundleAudience.READER:
        detail: PolicyTargetAudienceDetail = PolicyTargetReaderDetail(
            decision_summary=(
                "lowest_cost_target_reacher" if reaching else "best_available_with_gap"
            )
        )
    elif audience is PolicyBundleAudience.REVIEWER:
        feasible_ids = {row.program_id for row in eligible}
        detail = PolicyTargetReviewerDetail(
            candidate_comparisons=tuple(
                PolicyTargetCandidateComparison(
                    program_id=row.program_id,
                    spend=str(row.spend),
                    conservative_successes=row.conservative_level.successes,
                    feasible=row.program_id in feasible_ids,
                    reaches_target=row.conservative_level.exact() >= target,
                )
                for row in sorted(result.readings, key=lambda item: item.program_id)
            ),
            minimum_spend_target_reacher_ids=minimum_spend_target_reacher_ids,
        )
    elif audience is PolicyBundleAudience.EXPERT:
        world_rows = tuple(
            PolicyTargetExpertWorldTarget(
                world_id=row.world_id,
                successes=row.outcomes[result.target_metric].successes,
                target_reached=row.outcomes[result.target_metric].exact() >= target,
            )
            for row in sorted(selected.world_results, key=lambda item: item.world_id)
        )
        successes = tuple(row.successes for row in world_rows)
        detail = PolicyTargetExpertDetail(
            minimum_successes=min(successes),
            maximum_successes=max(successes),
            world_count=len(world_rows),
            world_target_results=world_rows,
        )
    else:
        detail = PolicyTargetMachineDetail(
            metric_id=result.target_metric,
            outcome_slot=result.outcome_slots[result.target_metric],
            denominator=result.outcome_basis[result.target_metric].denominator,
            window_days=result.outcome_basis[result.target_metric].window.window_days,
        )

    return PolicyTargetAudienceProjection(
        audience=audience,
        result_sha256=binding.result_sha256,
        budget=str(budget),
        selection_basis=selection_basis,
        remaining_gap_count=selected_gap,
        detail=detail,
    )


def _project_policy_target_result(
    result: PolicyTargetRead, binding: PolicyTargetContextBinding
) -> PolicyTargetContextProjection:
    """Check one owner read and project only the selected candidate coordinates."""
    if (
        result.result_ref != binding.result_ref
        or result.result_ref.manifest_profile_sha256 is None
        or policy_target_result_sha256(result) != binding.result_sha256
        or result.frontier_status != "proved_on_frozen_space"
        or result.remaining_program_ids
        or result.authority != "finite_candidate_comparison_only"
    ):
        raise ValueError("policy_target_context_result_not_current")
    if (
        result.target_metric not in result.outcome_basis
        or result.target_metric not in result.outcome_slots
    ):
        raise ValueError("policy_target_context_metric_not_bound")
    program = next(
        (item for item in result.readings if item.program_id == binding.program_id), None
    )
    if program is None or not program.hard_limits_pass or program.operational_limits:
        raise ValueError("policy_target_context_program_not_eligible")
    basis = result.outcome_basis[result.target_metric]
    if (
        program.conservative_level.denominator != basis.denominator
        or program.model_world_range.metric_id != result.target_metric
        or program.model_world_range.denominator != basis.denominator
        or {item.world_id for item in program.world_results}
        != set(program.model_world_range.included_world_ids)
        or set(result.world_refs) != set(program.model_world_range.included_world_ids)
        or any(result.target_metric not in item.outcomes for item in program.world_results)
        or any(
            item.outcomes[result.target_metric].denominator != basis.denominator
            for item in program.world_results
        )
        or not program.world_results
    ):
        raise ValueError("policy_target_context_outcome_basis_mismatch")
    worlds = tuple(
        PolicyTargetContextWorld(
            world_id=item.world_id,
            result_ref=item.result_ref,
            successes=item.outcomes[result.target_metric].successes,
            denominator=item.outcomes[result.target_metric].denominator,
        )
        for item in program.world_results
    )
    audience_projection = _audience_projection(result, binding, program)
    return PolicyTargetContextProjection(
        result_ref=result.result_ref,
        space_ref=result.space_ref,
        decision_ref=result.decision_ref,
        result_sha256=binding.result_sha256,
        cohort_alternative_id=result.cohort_alternative_id,
        program_id=program.program_id,
        channel=program.channel,
        capacity_required=program.capacity_required,
        delivery_days=program.delivery_days,
        spend=str(program.spend),
        resource_id=result.resource_id,
        resource_unit=result.resource_unit,
        currency=result.currency,
        target_metric=result.target_metric,
        outcome_slot=result.outcome_slots[result.target_metric],
        target_unit=result.unit,
        population_ref=basis.population_ref,
        target=str(result.target),
        required_successes=result.required_successes,
        denominator=basis.denominator,
        conservative_successes=program.conservative_level.successes,
        input_worlds=tuple(
            PolicyTargetContextInputWorld(world_id=world_id, world_ref=world_ref)
            for world_id, world_ref in sorted(result.world_refs.items())
        ),
        worlds=worlds,
        window=basis.window,
        audience_projection=audience_projection,
    )


def pin_policy_target_context(
    *,
    cas: FileSystemCAS,
    result_ref: ArtifactRef,
    program_id: str,
    tenant_id: str,
    cell_id: str,
    subject: str,
    audience: PolicyBundleAudience | None = None,
    principal_type: Literal["user", "service"] = "user",
) -> PolicyTargetContextBinding:
    """Create a local binding to the exact read that the profile accepted."""
    from polisyos.runtime.quality.policy_target_reachability import read_policy_target

    result = read_policy_target(cas, result_ref)
    binding = PolicyTargetContextBinding(
        result_ref=result_ref,
        program_id=program_id,
        tenant_id=tenant_id,
        cell_id=cell_id,
        subject=subject,
        audience=audience,
        principal_type=principal_type,
        result_sha256=policy_target_result_sha256(result),
    )
    _project_policy_target_result(result, binding)
    return binding
