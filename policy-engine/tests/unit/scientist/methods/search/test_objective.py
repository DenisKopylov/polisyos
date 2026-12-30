"""Regression tests for search objective metric normalization."""

from __future__ import annotations

import math
from decimal import Decimal
from types import SimpleNamespace
from typing import Any

import pytest

import polisyos.scientist.methods.search.objective as objective_module
from polisyos.core.artifacts import ArtifactRef, artifact_ref_identity_key
from polisyos.core.artifacts.store import FileSystemCAS
from polisyos.scientist.methods.search.objective import (
    BudgetDeficitObjective,
    ObjectiveScoreStatus,
    _apply_default_search_objective_limitations,
    _assess_default_search_objective,
    _evaluate_configured_objective_source,
)

# A declared fixture unit exercises generic binding only; it is not a production fiscal claim.
FISCAL_UNIT_FIXTURE = "usd"


@pytest.mark.parametrize(
    "results",
    [
        {"gov_balance": 0.0, "metric_units": {"gov_balance": FISCAL_UNIT_FIXTURE}},
        {"gov_balance": -5.0, "metric_units": {"gov_balance": FISCAL_UNIT_FIXTURE}},
        {
            "government_balance": -12.0,
            "metric_units": {"government_balance": FISCAL_UNIT_FIXTURE},
        },
        {
            "gov_balance": -35.0,
            "metric_units": {"gov_balance": FISCAL_UNIT_FIXTURE},
            "quantity_role": "period_flow",
        },
    ],
)
def test_balance_stock_alias_does_not_establish_budget_deficit(
    results: dict[str, Any],
) -> None:
    """A scalar unit or source role label cannot turn balance stock into a deficit."""
    evaluated = BudgetDeficitObjective(expected_unit=FISCAL_UNIT_FIXTURE).evaluate(results)

    assert math.isnan(evaluated.raw_value)
    assert evaluated.score_status is ObjectiveScoreStatus.NOT_ESTABLISHED
    assert evaluated.score_assessment is not None
    assert evaluated.score_assessment.limitation == (
        "budget_deficit_period_flow_source_not_established"
    )
    assert evaluated.is_satisfied is False


@pytest.mark.parametrize(
    "unit_view",
    [
        pytest.param(None, id="metric-units-absent"),
        pytest.param({}, id="empty-unit-map"),
        pytest.param(
            {"deficit": FISCAL_UNIT_FIXTURE},
            id="unit-on-other-alias-not-selected-alias",
        ),
    ],
)
def test_budget_deficit_requires_unit_evidence_for_selected_alias(
    unit_view: dict[str, str] | None,
) -> None:
    """Configured direct deficit inputs need units bound to the actual selected alias."""
    results: dict[str, Any] = {"budget_deficit": 100.0}
    if unit_view is not None:
        results["metric_units"] = unit_view
    evaluated = BudgetDeficitObjective(expected_unit=FISCAL_UNIT_FIXTURE).evaluate(results)

    assert math.isnan(evaluated.raw_value)
    assert evaluated.score_status is ObjectiveScoreStatus.NOT_ESTABLISHED
    assert evaluated.score_assessment is not None
    assert evaluated.score_assessment.limitation == "objective_source_unit_not_established"
    assert evaluated.is_satisfied is False


@pytest.mark.parametrize(
    ("results", "expected_value"),
    [
        (
            {"budget_deficit": 100.0, "metric_units": {"budget_deficit": FISCAL_UNIT_FIXTURE}},
            100.0,
        ),
        (
            {
                "gov_balance": None,
                "budget_deficit": 100.0,
                "metric_units": {"budget_deficit": FISCAL_UNIT_FIXTURE},
            },
            100.0,
        ),
        ({"deficit": -100.0, "metric_units": {"deficit": FISCAL_UNIT_FIXTURE}}, 100.0),
        (
            {
                "gov_balance": -100.0,
                "budget_deficit": 100.0,
                "metric_units": {
                    "gov_balance": FISCAL_UNIT_FIXTURE,
                    "budget_deficit": FISCAL_UNIT_FIXTURE,
                },
            },
            100.0,
        ),
        ({"budget_deficit": 0.0, "metric_units": {"budget_deficit": FISCAL_UNIT_FIXTURE}}, 0.0),
        (
            {
                "gov_balance": 0.0,
                "budget_deficit": 0.0,
                "metric_units": {
                    "gov_balance": FISCAL_UNIT_FIXTURE,
                    "budget_deficit": FISCAL_UNIT_FIXTURE,
                },
            },
            0.0,
        ),
    ],
)
def test_raw_deficit_aliases_are_diagnostic_until_a_period_projection_is_selected(
    results: dict[str, Any], expected_value: float
) -> None:
    """A raw amount and unit cannot establish which fiscal period is being scored."""
    evaluated = BudgetDeficitObjective(expected_unit=FISCAL_UNIT_FIXTURE).evaluate(results)

    assert math.isnan(evaluated.raw_value)
    assert evaluated.score_status is ObjectiveScoreStatus.NOT_ESTABLISHED
    assert evaluated.is_satisfied is False
    assert evaluated.score_assessment is not None
    assert evaluated.score_assessment.limitation == (
        "budget_deficit_period_flow_source_not_established"
    )
    assert any(
        abs(value) == expected_value
        for value in dict(evaluated.score_assessment.source_values).values()
    )


