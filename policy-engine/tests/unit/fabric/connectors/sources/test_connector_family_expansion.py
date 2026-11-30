from __future__ import annotations

import json
import sqlite3
from decimal import Decimal
from io import BytesIO
from pathlib import Path

import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from polisyos.fabric.connectors import contract_for_family
from polisyos.fabric.connectors.base import ConnectionConfig, FetchRequest
from polisyos.fabric.connectors.cache.store import ResultSerializer
from polisyos.fabric.connectors.profiles.registry import SourceProfileRegistry
from polisyos.fabric.connectors.registry import ConnectorRegistry
from polisyos.fabric.connectors.sources.event_stream import EventStreamConnector
from polisyos.fabric.connectors.sources.file_tabular import FileTabularConnector
from polisyos.fabric.connectors.sources.geojson import GeoJSONConnector
from polisyos.fabric.connectors.sources.graphql_api import GraphQLConnector
from polisyos.fabric.connectors.sources.object_storage import ObjectStorageConnector
from polisyos.fabric.connectors.sources.sql_query import SQLQueryConnector
from polisyos.fabric.connectors.types import FetchError


@pytest.fixture(autouse=True)
def _reset_registries():
    ConnectorRegistry.reset_instance()
    SourceProfileRegistry.reset_instance()
    yield
    ConnectorRegistry.reset_instance()
    SourceProfileRegistry.reset_instance()


@pytest.mark.parametrize(
    ("family", "connector_id"),
    [
        ("files", "files.tabular"),
        ("object_storage", "object_storage.blob"),
        ("sql", "sql.query"),
        ("graphql", "graphql.api"),
        ("geojson", "geojson.features"),
        ("stream", "stream.jsonl"),
    ],
)
def test_family_contracts_align_with_registry_and_profiles(family: str, connector_id: str):
    registry = ConnectorRegistry.get_instance()
    profiles = SourceProfileRegistry.get_instance()

    assert registry.has(connector_id)
    assert profiles.list_by_family(family)

    connector = registry.get(connector_id)
    contract = contract_for_family(family)
    for capability in contract.required_capabilities:
        assert connector.capabilities & capability


@pytest.mark.asyncio
async def test_file_tabular_connector_fetches_csv_and_introspects_schema(tmp_path: Path):
    csv_path = tmp_path / "sample.csv"
    csv_path.write_text("country,value\nUA,1\nDE,2\n", encoding="utf-8")

    connector = FileTabularConnector()
    handle = await connector.connect(
        ConnectionConfig(url=str(csv_path), headers={"X-File-Format": "csv"})
    )
    result = await connector.fetch(handle, FetchRequest(dataset_id="sample"))
    schema = await connector.get_dataset_schema(handle, "sample")
    await connector.disconnect(handle)

    assert result.row_count == 2
    assert schema["schema_id"] == "files.tabular.sample"
    assert schema["format"] == "csv"


@pytest.mark.asyncio
async def test_object_storage_connector_preserves_provider_metadata(tmp_path: Path):
    csv_path = tmp_path / "object.csv"
    csv_path.write_text("id,value\n1,10\n", encoding="utf-8")
    url = csv_path.as_uri()

    connector = ObjectStorageConnector()
    handle = await connector.connect(ConnectionConfig(url=url, headers={"X-File-Format": "csv"}))
    result = await connector.fetch(handle, FetchRequest(dataset_id="object"))
    schema = await connector.get_dataset_schema(handle, "object")
    await connector.disconnect(handle)

    assert result.row_count == 1
    assert result.data.attrs["lineage"]["provider"] == "file"
    assert schema["provider"] == "file"
    assert schema["object_key"].endswith("object.csv")


@pytest.mark.asyncio
async def test_sql_query_connector_fetches_sqlite_and_lists_tables(tmp_path: Path):
    db_path = tmp_path / "demo.sqlite"
    conn = sqlite3.connect(db_path)
    try:
        conn.execute("CREATE TABLE demo_table (id INTEGER, value TEXT)")
        conn.executemany("INSERT INTO demo_table VALUES (?, ?)", [(1, "a"), (2, "b")])
        conn.commit()
    finally:
        conn.close()

    connector = SQLQueryConnector()
    handle = await connector.connect(
        ConnectionConfig(
            url=f"sqlite:///{db_path}",
            headers={"X-SQL-Table": "demo_table"},
        )
    )
    datasets = [dataset async for dataset in connector.list_datasets(handle)]
    result = await connector.fetch(handle, FetchRequest(dataset_id="demo_table"))
    schema = await connector.get_dataset_schema(handle, "demo_table")
    await connector.disconnect(handle)

    assert any(dataset.dataset_id == "demo_table" for dataset in datasets)
    assert result.row_count == 2
    assert schema["table"] == "demo_table"


