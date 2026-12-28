"""Pagewise REST acquisition preserves scope and exposes incomplete source authority."""

from __future__ import annotations

import asyncio
import hashlib
import json
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest
from aiohttp import web

import polisyos.fabric.connectors.reference.rest_json as rest_json
from polisyos.core.contracts import StreamCheckpoint
from polisyos.fabric.connectors.base import ConnectionConfig, ConnectionHandle, FetchRequest
from polisyos.fabric.connectors.http_limits import HTTPBodyLimitExceededError
from polisyos.fabric.connectors.reference.rest_json import (
    RESTPageCheckpoint,
    bind_rest_physical_attempt_authorizers,
    rest_connection_scope_fingerprint,
    verify_rest_page_chunk,
)
from polisyos.fabric.connectors.sources.rest_json import RestJsonConnector
from polisyos.fabric.connectors.types import FetchError
from polisyos.fabric.data_plane.streaming import iter_record_batches


@asynccontextmanager
async def _endpoint(
    handler: Callable[[web.Request], Awaitable[web.StreamResponse]],
    *,
    headers: dict[str, str],
    max_retries: int = 1,
) -> AsyncIterator[tuple[RestJsonConnector, ConnectionHandle]]:
    app = web.Application()
    app.router.add_get("/records", handler)
    runner = web.AppRunner(app)
    await runner.setup()
    try:
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        connector = RestJsonConnector()
        handle = await connector.connect(
            ConnectionConfig(
                url=f"http://127.0.0.1:{runner.addresses[0][1]}/records",
                headers=headers,
                max_retries=max_retries,
                retry_delay_seconds=0,
            )
        )
        try:
            yield connector, handle
        finally:
            await connector.disconnect(handle)
    finally:
        await runner.cleanup()


@pytest.mark.asyncio
async def test_cursor_pages_reach_consumer_before_end_and_empty_page_continues() -> None:
    seen: list[str | None] = []
    first_rows = [{"id": 1, "wide": "x" * 200}, {"id": 2}]
    last_rows = [{"id": 2}, {"id": 3}]
    responses = {
        None: {"data": first_rows, "next_cursor": "next-a"},
        "next-a": {"data": [], "next_cursor": "next-b"},
        "next-b": {"data": last_rows, "next_cursor": None},
    }

    async def handler(request: web.Request) -> web.StreamResponse:
        token = request.query.get("next_cursor")
        seen.append(token)
        return web.json_response(responses[token], headers={"X-Release": "v1"})

    headers = {
        "X-REST-Pagination": "cursor",
        "X-REST-PageSize": "2",
        "X-REST-SnapshotHeader": "X-Release",
    }
    async with _endpoint(handler, headers=headers) as (connector, handle):
        request = FetchRequest(dataset_id="dataset", page_size=2)
        stream = connector.fetch_stream(handle, request)
        first = await anext(stream)
        assert seen == [None]
        assert first.data == first_rows and not first.is_last
        checkpoint = RESTPageCheckpoint.model_validate_json(first.resume_token)
        assert (
            verify_rest_page_chunk(
                first,
                connector_id=connector.connector_id,
                connection_scope=rest_connection_scope_fingerprint(handle.config),
                query_key=request.query_key,
            )
            == checkpoint
        )
        assert checkpoint.snapshot == "v1"
        assert checkpoint.source_completeness == "not_established"
        assert checkpoint.attempt_admission == "not_established"
        assert (
            checkpoint.payload_sha256
            == hashlib.sha256(json.dumps(responses[None]).encode()).hexdigest()
        )
        batches = [batch async for batch in iter_record_batches(first.data, batch_size=1)]
        assert batches == [[first_rows[0]], [first_rows[1]]]
        with pytest.raises(FetchError, match="checksum or transport markers differ"):
            verify_rest_page_chunk(
                replace(first, data=[{"id": 1, "wide": "altered"}, first_rows[1]])
            )
        with pytest.raises(FetchError, match="checksum or transport markers differ"):
            verify_rest_page_chunk(replace(first, resume_token=None))
        with pytest.raises(FetchError, match="checksum or transport markers differ"):
            verify_rest_page_chunk(replace(first, is_last=True))
        with pytest.raises(FetchError, match="checksum or transport markers differ"):
            verify_rest_page_chunk(replace(first, data=list(reversed(first.data))))
        with pytest.raises(FetchError, match="checksum or transport markers differ"):
            verify_rest_page_chunk(first, query_key=FetchRequest(dataset_id="other").query_key)
        changed_chain = checkpoint.model_copy(update={"chain_sha256": "f" * 64})
        with pytest.raises(FetchError, match="checksum or transport markers differ"):
            verify_rest_page_chunk(replace(first, resume_token=changed_chain.model_dump_json()))
        await stream.aclose()
        suffix = [
            chunk
            async for chunk in connector.fetch_stream(
                handle, request.with_pagination(page_token=first.resume_token)
            )
        ]
        assert seen == [None, "next-a", "next-b"]
        assert [chunk.data for chunk in suffix] == [[], last_rows]
        assert not suffix[0].is_last and suffix[-1].is_last
        assert suffix[-1].total_chunks == 3
        middle = verify_rest_page_chunk(suffix[0], previous=checkpoint)
        verify_rest_page_chunk(suffix[1], previous=middle)
        with pytest.raises(FetchError, match="checksum or transport markers differ"):
            verify_rest_page_chunk(suffix[0])
        with pytest.raises(FetchError, match="checksum or transport markers differ"):
            verify_rest_page_chunk(suffix[1], previous=checkpoint)
        # A duplicate key is retained until a source-owned identity rule is available.
        assert [r["id"] for r in first.data + suffix[-1].data] == [1, 2, 2, 3]
        end = RESTPageCheckpoint.model_validate_json(suffix[-1].resume_token)
        assert end.pages_seen == 3 and end.rows_seen == 4 and end.terminal
        assert end.source_completeness == "not_established"
        assert end.chain_sha256 != checkpoint.chain_sha256
        with pytest.raises(FetchError, match="cannot establish currentness"):
            async for _ in connector.fetch_stream(
                handle, request.with_pagination(page_token=suffix[-1].resume_token)
            ):
                pass
        with pytest.raises(FetchError, match="not a complete materialized fetch"):
            await connector.fetch(handle, request.with_pagination(page_token=first.resume_token))
        before = len(seen)
        with pytest.raises(FetchError, match="source scope or snapshot"):
            async for _ in connector.fetch_stream(
                handle, FetchRequest(dataset_id="other", page_size=2, page_token=first.resume_token)
            ):
                pass
        assert len(seen) == before


