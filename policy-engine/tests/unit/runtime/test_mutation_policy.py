"""Exercise Runtime HTTP reservation and replay through the locked ASGI stack."""

from __future__ import annotations

import asyncio
import json
from typing import TYPE_CHECKING, Any

import pytest
from fastapi import FastAPI, Request
from httpx import ASGITransport, AsyncClient
from starlette.responses import JSONResponse, Response, StreamingResponse

from polisyos.core.security import AccessScope
from polisyos.runtime.http import mutation_policy
from polisyos.runtime.http.mutation_policy import (
    MutationProtectionMiddleware,
    RuntimeRateLimiter,
    build_runtime_mutation_services,
)
from polisyos.runtime.http.security import build_fixture_identity_claims

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Awaitable, Callable
    from pathlib import Path

    from starlette.types import Message, Scope, Send

    from polisyos.runtime.http.mutation_policy import (
        RuntimeIdempotencyStore,
        RuntimeMutationAuditTrail,
    )

_LIVE_PATH = "/api/v1/runs/live"
_POST_PATH = "/api/v1/control/capture-probe"
_EVENT = b"data: selected\n\n"
_X_KEY = {"X-Idempotency-Key": "legacy-write"}


@pytest.mark.parametrize(
    ("method", "path", "workflow_intent", "launch_owner", "expected"),
    [
        ("POST", "/api/v1/control/runs", False, True, True),
        ("POST", "/api/v1/control/runs/", False, True, True),
        ("POST", "/api/v1/control/runs", False, False, False),
        ("GET", "/api/v1/control/runs", False, True, False),
        ("POST", "/api/v1/control/runs/other", False, True, False),
        ("POST", "/api/v1/control/capture-probe", False, True, False),
        ("POST", "/api/v1/control/data/ingest", True, False, True),
        ("POST", "/api/v1/control/data/ingest", False, False, False),
        ("POST", "/api/v1/control/runs/nl", False, False, True),
    ],
)
def test_route_owned_idempotency_is_exact_to_its_owner(
    method: str,
    path: str,
    workflow_intent: bool,
    launch_owner: bool,
    expected: bool,
) -> None:
    assert (
        mutation_policy._uses_route_owned_idempotency(
            method,
            path,
            has_workflow_intent=workflow_intent,
            has_durable_workflow_launch_owner=launch_owner,
        )
        is expected
    )


def test_workflow_launch_owner_classifier_keeps_unsupported_requests_on_generic_owner() -> None:
    from polisyos.core.contracts.control import WorkflowRunRequest

    limits = mutation_policy.CoreJsonReadLimits(
        max_bytes=1_024,
        max_depth=24,
        max_elements=256,
        max_manifest_bytes=1,
    )
    ordinary = WorkflowRunRequest.model_validate(
        {"data_source": {"data_snapshot_ref": "sha256:" + "c" * 64}}
    )
    fallback = WorkflowRunRequest.model_validate(
        {"data_source": {"input_bindings_ref": "sha256:" + "d" * 64}}
    )
    too_large = WorkflowRunRequest.model_validate(
        {
            "data_source": {"data_snapshot_ref": "sha256:" + "e" * 64},
            "params": {"local_fixture": "x" * 2_000},
        }
    )

    assert mutation_policy._request_has_durable_workflow_launch_owner(
        ordinary.model_dump_json().encode("utf-8"), limits=limits
    )
    assert not mutation_policy._request_has_durable_workflow_launch_owner(
        fallback.model_dump_json().encode("utf-8"), limits=limits
    )
    assert not mutation_policy._request_has_durable_workflow_launch_owner(
        too_large.model_dump_json().encode("utf-8"), limits=limits
    )
    assert not mutation_policy._request_has_durable_workflow_launch_owner(
        b"{not-json", limits=limits
    )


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


def _post_app(
    tmp_path: Path,
    handler: Callable[[dict[str, Any]], Awaitable[Response]],
    *,
    path: str = _POST_PATH,
    verified_scope: bool = False,
) -> tuple[FastAPI, RuntimeIdempotencyStore, RuntimeMutationAuditTrail]:
    limiter, cache, audit = build_runtime_mutation_services(cas_root=tmp_path)
    app = FastAPI()
    app.add_middleware(
        MutationProtectionMiddleware,
        rate_limiter=limiter,
        idempotency_store=cache,
        audit_trail=audit,
    )
    if verified_scope:

        @app.middleware("http")
        async def verified_fixture_scope(request: Request, call_next):
            claims = build_fixture_identity_claims()
            scope = AccessScope.from_user_claims(claims)
            request.state.access_scope = scope
            request.state.user_claims = claims
            request.state.authz_effective_scope = scope
            return await call_next(request)

    app.add_api_route(path, handler, methods=["POST"])
    return app, cache, audit


