"""A timed-out CAS owner must never start a late HTTP handoff."""

from __future__ import annotations

import asyncio
import threading
from functools import partial
from typing import TYPE_CHECKING, Any

import anyio
import pytest

from polisyos.runtime.http.artifact_handoff import ArtifactHandoff, ArtifactHandoffClosedError

if TYPE_CHECKING:
    from starlette.types import Message


def test_aborted_owner_cannot_send_after_dependency_timeout() -> None:
    async def scenario() -> None:
        messages: list[dict[str, Any]] = []
        continue_owner = threading.Event()

        async def send(message: Message) -> None:
            messages.append(dict(message))

        handoff = ArtifactHandoff(send, token=anyio.lowlevel.current_token(), timeout_seconds=1)

        def late_callback() -> None:
            assert continue_owner.wait(2)
            with pytest.raises(ArtifactHandoffClosedError):
                handoff.send({"type": "http.response.start", "status": 200, "headers": []})

        worker = asyncio.create_task(anyio.to_thread.run_sync(late_callback))
        observed = await anyio.to_thread.run_sync(handoff.abort)
        continue_owner.set()
        await worker
        assert handoff.stop_requested()
        assert not observed.headers_attempted
        assert not observed.body_attempted
        assert observed.body_bytes_handed_off == 0
        assert messages == []

    asyncio.run(scenario())


def test_abort_waits_for_inflight_handoff_and_then_refuses_next_chunk() -> None:
    async def scenario() -> None:
        started = asyncio.Event()
        release = asyncio.Event()
        messages: list[dict[str, Any]] = []

        async def send(message: Message) -> None:
            started.set()
            await release.wait()
            messages.append(dict(message))

        handoff = ArtifactHandoff(send, token=anyio.lowlevel.current_token(), timeout_seconds=1)
        worker = asyncio.create_task(
            anyio.to_thread.run_sync(
                handoff.send, {"type": "http.response.start", "status": 200, "headers": []}
            )
        )
        await started.wait()
        abort = asyncio.create_task(anyio.to_thread.run_sync(handoff.abort))
        await anyio.sleep(0.02)
        assert not abort.done()
        release.set()
        await worker
        observed = await abort
        assert observed.headers_attempted and not observed.body_attempted
        assert len(messages) == 1
        with pytest.raises(ArtifactHandoffClosedError):
            await anyio.to_thread.run_sync(
                handoff.send, {"type": "http.response.body", "body": b"private"}
            )
        assert len(messages) == 1

    asyncio.run(scenario())


def test_body_timeout_records_unknown_handoff_without_claiming_delivery() -> None:
    async def scenario() -> None:
        async def send(message: Message) -> None:
            if message["type"] == "http.response.body":
                await anyio.sleep(5)

        handoff = ArtifactHandoff(send, token=anyio.lowlevel.current_token(), timeout_seconds=0.05)
        await anyio.to_thread.run_sync(
            handoff.send, {"type": "http.response.start", "status": 200, "headers": []}
        )
        with pytest.raises(TimeoutError):
            await anyio.to_thread.run_sync(
                handoff.send, {"type": "http.response.body", "body": b"private"}
            )
        observed = await anyio.to_thread.run_sync(handoff.abort)
        assert observed.headers_attempted
        assert observed.body_attempted
        assert observed.body_bytes_handed_off == 0

    asyncio.run(scenario())


def test_expired_source_is_rechecked_on_event_loop_before_send() -> None:
    async def scenario() -> None:
        messages: list[dict[str, Any]] = []
        checks = 0

        async def send(message: Message) -> None:
            messages.append(dict(message))

        def check_live() -> float:
            nonlocal checks
            checks += 1
            if checks == 2:
                raise TimeoutError("source_expired")
            return 1

        handoff = ArtifactHandoff(send, token=anyio.lowlevel.current_token(), timeout_seconds=1)
        with pytest.raises(TimeoutError, match="source_expired"):
            await anyio.to_thread.run_sync(
                partial(
                    handoff.send,
                    {"type": "http.response.start", "status": 200, "headers": []},
                    check_live=check_live,
                )
            )
        assert checks == 2
        assert messages == []

    asyncio.run(scenario())


