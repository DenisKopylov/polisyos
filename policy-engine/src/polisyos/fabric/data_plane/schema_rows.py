"""Recursive row membership checks against the declared connector schema.

No DataFrame dtype inference or coercion participates in admission, so a
neighbouring row or a different sanitization batch cannot change membership.
"""

from __future__ import annotations

import hashlib
import json
import math
import operator
import re
from collections.abc import Mapping, Sequence
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from numbers import Integral, Rational, Real
from typing import TYPE_CHECKING, Literal

from pydantic import ConfigDict, model_validator

from polisyos.fabric.connectors.contracts import (
    SchemaType,
    SourceMetricUnitDeclarationRef,
    load_source_metric_unit_declaration,
)
from polisyos.fabric.connectors.contracts.schema import normalize_unit_id
from polisyos.fabric.connectors.types.fixed_units import (
    FixedUnitFactorError,
    resolve_fixed_unit_factor,
)
from polisyos.ir.kernel import KernelModel
from polisyos.ir.model_layer import TimeFrequency
from polisyos.ir.observation import (
    EntityScope,
    IdentificationMode,
    ObservationBatchSummary,
    ObservationFamily,
    ObservationPanel,
    ObservationRecord,
    ObservationRowIssue,
    ObservationSourceArtifactRef,
    SourceConfidenceTier,
    SourceObservationProvenance,
)

if TYPE_CHECKING:
    from polisyos.core import artifacts
    from polisyos.fabric.connectors.contracts import DataSchema, FieldSpec

__all__ = [
    "SourceObservationBatch",
    "field_value_violation",
    "non_finite_paths",
    "normalize_source_observation_rows",
    "row_schema_violations",
]


