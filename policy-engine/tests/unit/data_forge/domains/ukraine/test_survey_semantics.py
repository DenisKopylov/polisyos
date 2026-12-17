"""Semantic tests for the candidate household survey producer."""

from __future__ import annotations

import json

import numpy as np
import pandas as pd
import pytest
from pydantic import ValidationError

from polisyos.data_forge.domains.ukraine.builders.survey import build_household_survey
from polisyos.foundry.methods.catalog.microsim.protocols import SurveyMicroData


def _positive_households() -> pd.DataFrame:
    return pd.DataFrame(
        {
            "household_id": ["hh::2", "hh::1", "hh::1"],
            "market_income": [35.0, 10.0, 12.0],
            "weight": [0.8, 0.2, 0.0],
            "income": [40.0, 20.0, 22.0],
            "total_expenditure": [75.0, 25.0, 30.0],
            "period_id": ["2025-12", "2025-06", "2025-06"],
            "region_code": ["02", "01", "01"],
            "unit": ["UAH", "UAH", "UAH"],
            "dataset_role": ["survey"] * 3,
            "source_snapshot_id": ["snapshot-a"] * 3,
            "record_hash": ["b" * 64, "a" * 64, "c" * 64],
            "status": ["candidate"] * 3,
        }
    )


def test_household_survey_preserves_rows_and_builds_the_real_weighted_contract() -> None:
    frame = _positive_households()
    payload = build_household_survey(frame)
    wire = json.loads(json.dumps(payload, sort_keys=True, allow_nan=False))
    survey = SurveyMicroData.model_validate(wire)

    assert survey.household_ids.tolist() == ["hh::1", "hh::1", "hh::2"]
    assert survey.market_income.tolist() == [10.0, 12.0, 35.0]
    assert survey.weights.tolist() == [0.2, 0.0, 0.8]
    assert np.average(survey.market_income, weights=survey.weights) == pytest.approx(30.0)
    assert survey.period_id.tolist() == ["2025-06", "2025-06", "2025-12"]
    assert survey.region_id.tolist() == ["01", "01", "02"]
    assert survey.feature_names == ["income", "total_expenditure"]
    np.testing.assert_array_equal(
        survey.features,
        np.asarray([[20.0, 25.0], [22.0, 30.0], [40.0, 75.0]]),
    )
    assert survey.metadata["household_id_duplicate_extra_rows"] == 1
    assert survey.metadata["unit"] == ["UAH", "UAH", "UAH"]
    assert survey.metadata["dataset_role"] == ["survey", "survey", "survey"]
    assert survey.metadata["record_hash"] == ["a" * 64, "c" * 64, "b" * 64]
    assert survey.metadata["authority_status"] == "not_established"
    assert "publication" in survey.metadata["may_not_use_for"]

    shuffled = build_household_survey(frame.iloc[::-1].reset_index(drop=True))
    assert shuffled == payload
    assert len(survey.household_ids) == len(frame)


def test_missing_measurement_is_a_diagnostic_even_when_its_weight_is_zero() -> None:
    frame = pd.DataFrame(
        {
            "household_id": ["hh::1", "hh::2"],
            "market_income": [10.0, np.nan],
            "weight": [0.2, 0.0],
            "period_id": ["2025-01", "2025-02"],
            "region_code": [pd.NA, "01"],
            "source_snapshot_id": ["snapshot-a", "snapshot-a"],
            "record_hash": ["a" * 64, "b" * 64],
        }
    )
    diagnostic = build_household_survey(frame)

    assert diagnostic["materialization_status"] == "blocked"
    assert "missing_required_values" in diagnostic["reason_codes"]
    assert diagnostic["missing_counts"]["market_income"] == 1
    assert diagnostic["zero_weight_count"] == 1
    assert diagnostic["zero_weight_missing_market_income_count"] == 1
    assert "market_income" not in diagnostic
    assert "weights" not in diagnostic
    assert diagnostic["metadata"]["period_id"] == ["2025-01", "2025-02"]
    assert diagnostic["metadata"]["region_id"] == [None, "01"]
    assert diagnostic["metadata"]["record_hash"] == ["a" * 64, "b" * 64]
    assert diagnostic["metadata"]["authority_status"] == "not_established"
    with pytest.raises(ValidationError):
        SurveyMicroData.model_validate(diagnostic)