def test_abort_wins_after_owner_schedules_but_before_actual_send() -> None:
    async def scenario() -> None:
        entered = asyncio.Event()
        release = asyncio.Event()
        messages: list[dict[str, Any]] = []

        async def send(message: Message) -> None:
            messages.append(dict(message))

        async def checkpoint() -> float:
            entered.set()
            await release.wait()
            return 1

        handoff = ArtifactHandoff(send, token=anyio.lowlevel.current_token(), timeout_seconds=1)
        worker = asyncio.create_task(
            anyio.to_thread.run_sync(
                partial(
                    handoff.send,
                    {"type": "http.response.start", "status": 200, "headers": []},
                    checkpoint=checkpoint,
                )
            )
        )
        await entered.wait()
        abort = asyncio.create_task(anyio.to_thread.run_sync(handoff.abort))
        while not handoff.stop_requested():
            await anyio.sleep(0)
        release.set()
        with pytest.raises(ArtifactHandoffClosedError):
            await worker
        observed = await abort
        assert not observed.headers_attempted
        assert messages == []

    asyncio.run(scenario())


def test_timed_out_census_worker_cannot_send_after_real_asgi_response(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from starlette.requests import Request

    from polisyos.core.artifacts import ArtifactID, ArtifactRef
    from polisyos.core.security import AccessScope
    from polisyos.runtime.http import temporary_artifact_egress as egress
    from polisyos.runtime.http.artifact_handoff import mark_artifact_census
    from polisyos.runtime.http.errors import RuntimeDependencyTimeoutError

    continue_owner = threading.Event()
    owner_started = threading.Event()
    workers: list[threading.Thread] = []
    late_refusals: list[str] = []
    messages: list[dict[str, Any]] = []
    ref = ArtifactRef(
        artifact_id=ArtifactID.model_validate("sha256:" + "a" * 64),
        kind="test.ordinary",
        media_type="application/json",
        manifest_profile_sha256="sha256:" + "b" * 64,
    )

    def timed_out_census(*_args: Any, apply: Any, **_kwargs: Any) -> None:
        def delayed() -> None:
            owner_started.set()
            assert continue_owner.wait(2)
            try:
                apply()
            except ArtifactHandoffClosedError:
                late_refusals.append("closed")

        thread = threading.Thread(target=delayed)
        workers.append(thread)
        thread.start()
        assert owner_started.wait(2)
        raise RuntimeDependencyTimeoutError("content_addressed_storage")

    monkeypatch.setattr(egress, "_apply_guarded_artifact_profile_census", timed_out_census)

    async def app(scope: Any, _receive: Any, send: Any) -> None:
        mark_artifact_census(Request(scope), store=object(), ref=ref)
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"private-sentinel", "more_body": False})

    async def capture(message: Message) -> None:
        messages.append(dict(message))

    async def receive() -> Message:
        return {"type": "http.request", "body": b"", "more_body": False}

    scope = {
        "type": "http",
        "method": "GET",
        "path": f"/api/v1/artifacts/{ref.artifact_id}/content",
        "query_string": b"",
        "headers": [],
        "state": {
            "access_scope": AccessScope.for_service(
                tenant_id="test-tenant", cell_id="test-cell", spiffe_id="spiffe://test/client"
            )
        },
    }
    asyncio.run(egress.TemporaryArtifactEgressMiddleware(app)(scope, receive, capture))
    assert messages[0]["status"] == 503
    prior = list(messages)
    continue_owner.set()
    for worker in workers:
        worker.join(timeout=2)
        assert not worker.is_alive()
    assert late_refusals == ["closed"]
    assert messages == prior
    assert b"private-sentinel" not in b"".join(
        message["body"] for message in messages if message["type"] == "http.response.body"
    )
