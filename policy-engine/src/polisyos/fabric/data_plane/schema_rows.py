"""Recursive row membership checks against the declared connector schema.

No DataFrame dtype inference or coercion participates in admission, so a
neighbouring row or a different sanitization batch cannot change membership.
"""

from __future__ import annotations

import math
import operator
import re
from collections.abc import Mapping
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from numbers import Integral, Rational, Real
from typing import TYPE_CHECKING

from polisyos.fabric.connectors.contracts import SchemaType

if TYPE_CHECKING:
    from polisyos.fabric.connectors.contracts import DataSchema, FieldSpec

__all__ = ["field_value_violation", "non_finite_paths", "row_schema_violations"]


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