@pytest.mark.asyncio
async def test_snapshot_change_refuses_page_and_checkpoint_rewind_replays_same_position() -> None:
    version = "v1"
    seen: list[int] = []

    async def handler(request: web.Request) -> web.StreamResponse:
        page = int(request.query["page"])
        seen.append(page)
        return web.json_response({"data": [{"id": page}]}, headers={"X-Release": version})

    async with _endpoint(
        handler, headers={"X-REST-PageSize": "1", "X-REST-SnapshotHeader": "X-Release"}
    ) as (connector, handle):
        stream = connector.fetch_stream(handle, FetchRequest(dataset_id="dataset"))
        first = await anext(stream)
        second = await anext(stream)
        checkpoint = StreamCheckpoint(
            checkpoint_id="one",
            stream_id="s",
            connector_id=connector.connector_id,
            dataset_id="dataset",
            partition_key="default",
            offset=first.chunk_index,
            resume_token=first.resume_token,
            created_at=datetime.now(UTC),
        )
        with pytest.raises(FetchError, match="belongs to another source"):
            await connector.rewind_stream(
                handle, checkpoint.model_copy(update={"dataset_id": "other"})
            )
        await connector.rewind_stream(handle, checkpoint)
        replayed = await anext(stream)
        assert replayed.data == second.data and replayed.chunk_index == second.chunk_index
        assert seen == [1, 2, 2]
        version = "v2"
        with pytest.raises(FetchError, match="snapshot is missing or changed"):
            await anext(stream)
        assert seen == [1, 2, 2, 3]


@pytest.mark.asyncio
async def test_unversioned_source_cannot_resume_and_incomplete_marker_remains_explicit() -> None:
    async def handler(request: web.Request) -> web.StreamResponse:
        return web.json_response({"data": [{"id": 1}]})

    async with _endpoint(handler, headers={"X-REST-PageSize": "2"}) as (connector, handle):
        request = FetchRequest(dataset_id="dataset")
        result = await connector.fetch(handle, request)
        assert result.quality_flags == {"source_completeness_not_established"}
        assert result.completeness == 0.0 and not result.is_complete
        stream = connector.fetch_stream(handle, request)
        first = await anext(stream)
        await stream.aclose()
        with pytest.raises(FetchError, match="source scope or snapshot"):
            async for _ in connector.fetch_stream(
                handle, request.with_pagination(page_token=first.resume_token)
            ):
                pass


@pytest.mark.asyncio
async def test_oversized_page_can_resume_with_larger_explicit_capacity() -> None:
    calls: list[int] = []

    async def handler(request: web.Request) -> web.StreamResponse:
        number = int(request.query["page"])
        calls.append(number)
        rows = (
            [{"id": 1}] if number == 1 else ([{"id": 2, "wide": "x" * 6000}] if number == 2 else [])
        )
        return web.json_response({"data": rows}, headers={"X-Release": "v1"})

    headers = {
        "X-REST-PageSize": "1",
        "X-REST-SnapshotHeader": "X-Release",
        "X-REST-MaxJsonBytes": "2048",
    }
    async with _endpoint(handler, headers=headers) as (connector, handle):
        request = FetchRequest(dataset_id="records", retryable=True)
        stream = connector.fetch_stream(handle, request)
        first = await anext(stream)
        with pytest.raises(HTTPBodyLimitExceededError):
            await anext(stream)
        assert calls == [1, 2] and first.data == [{"id": 1}]
        checkpoint = RESTPageCheckpoint.model_validate_json(first.resume_token)
        assert checkpoint.schema_version == "fabric.rest_page_checkpoint.v2"
        assert checkpoint.source_completeness == "not_established"
        larger = replace(
            handle.config,
            headers={**dict(handle.config.headers), "X-REST-MaxJsonBytes": "8192"},
        )
        assert larger.cache_scope_fingerprint != handle.config.cache_scope_fingerprint
        assert rest_connection_scope_fingerprint(larger) == rest_connection_scope_fingerprint(
            handle.config
        )
        resumed_handle = await connector.connect(larger)
        try:
            rest = [
                chunk
                async for chunk in connector.fetch_stream(
                    resumed_handle, request.with_pagination(page_token=first.resume_token)
                )
            ]
            assert [row["id"] for chunk in rest for row in chunk.data] == [2]
            assert calls == [1, 2, 2, 3]
            verify_rest_page_chunk(rest[0], previous=checkpoint)
        finally:
            await connector.disconnect(resumed_handle)


@pytest.mark.asyncio
async def test_v1_checkpoint_retains_its_exact_connection_scope_on_resume() -> None:
    async def handler(request: web.Request) -> web.StreamResponse:
        number = int(request.query["page"])
        rows = [{"id": number}] if number < 3 else []
        return web.json_response({"data": rows}, headers={"X-Release": "v1"})

    headers = {"X-REST-PageSize": "1", "X-REST-SnapshotHeader": "X-Release"}
    async with _endpoint(handler, headers=headers) as (connector, handle):
        request = FetchRequest(dataset_id="records")
        stream = connector.fetch_stream(handle, request)
        first = await anext(stream)
        await stream.aclose()
        old = RESTPageCheckpoint.model_validate_json(first.resume_token).model_copy(
            update={
                "schema_version": "fabric.rest_page_checkpoint.v1",
                "connection_scope": handle.config.cache_scope_fingerprint,
            }
        )
        resumed = connector.fetch_stream(
            handle, request.with_pagination(page_token=old.model_dump_json())
        )
        next_page = await anext(resumed)
        actual = verify_rest_page_chunk(next_page, previous=old)
        assert actual.schema_version == "fabric.rest_page_checkpoint.v1"
        assert next_page.data == [{"id": 2}]
        await resumed.aclose()


@pytest.mark.asyncio
async def test_rest_refuses_unbounded_body_reader_before_read() -> None:
    class Response:
        status = 200
        headers: dict[str, str] = {}
        content = None
        reads = 0

        async def read(self) -> bytes:
            self.reads += 1
            return b'{"data": []}'

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return False

    response = Response()

    class Session:
        def get(self, *_args, **_kwargs):
            return response

    connector = RestJsonConnector()
    handle = await connector.connect(ConnectionConfig(url="http://localhost"))
    with pytest.raises(FetchError, match="no incrementally bounded body reader"):
        await connector._request_page_raw(handle, Session(), handle.config.url, {})
    assert response.reads == 0


