"""Exercise holder execution through a separate native ControlWorker process."""

from __future__ import annotations

import asyncio
import csv
import json
import os
import selectors
import sqlite3
import subprocess
import sys
from contextlib import closing
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from hashlib import sha256
from pathlib import Path
from time import monotonic
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from polisyos.core.artifacts import ArtifactRef, FileSystemCAS
from polisyos.core.security import (
    AccessScope,
    CellRegistry,
    CellSpec,
    CellTier,
    PIIAccessLevel,
    PolicyOSRole,
    SPIFFEIdentityProvider,
    TenantSpec,
)
from polisyos.fabric.connectors.federation.holder_execution import (
    HolderComputeLease,
    HolderComputeMeasure,
    HolderComputeQuery,
    HolderComputeReceiver,
    HolderComputeService,
    HolderComputeUnknownError,
    SignedHolderComputeReceipt,
)
from polisyos.fabric.ingestion.private_source import PrivateSourceLocation, PrivateSourceService
from polisyos.fabric.ingestion.source_rights import (
    SignedSourceUseGrant,
    SignedSourceUseRevocation,
    SourceAccessRefusal,
    SourceDateWindow,
    SourceHolder,
    SourceRecipient,
    SourceRightsJournal,
    SourceUseGrant,
    SourceUseRequest,
    SourceUseRevocation,
)
from polisyos.runtime.http.services.control_plane_store import ControlJobRecord, ControlPlaneStore
from polisyos.runtime.http.services.control_worker import ControlWorker

if TYPE_CHECKING:
    from collections.abc import Callable

    from fastapi.testclient import TestClient

pytest_plugins = ("tests._helpers.runtime_http",)

_TENANT = "00000000-0000-0000-0000-000000000011"
_HOLDER = SourceHolder(
    issuer_id="independent-holder",
    tenant_id="00000000-0000-0000-0000-000000000022",
    cell_id="holder-a",
)
_RECIPIENT = SourceRecipient(
    tenant_id=_TENANT,
    cell_id="01952c5a-d3c0-7000-8000-000000000011",
    subject="effective:researcher",
)
_SCOPE = AccessScope(
    tenant_id=_TENANT,
    cell_id=_RECIPIENT.cell_id,
    principal_type="user",
    user_sub=_RECIPIENT.subject,
    roles=frozenset({PolicyOSRole.VIEWER}),
    max_pii_tier=PIIAccessLevel.HIGH,
    mfa_verified=True,
)
_PROFILE = "one-approved-integer-aggregate"
_UNIT = "service-hours"
_RECEIVE = "/api/v1/fabric/holder-compute/receive"
_COMPARE = "/api/v1/fabric/holder-compute/compare-to-target"
_CANARY = b"raw-secret-not-authorized-for-egress"
_INPUT = (
    b"period,measure,protected_unit,restricted\n"
    b"2024-01-01,10,u1," + _CANARY + b"\n"
    b"2024-01-02,20,u2,c2\n2024-01-03,30,u3,c3\n"
    b"2024-02-01,7,u4,c4\n2024-02-02,8,u5,c5\n2024-02-03,9,u6,c6\n"
    b"2024-03-01,1000,u7,c7\n"
)


