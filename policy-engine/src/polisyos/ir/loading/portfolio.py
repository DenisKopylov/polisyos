"""Represent candidate portfolios, shared resources, and interaction assumptions."""

from __future__ import annotations

from bisect import bisect_left
from dataclasses import dataclass
from decimal import Decimal
from enum import Enum
from fractions import Fraction
from math import isfinite
from numbers import Real
from typing import TYPE_CHECKING, Literal

from pydantic import Field, model_validator

from polisyos.ir.governance.policy_spec import (
    ARTIFACT_ID_PATTERN,
    ID_PATTERN,
    SCHEMA_VERSION_PATTERN,
    PolicySpec,
)
from polisyos.ir.kernel.base import KernelModel
from polisyos.ir.kernel.numbers import NonNegativeDecimal

if TYPE_CHECKING:
    from collections.abc import Mapping

    from polisyos.ir.model_layer.types import TranslatableString
else:
    from polisyos.ir.model_layer.types import TranslatableString


class InteractionType(str, Enum):
    """Qualitative label for how two policies interact in a portfolio."""

    SYNERGY = "synergy"
    NEUTRAL = "neutral"
    CANNIBALIZATION = "cannibalization"
    SUBSTITUTION = "substitution"
    CONFLICT = "conflict"


class InteractionMode(str, Enum):
    """Interaction aggregation mode for portfolio scoring."""

    PAIRWISE_ADDITIVE = "pairwise_additive"
    MULTIPLICATIVE = "multiplicative"


PortfolioBenefitCoverageReason = Literal[
    "portfolio_benefit_values_invalid",
    "portfolio_benefit_total_nonfinite",
]


class PortfolioBenefitValidationError(ValueError):
    """A benefit value or computed portfolio benefit cannot support scoring."""

    def __init__(self, reason: PortfolioBenefitCoverageReason, message: str) -> None:
        self.reason = reason
        super().__init__(message)


def _normalize_portfolio_benefits(
    policy_ids: set[str], base_benefits: Mapping[str, object]
) -> dict[str, float]:
    if set(base_benefits) - policy_ids:
        raise ValueError("base_benefits reference unknown policy")
    normalized: dict[str, float] = {}
    for policy_id, value in base_benefits.items():
        if isinstance(value, bool) or not isinstance(value, (Real, Decimal)):
            raise PortfolioBenefitValidationError(
                "portfolio_benefit_values_invalid",
                "base_benefits values must be finite real numbers",
            )
        try:
            numeric_value = float(value)
        except (OverflowError, TypeError, ValueError) as exc:
            raise PortfolioBenefitValidationError(
                "portfolio_benefit_values_invalid",
                "base_benefits values must be finite real numbers",
            ) from exc
        if not isfinite(numeric_value):
            raise PortfolioBenefitValidationError(
                "portfolio_benefit_values_invalid",
                "base_benefits values must be finite real numbers",
            )
        normalized[policy_id] = numeric_value
    return normalized


class PolicyInteraction(KernelModel):
    """Pairwise interaction metadata between two portfolio policies."""

    policy_a_id: str = Field(..., pattern=ID_PATTERN)
    policy_b_id: str = Field(..., pattern=ID_PATTERN)
    interaction_type: InteractionType = Field(default=InteractionType.NEUTRAL)
    coefficient: float = Field(
        default=1.0,
        description=(
            "Relative interaction coefficient. 1.0=neutral, >1.0=synergy, <1.0=negative effect."
        ),
    )
    symmetric: bool = Field(default=True)
    evidence_ref: str | None = Field(default=None, pattern=ARTIFACT_ID_PATTERN)
    notes: list[str] = Field(default_factory=list, max_length=10)