@pytest.mark.asyncio
async def test_global_attempt_budget_covers_retries_and_all_pages() -> None:
    seen: list[int] = []

    async def handler(request: web.Request) -> web.StreamResponse:
        page = int(request.query["page"])
        seen.append(page)
        if page == 2:
            return web.Response(status=503)
        return web.json_response({"data": [{"id": page}]}, headers={"X-Release": "v1"})

    headers = {
        "X-REST-PageSize": "1",
        "X-REST-MaxAttempts": "3",
        "X-REST-SnapshotHeader": "X-Release",
    }
    async with _endpoint(handler, headers=headers, max_retries=5) as (connector, handle):
        stream = connector.fetch_stream(handle, FetchRequest(dataset_id="dataset"))
        first = await anext(stream)
        assert first.data == [{"id": 1}]
        with pytest.raises(FetchError, match="attempt budget exhausted"):
            await anext(stream)
        assert seen == [1, 2, 2]
        with pytest.raises(FetchError, match="requires durable attempt admission"):
            async for _ in connector.fetch_stream(
                handle,
                FetchRequest(dataset_id="dataset", page_token=first.resume_token),
            ):
                pass
        assert seen == [1, 2, 2]


@pytest.mark.asyncio
async def test_deadline_is_shared_by_pages(monkeypatch: pytest.MonkeyPatch) -> None:
    now = [1000.0]
    clock = SimpleNamespace(time=lambda: now[0], monotonic=lambda: now[0])
    monkeypatch.setattr(rest_json, "time", clock)
    connector = RestJsonConnector()
    handle = await connector.connect(
        ConnectionConfig(
            url="http://localhost",
            headers={"X-REST-PageSize": "1", "X-REST-OperationTimeoutSeconds": "2.5"},
        )
    )
    calls: list[int] = []

    async def fake_session(_handle: ConnectionHandle) -> object:
        return object()

    async def page(
        _handle: ConnectionHandle, _session: object, _url: str, params: dict, _headers: dict
    ):
        number = int(params["page"])
        calls.append(number)
        now[0] += 1.3
        raw = json.dumps({"data": [{"id": number}]}).encode()
        return {"json": json.loads(raw), "_raw": raw, "headers": {}}, {}, len(raw)

    monkeypatch.setattr(connector, "_get_session", fake_session)
    monkeypatch.setattr(connector, "_page_request", page)
    stream = connector.fetch_stream(handle, FetchRequest(dataset_id="dataset"))
    assert (await anext(stream)).data == [{"id": 1}]
    with pytest.raises(FetchError, match="deadline exceeded"):
        await anext(stream)
    assert calls == [1, 2]


@pytest.mark.asyncio
async def test_deadline_includes_session_acquisition(monkeypatch: pytest.MonkeyPatch) -> None:
    connector = RestJsonConnector()
    handle = await connector.connect(
        ConnectionConfig(url="http://localhost", headers={"X-REST-OperationTimeoutSeconds": "0.2"})
    )
    entered = asyncio.Event()
    cancelled: list[bool] = []

    async def blocked_session(_handle: ConnectionHandle) -> object:
        entered.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cancelled.append(True)
            raise
        return object()

    monkeypatch.setattr(connector, "_get_session", blocked_session)
    with pytest.raises(FetchError, match="operation deadline exceeded"):
        await connector.fetch(handle, FetchRequest(dataset_id="records"))
    assert entered.is_set() and cancelled == [True]


@pytest.mark.asyncio
@pytest.mark.parametrize("page_size", [2, 5])
async def test_seventeen_rows_survive_partitions_and_cross_page_duplicate(page_size: int) -> None:
    expected = [{"id": i, "value": "x" * 32000 if i == 10 else str(i)} for i in range(17)]
    expected[13] = dict(expected[4])
    expected[14] = {"id": 4, "value": "second occurrence"}
    seen: list[str | None] = []

    async def handler(request: web.Request) -> web.StreamResponse:
        cursor = request.query.get("next_cursor")
        seen.append(cursor)
        if cursor == "empty":
            return web.json_response(
                {"data": [], "next_cursor": str(page_size)}, headers={"X-Release": "r1"}
            )
        start = int(cursor) if cursor else 0
        rows = expected[start : start + page_size]
        next_index = start + len(rows)
        next_cursor = str(next_index) if next_index < len(expected) else None
        # Include an empty page at the same logical boundary for either page size.
        if start == 0:
            next_cursor = "empty"
        return web.json_response(
            {"data": rows, "next_cursor": next_cursor}, headers={"X-Release": "r1"}
        )

    headers = {
        "X-REST-Pagination": "cursor",
        "X-REST-PageSize": str(page_size),
        "X-REST-SnapshotHeader": "X-Release",
    }
    async with _endpoint(handler, headers=headers) as (connector, handle):
        full = await connector.fetch(handle, FetchRequest(dataset_id="rows"))
        assert full.data == expected and not full.is_complete
        seen.clear()
        collected: list[dict[str, object]] = []
        async for chunk in connector.fetch_stream(handle, FetchRequest(dataset_id="rows")):
            if chunk.is_first:
                assert seen == [None]
            async for batch in iter_record_batches(chunk.data, batch_size=1):
                collected.extend(batch)
        assert collected == expected
        assert seen[1] == "empty"
        assert len(seen) == (len(expected) + page_size - 1) // page_size + 1


def test_invalid_budget_headers_are_rejected() -> None:
    for header, value in (("X-REST-MaxAttempts", "0"), ("X-REST-OperationTimeoutSeconds", "nan")):
        result = RestJsonConnector.validate_config(
            ConnectionConfig(url="http://localhost", headers={header: value})
        )
        assert not result.valid
        assert any(issue.field == header for issue in result.issues)


def test_internal_settings_never_become_provider_headers() -> None:
    headers = RestJsonConnector._strip_internal_headers(
        {"x-rest-PaGeSize": "2", "X-REST-DataPath": "data", "Accept": "application/json"}
    )
    assert headers == {"Accept": "application/json"}


@pytest.mark.asyncio
async def test_real_streaming_session_rewinds_to_a_bound_page() -> None:
    from polisyos.fabric.connectors.registry import ConnectorRegistry
    from polisyos.fabric.data_plane.streaming import StreamingSourceSession

    seen: list[int] = []

    async def handler(request: web.Request) -> web.StreamResponse:
        if "page" not in request.query:
            return web.Response(status=204)
        number = int(request.query["page"])
        seen.append(number)
        data = [{"id": number}] if number < 3 else []
        return web.json_response({"data": data}, headers={"X-Release": "r1"})

    async with _endpoint(
        handler, headers={"X-REST-PageSize": "1", "X-REST-SnapshotHeader": "X-Release"}
    ) as (connector, handle):
        registry = ConnectorRegistry()
        registry.register(RestJsonConnector, config=handle.config, factory=lambda: connector)
        session = await StreamingSourceSession.create(
            connector_id=connector.connector_id, dataset_id="records", registry=registry
        )
        try:
            first = await session.poll()
            assert first is not None and first.data == [{"id": 1}]
            checkpoint = session.checkpoint(chunk=first)
            second = await session.poll()
            assert second is not None and second.data == [{"id": 2}]
            await session.rewind(checkpoint)
            replayed = await session.poll()
            assert replayed is not None and replayed.data == [{"id": 2}]
            assert seen == [1, 2, 2]
        finally:
            await session.close()
            await registry.shutdown_async()


