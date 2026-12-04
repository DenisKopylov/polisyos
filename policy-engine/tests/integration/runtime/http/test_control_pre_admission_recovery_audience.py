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
from polisyos.runtime.http.authorization import (
    DEPLOYMENT_SERVICE_AUTHORIZATION_SOURCE,
    DeploymentPrincipalGrantResolver,
)
from polisyos.runtime.http.permissions import RuntimePermission
from polisyos.runtime.http.services.control import temporal_scope
from tests._helpers.candidate_cycle_source_profile import (
    build_candidate_cycle_catalog_serving_source,
)
from tests.integration.runtime.http.test_control_job_status_audience import _CanonicalPolicy

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from httpx import Response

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


def _r04_intent(binding: dict[str, Any]) -> dict[str, Any]:
    """Keep the launch path while projecting its persisted intent to R04."""
    intent = dict(binding)
    intent.pop("actor_issuer_sha256")
    intent.pop("actor_user_recovery")
    intent["schema_version"] = "polisyos.runtime.control_pre_admission_intent.v1"
    return intent


def _verify_pending_attempt_recovery(
    launcher: TestClient,
    sign: Callable[..., dict[str, str]],
    reader: TestClient,
    sign_reader: Callable[..., dict[str, str]],
    patch: pytest.MonkeyPatch,
    *,
    key: str,
    historical_intent: bool = False,
) -> Response:
    """Hold one real launch at the committed claim before any job is created."""
    store = launcher.app.state._control_service._control_store
    start = store.start_pre_admission_attempt
    stored = Event()
    release = Event()
    attempt_ids: list[str] = []

    def hold_after_start(**kwargs: Any) -> Any:
        if historical_intent:
            # R04 persisted a v1 intent and recorded the issuer when it enqueued the job.
            kwargs["intent_binding"] = _r04_intent(kwargs["intent_binding"])
        record, created = start(**kwargs)
        assert created and record.status == "started"
        attempt_ids.append(record.attempt_id)
        stored.set()
        if not release.wait(20):
            raise TimeoutError("test did not release its held NL launch")
        return record, created

    patch.setattr(store, "start_pre_admission_attempt", hold_after_start)
    with ThreadPoolExecutor(max_workers=1) as executor:
        launching = executor.submit(launcher.post, _LAUNCH, headers=sign(key=key), json=_BODY)
        try:
            assert stored.wait(15)
            key_path = f"{_RECOVERY}/by-idempotency-key"
            id_path = f"{_RECOVERY}/{attempt_ids[0]}"

            if historical_intent:
                reader_store = reader.app.state._control_service._control_store
                retained = reader_store.get_pre_admission_attempt(attempt_ids[0])
                assert retained is not None and retained.status == "started"
                assert retained.job_id is None
                for role in ("polisyos_analyst", "polisyos_admin"):
                    for path in (key_path, id_path):
                        missing_basis = reader.get(path, headers=sign_reader(key=key, role=role))
                        assert missing_basis.status_code == 404, missing_basis.text
                        assert "history" not in missing_basis.json()
                retry = reader.post(_LAUNCH, headers=sign_reader(key=key), json=_BODY)
                assert retry.status_code == 404, retry.text
                assert "X-Control-Admission-Attempt-ID" not in retry.headers
                assert "job_id" not in retry.json()
                assert "X-Control-Pre-Admission-Outcome" not in retry.headers
                early_failure = reader.post(
                    _LAUNCH, headers=sign_reader(key=key), json={"request": _BODY["request"]}
                )
                assert early_failure.status_code == 422, early_failure.text
                assert "X-Control-Pre-Admission-Outcome" not in early_failure.headers
            else:
                pending = reader.get(key_path, headers=sign_reader(key=key))
                assert pending.status_code == 200, pending.text
                attempt = pending.json()
                assert attempt["attempt_id"] == attempt_ids[0]
                assert attempt["job_id"] is None
                assert attempt["status"] == "started"
                assert [event["event_type"] for event in attempt["history"]] == ["started"]
                by_id = reader.get(id_path, headers=sign_reader())
                assert by_id.status_code == 200, by_id.text
                assert by_id.json()["history"] == attempt["history"]
        finally:
            release.set()
        accepted = launching.result(timeout=20)
    assert accepted.status_code == 200, accepted.text
    assert accepted.json()["status"] == "accepted"
    return accepted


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
        old_key = "r04-historical-attempt"
        with pending_reader:
            with monkeypatch.context() as patch:
                _verify_pending_attempt_recovery(
                    launcher, sign, pending_reader, sign_pending, patch, key="held-current-attempt"
                )
            with monkeypatch.context() as patch:
                old_launch = _verify_pending_attempt_recovery(
                    launcher,
                    sign,
                    pending_reader,
                    sign_pending,
                    patch,
                    key=old_key,
                    historical_intent=True,
                )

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

        admin_as_author = {"role": "polisyos_admin"}
        elevated = resumed.get(open_key, headers=sign_fresh(**admin_as_author))
        assert elevated.status_code == 200, elevated.text
        assert elevated.json()["job_id"] == attempt["job_id"]
        elevated_replay = resumed.post(_LAUNCH, headers=sign_fresh(**admin_as_author), json=_BODY)
        assert elevated_replay.status_code == 200, elevated_replay.text
        assert elevated_replay.json()["job_id"] == attempt["job_id"]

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

        # The actual external grant resolver changes the source of launch
        # authority for the same verified issuer, user and scoped deployment.
        resumed.app.state.runtime_deployment_principal_grants = DeploymentPrincipalGrantResolver(
            (
                (
                    (_ISSUER, "polisyos-web", "analyst-author", _TENANT, source_cell.cell_id),
                    (RuntimePermission.RUNS_LAUNCH,),
                ),
            )
        )
        refused_human_replay = resumed.post(_LAUNCH, headers=sign_fresh(), json=_BODY)
        assert refused_human_replay.status_code == 404, refused_human_replay.text
        assert "X-Control-Admission-Attempt-ID" not in refused_human_replay.headers
        assert "X-Control-Pre-Admission-Outcome" not in refused_human_replay.headers
        assert "job_id" not in refused_human_replay.json()

        service = {"key": "service-origin"}
        service_launch = resumed.post(_LAUNCH, headers=sign_fresh(**service), json=_BODY)
        service_replay = resumed.post(_LAUNCH, headers=sign_fresh(**service), json=_BODY)
        assert service_launch.status_code == 200, service_launch.text
        assert service_replay.status_code == 200, service_replay.text
        assert service_launch.json()["job_id"] == service_replay.json()["job_id"]
        denied_service_read = resumed.get(open_key, headers=sign_fresh(**service))
        assert denied_service_read.status_code == 403, denied_service_read.text

        legacy_service = {"key": "r04-service-origin"}
        control = resumed.app.state._control_service
        store = control._control_store
        start = store.start_pre_admission_attempt

        def start_historical_service(**kwargs: Any) -> Any:
            kwargs["intent_binding"] = _r04_intent(kwargs["intent_binding"])
            return start(**kwargs)

        with monkeypatch.context() as patch:
            patch.setattr(store, "start_pre_admission_attempt", start_historical_service)
            legacy_launch = resumed.post(_LAUNCH, headers=sign_fresh(**legacy_service), json=_BODY)
        assert legacy_launch.status_code == 200, legacy_launch.text
        created = store.get_job_created_event_payload(legacy_launch.json()["job_id"])
        permission = created["execution_intent_binding"]["authorization_receipt"][
            "permission_snapshot"
        ]
        assert permission["roles"] == ["analyst"]
        assert permission["authorization_source"] == DEPLOYMENT_SERVICE_AUTHORIZATION_SOURCE
        legacy_replay = resumed.post(_LAUNCH, headers=sign_fresh(**legacy_service), json=_BODY)
        assert legacy_replay.status_code == 200, legacy_replay.text
        legacy_attempt_id = legacy_launch.headers["X-Control-Admission-Attempt-ID"]
        assert legacy_replay.headers["X-Control-Admission-Attempt-ID"] == legacy_attempt_id
        assert legacy_replay.json()["job_id"] == legacy_launch.json()["job_id"]

        with monkeypatch.context() as patch:
            patch.setattr(resumed.app.state, "runtime_deployment_principal_grants", None)
            for path in (open_key, f"{_RECOVERY}/{legacy_attempt_id}"):
                human_read = resumed.get(path, headers=sign_fresh(**legacy_service))
                assert human_read.status_code == 404, human_read.text
                assert human_read.headers["Cache-Control"] == "no-store"
                assert "history" not in human_read.json()
            human_replay = resumed.post(_LAUNCH, headers=sign_fresh(**legacy_service), json=_BODY)
            assert human_replay.status_code == 404, human_replay.text
            assert "X-Control-Admission-Attempt-ID" not in human_replay.headers
            assert "job_id" not in human_replay.json()

        read_payload = temporal_scope.read_nl_job_payload

        def read_payload_without_receipt(**kwargs: Any) -> dict[str, Any]:
            payload = dict(read_payload(**kwargs))
            payload.pop("nl_authorization_receipt")
            return payload

        with monkeypatch.context() as patch:
            patch.setattr(temporal_scope, "read_nl_job_payload", read_payload_without_receipt)
            unknown_origin = resumed.post(_LAUNCH, headers=sign_fresh(**legacy_service), json=_BODY)
            assert unknown_origin.status_code == 404, unknown_origin.text
            assert "X-Control-Admission-Attempt-ID" not in unknown_origin.headers
            assert "X-Control-Pre-Admission-Outcome" not in unknown_origin.headers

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
        assert "X-Control-Pre-Admission-Outcome" not in refused_replay.headers
        assert "job_id" not in refused_replay.json()
        foreign_old = other_issuer.get(open_key, headers=sign_foreign(key=old_key))
        assert foreign_old.status_code == 404, foreign_old.text
        assert "job_id" not in foreign_old.json()

        distinct_key = "independent-issuer-admission"
        independent = other_issuer.post(_LAUNCH, headers=sign_foreign(key=distinct_key), json=_BODY)
        assert independent.status_code == 200, independent.text
        assert independent.json()["job_id"] != launch.json()["job_id"]
        own = other_issuer.get(open_key, headers=sign_foreign(key=distinct_key))
        assert own.status_code == 200, own.text
        assert own.json()["job_id"] == independent.json()["job_id"]

    foreign_cell, sign_other_cell = _client(
        tmp_path, monkeypatch, catalog, CellSpec(tier=CellTier.SHARED, region=source_cell.region)
    )
    with foreign_cell:
        for path in (open_key, exact):
            refusal = foreign_cell.get(path, headers=sign_other_cell())
            assert refusal.status_code == 404, refusal.text
            assert "history" not in refusal.json()