class InteractionMatrix(KernelModel):
    """Matrix-like interaction layer with clamped additive pairwise effects."""

    interactions: list[PolicyInteraction] = Field(default_factory=list)
    default_interaction: InteractionType = Field(default=InteractionType.NEUTRAL)
    default_coefficient: float = Field(default=1.0)
    max_pairwise_relative_effect: float = Field(
        default=0.5,
        ge=0.0,
        description=(
            "Clamp for additive pairwise delta as share of average base benefit per pair."
        ),
    )
    legacy_min_multiplier: float = Field(
        default=0.25,
        gt=0.0,
        description="Lower clamp for legacy multiplicative interaction mode.",
    )
    legacy_max_multiplier: float = Field(
        default=2.0,
        gt=0.0,
        description="Upper clamp for legacy multiplicative interaction mode.",
    )

    @property
    def _interaction_index(self) -> dict[tuple[str, str], PolicyInteraction]:
        """Build the index from current mutable interaction records."""
        index: dict[tuple[str, str], PolicyInteraction] = {}
        for interaction in self.interactions:
            key = (interaction.policy_a_id, interaction.policy_b_id)
            index.setdefault(key, interaction)
            if interaction.symmetric:
                reverse_key = (interaction.policy_b_id, interaction.policy_a_id)
                index.setdefault(reverse_key, interaction)
        return index

    def get_interaction(self, policy_a_id: str, policy_b_id: str) -> PolicyInteraction | None:
        return self._interaction_index.get((policy_a_id, policy_b_id))

    def get_coefficient(self, policy_a_id: str, policy_b_id: str) -> float:
        return self._lookup_coefficient(self._interaction_index, policy_a_id, policy_b_id)

    def _lookup_coefficient(
        self,
        index: Mapping[tuple[str, str], PolicyInteraction],
        policy_a_id: str,
        policy_b_id: str,
    ) -> float:
        interaction = index.get((policy_a_id, policy_b_id))
        if interaction is None:
            return self.default_coefficient
        return interaction.coefficient

    def pairwise_delta(
        self,
        *,
        policy_a_id: str,
        policy_b_id: str,
        base_a: float,
        base_b: float,
    ) -> float:
        """Additive pairwise effect with relative clamp.

        Delta_ij = clamp((coef_ij - 1) * avg(base_i, base_j), ± cap).
        """

        coefficient = self.get_coefficient(policy_a_id, policy_b_id)
        return self._clamped_delta(coefficient, base_a, base_b)

    def _clamped_delta(self, coefficient: float, base_a: float, base_b: float) -> float:
        average_base = 0.5 * float(base_a) + 0.5 * float(base_b)
        raw_delta = (coefficient - 1.0) * average_base

        cap = self.max_pairwise_relative_effect * abs(average_base)
        if raw_delta > cap:
            return cap
        if raw_delta < -cap:
            return -cap
        return raw_delta

    def clamp_multiplier(self, multiplier: float) -> float:
        lower = min(self.legacy_min_multiplier, self.legacy_max_multiplier)
        upper = max(self.legacy_min_multiplier, self.legacy_max_multiplier)
        if multiplier < lower:
            return lower
        if multiplier > upper:
            return upper
        return multiplier

    def completeness_warnings(
        self,
        policy_ids: list[str],
        *,
        min_non_neutral_density: float = 0.1,
    ) -> list[str]:
        n = len(policy_ids)
        total_pairs = (n * (n - 1)) // 2
        if total_pairs <= 0:
            return []

        non_neutral_pairs = 0
        seen_pairs: set[tuple[str, str]] = set()
        for interaction in self.interactions:
            pair = (
                min(interaction.policy_a_id, interaction.policy_b_id),
                max(interaction.policy_a_id, interaction.policy_b_id),
            )
            if pair in seen_pairs:
                continue
            seen_pairs.add(pair)
            if abs(interaction.coefficient - self.default_coefficient) > 1e-12:
                non_neutral_pairs += 1

        density = non_neutral_pairs / total_pairs
        if density >= min_non_neutral_density:
            return []
        return [
            (
                "interaction matrix density is low "
                f"({density:.2%}); verify that key synergy/cannibalization pairs were not omitted"
            )
        ]


class JointInteraction(KernelModel):
    """Candidate incremental effect involving three or more policies.

    ``additive_delta`` is additional to the listed individual and pairwise
    effects. An evidence reference names a proposed source, not a verified
    causal relationship or an assertion of complete interaction coverage.
    """

    policy_ids: list[str] = Field(min_length=3)
    additive_delta: float = Field(strict=True)
    evidence_ref: str | None = Field(default=None, pattern=ARTIFACT_ID_PATTERN)

    @model_validator(mode="after")
    def validate_interaction(self) -> JointInteraction:
        if len(set(self.policy_ids)) != len(self.policy_ids):
            raise ValueError("joint interaction policy ids must be unique")
        if not isfinite(self.additive_delta):
            raise ValueError("joint interaction effect must be finite")
        return self


class PortfolioResourceDimension(KernelModel):
    """Dimension and, for money, its currency and nominal year."""

    kind: Literal["quantity", "money"]
    unit: str = Field(min_length=1)
    currency: str | None = Field(default=None, pattern=r"^[A-Z]{3}$")
    nominal_year: int | None = Field(default=None, ge=1, strict=True)

    @model_validator(mode="after")
    def validate_dimension(self) -> PortfolioResourceDimension:
        if self.kind == "money" and (self.currency in (None, "XXX") or self.nominal_year is None):
            raise ValueError("money dimension requires a currency and nominal year")
        if self.kind == "quantity" and (self.currency is not None or self.nominal_year is not None):
            raise ValueError("quantity dimension cannot carry a money denomination")
        return self


