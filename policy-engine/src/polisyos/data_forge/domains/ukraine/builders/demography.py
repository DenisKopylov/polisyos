"""Household, labor, and demographic enrichment builders for Ukraine."""

from __future__ import annotations

import hashlib
import json
import math
import re
from typing import Any

import numpy as np
import pandas as pd

from polisyos.data_forge.domains.ukraine.adapters import (
    _UKRAINE_REGION_CODES,
    _normalize_d3_region_code,
)
from polisyos.data_forge.domains.ukraine.manifests import (
    ArtifactRecord,
    HouseholdDiagnosticPanelBasis,
    NormalizedArtifactManifest,
    SourceSnapshotManifest,
    directory_tree_entries,
)
from polisyos.data_forge.domains.ukraine.models import PipelineConfig, StageId
from polisyos.data_forge.kernel.io import ensure_dirs
from polisyos.ir import TimeFrequency
from polisyos.ir.observation.contracts import (
    EntityScope,
    IdentificationMode,
    ObservationFamily,
    SourceConfidenceTier,
)

from .common import (
    OBSERVATION_FRAME_COLUMNS,
    StageBuildResult,
    _coerce_string_series,
    _regime_for_period_id,
    _safe_numeric_series,
)
from .io import (
    _load_optional_source_frame,
    _load_source_frame,
    _manifest_path,
    _stage_dir,
    _write_frame,
    _write_json,
)
from .observation import (
    UKRAINE_PERIOD_PROJECTION_VERSION,
    _period_series_to_iso_bounds,  # noqa: F401 - compatibility binding
    project_ukraine_observation_periods,
)
from .survey import build_household_survey

_SHA256_PATTERN = re.compile(r"^[0-9a-f]{64}$")


def _geography_status(region_code: object) -> str:
    """Describe explicit geographic scope without claiming it is verified."""
    if region_code is None or pd.isna(region_code):
        return "unknown"
    code = str(region_code)
    if code == "00":
        return "national"
    if code in _UKRAINE_REGION_CODES:
        return "regional"
    return "unverified_code"


def _optional_source_text(value: object) -> str | None:
    """Return source text without turning an absent scalar into a label."""
    if value is None:
        return None
    try:
        if bool(pd.isna(value)):
            return None
    except (TypeError, ValueError):
        pass
    text = str(value)
    return text if text.strip() else None


def _source_period_text(value: object) -> str | None:
    """Preserve an explicit empty period separately from an absent period."""
    if value is None:
        return None
    try:
        if bool(pd.isna(value)):
            return None
    except (TypeError, ValueError):
        pass
    return str(value)


def _weighted_value_summary(
    values: pd.Series,
    weights: pd.Series,
) -> tuple[float | None, int, int, int, float, str]:
    """Count measured zero-weight rows without adding mass or imputing missing inputs."""
    numeric_values = pd.to_numeric(values, errors="coerce")
    numeric_weights = pd.to_numeric(weights, errors="coerce")
    value_array = numeric_values.to_numpy(dtype=float, na_value=float("nan"))
    weight_array = numeric_weights.to_numpy(dtype=float, na_value=float("nan"))
    finite_values = np.isfinite(value_array)
    finite_weights = np.isfinite(weight_array)
    valid_weights = finite_weights & (weight_array >= 0.0)
    valid = finite_values & valid_weights
    observed_count = int(valid.sum())
    missing_value_count = int((~finite_values).sum())
    invalid_weight_count = int((~valid_weights).sum())
    pairs = sorted(
        (float(value), float(weight))
        for value, weight in zip(value_array[valid], weight_array[valid], strict=True)
    )
    weight_sum = math.fsum(weight for _, weight in pairs)
    mean = (
        float(math.fsum(value * weight for value, weight in pairs) / weight_sum)
        if pairs and weight_sum > 0.0
        else None
    )
    if not observed_count or weight_sum == 0.0:
        disposition = "missing" if missing_value_count == len(values) else "unavailable"
    elif observed_count < len(values):
        disposition = "partial"
    else:
        disposition = "observed"
    return mean, observed_count, missing_value_count, invalid_weight_count, weight_sum, disposition


def _weighted_average_series(values: pd.Series, weights: pd.Series) -> float:
    mean, _, _, _, _, status = _weighted_value_summary(values, weights)
    return mean if mean is not None and status == "observed" else float("nan")


def _validation_rows(source: pd.DataFrame) -> pd.DataFrame:
    """Resolve monthly join keys without turning unknown scope into a national link."""
    if source.empty or not {"period_id", "region_code"} <= set(source.columns):
        return source.iloc[:0].copy()
    frame = source.copy()
    raw = frame.get("region_source_value", frame["region_code"])
    frame["region_code"] = raw.map(_normalize_d3_region_code)
    frame["period_id"] = frame["period_id"].map(_source_period_text)
    _, _, status, _ = project_ukraine_observation_periods(
        frame["period_id"], time_grain=TimeFrequency.MONTH
    )
    # An explicitly recorded but unverified numeric code is not a shared
    # geographic key. Exclude it before computing comparison denominators.
    located = frame["region_code"].map(_geography_status).isin({"national", "regional"})
    return frame.loc[located & status.eq("valid")].copy()


def _measurement(frame: pd.DataFrame, column: str) -> pd.Series:
    values = pd.to_numeric(
        frame.get(column, pd.Series(float("nan"), index=frame.index)), errors="coerce"
    ).astype(float)
    return values.where(np.isfinite(values))


