"""Recover an ordinary user's durable NL admission through the served authorization path."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from threading import Event
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any
from uuid import uuid4

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from fastapi.testclient import TestClient

from polisyos.core.security import (
    CellRegistry,
    CellSpec,
    CellTier,
    SPIFFEIdentityProvider,
    TenantSpec,
)
from polisyos.runtime.http.app import create_runtime_api_app
from tests._helpers.candidate_cycle_source_profile import (
    build_candidate_cycle_catalog_serving_source,
)
from tests.integration.runtime.http.test_control_job_status_audience import _CanonicalPolicy

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from polisyos.core.catalog import CatalogServingSourceSelection

_TENANT = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
_OTHER_TENANT = "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb"
_ISSUER = "https://recovery-primary.test"
_LAUNCH = "/api/v1/control/runs/nl"
_RECOVERY = "/api/v1/control/admission-attempts"
_KEY = "ordinary-admission-recovery"
_BODY = {
    "request": "Compare a small library booking trial with the current allocation.",
    "llm_model": "gpt-5-mini",
    "execution_profile": "dev",
    "max_iterations": 1,
}


def _client(
    root: Path,
    monkeypatch: pytest.MonkeyPatch,
    catalog: CatalogServingSourceSelection,
    cell: CellSpec,
    issuer: str = _ISSUER,
) -> tuple[TestClient, Callable[..., dict[str, str]]]:
    registry = CellRegistry()
    registry.register_cell(cell)
    for tenant in (_TENANT, _OTHER_TENANT):
        registry.register_tenant(
            TenantSpec(tenant_id=tenant, name=tenant, region=cell.region), cell.cell_id
        )

    signing_key = Ed25519PrivateKey.generate()
    provider = SPIFFEIdentityProvider(
        keycloak_issuer_url=issuer,
        keycloak_jwks_uri=f"{issuer}/jwks",
        expected_audience="polisyos-web",
        allowed_jwt_kids=frozenset({"recovery-test-key"}),
    )
    # Supply a fixture public key locally. The normal provider verifies the token.
    picked_key = SimpleNamespace(key=signing_key.public_key())
    jwks = SimpleNamespace(get_signing_key_from_jwt=lambda _: picked_key)
    monkeypatch.setattr(provider, "_get_jwks_client", lambda _: jwks)
    app = create_runtime_api_app(
        cas_root=root / "cas",
        core_runs_root=root / "cas" / "runs",
        enable_security_middlewares=True,
        allow_fixture_identity=False,
        cell_registry=registry,
        identity_provider=provider,
        opa_client=_CanonicalPolicy(),
        repo_root=root,
        catalog_source_selection=catalog,
    )

    def headers(
        *,
        subject: str = "analyst-author",
        tenant: str = _TENANT,
        role: str = "polisyos_analyst",
        key: str = _KEY,
    ) -> dict[str, str]:
        now = datetime.now(UTC)
        token = jwt.encode(
            {
                "iss": issuer,
                "aud": "polisyos-web",
                "sub": subject,
                "tenant_id": tenant,
                "cell_id": cell.cell_id,
                "realm_access": {"roles": [role]},
                "amr": ["otp"],
                "iat": now - timedelta(seconds=1),
                "exp": now + timedelta(minutes=5),
                "jti": uuid4().hex,
            },
            signing_key,
            algorithm="EdDSA",
            headers={"kid": "recovery-test-key"},
        )
        return {"Authorization": f"Bearer {token}", "X-Tenant-ID": tenant, "Idempotency-Key": key}

    return TestClient(app), headers


def _verify_pending_attempt_is_available(
    launcher: TestClient,
    sign: Callable[..., dict[str, str]],
    reader: TestClient,
    sign_reader: Callable[..., dict[str, str]],
    patch: pytest.MonkeyPatch,
) -> None:
    """Hold one real launch at the committed claim before any job is created."""
    store = launcher.app.state._control_service._control_store
    start = store.start_pre_admission_attempt
    stored = Event()
    release = Event()

    def hold_after_start(**kwargs: Any) -> Any:
        record, created = start(**kwargs)
        assert created and record.status == "started"
        stored.set()
        if not release.wait(20):
            raise TimeoutError("test did not release its held NL launch")
        return record, created

    key = "temporarily-held-admission"
    patch.setattr(store, "start_pre_admission_attempt", hold_after_start)
    with ThreadPoolExecutor(max_workers=1) as executor:
        launching = executor.submit(launcher.post, _LAUNCH, headers=sign(key=key), json=_BODY)
        try:
            assert stored.wait(15)
            pending = reader.get(f"{_RECOVERY}/by-idempotency-key", headers=sign_reader(key=key))
            assert pending.status_code == 200, pending.text
            attempt = pending.json()
            assert attempt["job_id"] is None
            assert attempt["status"] == "started"
            assert [event["event_type"] for event in attempt["history"]] == ["started"]
            by_id = reader.get(f"{_RECOVERY}/{attempt['attempt_id']}", headers=sign_reader())
            assert by_id.status_code == 200, by_id.text
            assert by_id.json()["history"] == attempt["history"]
        finally:
            release.set()
        accepted = launching.result(timeout=20)
    assert accepted.status_code == 200, accepted.text
    assert accepted.json()["status"] == "accepted"


@pytest.mark.integration
def test_nl_recovery_reopens_owned_attempt_for_a_fresh_verified_reviewer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Exercise both consumer locators after a generated ordinary admission."""
    monkeypatch.setenv("POLISYOS_EXECUTION_PROFILE", "dev")
    monkeypatch.setenv("POLISYOS_CONTROL_WORKER_BACKEND", "external")
    monkeypatch.setenv("POLISYOS_CONTROL_STATE_STORE_BACKEND", "sqlite")
    monkeypatch.setenv("POLISYOS_CONTROL_SQLITE_PATH", str(tmp_path / "attempts.sqlite3"))
    monkeypatch.setenv("POLISYOS_LLM_SIMULATION_MODE", "1")
    monkeypatch.setenv("POLISYOS_CACHE_HOME", str(tmp_path / "cache"))
    catalog, _ = build_candidate_cycle_catalog_serving_source(tmp_path)
    source_cell = CellSpec(tier=CellTier.SHARED, region="us-gov-west-1")
    launcher, sign = _client(tmp_path, monkeypatch, catalog, source_cell)
    open_key = f"{_RECOVERY}/by-idempotency-key"

    with launcher:
        original = sign()
        launch = launcher.post(_LAUNCH, headers=original, json=_BODY)
        assert launch.status_code == 200, launch.text
        assert launch.json()["status"] == "accepted"
        attempt_id = launch.headers["X-Control-Admission-Attempt-ID"]

        admin_signature = {"subject": "admin-author", "role": "polisyos_admin", "key": "admin-key"}
        admin_launch = launcher.post(_LAUNCH, headers=sign(**admin_signature), json=_BODY)
        assert admin_launch.status_code == 200, admin_launch.text
        no_attempt_key = "refused-before-admission"
        incomplete = launcher.post(
            _LAUNCH, headers=sign(key=no_attempt_key), json={"request": _BODY["request"]}
        )
        assert incomplete.status_code == 422, incomplete.text
        assert incomplete.headers["X-Control-Pre-Admission-Outcome"] == "not_created"

        pending_reader, sign_pending = _client(tmp_path, monkeypatch, catalog, source_cell)
        with pending_reader, monkeypatch.context() as patch:
            _verify_pending_attempt_is_available(
                launcher, sign, pending_reader, sign_pending, patch
            )

        # Reproduce the R04 writer contract: the attempt has a v1 intent, while
        # the real job created by the launch carries its verified issuer.
        store = launcher.app.state._control_service._control_store
        start = store.start_pre_admission_attempt

        def old_start(**kwargs: Any) -> Any:
            intent = dict(kwargs["intent_binding"])
            intent.pop("actor_issuer_sha256")
            intent["schema_version"] = "polisyos.runtime.control_pre_admission_intent.v1"
            return start(**{**kwargs, "intent_binding": intent})

        old_key = "r04-historical-attempt"
        with monkeypatch.context() as patch:
            patch.setattr(store, "start_pre_admission_attempt", old_start)
            old_launch = launcher.post(_LAUNCH, headers=sign(key=old_key), json=_BODY)
        assert old_launch.status_code == 200, old_launch.text

    resumed, sign_fresh = _client(tmp_path, monkeypatch, catalog, source_cell)
    exact = f"{_RECOVERY}/{attempt_id}"
    with resumed:
        fresh = sign_fresh()
        assert fresh["Authorization"] != original["Authorization"]
        by_key = resumed.get(open_key, headers=fresh)
        assert by_key.status_code == 200, by_key.text
        assert by_key.headers["Cache-Control"] == "no-store"
        attempt = by_key.json()
        assert attempt["attempt_id"] == attempt_id
        assert attempt["run_id"] == launch.json()["run_id"]
        assert attempt["job_id"] == launch.json()["job_id"]
        assert attempt["status"] == "admitted"
        assert [event["event_type"] for event in attempt["history"]] == ["started", "admitted"]

        # Composer continues using the attempt ID after it clears the key.
        without_key = {name: value for name, value in fresh.items() if name != "Idempotency-Key"}
        by_id = resumed.get(exact, headers=without_key)
        assert by_id.status_code == 200, by_id.text
        assert by_id.headers["Cache-Control"] == "no-store"
        assert by_id.json()["history"] == attempt["history"]

        replay = resumed.post(_LAUNCH, headers=sign_fresh(), json=_BODY)
        assert replay.status_code == 200, replay.text
        assert replay.headers["X-Control-Admission-Attempt-ID"] == attempt_id
        assert replay.json()["job_id"] == attempt["job_id"]
        changed = resumed.post(
            _LAUNCH, headers=sign_fresh(), json={**_BODY, "request": "Compare a different trial."}
        )
        assert changed.status_code == 409, changed.text
        assert changed.headers["X-Control-Admission-Attempt-ID"] == attempt_id

        missing = resumed.get(open_key, headers=sign_fresh(key=no_attempt_key))
        assert missing.status_code == 404, missing.text
        assert missing.headers["Cache-Control"] == "no-store"
        assert "history" not in missing.json()

        for path in (open_key, exact):
            for out_of_scope in (
                sign_fresh(subject="other-analyst"),
                sign_fresh(tenant=_OTHER_TENANT),
            ):
                refusal = resumed.get(path, headers=out_of_scope)
                assert refusal.status_code == 404, refusal.text
                assert "history" not in refusal.json()
            for role in ("polisyos_viewer", "polisyos_service"):
                refusal = resumed.get(path, headers=sign_fresh(role=role))
                assert refusal.status_code == 403, refusal.text
                assert "history" not in refusal.json()
        admin_open = resumed.get(open_key, headers=sign_fresh(**admin_signature))
        assert admin_open.status_code == 200, admin_open.text
        assert admin_open.json()["job_id"] == admin_launch.json()["job_id"]

        old = resumed.get(open_key, headers=sign_fresh(key=old_key))
        assert old.status_code == 200, old.text
        assert old.json()["job_id"] == old_launch.json()["job_id"]
        old_attempt_id = old.json()["attempt_id"]
        old_replay = resumed.post(_LAUNCH, headers=sign_fresh(key=old_key), json=_BODY)
        assert old_replay.status_code == 200, old_replay.text
        assert old_replay.headers["X-Control-Admission-Attempt-ID"] == old_attempt_id
        assert old_replay.json()["job_id"] == old_launch.json()["job_id"]

    other_issuer, sign_foreign = _client(
        tmp_path, monkeypatch, catalog, source_cell, issuer="https://recovery-secondary.test"
    )
    with other_issuer:
        assert other_issuer.get("/api/v1/auth/me", headers=sign_foreign()).status_code == 200
        for path in (open_key, exact):
            refusal = other_issuer.get(path, headers=sign_foreign())
            assert refusal.status_code == 404, refusal.text
            assert "history" not in refusal.json()
        refused_replay = other_issuer.post(_LAUNCH, headers=sign_foreign(), json=_BODY)
        assert refused_replay.status_code >= 400, refused_replay.text
        assert "X-Control-Admission-Attempt-ID" not in refused_replay.headers
        assert "job_id" not in refused_replay.json()
        foreign_old = other_issuer.get(open_key, headers=sign_foreign(key=old_key))
        assert foreign_old.status_code == 404, foreign_old.text
        assert "job_id" not in foreign_old.json()

    foreign_cell, sign_other_cell = _client(
        tmp_path, monkeypatch, catalog, CellSpec(tier=CellTier.SHARED, region=source_cell.region)
    )
    with foreign_cell:
        for path in (open_key, exact):
            refusal = foreign_cell.get(path, headers=sign_other_cell())
            assert refusal.status_code == 404, refusal.text
            assert "history" not in refusal.json()