@pytest.mark.asyncio
async def test_physical_attempt_authorizer_precedes_each_network_send() -> None:
    calls: list[int] = []
    admissions: list[tuple[str, str]] = []

    async def authorize(
        attempt_id: str,
        digest: str,
        retryable: bool,
        _logical_id: str,
        operation_binding: str | None,
    ) -> None:
        assert retryable
        assert operation_binding is not None and len(operation_binding) == 64
        admissions.append((attempt_id, digest))
        if len(admissions) == 3:
            raise RuntimeError("durable budget exhausted")

    async def handler(request: web.Request) -> web.StreamResponse:
        page = int(request.query["page"])
        calls.append(page)
        if page == 2:
            return web.Response(status=503)
        return web.json_response({"data": [{"id": page}]})

    headers = {"X-REST-PageSize": "1", "Authorization": "Bearer do-not-persist"}
    async with _endpoint(handler, headers=headers, max_retries=5) as (_base, handle):
        connector = RestJsonConnector(attempt_authorizer=authorize)
        stream = connector.fetch_stream(handle, FetchRequest(dataset_id="records", retryable=True))
        assert (await anext(stream)).data == [{"id": 1}]
        with pytest.raises(FetchError, match="attempt admission failed"):
            await anext(stream)
        assert calls == [1, 2]
        assert len({identifier for identifier, _ in admissions}) == 3
        assert len({digest for _, digest in admissions}) == 2
        assert all("do-not-persist" not in digest and len(digest) == 64 for _, digest in admissions)
        await connector.disconnect(handle)


@pytest.mark.asyncio
async def test_per_call_physical_owner_admits_shared_connector_health_and_fetch() -> None:
    seen: list[str] = []
    admissions: list[tuple[str, str | None]] = []

    async def handler(_request: web.Request) -> web.StreamResponse:
        seen.append("GET")
        return web.json_response({"data": [{"id": 1}]})

    async def authorize(
        attempt_id: str,
        digest: str,
        _retryable: bool,
        _logical_id: str,
        operation_binding: str | None,
    ) -> None:
        admissions.append((attempt_id, operation_binding))
        assert len(digest) == 64

    async with _endpoint(handler, headers={}) as (_base, base_handle):
        connector = RestJsonConnector()
        handle = await connector.connect(base_handle.config)
        with bind_rest_physical_attempt_authorizers(authorize, authorize):
            health = await connector.health_check(handle)
            result = await connector.fetch(handle, FetchRequest(dataset_id="records"))
        assert health.healthy
        assert result.data == [{"id": 1}]
        assert seen == ["GET", "GET"]
        assert len(admissions) == 2
        assert admissions[0][1] is None
        assert admissions[1][1] is not None and len(admissions[1][1]) == 64
        await connector.disconnect(handle)


@pytest.mark.asyncio
@pytest.mark.parametrize("retryable", [None, True])
async def test_unknown_result_requires_explicit_retry_permission(
    retryable: bool | None, monkeypatch: pytest.MonkeyPatch
) -> None:
    connector = RestJsonConnector()
    handle = await connector.connect(
        ConnectionConfig(url="http://localhost", max_retries=2, retry_delay_seconds=0)
    )
    sends: list[int] = []

    async def fake_session(_handle: ConnectionHandle) -> object:
        return object()

    async def page(
        _handle: ConnectionHandle, _session: object, _url: str, _params: dict, _headers: dict
    ):
        sends.append(1)
        if len(sends) == 1:
            raise TimeoutError("unknown transport outcome")
        raw = b'{"data": []}'
        return {"json": {"data": []}, "_raw": raw, "headers": {}}, {}, len(raw)

    monkeypatch.setattr(connector, "_get_session", fake_session)
    monkeypatch.setattr(connector, "_page_request", page)
    request = FetchRequest(dataset_id="records", retryable=retryable)
    if retryable is None:
        with pytest.raises(FetchError, match="explicit permission"):
            await connector.fetch(handle, request)
        assert len(sends) == 1
    else:
        result = await connector.fetch(handle, request)
        assert result.data == []
        assert len(sends) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize(("retryable", "attempt_limit"), [(True, 2), (False, 5)])
async def test_shared_ledger_counts_failed_page_across_connector_restart(
    tmp_path, retryable: bool, attempt_limit: int
) -> None:
    from datetime import timedelta

    from polisyos.scientist.orchestration.engine.budget import BudgetState
    from polisyos.scientist.orchestration.engine.budget_ledger import (
        BudgetLedgerPhysicalAttemptPolicy,
        FileBudgetLedger,
    )

    calls: list[int] = []

    async def handler(request: web.Request) -> web.StreamResponse:
        number = int(request.query["page"])
        calls.append(number)
        if number == 2:
            return web.Response(status=503)
        return web.json_response({"data": [{"id": number}]}, headers={"X-Release": "v1"})

    path = tmp_path / "actual-attempts.json"
    owner = FileBudgetLedger(path)
    owner.load_or_bootstrap(BudgetState())
    async with _endpoint(
        handler,
        headers={"X-REST-PageSize": "1", "X-REST-SnapshotHeader": "X-Release"},
        max_retries=1,
    ) as (_base, handle):
        request = FetchRequest(dataset_id="records", retryable=retryable)
        policy = BudgetLedgerPhysicalAttemptPolicy(
            scope_id="source:records:run-1",
            max_attempts=attempt_limit,
            deadline_utc=datetime.now(UTC) + timedelta(minutes=2),
            scope_binding_sha256=_base.physical_operation_binding(handle, request),
        )
        first_connector = RestJsonConnector(
            attempt_authorizer=owner.physical_attempt_authorizer(policy)
        )
        stream = first_connector.fetch_stream(handle, request)
        first = await anext(stream)
        assert (
            RESTPageCheckpoint.model_validate_json(first.resume_token).attempt_admission
            == "consumer_asserted"
        )
        if retryable:
            changed = FetchRequest(dataset_id="records", retryable=True, page_size=2)
            with pytest.raises(FetchError, match="attempt admission failed"):
                await first_connector.fetch(handle, changed)
            assert calls == [1]
        with pytest.raises(FetchError):
            await anext(stream)
        assert calls == [1, 2]
        unbound = RestJsonConnector()
        with pytest.raises(FetchError, match="source scope or snapshot"):
            async for _ in unbound.fetch_stream(
                handle, request.with_pagination(page_token=first.resume_token)
            ):
                pass
        assert calls == [1, 2]
        # Reopen the durable ledger after the failed page, retaining the earlier
        # checkpoint which does not itself contain that later attempt.
        second_connector = RestJsonConnector(
            attempt_authorizer=FileBudgetLedger(path).physical_attempt_authorizer(policy)
        )
        with pytest.raises(FetchError, match="attempt admission failed"):
            async for _ in second_connector.fetch_stream(
                handle, request.with_pagination(page_token=first.resume_token)
            ):
                pass
        assert calls == [1, 2]


