"""Represent candidate policy portfolios and pairwise interaction assumptions."""

from __future__ import annotations

from decimal import Decimal
from enum import Enum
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


MAX_PORTFOLIO_POLICIES = 20


class PolicyPortfolio(KernelModel):
    """Bundle a feasible policy set plus pairwise interaction rules for portfolio search.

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

        if self.policies:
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

        return self

    @property
    def policy_ids(self) -> list[str]:
        return [policy.policy_id for policy in self.policies]

    def normalize_benefit_basis(self, base_benefits: Mapping[str, object]) -> dict[str, float]:
        """Validate and normalize the supplied finite numeric benefit basis."""
        policy_ids = set(self.policy_ids)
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

    @property
    def _excluded_pair_set(self) -> set[frozenset[str]]:
        """Return the current exclusion set without caching mutable model lists."""
        return {frozenset(pair) for pair in self.excluded_pairs}

    def is_valid_combination(self, active_policy_ids: set[str]) -> bool:
        active = set(active_policy_ids)
        policy_ids = set(self.policy_ids)
        required = set(self.required_policies)
        excluded_pairs = self._excluded_pair_set
        if self.policy_refs or self.total_budget_constraint is not None:
            return False
        if not active <= policy_ids:
            return False
        if self.max_active_policies is not None and len(active) > self.max_active_policies:
            return False

        if not required <= active:
            return False

        return all(not pair <= active for pair in excluded_pairs)

    def total_benefit(
        self,
        base_benefits: Mapping[str, float],
        *,
        active_policy_ids: set[str] | None = None,
        interaction_mode: InteractionMode | str = InteractionMode.PAIRWISE_ADDITIVE,
    ) -> float:
        active = set(self.policy_ids if active_policy_ids is None else active_policy_ids)
        policy_ids = set(self.policy_ids)
        if active - policy_ids:
            raise ValueError("active_policy_ids reference unknown policy")
        normalized_benefits = self.normalize_benefit_basis(base_benefits)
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
            total = base_total + interaction_total
            if not isfinite(total):
                raise PortfolioBenefitValidationError(
                    "portfolio_benefit_total_nonfinite",
                    "total_benefit must be finite",
                )
            return total

        if mode is InteractionMode.MULTIPLICATIVE:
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
        return self.interaction_matrix.completeness_warnings(
            self.policy_ids,
            min_non_neutral_density=min_non_neutral_density,
        )


__all__ = [
    "MAX_PORTFOLIO_POLICIES",
    "InteractionMatrix",
    "InteractionType",
    "PolicyInteraction",
    "PolicyPortfolio",
    "PortfolioBenefitValidationError",
]