class SourceObservationBatch(KernelModel):
    """Materialized candidate observations plus the counters for their input rows."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    summary: ObservationBatchSummary
    panel: ObservationPanel | None = None

    @model_validator(mode="after")
    def _panel_matches_summary(self) -> SourceObservationBatch:
        if (self.panel is None) != (self.summary.accepted_count == 0):
            raise ValueError("source_observation_batch_panel_presence_mismatch")
        if self.panel is not None and self.panel.source_batch_summary != self.summary:
            raise ValueError("source_observation_batch_panel_summary_mismatch")
        return self


def _type_member(value: object, kind: SchemaType) -> bool:
    """Return whether a value belongs to one declared scalar or container type."""
    name = kind.value
    if name.startswith(("int", "uint")):
        if isinstance(value, bool) or not isinstance(value, Integral):
            return False
        bits = int(name.removeprefix("uint").removeprefix("int"))
        low = 0 if name.startswith("uint") else -(1 << (bits - 1))
        high = (1 << bits) - 1 if name.startswith("uint") else (1 << (bits - 1)) - 1
        integer_value = operator.index(value)
        return low <= integer_value <= high
    if name.startswith("float"):
        return not isinstance(value, bool) and isinstance(value, Real)
    if kind == SchemaType.DECIMAL:
        return isinstance(value, Decimal)
    if kind == SchemaType.BOOLEAN:
        return type(value) is bool
    if kind in (SchemaType.STRING, SchemaType.CATEGORY):
        return isinstance(value, str)
    if kind == SchemaType.ARRAY:
        return isinstance(value, list | tuple)
    if kind == SchemaType.JSON:
        return _json_member(value)
    if kind == SchemaType.BINARY:
        return isinstance(value, bytes)
    try:
        if kind == SchemaType.DATE:
            return (isinstance(value, date) and not isinstance(value, datetime)) or (
                isinstance(value, str) and date.fromisoformat(value) is not None
            )
        if kind in (SchemaType.DATETIME, SchemaType.TIMESTAMP_TZ):
            if isinstance(value, datetime):
                parsed = value
            elif isinstance(value, str):
                parsed = datetime.fromisoformat(value)
            else:
                return False
            return kind == SchemaType.DATETIME or parsed.utcoffset() is not None
        if kind == SchemaType.TIME:
            return isinstance(value, time) or (
                isinstance(value, str) and time.fromisoformat(value) is not None
            )
        if kind == SchemaType.DURATION:
            return isinstance(value, timedelta)
    except (TypeError, ValueError, OverflowError):
        return False
    return False


def _json_member(value: object, active: set[int] | None = None) -> bool:
    """Return whether a value belongs to the recursive Core JSON profile."""
    if value is None or isinstance(value, str | bool | int):
        return True
    if isinstance(value, Decimal):
        return value.is_finite()
    if isinstance(value, float):
        return math.isfinite(value)
    if not isinstance(value, list | dict):
        return False
    active = active if active is not None else set()
    identity = id(value)
    if identity in active:
        return False
    active.add(identity)
    try:
        if isinstance(value, list):
            return all(_json_member(item, active) for item in value)
        return all(
            isinstance(key, str) and _json_member(item, active) for key, item in value.items()
        )
    finally:
        active.remove(identity)


def _pointer(path: str, segment: object) -> str:
    """Append an RFC 6901-escaped segment to an unambiguous JSON Pointer."""
    value = str(segment).replace("~", "~0").replace("/", "~1")
    return f"{path}/{value}"


def _finite_real(value: Real) -> bool:
    try:
        return math.isfinite(value)
    except OverflowError:
        # Large integers and rational values are finite even when float conversion overflows.
        return isinstance(value, Rational)


def _decimal_representation_violation(value: Decimal, field: FieldSpec) -> str | None:
    """Return a precision or scale refusal without converting Decimal to float."""
    if field.precision is None or field.scale is None or value.is_zero():
        return None
    parts = value.as_tuple()
    digits = list(parts.digits)
    exponent = parts.exponent
    while len(digits) > 1 and digits[-1] == 0:
        digits.pop()
        exponent += 1
    effective_scale = max(-exponent, 0)
    if effective_scale > field.scale:
        return "schema_decimal_scale_violation"
    integer_digits = max(len(digits) + exponent, 0)
    if integer_digits > field.precision - field.scale:
        return "schema_decimal_precision_violation"
    return None


def non_finite_paths(value: object) -> list[str]:
    """Find every non-finite float or Decimal at any nested mapping/array depth.

    Returned paths are JSON Pointers. A root numeric value uses the empty pointer.
    """
    paths: list[str] = []
    active: set[int] = set()

    def visit(item: object, path: str) -> None:
        if isinstance(item, bool) or item is None:
            return
        if isinstance(item, Decimal):
            if not item.is_finite():
                paths.append(path)
            return
        if isinstance(item, Real):
            if not _finite_real(item):
                paths.append(path)
            return
        if isinstance(item, Mapping):
            identity = id(item)
            if identity in active:
                return
            active.add(identity)
            try:
                for key in sorted(item, key=lambda entry: (type(entry).__name__, str(entry))):
                    child_path = _pointer(path, key) if isinstance(key, str) else path
                    visit(item[key], child_path)
            finally:
                active.remove(identity)
            return
        if isinstance(item, list | tuple):
            identity = id(item)
            if identity in active:
                return
            active.add(identity)
            try:
                for index, child in enumerate(item):
                    visit(child, _pointer(path, index))
            finally:
                active.remove(identity)

    visit(value, "")
    return paths


def _add(violations: dict[str, str], path: str, code: str) -> None:
    violations.setdefault(path, code)


def _collect_json_violations(
    value: object,
    path: str,
    violations: dict[str, str],
    active: set[int],
) -> None:
    """Validate generic JSON values without assigning undeclared nested constraints."""
    if value is None or isinstance(value, str | bool | int):
        return
    if isinstance(value, Decimal):
        if not value.is_finite():
            _add(violations, path, "schema_non_finite")
        return
    if isinstance(value, float):
        if not math.isfinite(value):
            _add(violations, path, "schema_non_finite")
        return
    if isinstance(value, dict | list):
        identity = id(value)
        if identity in active:
            _add(violations, path, "schema_type_mismatch")
            return
        active.add(identity)
        try:
            if isinstance(value, list):
                for index, item in enumerate(value):
                    _collect_json_violations(item, _pointer(path, index), violations, active)
            else:
                for key in sorted(value, key=lambda entry: (type(entry).__name__, str(entry))):
                    if not isinstance(key, str):
                        _add(violations, path, "schema_type_mismatch")
                        _collect_json_violations(value[key], path, violations, active)
                    else:
                        _collect_json_violations(
                            value[key], _pointer(path, key), violations, active
                        )
        finally:
            active.remove(identity)
        return
    _add(violations, path, "schema_type_mismatch")


def _collect_untyped_nested_non_finite(
    value: object,
    path: str,
    violations: dict[str, str],
) -> None:
    """Check an ARRAY-of-ARRAY whose inner item type was not further declared."""
    for nested_path in non_finite_paths(value):
        _add(violations, path + nested_path, "schema_non_finite")


def _element_type_violations(
    value: object,
    kind: SchemaType,
    path: str,
    violations: dict[str, str],
    active: set[int],
) -> None:
    if kind == SchemaType.JSON:
        _collect_json_violations(value, path, violations, active)
        return
    if not _type_member(value, kind):
        _add(violations, path, "schema_element_type_mismatch")
        return
    if kind == SchemaType.ARRAY:
        _collect_untyped_nested_non_finite(value, path, violations)
        return
    if (isinstance(value, Decimal) and not value.is_finite()) or (
        isinstance(value, Real) and not isinstance(value, bool) and not _finite_real(value)
    ):
        _add(violations, path, "schema_non_finite")


def _field_value_violations(
    value: object,
    field: FieldSpec,
    path: str,
    violations: dict[str, str],
    active: set[int],
    *,
    allow_null_override: bool = False,
) -> None:
    if value is None:
        if not field.nullable and not allow_null_override:
            _add(violations, path, "schema_null_not_allowed")
        return

    if field.data_type == SchemaType.ARRAY:
        if not isinstance(value, list | tuple):
            _add(violations, path, "schema_type_mismatch")
            return
        identity = id(value)
        if identity in active:
            _add(violations, path, "schema_type_mismatch")
            return
        active.add(identity)
        try:
            length = len(value)
            if field.max_length is not None and length > field.max_length:
                _add(violations, path, "schema_length_violation")
            for index, item in enumerate(value):
                item_path = _pointer(path, index)
                if field.element_spec is not None:
                    _field_value_violations(item, field.element_spec, item_path, violations, active)
                elif field.element_type is not None:
                    _element_type_violations(
                        item, field.element_type, item_path, violations, active
                    )
        finally:
            active.remove(identity)
        return

    if field.data_type == SchemaType.JSON:
        if field.object_fields is None:
            if (
                field.max_properties is not None
                and isinstance(value, dict)
                and len(value) > field.max_properties
            ):
                _add(violations, path, "schema_length_violation")
            if (
                field.max_length is not None
                and isinstance(value, str | bytes | list | tuple)
                and len(value) > field.max_length
            ):
                _add(violations, path, "schema_length_violation")
            _collect_json_violations(value, path, violations, active)
            return
        if not isinstance(value, dict):
            _add(violations, path, "schema_type_mismatch")
            return
        identity = id(value)
        if identity in active:
            _add(violations, path, "schema_type_mismatch")
            return
        active.add(identity)
        try:
            if field.max_properties is not None and len(value) > field.max_properties:
                _add(violations, path, "schema_length_violation")
            declared = {child.name: child for child in field.object_fields}
            for child in field.object_fields:
                child_path = _pointer(path, child.name)
                if child.name not in value:
                    if child.presence == "required":
                        _add(violations, child_path, "schema_missing_required")
                    continue
                _field_value_violations(value[child.name], child, child_path, violations, active)
            for key in sorted(value, key=lambda entry: (type(entry).__name__, str(entry))):
                if key in declared:
                    continue
                if not isinstance(key, str):
                    _add(violations, path, "schema_type_mismatch")
                    _collect_json_violations(value[key], path, violations, active)
                    continue
                _collect_json_violations(value[key], _pointer(path, key), violations, active)
        finally:
            active.remove(identity)
        return

    if not _type_member(value, field.data_type):
        _add(violations, path, "schema_type_mismatch")
        return

    if (
        field.data_type == SchemaType.CATEGORY
        and field.allowed_values is not None
        and value not in field.allowed_values
    ):
        _add(violations, path, "schema_allowed_values_violation")

    finite = True
    numeric_value: Decimal | Real | None = None
    if isinstance(value, Decimal):
        numeric_value = value
        finite = value.is_finite()
    elif isinstance(value, Real) and not isinstance(value, bool):
        numeric_value = value
        finite = _finite_real(value)
    if numeric_value is not None and not finite:
        _add(violations, path, "schema_non_finite")
    elif (
        isinstance(value, Decimal)
        and (decimal_violation := _decimal_representation_violation(value, field)) is not None
    ):
        _add(violations, path, decimal_violation)
    elif numeric_value is not None and field.bounds:
        low, high = field.bounds
        if isinstance(numeric_value, Decimal):
            low = Decimal(str(low)) if low is not None else None
            high = Decimal(str(high)) if high is not None else None
        try:
            if (low is not None and bool(operator.lt(numeric_value, low))) or (
                high is not None and bool(operator.gt(numeric_value, high))
            ):
                _add(violations, path, "schema_bounds_violation")
        except (ArithmeticError, TypeError, ValueError):
            _add(violations, path, "schema_type_mismatch")

    if numeric_value is not None and finite and field.semantic_type is not None:
        semantic_min, semantic_max = field.semantic_type.get_validation_bounds()
        if isinstance(numeric_value, Decimal):
            semantic_min = Decimal(str(semantic_min)) if semantic_min is not None else None
            semantic_max = Decimal(str(semantic_max)) if semantic_max is not None else None
        try:
            if (semantic_min is not None and bool(operator.lt(numeric_value, semantic_min))) or (
                semantic_max is not None and bool(operator.gt(numeric_value, semantic_max))
            ):
                _add(violations, path, "schema_semantic_bounds_violation")
        except (ArithmeticError, TypeError, ValueError):
            _add(violations, path, "schema_type_mismatch")

    if field.pattern and isinstance(value, str) and re.fullmatch(field.pattern, value) is None:
        _add(violations, path, "schema_pattern_violation")
    if (
        field.max_length is not None
        and isinstance(value, str | bytes | list | tuple)
        and len(value) > field.max_length
    ):
        _add(violations, path, "schema_length_violation")


def field_value_violation(value: object, field: FieldSpec) -> str | None:
    """Return the first value/type violation for one present, non-null field.

    Presence and nullability belong to the schema-level row validator. The public
    scalar helper retains its historical `schema_type_mismatch` result for None.
    """
    if value is None:
        return "schema_type_mismatch"
    violations: dict[str, str] = {}
    _field_value_violations(value, field, "", violations, set())
    return next(iter(violations.values()), None)


def row_schema_violations(row: Mapping[str, object], schema: DataSchema | None) -> dict[str, str]:
    """Return schema violations keyed by exact RFC 6901 paths within one row.

    Without a schema only object shape and numeric finiteness are established.
    Unknown top-level columns remain owner-defined, but nested non-finite numeric
    values are always rejected. Declared JSON object properties constrain only the
    named properties; undeclared extras remain JSON values and receive structural
    and finite-number checks without invented field constraints.
    """
    if not isinstance(row, Mapping):
        return {"": "schema_type_mismatch"}
    violations = dict.fromkeys(non_finite_paths(row), "schema_non_finite")
    if schema is None:
        return violations
    for key in row:
        if not isinstance(key, str):
            _add(violations, "", "schema_type_mismatch")
    active: set[int] = set()
    for field in schema.fields:
        path = _pointer("", field.name)
        if field.name not in row:
            if field.presence == "required":
                _add(violations, path, "schema_missing_required")
            continue
        _field_value_violations(
            row[field.name],
            field,
            path,
            violations,
            active,
            allow_null_override=field.name in schema.allowed_null_fields,
        )
    return violations


def normalize_source_observation_rows(
    rows: Sequence[object],
    *,
    source_unit_reader: artifacts.CoreJSONArtifactProfileReader,
    source_unit_ref: SourceMetricUnitDeclarationRef,
    source_version: str,
    family: ObservationFamily,
    selected_period_start: date,
    selected_period_end: date,
    canonical_unit: str,
    denominator_ref: str | None = None,
    received_count: int | None = None,
    max_read_rows: int | None = None,
    start_row_index: int = 0,
) -> SourceObservationBatch:
    """Materialize only explicitly mapped annual source rows as candidate observations.

    The selected source-unit artifact and connector schema declare the value,
    metric, geography, population, unit, and annual-time roles. This function
    filters the selected period before deriving row identity, validates every
    inspected row against the same schema validator, and retains row keys and
    exact unit-declaration provenance. A source unit remains candidate evidence;
    the resulting records therefore carry exploratory confidence and a partial
    batch status until a separate source-data/semantic owner establishes more.

    Args:
        rows: Ordered normalized connector rows available to this read.
        source_unit_reader: Reader used to reopen the selected unit declaration.
        source_unit_ref: Exact selected profile for that declaration.
        source_version: Owner-supplied data version for the returned rows.
        family: Explicit observation family assigned by the caller.
        selected_period_start: First day of the selected calendar-year range.
        selected_period_end: Last day of the selected calendar-year range.
        canonical_unit: Explicit output unit passed to the pinned unit converter.
        denominator_ref: Explicit denominator identity, when the caller has one.
        received_count: Full upstream row count when ``rows`` is a bounded view.
        max_read_rows: Optional explicit prefix limit; omitted means inspect all rows.
        start_row_index: Position of ``rows[0]`` within the full upstream row set.

    Returns:
        SourceObservationBatch: Accepted records and a complete count of received,
            read, accepted, skipped, and unread rows. No record is created when
            the selected role map or unit transform cannot be resolved.
    """
    total_received = len(rows) if received_count is None else received_count
    if type(total_received) is not int or total_received < len(rows):
        raise ValueError("source_observation_received_count_invalid")
    if type(start_row_index) is not int or start_row_index < 0:
        raise ValueError("source_observation_row_offset_invalid")
    if start_row_index + len(rows) > total_received:
        raise ValueError("source_observation_row_offset_exceeds_received")
    if max_read_rows is not None and (type(max_read_rows) is not int or max_read_rows < 0):
        raise ValueError("source_observation_read_limit_invalid")
    if (
        selected_period_start > selected_period_end
        or selected_period_start.month != 1
        or selected_period_start.day != 1
        or selected_period_end.month != 12
        or selected_period_end.day != 31
    ):
        raise ValueError("source_observation_selected_calendar_year_period_invalid")
    if not source_version or source_version != source_version.strip():
        raise ValueError("source_observation_source_version_invalid")
    if denominator_ref is not None and (
        not denominator_ref or denominator_ref != denominator_ref.strip()
    ):
        raise ValueError("source_observation_denominator_ref_invalid")

    read_rows = rows if max_read_rows is None else rows[:max_read_rows]
    read_count = len(read_rows)
    global_limitations = {
        "source_metric_semantics_not_established",
        "source_acquisition_permission_not_established",
        "source_currentness_not_established",
        "source_payload_content_binding_not_established",
    }
    row_issues: list[ObservationRowIssue] = []

    def failed_batch(code: str, *, field_path: str | None = None) -> SourceObservationBatch:
        summary = ObservationBatchSummary(
            status="partial",
            received_count=total_received,
            read_count=read_count,
            accepted_count=0,
            skipped_count=read_count,
            issues=(ObservationRowIssue(code=code, field_path=field_path),),
            limitation_codes=tuple(sorted(global_limitations | {code})),
        )
        return SourceObservationBatch(summary=summary)

    try:
        selected_ref = SourceMetricUnitDeclarationRef.model_validate(
            source_unit_ref.model_dump(mode="json")
        )
        declaration = load_source_metric_unit_declaration(source_unit_reader, selected_ref)
    except (FileNotFoundError, OSError, TypeError, ValueError):
        return failed_batch("source_unit_declaration_unavailable")

    contract = declaration.connector_contract
    schema = contract.schema
    roles = contract.measurement_observation_roles
    time_field_name = schema.time_dimension
    geography_field_name = schema.geo_dimension
    if (
        roles is None
        or time_field_name is None
        or geography_field_name is None
        or schema.time_granularity is None
        or schema.time_granularity.value != "annual"
        or roles.time_role != "observation_time"
        or roles.period_basis != "calendar_year"
        or roles.value_field != declaration.normalized_field
        or roles.metric_field != declaration.metric_selector_field
        or roles.unit_field != declaration.reported_unit_field
        or not schema.primary_key
    ):
        return failed_batch("source_observation_roles_not_established")

    required_fields = (
        roles.value_field,
        roles.metric_field,
        time_field_name,
        geography_field_name,
        *schema.primary_key,
        *((roles.population_field,) if roles.population_field else ()),
        *((roles.unit_field,) if roles.unit_field else ()),
    )
    if any(schema.get_field(name) is None for name in required_fields):
        return failed_batch("source_observation_role_field_unresolved")

    canonical_unit_id = normalize_unit_id(canonical_unit)
    try:
        factor = resolve_fixed_unit_factor(declaration.declared_unit.unit_id, canonical_unit_id)
    except (FixedUnitFactorError, TypeError, ValueError):
        return failed_batch("source_unit_transform_unresolved", field_path="/unit")

    canonical_metric_id = (
        declaration.catalog_metric_id
        if roles.metric_value_source == "catalog_metric_id"
        else declaration.request_dataset_id
    )
    source_profile_id = declaration.source_contract.source.profile_id
    source_unit_artifact_ref = ObservationSourceArtifactRef.model_validate(
        selected_ref.model_dump(mode="json")
    )
    accepted: list[ObservationRecord] = []
    seen_source_row_ids: set[str] = set()

    for local_index, candidate in enumerate(read_rows):
        row_index = start_row_index + local_index
        if not isinstance(candidate, Mapping):
            row_issues.append(
                ObservationRowIssue(
                    row_index=row_index,
                    code="schema_type_mismatch",
                    field_path="/",
                )
            )
            continue

        violations = row_schema_violations(candidate, schema)
        if violations:
            row_issues.extend(
                ObservationRowIssue(
                    row_index=row_index,
                    code=code,
                    field_path=path or None,
                )
                for path, code in sorted(violations.items())
            )
            continue

        try:
            unit_status = declaration.observation_unit_status(candidate)
        except ValueError as exc:
            code = str(exc) or "source_unit_row_invalid"
            path = declaration.reported_unit_field or declaration.normalized_field
            row_issues.append(
                ObservationRowIssue(row_index=row_index, code=code, field_path=f"/{path}")
            )
            continue

        raw_year = candidate.get(time_field_name)
        if (isinstance(raw_year, str) and raw_year.isascii() and raw_year.isdecimal()) or (
            isinstance(raw_year, Integral) and not isinstance(raw_year, bool)
        ):
            year = int(raw_year)
        else:
            row_issues.append(
                ObservationRowIssue(
                    row_index=row_index,
                    code="source_observation_period_unresolved",
                    field_path=f"/{time_field_name}",
                )
            )
            continue
        if not 1 <= year <= 9999:
            row_issues.append(
                ObservationRowIssue(
                    row_index=row_index,
                    code="source_observation_period_unresolved",
                    field_path=f"/{time_field_name}",
                )
            )
            continue
        period_start = date(year, 1, 1)
        period_end = date(year, 12, 31)
        if period_start < selected_period_start or period_end > selected_period_end:
            row_issues.append(
                ObservationRowIssue(
                    row_index=row_index,
                    code="source_observation_outside_selected_period",
                    field_path=f"/{time_field_name}",
                )
            )
            continue

        raw_geography = candidate.get(geography_field_name)
        if not isinstance(raw_geography, str) or not raw_geography.strip():
            row_issues.append(
                ObservationRowIssue(
                    row_index=row_index,
                    code="source_observation_geography_unresolved",
                    field_path=f"/{geography_field_name}",
                )
            )
            continue
        region_code = raw_geography.strip()
        expected_width = 2 if roles.geography_code_system == "iso3166_alpha2" else 3
        if (
            len(region_code) != expected_width
            or not region_code.isascii()
            or not region_code.isalpha()
        ):
            row_issues.append(
                ObservationRowIssue(
                    row_index=row_index,
                    code="source_observation_geography_code_invalid",
                    field_path=f"/{geography_field_name}",
                )
            )
            continue

        raw_value = candidate.get(declaration.normalized_field)
        if isinstance(raw_value, bool) or not isinstance(raw_value, Real | Decimal):
            row_issues.append(
                ObservationRowIssue(
                    row_index=row_index,
                    code="source_unit_row_value_type_mismatch",
                    field_path=f"/{declaration.normalized_field}",
                )
            )
            continue
        try:
            value_decimal = raw_value if isinstance(raw_value, Decimal) else Decimal(str(raw_value))
            converted_decimal = value_decimal * Decimal(factor.multiplier)
            observed_value = float(converted_decimal)
        except (ArithmeticError, TypeError, ValueError, OverflowError):
            row_issues.append(
                ObservationRowIssue(
                    row_index=row_index,
                    code="source_unit_conversion_value_invalid",
                    field_path=f"/{declaration.normalized_field}",
                )
            )
            continue
        if (
            not value_decimal.is_finite()
            or not converted_decimal.is_finite()
            or not math.isfinite(observed_value)
        ):
            row_issues.append(
                ObservationRowIssue(
                    row_index=row_index,
                    code="schema_non_finite",
                    field_path=f"/{declaration.normalized_field}",
                )
            )
            continue

        row_key: list[tuple[str, str | int]] = []
        row_key_invalid = False
        for name in schema.primary_key:
            value = candidate.get(name)
            if isinstance(value, str) and value:
                stable_value: str | int = value
            elif isinstance(value, Integral) and not isinstance(value, bool):
                stable_value = int(value)
            else:
                row_key_invalid = True
                break
            row_key.append((name, stable_value))
        if row_key_invalid:
            row_issues.append(
                ObservationRowIssue(
                    row_index=row_index,
                    code="source_observation_row_identity_unresolved",
                    field_path=None,
                )
            )
            continue

        population_ref: str | None = None
        if roles.population_field is not None:
            raw_population = candidate.get(roles.population_field)
            if isinstance(raw_population, str) and raw_population.strip():
                population_ref = raw_population.strip()

        scope_limitations: set[str] = set()
        if population_ref is None:
            scope_limitations.add("source_population_scope_not_established")
        if denominator_ref is None:
            scope_limitations.add("source_denominator_scope_not_established")
        geography_ref = f"{roles.geography_code_system}:{region_code}"

        identity_payload = {
            "source_profile_id": source_profile_id,
            "source_version": source_version,
            "source_contract_content_hash": declaration.source_contract_content_hash,
            "connector_contract_content_hash": declaration.connector_contract_content_hash,
            "schema_content_hash": declaration.schema_content_hash,
            "source_unit_artifact_id": str(selected_ref.artifact_id),
            "source_unit_manifest_profile_sha256": selected_ref.manifest_profile_sha256,
            "source_metric_id": declaration.source_metric_id,
            "canonical_metric_id": canonical_metric_id,
            "row_key": row_key,
        }
        row_identity_bytes = json.dumps(
            identity_payload,
            ensure_ascii=False,
            separators=(",", ":"),
            sort_keys=True,
        ).encode("utf-8")
        source_row_id = "row_" + hashlib.sha256(row_identity_bytes).hexdigest()
        if source_row_id in seen_source_row_ids:
            row_issues.append(
                ObservationRowIssue(
                    row_index=row_index,
                    code="source_observation_duplicate_row_identity",
                    field_path=None,
                )
            )
            continue
        raw_unit_value = candidate.get(roles.unit_field) if roles.unit_field is not None else None
        raw_unit = (
            raw_unit_value
            if unit_status == "reported_consistent_candidate" and isinstance(raw_unit_value, str)
            else declaration.declared_unit.unit_id
        )
        source_row_content = {
            "source_row_id": source_row_id,
            "metric_field": [roles.metric_field, candidate.get(roles.metric_field)],
            "value_field": [
                roles.value_field,
                str(raw_value) if isinstance(raw_value, Decimal) else repr(raw_value),
            ],
            "time_field": [time_field_name, raw_year],
            "geography_field": [geography_field_name, region_code],
            "population_field": [roles.population_field, population_ref],
            "unit_field": [roles.unit_field, raw_unit_value],
            "denominator_ref": denominator_ref,
        }
        source_row_content_sha256 = (
            "sha256:"
            + hashlib.sha256(
                json.dumps(
                    source_row_content,
                    ensure_ascii=False,
                    allow_nan=False,
                    separators=(",", ":"),
                    sort_keys=True,
                ).encode("utf-8")
            ).hexdigest()
        )
        observation_identity_bytes = json.dumps(
            {
                "source_row_id": source_row_id,
                "period_start": period_start.isoformat(),
                "period_end": period_end.isoformat(),
            },
            separators=(",", ":"),
            sort_keys=True,
        ).encode("utf-8")
        observation_id = "obs_" + hashlib.sha256(observation_identity_bytes).hexdigest()
        record_scope_status: Literal["complete", "partial"] = (
            "partial" if scope_limitations else "complete"
        )
        provenance = SourceObservationProvenance(
            source_unit_declaration_ref=source_unit_artifact_ref,
            source_contract_content_hash=declaration.source_contract_content_hash,
            connector_contract_content_hash=declaration.connector_contract_content_hash,
            schema_content_hash=declaration.schema_content_hash,
            source_profile_id=source_profile_id,
            source_version=source_version,
            source_metric_id=declaration.source_metric_id,
            canonical_metric_id=canonical_metric_id,
            raw_field=declaration.raw_field,
            normalized_field=declaration.normalized_field,
            source_row_id=source_row_id,
            source_row_content_sha256=source_row_content_sha256,
            source_row_index=row_index,
            raw_unit=raw_unit,
            canonical_unit=factor.canonical_unit,
            unit_status=unit_status,
            unit_transform_ref=factor.transform_ref,
            unit_multiplier=factor.multiplier,
            population_ref=population_ref,
            denominator_ref=denominator_ref,
            geography_ref=geography_ref,
            scope_status=record_scope_status,
            limitation_codes=tuple(sorted(scope_limitations)),
        )
        accepted.append(
            ObservationRecord(
                observation_id=observation_id,
                family=family,
                time_grain=TimeFrequency.YEAR,
                period_start=period_start,
                period_end=period_end,
                entity_scope=EntityScope.REGION,
                region_code=region_code,
                metric_id=canonical_metric_id,
                observed_value=observed_value,
                unit=factor.canonical_unit,
                coverage_estimate=0.0,
                trust_weight=0.0,
                source_id=source_profile_id,
                source_version=source_version,
                regime_id=f"{declaration.source_contract.id}@{declaration.source_contract.version}",
                schema_regime_id=f"{schema.schema_id}@{schema.version}",
                identification_mode=IdentificationMode.PARTIALLY_IDENTIFIED,
                source_confidence_tier=SourceConfidenceTier.EXPLORATORY,
                source_provenance=provenance,
            )
        )
        seen_source_row_ids.add(source_row_id)

    if total_received > read_count:
        global_limitations.add("source_read_was_bounded")
    if any(
        record.source_provenance and record.source_provenance.scope_status == "partial"
        for record in accepted
    ):
        global_limitations.add("source_observation_scope_partial")
    skipped_count = read_count - len(accepted)
    summary = ObservationBatchSummary(
        status="partial",
        received_count=total_received,
        read_count=read_count,
        accepted_count=len(accepted),
        skipped_count=skipped_count,
        issues=tuple(row_issues),
        limitation_codes=tuple(sorted(global_limitations)),
    )
    panel = None
    if accepted:
        panel_identity = json.dumps(
            {
                "source_unit_ref": str(selected_ref.artifact_id),
                "source_version": source_version,
                "selected_period_start": selected_period_start.isoformat(),
                "selected_period_end": selected_period_end.isoformat(),
                "metric_id": canonical_metric_id,
            },
            separators=(",", ":"),
            sort_keys=True,
        ).encode("utf-8")
        panel_id = "panel_" + hashlib.sha256(panel_identity).hexdigest()
        panel = ObservationPanel(
            panel_id=panel_id,
            family=family,
            time_grain=TimeFrequency.YEAR,
            records=accepted,
            source_batch_summary=summary,
        )
    return SourceObservationBatch(summary=summary, panel=panel)
