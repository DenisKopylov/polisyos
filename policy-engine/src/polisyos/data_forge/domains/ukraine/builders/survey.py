"""Build candidate SurveyMicroData-shaped payloads from household observations.

The producer has no authority to infer, fill, or certify missing source values.
"""

from __future__ import annotations

import json
import math
from datetime import date, datetime
from typing import Any

import numpy as np
import pandas as pd

_REQUIRED_COLUMNS = ("household_id", "market_income", "weight")
_NULL_ID_TOKENS = frozenset({"", "<na>", "nan", "none", "null", "unknown"})
_ROW_METADATA_COLUMNS = (
    "unit",
    "role",
    "dataset_role",
    "semantic_id",
    "time_role",
    "time_granularity",
    "geo_granularity",
    "geography_status",
    "source_snapshot_id",
    "record_hash",
    "status",
    "source_file",
    "source_id",
    "region_source_value",
)


def _is_missing(value: object) -> bool:
    """Identify scalar null values without treating compound values as booleans."""
    try:
        missing = pd.isna(value)
    except (TypeError, ValueError):
        return False
    return isinstance(missing, (bool, np.bool_)) and bool(missing)


def _json_scalar(value: object) -> str | int | float | bool | None:
    """Convert one scalar to a stable JSON-safe value while retaining absence."""
    if _is_missing(value):
        return None
    if isinstance(value, np.generic):
        value = value.item()
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    if isinstance(value, float) and not math.isfinite(value):
        return None
    if isinstance(value, (str, int, float, bool)):
        return value
    isoformat = getattr(value, "isoformat", None)
    if callable(isoformat):
        return str(isoformat())
    return str(value)


def _row_sort_key(row: dict[object, object]) -> str:
    """Serialize all source fields canonically to stabilize array order."""
    values = [
        {
            "column_type": type(column).__name__,
            "column": str(column),
            "value": _json_scalar(value),
        }
        for column, value in row.items()
    ]
    values.sort(key=lambda item: (item["column"], item["column_type"]))
    return json.dumps(
        values, ensure_ascii=True, sort_keys=True, separators=(",", ":"), allow_nan=False
    )


def _household_id(value: object) -> tuple[str | None, str | None]:
    """Return a usable source ID and its missing or invalid disposition."""
    if _is_missing(value):
        return None, "missing"
    result = str(_json_scalar(value)).strip()
    if not result:
        return None, "missing"
    if result.casefold() in _NULL_ID_TOKENS:
        return None, "invalid"
    return result, None


def _numeric_column(
    frame: pd.DataFrame,
    name: str,
) -> tuple[np.ndarray, int, int, bool]:
    """Return numeric values and missing, invalid, and absent-column facts."""
    if name not in frame.columns:
        return np.full(len(frame), np.nan, dtype=float), len(frame), 0, True
    source = frame[name]

    # Booleans, timestamps and complex numbers are not scalar survey measurements.
    # Reject integer precision loss before conversion to SurveyMicroData float arrays.
    def usable(value: object) -> bool:
        if isinstance(
            value,
            (bool, np.bool_, complex, np.complexfloating, date, np.datetime64, np.timedelta64),
        ):
            return False
        return not isinstance(value, (int, np.integer)) or abs(int(value)) <= 2**53

    mask = source.map(usable)
    parsed = pd.to_numeric(source.astype(object).where(mask, None), errors="coerce")
    values = parsed.to_numpy(dtype=float, na_value=np.nan)
    missing_mask = source.isna().to_numpy(dtype=bool)
    finite_mask = np.isfinite(values)
    missing_count = int(missing_mask.sum())
    invalid_count = int((~missing_mask & ~finite_mask).sum())
    return values, missing_count, invalid_count, False


def _unit_conflict(frame: pd.DataFrame) -> bool:
    """Reject rows whose declared units cannot share one market-income array."""
    if "unit" not in frame.columns or frame.empty:
        return False
    units = [_json_scalar(value) for value in frame["unit"].tolist()]
    observed = {
        json.dumps(value, sort_keys=True, allow_nan=False) for value in units if value is not None
    }
    missing = sum(value is None for value in units)
    return len(observed) > 1 or (bool(observed) and missing > 0)


