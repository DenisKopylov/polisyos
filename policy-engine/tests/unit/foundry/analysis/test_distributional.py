from __future__ import annotations

import numpy as np
import pytest

from polisyos.core.artifacts import ensure_ir_artifact_store as _ensure_ir_artifact_store
from polisyos.core.artifacts.store import FileSystemCAS
from polisyos.foundry.analysis.distributional import (
    build_distributional_report,
    build_geography_breakdown,
    build_income_quintile_breakdown,
    compute_gini,
    compute_palma_ratio,
)
from polisyos.ir.analytics.distributional import (
    _MODELED_COHORT_DENOMINATOR_BASIS_V1_KEY,
    CohortDimension,
    CohortImpact,
    DimensionBreakdown,
    ImpactDirection,
    MetricUnit,
    _read_modeled_cohort_denominator_basis,
    load_distributional_report,
    persist_distributional_report,
)


def test_compute_gini_returns_none_for_negative_values() -> None:
    values = np.array([10.0, -1.0, 5.0])
    assert compute_gini(values) is None


def test_compute_palma_ratio_returns_none_for_tiny_bottom_share() -> None:
    values = np.array([1e-12] * 40 + [100.0] * 60)
    assert compute_palma_ratio(values) is None


def test_compute_palma_ratio_returns_none_for_negative_values() -> None:
    values = np.array([-5.0] * 10 + [10.0] * 10)
    assert compute_palma_ratio(values) is None


def test_dimension_breakdown_validates_primary_metric_presence() -> None:
    with pytest.raises(ValueError, match="missing primary metric"):
        DimensionBreakdown(
            dimension=CohortDimension.CUSTOM,
            dimension_label="Custom",
            primary_metric="income_delta",
            primary_metric_unit=MetricUnit.PERCENT,
            cohorts=[
                CohortImpact(
                    cohort_id="c1",
                    cohort_label="C1",
                    population_share=0.5,
                    metric_deltas={"other_metric": 1.0},
                    impact_direction=ImpactDirection.POSITIVE,
                ),
                CohortImpact(
                    cohort_id="c2",
                    cohort_label="C2",
                    population_share=0.5,
                    metric_deltas={"income_delta": -1.0},
                    impact_direction=ImpactDirection.NEGATIVE,
                ),
            ],
        )


def test_distributional_report_roundtrip_and_negative_flag(tmp_path) -> None:
    store = FileSystemCAS(tmp_path)

    incomes_before = np.array([100.0, 120.0, 150.0, 200.0, 400.0] * 4)
    incomes_after = incomes_before * np.array([0.9, 0.95, 1.0, 1.05, 1.1] * 4)
    breakdown = build_income_quintile_breakdown(incomes_before, incomes_after)

    report = build_distributional_report(
        [breakdown],
        incomes_before=np.array([10.0, -1.0, 5.0]),
        incomes_after=np.array([9.5, -0.5, 5.5]),
    )

    assert report.metadata.get("negative_values_present") is True
    assert report.overall_gini_before is None

    ref = persist_distributional_report(_ensure_ir_artifact_store(store), report)
    loaded = load_distributional_report(_ensure_ir_artifact_store(store), ref)

    assert loaded.breakdowns[0].dimension == CohortDimension.INCOME_QUINTILE
    assert loaded.winners_losers.total_winners_share >= 0.0


def test_distributional_report_carries_ordinal_poverty_summary() -> None:
    incomes_before = np.array([100.0, 120.0, 150.0, 200.0, 400.0] * 4)
    incomes_after = incomes_before * np.array([0.9, 0.95, 1.0, 1.05, 1.1] * 4)
    breakdown = build_income_quintile_breakdown(incomes_before, incomes_after)

    report = build_distributional_report(
        [breakdown],
        incomes_before=incomes_before,
        incomes_after=incomes_after,
        ordinal_poverty_summary={
            "status": "included",
            "baseline": {"ordinal_adjusted_headcount_q": 0.2},
            "counterfactual": {"ordinal_adjusted_headcount_q": 0.1},
        },
    )

    assert report.ordinal_poverty_summary["status"] == "included"
    assert report.ordinal_poverty_summary["baseline"][
        "ordinal_adjusted_headcount_q"
    ] == pytest.approx(0.2)


def test_income_quintile_breakdown_handles_tied_incomes() -> None:
    incomes_before = np.ones(10)
    incomes_after = np.ones(10) * 2.0

    breakdown = build_income_quintile_breakdown(incomes_before, incomes_after)

    assert len(breakdown.cohorts) == 5
    assert [cohort.cohort_id for cohort in breakdown.cohorts] == ["Q1", "Q2", "Q3", "Q4", "Q5"]
    assert sum(cohort.population_share for cohort in breakdown.cohorts) == pytest.approx(1.0)
    denominator_basis = _read_modeled_cohort_denominator_basis(breakdown.cohorts)
    assert denominator_basis is not None
    assert [basis.member_count for basis in denominator_basis] == [2, 2, 2, 2, 2]
    assert {basis.denominator_count for basis in denominator_basis} == {10}
    assert {basis.denominator_scope for basis in denominator_basis} == {
        "selected_modeled_agent_rows"
    }
    assert {basis.population_coverage_status for basis in denominator_basis} == {"not_established"}
    assert all(
        cohort.metric_deltas[breakdown.primary_metric] == pytest.approx(100.0)
        for cohort in breakdown.cohorts
    )


