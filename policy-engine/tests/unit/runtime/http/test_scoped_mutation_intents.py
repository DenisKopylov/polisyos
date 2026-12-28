"""Exercise scoped intent ownership and mandatory operation keys through ASGI."""

from __future__ import annotations

from pathlib import Path

import pytest
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, Response
from fastapi.testclient import TestClient

from polisyos.core.security import AccessScope
from polisyos.runtime.http import mutation_policy
from polisyos.runtime.http.mutation_policy import (
    MutationProtectionMiddleware,
    RuntimeIdempotencyStore,
    RuntimeMutationAuditTrail,
    RuntimeRateLimiter,
)
from polisyos.runtime.http.security import build_fixture_identity_claims

RUNS = "/api/v1/control/runs"
REISSUE = "/api/v1/control/runs/run-1/reissue"
LEX = "/api/v1/control/lex/trigger"
INGEST = "/api/v1/control/data/ingest"


def _client(root: Path, calls: list[str]) -> TestClient:
    app = FastAPI()
    app.add_middleware(
        MutationProtectionMiddleware,
        rate_limiter=RuntimeRateLimiter(write_limit=100),
        idempotency_store=RuntimeIdempotencyStore(root=root / "idempotency"),
        audit_trail=RuntimeMutationAuditTrail(path=root / "audit.jsonl"),
    )

    @app.middleware("http")
    async def verified_fixture_scope(request: Request, call_next):
        claims = build_fixture_identity_claims().model_copy(
            update={
                "sub": request.headers.get("X-Fixture-Subject", "alice"),
                "tenant_id": request.headers.get("X-Fixture-Tenant", "tenant-a"),
                "cell_id": request.headers.get("X-Fixture-Cell", "cell-a"),
                "iss": request.headers.get("X-Fixture-Issuer", "https://issuer-a.example"),
            }
        )
        scope = AccessScope.from_user_claims(claims)
        request.state.access_scope = scope
        request.state.user_claims = claims
        if request.headers.get("X-Fixture-Missing-Effective-Scope") != "yes":
            request.state.authz_effective_scope = scope
        return await call_next(request)

    async def execute(request: Request) -> Response:
        calls.append(str(request.url.path))
        if request.query_params.get("fail") == "yes":
            return Response(b"{", media_type="application/json")
        return JSONResponse({"call": len(calls), "path": str(request.url.path)})

    for path in (RUNS, REISSUE, LEX, INGEST):
        app.add_api_route(path, execute, methods=["POST"])
    return TestClient(app)


@pytest.mark.parametrize("path", [RUNS, REISSUE])
def test_intent_replay_is_bound_to_principal_cell_and_exact_request(
    tmp_path: Path, path: str
) -> None:
    calls: list[str] = []
    client = _client(tmp_path, calls)
    key = {"X-Idempotency-Key": "same-intent"}
    first = client.post(path, headers=key, json={"value": 1})
    same = client.post(path, headers=key, json={"value": 1})
    assert first.status_code == same.status_code == 200
    assert same.json() == first.json()
    assert same.headers["X-Idempotent-Replay"] == "true"
    for changed in (
        {"X-Fixture-Subject": "bob"},
        {"X-Fixture-Cell": "cell-b"},
        {"X-Fixture-Tenant": "tenant-b"},
        {"X-Fixture-Issuer": "https://issuer-b.example"},
    ):
        fresh = client.post(path, headers={**key, **changed}, json={"value": 1})
        assert fresh.status_code == 200
        assert fresh.headers.get("X-Idempotent-Replay") is None
    assert len(calls) == 5
    for changed in (
        client.post(path + "?other=1", headers=key, json={"value": 1}),
        client.post(path, headers={**key, "Content-Type": "text/plain"}, content=b'{"value":1}'),
        client.post(path, headers=key, json={"value": 2}),
    ):
        assert changed.status_code == 409
        assert changed.json()["code"] == "idempotency_key_reused"
    assert len(calls) == 5


@pytest.mark.parametrize("path", [RUNS, REISSUE])
def test_standard_key_also_has_a_scoped_owner(tmp_path: Path, path: str) -> None:
    calls: list[str] = []
    client = _client(tmp_path, calls)
    headers = {"Idempotency-Key": "same-intent"}
    assert client.post(path, headers=headers, json={"value": 1}).status_code == 200
    replay = client.post(path, headers=headers, json={"value": 1})
    assert replay.status_code == 200
    assert replay.headers["X-Idempotent-Replay"] == "true"
    assert calls == [path]
    records = list((tmp_path / "idempotency" / ".scoped-intents").glob("*.json"))
    assert len(records) == 1


def test_missing_scope_or_ambiguous_keys_never_dispatch(tmp_path: Path) -> None:
    calls: list[str] = []
    client = _client(tmp_path, calls)
    missing = client.post(
        REISSUE,
        headers={"X-Idempotency-Key": "intent", "X-Fixture-Missing-Effective-Scope": "yes"},
        json={},
    )
    assert missing.status_code == 403
    assert missing.json()["code"] == "operation_intent_scope_unavailable"
    ambiguous = client.post(
        REISSUE,
        headers={"X-Idempotency-Key": "intent", "Idempotency-Key": "intent"},
        json={},
    )
    assert ambiguous.status_code == 422
    assert calls == []


def test_unscoped_legacy_record_requires_owner_reconciliation(tmp_path: Path) -> None:
    calls: list[str] = []
    client = _client(tmp_path, calls)
    key = mutation_policy._cache_key(
        tenant_id="tenant-a", method="POST", path=REISSUE, idempotency_key="legacy"
    )
    (tmp_path / "idempotency" / f"{key}.json").write_text("{}", encoding="utf-8")
    response = client.post(REISSUE, headers={"X-Idempotency-Key": "legacy"}, json={})
    assert response.status_code == 409
    assert response.json()["code"] == "operation_intent_legacy_scope_unverifiable"
    assert calls == []


@pytest.mark.parametrize("path", [RUNS, REISSUE, LEX])
def test_repeatable_state_change_requires_a_durable_intent_key(tmp_path: Path, path: str) -> None:
    calls: list[str] = []
    client = _client(tmp_path, calls)
    first = client.post(path, json={})
    second = client.post(path + "?fail=yes", json={})
    for rejected in (first, second):
        assert rejected.status_code == 422
        assert rejected.json()["code"] == "operation_intent_key_required"
    assert calls == []


def test_ingest_key_does_not_bypass_a_missing_owner(tmp_path: Path) -> None:
    calls: list[str] = []
    client = _client(tmp_path, calls)
    for headers in ({}, {"X-Idempotency-Key": "legacy"}):
        result = client.post(INGEST, headers=headers, json={})
        assert result.status_code == 422
        assert result.json()["code"] == "ingestion_intent_key_required"
    unavailable = client.post(INGEST, headers={"Idempotency-Key": "intent"}, json={})
    assert unavailable.status_code == 503
    assert unavailable.json()["code"] == "ingestion_intent_owner_unavailable"
    assert calls == []
