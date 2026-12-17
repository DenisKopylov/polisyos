from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any, ClassVar

import pandas as pd
import pytest

from polisyos.fabric.connectors.base import (
    BaseConnector,
    ConnectionConfig,
    ConnectionHandle,
    FetchRequest,
    FetchResult,
    HealthStatus,
)
from polisyos.fabric.connectors.contracts import (
    ConnectorSchemaContract,
    ContractRegistry,
    ContractValidatingProxy,
    DataSchema,
    FieldSpec,
    SchemaType,
    SchemaValidationMode,
    SchemaVersion,
    SemanticType,
)
from polisyos.fabric.connectors.types import SchemaError
from polisyos.ir.connectors import (
    ConnectorCapability,
    ConnectorMetadataSpec,
    DataVersion,
    QualityTier,
    TrustLevel,
    VersionStrategy,
    capabilities_from_flags,
)


def _schema(
    *fields: FieldSpec,
    allowed_null_fields: frozenset[str] = frozenset(),
) -> DataSchema:
    return DataSchema(
        schema_id="test.nested_frame",
        version=SchemaVersion(1, 0, 0),
        fields=fields,
        required_completeness=0.0,
        allowed_null_fields=allowed_null_fields,
    )


def _contract(schema: DataSchema) -> ConnectorSchemaContract:
    return ConnectorSchemaContract(
        contract_id="test.nested_frame",
        connector_id="test.reader",
        dataset_id="nested",
        schema=schema,
        min_completeness=0.0,
        created_by="tests",
    )


def _fetch_result(data: Any, schema: DataSchema) -> FetchResult[Any]:
    now = datetime.now(UTC)
    digest = "sha256:" + "a" * 64
    return FetchResult[Any](
        data=data,
        row_count=len(data),
        schema_id=schema.schema_id,
        schema_version=str(schema.version),
        version=DataVersion(
            strategy=VersionStrategy.CONTENT_HASH,
            value=digest,
            timestamp=now,
            content_hash=digest,
        ),
        fetched_at=now,
        completeness=1.0,
    )


def _middleware_errors(data: Any, schema: DataSchema) -> list[str]:
    return ContractValidatingProxy.validate_result_against_contract(
        _fetch_result(data, schema),
        _contract(schema),
    )


def test_decimal_bounds_keep_precision_through_contract_frame_reader() -> None:
    schema = _schema(
        FieldSpec(
            name="amount",
            data_type=SchemaType.DECIMAL,
            precision=36,
            scale=30,
            bounds=(0.5, 0.5),
        ),
        FieldSpec(
            name="ratio",
            data_type=SchemaType.DECIMAL,
            precision=36,
            scale=30,
            semantic_type=SemanticType.RATIO,
        ),
        FieldSpec(name="count", data_type=SchemaType.INT64, bounds=(0.0, 10.0)),
    )
    frame = pd.DataFrame(
        [
            {"amount": Decimal("0.5"), "ratio": Decimal("0.5"), "count": 4},
            {
                "amount": Decimal("0.499999999999999999999999999999"),
                "ratio": Decimal("0.5"),
                "count": 4,
            },
            {
                "amount": Decimal("0.500000000000000000000000000001"),
                "ratio": Decimal("1.000000000000000000000000000001"),
                "count": 4,
            },
        ]
    )

    errors = _middleware_errors(frame, schema)

    assert errors == [
        "Row 2 /amount: schema_bounds_violation",
        "Row 3 /amount: schema_bounds_violation",
        "Row 3 /ratio: schema_semantic_bounds_violation",
    ]


def test_decimal_scale_and_nested_non_finite_values_keep_json_paths() -> None:
    decimal_leaf = FieldSpec(
        name="element",
        data_type=SchemaType.DECIMAL,
        precision=36,
        scale=30,
    )
    inner_array = FieldSpec(
        name="inner",
        data_type=SchemaType.ARRAY,
        element_type=SchemaType.DECIMAL,
        element_spec=decimal_leaf,
        max_length=2,
    )
    fields = (
        FieldSpec(
            name="amount",
            data_type=SchemaType.DECIMAL,
            precision=36,
            scale=30,
        ),
        FieldSpec(
            name="items",
            data_type=SchemaType.ARRAY,
            element_type=SchemaType.ARRAY,
            element_spec=inner_array,
        ),
        FieldSpec(
            name="payload",
            data_type=SchemaType.JSON,
            object_fields=(
                FieldSpec(
                    name="measure",
                    data_type=SchemaType.DECIMAL,
                    precision=36,
                    scale=30,
                ),
            ),
        ),
    )
    schema = _schema(*fields)
    rows = [
        {
            "amount": Decimal("1E-31"),
            "items": [[Decimal("NaN")]],
            "payload": {"measure": Decimal("1.25")},
        },
        {
            "amount": Decimal("1.25"),
            "items": [[Decimal("Infinity")]],
            "payload": {"measure": Decimal("1E-31")},
        },
        {
            "amount": Decimal("1.25"),
            "items": [["not-a-decimal"]],
            "payload": {"measure": Decimal("NaN")},
        },
    ]

    errors = _middleware_errors(rows, schema)

    assert errors == [
        "Row 1 /amount: schema_decimal_scale_violation",
        "Row 1 /items/0/0: schema_non_finite",
        "Row 2 /items/0/0: schema_non_finite",
        "Row 2 /payload/measure: schema_decimal_scale_violation",
        "Row 3 /items/0/0: schema_type_mismatch",
        "Row 3 /payload/measure: schema_non_finite",
    ]