class PortfolioResourceCapacity(KernelModel):
    """One explicitly stated capacity, in a period or over a whole stock."""

    period_index: int | None = Field(default=None, ge=0, strict=True)
    amount: NonNegativeDecimal

    @model_validator(mode="after")
    def validate_amount(self) -> PortfolioResourceCapacity:
        if not self.amount.is_finite():
            raise ValueError("resource capacity must be finite")
        return self


class PortfolioResourcePool(KernelModel):
    """Scenario capacity for one explicitly identified institutional resource.

    Stock capacity applies across the entire schedule. Renewable capacity is
    separately stated for every covered period. Source references identify
    candidate evidence and do not establish institutional authority.
    """

    resource_ref: str = Field(min_length=1)
    owner_ref: str = Field(min_length=1)
    resource_kind: Literal["renewable", "stock"]
    dimension: PortfolioResourceDimension
    period_unit: str = Field(min_length=1)
    period_origin_ref: str | None = Field(default=None, min_length=1)
    capacities: list[PortfolioResourceCapacity] = Field(min_length=1)
    source_ref: str | None = Field(default=None, pattern=ARTIFACT_ID_PATTERN)

    @model_validator(mode="after")
    def validate_capacities(self) -> PortfolioResourcePool:
        periods = [entry.period_index for entry in self.capacities]
        if self.resource_kind == "stock":
            if periods != [None]:
                raise ValueError("stock requires exactly one unperiodized capacity")
        elif None in periods or len(periods) != len(set(periods)):
            raise ValueError("renewable capacity requires unique explicit periods")
        return self


class PortfolioResourceDemand(KernelModel):
    """One policy's resource requirement per period in a proposed schedule."""

    demand_id: str = Field(min_length=1)
    policy_id: str = Field(pattern=ID_PATTERN)
    resource_ref: str | None = Field(default=None, min_length=1)
    owner_ref: str | None = Field(default=None, min_length=1)
    dimension: PortfolioResourceDimension
    period_unit: str = Field(min_length=1)
    period_origin_ref: str | None = Field(default=None, min_length=1)
    period_start: int = Field(ge=0, strict=True)
    period_count: int = Field(ge=1, strict=True)
    amount_per_period: NonNegativeDecimal
    population_ref: str | None = Field(default=None, min_length=1)
    source_ref: str | None = Field(default=None, pattern=ARTIFACT_ID_PATTERN)

    @model_validator(mode="after")
    def validate_amount(self) -> PortfolioResourceDemand:
        if not self.amount_per_period.is_finite():
            raise ValueError("resource demand must be finite")
        return self


class PortfolioResourcePlan(KernelModel):
    """Candidate resource schedule with its declared policy coverage.

    A covered policy without demands declares a zero-demand scenario. The
    declaration does not independently establish completeness or authority.
    """

    covered_policy_ids: list[str]
    pools: list[PortfolioResourcePool]
    demands: list[PortfolioResourceDemand]

    @model_validator(mode="after")
    def validate_plan(self) -> PortfolioResourcePlan:
        if len(set(self.covered_policy_ids)) != len(self.covered_policy_ids):
            raise ValueError("covered policy ids must be unique")
        pool_ids = [pool.resource_ref for pool in self.pools]
        if len(set(pool_ids)) != len(pool_ids):
            raise ValueError("resource pool ids must be unique")
        demand_ids = [demand.demand_id for demand in self.demands]
        if len(set(demand_ids)) != len(demand_ids):
            raise ValueError("resource demand ids must be unique")
        if any(item.policy_id not in self.covered_policy_ids for item in self.demands):
            raise ValueError("resource demand policy is outside declared coverage")
        return self

    def assess(
        self, active_policy_ids: set[str], *, arithmetic_digit_budget: int | None = None
    ) -> PortfolioResourceAssessment:
        """Reconcile selected demands without requiring an inline portfolio roster.

        The calling program must independently bind the selected policy IDs to
        its complete set of parts. This method checks the plan's stated coverage.
        ``arithmetic_digit_budget`` is a trusted executor resource profile,
        resolved against the runtime's permitted memory before being supplied.
        An untrusted candidate or user request must not set that parameter.
        """
        budget = _resolve_resource_arithmetic_budget(arithmetic_digit_budget)
        try:
            plan = PortfolioResourcePlan.model_validate(self.model_dump(mode="python"))
            return _assess_portfolio_resources(
                plan, set(active_policy_ids), arithmetic_digit_budget=budget
            )
        except (AttributeError, TypeError, ValueError, OverflowError):
            return PortfolioResourceAssessment("not_established", "resource_plan_invalid")


