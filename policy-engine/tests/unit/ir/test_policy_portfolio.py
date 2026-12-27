from __future__ import annotations

from decimal import Decimal

import pytest

from polisyos.ir.governance.policy_spec import PolicySpec
from polisyos.ir.loading.portfolio import (
    InteractionMatrix,
    PolicyInteraction,
    PolicyPortfolio,
    PortfolioBenefitValidationError,
)


def _portfolio_three() -> PolicyPortfolio:
    return PolicyPortfolio(
        portfolio_id="poverty_portfolio",
        policies=[
            PolicySpec(policy_id="tax_credit"),
            PolicySpec(policy_id="cash_transfer"),
            PolicySpec(policy_id="job_training"),
        ],
        interaction_matrix=InteractionMatrix(
            interactions=[
                PolicyInteraction(
                    policy_a_id="tax_credit",
                    policy_b_id="cash_transfer",
                    coefficient=0.7,
                ),
                PolicyInteraction(
                    policy_a_id="tax_credit",
                    policy_b_id="job_training",
                    coefficient=1.2,
                ),
                PolicyInteraction(
                    policy_a_id="cash_transfer",
                    policy_b_id="job_training",
                    coefficient=1.1,
                ),
            ],
            max_pairwise_relative_effect=0.5,
        ),
        required_policies=["tax_credit"],
        excluded_pairs=[("cash_transfer", "job_training")],
        max_active_policies=2,
    )


def test_policy_portfolio_validation_rejects_unknown_required() -> None:
    with pytest.raises(ValueError, match="required_policy"):
        PolicyPortfolio(
            portfolio_id="bad_portfolio",
            policies=[PolicySpec(policy_id="a")],
            required_policies=["missing"],
        )


def test_total_benefit_uses_additive_pairwise_effects() -> None:
    portfolio = PolicyPortfolio(
        portfolio_id="benefit_demo",
        policies=[PolicySpec(policy_id="a"), PolicySpec(policy_id="b"), PolicySpec(policy_id="c")],
        interaction_matrix=InteractionMatrix(
            interactions=[
                PolicyInteraction(policy_a_id="a", policy_b_id="b", coefficient=1.2),
                PolicyInteraction(policy_a_id="a", policy_b_id="c", coefficient=1.2),
                PolicyInteraction(policy_a_id="b", policy_b_id="c", coefficient=1.2),
            ],
            max_pairwise_relative_effect=0.5,
        ),
    )

    base = {"a": 100.0, "b": 100.0, "c": 100.0}
    total = portfolio.total_benefit(base)

    # Additive model: 300 base + (20 + 20 + 20) interaction deltas = 360
    assert abs(total - 360.0) < 1e-9


def test_total_benefit_supports_legacy_multiplicative_with_clamp() -> None:
    portfolio = PolicyPortfolio(
        portfolio_id="legacy_mode",
        policies=[PolicySpec(policy_id="a"), PolicySpec(policy_id="b"), PolicySpec(policy_id="c")],
        interaction_matrix=InteractionMatrix(
            interactions=[
                PolicyInteraction(policy_a_id="a", policy_b_id="b", coefficient=1.4),
                PolicyInteraction(policy_a_id="a", policy_b_id="c", coefficient=1.4),
                PolicyInteraction(policy_a_id="b", policy_b_id="c", coefficient=1.4),
            ],
            legacy_min_multiplier=0.5,
            legacy_max_multiplier=1.5,
        ),
    )
    total = portfolio.total_benefit(
        {"a": 100.0, "b": 100.0, "c": 100.0},
        interaction_mode="multiplicative",
    )
    # unclamped per-policy multiplier would be 1.4*1.4=1.96, clamped to 1.5
    assert abs(total - 450.0) < 1e-9


def test_total_benefit_rejects_unknown_interaction_mode() -> None:
    portfolio = PolicyPortfolio(
        portfolio_id="mode_guard",
        policies=[PolicySpec(policy_id="a")],
    )

    with pytest.raises(ValueError, match="interaction_mode"):
        portfolio.total_benefit({"a": 1.0}, interaction_mode="unknown")


def test_matrix_completeness_warning_when_density_low() -> None:
    portfolio = PolicyPortfolio(
        portfolio_id="sparse",
        policies=[
            PolicySpec(policy_id="p1"),
            PolicySpec(policy_id="p2"),
            PolicySpec(policy_id="p3"),
            PolicySpec(policy_id="p4"),
        ],
        interaction_matrix=InteractionMatrix(interactions=[]),
    )
    warnings = portfolio.completeness_warnings(min_non_neutral_density=0.1)
    assert warnings


def test_portfolio_combination_validation() -> None:
    portfolio = _portfolio_three()
    assert portfolio.is_valid_combination({"tax_credit"})
    assert not portfolio.is_valid_combination({"cash_transfer"})
    assert not portfolio.is_valid_combination({"tax_credit", "cash_transfer", "job_training"})
    assert not portfolio.is_valid_combination({"tax_credit", "cash_transfer", "job_training"})