def test_distributional_denominator_rejects_stale_counts_and_shares() -> None:
    incomes = np.arange(10, dtype=np.float64) + 1
    payload = build_income_quintile_breakdown(incomes, incomes * 1.1).model_dump(mode="json")
    first_basis = payload["cohorts"][0]["metadata"][_MODELED_COHORT_DENOMINATOR_BASIS_V1_KEY]
    second_basis = payload["cohorts"][1]["metadata"][_MODELED_COHORT_DENOMINATOR_BASIS_V1_KEY]
    first_basis["member_count"] = 1
    second_basis["member_count"] = 3

    with pytest.raises(ValueError, match="population_share does not match"):
        DimensionBreakdown.model_validate(payload)


def test_distributional_denominator_rejects_partial_mixed_and_mismatched_basis() -> None:
    incomes = np.arange(10, dtype=np.float64) + 1
    payload = build_income_quintile_breakdown(incomes, incomes * 1.1).model_dump(mode="json")

    partial = build_income_quintile_breakdown(incomes, incomes * 1.1).model_dump(mode="json")
    partial["cohorts"][0]["metadata"].pop(_MODELED_COHORT_DENOMINATOR_BASIS_V1_KEY)
    with pytest.raises(ValueError, match="must cover every cohort row"):
        DimensionBreakdown.model_validate(partial)

    mixed = build_income_quintile_breakdown(incomes, incomes * 1.1).model_dump(mode="json")
    mixed["cohorts"][1]["metadata"][_MODELED_COHORT_DENOMINATOR_BASIS_V1_KEY][
        "denominator_count"
    ] = 11
    with pytest.raises(ValueError, match="must be shared across all rows"):
        DimensionBreakdown.model_validate(mixed)

    mismatched = payload
    for cohort in mismatched["cohorts"]:
        basis = cohort["metadata"][_MODELED_COHORT_DENOMINATOR_BASIS_V1_KEY]
        basis["denominator_count"] = 11
    with pytest.raises(ValueError, match="must equal denominator_count"):
        DimensionBreakdown.model_validate(mismatched)

    missing_version = build_income_quintile_breakdown(incomes, incomes * 1.1).model_dump(
        mode="json"
    )
    for cohort in missing_version["cohorts"]:
        cohort["metadata"][_MODELED_COHORT_DENOMINATOR_BASIS_V1_KEY].pop("schema_version")
    with pytest.raises(ValueError, match="schema_version"):
        DimensionBreakdown.model_validate(missing_version)


def test_distributional_denominator_rejects_counts_outside_safe_public_integer_range() -> None:
    incomes = np.arange(10, dtype=np.float64) + 1
    payload = build_income_quintile_breakdown(incomes, incomes * 1.1).model_dump(mode="json")
    payload["cohorts"][0]["metadata"][_MODELED_COHORT_DENOMINATOR_BASIS_V1_KEY]["member_count"] = (
        10**400
    )

    with pytest.raises(ValueError, match="less than or equal to 9007199254740991"):
        DimensionBreakdown.model_validate(payload)


def test_legacy_distributional_breakdown_keeps_new_denominator_keys_absent() -> None:
    incomes = np.arange(10, dtype=np.float64) + 1
    current = build_income_quintile_breakdown(incomes, incomes * 1.1).model_dump(mode="json")
    for cohort in current["cohorts"]:
        cohort["metadata"].pop(_MODELED_COHORT_DENOMINATOR_BASIS_V1_KEY)

    legacy = DimensionBreakdown.model_validate(current)
    serialized = legacy.model_dump(mode="json")
    roundtripped = DimensionBreakdown.model_validate(serialized)

    assert _read_modeled_cohort_denominator_basis(legacy.cohorts) is None
    assert all(
        _MODELED_COHORT_DENOMINATOR_BASIS_V1_KEY not in cohort["metadata"]
        for cohort in serialized["cohorts"]
    )
    assert roundtripped.model_dump(mode="json") == serialized


def test_geography_breakdown_uses_symmetric_percent_delta_for_negative_baselines() -> None:
    breakdown = build_geography_breakdown(
        region_ids=np.array([1, 1, 2, 2]),
        region_labels={1: "North", 2: "South"},
        metric_before=np.array([-100.0, -100.0, 50.0, 50.0]),
        metric_after=np.array([-50.0, -50.0, 75.0, 75.0]),
    )

    deltas = {
        cohort.cohort_id: cohort.metric_deltas[breakdown.primary_metric]
        for cohort in breakdown.cohorts
    }
    assert deltas["region_1"] == pytest.approx(66.6666666667)
    assert deltas["region_2"] == pytest.approx(50.0)
    denominator_basis = _read_modeled_cohort_denominator_basis(breakdown.cohorts)
    assert denominator_basis is not None
    assert sum(basis.member_count for basis in denominator_basis) == 4
    assert {basis.denominator_count for basis in denominator_basis} == {4}
