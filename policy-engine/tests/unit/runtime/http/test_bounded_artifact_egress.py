"""Exercise release-boundary checks for chunked protected responses."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

import pytest
from starlette.requests import Request

from polisyos.runtime.http import temporary_artifact_egress as egress
from polisyos.runtime.http.resource_limits import protected_staging_limit, raw_semantic_limit
from polisyos.runtime.http.services.source_retirement import (
    SourceDeliveryMarker,
    SourceDeliveryRefusedError,
)

if TYPE_CHECKING:
    from starlette.types import Message, Receive, Scope, Send


@pytest.mark.parametrize("revoke_after_first", [False, True])
def test_each_chunk_requires_a_fresh_source_fence(
    revoke_after_first: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The final recipient can see only the prefix admitted before revocation."""
    payload = b"abcdefghi"
    state: dict[str, Any] = {"revoked": False, "checks": 0}
    output: list[dict[str, Any]] = []
    records: list[dict[str, Any]] = []
    monkeypatch.setattr(egress.SourceReadAudit, "reserve", lambda _self: None)
    monkeypatch.setattr(
        egress, "record_data_access_audit", lambda _request, **kw: records.append(kw)
    )

    async def emit(scope: Scope, _receive: Receive, send: Send) -> None:
        request = Request(scope)

        def admit(_stack: Any) -> Any:
            state["checks"] += 1
            if state["revoked"]:
                raise SourceDeliveryRefusedError("grant no longer current")
            return lambda: None

        egress.mark_source_use_delivery(request, admit=admit)
        scope["state"]["source_read_audit"] = egress.SourceReadAudit(
            request=request, tenant_id="tenant", cell_id="cell", requested_sha256="0" * 64
        )
        await send(
            {
                "type": "http.response.start",
                "status": 200,
                "headers": [
                    (b"x-policyos-transport-bytes", b"1"),
                    (b"X-PolicyOS-Transport-Bytes", b"2"),
                ],
            }
        )
        await send({"type": "http.response.body", "body": payload, "more_body": False})

    async def capture(message: Message) -> None:
        output.append(dict(message))
        if message["type"] == "http.response.body" and message.get("body"):
            await asyncio.sleep(0)
            if revoke_after_first:
                state["revoked"] = True

    async def receive() -> Message:
        return {"type": "http.request", "body": b"", "more_body": False}

    scope: Scope = {
        "type": "http",
        "method": "GET",
        "path": "/selected",
        "query_string": b"",
        "headers": [],
        "state": {},
    }
    asyncio.run(
        egress.TemporaryArtifactEgressMiddleware(emit, chunk_bytes=3)(scope, receive, capture)
    )
    assert dict(output[0]["headers"])[b"x-policyos-transport-bytes"] == b"9"
    assert sum(key == b"x-policyos-transport-bytes" for key, _ in output[0]["headers"]) == 1
    bodies = [message["body"] for message in output if message["type"] == "http.response.body"]
    assert all(len(body) <= 3 for body in bodies)
    assert b"".join(bodies) == (b"abc" if revoke_after_first else payload)
    assert output[-1]["more_body"] is False
    assert state["checks"] == (2 if revoke_after_first else 3)
    assert len(records) == 1
    assert records[0]["outcome"] == ("partial" if revoke_after_first else "success")
    assert records[0]["metadata"]["transport_bytes_handed_off"] == (3 if revoke_after_first else 9)
    assert records[0]["metadata"]["transport_result"] == (
        "partial_or_unknown" if revoke_after_first else "local_handoff_complete"
    )


@pytest.mark.parametrize("value", [0, -1, True, 1.5])
def test_invalid_chunk_profile_is_rejected(value: Any) -> None:
    with pytest.raises(ValueError, match="positive integer"):
        egress.TemporaryArtifactEgressMiddleware(lambda *_args: None, chunk_bytes=value)


@pytest.mark.parametrize("sent_before_failure", [0, 1])
def test_interrupted_transport_records_only_the_handed_off_prefix(
    monkeypatch: pytest.MonkeyPatch, sent_before_failure: int
) -> None:
    records: list[dict[str, Any]] = []
    chunks: list[bytes] = []
    monkeypatch.setattr(egress.SourceReadAudit, "reserve", lambda _self: None)
    monkeypatch.setattr(
        egress, "record_data_access_audit", lambda _request, **kw: records.append(kw)
    )

    async def emit(scope: Scope, _receive: Receive, send: Send) -> None:
        request = Request(scope)
        egress.mark_source_use_delivery(request, admit=lambda _stack: lambda: None)
        scope["state"]["source_read_audit"] = egress.SourceReadAudit(
            request=request, tenant_id="tenant", cell_id="cell", requested_sha256="0" * 64
        )
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"abcdefghi", "more_body": False})

    async def capture(message: Message) -> None:
        if message["type"] == "http.response.body" and message.get("body"):
            if len(chunks) == sent_before_failure:
                raise ConnectionError("recipient disconnected")
            chunks.append(message["body"])

    async def receive() -> Message:
        return {"type": "http.request", "body": b"", "more_body": False}

    scope: Scope = {
        "type": "http",
        "method": "GET",
        "path": "/selected",
        "query_string": b"",
        "headers": [],
        "state": {},
    }
    with pytest.raises(ConnectionError, match="disconnected"):
        asyncio.run(
            egress.TemporaryArtifactEgressMiddleware(emit, chunk_bytes=3)(scope, receive, capture)
        )
    assert chunks == ([b"abc"] if sent_before_failure else [])
    assert len(records) == 1
    assert records[0]["outcome"] == ("partial" if sent_before_failure else "delivery_unknown")
    assert records[0]["metadata"]["transport_bytes_handed_off"] == 3 * sent_before_failure
    assert records[0]["metadata"]["transport_result"] == "partial_or_unknown"


