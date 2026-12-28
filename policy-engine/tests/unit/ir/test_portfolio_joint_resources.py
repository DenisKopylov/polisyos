"""Behavioral checks for shared candidate resources and joint effects."""

from __future__ import annotations

from decimal import Decimal, localcontext

import pytest

from polisyos.ir.governance.policy_spec import PolicySpec
from polisyos.ir.loading.portfolio import (
    InteractionMode,
    JointInteraction,
    PolicyPortfolio,
    PortfolioResourceCapacity,
    PortfolioResourceDemand,
    PortfolioResourceDimension,
    PortfolioResourcePlan,
    PortfolioResourcePool,
)
from polisyos.scientist.methods.search.portfolio import PortfolioSearchSpace

PEOPLE = PortfolioResourceDimension(kind="quantity", unit="places")


def _portfolio(
    *,
    resource_kind: str = "renewable",
    second_period: int = 0,
    resources: bool = True,
) -> PolicyPortfolio:
    pool = PortfolioResourcePool(
        resource_ref="office-capacity",
        owner_ref="office-1",
        resource_kind=resource_kind,
        dimension=PEOPLE,
        period_unit="month",
        period_origin_ref="calendar-2026-01",
        capacities=(
            [PortfolioResourceCapacity(amount="100")]
            if resource_kind == "stock"
            else [
                PortfolioResourceCapacity(period_index=0, amount="100"),
                PortfolioResourceCapacity(period_index=1, amount="100"),
            ]
        ),
    )
    demands = [
        PortfolioResourceDemand(
            demand_id="request-a",
            policy_id="a",
            resource_ref="office-capacity",
            owner_ref="office-1",
            dimension=PEOPLE,
            period_unit="month",
            period_origin_ref="calendar-2026-01",
            period_start=0,
            period_count=1,
            amount_per_period="60",
            population_ref="shared-population",
        ),
        PortfolioResourceDemand(
            demand_id="request-b",
            policy_id="b",
            resource_ref="office-capacity",
            owner_ref="office-1",
            dimension=PEOPLE,
            period_unit="month",
            period_origin_ref="calendar-2026-01",
            period_start=second_period,
            period_count=1,
            amount_per_period="60",
            population_ref="shared-population",
        ),
    ]
    return PolicyPortfolio(
        portfolio_id="p",
        policies=[PolicySpec(policy_id=key) for key in ("a", "b", "c")],
        resource_plan=(
            PortfolioResourcePlan(covered_policy_ids=["a", "b", "c"], pools=[pool], demands=demands)
            if resources
            else None
        ),
    )


def test_shared_capacity_changes_real_combination_search_and_survives_roundtrip() -> None:
    portfolio = _portfolio()
    assert portfolio.is_valid_combination({"a"})
    assert portfolio.is_valid_combination({"b"})

    combined = portfolio.assess_combination({"a", "b"})
    assert combined.status == "invalid"
    assert combined.reason == "resource_capacity_exceeded"
    assert combined.resources is not None
    assert (
        combined.resources.period_index,
        combined.resources.load,
        combined.resources.shortage,
    ) == (0, Decimal("120"), Decimal("20"))
    assert frozenset({"a", "b"}) not in {
        item.active_policy_ids for item in PortfolioSearchSpace(portfolio).enumerate_combinations()
    }

    reopened = PolicyPortfolio.model_validate_json(portfolio.model_dump_json())
    assert reopened.assess_combination({"b", "a"}) == combined
    renewable = _portfolio(second_period=1)
    assert renewable.assess_combination({"a", "b"}).status == "valid"
    assert frozenset({"a", "b"}) in {
        item.active_policy_ids for item in PortfolioSearchSpace(renewable).enumerate_combinations()
    }
    stock = _portfolio(resource_kind="stock", second_period=1)
    assert stock.assess_combination({"a", "b"}).resources.shortage == Decimal("20")


def test_three_policies_can_exceed_capacity_only_jointly() -> None:
    original = _portfolio()
    plan = original.resource_plan
    assert plan is not None
    demands = [
        demand.model_copy(update={"amount_per_period": Decimal("40")}) for demand in plan.demands
    ]
    demands.append(demands[1].model_copy(update={"demand_id": "request-c", "policy_id": "c"}))
    portfolio = original.model_copy(
        update={"resource_plan": plan.model_copy(update={"demands": demands})}
    )
    for pair in ({"a", "b"}, {"a", "c"}, {"b", "c"}):
        assert portfolio.assess_combination(pair).status == "valid"
    combined = portfolio.assess_combination({"a", "b", "c"})
    assert combined.status == "invalid"
    assert combined.resources.shortage == Decimal("20")