def _aggregate_labor_micro_panel(labor: pd.DataFrame) -> pd.DataFrame:
    labor = _validation_rows(labor)
    if labor.empty:
        return pd.DataFrame(
            columns=[
                "region_code",
                "period_id",
                "micro_participation_rate",
                "micro_employment_rate",
                "micro_informal_employment_rate",
                "micro_sample_weight",
                "micro_respondent_count",
            ]
        )
    frame = labor
    for field in ("weight", "participation_rate", "employment_flag", "informal_employment_flag"):
        frame[field] = _measurement(frame, field)
    rows: list[dict[str, Any]] = []
    for (region_code, period_id), group in frame.groupby(["region_code", "period_id"], sort=False):
        rows.append(
            {
                "region_code": region_code,
                "period_id": period_id,
                "micro_participation_rate": _weighted_average_series(
                    group["participation_rate"], group["weight"]
                ),
                "micro_employment_rate": _weighted_average_series(
                    group["employment_flag"], group["weight"]
                ),
                "micro_informal_employment_rate": _weighted_average_series(
                    group["informal_employment_flag"],
                    group["weight"],
                ),
                "micro_sample_weight": float(group["weight"].sum(min_count=1)),
                "micro_respondent_count": len(group),
            }
        )
    return pd.DataFrame.from_records(rows)


def _aggregate_household_income_panel(household: pd.DataFrame) -> pd.DataFrame:
    household = _validation_rows(household)
    if household.empty:
        return pd.DataFrame(
            columns=[
                "region_code",
                "period_id",
                "household_income_mean",
                "household_weight_sum",
            ]
        )
    frame = household
    for field in ("weight", "income"):
        frame[field] = _measurement(frame, field)
    rows: list[dict[str, Any]] = []
    for (region_code, period_id), group in frame.groupby(["region_code", "period_id"], sort=False):
        rows.append(
            {
                "region_code": region_code,
                "period_id": period_id,
                "household_income_mean": _weighted_average_series(group["income"], group["weight"]),
                "household_weight_sum": float(group["weight"].sum(min_count=1)),
            }
        )
    return pd.DataFrame.from_records(rows)


def _aggregate_employment_admin_panel(employment_service: pd.DataFrame) -> pd.DataFrame:
    employment_service = _validation_rows(employment_service)
    if employment_service.empty:
        return pd.DataFrame(
            columns=[
                "region_code",
                "period_id",
                "admin_employment_count",
                "vacancies",
                "admin_employment_rate_proxy",
            ]
        )
    frame = employment_service
    for field in ("employment_count", "vacancies"):
        frame[field] = _measurement(frame, field)
    aggregated = frame.groupby(["region_code", "period_id"], as_index=False).agg(
        admin_employment_count=(
            "employment_count",
            lambda values: values.sum(min_count=len(values)),
        ),
        vacancies=("vacancies", lambda values: values.sum(min_count=len(values))),
    )
    aggregated["admin_employment_rate_proxy"] = aggregated.groupby("period_id")[
        "admin_employment_count"
    ].transform(lambda series: series / max(float(series.max()), 1.0))
    return aggregated


def _extract_macro_labor_panel(macro: pd.DataFrame) -> pd.DataFrame:
    macro = _validation_rows(macro)
    if macro.empty or "metric_id" not in macro.columns or "observed_value" not in macro.columns:
        return pd.DataFrame(columns=["region_code", "period_id", "macro_labor_signal"])
    frame = macro.copy()
    frame["metric_id"] = _coerce_string_series(frame, "metric_id", fill="")
    frame = frame.loc[
        frame["metric_id"].str.contains(
            "labor|employment|unemployment|wage", case=False, regex=True
        )
    ]
    if frame.empty:
        return pd.DataFrame(columns=["region_code", "period_id", "macro_labor_signal"])
    frame["observed_value"] = _measurement(frame, "observed_value")
    return frame.groupby(["region_code", "period_id"], as_index=False).agg(
        macro_labor_signal=("observed_value", "mean")
    )