def test_plain_protected_partial_delivery_is_recorded(monkeypatch: pytest.MonkeyPatch) -> None:
    """A source marker without a dedicated audit object must still log a partial handoff."""
    records: list[dict[str, Any]] = []
    chunks: list[bytes] = []
    stopped = False
    monkeypatch.setattr(
        egress, "record_data_access_audit", lambda _request, **kw: records.append(kw)
    )

    def check_current() -> None:
        if stopped:
            raise SourceDeliveryRefusedError("revoked")

    async def emit(scope: Scope, _receive: Receive, send: Send) -> None:
        scope["state"]["source_delivery"] = SourceDeliveryMarker(
            service=None,
            scope=SimpleNamespace(tenant_id="tenant"),
            selected_refs=(),
            purpose=None,
            currentness_checks=(check_current,),
        )
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"abcdef", "more_body": False})

    async def capture(message: Message) -> None:
        nonlocal stopped
        if message["type"] == "http.response.body" and message.get("body"):
            chunks.append(message["body"])
            stopped = True

    async def receive() -> Message:
        return {"type": "http.request", "body": b"", "more_body": False}

    scope: Scope = {
        "type": "http",
        "method": "GET",
        "path": "/selected",
        "query_string": b"",
        "headers": [],
        "state": {},
    }
    asyncio.run(
        egress.TemporaryArtifactEgressMiddleware(emit, chunk_bytes=3)(scope, receive, capture)
    )
    assert chunks == [b"abc"]
    assert len(records) == 1
    assert records[0]["resource_kind"] == "runtime.protected.delivery_attempt"
    assert records[0]["outcome"] == "partial"
    assert records[0]["metadata"]["transport_bytes_handed_off"] == 3


def test_non_bytes_protected_body_is_withheld_before_admission() -> None:
    output: list[dict[str, Any]] = []
    admissions: list[bool] = []

    async def emit(scope: Scope, _receive: Receive, send: Send) -> None:
        def admit(_stack: Any) -> Any:
            admissions.append(True)
            return lambda: None

        egress.mark_source_use_delivery(Request(scope), admit=admit)
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send(
            {
                "type": "http.response.body",
                "body": bytearray(b"private-sentinel"),
                "more_body": False,
            }
        )

    async def capture(message: Message) -> None:
        output.append(dict(message))

    async def receive() -> Message:
        return {"type": "http.request", "body": b"", "more_body": False}

    scope: Scope = {
        "type": "http",
        "method": "GET",
        "path": "/selected",
        "query_string": b"",
        "headers": [],
        "state": {},
    }
    asyncio.run(egress.TemporaryArtifactEgressMiddleware(emit)(scope, receive, capture))
    assert output[0]["status"] == 403
    assert b"private-sentinel" not in b"".join(
        message["body"] for message in output if message["type"] == "http.response.body"
    )
    assert admissions == []


def test_failed_header_send_records_that_temporary_bytes_did_not_start() -> None:
    phases: list[bool] = []

    def mark(_binding: Any, *, may_have_started: bool) -> None:
        phases.append(may_have_started)

    authorization = SimpleNamespace(
        store=SimpleNamespace(mark_send_boundary=mark),
        admit_egress=lambda _stack: None,
    )
    binding = SimpleNamespace(delivery_id="one-delivery")
    prepared = egress._PreparedTemporaryDelivery(authorization, binding, b"selected")

    async def emit(scope: Scope, _receive: Receive, send: Send) -> None:
        scope["state"]["temporary_artifact_egress"] = prepared
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"selected", "more_body": False})

    async def capture(message: Message) -> None:
        if message["type"] == "http.response.start":
            raise ConnectionError("header handoff failed")

    async def receive() -> Message:
        return {"type": "http.request", "body": b"", "more_body": False}

    scope: Scope = {
        "type": "http",
        "method": "GET",
        "path": "/selected",
        "query_string": b"",
        "headers": [],
        "state": {},
    }
    with pytest.raises(ConnectionError, match="header handoff failed"):
        asyncio.run(egress.TemporaryArtifactEgressMiddleware(emit)(scope, receive, capture))
    assert phases == [False]


