"""Resolve the two observed populations before compiling a transport query."""

from __future__ import annotations

from decimal import Decimal
from typing import TYPE_CHECKING, Any, Literal

import numpy as np
from pydantic import BaseModel, ConfigDict, Field

from polisyos.core.canon import CanonSpec, content_hash, to_canonical_bytes
from polisyos.fabric import DataSchema, SchemaType
from polisyos.fabric.data_plane import row_schema_violations
from polisyos.foundry.methods.catalog.causal.schema_resolver import (
    DatasetSchema,
    SchemaColumn,
    SchemaResolutionReport,
    SchemaResolver,
    UnitConversionResolution,
    VariableBinding,
)

if TYPE_CHECKING:
    from polisyos.ir import EstimandAST

_WIRE = CanonSpec(forbid_floats=False)


class _ProjectionRefusal(ValueError):
    """Safe diagnostic that does not include observations."""


class TransportTable(BaseModel):
    """Owner-declared table with its original rows and explicit observation role."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)
    role: Literal["source", "experimental", "target"]
    dataset_ref: str
    data_schema: DataSchema
    time_role: str
    rows: tuple[dict[str, Any], ...]

    def describe(self) -> DatasetSchema:
        """Project only declared semantic IDs, avoiding local name fallbacks."""
        schema = self.data_schema
        grain = schema.grain_dims or schema.primary_key
        dimensions = {f.name: f.field_id for f in schema.fields}
        return DatasetSchema(
            role=self.role,
            dataset_ref=self.dataset_ref,
            columns=tuple(
                SchemaColumn(
                    name=f.name,
                    field_id=f.field_id,
                    unit_id=f.unit.unit_id if f.unit else None,
                    dtype=f.data_type.value,
                    time_role=self.time_role,
                )
                for f in schema.fields
            ),
            grain_field_ids=tuple(str(dimensions[k]) for k in grain)
            if all(dimensions.get(k) for k in grain)
            else (),
            time_granularity=schema.time_granularity.value if schema.time_granularity else None,
            geo_granularity=schema.geo_granularity.value if schema.geo_granularity else None,
        )


class TransportInputs(BaseModel):
    """A query plan and the two independent tables against which it must run."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)
    source: TransportTable
    target: TransportTable
    variable_bindings: tuple[VariableBinding, ...]