def _build_calibrated_household_cells(household: pd.DataFrame) -> pd.DataFrame:
    """Aggregate household rows while preserving scope, units, lineage and gaps."""
    columns = [
        "cell_id",
        "region_code",
        "period_id",
        "period_start",
        "period_end",
        "period_disposition",
        "period_reason",
        "period_projection_version",
        "geography_status",
        "region_source_values",
        "household_income_mean",
        "household_income_observed_count",
        "household_income_missing_count",
        "household_income_invalid_weight_count",
        "household_income_value_disposition",
        "market_income_mean",
        "market_income_observed_count",
        "market_income_missing_count",
        "market_income_invalid_weight_count",
        "market_income_value_disposition",
        "total_expenditure_mean",
        "total_expenditure_observed_count",
        "total_expenditure_missing_count",
        "total_expenditure_invalid_weight_count",
        "total_expenditure_value_disposition",
        "household_weight_sum",
        "contributor_count",
        "unit",
        "dataset_role",
        "semantic_id",
        "time_role",
        "input_source_id",
        "source_snapshot_id",
        "source_record_hashes",
        "source_hash_missing_count",
        "lineage_status",
        "source_status",
        "measurement_bias_flag",
        "trust_weight",
    ]
    if household.empty:
        return pd.DataFrame(columns=columns)

    frame = household.copy().reset_index(drop=True)
    frame["_row_position"] = range(len(frame))
    raw_cell_ids = (
        frame["cell_id"]
        if "cell_id" in frame.columns
        else pd.Series(pd.NA, index=frame.index, dtype="object")
    )
    raw_regions = (
        frame["region_code"]
        if "region_code" in frame.columns
        else pd.Series(pd.NA, index=frame.index, dtype="object")
    )
    region_values = (
        frame["region_source_value"] if "region_source_value" in frame.columns else raw_regions
    )
    frame["region_source_value"] = region_values.map(_optional_source_text)
    region_basis = frame["region_source_value"].where(
        frame["region_source_value"].notna(), raw_regions.map(_optional_source_text)
    )
    frame["region_code"] = region_basis.map(_normalize_d3_region_code).astype("string")
    frame["geography_status"] = frame["region_code"].map(_geography_status)
    frame["cell_id"] = pd.Series(
        [
            _optional_source_text(cell_id)
            or (
                f"cell::{region_code}::household_distribution"
                if _optional_source_text(region_code) is not None
                else None
            )
            for cell_id, region_code in zip(raw_cell_ids, frame["region_code"], strict=True)
        ],
        index=frame.index,
        dtype="string",
    )
    frame["period_id"] = (
        frame["period_id"].map(_source_period_text).astype("string")
        if "period_id" in frame.columns
        else pd.Series(pd.NA, index=frame.index, dtype="string")
    )
    optional_text_columns = {
        "unit": "unit",
        "dataset_role": "dataset_role",
        "semantic_id": "semantic_id",
        "time_role": "time_role",
        "input_source_id": "source_id",
        "source_snapshot_id": "source_snapshot_id",
        "record_hash": "record_hash",
        "status": "status",
    }
    for target, source in optional_text_columns.items():
        frame[target] = (
            frame[source].map(_optional_source_text) if source in frame.columns else None
        )
    for column in ("measurement_bias_flag", "trust_weight"):
        frame[column] = frame[column] if column in frame.columns else None
    frame["_snapshot_valid"] = frame["source_snapshot_id"].map(
        lambda value: bool(value and _SHA256_PATTERN.fullmatch(value))
    )
    frame["_record_hash_valid"] = frame["record_hash"].map(
        lambda value: bool(value and _SHA256_PATTERN.fullmatch(value))
    )
    frame["_lineage_row_key"] = [
        position if not (snapshot_valid and record_hash_valid) else None
        for position, snapshot_valid, record_hash_valid in zip(
            frame["_row_position"],
            frame["_snapshot_valid"],
            frame["_record_hash_valid"],
            strict=True,
        )
    ]
    frame["_unlocated_row_key"] = [
        position if pd.isna(cell_id) and pd.isna(region_code) else None
        for position, cell_id, region_code in zip(
            frame["_row_position"], frame["cell_id"], frame["region_code"], strict=True
        )
    ]
    frame["weight"] = pd.to_numeric(
        frame["weight"] if "weight" in frame.columns else pd.Series(pd.NA, index=frame.index),
        errors="coerce",
    )
    for column in ("income", "market_income", "total_expenditure"):
        source = (
            frame[column]
            if column in frame.columns
            else pd.Series(pd.NA, index=frame.index, dtype="object")
        )
        frame[column] = pd.to_numeric(source, errors="coerce")

    group_columns = [
        "cell_id",
        "region_code",
        "period_id",
        "geography_status",
        "unit",
        "dataset_role",
        "semantic_id",
        "time_role",
        "input_source_id",
        "source_snapshot_id",
        "status",
        "measurement_bias_flag",
        "trust_weight",
        "_unlocated_row_key",
        "_lineage_row_key",
    ]
    rows: list[dict[str, Any]] = []
    for _, group in frame.groupby(group_columns, sort=False, dropna=False):
        income = _weighted_value_summary(group["income"], group["weight"])
        market_income = _weighted_value_summary(group["market_income"], group["weight"])
        expenditure = _weighted_value_summary(group["total_expenditure"], group["weight"])
        hashes = sorted(value for value in group["record_hash"].tolist() if value is not None)
        region_sources = sorted(
            group["region_source_value"].tolist(),
            key=lambda value: (value is None, "" if value is None else value),
        )
        lineage_complete = bool(
            group["_snapshot_valid"].all() and group["_record_hash_valid"].all()
        )
        first = group.iloc[0]
        rows.append(
            {
                "cell_id": first["cell_id"],
                "region_code": first["region_code"],
                "period_id": first["period_id"],
                "geography_status": first["geography_status"],
                "region_source_values": region_sources,
                "household_income_mean": income[0],
                "household_income_observed_count": income[1],
                "household_income_missing_count": income[2],
                "household_income_invalid_weight_count": income[3],
                "household_income_value_disposition": income[5],
                "market_income_mean": market_income[0],
                "market_income_observed_count": market_income[1],
                "market_income_missing_count": market_income[2],
                "market_income_invalid_weight_count": market_income[3],
                "market_income_value_disposition": market_income[5],
                "total_expenditure_mean": expenditure[0],
                "total_expenditure_observed_count": expenditure[1],
                "total_expenditure_missing_count": expenditure[2],
                "total_expenditure_invalid_weight_count": expenditure[3],
                "total_expenditure_value_disposition": expenditure[5],
                "household_weight_sum": income[4],
                "contributor_count": len(group),
                "unit": first["unit"],
                "dataset_role": first["dataset_role"],
                "semantic_id": first["semantic_id"],
                "time_role": first["time_role"],
                "input_source_id": first["input_source_id"],
                "source_snapshot_id": first["source_snapshot_id"],
                "source_record_hashes": hashes,
                "source_hash_missing_count": len(group) - len(hashes),
                "lineage_status": "complete" if lineage_complete else "incomplete",
                "source_status": first["status"],
                "measurement_bias_flag": first["measurement_bias_flag"],
                "trust_weight": first["trust_weight"],
                "period_start": None,
                "period_end": None,
                "period_disposition": "missing",
                "period_reason": "period_identifier_missing",
                "period_projection_version": UKRAINE_PERIOD_PROJECTION_VERSION,
            }
        )
    cells = pd.DataFrame.from_records(rows)
    start, end, disposition, reason = project_ukraine_observation_periods(
        cells["period_id"], time_grain=TimeFrequency.MONTH
    )
    cells["period_start"] = start
    cells["period_end"] = end
    cells["period_disposition"] = disposition
    cells["period_reason"] = reason
    # A missing period withholds use in a dated estimate. It does not erase
    # an independently observed income or manufacture a date for it.
    cells["period_projection_version"] = UKRAINE_PERIOD_PROJECTION_VERSION
    return cells[columns]