def test_protected_staging_limit_refuses_all_fragments_before_release() -> None:
    output: list[dict[str, Any]] = []
    admitted: list[bool] = []

    async def emit(scope: Scope, _receive: Receive, send: Send) -> None:
        def admit(_stack: Any) -> Any:
            admitted.append(True)
            return lambda: None

        egress.mark_source_use_delivery(Request(scope), admit=admit)
        await send(
            {
                "type": "http.response.start",
                "status": 200,
                "headers": [(b"content-encoding", b"gzip")],
            }
        )
        await send({"type": "http.response.body", "body": b"PRIVATE_ONE", "more_body": True})
        await send({"type": "http.response.body", "body": b"PRIVATE_TWO", "more_body": False})

    async def capture(message: Message) -> None:
        output.append(dict(message))

    async def receive() -> Message:
        return {"type": "http.request", "body": b"", "more_body": False}

    scope: Scope = {
        "type": "http",
        "method": "GET",
        "path": "/selected",
        "query_string": b"",
        "headers": [],
        "state": {},
    }
    asyncio.run(
        egress.TemporaryArtifactEgressMiddleware(emit, staging_bytes=15)(scope, receive, capture)
    )
    assert output[0]["status"] == 413
    body = b"".join(
        message["body"] for message in output if message["type"] == "http.response.body"
    )
    assert b"protected_staging_capacity_exceeded" in body
    assert b"PRIVATE_ONE" not in body and b"PRIVATE_TWO" not in body
    assert admitted == [True]


def test_staging_capacity_does_not_disclose_size_after_source_revocation() -> None:
    output: list[dict[str, Any]] = []

    async def emit(scope: Scope, _receive: Receive, send: Send) -> None:
        def admit(_stack: Any) -> Any:
            raise SourceDeliveryRefusedError("revoked")

        egress.mark_source_use_delivery(Request(scope), admit=admit)
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"private-sentinel", "more_body": False})

    async def capture(message: Message) -> None:
        output.append(dict(message))

    async def receive() -> Message:
        return {"type": "http.request", "body": b"", "more_body": False}

    scope: Scope = {
        "type": "http",
        "method": "GET",
        "path": "/selected",
        "query_string": b"",
        "headers": [],
        "state": {},
    }
    asyncio.run(
        egress.TemporaryArtifactEgressMiddleware(emit, staging_bytes=4)(scope, receive, capture)
    )
    assert output[0]["status"] == 403
    body = b"".join(
        message["body"] for message in output if message["type"] == "http.response.body"
    )
    assert b"source_delivery_right_not_current" in body
    assert b"private-sentinel" not in body
    assert b"observed_bytes" not in body


def test_many_tiny_source_fragments_share_one_bounded_staging_buffer() -> None:
    output: list[dict[str, Any]] = []
    admissions: list[bool] = []

    async def emit(scope: Scope, _receive: Receive, send: Send) -> None:
        def admit(_stack: Any) -> Any:
            admissions.append(True)
            return lambda: None

        egress.mark_source_use_delivery(Request(scope), admit=admit)
        await send(
            {
                "type": "http.response.start",
                "status": 200,
                "headers": [(b"content-encoding", b"gzip")],
            }
        )
        for _ in range(256):
            await send({"type": "http.response.body", "body": b"x", "more_body": True})
        await send({"type": "http.response.body", "body": b"", "more_body": False})

    async def capture(message: Message) -> None:
        output.append(dict(message))

    async def receive() -> Message:
        return {"type": "http.request", "body": b"", "more_body": False}

    scope: Scope = {
        "type": "http",
        "method": "GET",
        "path": "/selected",
        "query_string": b"",
        "headers": [],
        "state": {},
    }
    asyncio.run(
        egress.TemporaryArtifactEgressMiddleware(emit, staging_bytes=256, chunk_bytes=16)(
            scope, receive, capture
        )
    )
    bodies = [message["body"] for message in output if message["type"] == "http.response.body"]
    assert bodies == [b"x" * 16] * 16
    assert len(admissions) == 16


def test_raw_and_staging_budgets_are_independently_configured(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("POLISYOS_RUNTIME_RAW_ADMISSION_BYTES", "9")
    monkeypatch.setenv("POLISYOS_RUNTIME_PROTECTED_STAGING_BYTES", "4")
    assert raw_semantic_limit() == 9
    assert protected_staging_limit() == 4
    monkeypatch.setenv("POLISYOS_RUNTIME_PROTECTED_STAGING_BYTES", "0")
    with pytest.raises(ValueError, match="positive"):
        protected_staging_limit()