def _execute_holder(root: Path, provider_public_grant_key: bytes) -> int:
    """Serve fixed fixture commands with a native persisted lease and no raw transport."""
    rights = SourceRightsJournal(
        root / "rights.sqlite3", holder_keys={_HOLDER: provider_public_grant_key}
    )
    location = PrivateSourceLocation(
        approved_folder=root / "approved",
        relative_file=Path("approved.csv"),
        holder=_HOLDER,
        source_id="closed-source",
        storage_profile="holder-folder",
        date_column="period",
        value_column="measure",
        protected_unit_column="protected_unit",
    )
    ledger = ControlPlaneStore(backend="sqlite", sqlite_path=root / "control.sqlite3")
    worker_id = "holder-worker"
    key = Ed25519PrivateKey.from_private_bytes((root / "private-signing-key").read_bytes())

    def verify_lease(lease: HolderComputeLease) -> bool:
        current = ledger.get_job(lease.job_id)
        return (
            current is not None
            and (current.state, current.attempt, current.lease_owner)
            == ("running", lease.attempt, lease.lease_id)
            and current.lease_owner == worker_id
            and current.lease_expires_at is not None
            and lease.expires_at <= current.lease_expires_at
        )

    service = HolderComputeService(
        sources=PrivateSourceService(rights, [location]),
        state_path=root / "queries.sqlite3",
        signing_key=key,
        holder=_HOLDER,
        execution_profile=_PROFILE,
        minimum_units=3,
        verify_lease=verify_lease,
    )
    commands = json.loads((root / "commands.json").read_text())
    output: dict[str, Any] = {}

    def handle(job: ControlJobRecord) -> None:
        query = HolderComputeQuery.model_validate_json(json.dumps(commands[job.job_id]))
        assert job.lease_expires_at is not None
        lease = HolderComputeLease(
            job_id=job.job_id,
            attempt=job.attempt,
            lease_id=worker_id,
            expires_at=job.lease_expires_at,
        )
        if job.job_id == "bad-lease":
            with pytest.raises(SourceAccessRefusal, match="holder_compute_lease_not_current"):
                asyncio.run(
                    service.execute(
                        _SCOPE, query, lease.model_copy(update={"attempt": lease.attempt + 1})
                    )
                )
            output[job.job_id] = "lease-refused"
        elif job.job_id == "unknown":
            with pytest.raises(SourceAccessRefusal, match="private_source_version_not_admitted"):
                asyncio.run(service.execute(_SCOPE, query, lease))
            with pytest.raises(
                HolderComputeUnknownError, match="holder_compute_effect_unreconciled"
            ):
                asyncio.run(service.execute(_SCOPE, query, lease))
            output[job.job_id] = "indeterminate"
        else:
            signed = asyncio.run(service.execute(_SCOPE, query, lease))
            if job.job_id == "origin":
                print(json.dumps({"event": "receipt-held"}), flush=True)
                assert sys.stdin.readline().strip() == "read-receipt"
                assert service.receipt_for(_SCOPE, query, lease) == signed
                replay = asyncio.run(service.execute(_SCOPE, query, lease))
                assert signed == replay
            output[job.job_id] = signed.model_dump(mode="json")
        ledger.complete_job(
            job_id=job.job_id,
            expected_attempt=job.attempt,
            expected_lease_owner=worker_id,
            progress={"state": "completed"},
        )

    worker = ControlWorker(store=ledger, handler=handle, worker_id=worker_id)
    for job_id in commands:
        ledger.create_job(
            job_id=job_id,
            kind="acquisition",
            run_id=None,
            pipeline_id=None,
            requested_execution_profile="dev",
            effective_execution_profile="dev",
            policy_flags={},
            capability_manifest_ref=None,
            payload_ref=None,
            submitted_by=_RECIPIENT.subject,
        )
        assert worker.dispatch_once()
        assert ledger.get_job(job_id).state == "completed"
    assert worker.stop()
    print(json.dumps({"pid": os.getpid(), "results": output}, sort_keys=True))
    return 0


def _request(grant_id: str, month: int, *, digest: str | None = None) -> SourceUseRequest:
    return SourceUseRequest(
        grant_id=grant_id,
        source_id="closed-source",
        source_sha256=digest or ("sha256:" + sha256(_INPUT).hexdigest()),
        purpose="bounded-analysis",
        audience="team-a",
        window=SourceDateWindow(start=date(2024, month, 1), end=date(2024, month, 3)),
    )


def _grant(
    rights: SourceRightsJournal, signing_key: Ed25519PrivateKey, use: SourceUseRequest
) -> str:
    now = datetime.now(UTC)
    grant = SourceUseGrant(
        **use.model_dump(mode="python"),
        holder=_HOLDER,
        recipient=_RECIPIENT,
        effects=("read", "derive", "compute", "store", "release"),
        rights_revision=1,
        legal_profile="holder-controlled-development",
        storage_profile="holder-folder",
        issued_at=now - timedelta(seconds=5),
        effective_at=now - timedelta(seconds=3),
        expires_at=now + timedelta(minutes=10),
    )
    return rights.issue(
        SignedSourceUseGrant(
            grant=grant, signature=signing_key.sign(grant.signature_payload()).hex()
        )
    )