def test_missing_weight_is_not_replaced_with_unit_or_zero_weight() -> None:
    diagnostic = build_household_survey(
        pd.DataFrame(
            {
                "household_id": ["hh::1"],
                "market_income": [30.0],
                "weight": [None],
            }
        )
    )

    assert diagnostic["materialization_status"] == "blocked"
    assert diagnostic["missing_counts"]["weight"] == 1
    assert diagnostic["zero_weight_count"] == 0
    assert "weights" not in diagnostic


def test_absent_optional_scope_stays_absent() -> None:
    payload = build_household_survey(
        pd.DataFrame(
            {
                "household_id": ["hh::1"],
                "market_income": [30.0],
                "weight": [1.0],
            }
        )
    )
    survey = SurveyMicroData.model_validate(payload)

    assert survey.period_id is None
    assert survey.region_id is None
    assert "period_id" not in payload
    assert "region_id" not in payload
    assert survey.metadata["unit_status"] == "not_established"


def test_mixed_market_income_units_block_one_shared_contract() -> None:
    diagnostic = build_household_survey(
        pd.DataFrame(
            {
                "household_id": ["hh::1", "hh::2"],
                "market_income": [30.0, 40.0],
                "weight": [0.2, 0.8],
                "unit": ["UAH", "USD"],
            }
        )
    )

    assert diagnostic["materialization_status"] == "blocked"
    assert "incompatible_market_income_units" in diagnostic["reason_codes"]
    assert diagnostic["metadata"]["unit"] == ["UAH", "USD"]
    assert "market_income" not in diagnostic


def test_valid_survey_retains_absence_and_row_provenance_without_duplicate_scope() -> None:
    frame = pd.DataFrame(
        {
            "household_id": ["a", "b"],
            "weight": [0.2, 0.8],
            "market_income": [30, 30],
            "period_id": [None, "2025-06"],
            "region_code": [None, "01"],
            "unit": [None, None],
            "source_id": ["snapshot-1", "snapshot-2"],
        }
    )
    survey = SurveyMicroData.model_validate(build_household_survey(frame))
    assert survey.period_id.tolist() == [None, "2025-06"]
    assert survey.region_id.tolist() == [None, "01"]
    assert {"period_id", "region_id"}.isdisjoint(survey.metadata)
    assert survey.metadata["source_id"] == "household_microdata"
    assert survey.metadata["row_source_id"] == ["snapshot-1", "snapshot-2"]
    assert (
        survey.metadata["unit_status"] == survey.sample_design["unit_status"] == "not_established"
    )


def test_empty_survey_has_no_invented_income_or_household() -> None:
    diagnostic = build_household_survey(pd.DataFrame())
    assert diagnostic["materialization_status"] == "blocked"
    assert diagnostic["input_row_count"] == 0
    assert {"market_income", "weights", "household_ids"}.isdisjoint(diagnostic)
    with pytest.raises(ValidationError):
        SurveyMicroData.model_validate(diagnostic)


def test_entirely_zero_weights_do_not_claim_a_population_mean() -> None:
    frame = _positive_households()
    frame["weight"] = 0.0
    diagnostic = build_household_survey(frame)
    assert diagnostic["reason_codes"] == ["no_positive_weight"]
    assert diagnostic["zero_weight_count"] == 3
    assert diagnostic["missing_counts"]["weight"] == 0
    assert "weights" not in diagnostic


@pytest.mark.parametrize("invalid", [True, 1 + 3j, 2**53 + 1, pd.Timestamp("2025-04-01")])
def test_non_measurement_cannot_be_coerced_to_income(invalid: object) -> None:
    frame = pd.DataFrame({"household_id": ["a"], "weight": [1.0], "market_income": [invalid]})
    diagnostic = build_household_survey(frame)
    assert diagnostic["reason_codes"] == ["invalid_required_values"]
    assert diagnostic["invalid_counts"]["market_income"] == 1
    assert "market_income" not in diagnostic