@pytest.mark.parametrize("value", [math.nan, math.inf, -math.inf])
def test_budget_deficit_rejects_non_finite_deficit_aliases(value: float) -> None:
    evaluated = BudgetDeficitObjective(expected_unit=FISCAL_UNIT_FIXTURE).evaluate(
        {"budget_deficit": value, "metric_units": {"budget_deficit": FISCAL_UNIT_FIXTURE}}
    )

    assert math.isnan(evaluated.raw_value)
    assert evaluated.score_status is ObjectiveScoreStatus.INVALID


def test_budget_deficit_rejects_conflicting_deficit_aliases() -> None:
    evaluated = BudgetDeficitObjective(expected_unit=FISCAL_UNIT_FIXTURE).evaluate(
        {
            "budget_deficit": 100.0,
            "deficit": 101.0,
            "metric_units": {
                "budget_deficit": FISCAL_UNIT_FIXTURE,
                "deficit": FISCAL_UNIT_FIXTURE,
            },
        }
    )

    assert math.isnan(evaluated.raw_value)
    assert evaluated.score_status is ObjectiveScoreStatus.INVALID


def test_budget_deficit_rejects_incompatible_deficit_alias_unit() -> None:
    evaluated = BudgetDeficitObjective(expected_unit=FISCAL_UNIT_FIXTURE).evaluate(
        {"budget_deficit": 100.0, "metric_units": {"budget_deficit": "eur"}}
    )

    assert math.isnan(evaluated.raw_value)
    assert evaluated.score_status is ObjectiveScoreStatus.INVALID


def test_budget_deficit_marks_missing_metric_unusable() -> None:
    """No fiscal metric remains unavailable with the default unselected unit."""
    evaluated = BudgetDeficitObjective().evaluate({})

    assert math.isnan(evaluated.raw_value)
    assert evaluated.score_status is ObjectiveScoreStatus.UNAVAILABLE
    assert evaluated.is_satisfied is False


@pytest.mark.parametrize("balance", [math.nan, math.inf, -math.inf])
def test_budget_deficit_invalid_stock_does_not_supply_a_period_measurement(balance: float) -> None:
    evaluated = BudgetDeficitObjective(expected_unit=FISCAL_UNIT_FIXTURE).evaluate(
        {"gov_balance": balance, "metric_units": {"gov_balance": FISCAL_UNIT_FIXTURE}}
    )

    assert math.isnan(evaluated.raw_value)
    assert evaluated.score_status is ObjectiveScoreStatus.INVALID
    assert evaluated.is_satisfied is False


@pytest.mark.parametrize("value", [True, False])
def test_budget_deficit_rejects_boolean_measurements(value: bool) -> None:
    """Boolean flags are invalid even when the fixture declares a matching unit."""
    results = {
        "budget_deficit": value,
        "metric_units": {"budget_deficit": FISCAL_UNIT_FIXTURE},
    }
    evaluated = BudgetDeficitObjective(expected_unit=FISCAL_UNIT_FIXTURE).evaluate(results)

    assert math.isnan(evaluated.raw_value)
    assert evaluated.score_status is ObjectiveScoreStatus.INVALID
    assert evaluated.is_satisfied is False


