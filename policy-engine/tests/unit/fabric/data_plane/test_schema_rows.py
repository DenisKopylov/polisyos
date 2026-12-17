from __future__ import annotations

import math
from decimal import Decimal
from fractions import Fraction
from typing import TYPE_CHECKING

import numpy as np
import pytest

from polisyos.core.artifacts.store import FileSystemCAS
from polisyos.fabric.connectors.contracts import (
    DataSchema,
    FieldSpec,
    SchemaType,
    SchemaVersion,
    SemanticType,
    validate_dataframe_against_schema,
)
from polisyos.fabric.data_plane.modes import _sanitize_stream_rows
from polisyos.fabric.data_plane.quarantine import list_quarantine_records, load_quarantine_payload
from polisyos.fabric.data_plane.schema_rows import (
    _type_member,
    field_value_violation,
    non_finite_paths,
    row_schema_violations,
)


def test_integer_membership_normalizes_integral_values_without_admitting_out_of_range() -> None:
    assert _type_member(127, SchemaType.INT8)
    assert _type_member(-128, SchemaType.INT8)
    assert not _type_member(128, SchemaType.INT8)
    assert _type_member(255, SchemaType.UINT8)
    assert not _type_member(-1, SchemaType.UINT8)
    assert _type_member(np.int64(127), SchemaType.INT8)
    assert _type_member(np.uint64(255), SchemaType.UINT8)
    assert not _type_member(True, SchemaType.INT8)
    assert not _type_member(127.0, SchemaType.INT8)
    assert not _type_member(float("nan"), SchemaType.INT8)


def test_numeric_bounds_preserve_native_fraction_to_float_comparison() -> None:
    field = FieldSpec(
        name="ratio",
        data_type=SchemaType.FLOAT64,
        bounds=(0.2, None),
    )

    assert field_value_violation(Fraction(1, 5), field) == "schema_bounds_violation"
    assert field_value_violation(0.2, field) is None
    assert _type_member(float("nan"), SchemaType.FLOAT64)
    assert field_value_violation(math.nan, field) == "schema_non_finite"


if TYPE_CHECKING:
    from pathlib import Path


@pytest.mark.parametrize(
    ("allowed_values", "value", "expected"),
    [
        (frozenset({"allowed"}), "allowed", None),
        (frozenset({"allowed"}), "outside", "schema_allowed_values_violation"),
        (frozenset(), "allowed", "schema_allowed_values_violation"),
        (None, "outside", None),
        (frozenset({"7"}), 7, "schema_type_mismatch"),
    ],
)
def test_category_allowed_values_are_checked_after_type_membership(
    allowed_values: frozenset[str] | None,
    value: object,
    expected: str | None,
) -> None:
    field = FieldSpec(name="category", data_type=SchemaType.CATEGORY, allowed_values=allowed_values)
    assert field_value_violation(value, field) == expected


@pytest.mark.parametrize("batch_size", [1, 3, 8])
@pytest.mark.parametrize("allowed_values", [frozenset({"allowed"}), frozenset(), None])
def test_category_batch_membership_and_quarantine_survive_fresh_cas_read(
    tmp_path: Path,
    batch_size: int,
    allowed_values: frozenset[str] | None,
) -> None:
    import pandas as pd

    rows: list[dict[str, object]] = [
        {"id": "allowed-1", "category": "allowed"},
        {"id": "outside-1", "category": "outside"},
        {"id": "missing"},
        {"id": "null", "category": None},
        {"id": "wrong-type", "category": 7},
        {"id": "allowed-2", "category": "allowed"},
        {"id": "outside-2", "category": "other"},
        {"id": "allowed-3", "category": "allowed"},
    ]
    schema = DataSchema(
        schema_id="test.stream.category_membership",
        version=SchemaVersion(1, 0, 0),
        fields=(
            FieldSpec(name="id", data_type=SchemaType.STRING, nullable=False),
            FieldSpec(
                name="category",
                data_type=SchemaType.CATEGORY,
                presence="optional",
                nullable=True,
                allowed_values=allowed_values,
            ),
        ),
        primary_key=("id",),
        required_completeness=0.0,
    )
    store = FileSystemCAS(tmp_path / "cas")
    retained = []
    quarantined = 0
    for start in range(0, len(rows), batch_size):
        clean, _warnings, count = _sanitize_stream_rows(
            rows[start : start + batch_size],
            connector_id="finite-category-fixture",
            dataset_id="rows",
            store=store,
            chunk_index=start // batch_size,
            schema=schema,
        )
        retained.extend(clean)
        quarantined += count

    expected = [
        row
        for row in rows
        if row.get("category") is None
        or (
            isinstance(row["category"], str)
            and (allowed_values is None or row["category"] in allowed_values)
        )
    ]
    assert retained == expected
    assert quarantined == len(rows) - len(expected)
    fresh = FileSystemCAS(tmp_path / "cas")
    records = list_quarantine_records(fresh)
    assert len(records) == quarantined
    by_id = {
        load_quarantine_payload(fresh, record.raw_payload_ref)["id"]: record
        for _ref, record in records
    }
    for row in rows:
        if row in expected:
            continue
        reason = (
            "schema_type_mismatch"
            if row["id"] == "wrong-type"
            else "schema_allowed_values_violation"
        )
        record = by_id[row["id"]]
        assert record.context["field_violations"] == {"/category": reason}
        assert load_quarantine_payload(fresh, record.raw_payload_ref) == row

    # Compare only CATEGORY string membership with the existing DataFrame sibling.
    for value in ("allowed", "outside"):
        errors = validate_dataframe_against_schema(
            pd.DataFrame([{"id": "sibling", "category": value}]), schema
        )
        allowed = allowed_values is None or value in allowed_values
        assert (not errors) == allowed