def _post_client(app: FastAPI) -> AsyncClient:
    return AsyncClient(
        transport=ASGITransport(app=app, raise_app_exceptions=False), base_url="http://runtime.test"
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("cut", ["handler", "body", "decode", "persist", "audit"])
async def test_http_post_releases_local_slot_without_repeating_effect(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, cut: str
) -> None:
    reached = asyncio.Event()
    effects = tmp_path / "effects.jsonl"
    interrupted = True

    async def handler(body: dict[str, int]) -> Response:
        with effects.open("a", encoding="utf-8") as writer:
            writer.write(f"{body['value']}\n")
        assert len(cache._pending) == 1
        if interrupted and cut == "handler":
            raise RuntimeError("handler failed after committing its effect")
        if interrupted and cut == "decode":
            return Response(b"{", media_type="application/json")
        if interrupted and cut == "body":

            async def chunks() -> AsyncIterator[bytes]:
                yield b'{"job_id":'
                reached.set()
                await asyncio.Event().wait()
                yield b'"selected"}'

            return StreamingResponse(chunks(), media_type="application/json")
        return JSONResponse({"job_id": "selected"})

    def fail_persistence(*_args: object, **_kwargs: object) -> None:
        raise OSError("fixture persistence failure")

    app, cache, audit = _post_app(tmp_path, handler)
    fresh_app, fresh_cache, _ = _post_app(tmp_path, handler)
    async with _post_client(app) as client, _post_client(fresh_app) as fresh_client:
        with monkeypatch.context() as fault:
            if cut == "persist":
                fault.setattr(cache, "_atomic_write_json", fail_persistence)
            elif cut == "audit":
                fault.setattr(audit, "append", fail_persistence)
            if cut == "body":
                request = asyncio.create_task(
                    client.post(_POST_PATH, json={"value": 1}, headers=_X_KEY)
                )
                try:
                    await asyncio.wait_for(reached.wait(), timeout=5)
                    assert len(cache._pending) == 1
                    contender = await asyncio.wait_for(
                        fresh_client.post(_POST_PATH, json={"value": 1}, headers=_X_KEY), timeout=5
                    )
                    assert contender.status_code == 409
                    assert contender.json()["code"] == "idempotency_request_unresolved"
                finally:
                    request.cancel()
                    with pytest.raises(asyncio.CancelledError):
                        await asyncio.wait_for(request, timeout=5)
            else:
                refusal = await client.post(_POST_PATH, json={"value": 1}, headers=_X_KEY)
                if cut == "handler":
                    assert refusal.status_code == 500
                else:
                    assert refusal.status_code == 409
                    assert refusal.json()["code"] == "mutation_response_unavailable"
                    assert (
                        refusal.json()["extensions"]["reason"]
                        == {
                            "decode": "invalid_or_interrupted_response",
                            "persist": "receipt_unavailable",
                            "audit": "audit_unavailable",
                        }[cut]
                    )
        interrupted = False
        assert not cache._pending
        (record,) = (tmp_path / "runtime/idempotency").glob("*.json")
        guard = json.loads(record.read_text(encoding="utf-8"))
        assert set(guard) == {"state", "request_hash", "opened_at", "response_capacity"}
        assert guard["state"] == "unresolved"
        assert guard["response_capacity"]["schema"] == (
            "policyos.runtime.mutation-response-capacity.v1"
        )
        for observer in (client, fresh_client):
            same = await observer.post(_POST_PATH, json={"value": 1}, headers=_X_KEY)
            assert same.status_code == 409
            assert same.json()["code"] == "idempotency_request_unresolved"
            assert "X-Idempotent-Replay" not in same.headers
            changed = await observer.post(_POST_PATH, json={"value": 2}, headers=_X_KEY)
            assert changed.status_code == 409
            assert changed.json()["code"] == "idempotency_key_reused"
    assert not fresh_cache._pending
    assert effects.read_text(encoding="utf-8").splitlines() == ["1"]


@pytest.mark.asyncio
async def test_unsupported_workflow_launch_shape_keeps_generic_idempotency_protection(
    tmp_path: Path,
) -> None:
    path = "/api/v1/control/runs"
    effects: list[dict[str, Any]] = []

    async def handler(body: dict[str, Any]) -> Response:
        effects.append(body)
        return JSONResponse({"launch_count": len(effects)})

    app, _, _ = _post_app(tmp_path, handler, path=path, verified_scope=True)
    body = {"data_source": {"input_bindings_ref": "sha256:" + "d" * 64}}
    changed_body = {**body, "params": {"changed": True}}
    headers = {"Idempotency-Key": "unsupported-workflow-shape"}
    async with _post_client(app) as client:
        first = await client.post(path, json=body, headers=headers)
        replay = await client.post(path, json=body, headers=headers)
        changed = await client.post(path, json=changed_body, headers=headers)

    assert first.status_code == 200
    assert replay.status_code == 200
    assert replay.json() == first.json()
    assert replay.headers.get("X-Idempotent-Replay") == "true"
    assert changed.status_code == 409
    assert changed.json()["code"] == "idempotency_key_reused"
    assert effects == [body]


@pytest.mark.asyncio
async def test_legacy_workflow_launch_header_keeps_generic_replay_compatibility(
    tmp_path: Path,
) -> None:
    path = "/api/v1/control/runs"
    effects: list[dict[str, Any]] = []

    async def handler(body: dict[str, Any]) -> Response:
        effects.append(body)
        return JSONResponse({"launch_count": len(effects)})

    app, _, _ = _post_app(tmp_path, handler, path=path, verified_scope=True)
    body = {"data_source": {"data_snapshot_ref": "sha256:" + "e" * 64}}
    headers = {"X-Idempotency-Key": "legacy-workflow-owner"}
    async with _post_client(app) as client:
        first = await client.post(path, json=body, headers=headers)
        replay = await client.post(path, json=body, headers=headers)

    assert first.status_code == 200
    assert replay.status_code == 200
    assert replay.json() == first.json()
    assert replay.headers.get("X-Idempotent-Replay") == "true"
    assert effects == [body]


@pytest.mark.asyncio
@pytest.mark.parametrize("block", ["rate_limit", "guard_write"])
async def test_http_post_pre_handoff_refusal_does_not_reserve_effect(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, block: str
) -> None:
    effects: list[int] = []
    clock = 0.0
    monkeypatch.setattr(mutation_policy, "_now_seconds", lambda: clock)
    monkeypatch.setenv("POLISYOS_RUNTIME_WRITE_RATE_LIMIT", "1")
    monkeypatch.setenv("POLISYOS_RUNTIME_WRITE_RATE_WINDOW_SECONDS", "60")

    async def handler(body: dict[str, int]) -> Response:
        effects.append(body["value"])
        return JSONResponse({"value": body["value"]})

    original_write = mutation_policy.write_bytes_once

    def fail_guard_write(path: Path, data: bytes, *, durable_parent: bool = False) -> bool:
        if path.suffix == ".json":
            raise OSError("fixture guard creation failure")
        return original_write(path, data, durable_parent=durable_parent)

    app, cache, _ = _post_app(tmp_path, handler)
    async with _post_client(app) as client:
        if block == "rate_limit":
            first = await client.post(_POST_PATH, json={"value": 1})
            assert first.status_code == 200
            rejected = await client.post(_POST_PATH, json={"value": 2}, headers=_X_KEY)
            assert rejected.status_code == 429
            assert effects == [1]
        else:
            with monkeypatch.context() as fault:
                fault.setattr(mutation_policy, "write_bytes_once", fail_guard_write)
                rejected = await client.post(_POST_PATH, json={"value": 2}, headers=_X_KEY)
            assert rejected.status_code == 500
            assert not effects
        assert not cache._pending
        directory = tmp_path / "runtime/idempotency"
        assert not list(directory.glob("*.json"))
        assert not list(directory.glob("*.json.rollback"))
        assert not list(directory.glob(".mutation-capacity/*.tmp"))
        clock += 61.0
        admitted = await client.post(_POST_PATH, json={"value": 2}, headers=_X_KEY)
        replay = await client.post(_POST_PATH, json={"value": 2}, headers=_X_KEY)
        assert admitted.status_code == replay.status_code == 200
        assert admitted.json() == replay.json() == {"value": 2}
        assert replay.headers["X-Idempotent-Replay"] == "true"
    assert not cache._pending
    assert effects == ([1, 2] if block == "rate_limit" else [2])


def test_http_guard_picks_one_dispatch_after_two_local_reservations(tmp_path: Path) -> None:
    _, first, _ = build_runtime_mutation_services(cas_root=tmp_path)
    _, contender, _ = build_runtime_mutation_services(cas_root=tmp_path)
    identity = {
        "tenant_id": "tenant",
        "method": "POST",
        "path": _POST_PATH,
        "idempotency_key": _X_KEY["X-Idempotency-Key"],
    }
    request = {**identity, "request_hash": "selected"}
    assert first.begin(**request) == contender.begin(**request) == ("started", None)
    assert first._protect_http_dispatch(**request) == ("started", None)
    assert contender._protect_http_dispatch(**request) == ("unresolved", None)
    assert contender._protect_http_dispatch(**identity, request_hash="other") == ("mismatch", None)
    contender.fail(**identity)
    assert not contender._pending
    first.complete(
        **request, status_code=200, media_type="application/json", body={"job_id": "selected"}
    )
    assert not first._pending
    state, receipt = contender.begin(**request)
    assert state == "replay"
    assert receipt is not None and receipt.body == {"job_id": "selected"}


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