@pytest.mark.parametrize("balance", [0.0, -77.0, math.inf])
def test_unbound_period_deficit_keeps_a_separate_stock_outside_its_measurement_basis(
    balance: float,
) -> None:
    objective = BudgetDeficitObjective(expected_unit=FISCAL_UNIT_FIXTURE)
    source = {"budget_deficit": 7.0, "metric_units": {"budget_deficit": FISCAL_UNIT_FIXTURE}}
    combined = {
        **source,
        "gov_balance": balance,
        "metric_units": {**source["metric_units"], "gov_balance": "eur"},
    }

    direct = objective.evaluate(source)
    observed = objective.evaluate(combined)
    assert observed.score_status is ObjectiveScoreStatus.NOT_ESTABLISHED
    assert math.isnan(observed.raw_value)
    assert observed.score_assessment == direct.score_assessment
    assert observed.score_assessment is not None
    assert observed.score_assessment.source_values == (("budget_deficit", 7.0),)


def test_default_scalar_does_not_treat_approval_marker_as_period_source() -> None:
    source = {
        "gdp_change": 2.0,
        "budget_deficit": 7.0,
        "budget_deficit_objective_usable": True,
        "budget_deficit_objective_value": 7.0,
        "metric_units": {"budget_deficit": "usd", "gdp_change": "usd"},
    }
    direct = _assess_default_search_objective(source, expected_unit=FISCAL_UNIT_FIXTURE)
    observed = _assess_default_search_objective(
        {**source, "gov_balance": -2.0}, expected_unit=FISCAL_UNIT_FIXTURE
    )

    assert direct.score_status is ObjectiveScoreStatus.INVALID
    assert direct.objective_value is None
    assert observed.score_status is ObjectiveScoreStatus.INVALID
    assert observed.objective_value is None
    assert (
        _assess_default_search_objective(
            {**source, "budget_deficit_objective_value": 2.0},
            expected_unit=FISCAL_UNIT_FIXTURE,
        ).score_status
        is ObjectiveScoreStatus.INVALID
    )


@pytest.mark.parametrize(
    "results",
    [
        {"gdp_change": 2.0, "budget_deficit": 7.0},
        {
            "gdp_change": 2.0,
            "budget_deficit": 7.0,
            "metric_units": {"gdp_change": FISCAL_UNIT_FIXTURE},
        },
        {
            "gdp_change": 2.0,
            "budget_deficit": 7.0,
            "metric_units": {
                "gdp_change": FISCAL_UNIT_FIXTURE,
                "budget_deficit": FISCAL_UNIT_FIXTURE,
            },
        },
    ],
    ids=("no-unit-evidence", "missing-flow-unit", "no-rule-unit-binding"),
)
def test_default_scalar_requires_rule_unit_and_period_projection(
    results: dict[str, Any],
) -> None:
    """A scalar's unit metadata cannot fill the rule's unit or period binding."""
    assessment = _assess_default_search_objective(results)

    assert assessment.score_status is ObjectiveScoreStatus.UNAVAILABLE
    assert assessment.objective_value is None
    assert assessment.score_assessment.value is None


@pytest.mark.parametrize("flow", [3.0, 8.0])
def test_unbound_period_flow_does_not_rank_when_balance_stock_is_unchanged(flow: float) -> None:
    """A flow-shaped alias without a selected period remains visible but unranked."""
    evaluated = BudgetDeficitObjective(expected_unit=FISCAL_UNIT_FIXTURE).evaluate(
        {
            "gov_balance": 17.0,
            "budget_deficit": flow,
            "metric_units": {
                "gov_balance": FISCAL_UNIT_FIXTURE,
                "budget_deficit": FISCAL_UNIT_FIXTURE,
            },
        }
    )

    assert evaluated.score_status is ObjectiveScoreStatus.NOT_ESTABLISHED
    assert math.isnan(evaluated.raw_value)
    assert evaluated.score_assessment is not None
    assert evaluated.score_assessment.source_values == (("budget_deficit", flow),)
    assert evaluated.score_assessment.limitation == (
        "budget_deficit_period_flow_source_not_established"
    )


