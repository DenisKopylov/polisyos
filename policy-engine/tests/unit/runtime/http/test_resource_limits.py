"""Exercise the advertised and enforced sizes with deployment overrides."""

import asyncio

import pytest
from starlette.requests import Request

from polisyos.runtime.http.authz_middleware import _capture_and_replay_body
from polisyos.runtime.http.errors import RuntimeHTTPError
from polisyos.runtime.http.resource_binding import _resolve_body_ceiling
from polisyos.runtime.http.resource_limits import (
    authorization_body_limit,
    nl_execution_limits,
    runtime_constraints,
)
from polisyos.runtime.http.services.artifact_inspector import _normalize_preview_limit


def test_live_ceilings_apply_to_discovery_and_execution(monkeypatch):
    for n in (2, 5):
        monkeypatch.setenv("POLISYOS_RUNTIME_NL_MAX_PARALLEL_MODELS", str(n))
        monkeypatch.setenv("POLISYOS_RUNTIME_NL_MAX_ITERATIONS", str(n + 1))
        monkeypatch.setenv("POLISYOS_RUNTIME_PREVIEW_MAX_BYTES", str(n * 1024))
        assert runtime_constraints() == {
            "max_parallel_models": n,
            "max_nl_iterations": n + 1,
            "artifact_preview_max_bytes": n * 1024,
        }
        assert nl_execution_limits(10, 16) == (n + 1, n)
        assert nl_execution_limits(1, 1) == (1, 1)
        assert _normalize_preview_limit(12000, default_value=12000) == n * 1024
        assert _normalize_preview_limit(1024, default_value=12000) == 1024
    monkeypatch.setenv("POLISYOS_RUNTIME_NL_MAX_ITERATIONS", "10000")
    assert nl_execution_limits(100, 10) == (10, 5)
    monkeypatch.setenv("POLISYOS_RUNTIME_PREVIEW_MAX_BYTES", "1")
    with pytest.raises(ValueError):
        runtime_constraints()

    from polisyos.runtime.http.app import RuntimeBootstrapError, create_runtime_api_app

    with pytest.raises(RuntimeBootstrapError, match="capacity profile"):
        create_runtime_api_app()


def test_chunked_input_uses_the_bound_ceiling_on_replay(monkeypatch):
    monkeypatch.setenv("POLISYOS_RUNTIME_AUTHZ_MAX_BODY_BYTES", "4")
    selected = authorization_body_limit()
    monkeypatch.setenv("POLISYOS_RUNTIME_AUTHZ_MAX_BODY_BYTES", "3")
    assert _resolve_body_ceiling(None) == 3
    assert _resolve_body_ceiling(selected) == 4

    async def run(limit):
        chunks = iter([b"a", b"bc", b"d"])

        async def receive():
            chunk = next(chunks)
            return {"type": "http.request", "body": chunk, "more_body": chunk != b"d"}

        body, replay = await _capture_and_replay_body(
            Request({"type": "http", "headers": []}), receive, ceiling=limit
        )
        assert (await replay())["body"] == body == b"abcd"
        assert (await replay())["body"] == b""

    asyncio.run(run(_resolve_body_ceiling(selected)))
    with pytest.raises(RuntimeHTTPError) as caught:
        asyncio.run(run(_resolve_body_ceiling(None)))
    assert caught.value.status_code == 413