def test_missing_scope_period_and_owner_never_become_feasible() -> None:
    original = _portfolio()
    plan = original.resource_plan
    assert plan is not None
    demand = plan.demands[1]
    for altered, reason in (
        (demand.model_copy(update={"resource_ref": None}), "resource_identity_missing"),
        (demand.model_copy(update={"owner_ref": "unknown-alias"}), "resource_owner_unmatched"),
        (demand.model_copy(update={"period_unit": "week"}), "resource_period_unit_mismatch"),
        (
            demand.model_copy(update={"period_origin_ref": "calendar-2025-01"}),
            "resource_period_origin_unmatched",
        ),
        (demand.model_copy(update={"period_origin_ref": None}), "resource_period_origin_unmatched"),
        (demand.model_copy(update={"period_start": 2}), "resource_capacity_period_missing"),
        (
            demand.model_copy(
                update={"dimension": PortfolioResourceDimension(kind="quantity", unit="hours")}
            ),
            "resource_dimension_mismatch",
        ),
    ):
        altered_plan = plan.model_copy(update={"demands": [plan.demands[0], altered]})
        candidate = original.model_copy(update={"resource_plan": altered_plan})
        assert candidate.assess_combination({"b"}).status == "not_established"
        assert candidate.assess_combination({"b"}).reason == reason
        assert not candidate.is_valid_combination({"b"})

    partial = plan.model_copy(update={"covered_policy_ids": ["a"], "demands": plan.demands[:1]})
    candidate = original.model_copy(update={"resource_plan": partial})
    assert candidate.assess_combination({"b"}).reason == "resource_policy_coverage_missing"


def test_money_dimension_and_exact_arithmetic_do_not_follow_decimal_context() -> None:
    original = _portfolio()
    plan = original.resource_plan
    assert plan is not None
    usd = PortfolioResourceDimension(kind="money", unit="funds", currency="USD", nominal_year=2026)
    eur = PortfolioResourceDimension(kind="money", unit="funds", currency="EUR", nominal_year=2026)
    pool = plan.pools[0].model_copy(update={"dimension": usd})
    demands = [
        demand.model_copy(
            update={"dimension": usd, "amount_per_period": Decimal("50.00000000000000001")}
        )
        for demand in plan.demands
    ]
    candidate = original.model_copy(
        update={"resource_plan": plan.model_copy(update={"pools": [pool], "demands": demands})}
    )
    with localcontext() as context:
        context.prec = 4
        report = candidate.assess_combination({"a", "b"})
    assert report.resources is not None
    assert report.resources.shortage == Decimal("0.00000000000000002")
    demands[1] = demands[1].model_copy(update={"dimension": eur})
    assert candidate.assess_combination({"a", "b"}).reason == "resource_dimension_mismatch"


def test_joint_effect_reaches_search_scoring_and_preserves_unknown_coverage() -> None:
    portfolio = _portfolio(resources=False).model_copy(
        update={
            "schema_version": "1.1",
            "joint_interactions": [
                JointInteraction(policy_ids=["c", "a", "b"], additive_delta=7.0)
            ],
        }
    )
    baseline = {"a": 1.0, "b": 1.0, "c": 1.0}
    assert portfolio.total_benefit(baseline, active_policy_ids={"a", "b"}) == 2.0
    assert portfolio.total_benefit(baseline, active_policy_ids={"a", "b", "c"}) == 10.0
    assert portfolio.joint_effect_coverage({"a", "b"}) == "not_applicable"
    assert portfolio.joint_effect_coverage({"a", "b", "c"}) == "not_established"
    assert (
        "higher-order causal interaction coverage is not established"
        in portfolio.completeness_warnings()
    )
    assert (
        len(
            PortfolioSearchSpace(portfolio).greedy_combinations(
                base_benefits=baseline, max_combinations=4
            )
        )
        == 4
    )
    with pytest.raises(ValueError, match="require pairwise_additive"):
        portfolio.total_benefit(baseline, interaction_mode=InteractionMode.MULTIPLICATIVE)

    reopened = PolicyPortfolio.model_validate_json(portfolio.model_dump_json())
    assert reopened.total_benefit(baseline) == 10.0
    reopened.joint_interactions.append(
        JointInteraction(policy_ids=["a", "b", "c"], additive_delta=2.0)
    )
    with pytest.raises(ValueError, match="repeats"):
        reopened.total_benefit(baseline)


def test_duplicate_demands_and_nonfinite_joint_values_are_rejected() -> None:
    plan = _portfolio().resource_plan
    assert plan is not None
    plan.demands.append(plan.demands[0])
    portfolio = _portfolio().model_copy(update={"resource_plan": plan})
    assert portfolio.assess_combination({"a"}).reason == "portfolio_definition_invalid"
    with pytest.raises(ValueError, match="finite"):
        JointInteraction(policy_ids=["a", "b", "c"], additive_delta=float("nan"))


