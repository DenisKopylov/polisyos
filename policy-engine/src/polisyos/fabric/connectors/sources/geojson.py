"""Connector for GeoJSON feature collections."""

from __future__ import annotations

import json
import math
import time
from datetime import UTC, datetime
from decimal import Decimal
from typing import TYPE_CHECKING, Any, ClassVar, TypedDict

from polisyos.fabric.connectors.base import (
    BaseConnector,
    ConnectionConfig,
    ConnectionHandle,
    FetchRequest,
    FetchResult,
    HealthStatus,
    _ConnectionStateKey,
    _DatasetSchemaState,
    _is_dataset_schema_state,
)
from polisyos.fabric.connectors.contracts import (
    SchemaHints,
    SchemaType,
    infer_schema,
    make_schema_id,
)
from polisyos.fabric.connectors.sources._file_common import content_version, read_location_bytes
from polisyos.fabric.connectors.types import (
    DatasetDescriptor,
    FetchError,
    ValidationIssue,
    ValidationResult,
    ValidationSeverity,
)
from polisyos.ir.connectors import (
    ConnectorCapability,
    ConnectorMetadataSpec,
    QualityTier,
    TrustLevel,
    capabilities_from_flags,
)

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

_SCHEMA_CACHE_STATE_KEY: _ConnectionStateKey[_DatasetSchemaState] = _ConnectionStateKey(
    "geojson", _is_dataset_schema_state
)
_FEATURE_OUTPUT_FIELDS = frozenset({"feature_id", "geometry_type", "geometry"})
_DECIMAL128_MAX_PRECISION = 38
_INT64_MIN = -(2**63)
_INT64_MAX = 2**63 - 1
_UINT64_MAX = 2**64 - 1
_GEOMETRY_TYPES = frozenset(
    {"Point", "MultiPoint", "LineString", "MultiLineString", "Polygon", "MultiPolygon"}
)


class _GeoJSONFloat(float):
    """Float-compatible JSON number that retains its source decimal spelling."""

    lexeme: str

    def __new__(cls, lexeme: str) -> _GeoJSONFloat:
        value = super().__new__(cls, lexeme)
        value.lexeme = lexeme
        return value


class _SpatialMetadata(TypedDict):
    """Spatial lineage produced from one parsed GeoJSON feature collection."""

    crs: str
    geometry_types: tuple[str, ...]
    feature_count: int
    source_location: str
    content_hash: str | None


def _extract_crs(payload: dict[str, Any]) -> str:
    crs = payload.get("crs")
    if isinstance(crs, dict):
        properties = crs.get("properties")
        if isinstance(properties, dict) and properties.get("name"):
            return str(properties["name"])
    return "EPSG:4326"


def _is_position(value: object) -> bool:
    return (
        isinstance(value, list)
        and len(value) >= 2
        and all(
            type(coordinate) is int or (isinstance(coordinate, float) and math.isfinite(coordinate))
            for coordinate in value
        )
    )


def _is_line_string(value: object) -> bool:
    return isinstance(value, list) and len(value) >= 2 and all(_is_position(row) for row in value)


def _is_linear_ring(value: object) -> bool:
    return (
        isinstance(value, list)
        and len(value) >= 4
        and _is_line_string(value)
        and value[0] == value[-1]
    )


def _geometry_error(value: object, *, path: str) -> str | None:
    if not isinstance(value, dict):
        return f"invalid_geojson_geometry:{path}"
    geometry_type = value.get("type")
    if geometry_type == "GeometryCollection":
        geometries = value.get("geometries")
        if not isinstance(geometries, list):
            return f"invalid_geojson_geometry_collection:{path}"
        for index, child in enumerate(geometries):
            error = _geometry_error(child, path=f"{path}.geometries[{index}]")
            if error is not None:
                return error
        return None

    if not isinstance(geometry_type, str) or geometry_type not in _GEOMETRY_TYPES:
        return f"invalid_geojson_geometry_type:{path}"
    coordinates = value.get("coordinates")
    if geometry_type == "Point":
        valid = _is_position(coordinates)
    elif geometry_type == "MultiPoint":
        valid = isinstance(coordinates, list) and all(_is_position(row) for row in coordinates)
    elif geometry_type == "LineString":
        valid = _is_line_string(coordinates)
    elif geometry_type == "MultiLineString":
        valid = isinstance(coordinates, list) and all(_is_line_string(line) for line in coordinates)
    elif geometry_type == "Polygon":
        valid = (
            isinstance(coordinates, list)
            and bool(coordinates)
            and all(_is_linear_ring(ring) for ring in coordinates)
        )
    else:
        valid = isinstance(coordinates, list) and all(
            isinstance(polygon, list)
            and bool(polygon)
            and all(_is_linear_ring(ring) for ring in polygon)
            for polygon in coordinates
        )
    return None if valid else f"invalid_geojson_coordinates:{path}"