@pytest.mark.asyncio
async def test_graphql_connector_fetches_query_and_introspects_schema(unused_tcp_port: int):
    import aiohttp.web

    async def handler(request):
        body = await request.json()
        assert "query" in body
        return aiohttp.web.json_response(
            {"data": {"items": [{"id": "a", "value": 1}, {"id": "b", "value": 2}]}}
        )

    app = aiohttp.web.Application()
    app.router.add_post("/graphql", handler)
    runner = aiohttp.web.AppRunner(app)
    await runner.setup()
    site = aiohttp.web.TCPSite(runner, "127.0.0.1", unused_tcp_port)
    await site.start()

    connector = GraphQLConnector()
    handle = await connector.connect(
        ConnectionConfig(
            url=f"http://127.0.0.1:{unused_tcp_port}/graphql",
            headers={
                "X-GraphQL-Query": "query Demo { items { id value } }",
                "X-GraphQL-DataPath": "data.items",
            },
        )
    )
    try:
        result = await connector.fetch(handle, FetchRequest(dataset_id="demo"))
        schema = await connector.get_dataset_schema(handle, "demo")
    finally:
        await connector.disconnect(handle)
        await runner.cleanup()

    assert result.row_count == 2
    assert schema["endpoint"].endswith("/graphql")
    assert schema["fields"][0]["name"] == "id"


@pytest.mark.asyncio
async def test_geojson_connector_preserves_crs_and_lineage(tmp_path: Path):
    geojson_path = tmp_path / "sample.geojson"
    geojson_path.write_text(
        json.dumps(
            {
                "type": "FeatureCollection",
                "crs": {"type": "name", "properties": {"name": "EPSG:3857"}},
                "features": [
                    {
                        "type": "Feature",
                        "id": "f1",
                        "properties": {"name": "Kyiv"},
                        "geometry": {"type": "Point", "coordinates": [30.52, 50.45]},
                    }
                ],
            }
        ),
        encoding="utf-8",
    )

    connector = GeoJSONConnector()
    handle = await connector.connect(ConnectionConfig(url=geojson_path.as_uri()))
    result = await connector.fetch(handle, FetchRequest(dataset_id="feature_collection"))
    schema = await connector.get_dataset_schema(handle, "feature_collection")
    await connector.disconnect(handle)

    assert result.row_count == 1
    assert result.data.iloc[0]["feature_id"] == "f1"
    assert result.data.iloc[0]["name"] == "Kyiv"
    assert result.data.iloc[0]["geometry_type"] == "Point"
    assert result.data.iloc[0]["geometry"] == '{"coordinates": [30.52, 50.45], "type": "Point"}'
    assert result.data.attrs["spatial_metadata"]["crs"] == "EPSG:3857"
    assert schema["spatial_metadata"]["geometry_types"] == ["Point"]
    assert schema["lineage"]["source_location"].endswith("sample.geojson")


@pytest.mark.asyncio
async def test_geojson_mixed_numeric_ids_roundtrip_exactly_through_parquet(tmp_path: Path):
    geojson_path = tmp_path / "numeric-ids.geojson"
    geojson_path.write_text(
        json.dumps(
            {
                "type": "FeatureCollection",
                "features": [
                    {
                        "type": "Feature",
                        "id": 9007199254740993,
                        "properties": {},
                        "geometry": {"type": "Point", "coordinates": [1, 2]},
                    },
                    {
                        "type": "Feature",
                        "id": 0.5,
                        "properties": {},
                        "geometry": {"type": "Point", "coordinates": [3, 4]},
                    },
                    {
                        "type": "Feature",
                        "id": "HIGH_PRECISION_ID",
                        "properties": {},
                        "geometry": {"type": "Point", "coordinates": [5, 6]},
                    },
                ],
            }
        ),
        encoding="utf-8",
    )
    payload_text = geojson_path.read_text(encoding="utf-8").replace(
        '"id": "HIGH_PRECISION_ID"',
        '"id": 0.123456789012345678901',
    )
    geojson_path.write_text(payload_text, encoding="utf-8")

    connector = GeoJSONConnector()
    handle = await connector.connect(ConnectionConfig(url=geojson_path.as_uri()))
    try:
        result = await connector.fetch(handle, FetchRequest(dataset_id="feature_collection"))
        schema = await connector.get_dataset_schema(handle, "feature_collection")

        serialized, media_type = ResultSerializer.serialize(result)
        restored = ResultSerializer.deserialize(serialized)
    finally:
        await connector.disconnect(handle)

    expected_ids = [
        Decimal("9007199254740993"),
        Decimal("0.5"),
        Decimal("0.123456789012345678901"),
    ]
    assert media_type.endswith("application/parquet")
    envelope_length = int.from_bytes(serialized[:4], "big")
    parquet_schema = pq.read_schema(BytesIO(serialized[4 + envelope_length :]))
    assert parquet_schema.field("feature_id").type == pa.decimal128(37, 21)
    assert result.data["feature_id"].tolist() == expected_ids
    assert restored.data["feature_id"].tolist() == expected_ids
    assert all(type(value) is Decimal for value in restored.data["feature_id"])
    id_schema = next(field for field in schema["fields"] if field["name"] == "feature_id")
    assert {
        key: id_schema[key] for key in ("name", "data_type", "nullable", "precision", "scale")
    } == {
        "name": "feature_id",
        "data_type": "decimal",
        "nullable": False,
        "precision": 37,
        "scale": 21,
    }
    assert id_schema["field_id"]