class TableProjection(BaseModel):
    """Non-authoritative, replayable description of one table projection."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)
    role: str
    dataset_ref: str
    schema_id: str
    schema_version: str
    schema_hash: str
    rows_sha256: str
    projected_sha256: str
    row_count: int
    time_role: str
    columns: dict[str, str]
    key_columns: tuple[str, ...]
    grain_columns: tuple[str, ...]
    time_column: str
    geography_column: str
    unit_conversions: dict[str, UnitConversionResolution] = Field(default_factory=dict)


class TransportInputReport(SchemaResolutionReport):
    """Record each role separately, without embedding observations in the audit."""

    source: TableProjection | None = None
    target: TableProjection | None = None
    bindings: tuple[VariableBinding, ...] = ()
    source_resolution: SchemaResolutionReport | None = None
    target_resolution: SchemaResolutionReport | None = None


def _validate_axes(schema: DataSchema, grain: tuple[str, ...]) -> None:
    fields = {f.name: f for f in schema.fields}
    clock, place = schema.time_dimension, schema.geo_dimension
    if (
        not clock
        or not place
        or clock == place
        or not {clock, place} <= set(grain)
        or fields[clock].data_type
        not in {SchemaType.DATE, SchemaType.DATETIME, SchemaType.TIMESTAMP_TZ}
        or fields[place].data_type not in {SchemaType.STRING, SchemaType.CATEGORY}
    ):
        raise _ProjectionRefusal("Missing or incompatible geographic or temporal grain")


def _axes(table: TransportTable) -> tuple[str | None, str | None]:
    schema = table.data_schema
    fields = {f.name: f.field_id for f in schema.fields}
    return fields[schema.time_dimension or ""], fields[schema.geo_dimension or ""]


def _project(
    table: TransportTable,
    mapping: dict[str, str],
    unit_conversions: dict[str, UnitConversionResolution],
) -> tuple[TableProjection, dict[str, np.ndarray]]:
    schema = table.data_schema
    if not table.rows or not mapping:
        raise _ProjectionRefusal("Empty table or variable assignment")
    if not schema.geo_dimension or not schema.time_dimension:
        raise _ProjectionRefusal("Geography and time dimensions are required")
    if not schema.primary_key:
        raise _ProjectionRefusal("An explicit observation key is required")
    _validate_axes(schema, schema.grain_dims or schema.primary_key)
    key_fields = schema.primary_key
    required = set(mapping.values()) | set(key_fields) | set(schema.grain_dims)
    required.update((schema.geo_dimension, schema.time_dimension))
    fields = {field.name: field for field in schema.fields}
    ordered: dict[bytes, dict[str, Any]] = {}
    grain_keys: set[bytes] = set()
    for raw in table.rows:
        row = dict(raw)
        missing = sorted(k for k in required if row.get(k) is None)
        if missing:
            raise _ProjectionRefusal(f"Missing observation for {missing}")
        if str(row[schema.geo_dimension]).strip().casefold() in {"", "unknown"}:
            raise _ProjectionRefusal("Unknown geography")
        errors = row_schema_violations(row, schema)
        relevant = {p: v for p, v in errors.items() if not p or p.split("/")[1] in required}
        if relevant:
            raise _ProjectionRefusal(f"Invalid observation {sorted(relevant.items())}")
        key = to_canonical_bytes([row[k] for k in key_fields], _WIRE)
        if key in ordered:
            raise _ProjectionRefusal("Duplicate observation key")
        grain = to_canonical_bytes([row[k] for k in (schema.grain_dims or key_fields)], _WIRE)
        if grain in grain_keys:
            raise _ProjectionRefusal("Duplicate observation at the declared grain")
        grain_keys.add(grain)
        ordered[key] = row
    rows = [ordered[k] for k in sorted(ordered)]
    values: dict[str, np.ndarray] = {}
    for variable, name in mapping.items():
        kind = fields[name].data_type
        if not (kind.value.startswith(("int", "uint", "float")) or kind == SchemaType.BOOLEAN):
            raise _ProjectionRefusal(f"Unsupported numeric representation for {variable}")
        column = np.asarray([r[name] for r in rows])
        if column.dtype.kind not in "biuf" or not np.isfinite(column).all():
            raise _ProjectionRefusal(f"Invalid numeric observation for {variable}")
        if any(float(value.item()) != row[name] for value, row in zip(column, rows, strict=True)):
            raise _ProjectionRefusal(f"Loss of numeric precision for {variable}")
        conversion = unit_conversions.get(variable)
        if conversion is not None:
            try:
                multiplier = float(Decimal(conversion.multiplier))
            except (ValueError, OverflowError) as exc:
                raise _ProjectionRefusal(f"Invalid fixed unit conversion for {variable}") from exc
            column = column.astype(np.float64) * multiplier
            if not np.isfinite(column).all():
                raise _ProjectionRefusal(f"Non-finite converted observation for {variable}")
        values[variable] = column
    projected_rows = [
        {
            "key": [row[k] for k in key_fields],
            "grain": [row[k] for k in schema.grain_dims],
            "time": row[schema.time_dimension],
            "geography": row[schema.geo_dimension],
            "values": {variable: values[variable][index].item() for variable in mapping},
        }
        for index, row in enumerate(rows)
    ]
    witness = TableProjection(
        role=table.role,
        dataset_ref=table.dataset_ref,
        schema_id=schema.schema_id,
        schema_version=str(schema.version),
        schema_hash=schema.content_hash,
        rows_sha256=content_hash(to_canonical_bytes(rows, _WIRE), prefix=True),
        projected_sha256=content_hash(
            to_canonical_bytes(projected_rows, _WIRE),
            prefix=True,
        ),
        row_count=len(rows),
        time_role=table.time_role,
        columns=mapping,
        key_columns=key_fields,
        grain_columns=schema.grain_dims or key_fields,
        time_column=schema.time_dimension,
        geography_column=schema.geo_dimension,
        unit_conversions=unit_conversions,
    )
    return witness, values


def _project_side(
    table: TransportTable, resolution: SchemaResolutionReport
) -> tuple[SchemaResolutionReport, TableProjection | None, dict[str, np.ndarray]]:
    if not resolution.is_feasible:
        return resolution, None, {}
    try:
        projection, values = _project(
            table, resolution.resolved_variables, resolution.unit_conversions
        )
        return resolution, projection, values
    except _ProjectionRefusal as exc:
        reason = str(exc)
    except (ValueError, TypeError, OverflowError):
        reason = "Invalid observation encoding"
    return (
        resolution.model_copy(
            update={"is_feasible": False, "type_mismatches": [*resolution.type_mismatches, reason]}
        ),
        None,
        {},
    )


def prepare_transport_inputs(
    ast: EstimandAST,
    inputs: TransportInputs,
    treatment: str | None,
    outcome: str | None,
) -> tuple[TransportInputReport, dict[str, Any] | None]:
    """Bind the actual required rows before any diagnostic or estimator sees arrays."""
    try:
        if not isinstance(inputs, TransportInputs):
            raise _ProjectionRefusal("Transport requires owner-declared tables")
        inputs = TransportInputs.model_validate(inputs.model_dump(mode="python", round_trip=True))
        result = SchemaResolver().resolve_transport(
            ast,
            inputs.source.describe(),
            inputs.target.describe(),
            variable_bindings=inputs.variable_bindings,
        )
        left, source, observations = _project_side(inputs.source, result.source)
        right, target, population = _project_side(inputs.target, result.target)
        errors = [*left.type_mismatches, *right.type_mismatches]
        if source is not None and target is not None:
            if _axes(inputs.source) != _axes(inputs.target):
                errors.append("Geography and time must preserve their semantic IDs")
            if (
                treatment not in observations
                or outcome not in observations
                or set(population) != observations.keys() - {treatment, outcome}
            ):
                errors.append(
                    "Transport requires single treatment and outcome and shared covariates"
                )
        report = TransportInputReport(
            is_feasible=left.is_feasible and right.is_feasible and not errors,
            source=source,
            target=target,
            source_resolution=left,
            target_resolution=right,
            bindings=inputs.variable_bindings,
            missing_variables=[*left.missing_variables, *right.missing_variables],
            type_mismatches=errors,
            support_warnings=[*left.support_warnings, *right.support_warnings],
        )
        if not report.is_feasible or treatment is None or outcome is None:
            return report, None
        names = sorted(population)
        x_source = np.column_stack([observations[k] for k in names])
        x_target = np.column_stack([population[k] for k in names])
        state = {
            "treatment": observations[treatment],
            "outcome": observations[outcome],
            "covariates": x_source,
            "X_source": x_source,
            "X_target": x_target,
            "target_covariates": x_target,
        }
        return report, state
    except _ProjectionRefusal as exc:
        return TransportInputReport(is_feasible=False, type_mismatches=[str(exc)]), None
    except (ValueError, TypeError, OverflowError):
        return TransportInputReport(
            is_feasible=False, type_mismatches=["Invalid transport declaration or row encoding"]
        ), None