def _geojson_payload_error(payload: object) -> str | None:
    if not isinstance(payload, dict) or payload.get("type") != "FeatureCollection":
        return "invalid_geojson_feature_collection"
    features = payload.get("features")
    if not isinstance(features, list):
        return "invalid_geojson_features"

    for index, feature in enumerate(features):
        feature_path = f"features[{index}]"
        if not isinstance(feature, dict) or feature.get("type") != "Feature":
            return f"invalid_geojson_feature:{feature_path}"
        if "geometry" not in feature or "properties" not in feature:
            return f"invalid_geojson_feature_members:{feature_path}"
        if "id" in feature:
            feature_id = feature["id"]
            valid_id = isinstance(feature_id, str) or type(feature_id) is int
            valid_id = valid_id or (isinstance(feature_id, float) and math.isfinite(feature_id))
            if not valid_id:
                return f"invalid_geojson_feature_id:{feature_path}"

        properties = feature["properties"]
        if properties is not None and not isinstance(properties, dict):
            return f"invalid_geojson_feature_properties:{feature_path}"
        if isinstance(properties, dict):
            collisions = _FEATURE_OUTPUT_FIELDS.intersection(properties)
            if collisions:
                field = sorted(collisions)[0]
                return f"geojson_reserved_output_field:{field}:{feature_path}"

        geometry = feature["geometry"]
        if geometry is not None:
            error = _geometry_error(geometry, path=f"{feature_path}.geometry")
            if error is not None:
                return error
    return None


def _decimal_feature_ids(values: list[int | float]) -> tuple[list[Decimal], int, int] | None:
    """Build an exact Parquet Decimal128 column for heterogeneous numeric IDs."""

    decimals = [
        Decimal(value)
        if type(value) is int
        else Decimal(value.lexeme)
        if isinstance(value, _GeoJSONFloat)
        else Decimal(str(value))
        for value in values
    ]
    scale = max(
        (max(-value.as_tuple().exponent, 0) for value in decimals),
        default=0,
    )
    integer_digits = max(
        (
            0
            if value.is_zero()
            else max(len(value.as_tuple().digits) + value.as_tuple().exponent, 0)
            for value in decimals
        ),
        default=1,
    )
    precision = max(1, integer_digits + scale)
    if precision > _DECIMAL128_MAX_PRECISION or scale > _DECIMAL128_MAX_PRECISION:
        return None
    return decimals, precision, scale


def _float_id_needs_decimal(value: object) -> bool:
    """Detect source numeric IDs rounded by Python's binary float decoding."""

    return isinstance(value, _GeoJSONFloat) and Decimal(value.lexeme) != Decimal(str(float(value)))