def _build_household_distribution_observation_panel(
    calibrated_household_cells: pd.DataFrame,
) -> pd.DataFrame:
    if calibrated_household_cells.empty:
        return pd.DataFrame(columns=OBSERVATION_FRAME_COLUMNS)
    frame = calibrated_household_cells.copy()
    frame["_original_index"] = frame.index
    raw_cell_ids = (
        frame["cell_id"]
        if "cell_id" in frame.columns
        else pd.Series(pd.NA, index=frame.index, dtype="object")
    )
    raw_regions = (
        frame["region_code"]
        if "region_code" in frame.columns
        else pd.Series(pd.NA, index=frame.index, dtype="object")
    )
    frame["cell_id"] = raw_cell_ids.map(_optional_source_text).astype("string")
    frame["region_code"] = raw_regions.map(_normalize_d3_region_code).astype("string")
    located = frame["cell_id"].notna() | frame["region_code"].notna()
    frame = frame.loc[located].copy()
    if frame.empty:
        return pd.DataFrame(columns=OBSERVATION_FRAME_COLUMNS)
    original_index = frame["_original_index"].tolist()
    frame = frame.reset_index(drop=True)
    frame["period_id"] = _coerce_string_series(frame, "period_id", fill="")
    period_start, period_end, period_disposition, period_reason = (
        project_ukraine_observation_periods(frame["period_id"], time_grain=TimeFrequency.MONTH)
    )
    regime_values = [
        _regime_for_period_id(period_id) if disposition == "valid" else (None, None)
        for period_id, disposition in zip(frame["period_id"], period_disposition, strict=True)
    ]
    observations = pd.DataFrame(
        {
            "observation_id": [
                f"obs.household_distribution.household_income_mean.{idx:08d}"
                for idx in range(len(frame))
            ],
            "family": ObservationFamily.HOUSEHOLD_DISTRIBUTION.value,
            "time_grain": TimeFrequency.MONTH.value,
            "period_id": frame["period_id"],
            "period_start": period_start,
            "period_end": period_end,
            "period_disposition": period_disposition,
            "period_reason": period_reason,
            "period_projection_version": UKRAINE_PERIOD_PROJECTION_VERSION,
            "entity_scope": pd.Series(
                np.where(
                    frame["cell_id"].notna(),
                    EntityScope.CELL.value,
                    EntityScope.REGION.value,
                ),
                dtype="string",
            ),
            "entity_id": frame["cell_id"].astype("string"),
            "cell_id": frame["cell_id"].astype("string"),
            "region_code": frame["region_code"].astype("string"),
            "sector_id": pd.Series(["household_distribution"] * len(frame), dtype="string"),
            "metric_id": pd.Series(["household_income_mean"] * len(frame), dtype="string"),
            "observed_value": pd.to_numeric(frame["household_income_mean"], errors="coerce").astype(
                float
            ),
            "unit": frame.get(
                "unit", pd.Series([pd.NA] * len(frame), index=frame.index, dtype="string")
            ).astype("string"),
            "coverage_estimate": frame.get(
                "coverage_estimate", pd.Series([pd.NA] * len(frame), index=frame.index)
            ),
            "measurement_bias_flag": frame.get(
                "measurement_bias_flag",
                pd.Series([False] * len(frame), index=frame.index),
            )
            .fillna(False)
            .astype(bool),
            "censoring_mask": False,
            "trust_weight": pd.to_numeric(frame.get("trust_weight", 0.95), errors="coerce")
            .fillna(0.95)
            .astype(float),
            "lag_days_estimate": 0,
            "source_id": pd.Series(["household_microdata"] * len(frame), dtype="string"),
            "source_version": pd.Series(["v1"] * len(frame), dtype="string"),
            "regime_id": pd.Series([item[0] for item in regime_values], dtype="string"),
            "shock_mask": False,
            "schema_regime_id": pd.Series([item[1] for item in regime_values], dtype="string"),
            "identification_mode": pd.Series(
                [IdentificationMode.POINT_IDENTIFIED.value] * len(frame), dtype="string"
            ),
            "source_confidence_tier": pd.Series(
                [SourceConfidenceTier.CORE.value] * len(frame), dtype="string"
            ),
            "proxy_source_id": pd.Series([None] * len(frame), dtype="string"),
        }
    )
    for column in OBSERVATION_FRAME_COLUMNS:
        if column not in observations.columns:
            observations[column] = None
    observations.index = original_index
    return observations[OBSERVATION_FRAME_COLUMNS]


