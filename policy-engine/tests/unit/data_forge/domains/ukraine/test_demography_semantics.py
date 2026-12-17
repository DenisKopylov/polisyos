from __future__ import annotations

import pandas as pd
import pytest

from polisyos.data_forge.domains.ukraine.builders.demography import (
    _build_calibrated_household_cells,
    _build_household_distribution_observation_panel,
    build_household_diagnostic_panel,
)


def _sha(char: str) -> str:
    return char * 64


def _weighted_fixture() -> pd.DataFrame:
    source_snapshot = _sha("a")
    return pd.DataFrame(
        {
            "region_code": ["Вінницька", "05", "05", "Україна", "Mystery", None, "05", "05"],
            "quarter_id": [
                "2024Q1",
                "2024Q1",
                "2024Q1",
                "2024Q1",
                "2024Q1",
                "2024Q1",
                "2023Q1",
                None,
            ],
            "period_id": ["2024Q1", "2024Q1", "2024Q1", "2024Q1", "2024Q1", "2024Q1", "2023", None],
            "income": [20.0, 32.5, None, 900.0, 700.0, 800.0, 40.0, None],
            "weight": [0.2, 0.8, 1.0, 1.0, 1.0, 1.0, 1.0, 1.0],
            "unit": ["UAH/household"] * 8,
            "dataset_role": ["household_income"] * 8,
            "semantic_id": ["household.income.total"] * 8,
            "time_role": ["observation_period"] * 8,
            "status": ["observed"] * 8,
            "source_id": ["household_microdata"] * 8,
            "source_snapshot_id": [source_snapshot] * 8,
            "record_hash": [_sha(char) for char in "bcdefghi"],
        }
    )


def test_d3_household_diagnostics_preserve_weights_scope_period_and_lineage() -> None:
    source = _weighted_fixture()
    panel = build_household_diagnostic_panel(source)

    regional = panel.loc[panel["region_code"] == "05"].set_index("source_period_id")
    weighted = regional.loc["2024Q1"]
    assert weighted["observed_value"] == pytest.approx(30.0)
    assert weighted["value_disposition"] == "partial"
    assert weighted["missing_value_count"] == 1
    assert weighted["observed_value_count"] == 2
    assert weighted["contributor_count"] == 3
    assert weighted["unit"] == "UAH/household"
    assert weighted["dataset_role"] == "household_income"
    assert weighted["semantic_id"] == "household.income.total"
    assert weighted["time_role"] == "observation_period"
    assert weighted["source_id"] == "household_microdata"
    assert weighted["source_snapshot_id"] == _sha("a")
    assert weighted["source_record_hashes"] == [_sha(char) for char in "bcd"]
    assert weighted["lineage_status"] == "complete"
    assert weighted["custody"] == weighted["currentness"] == "not_established"
    assert weighted["period_start"] == "2024-01-01"
    assert weighted["period_end"] == "2024-03-31"

    national = panel.loc[panel["geography_status"] == "national"].iloc[0]
    assert national["region_code"] == "00"
    assert national["observed_value"] == 900.0
    unknown = panel.loc[panel["geography_status"] == "unknown"]
    assert len(unknown) == 2
    assert unknown["region_code"].isna().all()
    assert unknown["region_source_values"].map(lambda values: values == ["Mystery"]).any()
    assert unknown["region_source_values"].map(lambda values: values == [None]).any()

    annual = panel.loc[panel["source_period_id"] == "2023"].iloc[0]
    assert annual["period_disposition"] == "limited"
    assert annual["period_reason"] == "period_precision_insufficient"
    assert pd.isna(annual["period_start"]) and pd.isna(annual["period_end"])
    assert annual["quarter_id"] is None
    assert pd.isna(annual["observed_value"])
    assert annual["value_disposition"] == "withheld_period"

    missing_period = panel.loc[panel["period_disposition"] == "missing"].iloc[0]
    assert missing_period["period_reason"] == "period_identifier_missing"
    assert pd.isna(missing_period["observed_value"])


def test_d3_household_diagnostic_panel_is_reorder_invariant() -> None:
    source = _weighted_fixture()
    first = build_household_diagnostic_panel(source)
    reordered = build_household_diagnostic_panel(source.iloc[::-1].reset_index(drop=True))
    pd.testing.assert_frame_equal(first, reordered, check_dtype=False)


def test_d3_household_uses_source_region_text_over_a_conflicting_code() -> None:
    source = pd.DataFrame(
        {
            "region_code": ["05"],
            "region_source_value": ["не Вінницька"],
            "quarter_id": ["2024Q1"],
            "period_id": ["2024Q1"],
            "income": [30.0],
            "weight": [1.0],
            "source_snapshot_id": [_sha("a")],
            "record_hash": [_sha("b")],
        }
    )

    panel = build_household_diagnostic_panel(source)

    assert len(panel) == 1
    assert panel.loc[0, "geography_status"] == "unknown"
    assert pd.isna(panel.loc[0, "region_code"])
    assert panel.loc[0, "region_source_values"] == ["не Вінницька"]