@dataclass(frozen=True, slots=True)
class PortfolioResourceAssessment:
    """Recomputed candidate-schedule load, without a claim of external authority."""

    status: Literal["fit", "exceeded", "not_established"]
    reason: str | None = None
    resource_ref: str | None = None
    period_index: int | None = None
    load: Decimal | None = None
    capacity: Decimal | None = None
    shortage: Decimal | None = None
    arithmetic_digits_required: int | None = None
    arithmetic_digit_budget: int | None = None


@dataclass(frozen=True, slots=True)
class PortfolioCombinationAssessment:
    """Structural and declared-resource assessment of a proposed combination."""

    status: Literal["valid", "invalid", "not_established"]
    reason: str | None = None
    resources: PortfolioResourceAssessment | None = None


def _fraction_to_decimal(value: Fraction) -> Decimal:
    """Convert exact finite-decimal arithmetic without ambient-context rounding."""
    denominator = value.denominator
    twos = (denominator & -denominator).bit_length() - 1
    denominator >>= twos
    fives = 0
    while denominator % 5 == 0:
        denominator //= 5
        fives += 1
    if denominator != 1:
        raise ValueError("resource arithmetic is not a finite decimal")
    scale = max(twos, fives)
    numerator = value.numerator * (2 ** (scale - twos)) * (5 ** (scale - fives))
    integer = Decimal(numerator).as_tuple()
    return Decimal((integer.sign, integer.digits, -scale))


DEFAULT_RESOURCE_ARITHMETIC_DIGIT_BUDGET = 4096


def _resolve_resource_arithmetic_budget(value: int | None) -> int:
    if value is None:
        return DEFAULT_RESOURCE_ARITHMETIC_DIGIT_BUDGET
    if type(value) is not int or value < 1:
        raise ValueError("resource arithmetic digit budget must be a positive integer")
    return value


