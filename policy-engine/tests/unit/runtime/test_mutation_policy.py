"""Exercise the Runtime HTTP stream reservation through the locked ASGI stack."""

from __future__ import annotations

import asyncio
import json
from typing import TYPE_CHECKING

import pytest
from fastapi import FastAPI
from starlette.responses import StreamingResponse

from polisyos.runtime.http.mutation_policy import (
    MutationProtectionMiddleware,
    RuntimeRateLimiter,
    build_runtime_mutation_services,
)

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Awaitable, Callable
    from pathlib import Path

    from starlette.types import Message, Scope, Send


_LIVE_PATH = "/api/v1/runs/live"
_EVENT = b"data: selected\n\n"


class _StreamMetrics:
    def __init__(self) -> None:
        self.active: list[int] = []

    def set_runtime_live_streams(self, *, endpoint: str, active_streams: int) -> None:
        assert endpoint == f"live:{_LIVE_PATH}"
        self.active.append(active_streams)


def _stream_app(
    tmp_path: Path, handler: Callable[[], Awaitable[StreamingResponse]]
) -> tuple[FastAPI, RuntimeRateLimiter, _StreamMetrics]:
    metrics = _StreamMetrics()
    limiter, cache, audit = build_runtime_mutation_services(cas_root=tmp_path, metrics=metrics)
    app = FastAPI()
    app.add_middleware(
        MutationProtectionMiddleware,
        rate_limiter=limiter,
        idempotency_store=cache,
        audit_trail=audit,
    )
    app.add_api_route(_LIVE_PATH, handler, methods=["GET"])
    return app, limiter, metrics


async def _request_stream(app: FastAPI, send: Send) -> None:
    scope: Scope = {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": "2.3"},
        "http_version": "1.1",
        "scheme": "http",
        "method": "GET",
        "path": _LIVE_PATH,
        "raw_path": _LIVE_PATH.encode(),
        "query_string": b"",
        "root_path": "",
        "headers": [],
    }
    request_pending = True

    async def receive() -> Message:
        nonlocal request_pending
        if request_pending:
            request_pending = False
            return {"type": "http.request", "body": b"", "more_body": False}
        await asyncio.Event().wait()
        return {"type": "http.disconnect"}

    await app(scope, receive, send)


async def _finished_stream() -> StreamingResponse:
    async def events() -> AsyncIterator[bytes]:
        yield _EVENT

    return StreamingResponse(events(), media_type="text/event-stream")


@pytest.mark.asyncio
@pytest.mark.parametrize("checkpoint", ["awaiting_headers", "sending_headers", "sending_body"])
async def test_http_live_cancellation_releases_the_admitted_slot(
    tmp_path: Path, checkpoint: str
) -> None:
    reached = asyncio.Event()
    blocked = asyncio.Event()

    async def handler() -> StreamingResponse:
        if checkpoint == "awaiting_headers":
            reached.set()
            await blocked.wait()
        return await _finished_stream()

    app, limiter, metrics = _stream_app(tmp_path, handler)
    event_type = {
        "awaiting_headers": None,
        "sending_headers": "http.response.start",
        "sending_body": "http.response.body",
    }[checkpoint]

    async def send(message: Message) -> None:
        if message["type"] == event_type:
            reached.set()
            await blocked.wait()

    request = asyncio.create_task(_request_stream(app, send))
    try:
        await asyncio.wait_for(reached.wait(), timeout=5)
        assert metrics.active == [1]
        assert tuple(limiter._active_live_streams.values()) == (1,)
    finally:
        request.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(request, timeout=5)

    assert metrics.active == [1, 0]
    assert not limiter._active_live_streams


@pytest.mark.asyncio
async def test_http_live_holds_the_slot_through_normal_response_close(tmp_path: Path) -> None:
    app, limiter, metrics = _stream_app(tmp_path, _finished_stream)
    sent: list[Message] = []

    async def send(message: Message) -> None:
        assert metrics.active == [1]
        sent.append(message)

    await asyncio.wait_for(_request_stream(app, send), timeout=5)

    assert sent[0]["status"] == 200
    assert b"".join(message["body"] for message in sent[1:]) == _EVENT
    assert sent[-1]["more_body"] is False
    assert metrics.active == [1, 0]
    assert not limiter._active_live_streams
    audit = (tmp_path / "runtime/audit/mutations.jsonl").read_text(encoding="utf-8")
    assert [json.loads(row)["outcome"] for row in audit.splitlines()] == ["stream_opened"]


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["handler", "audit"])
async def test_http_live_open_failures_release_the_slot(tmp_path: Path, failure: str) -> None:
    async def handler() -> StreamingResponse:
        if failure == "handler":
            raise RuntimeError("test stream handler failed")
        return await _finished_stream()

    app, limiter, metrics = _stream_app(tmp_path, handler)

    async def send(_message: Message) -> None:
        assert metrics.active in ([1], [1, 0])

    if failure == "audit":
        (tmp_path / "runtime/audit/mutations.jsonl").mkdir()
        with pytest.raises(IsADirectoryError, match=r"mutations\.jsonl"):
            await asyncio.wait_for(_request_stream(app, send), timeout=5)
    else:
        with pytest.raises(RuntimeError, match="test stream handler failed"):
            await asyncio.wait_for(_request_stream(app, send), timeout=5)

    assert metrics.active == [1, 0]
    assert not limiter._active_live_streams