def _schema_with_fields(*fields: FieldSpec) -> DataSchema:
    return DataSchema(
        schema_id="test.recursive.rows",
        version=SchemaVersion(1, 0, 0),
        fields=fields,
        required_completeness=0.0,
    )


def test_row_schema_violations_distinguish_missing_null_type_and_value() -> None:
    items = FieldSpec(
        name="items",
        data_type=SchemaType.ARRAY,
        element_type=SchemaType.DECIMAL,
        element_spec=FieldSpec(name="item", data_type=SchemaType.DECIMAL, precision=36, scale=30),
        max_length=1,
        nullable=False,
    )
    schema = _schema_with_fields(items)

    assert row_schema_violations({}, schema) == {"/items": "schema_missing_required"}
    assert row_schema_violations({"items": None}, schema) == {"/items": "schema_null_not_allowed"}
    assert row_schema_violations({"items": "one"}, schema) == {"/items": "schema_type_mismatch"}
    assert row_schema_violations({"items": [Decimal("NaN")]}, schema) == {
        "/items/0": "schema_non_finite"
    }
    assert row_schema_violations({"items": [Decimal("1"), Decimal("2")]}, schema) == {
        "/items": "schema_length_violation"
    }
    assert row_schema_violations({"items": [Decimal("1.25")]}, schema) == {}


def test_row_schema_violations_recurse_through_arrays_and_json_objects() -> None:
    leaf = FieldSpec(name="number", data_type=SchemaType.DECIMAL, precision=36, scale=30)
    inner = FieldSpec(
        name="inner",
        data_type=SchemaType.ARRAY,
        element_type=SchemaType.DECIMAL,
        element_spec=leaf,
        max_length=1,
    )
    outer = FieldSpec(
        name="values",
        data_type=SchemaType.ARRAY,
        element_type=SchemaType.ARRAY,
        element_spec=inner,
        max_length=1,
    )
    payload = FieldSpec(
        name="payload",
        data_type=SchemaType.JSON,
        object_fields=(
            FieldSpec(name="amount", data_type=SchemaType.DECIMAL, precision=36, scale=30),
            FieldSpec(name="label", data_type=SchemaType.STRING, presence="optional"),
        ),
        max_properties=2,
    )
    schema = _schema_with_fields(outer, payload)

    assert row_schema_violations(
        {"values": [[Decimal("Infinity")]], "payload": {"amount": Decimal("1.5")}},
        schema,
    ) == {"/values/0/0": "schema_non_finite"}
    assert row_schema_violations(
        {"values": [[Decimal("1"), Decimal("2")]], "payload": {"amount": Decimal("1")}},
        schema,
    ) == {"/values/0": "schema_length_violation"}
    assert row_schema_violations(
        {"values": [[Decimal("1")]], "payload": {}},
        schema,
    ) == {"/payload/amount": "schema_missing_required"}
    assert row_schema_violations(
        {"values": [[Decimal("1")]], "payload": {"amount": "1"}},
        schema,
    ) == {"/payload/amount": "schema_type_mismatch"}
    assert row_schema_violations(
        {
            "values": [[Decimal("1")]],
            "payload": {"amount": Decimal("1"), "label": "ok", "extra": True},
        },
        schema,
    ) == {"/payload": "schema_length_violation"}