def build_household_diagnostic_panel(household: pd.DataFrame) -> pd.DataFrame:
    """Build candidate diagnostics without merging unknown or coarser scopes."""
    columns = [
        "family",
        "metric_id",
        "region_code",
        "region_source_values",
        "geography_status",
        "quarter_id",
        "source_period_id",
        "period_start",
        "period_end",
        "period_disposition",
        "period_reason",
        "time_grain",
        "time_role",
        "observed_value",
        "value_disposition",
        "observed_value_count",
        "missing_value_count",
        "invalid_weight_count",
        "unit",
        "dataset_role",
        "semantic_id",
        "source_id",
        "source_snapshot_id",
        "source_record_hashes",
        "contributor_count",
        "lineage_status",
        "source_status",
        "population_coverage",
        "custody",
        "currentness",
    ]
    if household.empty or not {"income", "weight"}.issubset(household.columns):
        return pd.DataFrame(columns=columns)

    frame = household.copy().reset_index(drop=True)
    frame["_row_position"] = range(len(frame))
    region_values = (
        frame["region_source_value"]
        if "region_source_value" in frame.columns
        else frame["region_code"]
        if "region_code" in frame.columns
        else pd.Series(pd.NA, index=frame.index, dtype="object")
    )
    frame["region_source_value"] = region_values.map(_optional_source_text)
    frame["region_code"] = (
        frame["region_source_value"].map(_normalize_d3_region_code).astype("string")
    )
    frame["_geography_status"] = frame["region_code"].map(_geography_status)
    quarter_values = (
        frame["quarter_id"].map(_source_period_text)
        if "quarter_id" in frame.columns
        else pd.Series([None] * len(frame), index=frame.index, dtype="object")
    )
    source_period_values = (
        frame["period_id"].map(_source_period_text)
        if "period_id" in frame.columns
        else pd.Series([None] * len(frame), index=frame.index, dtype="object")
    )
    frame["_source_period_id"] = source_period_values.where(
        source_period_values.notna(), quarter_values
    )
    projected_start, projected_end, projected_status, projected_reason = (
        project_ukraine_observation_periods(
            frame["_source_period_id"], time_grain=TimeFrequency.QUARTER
        )
    )
    frame["_period_start"] = projected_start
    frame["_period_end"] = projected_end
    frame["_period_disposition"] = projected_status
    frame["_period_reason"] = projected_reason

    for column in (
        "unit",
        "dataset_role",
        "semantic_id",
        "time_role",
        "source_id",
        "source_snapshot_id",
        "record_hash",
        "status",
    ):
        if column not in frame.columns:
            frame[column] = None
        frame[column] = frame[column].map(_optional_source_text)

    frame["_snapshot_valid"] = frame["source_snapshot_id"].map(
        lambda value: bool(value and _SHA256_PATTERN.fullmatch(value))
    )
    frame["_record_hash_valid"] = frame["record_hash"].map(
        lambda value: bool(value and _SHA256_PATTERN.fullmatch(value))
    )
    frame["_lineage_row_key"] = [
        position if not (snapshot_valid and record_hash_valid) else None
        for position, snapshot_valid, record_hash_valid in zip(
            frame["_row_position"],
            frame["_snapshot_valid"],
            frame["_record_hash_valid"],
            strict=True,
        )
    ]
    frame["_unlocated_row_key"] = [
        position if status == "unknown" else None
        for position, status in zip(frame["_row_position"], frame["_geography_status"], strict=True)
    ]

    group_columns = [
        "region_code",
        "_source_period_id",
        "source_id",
        "source_snapshot_id",
        "unit",
        "dataset_role",
        "semantic_id",
        "time_role",
        "status",
        "_unlocated_row_key",
        "_lineage_row_key",
    ]
    rows: list[dict[str, Any]] = []
    for _, group in frame.groupby(group_columns, dropna=False, sort=False):
        (
            weighted_mean,
            observed_count,
            missing_value_count,
            invalid_weight_count,
            _,
            source_value_disposition,
        ) = _weighted_value_summary(group["income"], group["weight"])
        period_disposition = str(group["_period_disposition"].iloc[0])
        lineage_complete = bool(
            group["_snapshot_valid"].all() and group["_record_hash_valid"].all()
        )
        observed_value = (
            weighted_mean
            if observed_count and period_disposition == "valid" and lineage_complete
            else None
        )
        if period_disposition != "valid":
            value_disposition = "withheld_period"
        elif not lineage_complete:
            value_disposition = "withheld_lineage"
        else:
            value_disposition = source_value_disposition

        source_hashes = sorted(
            value for value in group["record_hash"].tolist() if value is not None
        )
        region_sources = sorted(
            group["region_source_value"].tolist(),
            key=lambda value: (value is None, "" if value is None else value),
        )
        first = group.iloc[0]
        candidate_period = first["_source_period_id"]
        quarter_id = (
            candidate_period
            if period_disposition == "valid"
            and candidate_period
            and re.fullmatch(r"\d{4}[-_/]?Q[1-4]", candidate_period, re.I)
            else None
        )
        rows.append(
            {
                "family": ObservationFamily.HOUSEHOLD_DISTRIBUTION.value,
                "metric_id": "observed_value",
                "region_code": None if pd.isna(first["region_code"]) else str(first["region_code"]),
                "region_source_values": region_sources,
                "geography_status": first["_geography_status"],
                "quarter_id": quarter_id,
                "source_period_id": first["_source_period_id"],
                "period_start": first["_period_start"],
                "period_end": first["_period_end"],
                "period_disposition": period_disposition,
                "period_reason": first["_period_reason"],
                "time_grain": TimeFrequency.QUARTER.value,
                "time_role": first["time_role"],
                "observed_value": observed_value,
                "value_disposition": value_disposition,
                "observed_value_count": observed_count,
                "missing_value_count": missing_value_count,
                "invalid_weight_count": invalid_weight_count,
                "unit": first["unit"],
                "dataset_role": first["dataset_role"],
                "semantic_id": first["semantic_id"],
                "source_id": first["source_id"],
                "source_snapshot_id": first["source_snapshot_id"],
                "source_record_hashes": source_hashes,
                "contributor_count": len(group),
                "lineage_status": "complete" if lineage_complete else "incomplete",
                "source_status": first["status"],
                "population_coverage": None,
                "custody": "not_established",
                "currentness": "not_established",
            }
        )
    rows.sort(
        key=lambda row: tuple(
            "" if row[column] is None else str(row[column])
            for column in (
                "source_id",
                "source_snapshot_id",
                "region_code",
                "source_period_id",
                "unit",
                "dataset_role",
                "semantic_id",
                "time_role",
                "source_status",
                "source_record_hashes",
                "region_source_values",
            )
        )
    )
    return pd.DataFrame.from_records(rows, columns=columns)