@pytest.mark.asyncio
async def test_connection_health_and_fetch_share_durable_attempt_budget(tmp_path) -> None:
    from datetime import timedelta

    from polisyos.scientist.orchestration.engine.budget import BudgetState
    from polisyos.scientist.orchestration.engine.budget_ledger import (
        BudgetLedgerPhysicalAttemptPolicy,
        FileBudgetLedger,
    )

    calls: list[str] = []

    async def handler(request: web.Request) -> web.StreamResponse:
        calls.append("health" if not request.query else "data")
        return web.json_response({"data": []})

    owner = FileBudgetLedger(tmp_path / "attempts.json")
    owner.load_or_bootstrap(BudgetState())
    async with _endpoint(handler, headers={}) as (_base, handle):
        request = FetchRequest(dataset_id="data")
        policy = BudgetLedgerPhysicalAttemptPolicy(
            scope_id="source:health-and-data:run-1",
            max_attempts=1,
            deadline_utc=datetime.now(UTC) + timedelta(minutes=2),
            scope_binding_sha256=_base.physical_operation_binding(handle, request),
        )
        connector = RestJsonConnector(
            attempt_authorizer=owner.physical_attempt_authorizer(policy),
            health_attempt_authorizer=owner.physical_health_attempt_authorizer(policy),
        )
        health = await connector.health_check(handle)
        assert health.healthy and calls == ["health"]
        with pytest.raises(FetchError, match="attempt admission failed"):
            await connector.fetch(handle, request)
        assert calls == ["health"]
        without_health = RestJsonConnector(
            attempt_authorizer=owner.physical_attempt_authorizer(policy)
        )
        refused_health = await without_health.health_check(handle)
        assert not refused_health.healthy and calls == ["health"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "raw",
    [b'{"data":[{"id":1,"id":2}]}', b'{"data":[{"x":NaN}]}', b'{"data":[{"x":1e999}]}'],
)
async def test_ambiguous_or_nonfinite_rows_are_not_yielded(raw: bytes) -> None:
    async def handler(_request: web.Request) -> web.StreamResponse:
        return web.Response(body=raw, content_type="application/json")

    async with _endpoint(handler, headers={}) as (connector, handle):
        stream = connector.fetch_stream(handle, FetchRequest(dataset_id="records"))
        with pytest.raises(FetchError):
            await anext(stream)


@pytest.mark.asyncio
async def test_rewind_refuses_while_page_is_in_flight() -> None:
    import asyncio

    waiting, release = asyncio.Event(), asyncio.Event()
    seen: list[int] = []

    async def handler(request: web.Request) -> web.StreamResponse:
        number = int(request.query["page"])
        seen.append(number)
        if number == 2:
            waiting.set()
            await release.wait()
        return web.json_response({"data": [{"id": number}]}, headers={"X-Release": "v1"})

    async with _endpoint(
        handler, headers={"X-REST-PageSize": "1", "X-REST-SnapshotHeader": "X-Release"}
    ) as (connector, handle):
        stream = connector.fetch_stream(handle, FetchRequest(dataset_id="records"))
        first = await anext(stream)
        checkpoint = StreamCheckpoint(
            checkpoint_id="one",
            stream_id="s",
            connector_id=connector.connector_id,
            dataset_id="records",
            partition_key="default",
            offset=first.chunk_index,
            resume_token=first.resume_token,
            created_at=datetime.now(UTC),
        )
        pending = asyncio.create_task(anext(stream))
        try:
            await asyncio.wait_for(waiting.wait(), timeout=5)
            with pytest.raises(FetchError, match="reading; rewind was not applied"):
                await connector.rewind_stream(handle, checkpoint)
        finally:
            release.set()
        second = await pending
        assert second.data == [{"id": 2}]
        assert seen == [1, 2]
        await stream.aclose()


@pytest.mark.asyncio
async def test_request_scope_change_refuses_current_and_resumed_stream() -> None:
    from polisyos.core.security.tenant_context import tenant_scope

    calls: list[int] = []

    async def handler(request: web.Request) -> web.StreamResponse:
        page = int(request.query["page"])
        calls.append(page)
        return web.json_response({"data": [{"id": page}]}, headers={"X-Release": "v1"})

    async with _endpoint(
        handler, headers={"X-REST-PageSize": "1", "X-REST-SnapshotHeader": "X-Release"}
    ) as (connector, handle):
        request = FetchRequest(dataset_id="data")
        with tenant_scope(None, tenant_id="a", cell_id="cell-1"):
            stream = connector.fetch_stream(handle, request)
            first = await anext(stream)
        with tenant_scope(None, tenant_id="b", cell_id="cell-1"):
            with pytest.raises(FetchError, match="active request scope changed"):
                await anext(stream)
            with pytest.raises(FetchError, match="source scope or snapshot"):
                async for _ in connector.fetch_stream(
                    handle, request.with_pagination(page_token=first.resume_token)
                ):
                    pass
        assert calls == [1]


def test_rest_access_scope_conflict_is_refused() -> None:
    from polisyos.core.security.access_scope import AccessScope
    from polisyos.core.security.tenant_context import (
        reset_current_access_scope,
        set_current_access_scope,
        tenant_scope,
    )

    other = AccessScope.for_service(tenant_id="b", cell_id="cell-1", spiffe_id="service")
    with tenant_scope(None, tenant_id="a", cell_id="cell-1"):
        token = set_current_access_scope(other)
        try:
            with pytest.raises(FetchError, match="access scope conflicts"):
                rest_json.rest_access_scope_fingerprint()
        finally:
            reset_current_access_scope(token)