def test_json_pointer_paths_distinguish_dots_brackets_and_nested_keys() -> None:
    schema = _schema_with_fields(
        FieldSpec(
            name="payload",
            data_type=SchemaType.JSON,
            object_fields=(
                FieldSpec(name="known", data_type=SchemaType.STRING, presence="optional"),
            ),
        )
    )
    row = {
        "payload": {
            "a.b": {"c": float("nan")},
            "a": {"b": float("inf")},
            "x[y]": [Decimal("-Infinity")],
            "slash/key": [float("-inf")],
            "finite": Decimal("1e1000"),
        }
    }

    violations = row_schema_violations(row, schema)

    assert violations == {
        "/payload/a.b/c": "schema_non_finite",
        "/payload/a/b": "schema_non_finite",
        "/payload/x[y]/0": "schema_non_finite",
        "/payload/slash~1key/0": "schema_non_finite",
    }
    assert non_finite_paths(row) == [
        "/payload/a/b",
        "/payload/a.b/c",
        "/payload/slash~1key/0",
        "/payload/x[y]/0",
    ]


def test_decimal_declared_bounds_compare_exactly() -> None:
    field = FieldSpec(
        name="amount",
        data_type=SchemaType.DECIMAL,
        precision=36,
        scale=30,
        bounds=(0.2, 0.3),
    )
    schema = _schema_with_fields(field)

    assert row_schema_violations({"amount": Decimal("0.2")}, schema) == {}
    assert row_schema_violations(
        {"amount": Decimal("0.199999999999999999999999999999")}, schema
    ) == {"/amount": "schema_bounds_violation"}


def test_nested_numeric_values_keep_semantic_type_bounds() -> None:
    schema = _schema_with_fields(
        FieldSpec(
            name="payload",
            data_type=SchemaType.JSON,
            object_fields=(
                FieldSpec(
                    name="percentage",
                    data_type=SchemaType.DECIMAL,
                    precision=36,
                    scale=30,
                    semantic_type=SemanticType.PERCENTAGE,
                ),
                FieldSpec(
                    name="share",
                    data_type=SchemaType.DECIMAL,
                    precision=36,
                    scale=30,
                    semantic_type=SemanticType.RATIO,
                ),
                FieldSpec(
                    name="latitude",
                    data_type=SchemaType.DECIMAL,
                    precision=36,
                    scale=30,
                    semantic_type=SemanticType.LATITUDE,
                ),
            ),
        )
    )

    assert row_schema_violations(
        {
            "payload": {
                "percentage": Decimal("100.01"),
                "share": Decimal("1.01"),
                "latitude": Decimal("-90.01"),
            }
        },
        schema,
    ) == {
        "/payload/percentage": "schema_semantic_bounds_violation",
        "/payload/share": "schema_semantic_bounds_violation",
        "/payload/latitude": "schema_semantic_bounds_violation",
    }
    assert (
        row_schema_violations(
            {
                "payload": {
                    "percentage": Decimal("100"),
                    "share": Decimal("1"),
                    "latitude": Decimal("90"),
                }
            },
            schema,
        )
        == {}
    )


def test_decimal_representation_is_exact_and_finiteness_is_independent() -> None:
    bounded = FieldSpec(
        name="amount",
        data_type=SchemaType.DECIMAL,
        precision=36,
        scale=30,
    )
    default_bounded = FieldSpec(name="ordinary", data_type=SchemaType.DECIMAL)
    unbounded_json = FieldSpec(name="payload", data_type=SchemaType.JSON)
    bounded_schema = _schema_with_fields(bounded)
    default_schema = _schema_with_fields(default_bounded)
    json_schema = _schema_with_fields(unbounded_json)

    assert (
        row_schema_violations(
            {"amount": Decimal("0.123456789012345678901234567890")}, bounded_schema
        )
        == {}
    )
    assert row_schema_violations({"amount": Decimal("0.12300")}, bounded_schema) == {}
    assert row_schema_violations({"amount": Decimal("-0E-1000")}, bounded_schema) == {}
    assert row_schema_violations({"amount": Decimal("1E-31")}, bounded_schema) == {
        "/amount": "schema_decimal_scale_violation"
    }
    assert row_schema_violations({"amount": Decimal("1E+7")}, bounded_schema) == {
        "/amount": "schema_decimal_precision_violation"
    }
    assert row_schema_violations({"ordinary": Decimal("1E+1000")}, default_schema) == {
        "/ordinary": "schema_decimal_precision_violation"
    }
    assert row_schema_violations({"amount": 1.25}, bounded_schema) == {
        "/amount": "schema_type_mismatch"
    }
    assert (
        row_schema_violations(
            {"payload": {"positive": Decimal("1E+1000"), "negative": Decimal("-1E+1000")}},
            json_schema,
        )
        == {}
    )
    assert non_finite_paths({"positive": Decimal("1E+1000"), "negative": Decimal("-1E+1000")}) == []
    assert row_schema_violations({"ordinary": Decimal("NaN")}, default_schema) == {
        "/ordinary": "schema_non_finite"
    }