def _build_household_diagnostic_basis(
    config: PipelineConfig,
    household: pd.DataFrame,
    panel_path: Any,
    panel: pd.DataFrame,
) -> HouseholdDiagnosticPanelBasis:
    """Bind D3 panel to its raw snapshot, normalized artifact, and row denominator."""
    source_id = "household_microdata"
    source_manifest_path = (
        config.build_root.manifests_dir / source_id / "source_snapshot_manifest.json"
    )
    normalized_manifest_path = (
        config.build_root.manifests_dir / source_id / config.sources[source_id].manifest_name
    )
    panel_artifact = ArtifactRecord.from_path(panel_path, row_count=len(panel))
    common: dict[str, Any] = {
        "source_row_count": len(household),
        "source_record_hashes": sorted(household["record_hash"].astype(str).tolist())
        if "record_hash" in household.columns
        else [],
        "panel_artifact": panel_artifact,
    }
    if not source_manifest_path.is_file() or not normalized_manifest_path.is_file():
        return HouseholdDiagnosticPanelBasis(status="incomplete", **common)
    source_bytes = source_manifest_path.read_bytes()
    normalized_bytes = normalized_manifest_path.read_bytes()
    snapshot = SourceSnapshotManifest.model_validate(json.loads(source_bytes))
    normalized = NormalizedArtifactManifest.model_validate(json.loads(normalized_bytes))
    if not snapshot.raw_artifacts:
        return HouseholdDiagnosticPanelBasis(status="incomplete", **common)
    raw = snapshot.raw_artifacts[0]
    from pathlib import Path

    raw_path = Path(raw.path)
    normalized_path = Path(normalized.normalized_artifact.path)
    raw_record = ArtifactRecord.from_path(raw_path)
    normalized_record = ArtifactRecord.from_path(normalized_path, row_count=len(household))
    snapshot_ids = (
        set(household["source_snapshot_id"].astype(str))
        if "source_snapshot_id" in household
        else set()
    )
    complete = bool(
        raw_path.is_dir()
        and raw.sha256
        and raw_record.sha256 == raw.sha256
        and normalized_record.sha256 == normalized.normalized_artifact.sha256
        and normalized.normalized_artifact.row_count == len(household)
        and snapshot_ids == {raw.sha256}
        and snapshot.raw_tree_entries
        and directory_tree_entries(raw_path) == snapshot.raw_tree_entries
    )
    return HouseholdDiagnosticPanelBasis(
        status="complete" if complete else "incomplete",
        raw_directory=raw_record,
        raw_tree_entries=snapshot.raw_tree_entries,
        source_snapshot_manifest_path=str(source_manifest_path),
        source_snapshot_manifest_sha256=hashlib.sha256(source_bytes).hexdigest(),
        normalized_manifest_path=str(normalized_manifest_path),
        normalized_manifest_sha256=hashlib.sha256(normalized_bytes).hexdigest(),
        normalized_artifact=normalized_record,
        source_snapshot_id=raw.sha256,
        **common,
    )


def _series_correlation(left: pd.Series, right: pd.Series) -> float:
    joined = pd.concat(
        [pd.to_numeric(left, errors="coerce"), pd.to_numeric(right, errors="coerce")],
        axis=1,
    ).dropna()
    if len(joined) < 2:
        return 0.0
    corr = joined.iloc[:, 0].corr(joined.iloc[:, 1])
    if pd.isna(corr):
        return 0.0
    return float(corr)


def _weighted_mape_frame(
    frame: pd.DataFrame,
    *,
    observed_column: str,
    predicted_column: str,
    weight_column: str,
) -> float:
    if frame.empty:
        return 1.0
    observed = (
        pd.to_numeric(frame[observed_column], errors="coerce").fillna(0.0).to_numpy(dtype=float)
    )
    predicted = (
        pd.to_numeric(frame[predicted_column], errors="coerce").fillna(0.0).to_numpy(dtype=float)
    )
    weights = pd.to_numeric(frame[weight_column], errors="coerce").fillna(1.0).to_numpy(dtype=float)
    denominator = np.maximum(np.abs(observed), 1e-9)
    if weights.sum() <= 1e-12:
        return float(np.mean(np.abs(observed - predicted) / denominator))
    return float(np.average(np.abs(observed - predicted) / denominator, weights=weights))


