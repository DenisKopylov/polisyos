"""
Connector-level schema contracts.

ConnectorSchemaContract binds a connector + dataset pattern to a concrete
DataSchema and quality guarantees, enabling fetch-time enforcement and
schema-aware cache invalidation.
"""

from __future__ import annotations

import fnmatch
from datetime import UTC, datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from polisyos.core.canon import content_hash as compute_content_hash
from polisyos.fabric.numerics.finite import ensure_non_negative_finite, ensure_unit_interval
from polisyos.ir.model_layer.canon import CanonSpec, to_canonical_bytes

from .governance import SchemaApprovalMetadata
from .schema import DataSchema, SchemaType, SchemaVersion

CONTRACT_ID_PATTERN = (
    r"^[a-z][a-z0-9]*(?:_[a-z0-9]+)*"
    r"(?:\.[a-z][a-z0-9]*(?:_[a-z0-9]+)*)*$"
)


class FieldMapping(BaseModel):
    """Mapping from source payload path to internal schema field."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    source_path: str = Field(
        ...,
        min_length=1,
        max_length=512,
        description="JSON-path or dotted path in source payload",
    )
    target_field: str = Field(
        ...,
        pattern=r"^[a-z][a-z0-9_]*$",
        description="Target DataSchema field name",
    )
    transform: str | None = Field(
        default=None,
        max_length=128,
        pattern=r"^[a-z][a-z0-9_]*(?:\.[a-z][a-z0-9_]*)*$",
        description="Optional transform identifier (e.g. int, float, iso3166_alpha3)",
    )


class MeasurementObservationRoleMap(BaseModel):
    """Declare how one selected connector row represents a bounded observation.

    The map names fields in the normalized connector schema. It carries no
    source permission or scientific authority; consumers must still bind the
    selected metric, scope, and current capture.
    """

    model_config = ConfigDict(frozen=True, extra="forbid", strict=True)

    value_field: str = Field(pattern=r"^[a-z][a-z0-9_]*$")
    metric_field: str = Field(pattern=r"^[a-z][a-z0-9_]*$")
    metric_value_source: Literal["catalog_metric_id", "request_dataset_id"]
    geography_code_system: Literal["iso3166_alpha2", "iso3166_alpha3"]
    population_field: str | None = Field(default=None, pattern=r"^[a-z][a-z0-9_]*$")
    unit_field: str | None = Field(default=None, pattern=r"^[a-z][a-z0-9_]*$")
    time_role: Literal["observation_time", "valid_time"]
    period_basis: Literal["calendar_year"]


class ConnectorSchemaContract(BaseModel):
    """
    Immutable contract between connector dataset output and internal schema.

    dataset_id supports shell-style wildcards, e.g. "NY.*" or "*".
    """

    model_config = ConfigDict(
        frozen=True,
        extra="forbid",
        populate_by_name=True,
        serialize_by_alias=True,
    )

    contract_id: str = Field(
        ...,
        pattern=CONTRACT_ID_PATTERN,
        description="Globally unique contract ID",
    )
    connector_id: str = Field(..., min_length=1, max_length=256)
    dataset_id: str = Field(
        ...,
        min_length=1,
        max_length=256,
        description="Dataset ID or wildcard pattern matched against FetchRequest.dataset_id",
    )

    connector_schema: DataSchema = Field(alias="schema")
    field_mappings: tuple[FieldMapping, ...] = Field(default=())
    measurement_observation_roles: MeasurementObservationRoleMap | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
        description=(
            "Optional declared row roles for candidate measurement matching; omitted legacy "
            "contracts retain their prior serialization and digest."
        ),
    )

    min_completeness: float | None = Field(default=None, ge=0.0, le=1.0)
    field_completeness: dict[str, float] = Field(
        default_factory=dict,
        description="Per-column completeness thresholds in [0, 1]",
    )
    completeness_scope: Literal["full_dataset", "latest_window"] = "full_dataset"
    completeness_window_rows: int | None = Field(default=None, ge=1)

    max_staleness_hours: float | None = Field(default=None, ge=0.0)
    expected_row_count_range: tuple[int | None, int | None] = Field(default=(None, None))

    description: str = Field(default="", max_length=2048)
    created_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
    created_by: str = Field(default="", max_length=256)
    approval: SchemaApprovalMetadata = Field(default_factory=SchemaApprovalMetadata)

    @field_validator("min_completeness", mode="before")
    @classmethod
    def _validate_min_completeness(cls, value: object) -> float | None:
        if value is None:
            return None
        return ensure_unit_interval(value, what="min_completeness")

    @field_validator("field_completeness", mode="before")
    @classmethod
    def _validate_field_completeness(cls, value: object) -> dict[str, float]:
        if value is None:
            return {}
        if not isinstance(value, dict):
            raise TypeError("field_completeness must be a mapping")
        return {
            field_name: ensure_unit_interval(
                threshold,
                what=f"field_completeness[{field_name}]",
            )
            for field_name, threshold in value.items()
        }

    @field_validator("max_staleness_hours", mode="before")
    @classmethod
    def _validate_max_staleness_hours(cls, value: object) -> float | None:
        if value is None:
            return None
        return ensure_non_negative_finite(value, what="max_staleness_hours")

    @field_validator("expected_row_count_range", mode="before")
    @classmethod
    def _coerce_expected_row_count_range(cls, value: object) -> tuple[int | None, int | None]:
        if value is None:
            return (None, None)
        if not isinstance(value, (list, tuple)) or len(value) != 2:
            raise ValueError("expected_row_count_range must contain exactly two values")
        min_rows, max_rows = value
        return (
            None if min_rows is None else int(min_rows),
            None if max_rows is None else int(max_rows),
        )

    @model_validator(mode="after")
    def _validate_consistency(self) -> ConnectorSchemaContract:
        min_rows, max_rows = self.expected_row_count_range
        if min_rows is not None and min_rows < 0:
            raise ValueError("expected_row_count_range min must be >= 0")
        if max_rows is not None and max_rows < 0:
            raise ValueError("expected_row_count_range max must be >= 0")
        if min_rows is not None and max_rows is not None and min_rows > max_rows:
            raise ValueError("expected_row_count_range min must be <= max")

        if self.completeness_window_rows is not None and self.completeness_scope != "latest_window":
            raise ValueError(
                "completeness_window_rows is only allowed when completeness_scope=latest_window"
            )

        schema_fields = set(self.connector_schema.field_names())
        for mapping in self.field_mappings:
            if mapping.target_field not in schema_fields:
                raise ValueError(
                    f"field_mappings target_field '{mapping.target_field}' is not in schema"
                )
        for field_name, _threshold in self.field_completeness.items():
            if field_name not in schema_fields:
                raise ValueError(
                    f"field_completeness references unknown schema field '{field_name}'"
                )

        roles = self.measurement_observation_roles
        if roles is not None:
            declared_role_fields = (
                roles.value_field,
                roles.metric_field,
                self.connector_schema.geo_dimension,
                self.connector_schema.time_dimension,
                roles.population_field,
                roles.unit_field,
            )
            concrete_role_fields = [field for field in declared_role_fields if field is not None]
            if len(set(concrete_role_fields)) != len(concrete_role_fields):
                raise ValueError("measurement_role_fields_must_be_distinct")
            value_field = self.connector_schema.get_field(roles.value_field)
            metric_field = self.connector_schema.get_field(roles.metric_field)
            geography_field_name = self.connector_schema.geo_dimension
            time_field_name = self.connector_schema.time_dimension
            geography_field = (
                self.connector_schema.get_field(geography_field_name)
                if geography_field_name is not None
                else None
            )
            time_field = (
                self.connector_schema.get_field(time_field_name)
                if time_field_name is not None
                else None
            )
            population_field = (
                self.connector_schema.get_field(roles.population_field)
                if roles.population_field is not None
                else None
            )
            unit_field = (
                self.connector_schema.get_field(roles.unit_field)
                if roles.unit_field is not None
                else None
            )
            if (
                value_field is None
                or value_field.data_type in {SchemaType.BOOLEAN}
                or not value_field.data_type.is_numeric()
            ):
                raise ValueError("measurement_role_value_field_must_be_numeric")
            if metric_field is None or metric_field.data_type is not SchemaType.STRING:
                raise ValueError("measurement_role_metric_field_must_be_string")
            if (
                geography_field_name is None
                or geography_field_name not in schema_fields
                or geography_field is None
                or geography_field.data_type is not SchemaType.STRING
                or (
                    self.connector_schema.geo_granularity is not None
                    and self.connector_schema.geo_granularity.value != "country"
                )
            ):
                raise ValueError("measurement_role_country_dimension_not_established")
            if (
                time_field_name is None
                or time_field_name not in schema_fields
                or time_field is None
                or time_field.data_type
                not in {
                    SchemaType.STRING,
                    SchemaType.INT16,
                    SchemaType.INT32,
                    SchemaType.INT64,
                }
                or self.connector_schema.time_granularity is None
                or self.connector_schema.time_granularity.value != "annual"
            ):
                raise ValueError("measurement_role_annual_time_dimension_not_established")
            if roles.population_field is not None and (
                population_field is None or population_field.data_type is not SchemaType.STRING
            ):
                raise ValueError("measurement_role_population_field_must_be_string")
            if roles.unit_field is not None and (
                unit_field is None or unit_field.data_type is not SchemaType.STRING
            ):
                raise ValueError("measurement_role_unit_field_must_be_string")
            if roles.unit_field is None and value_field.unit is None:
                raise ValueError("measurement_role_unit_not_established")

        return self

    # Preserve the existing instance accessor over BaseModel.schema's classmethod.
    # N5 permits a narrow override residual after the compatibility check.
    @property
    def schema(self) -> DataSchema:  # type: ignore[override]
        """Backwards-compatible accessor for callers using ``contract.schema``."""
        return self.connector_schema

    @property
    def schema_version(self) -> SchemaVersion:
        return self.connector_schema.version

    @property
    def content_hash(self) -> str:
        """
        Semantic hash for cache invalidation and artifact identity.

        Volatile metadata (created_at, created_by, description) is intentionally
        excluded so the hash changes only for behavioral contract changes.
        """
        payload = {
            "contract_id": self.contract_id,
            "connector_id": self.connector_id,
            "dataset_id": self.dataset_id,
            "schema_content_hash": self.connector_schema.content_hash,
            "field_mappings": [
                mapping.model_dump(mode="python") for mapping in self.field_mappings
            ],
            "min_completeness": self.min_completeness,
            "field_completeness": {
                key: self.field_completeness[key] for key in sorted(self.field_completeness)
            },
            "completeness_scope": self.completeness_scope,
            "completeness_window_rows": self.completeness_window_rows,
            "max_staleness_hours": self.max_staleness_hours,
            "expected_row_count_range": list(self.expected_row_count_range),
        }
        if self.measurement_observation_roles is not None:
            payload["measurement_observation_roles"] = (
                self.measurement_observation_roles.model_dump(mode="python")
            )
        digest = compute_content_hash(
            to_canonical_bytes(payload, spec=CanonSpec(forbid_floats=False))
        )
        return f"sha256:{digest}"

    def matches_dataset(self, dataset_id: str) -> bool:
        """Return True when this contract applies to dataset_id."""
        return fnmatch.fnmatch(dataset_id, self.dataset_id)