def test_d3_calibrated_household_cells_keep_weights_and_missingness() -> None:
    source = pd.DataFrame(
        {
            "region_code": ["05"] * 3,
            "region_source_value": ["Вінницька"] * 3,
            "period_id": ["2024-01"] * 3,
            "income": [20.0, 32.5, None],
            "weight": [0.2, 0.8, 1.0],
            "unit": ["UAH/household"] * 3,
            "dataset_role": ["household_income"] * 3,
            "semantic_id": ["household.income.total"] * 3,
            "time_role": ["observation_period"] * 3,
            "status": ["observed"] * 3,
            "source_id": ["household_microdata"] * 3,
            "source_snapshot_id": [_sha("a")] * 3,
            "record_hash": [_sha(char) for char in "bcd"],
        }
    )

    cells = _build_calibrated_household_cells(source)
    row = cells.iloc[0]

    assert row["household_income_mean"] == pytest.approx(30.0)
    assert row["household_income_observed_count"] == 2
    assert row["household_income_missing_count"] == 1
    assert row["household_income_invalid_weight_count"] == 0
    assert row["household_income_value_disposition"] == "partial"
    assert row["household_weight_sum"] == pytest.approx(1.0)
    assert row["contributor_count"] == 3
    assert row["unit"] == "UAH/household"
    assert row["dataset_role"] == "household_income"
    assert row["semantic_id"] == "household.income.total"
    assert row["time_role"] == "observation_period"
    assert row["source_status"] == "observed"
    assert row["source_record_hashes"] == [_sha(char) for char in "bcd"]
    assert row["source_hash_missing_count"] == 0
    assert row["lineage_status"] == "complete"
    assert pd.isna(row["market_income_mean"])
    assert row["market_income_value_disposition"] == "missing"
    assert pd.isna(row["total_expenditure_mean"])
    assert row["total_expenditure_value_disposition"] == "missing"


def test_d3_calibration_does_not_assign_unknown_region_to_national_cell() -> None:
    household = pd.DataFrame(
        {
            "region_code": ["Україна", "Mystery", None],
            "period_id": ["2024-01", "2024-01", "2024-01"],
            "income": [30.0, 40.0, 50.0],
            "weight": [1.0, 1.0, 1.0],
            "market_income": [30.0, 40.0, 50.0],
            "total_expenditure": [30.0, 40.0, 50.0],
        }
    )
    cells = _build_calibrated_household_cells(household)
    national = cells.loc[cells["region_code"] == "00"].iloc[0]
    unknown = cells.loc[cells["region_code"].isna()]
    assert national["cell_id"] == "cell::00::household_distribution"
    assert len(unknown) == 2
    assert unknown["cell_id"].isna().all()

    observations = _build_household_distribution_observation_panel(cells)
    assert set(observations["region_code"].dropna()) == {"00"}
    assert not observations["cell_id"].isna().any()


def test_no_labor_overlap_from_missing_keys_or_imputed_observations() -> None:
    from polisyos.data_forge.domains.ukraine.builders.demography import (
        _build_labor_validation_artifacts,
    )

    labor = pd.DataFrame(
        {
            "period_id": ["2025-02"] * 5 + [""],
            "region_code": [None, "Unknown district 05", "не Вінницька", "05", "07", "05"],
            "employment_flag": [1, 1, 1, None, 1, 1],
            "weight": [1, 1, 1, 1, None, 1],
        }
    )
    employment = pd.DataFrame(
        {
            "period_id": ["2025-02"] * 3 + [""],
            "region_code": ["00", "05", "07", "05"],
            "employment_count": [2, 3, 4, 5],
            "vacancies": [1, 1, 1, 1],
        }
    )
    panel, _, report = _build_labor_validation_artifacts(
        labor=labor, household=pd.DataFrame(), employment_service=employment, macro=pd.DataFrame()
    )
    assert set(panel["region_code"]) == {"00", "05", "07"}
    assert panel["micro_employment_rate"].isna().all()
    assert not report["bias_validated"] and not report["promotion_allowed"]


def test_measured_zero_weight_does_not_make_scope_partial_or_create_mass() -> None:
    frame = _weighted_fixture().iloc[:3].copy()
    frame["income"] = [20.0, 32.5, 900.0]
    frame["weight"] = [0.2, 0.8, 0.0]
    row = build_household_diagnostic_panel(frame).iloc[0]
    assert row["observed_value"] == pytest.approx(30.0)
    assert row["value_disposition"] == "observed"
    assert row["observed_value_count"] == 3
    assert row["invalid_weight_count"] == 0
    frame["weight"] = 0.0
    zero = build_household_diagnostic_panel(frame).iloc[0]
    assert zero["observed_value_count"] == 3
    assert zero["invalid_weight_count"] == 0
    assert zero["value_disposition"] == "unavailable"
    assert pd.isna(zero["observed_value"])


def test_unverified_numeric_region_is_not_a_cross_source_join_key() -> None:
    from polisyos.data_forge.domains.ukraine.builders.demography import (
        _build_labor_validation_artifacts,
    )

    labor = pd.DataFrame(
        {
            "period_id": ["2025-02"] * 2,
            "region_code": ["05", "99"],
            "employment_flag": [0.75, 1.0],
            "weight": [1.0, 1.0],
        }
    )
    employment = pd.DataFrame(
        {
            "period_id": ["2025-02"] * 2,
            "region_code": ["05", "99"],
            "employment_count": [20, 200],
            "vacancies": [1, 1],
        }
    )
    panel, corrected, report = _build_labor_validation_artifacts(
        labor=labor, household=pd.DataFrame(), employment_service=employment, macro=pd.DataFrame()
    )
    assert report["overlap_rows"] == 1
    assert panel["region_code"].tolist() == corrected["region_code"].tolist() == ["05"]
    assert panel.iloc[0]["admin_employment_rate_proxy"] == pytest.approx(1.0)
    assert len(labor) == len(employment) == 2