def _build_labor_validation_artifacts(
    *,
    labor: pd.DataFrame,
    household: pd.DataFrame,
    employment_service: pd.DataFrame,
    macro: pd.DataFrame,
) -> tuple[pd.DataFrame, pd.DataFrame, dict[str, Any]]:
    labor_micro_panel = _aggregate_labor_micro_panel(labor)
    household_panel = _aggregate_household_income_panel(household)
    employment_panel = _aggregate_employment_admin_panel(employment_service)
    macro_panel = _extract_macro_labor_panel(macro)

    validation_panel = (
        labor_micro_panel.merge(
            employment_panel,
            on=["region_code", "period_id"],
            how="outer",
        )
        .merge(
            household_panel,
            on=["region_code", "period_id"],
            how="left",
        )
        .merge(
            macro_panel,
            on=["region_code", "period_id"],
            how="left",
        )
    )
    if validation_panel.empty:
        validation_panel = pd.DataFrame(
            columns=[
                "region_code",
                "period_id",
                "micro_participation_rate",
                "micro_employment_rate",
                "micro_informal_employment_rate",
                "micro_sample_weight",
                "micro_respondent_count",
                "admin_employment_count",
                "vacancies",
                "admin_employment_rate_proxy",
                "household_income_mean",
                "household_weight_sum",
                "macro_labor_signal",
            ]
        )

    micro_periods = sorted(
        labor_micro_panel.get("period_id", pd.Series(dtype="string"))
        .dropna()
        .astype(str)
        .unique()
        .tolist()
    )
    admin_periods = sorted(
        employment_panel.get("period_id", pd.Series(dtype="string"))
        .dropna()
        .astype(str)
        .unique()
        .tolist()
    )
    micro_regions = sorted(
        labor_micro_panel.get("region_code", pd.Series(dtype="string"))
        .dropna()
        .astype(str)
        .unique()
        .tolist()
    )
    admin_regions = sorted(
        employment_panel.get("region_code", pd.Series(dtype="string"))
        .dropna()
        .astype(str)
        .unique()
        .tolist()
    )
    temporal_overlap_periods = sorted(set(micro_periods) & set(admin_periods))
    regional_overlap_codes = sorted(set(micro_regions) & set(admin_regions))
    overlap = validation_panel.dropna(
        subset=["micro_employment_rate", "admin_employment_rate_proxy"],
    ).copy()
    if overlap.empty:
        rationale: list[str] = []
        if not temporal_overlap_periods:
            rationale.append("no_temporal_overlap_between_micro_and_admin_labor_panels")
        if not regional_overlap_codes:
            rationale.append("no_region_overlap_between_micro_and_admin_labor_panels")
        if not rationale:
            rationale.append("no_overlap_between_micro_and_admin_labor_panels")
        report = {
            "schema_version": "1.0",
            "family": ObservationFamily.LABOR_MARKET.value,
            "bias_validated": False,
            "promotion_allowed": False,
            "overlap_rows": 0,
            "employment_correlation": 0.0,
            "employment_wmape": 1.0,
            "macro_correlation": 0.0,
            "micro_period_min": micro_periods[0] if micro_periods else None,
            "micro_period_max": micro_periods[-1] if micro_periods else None,
            "admin_period_min": admin_periods[0] if admin_periods else None,
            "admin_period_max": admin_periods[-1] if admin_periods else None,
            "temporal_overlap_period_count": len(temporal_overlap_periods),
            "regional_overlap_count": len(regional_overlap_codes),
            "rationale": rationale,
        }
        corrected_panel = employment_panel.copy()
        if not corrected_panel.empty:
            corrected_panel["corrected_employment_rate"] = corrected_panel[
                "admin_employment_rate_proxy"
            ]
            corrected_panel["measurement_bias_flag"] = True
            corrected_panel["trust_weight"] = 0.55
        else:
            corrected_panel = pd.DataFrame(
                columns=[
                    "region_code",
                    "period_id",
                    "corrected_employment_rate",
                    "measurement_bias_flag",
                    "trust_weight",
                ]
            )
        return validation_panel, corrected_panel, report

    overlap["validation_weight"] = pd.to_numeric(
        overlap.get("micro_sample_weight", 1.0),
        errors="coerce",
    ).fillna(1.0)
    overlap["correction_factor"] = np.where(
        overlap["admin_employment_rate_proxy"].to_numpy(dtype=float) > 1e-9,
        overlap["micro_employment_rate"].to_numpy(dtype=float)
        / np.maximum(overlap["admin_employment_rate_proxy"].to_numpy(dtype=float), 1e-9),
        1.0,
    )
    overlap["correction_factor"] = np.clip(overlap["correction_factor"], 0.25, 4.0)
    employment_correlation = _series_correlation(
        overlap["micro_employment_rate"],
        overlap["admin_employment_rate_proxy"],
    )
    employment_wmape = _weighted_mape_frame(
        overlap,
        observed_column="micro_employment_rate",
        predicted_column="admin_employment_rate_proxy",
        weight_column="validation_weight",
    )
    macro_overlap = overlap.dropna(subset=["macro_labor_signal"]).copy()
    if not macro_overlap.empty:
        macro_scaled = pd.to_numeric(macro_overlap["macro_labor_signal"], errors="coerce").fillna(
            0.0
        )
        macro_scaled = macro_scaled / max(float(macro_scaled.max()), 1.0)
        macro_correlation = _series_correlation(
            macro_scaled, macro_overlap["micro_employment_rate"]
        )
    else:
        macro_correlation = 0.0

    bias_validated = bool(
        len(overlap) >= 4
        and employment_correlation >= 0.60
        and employment_wmape <= 0.35
        and (macro_correlation >= 0.40 or macro_overlap.empty)
    )

    correction_by_region = overlap.groupby("region_code", as_index=False).agg(
        region_correction_factor=("correction_factor", "median")
    )
    corrected_panel = employment_panel.merge(correction_by_region, on="region_code", how="left")
    corrected_panel["region_correction_factor"] = corrected_panel[
        "region_correction_factor"
    ].fillna(float(np.median(overlap["correction_factor"])) if not overlap.empty else 1.0)
    corrected_panel["corrected_employment_rate"] = np.clip(
        corrected_panel["admin_employment_rate_proxy"].to_numpy(dtype=float)
        * corrected_panel["region_correction_factor"].to_numpy(dtype=float),
        0.0,
        1.0,
    )
    corrected_panel["measurement_bias_flag"] = not bias_validated
    corrected_panel["trust_weight"] = 0.90 if bias_validated else 0.65

    report = {
        "schema_version": "1.0",
        "family": ObservationFamily.LABOR_MARKET.value,
        "bias_validated": bias_validated,
        "promotion_allowed": bias_validated,
        "overlap_rows": len(overlap),
        "employment_correlation": float(employment_correlation),
        "employment_wmape": float(employment_wmape),
        "macro_correlation": float(macro_correlation),
        "median_correction_factor": float(np.median(overlap["correction_factor"]))
        if not overlap.empty
        else 1.0,
        "rationale": (
            ["labor_proxy_promoted_via_bias_validation"]
            if bias_validated
            else ["labor_proxy_remains_proxy_until_bias_validation_improves"]
        ),
    }
    return validation_panel, corrected_panel, report