def test_portfolio_combination_rejects_unknown_ids_and_unsupported_constraints() -> None:
    portfolio = _portfolio_three()
    assert not portfolio.is_valid_combination({"tax_credit", "unlisted_policy"})

    for unsupported in (
        PolicyPortfolio(
            portfolio_id="unmeasured_budget",
            policies=[PolicySpec(policy_id="a")],
            total_budget_constraint=0.0,
        ),
        PolicyPortfolio(
            portfolio_id="unresolved_policy_refs",
            policy_refs=["sha256:" + "a" * 64],
        ),
    ):
        assert not unsupported.is_valid_combination(set(unsupported.policy_ids))


def test_portfolio_rejects_mandatory_policies_in_an_excluded_pair() -> None:
    with pytest.raises(ValueError, match="required_policies conflict with excluded_pairs"):
        PolicyPortfolio(
            portfolio_id="conflicting_mandatory_policies",
            policies=[PolicySpec(policy_id="a"), PolicySpec(policy_id="b")],
            required_policies=["a", "b"],
            excluded_pairs=[("a", "b")],
        )


def test_total_benefit_distinguishes_empty_selection_from_default_roster() -> None:
    portfolio = PolicyPortfolio(
        portfolio_id="empty_baseline",
        policies=[PolicySpec(policy_id="a"), PolicySpec(policy_id="b")],
    )

    assert portfolio.total_benefit({"a": 2.0, "b": 3.0}, active_policy_ids=set()) == 0.0
    assert portfolio.total_benefit({"a": 2.0, "b": 3.0}) == 5.0


def test_total_benefit_rejects_unknown_or_unpriced_active_policies() -> None:
    portfolio = PolicyPortfolio(
        portfolio_id="benefit_basis_guard",
        policies=[PolicySpec(policy_id="a"), PolicySpec(policy_id="b")],
    )

    with pytest.raises(ValueError, match="active_policy_ids reference unknown policy"):
        portfolio.total_benefit({"a": 2.0}, active_policy_ids={"foreign"})
    with pytest.raises(ValueError, match="base_benefits missing active policy"):
        portfolio.total_benefit({"a": 2.0}, active_policy_ids={"b"})
    with pytest.raises(ValueError, match="base_benefits reference unknown policy"):
        portfolio.total_benefit({"a": 2.0, "foreign": 1.0}, active_policy_ids={"a"})


@pytest.mark.parametrize(
    "benefit",
    [
        pytest.param(True, id="boolean"),
        pytest.param("1.0", id="numeric-string"),
        pytest.param(float("nan"), id="nan"),
        pytest.param(float("inf"), id="infinity"),
        pytest.param(10**1000, id="unrepresentable-integer"),
    ],
)
def test_total_benefit_rejects_non_numeric_or_nonfinite_values(benefit: object) -> None:
    portfolio = PolicyPortfolio(
        portfolio_id="invalid_benefit_value",
        policies=[PolicySpec(policy_id="a")],
    )

    with pytest.raises(PortfolioBenefitValidationError) as exc_info:
        portfolio.total_benefit({"a": benefit})

    assert exc_info.value.reason == "portfolio_benefit_values_invalid"


def test_total_benefit_accepts_finite_decimal_and_rejects_final_overflow() -> None:
    portfolio = PolicyPortfolio(
        portfolio_id="finite_benefit_value",
        policies=[PolicySpec(policy_id="a"), PolicySpec(policy_id="b")],
    )

    assert portfolio.total_benefit({"a": 1, "b": Decimal("0.5")}) == 1.5

    with pytest.raises(PortfolioBenefitValidationError) as exc_info:
        portfolio.total_benefit({"a": 1e308, "b": 1e308})
    assert exc_info.value.reason == "portfolio_benefit_total_nonfinite"


def test_interaction_matrix_reads_interactions_after_in_place_mutation() -> None:
    portfolio = PolicyPortfolio(
        portfolio_id="dynamic_interaction_guard",
        policies=[PolicySpec(policy_id="a"), PolicySpec(policy_id="b")],
    )

    assert portfolio.interaction_matrix.get_coefficient("a", "b") == 1.0
    portfolio.interaction_matrix.interactions.append(
        PolicyInteraction(policy_a_id="a", policy_b_id="b", coefficient=1.5)
    )

    assert portfolio.interaction_matrix.get_coefficient("a", "b") == 1.5


def test_portfolio_combination_reads_exclusions_after_in_place_mutation() -> None:
    portfolio = PolicyPortfolio(
        portfolio_id="dynamic_exclusion_guard",
        policies=[PolicySpec(policy_id="a"), PolicySpec(policy_id="b")],
    )

    assert portfolio.is_valid_combination({"a", "b"})
    assert portfolio._excluded_pair_set == set()
    portfolio.excluded_pairs.append(("a", "b"))

    assert not portfolio.is_valid_combination({"a", "b"})
