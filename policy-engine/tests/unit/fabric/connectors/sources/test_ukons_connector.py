from __future__ import annotations

import asyncio
import json

import pytest

from polisyos.fabric.connectors.base import ConnectionConfig, FetchRequest
from polisyos.fabric.connectors.sources.ukons import UKONSConnector
from polisyos.fabric.connectors.types import FetchError
from polisyos.fabric.quality.safety import UnsafePathSegmentError


def _run(coro):
    return asyncio.run(coro)


def test_ukons_catalog_and_health_use_documented_datasets_route(monkeypatch) -> None:
    connector = UKONSConnector()
    payload = {"items": [{"id": "cpih01", "title": "CPIH"}]}
    calls: list[tuple[str, dict[str, str]]] = []

    async def fake_request(self, handle, url, *, params, connector_id=None):
        del self, handle
        assert connector_id is None
        calls.append((url, dict(params)))
        return payload, {}, json.dumps(payload).encode()

    monkeypatch.setattr(UKONSConnector, "_resilient_request_json", fake_request)

    async def exercise():
        handle = await connector.connect(ConnectionConfig(url=UKONSConnector._BASE_URL))
        datasets = [item async for item in connector.list_datasets(handle)]
        health = await connector.health_check(handle)
        await connector.disconnect(handle)
        return datasets, health

    datasets, health = _run(exercise())
    assert [item.dataset_id for item in datasets] == ["cpih01"]
    assert health.healthy
    assert calls == [
        ("https://api.beta.ons.gov.uk/v1/datasets", {"limit": "50"}),
        ("https://api.beta.ons.gov.uk/v1/datasets", {"limit": "1"}),
    ]


def test_ukons_fetch_uses_documented_edition_version_path_and_keeps_query_filters(
    monkeypatch,
) -> None:
    connector = UKONSConnector()
    payload = {
        "observations": [
            {"observation": "2.5", "dimensions": {"time": "2024", "geography": "K02000001"}}
        ]
    }
    calls: list[tuple[str, dict[str, str]]] = []

    async def fake_request(self, handle, url, *, params, connector_id=None):
        del self, handle
        assert connector_id is None
        calls.append((url, dict(params)))
        return payload, {}, json.dumps(payload).encode()

    monkeypatch.setattr(UKONSConnector, "_resilient_request_json", fake_request)

    async def exercise():
        handle = await connector.connect(ConnectionConfig(url=UKONSConnector._BASE_URL))
        result = await connector.fetch(
            handle,
            FetchRequest(
                dataset_id="cpih01",
                filters=(
                    ("edition", ("time-series",)),
                    ("version", ("1",)),
                    ("geography", ("K02000001",)),
                ),
            ),
        )
        await connector.disconnect(handle)
        return result

    result = _run(exercise())
    assert result.row_count == 1
    assert result.data.iloc[0]["observation"] == 2.5
    assert calls == [
        (
            "https://api.beta.ons.gov.uk/v1/datasets/cpih01/editions/time-series/versions/1/observations",
            {"geography": "K02000001"},
        )
    ]


@pytest.mark.parametrize(
    "filters",
    [
        (),
        (("edition", ("time-series",)),),
        (("version", ("1",)),),
        (("edition", ("time-series", "quarterly")), ("version", ("1",))),
        (("edition", ("time-series",)), ("edition", ("quarterly",)), ("version", ("1",))),
        (("edition", ("time-series",)), ("version", ("1",)), ("version", ("2",))),
    ],
)
def test_ukons_fetch_requires_exactly_one_edition_and_version_before_transport(
    monkeypatch, filters
) -> None:
    connector = UKONSConnector()
    calls: list[str] = []

    async def fake_request(self, handle, url, *, params, connector_id=None):
        del self, handle, params, connector_id
        calls.append(url)
        raise AssertionError("transport must not run for unresolved route segments")

    monkeypatch.setattr(UKONSConnector, "_resilient_request_json", fake_request)

    async def exercise():
        handle = await connector.connect(ConnectionConfig(url=UKONSConnector._BASE_URL))
        with pytest.raises(FetchError, match="exactly one edition and one version"):
            await connector.fetch(handle, FetchRequest(dataset_id="cpih01", filters=filters))
        await connector.disconnect(handle)

    _run(exercise())
    assert calls == []


def test_ukons_fetch_rejects_path_segments_before_transport(monkeypatch) -> None:
    connector = UKONSConnector()
    calls: list[str] = []

    async def fake_request(self, handle, url, *, params, connector_id=None):
        del self, handle, params, connector_id
        calls.append(url)
        raise AssertionError("transport must not run for an unsafe path segment")

    monkeypatch.setattr(UKONSConnector, "_resilient_request_json", fake_request)

    async def exercise():
        handle = await connector.connect(ConnectionConfig(url=UKONSConnector._BASE_URL))
        with pytest.raises(UnsafePathSegmentError):
            await connector.fetch(
                handle,
                FetchRequest(
                    dataset_id="cpih01",
                    filters=(("edition", ("../time-series",)), ("version", ("1",))),
                ),
            )
        await connector.disconnect(handle)

    _run(exercise())
    assert calls == []