class GeoJSONConnector(BaseConnector[Any]):
    """Fetch valid GeoJSON while preserving feature identity and spatial lineage.

    Source properties that collide with connector-generated output fields are rejected
    so they cannot silently replace the official GeoJSON feature ID or be discarded.
    Mixed integer/fractional numeric IDs use an exact decimal column; identifier mixes
    that the Parquet artifact format cannot preserve are rejected explicitly.
    """

    namespace: ClassVar[str] = "geojson"
    short_id: ClassVar[str] = "features"
    connector_id: ClassVar[str] = f"{namespace}.{short_id}"
    capabilities: ClassVar[ConnectorCapability] = (
        ConnectorCapability.FULL_FETCH
        | ConnectorCapability.CATALOG_BROWSE
        | ConnectorCapability.SCHEMA_INTROSPECTION
        | ConnectorCapability.PROVENANCE_METADATA
    )
    metadata: ClassVar[ConnectorMetadataSpec] = ConnectorMetadataSpec(
        connector_id=short_id,
        version="1.0.0",
        namespace=namespace,
        source_name="GeoJSON Features",
        source_organization="PolicyOS Fabric",
        source_url="https://polisyos.io/fabric/connectors/geojson",
        trust_level=TrustLevel.MEDIUM,
        quality_tier=QualityTier.SILVER,
        capabilities=capabilities_from_flags(
            ConnectorCapability.FULL_FETCH,
            ConnectorCapability.CATALOG_BROWSE,
            ConnectorCapability.SCHEMA_INTROSPECTION,
            ConnectorCapability.PROVENANCE_METADATA,
        ),
        description="GeoJSON feature connector preserving CRS and geometry metadata.",
    )
    _STATE_KEY: ClassVar[str] = "geojson"

    async def connect(self, config: ConnectionConfig) -> ConnectionHandle:
        validation = self.validate_config(config)
        if not validation.valid:
            issues = "; ".join(issue.message for issue in validation.issues)
            raise ValueError(f"invalid {self.connector_id} config: {issues}")
        handle = self._create_handle(config)
        handle._set_typed_state(_SCHEMA_CACHE_STATE_KEY, {"schema_by_dataset": {}})
        return handle

    async def disconnect(self, handle: ConnectionHandle) -> None:
        del handle

    async def health_check(self, handle: ConnectionHandle) -> HealthStatus:
        started = time.monotonic()
        try:
            await read_location_bytes(handle.config, prefixes=("X-GeoJSON-",))
            return HealthStatus(
                healthy=True,
                message="geojson readable",
                latency_ms=round((time.monotonic() - started) * 1000, 2),
            )
        except Exception as exc:
            return HealthStatus(healthy=False, message=str(exc))

    async def list_datasets(self, handle: ConnectionHandle) -> AsyncIterator[DatasetDescriptor]:
        yield DatasetDescriptor(
            dataset_id="feature_collection",
            name="feature_collection",
            description=f"GeoJSON data at {handle.config.url}",
            tags=("geojson",),
            metadata={"location": handle.config.url},
        )

    async def fetch(self, handle: ConnectionHandle, request: FetchRequest) -> FetchResult[Any]:
        import pandas as pd

        started = time.monotonic()
        payload_bytes, headers = await read_location_bytes(handle.config, prefixes=("X-GeoJSON-",))
        payload = json.loads(payload_bytes.decode("utf-8"), parse_float=_GeoJSONFloat)
        validation_error = _geojson_payload_error(payload)
        if validation_error is not None:
            raise FetchError(
                validation_error,
                connector_id=self.connector_id,
                dataset_id=request.dataset_id,
            )
        features = payload["features"]
        geometry_types: set[str] = set()
        rows: list[dict[str, Any]] = []
        for index, feature in enumerate(features):
            properties = dict(feature.get("properties") or {})
            geometry = dict(feature.get("geometry") or {})
            geometry_type = str(geometry.get("type") or "Unknown")
            geometry_types.add(geometry_type)
            rows.append(
                {
                    "feature_id": feature.get("id", index),
                    **properties,
                    "geometry_type": geometry_type,
                    "geometry": json.dumps(geometry, sort_keys=True),
                }
            )

        feature_ids = [row["feature_id"] for row in rows]
        feature_id_types = {
            str if isinstance(value, str) else int if type(value) is int else float
            for value in feature_ids
        }
        has_numeric_id = bool(feature_id_types & {int, float})
        if str in feature_id_types and has_numeric_id:
            raise FetchError(
                "unsupported_geojson_mixed_feature_id_types",
                connector_id=self.connector_id,
                dataset_id=request.dataset_id,
                request_params={
                    "feature_id_types": sorted(
                        {
                            "string" if value_type is str else "number"
                            for value_type in feature_id_types
                        }
                    )
                },
            )

        integer_ids = [value for value in feature_ids if type(value) is int]
        has_mixed_numeric_ids = feature_id_types == {int, float}
        has_rounded_float_id = any(_float_id_needs_decimal(value) for value in feature_ids)
        needs_decimal_ids = (
            has_mixed_numeric_ids
            or has_rounded_float_id
            or (
                feature_id_types == {int}
                and (
                    min(integer_ids, default=0) < _INT64_MIN
                    or max(integer_ids, default=0) > _UINT64_MAX
                    or (
                        min(integer_ids, default=0) < 0 and max(integer_ids, default=0) > _INT64_MAX
                    )
                )
            )
        )
        decimal_id_profile: tuple[int, int] | None = None
        decimal_feature_ids: list[Decimal] | None = None
        if needs_decimal_ids:
            decimal_ids = _decimal_feature_ids(
                [value for value in feature_ids if type(value) is int or isinstance(value, float)]
            )
            if decimal_ids is None:
                raise FetchError(
                    "unsupported_geojson_feature_id_precision",
                    connector_id=self.connector_id,
                    dataset_id=request.dataset_id,
                    request_params={"storage_type": "parquet_decimal128"},
                )
            exact_ids, precision, scale = decimal_ids
            decimal_feature_ids = exact_ids
            decimal_id_profile = (precision, scale)

        frame = pd.DataFrame(rows)
        if decimal_feature_ids is not None:
            frame["feature_id"] = pd.Series(
                decimal_feature_ids,
                index=frame.index,
                dtype=object,
            )
        version = content_version(
            data=payload_bytes,
            etag=headers.get("ETag"),
            last_modified=headers.get("Last-Modified"),
        )
        spatial_metadata: _SpatialMetadata = {
            "crs": _extract_crs(payload),
            "geometry_types": tuple(sorted(geometry_types)),
            "feature_count": len(rows),
            "source_location": handle.config.url,
            "content_hash": version.content_hash,
        }
        frame.attrs["spatial_metadata"] = spatial_metadata
        frame.attrs["lineage"] = {
            "source_location": handle.config.url,
            "content_hash": version.content_hash,
        }

        schema_id = make_schema_id(
            self.connector_id,
            request.dataset_id or "feature_collection",
        )
        schema_hints = (
            SchemaHints(field_types={"feature_id": SchemaType.DECIMAL})
            if decimal_id_profile is not None
            else None
        )
        schema = infer_schema(frame, schema_id=schema_id, hints=schema_hints)
        if decimal_id_profile is not None:
            precision, scale = decimal_id_profile
            schema = schema.model_copy(
                update={
                    "fields": tuple(
                        field.model_copy(update={"precision": precision, "scale": scale})
                        if field.name == "feature_id"
                        else field
                        for field in schema.fields
                    )
                }
            )
        state = handle._read_typed_state_or_default(
            _SCHEMA_CACHE_STATE_KEY, {"schema_by_dataset": {}}
        )
        schema_by_dataset = dict(state["schema_by_dataset"])
        schema_by_dataset[request.dataset_id or "feature_collection"] = {
            "schema_id": schema.schema_id,
            "version": str(schema.version),
            "fields": [
                {
                    "name": field.name,
                    "field_id": field.stable_id,
                    "data_type": field.data_type.value,
                    "nullable": field.nullable,
                    **(
                        {"precision": field.precision, "scale": field.scale}
                        if field.data_type is SchemaType.DECIMAL
                        else {}
                    ),
                }
                for field in schema.fields
            ],
            "spatial_metadata": {
                "crs": spatial_metadata["crs"],
                "geometry_types": list(spatial_metadata["geometry_types"]),
                "feature_count": spatial_metadata["feature_count"],
            },
            "lineage": {
                "source_location": handle.config.url,
                "content_hash": version.content_hash,
            },
        }
        handle._set_typed_state(_SCHEMA_CACHE_STATE_KEY, {"schema_by_dataset": schema_by_dataset})

        return FetchResult(
            data=frame,
            row_count=len(frame),
            schema_id=schema_id,
            schema_version="1.0.0",
            version=version,
            fetched_at=datetime.now(UTC),
            completeness=1.0 if rows else 0.0,
            quality_tier=QualityTier.SILVER,
            quality_flags=frozenset({"spatial_metadata_present"}),
            fetch_duration_ms=round((time.monotonic() - started) * 1000, 2),
            bytes_transferred=len(payload_bytes),
        )

    async def get_dataset_schema(
        self,
        handle: ConnectionHandle,
        dataset_id: str,
    ) -> dict[str, Any]:
        state = handle._read_typed_state_or_default(
            _SCHEMA_CACHE_STATE_KEY, {"schema_by_dataset": {}}
        )
        schema = dict(state["schema_by_dataset"]).get(dataset_id)
        if schema is not None:
            return dict(schema)
        await self.fetch(handle, FetchRequest(dataset_id=dataset_id))
        state = handle._read_typed_state_or_default(
            _SCHEMA_CACHE_STATE_KEY, {"schema_by_dataset": {}}
        )
        schema = dict(state["schema_by_dataset"]).get(dataset_id)
        return dict(schema or {"error": f"schema not available for {dataset_id}"})

    @classmethod
    def validate_config(cls, config: ConnectionConfig) -> ValidationResult:
        issues: list[ValidationIssue] = []
        if not str(config.url).strip():
            issues.append(
                ValidationIssue(
                    severity=ValidationSeverity.ERROR,
                    field="url",
                    message="url is required",
                )
            )
        elif not str(config.url).lower().endswith((".geojson", ".json")):
            issues.append(
                ValidationIssue(
                    severity=ValidationSeverity.WARNING,
                    field="url",
                    message="GeoJSON URLs usually end with .geojson or .json",
                )
            )
        return ValidationResult(
            valid=not any(i.severity == ValidationSeverity.ERROR for i in issues),
            issues=tuple(issues),
        )


__all__ = ["GeoJSONConnector"]