def test_default_scalar_keeps_selected_period_projection_as_separate_candidate_metric(
    tmp_path: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Two period flows change the fiscal metric while one stock and scalar stay unranked."""

    def selected_ref(seed: str) -> ArtifactRef:
        digest = seed * 64
        return ArtifactRef(
            artifact_id=f"sha256:{digest}",
            kind="scientist.search.candidate_period_deficit_projection",
            media_type="application/json",
            manifest_profile_sha256=f"sha256:{digest}",
        )

    first_ref = selected_ref("1")
    second_ref = selected_ref("2")
    direct_ref = ArtifactRef(
        artifact_id=f"sha256:{'3' * 64}",
        kind="test.direct_catalog_projection",
        media_type="application/json",
        manifest_profile_sha256=f"sha256:{'4' * 64}",
    )
    projections = {
        artifact_ref_identity_key(first_ref): SimpleNamespace(
            direct_catalog_projection_ref=direct_ref,
            deficit_amount=Decimal("5"),
            year=2024,
        ),
        artifact_ref_identity_key(second_ref): SimpleNamespace(
            direct_catalog_projection_ref=direct_ref,
            deficit_amount=Decimal("13"),
            year=2025,
        ),
    }
    monkeypatch.setattr(
        objective_module,
        "_read_candidate_period_deficit_projection",
        lambda _store, ref: projections[artifact_ref_identity_key(ref)],
    )
    store = FileSystemCAS(tmp_path / "cas")
    same_runtime_metrics = {"gdp_change": 8.0, "gov_balance": 99.0, "budget_deficit": 5.0}

    first = _assess_default_search_objective(
        same_runtime_metrics,
        selected_period_deficit_projection_ref=first_ref,
        owner_context=store,
    )
    second = _assess_default_search_objective(
        same_runtime_metrics,
        selected_period_deficit_projection_ref=second_ref,
        owner_context=store,
    )

    assert first.score_status is ObjectiveScoreStatus.UNAVAILABLE
    assert second.score_status is ObjectiveScoreStatus.UNAVAILABLE
    assert first.objective_value is None and second.objective_value is None
    assert same_runtime_metrics["gov_balance"] == 99.0
    assert first.selected_period_deficit_assessment is not None
    assert second.selected_period_deficit_assessment is not None
    assert first.selected_period_deficit_assessment.status is ObjectiveScoreStatus.AVAILABLE
    assert second.selected_period_deficit_assessment.status is ObjectiveScoreStatus.AVAILABLE
    assert first.selected_period_deficit_assessment.value == 5.0
    assert second.selected_period_deficit_assessment.value == 13.0
    assert projections[artifact_ref_identity_key(first_ref)].year == 2024
    assert projections[artifact_ref_identity_key(second_ref)].year == 2025
    assert first.selected_period_deficit_assessment.rule_spec != (
        second.selected_period_deficit_assessment.rule_spec
    )
    missing_owner = _assess_default_search_objective(
        same_runtime_metrics,
        selected_period_deficit_projection_ref=first_ref,
    )
    assert missing_owner.selected_period_deficit_assessment is not None
    assert (
        missing_owner.selected_period_deficit_assessment.status is ObjectiveScoreStatus.UNAVAILABLE
    )
    conflicting = _assess_default_search_objective(
        {
            **same_runtime_metrics,
            "selected_period_deficit_projection_ref": second_ref.model_dump(mode="json"),
        },
        selected_period_deficit_projection_ref=first_ref,
        owner_context=store,
    )
    assert conflicting.selected_period_deficit_assessment is not None
    assert conflicting.selected_period_deficit_assessment.status is ObjectiveScoreStatus.INVALID
    mismatched_rule = _evaluate_configured_objective_source(
        {
            "kind": "selected_period_deficit_projection",
            "projection_ref": first_ref.model_dump(mode="json"),
            "expected_unit": "usd",
            "weight": 1.0,
            "threshold": None,
            "rule_version": objective_module._SELECTED_PERIOD_DEFICIT_PROJECTION_VERSION,
        },
        {"selected_period_deficit_projection_ref": second_ref},
        owner_context=store,
    )
    assert mismatched_rule.status is ObjectiveScoreStatus.INVALID
    assert mismatched_rule.limitation == "selected_period_deficit_selected_reference_mismatch"

    feedback: dict[str, Any] = {}
    _apply_default_search_objective_limitations(feedback, first)
    assert feedback["objective_score_status"] == "available"
    assert feedback["default_policy_objective_score_status"] == "unavailable"
    assert feedback["default_policy_objective_limitations"] == [
        "search_objective_fiscal_measurement_unavailable"
    ]
    assert feedback["selected_period_deficit_projection_score"] == {
        "authority_purpose": "candidate_search_scoring_only",
        "status": "available",
        "value": 5.0,
        "rule_spec": first.selected_period_deficit_assessment.rule_spec,
        "source_sha256": first.selected_period_deficit_assessment.source_sha256,
        "limitation": None,
    }


def test_legacy_fiscal_rule_replays_its_original_conflict() -> None:
    assessment = _evaluate_configured_objective_source(
        {
            "kind": "budget_deficit",
            "weight": 1.0,
            "threshold": None,
            "expected_unit": FISCAL_UNIT_FIXTURE,
        },
        {
            "gov_balance": 0.0,
            "budget_deficit": 100.0,
            "metric_units": {
                "gov_balance": FISCAL_UNIT_FIXTURE,
                "budget_deficit": FISCAL_UNIT_FIXTURE,
            },
        },
    )

    assert assessment.status is ObjectiveScoreStatus.INVALID
    assert assessment.limitation == "objective_basis_conflicting_fiscal_measurements"


def test_legacy_fiscal_rule_positive_replay_and_current_period_gate() -> None:
    """Versionless history replays its old scalar while current rules require period evidence."""
    legacy_rule = {
        "kind": "budget_deficit",
        "weight": 1.0,
        "threshold": None,
        "expected_unit": FISCAL_UNIT_FIXTURE,
    }
    source = {
        "budget_deficit": 100.0,
        "metric_units": {"budget_deficit": FISCAL_UNIT_FIXTURE},
    }

    historical = _evaluate_configured_objective_source(legacy_rule, source)
    current = BudgetDeficitObjective(expected_unit=FISCAL_UNIT_FIXTURE).evaluate(source)

    assert historical.status is ObjectiveScoreStatus.AVAILABLE
    assert historical.value == 100.0
    assert historical.source_unit_bindings == (("budget_deficit", FISCAL_UNIT_FIXTURE),)
    assert current.score_status is ObjectiveScoreStatus.NOT_ESTABLISHED
    assert math.isnan(current.raw_value)
    assert current.score_assessment is not None
    assert current.score_assessment.limitation == (
        "budget_deficit_period_flow_source_not_established"
    )


def test_budget_deficit_rejects_conflicting_balance_aliases() -> None:
    """Conflicting same-family aliases remain invalid with unit evidence present."""
    evaluated = BudgetDeficitObjective(expected_unit=FISCAL_UNIT_FIXTURE).evaluate(
        {
            "gov_balance": -100.0,
            "government_balance": 100.0,
            "metric_units": {
                "gov_balance": FISCAL_UNIT_FIXTURE,
                "government_balance": FISCAL_UNIT_FIXTURE,
            },
        }
    )

    assert math.isnan(evaluated.raw_value)
    assert evaluated.score_status is ObjectiveScoreStatus.INVALID
    assert evaluated.is_satisfied is False


def test_period_deficit_rejects_conflicting_unit_views_of_the_selected_measurement() -> None:
    """The selected flow rejects contradictory source-unit metadata."""
    evaluated = BudgetDeficitObjective(expected_unit=FISCAL_UNIT_FIXTURE).evaluate(
        {
            "budget_deficit": 35.0,
            "metric_units": {"budget_deficit": FISCAL_UNIT_FIXTURE},
            "metrics": {
                "budget_deficit": 35.0,
                "metric_units": {"budget_deficit": "eur"},
            },
        }
    )

    assert math.isnan(evaluated.raw_value)
    assert evaluated.score_status is ObjectiveScoreStatus.INVALID
    assert evaluated.is_satisfied is False


@pytest.mark.parametrize(
    ("alias", "value"),
    [("budget_deficit", 35.0), ("deficit", -35.0)],
)
@pytest.mark.parametrize("unit", ["usd ", "", None, True])
def test_budget_deficit_rejects_malformed_units_on_present_alias(
    alias: str, value: float, unit: Any
) -> None:
    """Malformed unit evidence remains invalid instead of being hidden by limitation."""
    evaluated = BudgetDeficitObjective(expected_unit=FISCAL_UNIT_FIXTURE).evaluate(
        {alias: value, "metric_units": {alias: unit}}
    )

    assert math.isnan(evaluated.raw_value)
    assert evaluated.score_status is ObjectiveScoreStatus.INVALID
    assert evaluated.is_satisfied is False