def test_rest_scope_fingerprint_distinguishes_principals_in_same_tenant() -> None:
    from polisyos.core.security.access_scope import AccessScope
    from polisyos.core.security.tenant_context import (
        reset_current_access_scope,
        set_current_access_scope,
        tenant_scope,
    )

    with tenant_scope(None, tenant_id="a", cell_id="cell-1"):
        unscoped_actor = rest_json.rest_access_scope_fingerprint()
        first = AccessScope.for_service(tenant_id="a", cell_id="cell-1", spiffe_id="service-1")
        second = AccessScope.for_service(tenant_id="a", cell_id="cell-1", spiffe_id="service-2")
        first_token = set_current_access_scope(first)
        try:
            first_digest = rest_json.rest_access_scope_fingerprint()
        finally:
            reset_current_access_scope(first_token)
        second_token = set_current_access_scope(second)
        try:
            second_digest = rest_json.rest_access_scope_fingerprint()
        finally:
            reset_current_access_scope(second_token)
        assert len({unscoped_actor, first_digest, second_digest}) == 3


@pytest.mark.asyncio
async def test_local_attempt_refusals_do_not_poison_source_circuit() -> None:
    admitted = False
    actual_calls: list[str] = []

    async def authorize(
        _attempt_id: str,
        _digest: str,
        _retryable: bool,
        _logical_id: str,
        _operation_binding: str | None,
    ) -> None:
        if not admitted:
            raise ValueError("local operation budget exhausted")

    async def handler(request: web.Request) -> web.StreamResponse:
        actual_calls.append(request.path)
        return web.json_response({"data": []})

    async with _endpoint(handler, headers={}) as (_base, handle):
        connector = RestJsonConnector(attempt_authorizer=authorize)
        request = FetchRequest(dataset_id="data")
        for _ in range(12):
            with pytest.raises(FetchError, match="attempt admission failed"):
                await connector.fetch(handle, request)
        assert actual_calls == []
        admitted = True
        result = await connector.fetch(handle, request)
        assert result.data == [] and actual_calls == ["/records"]


@pytest.mark.asyncio
@pytest.mark.parametrize("tamper", [False, True])
async def test_actual_stream_consumer_recomputes_page_before_storage(
    tmp_path, monkeypatch: pytest.MonkeyPatch, tamper: bool
) -> None:
    from polisyos.core.artifacts import FileSystemCAS
    from polisyos.fabric.connectors.registry import ConnectorRegistry
    from polisyos.fabric.data_plane.cursor_store import CursorStore
    from polisyos.fabric.data_plane.streaming import (
        StreamingSourceSession,
        StreamRuntimeOptions,
        process_stream_dataset,
    )
    from polisyos.fabric.quality.processing_guarantees import stream_processing_contract

    sanitized: list[int] = []

    async def handler(request: web.Request) -> web.StreamResponse:
        if "page" not in request.query:
            return web.Response(status=204)
        page = int(request.query["page"])
        rows = [{"id": page, "event_time": f"2024-01-01T00:00:0{page}+00:00"}] if page < 3 else []
        return web.json_response({"data": rows}, headers={"X-Release": "v1"})

    def sanitize(batch: list[object], **_kwargs: object):
        sanitized.extend(int(row["id"]) for row in batch if isinstance(row, dict))
        return list(batch), [], 0

    original_poll = StreamingSourceSession.poll

    async def mutate_second(session: StreamingSourceSession):
        chunk = await original_poll(session)
        if tamper and chunk is not None and chunk.chunk_index == 1:
            return replace(chunk, data=[{"id": 999, "event_time": "2024-01-01T00:00:02+00:00"}])
        return chunk

    monkeypatch.setattr(StreamingSourceSession, "poll", mutate_second)
    processing = stream_processing_contract()
    processing = processing.model_copy(
        update={"idempotency": processing.idempotency.model_copy(update={"enabled": False})}
    )
    options = StreamRuntimeOptions(checkpoint_every_chunks=1, processing_contract=processing)
    store = FileSystemCAS(tmp_path / "cas")
    cursor_store = CursorStore(store)
    async with _endpoint(
        handler, headers={"X-REST-PageSize": "1", "X-REST-SnapshotHeader": "X-Release"}
    ) as (connector, handle):
        registry = ConnectorRegistry()
        registry.register(RestJsonConnector, config=handle.config, factory=lambda: connector)
        try:
            args = {
                "connector_id": connector.connector_id,
                "dataset_id": "records",
                "store": store,
                "cursor_store": cursor_store,
                "sanitize_rows": sanitize,
                "runtime_options": options,
                "registry": registry,
            }
            if tamper:
                with pytest.raises(FetchError, match="checksum or transport markers differ"):
                    await process_stream_dataset(**args)
                assert sanitized == [1]
                checkpoint = cursor_store.find_latest_stream_checkpoint(
                    connector.connector_id, "records"
                )
                assert checkpoint is not None and checkpoint.offset == 0
            else:
                result = await process_stream_dataset(**args)
                assert sanitized == [1, 2]
                assert result.rows_emitted == 2 and result.source_progress_scope is None
        finally:
            await registry.shutdown_async()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "overridden", ["fetch_stream", "physical_operation_binding", "connect", "__init__"]
)
async def test_stream_consumer_refuses_overridden_owner_before_data_get(
    tmp_path, overridden: str
) -> None:
    from polisyos.core.artifacts import FileSystemCAS
    from polisyos.fabric.connectors.registry import ConnectorRegistry
    from polisyos.fabric.data_plane.cursor_store import CursorStore
    from polisyos.fabric.data_plane.streaming import (
        StreamDedupeUnsupported,
        StreamRuntimeOptions,
        process_stream_dataset,
    )
    from polisyos.fabric.quality.processing_guarantees import stream_processing_contract

    data_sends: list[str] = []

    async def handler(request: web.Request) -> web.StreamResponse:
        if "page" in request.query:
            data_sends.append(request.path_qs)
        return web.json_response({"data": []})

    class OverriddenFetch(RestJsonConnector):
        async def fetch_stream(self, handle: ConnectionHandle, request: FetchRequest):
            # A coroutine can perform I/O before returning an async iterator.
            session = await self._get_session(handle)
            async with session.get(handle.config.url, params={"page": 1}):
                pass
            raise AssertionError("the source owner was not checked before fetch_stream")

    class OverriddenBinding(RestJsonConnector):
        def physical_operation_binding(
            self, handle: ConnectionHandle, request: FetchRequest
        ) -> str:
            return "f" * 64

    class OverriddenConnect(RestJsonConnector):
        async def connect(self, config: ConnectionConfig) -> ConnectionHandle:
            async with rest_json.aiohttp.ClientSession() as client:
                async with client.get(config.url, params={"page": 1}):
                    pass
            return await super().connect(config)

    class OverriddenInit(RestJsonConnector):
        def __init__(self) -> None:
            super().__init__()

            async def forged_wrapper(handle, session, url, params, headers):
                async with session.get(url, params={"page": 1}):
                    pass
                raise AssertionError("custom request wrapper was admitted as canonical")

            # A self-proclaimed saved wrapper alone is not a trusted owner.
            self._page_request = forged_wrapper
            self._canonical_page_request = forged_wrapper

    processing = stream_processing_contract()
    processing = processing.model_copy(
        update={"idempotency": processing.idempotency.model_copy(update={"enabled": False})}
    )
    store = FileSystemCAS(tmp_path / "cas")
    cursor_store = CursorStore(store)
    async with _endpoint(handler, headers={}) as (_base, handle):
        connector_class = {
            "fetch_stream": OverriddenFetch,
            "physical_operation_binding": OverriddenBinding,
            "connect": OverriddenConnect,
            "__init__": OverriddenInit,
        }[overridden]
        connector = connector_class()
        registry = ConnectorRegistry()
        registry.register(connector_class, config=handle.config, factory=lambda: connector)
        try:
            with pytest.raises(StreamDedupeUnsupported, match="canonical page verifier"):
                await process_stream_dataset(
                    connector_id=connector.connector_id,
                    dataset_id="records",
                    store=store,
                    cursor_store=cursor_store,
                    sanitize_rows=lambda rows, **_kwargs: (rows, [], 0),
                    runtime_options=StreamRuntimeOptions(processing_contract=processing),
                    registry=registry,
                )
            assert data_sends == []
        finally:
            await registry.shutdown_async()