def test_native_holder_worker_and_verified_recipient(
    tmp_path: Path, runtime_api_env: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    holder_root = tmp_path / "holder-site"
    approved = holder_root / "approved"
    approved.mkdir(parents=True)
    (approved / "approved.csv").write_bytes(_INPUT)
    holder_key = Ed25519PrivateKey.generate()
    holder_public = holder_key.public_key().public_bytes_raw()
    authority_key = Ed25519PrivateKey.generate()
    public = authority_key.public_key().public_bytes_raw()
    secret = holder_root / "private-signing-key"
    fd = os.open(secret, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "wb") as file:
        file.write(holder_key.private_bytes_raw())
    rights = SourceRightsJournal(holder_root / "rights.sqlite3", holder_keys={_HOLDER: public})
    requests = {
        "origin": _request("admitted-january", 1),
        "new-edition": _request("admitted-february", 2),
        "small": _request("admitted-small", 3),
        "below-threshold": _request("admitted-shrunken-january", 1).model_copy(
            update={"window": SourceDateWindow(start=date(2024, 1, 1), end=date(2024, 1, 2))}
        ),
        "bad-lease": _request("denied-invalid-lease", 1),
        "unknown": _request("indeterminate", 1, digest="sha256:" + "0" * 64),
    }
    grants = {name: _grant(rights, authority_key, use) for name, use in requests.items()}
    queries = {
        name: HolderComputeQuery(use=use, execution_profile=_PROFILE, idempotency_key=name)
        for name, use in requests.items()
    }
    (holder_root / "commands.json").write_text(
        json.dumps({k: v.model_dump(mode="json") for k, v in queries.items()})
    )
    provider = subprocess.Popen(
        [sys.executable, "-B", __file__, str(holder_root), public.hex()],
        text=True,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    try:
        assert provider.stdout is not None
        with selectors.DefaultSelector() as selector:
            selector.register(provider.stdout, selectors.EVENT_READ)
            deadline = monotonic() + 100
            while True:
                assert selector.select(timeout=max(0.0, deadline - monotonic())), (
                    "holder did not reach the selected effect"
                )
                line = provider.stdout.readline()
                assert line, "holder process ended before the selected effect"
                if line.rstrip() == '{"event": "receipt-held"}':
                    break
            assert not selector.select(timeout=0.05), "receipt arrived in the lost-reply window"
        stdout, stderr = provider.communicate(input="read-receipt\n", timeout=100)
        assert provider.returncode == 0, stderr
    finally:
        if provider.poll() is None:
            provider.kill()
            provider.communicate(timeout=10)
    assert _CANARY not in stdout.encode() and _CANARY not in stderr.encode()
    wire = json.loads(stdout.splitlines()[-1])
    assert wire["pid"] != os.getpid()
    received = wire["results"]
    assert received["bad-lease"] == "lease-refused"
    assert received["unknown"] == "indeterminate"
    assert set(received) == set(queries)

    with closing(sqlite3.connect(holder_root / "queries.sqlite3")) as db:
        rows = db.execute(
            "SELECT request_key,receipt IS NOT NULL FROM holder_queries ORDER BY request_key"
        ).fetchall()
    assert rows == [
        ("below-threshold", 1),
        ("new-edition", 1),
        ("origin", 1),
        ("small", 1),
        ("unknown", 0),
    ]
    audit = [
        json.loads(line) for line in (holder_root / "rights.access.jsonl").read_text().splitlines()
    ]
    origin_reads = [
        row
        for row in audit
        if row["metadata"]["grant_id"] == requests["origin"].grant_id
        and row["metadata"]["effects"] == ["read", "compute", "derive"]
    ]
    assert len(origin_reads) == 1

    root = tmp_path / "recipient-cas"
    cas = FileSystemCAS(root, tenant_id=_TENANT, cell_id=_SCOPE.cell_id, ownership_enforced=True)

    def reopen_consumer() -> HolderComputeReceiver:
        return HolderComputeReceiver(
            rights=SourceRightsJournal(
                holder_root / "rights.sqlite3", holder_keys={_HOLDER: public}
            ),
            holder=_HOLDER,
            execution_profile=_PROFILE,
            signer_public_key=holder_public,
            minimum_units=3,
            comparison_measure=HolderComputeMeasure(
                source_id=requests["origin"].source_id,
                source_sha256=requests["origin"].source_sha256,
                unit=_UNIT,
            ),
        )

    consumer = reopen_consumer()
    refs = {}
    admitted = ("origin", "new-edition", "small", "below-threshold")
    receipts = {
        name: SignedHolderComputeReceipt.model_validate_json(json.dumps(received[name]))
        for name in admitted
    }
    http, headers = _runtime_receiver(
        runtime_api_env, monkeypatch, root, consumer, requests["origin"]
    )
    observations = {}
    refusals = {}

    def compare_body(name: str) -> dict[str, Any]:
        return {
            "query": queries[name].model_dump(mode="json"),
            "receipt_ref": refs[name].model_dump(mode="json"),
            "unit": _UNIT,
            "target": 50,
        }

    with http as client:
        for name in admitted:
            signed = receipts[name]
            assert signed.receipt.originating_lease.job_id == name
            body = {
                "query": queries[name].model_dump(mode="json"),
                "receipt": signed.model_dump(mode="json"),
            }
            if name == "origin":
                denied = client.post(
                    _RECEIVE, headers=headers("different-recipient", "denied"), json=body
                )
                assert denied.status_code == 403, denied.text
                refusals["different-recipient"] = denied.status_code
            received_ref = client.post(
                _RECEIVE, headers=headers(_RECIPIENT.subject, f"receive-{name}"), json=body
            )
            assert received_ref.status_code == 200, received_ref.text
            refs[name] = ArtifactRef.model_validate(received_ref.json())
            result = client.post(
                _COMPARE,
                headers=headers(_RECIPIENT.subject, f"calculate-{name}"),
                json=compare_body(name),
            )
            assert result.status_code == 200, result.text
            observations[name] = result.json()
            assert _CANARY not in result.content
        origin_body = compare_body("origin")
        origin_query = origin_body["query"]
        origin_use = origin_query["use"]
        later_query = queries["new-edition"].model_dump(mode="json")
        for label, changed_body in (
            ("measurement-unit", {**origin_body, "unit": "days"}),
            (
                "window",
                {
                    **origin_body,
                    "query": {
                        **origin_query,
                        "use": {**origin_use, "window": later_query["use"]["window"]},
                    },
                },
            ),
            (
                "window-receipt",
                {**origin_body, "query": later_query},
            ),
            (
                "missing-profile",
                {
                    **origin_body,
                    "receipt_ref": {
                        **origin_body["receipt_ref"],
                        "manifest_profile_sha256": "sha256:" + "f" * 64,
                    },
                },
            ),
            (
                "purpose",
                {
                    **origin_body,
                    "query": {
                        **origin_query,
                        "use": {**origin_use, "purpose": "publication"},
                    },
                },
            ),
        ):
            refusal = client.post(
                _COMPARE, headers=headers(_RECIPIENT.subject, label), json=changed_body
            )
            assert refusal.status_code == 403, refusal.text
            assert "observed_total" not in refusal.text
            refusals[label] = refusal.status_code

    # Independent control reads the fixture only at its holder site.
    with (approved / "approved.csv").open() as fixture:
        holder_values = tuple(
            (date.fromisoformat(row["period"]), int(row["measure"]))
            for row in csv.DictReader(fixture)
        )
    for name in ("origin", "new-edition"):
        window = queries[name].use.window
        assert window is not None
        expected = sum(
            value for period, value in holder_values if window.start <= period <= window.end
        )
        assert observations[name] == {
            "receipt_ref": refs[name].model_dump(mode="json"),
            "unit": _UNIT,
            "target": 50,
            "state": "complete",
            "observed_total": expected,
            "difference": expected - 50,
            "reason": None,
        }
    assert [observations[name]["difference"] for name in ("origin", "new-edition")] == [10, -26]
    for name in ("below-threshold", "small"):
        result = observations[name]
        assert (
            result["state"] == "suppressed" and result["reason"] == "insufficient_protected_units"
        )
        assert result["observed_total"] is result["difference"] is None

    first = consumer.read(_SCOPE, queries["origin"], refs["origin"], store=cas)
    second = consumer.read(_SCOPE, queries["new-edition"], refs["new-edition"], store=cas)
    assert first.total == 60 and second.total == 24
    assert refs["origin"] != refs["new-edition"]
    small = consumer.read(_SCOPE, queries["small"], refs["small"], store=cas)
    assert small.state == "suppressed" and small.total is None and small.row_count is None
    assert all(_CANARY not in file.read_bytes() for file in root.rglob("*") if file.is_file())

    sibling = replace(_SCOPE, tenant_id=_HOLDER.tenant_id)
    sibling_cas = FileSystemCAS(
        root, tenant_id=sibling.tenant_id, cell_id=sibling.cell_id, ownership_enforced=True
    )
    with pytest.raises(SourceAccessRefusal, match="source_grant_recipient_mismatch"):
        consumer.admit(sibling, queries["origin"], receipts["origin"], store=sibling_cas)

    wrong = queries["origin"].model_copy(
        update={"use": requests["origin"].model_copy(update={"purpose": "publication"})}
    )
    with pytest.raises(SourceAccessRefusal, match="source_grant_request_mismatch"):
        consumer.read(_SCOPE, wrong, refs["origin"], store=cas)
    with pytest.raises(SourceAccessRefusal, match="holder_compute_receipt_binding_mismatch"):
        consumer.admit(_SCOPE, queries["new-edition"], receipts["origin"], store=cas)
    signed = receipts["origin"]
    tampered = signed.model_copy(
        update={
            "receipt": signed.receipt.model_copy(
                update={"result": first.model_copy(update={"total": 61})}
            )
        }
    )
    with pytest.raises(SourceAccessRefusal, match="holder_compute_receipt_signature_invalid"):
        consumer.admit(_SCOPE, queries["origin"], tampered, store=cas)
    revoke = SourceUseRevocation(
        grant_id=requests["origin"].grant_id,
        grant_event_sha256=grants["origin"],
        holder=_HOLDER,
        rights_revision=2,
        reason="source-use-withdrawn",
        issued_at=datetime.now(UTC),
    )
    rights.revoke(
        SignedSourceUseRevocation(
            revocation=revoke, signature=authority_key.sign(revoke.signature_payload()).hex()
        )
    )
    with pytest.raises(SourceAccessRefusal, match="source_grant_revoked"):
        consumer.read(_SCOPE, queries["origin"], refs["origin"], store=cas)
    assert consumer.read(_SCOPE, queries["new-edition"], refs["new-edition"], store=cas) == second
    fresh_http, fresh_headers = _runtime_receiver(
        runtime_api_env, monkeypatch, root, reopen_consumer(), requests["origin"]
    )
    with fresh_http as fresh:
        revoked = fresh.post(
            _COMPARE,
            headers=fresh_headers(_RECIPIENT.subject, "calculate-origin"),
            json=compare_body("origin"),
        )
        assert revoked.status_code == 403 and "observed_total" not in revoked.text
        unaffected = fresh.post(
            _COMPARE,
            headers=fresh_headers(_RECIPIENT.subject, "unaffected"),
            json=compare_body("new-edition"),
        )
        assert unaffected.status_code == 200 and unaffected.json() == observations["new-edition"]
    (tmp_path / "witness.json").write_text(
        json.dumps(
            {
                "holder_pid": wire["pid"],
                "recipient_pid": os.getpid(),
                "holder_receipt_public_key": holder_public.hex(),
                "holder_grant_public_key": public.hex(),
                "transport_timeout_s": 0.05,
                "holder_query_effects": rows,
                "origin_connector_reads": len(origin_reads),
                "holder_readback": received,
                "recipient_artifact_refs": {k: v.model_dump(mode="json") for k, v in refs.items()},
                "recipient_calculations": observations,
                "recipient_refusals": refusals,
                "intake_route": _RECEIVE,
                "calculation_route": _COMPARE,
                "new_runtime_old_grant_status": revoked.status_code,
                "new_runtime_other_grant_status": unaffected.status_code,
                "raw_canary_in_recipient_cas_or_wire": False,
            },
            indent=2,
        )
    )


def _runtime_receiver(
    environment: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
    cas_root: Path,
    consumer: HolderComputeReceiver,
    profile_use: SourceUseRequest,
) -> tuple[TestClient, Callable[[str, str], dict[str, str]]]:
    from fastapi.testclient import TestClient

    from polisyos.runtime.http.app import create_runtime_api_app
    from polisyos.runtime.http.services.source_retirement import SourceRetirementService
    from tests.unit.runtime.http.test_local_private_source_routes import _LocalPolicy

    monkeypatch.setenv("POLISYOS_EXECUTION_PROFILE", "dev")
    monkeypatch.setenv("POLISYOS_ENABLE_DEV_FIXTURE_IDENTITY", "0")
    monkeypatch.setenv("POLISYOS_CONTROL_WORKER_BACKEND", "external")
    assert _SCOPE.cell_id is not None
    cell = CellSpec(cell_id=_SCOPE.cell_id, tier=CellTier.SHARED, region="us-gov-west-1")
    cells = CellRegistry()
    cells.register_cell(cell)
    cells.register_tenant(
        TenantSpec(
            tenant_id=_TENANT,
            name="holder-recipient",
            region=cell.region,
        ),
        cell.cell_id,
    )

    issuer, audience, kid = "https://holder-recipient.test", "polisyos-web", "test-receiver"
    key = Ed25519PrivateKey.generate()
    identity = SPIFFEIdentityProvider(
        keycloak_issuer_url=issuer,
        keycloak_jwks_uri=f"{issuer}/jwks",
        expected_audience=audience,
        allowed_jwt_kids=frozenset({kid}),
    )
    monkeypatch.setattr(
        identity,
        "_get_jwks_client",
        lambda _: SimpleNamespace(
            get_signing_key_from_jwt=lambda _: SimpleNamespace(key=key.public_key())
        ),
    )
    config = environment["app"].state.runtime_container.config
    app = create_runtime_api_app(
        cas_root=cas_root,
        core_runs_root=cas_root / "runs",
        enable_security_middlewares=True,
        identity_provider=identity,
        cell_registry=cells,
        opa_client=_LocalPolicy(),
        holder_compute_receiver=consumer,
        source_retirement=SourceRetirementService(
            cas=FileSystemCAS(cas_root),
            rights=consumer.rights,
            served_scopes=frozenset({(_TENANT, cell.cell_id)}),
            use_purpose=profile_use.purpose,
            use_audience=profile_use.audience,
        ),
        repo_root=config.repo_root,
        catalog_source_selection=config.catalog_source_selection,
    )
    when = datetime.now(UTC)

    def headers(subject: str, intent: str) -> dict[str, str]:
        claims = {
            "iss": issuer,
            "aud": audience,
            "sub": subject,
            "tenant_id": _TENANT,
            "cell_id": cell.cell_id,
            "realm_access": {"roles": ["polisyos_analyst"]},
            "amr": ["webauthn"],
            "jti": f"holder-receiver-{intent}",
            "iat": when - timedelta(seconds=1),
            "exp": when + timedelta(minutes=10),
        }
        token = jwt.encode(claims, key, algorithm="EdDSA", headers={"kid": kid})
        return {"Authorization": f"Bearer {token}", "Idempotency-Key": f"holder-receipt-{intent}"}

    return TestClient(app), headers


if __name__ == "__main__":
    raise SystemExit(_execute_holder(Path(sys.argv[1]), bytes.fromhex(sys.argv[2])))
