"""Exercise shared HTTP dates through the three distinct version policies."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import pytest

import polisyos.fabric.connectors._http_date as _http_date
from polisyos.fabric.connectors.base import ConnectionConfig, ConnectionHandle, FetchRequest
from polisyos.fabric.connectors.reference import rest_json, sdmx
from polisyos.fabric.connectors.sources import http_common
from polisyos.ir.connectors import VersionStrategy

_DATE = "Thu, 29 Feb 2024 01:02:03 +0530"
_FETCHED = datetime(2024, 3, 1, tzinfo=UTC)


@pytest.mark.parametrize(
    ("header", "etag", "expected_time"),
    [
        (None, None, None),
        ("", None, None),
        ("not-a-date", None, None),
        ("Thu, 29 Feb 2023 00:00:00 GMT", None, None),
        ("Thu, 29 Feb 2024 01:02:03 -0000", None, "2024-02-29T01:02:03+00:00"),
        (_DATE, None, "2024-02-29T01:02:03+05:30"),
        (_DATE, "revision", "2024-02-29T01:02:03+05:30"),
        ("invalid", "revision", None),
    ],
)
@pytest.mark.asyncio
async def test_version_preserves_source_and_fetch_time(
    header: str | None, etag: str | None, expected_time: str | None, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[str | None] = []
    parse = _http_date.parse_http_datetime

    def observe(value: str | None) -> datetime | None:
        calls.append(value)
        return parse(value)

    monkeypatch.setattr(_http_date, "parse_http_datetime", observe)
    response_headers = {}
    if header is not None:
        response_headers["Last-Modified"] = header
    if etag is not None:
        response_headers["ETag"] = etag

    class LocalSDMX(sdmx.SDMXConnector):
        async def _request_json(
            self, handle: ConnectionHandle, url: str, *, headers: dict[str, str]
        ) -> tuple[dict[str, Any], dict[str, str], int]:
            return {"_raw": b"empty", "dataSets": []}, response_headers, 5

    connector = LocalSDMX()
    handle = await connector.connect(ConnectionConfig(url="https://fixture.invalid"))
    try:
        result = await connector.fetch(handle, FetchRequest(dataset_id="local"))
    finally:
        await connector.disconnect(handle)

    assert calls == ([header] if header and not etag else [])
    calls.clear()
    digest = result.version.content_hash
    assert digest
    rest = rest_json.GenericRESTConnector()._build_version(
        content_hash=digest, etag=etag, last_modified=header, fetched_at=_FETCHED
    )
    assert calls == ([] if etag else [header])
    calls.clear()
    common, source_time = http_common.build_data_version(
        content_hash=digest, etag=etag, last_modified=header, fetched_at=_FETCHED
    )
    assert calls == [header]
    assert rest == common
    assert (source_time.isoformat() if source_time else None) == expected_time
    assert rest.timestamp == (_FETCHED if etag or source_time is None else source_time)
    expected_strategy = (
        VersionStrategy.ETAG
        if etag
        else VersionStrategy.TIMESTAMP
        if expected_time
        else VersionStrategy.CONTENT_HASH
    )
    assert rest.strategy == expected_strategy
    assert rest.value == (etag or expected_time or digest)
    if header and not etag and not expected_time:
        assert result.version.strategy == VersionStrategy.TIMESTAMP
        assert result.version.value == header
    else:
        assert result.version.strategy == rest.strategy
        assert result.version.value == rest.value


def test_connector_modules_do_not_reexport_the_parser() -> None:
    for module in (rest_json, sdmx, http_common):
        assert not hasattr(module, "parse_http_datetime")
        assert not hasattr(module, "_parse_http_datetime")
    assert "parse_http_datetime" not in http_common.__all__