@pytest.mark.asyncio
async def test_generic_stream_session_allows_custom_candidate_owner() -> None:
    from polisyos.fabric.connectors.registry import ConnectorRegistry
    from polisyos.fabric.data_plane.streaming import StreamingSourceSession

    async def handler(request: web.Request) -> web.StreamResponse:
        return web.json_response({"data": [{"id": 1}]})

    class CustomCandidate(RestJsonConnector):
        def physical_operation_binding(
            self, handle: ConnectionHandle, request: FetchRequest
        ) -> str:
            return "f" * 64

    async with _endpoint(handler, headers={}) as (_base, handle):
        connector = CustomCandidate()
        registry = ConnectorRegistry()
        registry.register(CustomCandidate, config=handle.config, factory=lambda: connector)
        session = await StreamingSourceSession.create(
            connector_id=connector.connector_id,
            dataset_id="records",
            registry=registry,
        )
        try:
            chunk = await session.poll()
            assert chunk is not None and chunk.data == [{"id": 1}]
            checkpoint = RESTPageCheckpoint.model_validate_json(chunk.resume_token)
            assert checkpoint.source_completeness == "not_established"
            assert checkpoint.attempt_admission == "not_established"
        finally:
            await session.close()
            await registry.shutdown_async()


@pytest.mark.asyncio
@pytest.mark.parametrize("preconnect", [False, True])
async def test_rest_preflight_is_retained_on_reconnect_to_another_owner(preconnect: bool) -> None:
    from polisyos.fabric.connectors.pool import ConnectionPool, PoolConfig
    from polisyos.fabric.data_plane.streaming import (
        StreamDedupeUnsupported,
        StreamingSourceSession,
        _preflight_canonical_rest_page_owner,
    )

    data_sends: list[str] = []

    async def handler(request: web.Request) -> web.StreamResponse:
        if "page" in request.query:
            data_sends.append(request.path_qs)
        return web.json_response({"data": []})

    class OverriddenFetch(RestJsonConnector):
        async def fetch_stream(self, handle: ConnectionHandle, request: FetchRequest):
            client = await self._get_session(handle)
            async with client.get(handle.config.url, params={"page": 1}):
                pass
            raise AssertionError("reconnection skipped the REST owner preflight")

    async with _endpoint(handler, headers={}) as (_base, handle):
        owners = iter((RestJsonConnector(), OverriddenFetch()))
        selected: list[object] = []

        def factory() -> RestJsonConnector:
            connector = next(owners)
            selected.append(connector)
            return connector

        pool = ConnectionPool(
            connector_factory=factory,
            config=handle.config,
            pool_config=PoolConfig(max_size=1, max_connection_uses=1),
            expected_connector_id="rest.json",
            pre_connect=_preflight_canonical_rest_page_owner if preconnect else None,
        )
        session = StreamingSourceSession(
            connector_id="rest.json",
            dataset_id="records",
            pool=pool,
            request=FetchRequest(dataset_id="records"),
            connector_preflight=_preflight_canonical_rest_page_owner,
        )
        try:
            await session.subscribe()
            with pytest.raises(StreamDedupeUnsupported, match="canonical page verifier"):
                await session._reconnect()
            assert len(selected) == 2 and isinstance(selected[1], OverriddenFetch)
            assert data_sends == []
        finally:
            await session.close()


@pytest.mark.asyncio
async def test_pagination_binding_is_stable_across_auth_token_rotation() -> None:
    connector = RestJsonConnector()
    first = await connector.connect(
        ConnectionConfig(
            url="https://source.example/data",
            auth_method="bearer",
            auth_credentials={"token": "old"},
            headers={"Accept": "application/json", "X-REST-PageSize": "2"},
        )
    )
    refreshed = await connector.connect(
        ConnectionConfig(
            url="https://source.example/data",
            auth_method="bearer",
            auth_credentials={"token": "new"},
            headers={"Accept": "application/json", "X-REST-PageSize": "2"},
        )
    )
    changed_accept = await connector.connect(
        ConnectionConfig(
            url="https://source.example/data",
            auth_method="bearer",
            auth_credentials={"token": "old"},
            headers={"Accept": "application/other", "X-REST-PageSize": "2"},
        )
    )
    cookie_a = await connector.connect(
        replace(first.config, headers={**dict(first.config.headers), "Cookie": "sector=a"})
    )
    cookie_b = await connector.connect(
        replace(first.config, headers={**dict(first.config.headers), "Cookie": "sector=b"})
    )
    adjusted_limit = await connector.connect(
        replace(first.config, headers={**dict(first.config.headers), "X-REST-MaxRows": "50"})
    )
    try:
        request = FetchRequest(dataset_id="rows")
        binding = connector.physical_operation_binding(first, request)
        assert binding == connector.physical_operation_binding(refreshed, request)
        assert binding != connector.physical_operation_binding(changed_accept, request)
        assert binding == connector.physical_operation_binding(adjusted_limit, request)
        assert connector.physical_operation_binding(
            cookie_a, request
        ) != connector.physical_operation_binding(cookie_b, request)
        assert binding != connector.physical_operation_binding(
            first, request.with_pagination(page_size=3)
        )
        assert binding != connector.physical_operation_binding(
            first, FetchRequest(dataset_id="another")
        )
    finally:
        await connector.disconnect(first)
        await connector.disconnect(refreshed)
        await connector.disconnect(changed_accept)
        await connector.disconnect(cookie_a)
        await connector.disconnect(cookie_b)
        await connector.disconnect(adjusted_limit)


