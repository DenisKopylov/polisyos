"""Resolve candidate portfolio policy references to selected local CAS views."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import asdict
from typing import TYPE_CHECKING, Any, Literal

from polisyos.core.artifacts import (
    ArtifactRef,
    CoreJsonReadLimits,
    artifact_ref_identity_key,
    read_core_json_artifact_bounded,
    validate_core_model_bounded_read,
)
from polisyos.ir.governance import PolicySpec
from polisyos.ir.loading import (
    InteractionMode,
    PolicyPortfolio,
    PortfolioCombinationAssessment,
)
from polisyos.ir.loading import (
    assess_portfolio_roster as _assess_portfolio_roster,
)
from polisyos.ir.loading import (
    normalize_portfolio_benefits as _normalize_portfolio_benefits,
)
from polisyos.ir.loading import (
    resolve_resource_arithmetic_budget as _resolve_resource_arithmetic_budget,
)

if TYPE_CHECKING:
    from polisyos.core.artifacts import ArtifactStore


def _selected_policy(
    store: ArtifactStore, ref: ArtifactRef, *, limits: CoreJsonReadLimits
) -> PolicySpec:
    """Open one exact canonical JSON policy view without conferring authority."""
    if ref.kind != "ir.policy_spec" or ref.media_type != "application/json":
        raise ValueError("portfolio_selected_policy_kind_mismatch")
    if ref.manifest_profile_sha256 is None:
        raise ValueError("portfolio_selected_policy_profile_missing")
    selected = read_core_json_artifact_bounded(store, ref, limits=limits)
    if (
        artifact_ref_identity_key(selected.effective_ref) != artifact_ref_identity_key(ref)
        or selected.manifest.kind != ref.kind
        or selected.manifest.media_type != ref.media_type
    ):
        raise ValueError("portfolio_selected_policy_integrity_failed")
    return validate_core_model_bounded_read(PolicySpec, selected)


def _resolved_basis(
    store: ArtifactStore,
    source: PolicyPortfolio,
    refs: Sequence[ArtifactRef],
    *,
    limits: CoreJsonReadLimits,
) -> tuple[PolicySpec, ...]:
    selected_ids = [str(ref.artifact_id) for ref in refs]
    if selected_ids != source.policy_refs or len(selected_ids) != len(set(selected_ids)):
        raise ValueError("portfolio_selected_reference_denominator_mismatch")
    policies = tuple(source.policies) + tuple(
        _selected_policy(store, ref, limits=limits) for ref in refs
    )
    ids = [policy.policy_id for policy in policies]
    roster = set(ids)
    if len(ids) != len(roster):
        raise ValueError("portfolio_resolved_policy_ids_duplicated")
    if set(source.required_policies) - roster or any(
        left not in roster or right not in roster for left, right in source.excluded_pairs
    ):
        raise ValueError("portfolio_resolved_constraint_policy_missing")
    if any(
        row.policy_a_id not in roster or row.policy_b_id not in roster
        for row in source.interaction_matrix.interactions
    ):
        raise ValueError("portfolio_resolved_interaction_policy_missing")
    source._validated_joint_interactions(roster)
    if source.resource_plan is not None and set(source.resource_plan.covered_policy_ids) - roster:
        raise ValueError("portfolio_resolved_resource_policy_missing")
    return policies


class ResolvedPortfolioView:
    """A candidate roster bound to complete selected refs and a live local store.

    This is a candidate search input. Content-addressed policy material does not
    establish legal, resource, causal, or publication authority.
    """

    def __init__(
        self,
        *,
        store: ArtifactStore,
        source: PolicyPortfolio,
        refs: Sequence[ArtifactRef],
        limits: CoreJsonReadLimits,
        policies: Sequence[PolicySpec] | None = None,
    ) -> None:
        self._store = store
        if type(limits) is not CoreJsonReadLimits:
            raise ValueError("portfolio_selected_policy_read_limits_required")
        self._limits = limits
        self._source = PolicyPortfolio.model_validate(source.model_dump(mode="python"))
        self._refs = tuple(
            ArtifactRef.model_validate(ref.model_dump(mode="python")) for ref in refs
        )
        resolved = _resolved_basis(self._store, self._source, self._refs, limits=limits)
        if policies is not None and tuple(policies) != resolved:
            raise ValueError("portfolio_resolved_source_mismatch")
        self._policies = resolved
        self._initial = self.model_dump(mode="python")

    @property
    def portfolio_id(self) -> str:
        return self._source.portfolio_id

    @property
    def policy_ids(self) -> list[str]:
        ids = [row.policy_id for row in self._policies]
        if len(ids) != len(set(ids)):
            raise ValueError("portfolio_resolved_policy_ids_duplicated")
        return ids

    @property
    def policies(self) -> tuple[PolicySpec, ...]:
        """Return the initially validated policy basis in declared order.

        Call ``verify_current`` at a boundary where the selected CAS sources must
        still match their initial content.
        """
        return self._policies

    @property
    def required_policies(self) -> list[str]:
        return list(self._source.required_policies)

    @property
    def excluded_pairs(self) -> list[tuple[str, str]]:
        return list(self._source.excluded_pairs)

    @property
    def max_active_policies(self) -> int | None:
        return self._source.max_active_policies

    @property
    def total_budget_constraint(self) -> float | None:
        return self._source.total_budget_constraint

    @property
    def policy_refs(self) -> tuple[()]:
        """No references remain unresolved in this selected view."""
        return ()

    def model_dump(self, *, mode: Literal["python", "json"] = "python") -> dict[str, Any]:
        """Return the complete candidate basis for search fingerprinting."""
        return {
            "source": self._source.model_dump(mode=mode),
            "selected_refs": [ref.model_dump(mode=mode) for ref in self._refs],
            "resolved_policies": [item.model_dump(mode=mode) for item in self._policies],
            "read_limits": asdict(self._limits),
        }

    def verify_current(self) -> bool:
        """Reopen every selected policy and compare the original immutable basis."""
        try:
            if self.model_dump(mode="python") != self._initial:
                return False
            return (
                _resolved_basis(self._store, self._source, self._refs, limits=self._limits)
                == self._policies
            )
        except Exception:
            return False

    def assess_combination(
        self, active_policy_ids: set[str], *, arithmetic_digit_budget: int | None = None
    ) -> PortfolioCombinationAssessment:
        """Assess a selected set over the exact resolved candidate roster."""
        budget = _resolve_resource_arithmetic_budget(arithmetic_digit_budget)
        try:
            if not self.verify_current():
                return PortfolioCombinationAssessment(
                    "not_established", "portfolio_definition_changed"
                )
            return _assess_portfolio_roster(
                self._source,
                set(self.policy_ids),
                set(active_policy_ids),
                arithmetic_digit_budget=budget,
            )
        except (AttributeError, KeyError, TypeError, ValueError):
            return PortfolioCombinationAssessment("not_established", "portfolio_definition_invalid")

    def joint_effect_coverage(
        self, active_policy_ids: set[str]
    ) -> Literal["not_applicable", "not_established"]:
        """Keep candidate interaction assumptions distinct from causal completeness."""
        if not self.verify_current():
            raise ValueError("portfolio_definition_changed")
        ids = set(self.policy_ids)
        if set(active_policy_ids) - ids:
            raise ValueError("active_policy_ids reference unknown policy")
        self._source._validated_joint_interactions(ids)
        return "not_applicable" if len(active_policy_ids) < 3 else "not_established"

    def normalize_benefit_basis(self, base_benefits: Mapping[str, object]) -> dict[str, float]:
        """Validate numerical candidates against the complete resolved roster."""
        if not self.verify_current():
            raise ValueError("portfolio_definition_changed")
        return _normalize_portfolio_benefits(set(self.policy_ids), base_benefits)

    def total_benefit(
        self,
        base_benefits: Mapping[str, float],
        *,
        active_policy_ids: set[str] | None = None,
        interaction_mode: InteractionMode | str = InteractionMode.PAIRWISE_ADDITIVE,
    ) -> float:
        """Use the same scoring owner as an inline candidate portfolio."""
        if not self.verify_current():
            raise ValueError("portfolio_definition_changed")
        return self._source._total_benefit_for_roster(
            set(self.policy_ids),
            base_benefits,
            active_policy_ids=active_policy_ids,
            interaction_mode=interaction_mode,
        )


def resolve_policy_portfolio(
    store: ArtifactStore,
    portfolio: PolicyPortfolio,
    *,
    selected_refs: Sequence[ArtifactRef],
    limits: CoreJsonReadLimits,
) -> ResolvedPortfolioView:
    """Resolve the complete declared ref list using separately selected CAS profiles.

    Every artifact ID must appear once and in the same order in the declaration
    and selected inputs. The selected profile is required and is fingerprinted
    with the actual policy bytes. A hash or an absent source is never a policy.
    """
    source = PolicyPortfolio.model_validate(portfolio.model_dump(mode="python"))
    refs = tuple(ArtifactRef.model_validate(ref.model_dump(mode="python")) for ref in selected_refs)
    if type(limits) is not CoreJsonReadLimits:
        raise ValueError("portfolio_selected_policy_read_limits_required")
    return ResolvedPortfolioView(store=store, source=source, refs=refs, limits=limits)