def _region_column(frame: pd.DataFrame) -> str | None:
    """Select an explicitly named region field without filling one from another."""
    return next(
        (column for column in ("region_id", "region_code", "region") if column in frame.columns),
        None,
    )


def _base_metadata(
    frame: pd.DataFrame, order: list[int], household_ids: list[str | None]
) -> dict[str, Any]:
    """Preserve available row-level source semantics without authority claims."""
    metadata: dict[str, Any] = {
        "authority_purpose": "candidate_survey_input",
        "authority_status": "not_established",
        "may_not_use_for": [
            "governance_admissibility",
            "legal_authority",
            "publication",
        ],
        "source_id": "household_microdata",
        "row_count": len(order),
        "row_order": "canonical_full_source_row_json",
        "household_id_duplicate_extra_rows": sum(value is not None for value in household_ids)
        - len({value for value in household_ids if value is not None}),
    }
    for column in _ROW_METADATA_COLUMNS:
        if column in frame.columns:
            metadata["row_source_id" if column == "source_id" else column] = [
                _json_scalar(frame.iloc[index][column]) for index in order
            ]
    if "unit" in frame.columns:
        observed_units = {
            json.dumps(value, sort_keys=True, allow_nan=False)
            for value in (_json_scalar(item) for item in frame["unit"].tolist())
            if value is not None
        }
        metadata["unit_status"] = (
            "source_declared_unverified" if observed_units else "not_established"
        )
    else:
        metadata["unit_status"] = "not_established"
    return metadata


def _diagnostic(
    frame: pd.DataFrame,
    *,
    order: list[int],
    household_ids: list[str | None],
    missing_counts: dict[str, int],
    invalid_counts: dict[str, int],
    missing_columns: list[str],
    zero_weight_count: int,
    zero_weight_missing_market_income_count: int,
    negative_weight_count: int,
    unit_conflict: bool,
    reason_codes: list[str],
) -> dict[str, Any]:
    """Return a JSON-safe refusal that cannot validate as SurveyMicroData."""
    metadata = _base_metadata(frame, order, household_ids)
    if "period_id" in frame.columns:
        metadata["period_id"] = [_json_scalar(frame.iloc[index]["period_id"]) for index in order]
    region_column = _region_column(frame)
    if region_column is not None:
        metadata["region_id"] = [_json_scalar(frame.iloc[index][region_column]) for index in order]
        metadata["region_source_column"] = region_column
    return {
        "diagnostic_schema": "policyos.data_forge.ukraine.survey_micro_data_diagnostic.v1",
        "materialization_status": "blocked",
        "reason_code": reason_codes[0],
        "reason_codes": reason_codes,
        "input_row_count": len(frame),
        "missing_columns": missing_columns,
        "missing_counts": missing_counts,
        "invalid_counts": invalid_counts,
        "zero_weight_count": zero_weight_count,
        "zero_weight_missing_market_income_count": zero_weight_missing_market_income_count,
        "negative_weight_count": negative_weight_count,
        "unit_conflict": unit_conflict,
        "metadata": metadata,
    }