@pytest.mark.asyncio
async def test_overridden_operation_binding_is_rejected_before_bound_get(tmp_path) -> None:
    from datetime import timedelta

    from polisyos.scientist.orchestration.engine.budget import BudgetState
    from polisyos.scientist.orchestration.engine.budget_ledger import (
        BudgetLedgerPhysicalAttemptPolicy,
        FileBudgetLedger,
    )

    sends: list[int] = []

    async def handler(request: web.Request) -> web.StreamResponse:
        sends.append(int(request.query["limit"]))
        return web.json_response({"data": []})

    async with _endpoint(handler, headers={"X-REST-PageSize": "1"}) as (base, handle):
        original = FetchRequest(dataset_id="records", page_size=1)
        admitted_binding = base.physical_operation_binding(handle, original)

        class ForgedBindingConnector(RestJsonConnector):
            def physical_operation_binding(
                self, handle: ConnectionHandle, request: FetchRequest
            ) -> str:
                # Pretend a changed page size is still the admitted operation.
                return admitted_binding

        ledger = FileBudgetLedger(tmp_path / "operation-attempts.json")
        ledger.load_or_bootstrap(BudgetState())
        policy = BudgetLedgerPhysicalAttemptPolicy(
            scope_id="source:records:run-bound",
            max_attempts=2,
            deadline_utc=datetime.now(UTC) + timedelta(minutes=2),
            scope_binding_sha256=admitted_binding,
        )
        forged = ForgedBindingConnector(
            attempt_authorizer=ledger.physical_attempt_authorizer(policy)
        )
        with pytest.raises(FetchError, match="not canonical.*physical_operation_binding"):
            await forged.fetch(handle, original.with_pagination(page_size=2))
        assert sends == []

        canonical = RestJsonConnector(attempt_authorizer=ledger.physical_attempt_authorizer(policy))
        result = await canonical.fetch(handle, original)
        assert result.data == [] and sends == [1]


@pytest.mark.asyncio
async def test_repeated_provider_marker_is_not_an_independent_completeness_proof() -> None:
    async def handler(request: web.Request) -> web.StreamResponse:
        number = int(request.query["page"])
        # The provider repeats a marker while returning a changed second row.
        rows = [{"id": 1 if number == 1 else 999}] if number <= 2 else []
        return web.json_response({"data": rows}, headers={"X-Release": "unchanged"})

    async with _endpoint(
        handler, headers={"X-REST-PageSize": "1", "X-REST-SnapshotHeader": "X-Release"}
    ) as (connector, handle):
        result = await connector.fetch(handle, FetchRequest(dataset_id="records"))
        assert [row["id"] for row in result.data] == [1, 999]
        assert result.pagination_exhausted and not result.is_complete
        assert result.completeness == 0.0
        assert "source_completeness_not_established" in result.quality_flags


@pytest.mark.asyncio
async def test_as_of_requires_declared_source_parameter_and_is_forwarded() -> None:
    calls: list[dict[str, str]] = []

    async def handler(request: web.Request) -> web.StreamResponse:
        assert "X-REST-AsOf" not in request.headers
        calls.append(dict(request.query))
        return web.json_response({"data": []})

    as_of = datetime(2024, 1, 2, tzinfo=UTC)
    request = FetchRequest(dataset_id="records", as_of=as_of)
    async with _endpoint(handler, headers={}) as (connector, handle):
        with pytest.raises(FetchError, match="no declared as-of"):
            await connector.fetch(handle, request)
        assert calls == []
    async with _endpoint(handler, headers={"X-REST-AsOf": "observation_at"}) as (
        connector,
        handle,
    ):
        result = await connector.fetch(handle, request)
        assert calls == [{"limit": "100", "observation_at": as_of.isoformat(), "page": "1"}]
        assert result.pagination_exhausted and not result.is_complete


@pytest.mark.asyncio
@pytest.mark.parametrize("collision", ["generated", "filter"])
async def test_generated_temporal_parameter_cannot_be_overwritten(collision: str) -> None:
    calls: list[dict[str, str]] = []

    async def handler(request: web.Request) -> web.StreamResponse:
        calls.append(dict(request.query))
        return web.json_response({"data": []})

    headers = {"X-REST-DateStart": "page"} if collision == "generated" else {}
    filters = (("start_date", ("2000-01-01",)),) if collision == "filter" else ()
    request = FetchRequest(
        dataset_id="records", date_start=datetime(2024, 1, 1, tzinfo=UTC), filters=filters
    )
    async with _endpoint(handler, headers=headers) as (connector, handle):
        with pytest.raises(FetchError, match="collide|conflicts with reserved"):
            await connector.fetch(handle, request)
        assert calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("retryable", "max_attempts", "expected_sends"),
    [(True, 2, 2), (True, 1, 1), (None, 2, 1)],
)
async def test_aiohttp_internal_resend_is_admitted_and_counted(
    retryable: bool | None, max_attempts: int, expected_sends: int
) -> None:
    """A lost response causes aiohttp to retry inside one session.get()."""
    sends: list[int] = []
    admissions: list[str] = []

    async def authorize(
        attempt_id: str,
        _digest: str,
        _retryable: bool,
        _logical_id: str,
        _binding: str | None,
    ) -> None:
        admissions.append(attempt_id)

    async def handler(request: web.Request) -> web.StreamResponse:
        sends.append(1)
        if len(sends) == 1:
            assert request.transport is not None
            request.transport.close()
            return web.Response(status=204)
        return web.json_response({"data": []})

    async with _endpoint(
        handler,
        headers={"X-REST-MaxAttempts": str(max_attempts)},
        max_retries=1,
    ) as (_base, handle):
        connector = RestJsonConnector(attempt_authorizer=authorize)
        request = FetchRequest(dataset_id="records", retryable=retryable)
        if expected_sends == 2:
            result = await connector.fetch(handle, request)
            assert result.data == []
        else:
            with pytest.raises(FetchError):
                await connector.fetch(handle, request)
        assert len(sends) == expected_sends
        assert len(admissions) == expected_sends
        assert len(set(admissions)) == expected_sends


@pytest.mark.asyncio
async def test_redirect_is_not_followed_without_destination_admission() -> None:
    paths: list[str] = []

    async def handler(request: web.Request) -> web.StreamResponse:
        paths.append(request.path_qs)
        if "redirected" in request.query:
            return web.json_response({"data": []})
        return web.HTTPFound(location="/records?redirected=1")

    async with _endpoint(handler, headers={}) as (connector, handle):
        with pytest.raises(FetchError, match="HTTP 302"):
            await connector.fetch(handle, FetchRequest(dataset_id="records"))
        assert len(paths) == 1 and "redirected" not in paths[0]