@pytest.mark.asyncio
async def test_geojson_rounded_fractional_id_uses_exact_parquet_decimal(tmp_path: Path):
    geojson_path = tmp_path / "fractional-id.geojson"
    geojson_path.write_text(
        '{"type":"FeatureCollection","features":[{"type":"Feature",'
        '"id":9007199254740993.25,"properties":{},"geometry":{"type":"Point",'
        '"coordinates":[1,2]}}]}',
        encoding="utf-8",
    )

    connector = GeoJSONConnector()
    handle = await connector.connect(ConnectionConfig(url=geojson_path.as_uri()))
    try:
        result = await connector.fetch(handle, FetchRequest(dataset_id="feature_collection"))
        schema = await connector.get_dataset_schema(handle, "feature_collection")
        serialized, _ = ResultSerializer.serialize(result)
        restored = ResultSerializer.deserialize(serialized)
    finally:
        await connector.disconnect(handle)

    expected_id = Decimal("9007199254740993.25")
    envelope_length = int.from_bytes(serialized[:4], "big")
    parquet_schema = pq.read_schema(BytesIO(serialized[4 + envelope_length :]))
    assert parquet_schema.field("feature_id").type == pa.decimal128(18, 2)
    assert result.data.iloc[0]["feature_id"] == expected_id
    assert type(restored.data.iloc[0]["feature_id"]) is Decimal
    assert restored.data.iloc[0]["feature_id"] == expected_id
    id_schema = next(field for field in schema["fields"] if field["name"] == "feature_id")
    assert (id_schema["data_type"], id_schema["precision"], id_schema["scale"]) == (
        "decimal",
        18,
        2,
    )


@pytest.mark.parametrize(
    ("feature_ids", "expected_type"),
    [(["source-a", "source-b"], str), ([11, 12], int), ([0.5, 1.5], float)],
)
@pytest.mark.asyncio
async def test_geojson_homogeneous_ids_keep_native_type_through_parquet(
    tmp_path: Path,
    feature_ids: list[str | int | float],
    expected_type: type[object],
):
    geojson_path = tmp_path / "homogeneous-ids.geojson"
    geojson_path.write_text(
        json.dumps(
            {
                "type": "FeatureCollection",
                "features": [
                    {
                        "type": "Feature",
                        "id": feature_id,
                        "properties": {},
                        "geometry": {"type": "Point", "coordinates": [index, index]},
                    }
                    for index, feature_id in enumerate(feature_ids)
                ],
            }
        ),
        encoding="utf-8",
    )

    connector = GeoJSONConnector()
    handle = await connector.connect(ConnectionConfig(url=geojson_path.as_uri()))
    try:
        result = await connector.fetch(handle, FetchRequest(dataset_id="feature_collection"))
        serialized, _ = ResultSerializer.serialize(result)
        restored = ResultSerializer.deserialize(serialized)
    finally:
        await connector.disconnect(handle)

    restored_ids = restored.data["feature_id"].tolist()
    assert restored_ids == feature_ids
    assert all(type(value) is expected_type for value in restored_ids)


@pytest.mark.parametrize(
    ("feature_ids", "error_code"),
    [
        (["source-id", 42], "unsupported_geojson_mixed_feature_id_types"),
        ([10**38, 0.5], "unsupported_geojson_feature_id_precision"),
        ([10**38], "unsupported_geojson_feature_id_precision"),
        ([1, 1e-39], "unsupported_geojson_feature_id_precision"),
    ],
)
@pytest.mark.asyncio
async def test_geojson_rejects_feature_id_profiles_not_preservable_in_parquet(
    tmp_path: Path,
    feature_ids: list[str | int | float],
    error_code: str,
):
    geojson_path = tmp_path / "unsupported-numeric-ids.geojson"
    geojson_path.write_text(
        json.dumps(
            {
                "type": "FeatureCollection",
                "features": [
                    {
                        "type": "Feature",
                        "id": feature_id,
                        "properties": {},
                        "geometry": {"type": "Point", "coordinates": [index, index]},
                    }
                    for index, feature_id in enumerate(feature_ids)
                ],
            }
        ),
        encoding="utf-8",
    )

    connector = GeoJSONConnector()
    handle = await connector.connect(ConnectionConfig(url=geojson_path.as_uri()))
    try:
        with pytest.raises(FetchError, match=error_code):
            await connector.fetch(handle, FetchRequest(dataset_id="feature_collection"))
    finally:
        await connector.disconnect(handle)