def build_d3_stage(config: PipelineConfig) -> StageBuildResult:
    """Build D3 household, labor, and distress enrichment artifacts."""

    build_root = config.build_root
    stage_dir = _stage_dir(build_root, StageId.D3)
    ensure_dirs(stage_dir)
    outputs: dict[str, ArtifactRecord] = {}
    warnings: list[str] = []

    household = _load_source_frame(config, "household_microdata")
    labor = _load_source_frame(config, "labor_force_microdata")
    pfu = _load_source_frame(config, "pfu_debt")
    wage = _load_source_frame(config, "wage_arrears")
    distress = _load_source_frame(config, "distress_events")
    employment_service = _load_optional_source_frame(
        config,
        "employment_service",
        columns=[
            "agent_id",
            "region_code",
            "period_id",
            "employment_count",
            "vacancies",
        ],
    )
    if employment_service is None:
        employment_service = pd.DataFrame(
            columns=[
                "agent_id",
                "region_code",
                "period_id",
                "employment_count",
                "vacancies",
            ]
        )
    macro = _load_optional_source_frame(
        config,
        "macro_nbu_derzhstat",
        columns=["metric_id", "observed_value", "region_code", "period_id"],
    )
    if macro is None:
        macro = pd.DataFrame(columns=["metric_id", "observed_value", "region_code", "period_id"])

    household_contract = build_household_survey(household)
    microsim_contract_path = stage_dir / "microsim_survey_contract_v1.json"
    _write_json(microsim_contract_path, household_contract)
    outputs["microsim_survey_contract_v1.json"] = ArtifactRecord.from_path(microsim_contract_path)

    corrected_firms = pfu.assign(
        selection_term=np.log1p(_safe_numeric_series(pfu, "debt_amount", fill=0.0))
    ).assign(
        corrected_exit_bias=lambda frame: frame["selection_term"]
        / (frame["selection_term"].max() or 1.0)
    )
    outputs["corrected_firm_panels.parquet"] = _write_frame(
        stage_dir / "corrected_firm_panels.parquet",
        corrected_firms,
    )

    survival_frame = pd.DataFrame(
        {
            "duration": np.maximum(
                _safe_numeric_series(distress, "months_to_event", fill=12.0), 1.0
            ),
            "event": (_safe_numeric_series(distress, "event_flag", fill=1.0) > 0.0).astype(int),
            "risk_signal": _safe_numeric_series(
                pfu.reindex(distress.index), "debt_amount", fill=0.0
            ),
            "wage_arrears": _safe_numeric_series(
                wage.reindex(distress.index), "arrears_amount", fill=0.0
            ),
        }
    )
    outputs["survival_hazard_estimates.parquet"] = _write_frame(
        stage_dir / "survival_hazard_estimates.parquet",
        survival_frame,
    )

    labor_validation_panel, labor_corrected_panel, labor_bias_validation = (
        _build_labor_validation_artifacts(
            labor=labor,
            household=household,
            employment_service=employment_service,
            macro=macro,
        )
    )
    outputs["labor_validation_panel.parquet"] = _write_frame(
        stage_dir / "labor_validation_panel.parquet",
        labor_validation_panel,
    )
    outputs["labor_market_corrected_panel.parquet"] = _write_frame(
        stage_dir / "labor_market_corrected_panel.parquet",
        labor_corrected_panel,
    )
    labor_bias_validation_path = _write_json(
        stage_dir / "labor_bias_validation.json",
        labor_bias_validation,
    )
    outputs["labor_bias_validation.json"] = ArtifactRecord.from_path(labor_bias_validation_path)

    calibrated_household_cells = _build_calibrated_household_cells(household)
    outputs["calibrated_household_cells.parquet"] = _write_frame(
        stage_dir / "calibrated_household_cells.parquet",
        calibrated_household_cells,
    )

    household_diagnostic_panel = build_household_diagnostic_panel(household)
    household_diagnostic_panel_path = stage_dir / "household_candidate_panel.parquet"
    outputs["household_candidate_panel.parquet"] = _write_frame(
        household_diagnostic_panel_path, household_diagnostic_panel
    )
    household_diagnostic_basis = _build_household_diagnostic_basis(
        config, household, household_diagnostic_panel_path, household_diagnostic_panel
    )
    household_diagnostic_basis_path = stage_dir / "household_candidate_basis.json"
    _write_json(household_diagnostic_basis_path, household_diagnostic_basis)
    outputs["household_candidate_basis.json"] = ArtifactRecord.from_path(
        household_diagnostic_basis_path
    )

    lesson_registry_path = stage_dir / "lesson_registry_seed_v1.json"
    _write_json(
        lesson_registry_path,
        {
            "schema_version": "1.0",
            "lessons": [
                {
                    "lesson_id": "lesson::data_quality::household_weights",
                    "status": "success",
                    "message": "Household microdata contract generated for server-side calibration.",
                },
                {
                    "lesson_id": "lesson::data_quality::labor_bias_validation",
                    "status": "success"
                    if labor_bias_validation.get("bias_validated")
                    else "warning",
                    "message": (
                        "Labor proxy promoted via bias validation."
                        if labor_bias_validation.get("bias_validated")
                        else "Labor proxy remains provisional until bias validation improves."
                    ),
                },
            ],
        },
    )
    outputs["lesson_registry_seed_v1.json"] = ArtifactRecord.from_path(lesson_registry_path)

    for source_id in ("logistics_mobility_displacement", "land_cadastre"):
        source = config.sources[source_id]
        source_path = config.build_root.normalized_dir / source_id / source.normalized_artifact
        if not source_path.exists():
            skipped_path = _manifest_path(build_root, f"{source_id}_skipped_source_manifest.json")
            _write_json(
                skipped_path,
                {
                    "source_id": source_id,
                    "reason": source.optional_reason or "optional_source_not_configured",
                },
            )
            outputs[skipped_path.name] = ArtifactRecord.from_path(skipped_path)
            warnings.append(f"optional source skipped: {source_id}")

    return StageBuildResult(
        outputs=outputs,
        warnings=warnings,
        metrics={
            "household_rows": len(household),
            "labor_rows": len(labor),
            "distress_rows": len(distress),
            "labor_validation_overlap_rows": int(labor_bias_validation.get("overlap_rows", 0)),
            "labor_bias_validated": bool(labor_bias_validation.get("bias_validated", False)),
        },
        manifest_paths=[lesson_registry_path, labor_bias_validation_path],
    )


__all__ = ("build_d3_stage",)
