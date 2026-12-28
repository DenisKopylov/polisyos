"""Candidate-only binding between one forecast and an EMP-01 source member."""

from __future__ import annotations

import hashlib
import json
import math
import re
from collections.abc import Mapping
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, StrictInt, model_validator

from polisyos.ir import ArtifactRefModel

FORECAST_PROFILE_MEMBER_KIND = "runtime.forecast_profile_member"
FORECAST_PROFILE_MEMBER_SCHEMA = "runtime.forecast_profile_member.v1"
FORECAST_PROFILE_MEMBER_SCHEMA_VERSION = "1.0"
FORECAST_PROFILE_MEMBER_CONTRACT_VERSION = "policyos.runtime.forecast_profile_member.v1"
VALUE_DATA_PROFILE_KIND = "runtime.value_data_profile"
VALUE_OWNER_PROJECTION_KIND = "runtime.value_owner_source_projection"


def forecast_profile_observed_series_sha256(values: object) -> str:
    """Hash a finite numeric series using the forecast owner's JSON encoding."""

    if not isinstance(values, (tuple, list)) or not values:
        raise ValueError("forecast_profile_member_observed_series_missing")
    normalized: list[float] = []
    for value in values:
        if isinstance(value, bool):
            raise ValueError("forecast_profile_member_observed_series_non_numeric")
        try:
            numeric = float(value)
        except (TypeError, ValueError, OverflowError) as exc:
            raise ValueError("forecast_profile_member_observed_series_non_numeric") from exc
        if not math.isfinite(numeric):
            raise ValueError("forecast_profile_member_observed_series_nonfinite")
        normalized.append(numeric)
    encoded = json.dumps(
        normalized,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


class ForecastProfileMemberV1(BaseModel):
    """Exact candidate join receipt for one profile unit and observed series.

    The receipt binds the selected immutable profile and its exact activated
    source projection to the observed forecast-series artifacts. It does not
    establish population completeness, source currentness, treatment
    assignment, issuer authority, or causal calibration.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    schema_version: Literal["policyos.runtime.forecast_profile_member.v1"]
    status: Literal["joined_candidate"]
    profile_ref: ArtifactRefModel
    profile_content_hash: str = Field(pattern=r"^sha256:[0-9a-f]{64}$")
    source_projection_ref: ArtifactRefModel
    source_projection_content_sha256: str = Field(pattern=r"^sha256:[0-9a-f]{64}$")
    observed_source_ref: ArtifactRefModel
    observed_data_ref: ArtifactRefModel
    target_metric: str = Field(min_length=1)
    unit_id: str = Field(min_length=1)
    outcome: str = Field(min_length=1)
    measurement_unit: str = Field(min_length=1)
    period_ids: tuple[StrictInt, ...] = Field(min_length=1)
    row_content_hashes: tuple[str, ...] = Field(min_length=1)
    selected_rows_content_hash: str = Field(pattern=r"^sha256:[0-9a-f]{64}$")
    observed_series_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    row_count: StrictInt = Field(ge=1)
    treatment_assignment_status: Literal["owner_assignment_unresolved"]
    population_scope_status: Literal["not_established"] = "not_established"
    completeness_status: Literal["not_established"] = "not_established"
    source_relation_status: Literal["not_established"] = "not_established"
    source_time_status: Literal["not_established"] = "not_established"
    authority_scope: Literal["predictive_only"] = "predictive_only"

    @classmethod
    def from_profile_rows(
        cls,
        *,
        profile: Mapping[str, Any],
        profile_ref: ArtifactRefModel,
        source_projection_ref: ArtifactRefModel,
        source_projection_content_sha256: str,
        observed_source_ref: ArtifactRefModel,
        observed_data_ref: ArtifactRefModel,
        target_metric: str,
        unit_id: str,
        observed_values: object,
    ) -> tuple[ForecastProfileMemberV1, tuple[float, ...]]:
        """Rebuild a selection from the same profile bytes at issue and consumption.

        Runtime separately validates the acquisition and its source-row mapping.
        This comparison does not grant source authority or establish currentness.
        """

        if not target_metric or target_metric != target_metric.strip():
            raise ValueError("forecast_profile_member_target_metric_invalid")
        if not unit_id or unit_id != unit_id.strip():
            raise ValueError("forecast_profile_member_unit_id_invalid")
        if profile.get("outcome") != target_metric:
            raise ValueError("forecast_profile_member_outcome_target_mismatch")
        rows = profile.get("rows")
        if (
            profile.get("schema_version")
            not in (
                "policyos.runtime.value_data_profile.v2",
                "policyos.runtime.value_data_profile.v3",
            )
            or not isinstance(rows, (tuple, list))
            or profile.get("owner_row_count") != len(rows)
            or any(
                not isinstance(row, dict)
                or not isinstance(row.get("unit_id"), str)
                or type(row.get("period_id")) is not int
                or type(row.get("outcome_value")) not in (int, float)
                or row.get("measurement_unit") != profile.get("measurement_unit")
                for row in rows
            )
        ):
            raise ValueError("forecast_profile_member_profile_rows_invalid")
        selected = sorted(
            (row for row in rows if row["unit_id"] == unit_id),
            key=lambda row: row["period_id"],
        )
        if not selected:
            raise ValueError("forecast_profile_member_unit_not_found")
        periods = tuple(row["period_id"] for row in selected)
        if len(set(periods)) != len(periods):
            raise ValueError("forecast_profile_member_duplicate_unit_period")
        digest = forecast_profile_observed_series_sha256(observed_values)
        row_values = tuple(float(row["outcome_value"]) for row in selected)
        if forecast_profile_observed_series_sha256(row_values) != digest:
            raise ValueError("forecast_profile_member_observed_series_mismatch")
        row_payloads = [
            {**row, "outcome_value": value} for row, value in zip(selected, row_values, strict=True)
        ]
        encoded = json.dumps(row_payloads, sort_keys=True, separators=(",", ":"), allow_nan=False)
        receipt = cls(
            schema_version=FORECAST_PROFILE_MEMBER_CONTRACT_VERSION,
            status="joined_candidate",
            profile_ref=profile_ref,
            profile_content_hash=profile["content_hash"],
            source_projection_ref=source_projection_ref,
            source_projection_content_sha256=source_projection_content_sha256,
            observed_source_ref=observed_source_ref,
            observed_data_ref=observed_data_ref,
            target_metric=target_metric,
            unit_id=unit_id,
            outcome=profile["outcome"],
            measurement_unit=profile["measurement_unit"],
            period_ids=periods,
            row_content_hashes=tuple(row["row_content_hash"] for row in selected),
            selected_rows_content_hash="sha256:"
            + hashlib.sha256(encoded.encode("utf-8")).hexdigest(),
            observed_series_sha256=digest,
            row_count=len(selected),
            treatment_assignment_status=profile["treatment_assignment_status"],
        )
        return receipt, row_values

    @model_validator(mode="after")
    def _verify_receipt(self) -> ForecastProfileMemberV1:
        if self.target_metric != self.outcome:
            raise ValueError("forecast_profile_member_outcome_target_mismatch")
        if any(
            not value or value != value.strip() for value in (self.unit_id, self.measurement_unit)
        ):
            raise ValueError("forecast_profile_member_selection_identity_missing")
        if self.row_count != len(self.period_ids) or self.row_count != len(self.row_content_hashes):
            raise ValueError("forecast_profile_member_selected_row_count_mismatch")
        if tuple(sorted(set(self.period_ids))) != self.period_ids:
            raise ValueError("forecast_profile_member_periods_not_strictly_ordered")
        if any(
            re.fullmatch(r"sha256:[0-9a-f]{64}", value) is None for value in self.row_content_hashes
        ):
            raise ValueError("forecast_profile_member_selected_row_hash_invalid")
        if (
            self.profile_ref.kind != VALUE_DATA_PROFILE_KIND
            or self.profile_ref.media_type != "application/json"
            or self.profile_ref.manifest_profile_sha256 is None
            or self.source_projection_ref.kind != VALUE_OWNER_PROJECTION_KIND
            or self.source_projection_ref.media_type != "application/json"
            or self.source_projection_ref.manifest_profile_sha256 is None
            or self.observed_source_ref.manifest_profile_sha256 is None
            or self.observed_data_ref.manifest_profile_sha256 is None
        ):
            raise ValueError("forecast_profile_member_selected_ref_unbound")
        return self


__all__ = [
    "FORECAST_PROFILE_MEMBER_CONTRACT_VERSION",
    "FORECAST_PROFILE_MEMBER_KIND",
    "FORECAST_PROFILE_MEMBER_SCHEMA",
    "FORECAST_PROFILE_MEMBER_SCHEMA_VERSION",
    "VALUE_DATA_PROFILE_KIND",
    "VALUE_OWNER_PROJECTION_KIND",
    "ForecastProfileMemberV1",
    "forecast_profile_observed_series_sha256",
]