def _resource_arithmetic_digits(
    capacities: list[PortfolioResourceCapacity],
    demands: list[PortfolioResourceDemand],
    *,
    stock: bool,
) -> int:
    """Bound exact integer expansion before constructing any Fraction values."""
    amounts = [item.amount for item in capacities]
    amounts.extend(item.amount_per_period for item in demands)
    if not amounts:
        return 1
    # Include zero with an extreme exponent too. Its Decimal-to-Fraction
    # conversion must never be reached under an undersized profile.
    smallest_exponent = min(0, *(item.as_tuple().exponent for item in amounts))
    largest_place = max(0, *(item.adjusted() for item in amounts))
    # Decimal exponents can be enormous in a tiny input. This calculation is
    # on their integer metadata, without expanding either power of ten.
    summed_values_digits = len(str(max(1, len(demands))))
    period_count_digits = (
        max(
            (item.period_count.bit_length() * 30103 // 100000 + 1 for item in demands),
            default=1,
        )
        if stock
        else 0
    )
    return largest_place - smallest_exponent + 2 + summed_values_digits + period_count_digits


def _assess_portfolio_resources(
    plan: PortfolioResourcePlan, active: set[str], *, arithmetic_digit_budget: int
) -> PortfolioResourceAssessment:
    """Reconcile all selected demands against the named candidate capacities."""
    # The public plan consumer has revalidated all nested mutable lists.
    if active - set(plan.covered_policy_ids):
        return PortfolioResourceAssessment("not_established", "resource_policy_coverage_missing")

    pools = {pool.resource_ref: pool for pool in plan.pools}
    grouped: dict[str, list[PortfolioResourceDemand]] = {}
    for demand in plan.demands:
        if demand.policy_id not in active:
            continue
        if demand.resource_ref is None or demand.resource_ref not in pools:
            return PortfolioResourceAssessment("not_established", "resource_identity_missing")
        pool = pools[demand.resource_ref]
        if demand.owner_ref is None or demand.owner_ref != pool.owner_ref:
            return PortfolioResourceAssessment(
                "not_established", "resource_owner_unmatched", pool.resource_ref
            )
        if demand.dimension != pool.dimension:
            return PortfolioResourceAssessment(
                "not_established", "resource_dimension_mismatch", pool.resource_ref
            )
        if demand.period_unit != pool.period_unit:
            return PortfolioResourceAssessment(
                "not_established", "resource_period_unit_mismatch", pool.resource_ref
            )
        if not demand.period_origin_ref or demand.period_origin_ref != pool.period_origin_ref:
            return PortfolioResourceAssessment(
                "not_established", "resource_period_origin_unmatched", pool.resource_ref
            )
        grouped.setdefault(pool.resource_ref, []).append(demand)

    for resource_ref in sorted(grouped):
        demands = grouped[resource_ref]
        pool = pools[resource_ref]
        selected_capacities = pool.capacities
        if pool.resource_kind == "renewable":
            ordered_capacities = sorted(
                pool.capacities,
                key=lambda entry: entry.period_index if entry.period_index is not None else -1,
            )
            periods = [
                entry.period_index for entry in ordered_capacities if entry.period_index is not None
            ]
            intervals: list[tuple[int, int]] = []
            for demand in demands:
                position = bisect_left(periods, demand.period_start)
                end = demand.period_start + demand.period_count - 1
                if (
                    position + demand.period_count > len(periods)
                    or periods[position] != demand.period_start
                    or periods[position + demand.period_count - 1] != end
                ):
                    return PortfolioResourceAssessment(
                        "not_established",
                        "resource_capacity_period_missing",
                        resource_ref,
                        demand.period_start,
                    )
                intervals.append((position, position + demand.period_count))
            merged: list[tuple[int, int]] = []
            for start, stop in sorted(intervals):
                if merged and start <= merged[-1][1]:
                    prior_start, prior_stop = merged[-1]
                    merged[-1] = (prior_start, max(prior_stop, stop))
                else:
                    merged.append((start, stop))
            selected_capacities = [
                entry for start, stop in merged for entry in ordered_capacities[start:stop]
            ]
        digits = _resource_arithmetic_digits(
            selected_capacities, demands, stock=pool.resource_kind == "stock"
        )
        if digits > arithmetic_digit_budget:
            return PortfolioResourceAssessment(
                "not_established",
                "resource_arithmetic_digit_budget_exceeded",
                resource_ref,
                arithmetic_digits_required=digits,
                arithmetic_digit_budget=arithmetic_digit_budget,
            )
        if pool.resource_kind == "stock":
            load = sum(
                (Fraction(item.amount_per_period) * item.period_count for item in demands),
                Fraction(0),
            )
            capacity = Fraction(pool.capacities[0].amount)
            if load > capacity:
                return PortfolioResourceAssessment(
                    "exceeded",
                    "resource_capacity_exceeded",
                    resource_ref,
                    None,
                    _fraction_to_decimal(load),
                    _fraction_to_decimal(capacity),
                    _fraction_to_decimal(load - capacity),
                )
            continue

        by_period = {entry.period_index: Fraction(entry.amount) for entry in selected_capacities}
        periods = sorted(period for period in by_period if period is not None)
        changes: dict[int, Fraction] = {}
        for demand in demands:
            end = demand.period_start + demand.period_count - 1
            amount = Fraction(demand.amount_per_period)
            changes[demand.period_start] = changes.get(demand.period_start, Fraction(0)) + amount
            changes[end + 1] = changes.get(end + 1, Fraction(0)) - amount
        change_periods = sorted(changes)
        change_index = 0
        load = Fraction(0)
        for period in periods:
            while change_index < len(change_periods) and change_periods[change_index] <= period:
                load += changes[change_periods[change_index]]
                change_index += 1
            capacity = by_period[period]
            if load > capacity:
                return PortfolioResourceAssessment(
                    "exceeded",
                    "resource_capacity_exceeded",
                    resource_ref,
                    period,
                    _fraction_to_decimal(load),
                    _fraction_to_decimal(capacity),
                    _fraction_to_decimal(load - capacity),
                )
    return PortfolioResourceAssessment("fit")


def _assess_portfolio_roster(
    source: PolicyPortfolio,
    policy_ids: set[str],
    active: set[str],
    *,
    arithmetic_digit_budget: int,
) -> PortfolioCombinationAssessment:
    """Apply one candidate constraint calculation to an already verified roster."""
    if source.total_budget_constraint is not None:
        return PortfolioCombinationAssessment("not_established", "portfolio_cost_evidence_missing")
    if not active <= policy_ids:
        return PortfolioCombinationAssessment("invalid", "unknown_policy")
    if source.max_active_policies is not None and len(active) > source.max_active_policies:
        return PortfolioCombinationAssessment("invalid", "max_active_policies_exceeded")
    if not set(source.required_policies) <= active:
        return PortfolioCombinationAssessment("invalid", "required_policy_missing")
    if any(frozenset(pair) <= active for pair in source.excluded_pairs):
        return PortfolioCombinationAssessment("invalid", "excluded_pair_selected")
    try:
        source._validated_joint_interactions(policy_ids)
    except (AttributeError, TypeError, ValueError):
        return PortfolioCombinationAssessment("not_established", "joint_interactions_invalid")
    if source.resource_plan is None:
        return PortfolioCombinationAssessment("valid")
    if source.schema_version != "1.1":
        return PortfolioCombinationAssessment("not_established", "resource_schema_mismatch")
    try:
        plan = PortfolioResourcePlan.model_validate(source.resource_plan.model_dump(mode="python"))
        if set(plan.covered_policy_ids) - policy_ids:
            return PortfolioCombinationAssessment("not_established", "resource_policy_unknown")
        resource = plan.assess(active, arithmetic_digit_budget=arithmetic_digit_budget)
    except (AttributeError, TypeError, ValueError, OverflowError):
        return PortfolioCombinationAssessment("not_established", "resource_plan_invalid")
    if resource.status == "exceeded":
        return PortfolioCombinationAssessment("invalid", resource.reason, resource)
    if resource.status == "not_established":
        return PortfolioCombinationAssessment("not_established", resource.reason, resource)
    return PortfolioCombinationAssessment("valid", resources=resource)


MAX_PORTFOLIO_POLICIES = 20


class PolicyPortfolio(KernelModel):
    """Bundle candidate policies, resource schedules, and interaction assumptions.

    Use ``policies`` for inline candidate specs, ``policy_refs`` when candidates
    are stored externally, and ``interaction_matrix`` plus cardinality/exclusion
    constraints to evaluate portfolio feasibility and total benefit.
    """

    schema_version: str = Field("1.0", pattern=SCHEMA_VERSION_PATTERN)

    portfolio_id: str = Field(..., pattern=ID_PATTERN)
    problem_frame_ref: str | None = Field(default=None, pattern=ARTIFACT_ID_PATTERN)

    policies: list[PolicySpec] = Field(default_factory=list, max_length=MAX_PORTFOLIO_POLICIES)
    policy_refs: list[str] = Field(default_factory=list)

    interaction_matrix: InteractionMatrix = Field(default_factory=InteractionMatrix)
    joint_interactions: list[JointInteraction] = Field(
        default_factory=list, exclude_if=lambda value: not value
    )
    resource_plan: PortfolioResourcePlan | None = Field(
        default=None, exclude_if=lambda value: value is None
    )

    max_active_policies: int | None = Field(default=None, ge=1)
    total_budget_constraint: float | None = Field(default=None, ge=0.0)
    required_policies: list[str] = Field(default_factory=list)
    excluded_pairs: list[tuple[str, str]] = Field(default_factory=list)

    name: TranslatableString | None = None
    description: str | None = Field(default=None, max_length=2000)
    labels: list[str] = Field(default_factory=list, max_length=20)
    notes: list[str] = Field(default_factory=list, max_length=50)

    @model_validator(mode="after")
    def validate_portfolio(self) -> PolicyPortfolio:
        if self.schema_version == "1.0" and (self.resource_plan or self.joint_interactions):
            if "schema_version" in self.model_fields_set:
                raise ValueError("resource and joint semantics require portfolio schema 1.1")
            object.__setattr__(self, "schema_version", "1.1")
        if (self.resource_plan or self.joint_interactions) and self.schema_version != "1.1":
            raise ValueError("resource and joint semantics require portfolio schema 1.1")
        policy_ids = [policy.policy_id for policy in self.policies]
        unique_ids = set(policy_ids)
        if len(unique_ids) != len(policy_ids):
            raise ValueError("policies contain duplicate policy_id")

        required = set(self.required_policies)
        excluded = [frozenset(pair) for pair in self.excluded_pairs]
        if any(pair <= required for pair in excluded):
            raise ValueError("required_policies conflict with excluded_pairs")

        if (
            self.max_active_policies is not None
            and len(self.required_policies) > self.max_active_policies
        ):
            raise ValueError("required_policies cannot exceed max_active_policies")

        if self.policies and not self.policy_refs:
            for req in self.required_policies:
                if req not in unique_ids:
                    raise ValueError(f"required_policy '{req}' not found in policies")

            for left, right in self.excluded_pairs:
                if left not in unique_ids or right not in unique_ids:
                    raise ValueError(f"excluded_pair ({left}, {right}) references unknown policy")

            for interaction in self.interaction_matrix.interactions:
                if interaction.policy_a_id not in unique_ids:
                    raise ValueError(
                        f"interaction references unknown policy: {interaction.policy_a_id}"
                    )
                if interaction.policy_b_id not in unique_ids:
                    raise ValueError(
                        f"interaction references unknown policy: {interaction.policy_b_id}"
                    )

        # Referenced policy identities are resolved by the CAS owner. While
        # unresolved, validate the interaction shapes without inventing a roster.
        joint_ids = (
            unique_ids
            | {policy_id for item in self.joint_interactions for policy_id in item.policy_ids}
            if self.policy_refs
            else unique_ids
        )
        self._validated_joint_interactions(joint_ids)
        if (
            self.resource_plan is not None
            and not self.policy_refs
            and set(self.resource_plan.covered_policy_ids) - unique_ids
        ):
            raise ValueError("resource plan references unknown policy")

        return self

    @property
    def policy_ids(self) -> list[str]:
        ids = [policy.policy_id for policy in self.policies]
        if len(ids) != len(set(ids)):
            raise ValueError("policies contain duplicate policy_id")
        return ids

    def normalize_benefit_basis(self, base_benefits: Mapping[str, object]) -> dict[str, float]:
        """Validate and normalize the supplied finite numeric benefit basis."""
        self = PolicyPortfolio.model_validate(self.model_dump(mode="python"))
        if self.policy_refs:
            raise ValueError("policy_references_unresolved")
        return _normalize_portfolio_benefits(set(self.policy_ids), base_benefits)

    @property
    def _excluded_pair_set(self) -> set[frozenset[str]]:
        """Return the current exclusion set without caching mutable model lists."""
        return {frozenset(pair) for pair in self.excluded_pairs}

    def _validated_joint_interactions(self, policy_ids: set[str]) -> list[JointInteraction]:
        if self.schema_version != "1.1" and self.joint_interactions:
            raise ValueError("joint semantics require portfolio schema 1.1")
        interactions: list[JointInteraction] = []
        seen: set[frozenset[str]] = set()
        for item in self.joint_interactions:
            interaction = JointInteraction.model_validate(item.model_dump(mode="python"))
            ids = frozenset(interaction.policy_ids)
            if ids - policy_ids:
                raise ValueError("joint interaction references unknown policy")
            if ids in seen:
                raise ValueError("joint interaction repeats the same policy set")
            seen.add(ids)
            interactions.append(interaction)
        return interactions

    def joint_effect_coverage(
        self, active_policy_ids: set[str]
    ) -> Literal["not_applicable", "not_established"]:
        """Describe whether higher-order causal effects have been established.

        A list of incremental candidate effects is useful for scenario scoring,
        but does not establish the completeness or validity of a world model.
        """
        self = PolicyPortfolio.model_validate(self.model_dump(mode="python"))
        if self.policy_refs:
            raise ValueError("policy_references_unresolved")
        active = set(active_policy_ids)
        policy_ids = set(self.policy_ids)
        if active - policy_ids:
            raise ValueError("active_policy_ids reference unknown policy")
        self._validated_joint_interactions(policy_ids)
        return "not_applicable" if len(active) < 3 else "not_established"

    def assess_combination(
        self, active_policy_ids: set[str], *, arithmetic_digit_budget: int | None = None
    ) -> PortfolioCombinationAssessment:
        """Recompute the selected candidate's structural and declared-resource constraints.

        A valid candidate assessment is scoped to the supplied scenario. It
        does not establish the completeness, admissibility, or provenance of
        the stated resources, demands, or modelled causal effects. An explicit
        ``arithmetic_digit_budget`` is a trusted, admitted executor profile,
        never an arbitrary value from a candidate or user request.
        """
        arithmetic_digit_budget = _resolve_resource_arithmetic_budget(arithmetic_digit_budget)
        try:
            self = PolicyPortfolio.model_validate(self.model_dump(mode="python"))
        except (AttributeError, TypeError, ValueError):
            return PortfolioCombinationAssessment("not_established", "portfolio_definition_invalid")
        active = set(active_policy_ids)
        policy_ids = set(self.policy_ids)
        if self.policy_refs:
            return PortfolioCombinationAssessment("not_established", "policy_references_unresolved")
        return _assess_portfolio_roster(
            self, policy_ids, active, arithmetic_digit_budget=arithmetic_digit_budget
        )

    def is_valid_combination(
        self, active_policy_ids: set[str], *, arithmetic_digit_budget: int | None = None
    ) -> bool:
        """Return whether the candidate combination passes its supplied constraints."""
        return (
            self.assess_combination(
                active_policy_ids, arithmetic_digit_budget=arithmetic_digit_budget
            ).status
            == "valid"
        )

    def total_benefit(
        self,
        base_benefits: Mapping[str, float],
        *,
        active_policy_ids: set[str] | None = None,
        interaction_mode: InteractionMode | str = InteractionMode.PAIRWISE_ADDITIVE,
    ) -> float:
        self = PolicyPortfolio.model_validate(self.model_dump(mode="python"))
        if self.policy_refs:
            raise ValueError("policy_references_unresolved")
        return self._total_benefit_for_roster(
            set(self.policy_ids),
            base_benefits,
            active_policy_ids=active_policy_ids,
            interaction_mode=interaction_mode,
        )

    def _total_benefit_for_roster(
        self,
        policy_ids: set[str],
        base_benefits: Mapping[str, float],
        *,
        active_policy_ids: set[str] | None = None,
        interaction_mode: InteractionMode | str = InteractionMode.PAIRWISE_ADDITIVE,
    ) -> float:
        """Score a roster independently verified by the owning consumer."""
        active = set(policy_ids if active_policy_ids is None else active_policy_ids)
        if active - policy_ids:
            raise ValueError("active_policy_ids reference unknown policy")
        normalized_benefits = _normalize_portfolio_benefits(policy_ids, base_benefits)
        if active - set(normalized_benefits):
            raise ValueError("base_benefits missing active policy")
        filtered_active = sorted(active)
        try:
            mode = (
                interaction_mode
                if isinstance(interaction_mode, InteractionMode)
                else InteractionMode(interaction_mode)
            )
        except ValueError as exc:
            raise ValueError(
                "interaction_mode must be one of: pairwise_additive, multiplicative"
            ) from exc

        # Rebuild once per score. The exposed interaction list can change
        # between scores, but it must not be rescanned for every pair.
        matrix = self.interaction_matrix
        index = matrix._interaction_index
        joint_interactions = self._validated_joint_interactions(policy_ids)
        if mode is InteractionMode.PAIRWISE_ADDITIVE:
            base_total = sum(normalized_benefits[policy_id] for policy_id in filtered_active)
            interaction_total = 0.0

            for idx, policy_a_id in enumerate(filtered_active):
                for policy_b_id in filtered_active[idx + 1 :]:
                    interaction_total += matrix._clamped_delta(
                        matrix._lookup_coefficient(index, policy_a_id, policy_b_id),
                        base_a=normalized_benefits[policy_a_id],
                        base_b=normalized_benefits[policy_b_id],
                    )
            joint_total = sum(
                interaction.additive_delta
                for interaction in sorted(
                    joint_interactions, key=lambda item: tuple(sorted(item.policy_ids))
                )
                if set(interaction.policy_ids) <= active
            )
            total = base_total + interaction_total + joint_total
            if not isfinite(total):
                raise PortfolioBenefitValidationError(
                    "portfolio_benefit_total_nonfinite",
                    "total_benefit must be finite",
                )
            return total

        if mode is InteractionMode.MULTIPLICATIVE:
            if any(set(interaction.policy_ids) <= active for interaction in joint_interactions):
                raise ValueError("joint additive effects require pairwise_additive mode")
            total = 0.0
            for policy_a_id in filtered_active:
                multiplier = 1.0
                for policy_b_id in filtered_active:
                    if policy_b_id == policy_a_id:
                        continue
                    multiplier *= matrix._lookup_coefficient(index, policy_a_id, policy_b_id)
                    multiplier = self.interaction_matrix.clamp_multiplier(multiplier)
                total += normalized_benefits[policy_a_id] * multiplier
            if not isfinite(total):
                raise PortfolioBenefitValidationError(
                    "portfolio_benefit_total_nonfinite",
                    "total_benefit must be finite",
                )
            return total

        raise ValueError("interaction_mode must be one of: pairwise_additive, multiplicative")

    def completeness_warnings(self, *, min_non_neutral_density: float = 0.1) -> list[str]:
        self = PolicyPortfolio.model_validate(self.model_dump(mode="python"))
        warnings = self.interaction_matrix.completeness_warnings(
            self.policy_ids,
            min_non_neutral_density=min_non_neutral_density,
        )
        if self.joint_effect_coverage(set(self.policy_ids)) == "not_established":
            warnings.append("higher-order causal interaction coverage is not established")
        return warnings


__all__ = [
    "DEFAULT_RESOURCE_ARITHMETIC_DIGIT_BUDGET",
    "MAX_PORTFOLIO_POLICIES",
    "InteractionMatrix",
    "InteractionType",
    "JointInteraction",
    "PolicyInteraction",
    "PolicyPortfolio",
    "PortfolioBenefitValidationError",
    "PortfolioCombinationAssessment",
    "PortfolioResourceAssessment",
    "PortfolioResourceCapacity",
    "PortfolioResourceDemand",
    "PortfolioResourceDimension",
    "PortfolioResourcePlan",
    "PortfolioResourcePool",
]