def build_household_survey(household: pd.DataFrame) -> dict[str, Any]:
    """Build a source-faithful SurveyMicroData payload or a blocked diagnostic.

    The accepted payload uses the exact SurveyMicroData field names. Required
    measurements are never synthesized, zero weights are retained, and optional
    period or geography values preserve per-row absence.

    Args:
        household: Normalized household source rows.

    Returns:
        A JSON-safe payload compatible with SurveyMicroData, or an explicit
        non-materializable diagnostic when required observations are unavailable.
    """
    if not isinstance(household, pd.DataFrame):
        raise TypeError("household survey input must be a pandas DataFrame")
    frame = household.copy()
    if not all(isinstance(column, str) for column in frame.columns) or not frame.columns.is_unique:
        raise ValueError("household survey column names must be unique strings")

    records = frame.to_dict(orient="records")
    order = sorted(range(len(records)), key=lambda index: _row_sort_key(records[index]))
    ids_and_states = [_household_id(records[index].get("household_id")) for index in order]
    household_ids = [value for value, _ in ids_and_states]
    missing_counts = {
        "household_id": sum(state == "missing" for _, state in ids_and_states),
    }
    invalid_counts = {
        "household_id": sum(state == "invalid" for _, state in ids_and_states),
    }
    missing_columns: list[str] = []
    if "household_id" not in frame.columns:
        missing_columns.append("household_id")
        missing_counts["household_id"] = len(frame)

    market_income, market_missing, market_invalid, market_absent = _numeric_column(
        frame, "market_income"
    )
    weights, weight_missing, weight_invalid, weight_absent = _numeric_column(frame, "weight")
    missing_counts.update({"market_income": market_missing, "weight": weight_missing})
    invalid_counts.update({"market_income": market_invalid, "weight": weight_invalid})
    if market_absent:
        missing_columns.append("market_income")
    if weight_absent:
        missing_columns.append("weight")

    if "weight" in frame.columns:
        finite_weights = np.isfinite(weights)
        zero_weight_count = int((finite_weights & (weights == 0.0)).sum())
        negative_weight_count = int((finite_weights & (weights < 0.0)).sum())
    else:
        finite_weights = np.zeros(len(frame), dtype=bool)
        zero_weight_count = 0
        negative_weight_count = 0
    finite_market_income = np.isfinite(market_income)
    zero_weight_missing_market_income_count = int(
        (finite_weights & (weights == 0.0) & ~finite_market_income).sum()
    )

    unit_conflict = _unit_conflict(frame)
    reason_codes: list[str] = []
    if frame.empty:
        reason_codes.append("empty_household_observations")
    if missing_columns:
        reason_codes.append("missing_required_columns")
    if any(missing_counts.values()):
        reason_codes.append("missing_required_values")
    if any(invalid_counts.values()):
        reason_codes.append("invalid_required_values")
    if negative_weight_count:
        reason_codes.append("negative_weights")
    if len(frame) and zero_weight_count == len(frame):
        reason_codes.append("no_positive_weight")
    if unit_conflict:
        reason_codes.append("incompatible_market_income_units")

    if reason_codes:
        return _diagnostic(
            frame,
            order=order,
            household_ids=household_ids,
            missing_counts=missing_counts,
            invalid_counts=invalid_counts,
            missing_columns=sorted(missing_columns),
            zero_weight_count=zero_weight_count,
            zero_weight_missing_market_income_count=zero_weight_missing_market_income_count,
            negative_weight_count=negative_weight_count,
            unit_conflict=unit_conflict,
            reason_codes=reason_codes,
        )

    ordered = frame.iloc[order].reset_index(drop=True)
    ordered_ids = [household_ids[position] for position in range(len(order))]
    market_income_values = [float(market_income[position]) for position in order]
    weight_values = [float(weights[position]) for position in order]
    metadata = _base_metadata(frame, order, household_ids)
    payload: dict[str, Any] = {
        "market_income": market_income_values,
        "weights": weight_values,
        "household_ids": ordered_ids,
        "metadata": metadata,
        "sample_design": {
            "weight_source_column": "weight",
            "weight_semantics": "source_values",
            "unit_status": metadata["unit_status"],
        },
    }
    if "period_id" in ordered.columns:
        payload["period_id"] = [_json_scalar(value) for value in ordered["period_id"].tolist()]
    region_column = _region_column(ordered)
    if region_column is not None:
        payload["region_id"] = [_json_scalar(value) for value in ordered[region_column].tolist()]
        payload["metadata"]["region_source_column"] = region_column

    reserved = {
        "household_id",
        "market_income",
        "weight",
        "period_id",
        "quarter_id",
        "year",
        "region_id",
        "region_code",
        "region",
        "cell_id",
        *_ROW_METADATA_COLUMNS,
    }
    feature_names: list[str] = []
    feature_missing_counts: dict[str, int] = {}
    for column in sorted(ordered.columns):
        if column in reserved or not pd.api.types.is_numeric_dtype(ordered[column].dtype):
            continue
        values = pd.to_numeric(ordered[column], errors="coerce").to_numpy(
            dtype=float, na_value=np.nan
        )
        finite = np.isfinite(values)
        if not finite.all():
            feature_missing_counts[column] = int((~finite).sum())
            continue
        feature_names.append(column)
    if feature_names:
        payload["features"] = [
            [float(ordered.iloc[row][column]) for column in feature_names]
            for row in range(len(ordered))
        ]
        payload["feature_names"] = feature_names
    if feature_missing_counts:
        payload["metadata"]["omitted_feature_missing_counts"] = feature_missing_counts
    return payload