@pytest.mark.parametrize(
    "amount", [Decimal("1e1000000000"), Decimal("1e-1000000000"), Decimal("0e1000000000")]
)
def test_arithmetic_budget_refuses_compact_huge_exponents_before_fraction_expansion(
    amount: Decimal, monkeypatch: pytest.MonkeyPatch
) -> None:
    import polisyos.ir.loading.portfolio as owner

    portfolio = _portfolio()
    plan = portfolio.resource_plan
    assert plan is not None
    demand = plan.demands[0].model_copy(update={"amount_per_period": amount})
    changed = portfolio.model_copy(
        update={"resource_plan": plan.model_copy(update={"demands": [demand]})}
    )

    def forbidden_fraction(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("Fraction was built before the arithmetic budget check")

    monkeypatch.setattr(owner, "Fraction", forbidden_fraction)
    result = changed.assess_combination({"a"}, arithmetic_digit_budget=64)
    assert result.status == "not_established"
    assert result.reason == "resource_arithmetic_digit_budget_exceeded"
    assert result.resources is not None
    assert result.resources.arithmetic_digits_required > 64
    assert result.resources.arithmetic_digit_budget == 64


def test_arithmetic_budget_is_configurable_and_preserves_exact_result() -> None:
    portfolio = _portfolio()
    refused = portfolio.assess_combination({"a", "b"}, arithmetic_digit_budget=2)
    assert refused.status == "not_established"
    assert refused.reason == "resource_arithmetic_digit_budget_exceeded"
    allowed = portfolio.assess_combination({"a", "b"}, arithmetic_digit_budget=64)
    assert allowed.status == "invalid"
    assert allowed.resources is not None and allowed.resources.shortage == Decimal("20")
    assert portfolio.resource_plan.assess(
        {"a", "b"}, arithmetic_digit_budget=64
    ).shortage == Decimal("20")
    with pytest.raises(ValueError, match="positive integer"):
        portfolio.assess_combination({"a"}, arithmetic_digit_budget=True)


def test_unused_capacity_period_does_not_force_extreme_decimal_expansion() -> None:
    portfolio = _portfolio()
    plan = portfolio.resource_plan
    assert plan is not None
    future = PortfolioResourceCapacity(period_index=99, amount=Decimal("1e1000000000"))
    pool = plan.pools[0].model_copy(update={"capacities": [*plan.pools[0].capacities, future]})
    changed = portfolio.model_copy(
        update={"resource_plan": plan.model_copy(update={"pools": [pool]})}
    )
    assert changed.assess_combination({"a"}, arithmetic_digit_budget=64).status == "valid"


def test_mutating_policy_roster_cannot_produce_valid_or_computable_results() -> None:
    portfolio = _portfolio()
    portfolio.policies.append(PolicySpec(policy_id="a"))
    result = portfolio.assess_combination({"a"})
    assert result.status == "not_established"
    assert result.reason == "portfolio_definition_invalid"
    with pytest.raises(ValueError, match="duplicate policy_id"):
        portfolio.total_benefit({"a": 1.0})
    with pytest.raises(ValueError, match="duplicate policy_id"):
        portfolio.joint_effect_coverage({"a"})


def test_old_schema_keeps_its_meaning_and_new_fields_require_version() -> None:
    old = _portfolio(resources=False)
    assert old.schema_version == "1.0"
    assert "resource_plan" not in old.model_dump()
    assert "joint_interactions" not in old.model_dump()
    assert PolicyPortfolio.model_validate_json(old.model_dump_json()) == old
    previously_accepted = PolicyPortfolio.model_validate(
        {**old.model_dump(mode="python"), "schema_version": "2.0"}
    )
    assert previously_accepted.schema_version == "2.0"
    new = _portfolio()
    assert new.schema_version == "1.1"
    with pytest.raises(ValueError, match="require portfolio schema 1.1"):
        PolicyPortfolio.model_validate({**new.model_dump(mode="python"), "schema_version": "1.0"})
    with pytest.raises(ValueError, match="require portfolio schema 1.1"):
        PolicyPortfolio.model_validate({**new.model_dump(mode="python"), "schema_version": "2.0"})
    forged = old.model_copy(update={"resource_plan": new.resource_plan})
    assert forged.assess_combination({"a"}).reason == "portfolio_definition_invalid"


def test_resource_plan_handles_more_than_legacy_inline_portfolio_limit() -> None:
    template = _portfolio().resource_plan
    assert template is not None
    ids = [f"p{i}" for i in range(1001)]
    pool = template.pools[0].model_copy(
        update={"capacities": [PortfolioResourceCapacity(period_index=0, amount="1000")]}
    )
    demands = [
        template.demands[0].model_copy(
            update={"policy_id": item, "demand_id": f"d{i}", "amount_per_period": Decimal("1")}
        )
        for i, item in enumerate(ids)
    ]
    plan = PortfolioResourcePlan(covered_policy_ids=ids, pools=[pool], demands=demands)
    assert plan.assess(set(ids[:1000])).status == "fit"
    joint = plan.assess(set(ids))
    assert joint.status == "exceeded" and joint.shortage == Decimal("1")
    assert plan.assess({"unknown"}).reason == "resource_policy_coverage_missing"