@pytest.mark.parametrize("reserved_property", ["feature_id", "geometry_type", "geometry"])
@pytest.mark.asyncio
async def test_geojson_rejects_source_properties_that_collide_with_output_fields(
    tmp_path: Path, reserved_property: str
):
    geojson_path = tmp_path / "collision.geojson"
    geojson_path.write_text(
        json.dumps(
            {
                "type": "FeatureCollection",
                "features": [
                    {
                        "type": "Feature",
                        "id": "source-feature-1",
                        "properties": {reserved_property: "source-value"},
                        "geometry": {"type": "Point", "coordinates": [1, 2]},
                    }
                ],
            }
        ),
        encoding="utf-8",
    )

    connector = GeoJSONConnector()
    handle = await connector.connect(ConnectionConfig(url=geojson_path.as_uri()))
    try:
        with pytest.raises(FetchError, match="reserved_output_field") as exc_info:
            await connector.fetch(handle, FetchRequest(dataset_id="feature_collection"))
    finally:
        await connector.disconnect(handle)

    assert reserved_property in str(exc_info.value)


@pytest.mark.parametrize(
    "payload",
    [
        {
            "type": "NotACollection",
            "features": [
                {
                    "type": "NotAFeature",
                    "id": "source-feature-1",
                    "properties": {"feature_id": "overridden"},
                    "geometry": {"type": "Point", "coordinates": ["bad"]},
                }
            ],
        },
        {
            "type": "FeatureCollection",
            "features": [
                {
                    "type": "NotAFeature",
                    "id": "feature-1",
                    "properties": {},
                    "geometry": {"type": "Point", "coordinates": [1, 2]},
                }
            ],
        },
        {
            "type": "FeatureCollection",
            "features": [
                {
                    "type": "Feature",
                    "id": "feature-1",
                    "properties": {},
                    "geometry": {"type": "Point", "coordinates": ["bad"]},
                }
            ],
        },
        {
            "type": "FeatureCollection",
            "features": [
                {
                    "type": "Feature",
                    "properties": {},
                    "geometry": {"type": [], "coordinates": []},
                }
            ],
        },
    ],
)
@pytest.mark.asyncio
async def test_geojson_rejects_invalid_structure_and_coordinates(
    tmp_path: Path, payload: dict[str, object]
):
    geojson_path = tmp_path / "invalid.geojson"
    geojson_path.write_text(json.dumps(payload), encoding="utf-8")

    connector = GeoJSONConnector()
    handle = await connector.connect(ConnectionConfig(url=geojson_path.as_uri()))
    try:
        with pytest.raises(FetchError, match="invalid_geojson"):
            await connector.fetch(handle, FetchRequest(dataset_id="feature_collection"))
    finally:
        await connector.disconnect(handle)


@pytest.mark.asyncio
async def test_event_stream_connector_streams_messages_and_schema(tmp_path: Path):
    stream_path = tmp_path / "events.jsonl"
    stream_path.write_text(
        "\n".join(
            [
                json.dumps({"_message_id": "message-1", "kind": "created", "value": 1}),
                json.dumps({"_message_id": "message-2", "kind": "updated", "value": 2}),
                json.dumps({"_message_id": "message-3", "kind": "deleted", "value": 3}),
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    connector = EventStreamConnector()
    handle = await connector.connect(
        ConnectionConfig(
            url=stream_path.as_uri(),
            headers={"X-Stream-ChunkSize": "2", "X-Stream-Topic": "audit-events"},
        )
    )
    chunks = [
        chunk
        async for chunk in connector.fetch_stream(handle, FetchRequest(dataset_id="audit-events"))
    ]
    result = await connector.fetch(handle, FetchRequest(dataset_id="audit-events"))
    schema = await connector.get_dataset_schema(handle, "audit-events")
    await connector.disconnect(handle)

    assert len(chunks) == 2
    assert chunks[0].row_count == 2
    assert result.row_count == 3
    assert schema["subject_or_topic"] == "audit-events"
    assert len(schema["message_ids"]) == 3