def test_finite_large_decimal_in_json_and_valid_nested_values_remain_admissible() -> None:
    decimal_leaf = FieldSpec(
        name="element",
        data_type=SchemaType.DECIMAL,
        precision=36,
        scale=30,
    )
    schema = _schema(
        FieldSpec(name="amount", data_type=SchemaType.DECIMAL, precision=36, scale=30),
        FieldSpec(
            name="items",
            data_type=SchemaType.ARRAY,
            element_type=SchemaType.DECIMAL,
            element_spec=decimal_leaf,
            max_length=2,
        ),
        FieldSpec(name="payload", data_type=SchemaType.JSON),
        FieldSpec(name="label", data_type=SchemaType.STRING, pattern=r"[a-z]+"),
    )
    rows = [
        {
            "amount": Decimal("0.125"),
            "items": [Decimal("1.25")],
            "payload": {"large_finite": Decimal("1E+1000")},
            "label": "valid",
        }
    ]

    assert _middleware_errors(rows, schema) == []


def test_nested_validation_preserves_required_optional_and_allowed_null_rules() -> None:
    schema = _schema(
        FieldSpec(
            name="amount",
            data_type=SchemaType.DECIMAL,
            precision=36,
            scale=30,
            nullable=False,
        ),
        FieldSpec(
            name="items",
            data_type=SchemaType.ARRAY,
            element_type=SchemaType.STRING,
            presence="optional",
            nullable=True,
        ),
        FieldSpec(
            name="payload",
            data_type=SchemaType.JSON,
            nullable=False,
        ),
        allowed_null_fields=frozenset({"payload"}),
    )
    null_frame = pd.DataFrame([{"amount": None, "payload": None}])

    assert _middleware_errors(null_frame, schema) == [
        "Row 1 /amount: schema_null_not_allowed",
    ]

    missing_rows = [
        {"amount": Decimal("0.5"), "payload": None},
        {"items": None, "payload": None},
    ]
    errors = _middleware_errors(missing_rows, schema)
    assert "Row 2 /amount: schema_missing_required" in errors
    assert not any("/items" in error or "/payload" in error for error in errors)


class _ListConnector(BaseConnector[list[dict[str, object]]]):
    connector_id: ClassVar[str] = "test.reader"
    capabilities: ClassVar[ConnectorCapability] = ConnectorCapability.FULL_FETCH
    metadata: ClassVar[ConnectorMetadataSpec] = ConnectorMetadataSpec(
        connector_id="nested",
        version="1.0.0",
        namespace="test",
        source_name="Nested Validation",
        source_organization="Tests",
        trust_level=TrustLevel.MEDIUM,
        quality_tier=QualityTier.SILVER,
        capabilities=capabilities_from_flags(ConnectorCapability.FULL_FETCH),
    )

    def __init__(self, rows: list[dict[str, object]], schema: DataSchema) -> None:
        self.rows = rows
        self.schema = schema

    async def connect(self, config: ConnectionConfig) -> ConnectionHandle:
        return self._create_handle(config)

    async def disconnect(self, handle: ConnectionHandle) -> None:
        del handle

    async def health_check(self, handle: ConnectionHandle) -> HealthStatus:
        del handle
        return HealthStatus(healthy=True, message="ok")

    async def fetch(
        self,
        handle: ConnectionHandle,
        request: FetchRequest,
    ) -> FetchResult[list[dict[str, object]]]:
        del handle, request
        return _fetch_result(self.rows, self.schema)


def test_strict_proxy_rejects_missing_nested_key_with_matching_schema_identity() -> None:
    schema = _schema(
        FieldSpec(
            name="amount",
            data_type=SchemaType.DECIMAL,
            precision=36,
            scale=30,
            nullable=False,
        ),
        FieldSpec(
            name="items",
            data_type=SchemaType.ARRAY,
            element_type=SchemaType.STRING,
            presence="optional",
            nullable=True,
        ),
        FieldSpec(name="payload", data_type=SchemaType.JSON, nullable=False),
        allowed_null_fields=frozenset({"payload"}),
    )
    rows: list[dict[str, object]] = [
        {"amount": Decimal("0.5"), "payload": None},
        {"items": None, "payload": None},
    ]
    contract = _contract(schema)
    result = _fetch_result(rows, schema)
    assert result.schema_id == contract.schema.schema_id
    assert result.schema_version == str(contract.schema.version)
    assert ContractValidatingProxy.validate_result_against_contract(result, contract) == [
        "Row 2 /amount: schema_missing_required",
    ]

    registry = ContractRegistry()
    registry.register(contract)
    proxy = ContractValidatingProxy(
        _ListConnector(rows, schema),
        registry,
        mode=SchemaValidationMode.STRICT,
    )

    async def fetch() -> None:
        handle = await proxy.connect(ConnectionConfig(url="https://example.test"))
        try:
            await proxy.fetch(handle, FetchRequest(dataset_id="nested"))
        finally:
            await proxy.disconnect(handle)

    with pytest.raises(SchemaError, match="Schema contract violation"):
        asyncio.run(fetch())
