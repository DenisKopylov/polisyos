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
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey

from polisyos.core.artifacts import (
    ArtifactGovernanceInfo,
    ArtifactRef,
    ArtifactTenantContextInfo,
    ArtifactWriteOptions,
    FileSystemCAS,
    ProducerInfo,
    SchemaInfo,
)
from polisyos.core.canon import to_canonical_bytes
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
    HolderComputeReceipt,
    HolderComputeReceiver,
    HolderComputeService,
    HolderComputeUnknownError,
    HolderJurisdictionSelection,
    HolderMetricDefinition,
    SignedHolderComputeReceipt,
    compare_holder_jurisdictions,
    read_holder_jurisdiction_comparison,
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
_ANALYST_ISSUER = "https://jurisdiction-analyst.test"
_ANALYST_AUDIENCE = "jurisdiction-comparison"
_ANALYST_KID = "jurisdiction-reader"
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
    profile_file = root / "site-profile.json"
    profile = json.loads(profile_file.read_text()) if profile_file.is_file() else None
    holder = SourceHolder.model_validate(profile["holder"]) if profile else _HOLDER
    measure = HolderComputeMeasure.model_validate(profile["measure"]) if profile else None
    execution_profile = profile["execution_profile"] if profile else _PROFILE
    rights = SourceRightsJournal(
        root / "rights.sqlite3", holder_keys={holder: provider_public_grant_key}
    )
    location = PrivateSourceLocation(
        approved_folder=root / "approved",
        relative_file=Path("approved.csv"),
        holder=holder,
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
        holder=holder,
        execution_profile=execution_profile,
        minimum_units=3,
        verify_lease=verify_lease,
        single_snapshot_release=measure,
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
        elif job.job_id == "overlap":
            for attempt in (
                lambda: asyncio.run(service.execute(_SCOPE, query, lease)),
                lambda: service.receipt_for(_SCOPE, query, lease),
                lambda: asyncio.run(service.execute(_SCOPE, query, lease)),
            ):
                with pytest.raises(
                    SourceAccessRefusal, match="holder_compute_overlap_with_prior_release"
                ) as denied:
                    attempt()
            output[job.job_id] = denied.value.reason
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


def _signed_grant(
    signing_key: Ed25519PrivateKey, use: SourceUseRequest, *, holder: SourceHolder
) -> SignedSourceUseGrant:
    now = datetime.now(UTC)
    grant = SourceUseGrant(
        **use.model_dump(mode="python"),
        holder=holder,
        recipient=_RECIPIENT,
        effects=("read", "derive", "compute", "store", "release"),
        rights_revision=1,
        legal_profile="holder-controlled-development",
        storage_profile="holder-folder",
        issued_at=now - timedelta(seconds=5),
        effective_at=now - timedelta(seconds=3),
        expires_at=now + timedelta(minutes=10),
    )
    return SignedSourceUseGrant(
        grant=grant, signature=signing_key.sign(grant.signature_payload()).hex()
    )


def _grant(
    rights: SourceRightsJournal, signing_key: Ed25519PrivateKey, use: SourceUseRequest
) -> str:
    return rights.issue(_signed_grant(signing_key, use, holder=_HOLDER))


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
    for signed in receipts.values():
        assert signed.receipt.schema_version == "2.0"
        assert signed.receipt.disclosure_query_sha256
        assert signed.receipt.disclosure_policy in {
            "protected_unit_membership.v1",
            "single_snapshot_disjoint_inclusive_windows+protected_unit_membership.v1",
        }
        assert signed.receipt.disclosure_decision == (
            "suppressed" if signed.receipt.result.state == "suppressed" else "admitted"
        )
    origin_receipt = receipts["origin"].receipt
    legacy_payload = {
        name: value
        for name, value in origin_receipt.model_dump(mode="json").items()
        if name
        not in {
            "disclosure_query_sha256",
            "disclosure_policy",
            "disclosure_decision",
        }
    }
    legacy_payload["schema_version"] = "1.0"
    legacy_receipt = HolderComputeReceipt.model_validate_json(json.dumps(legacy_payload))
    assert set(legacy_receipt.model_dump(mode="json")) == {
        "schema_version",
        "query",
        "originating_lease",
        "holder",
        "recipient",
        "grant_event_sha256",
        "observed_at",
        "minimum_units",
        "result",
    }
    legacy_signed = SignedHolderComputeReceipt(
        receipt=legacy_receipt,
        signature=holder_key.sign(legacy_receipt.signature_payload()).hex(),
    )
    # A previously enrolled receipt remains valid history, but cannot supply a new result.
    legacy_ref = cas.put_json(
        legacy_signed,
        ArtifactWriteOptions(
            kind="fabric.holder_compute_receipt",
            media_type="application/json",
            schema=SchemaInfo(name="fabric.SignedHolderComputeReceipt", version="1.0"),
            producer=ProducerInfo(component="fabric.holder_compute", version="1"),
            governance=ArtifactGovernanceInfo(classification="internal"),
            tenant_context=ArtifactTenantContextInfo(tenant_id=_TENANT, cell_id=_SCOPE.cell_id),
        ),
        return_selected_profile=True,
    )
    consumer.rights.bind_artifacts(_SCOPE, requests["origin"], (legacy_ref,))
    assert (
        consumer.read(
            _SCOPE, queries["origin"], legacy_ref, store=cas, require_disclosure_decision=False
        )
        == origin_receipt.result
    )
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
            if name == "origin":
                legacy_response = client.post(
                    _RECEIVE,
                    headers=headers(_RECIPIENT.subject, "legacy-v1"),
                    json={
                        "query": queries[name].model_dump(mode="json"),
                        "receipt": legacy_signed.model_dump(mode="json"),
                    },
                )
                assert legacy_response.status_code == 403, legacy_response.text
                assert "observed_total" not in legacy_response.text
                assert (
                    "total" not in legacy_response.json() and "result" not in legacy_response.json()
                )
            result = client.post(
                _COMPARE,
                headers=headers(_RECIPIENT.subject, f"calculate-{name}"),
                json=compare_body(name),
            )
            assert result.status_code == 200, result.text
            observations[name] = result.json()
            assert _CANARY not in result.content
        legacy_read = client.post(
            _COMPARE,
            headers=headers(_RECIPIENT.subject, "legacy-v1-comparison"),
            json={**compare_body("origin"), "receipt_ref": legacy_ref.model_dump(mode="json")},
        )
        assert legacy_read.status_code == 403, legacy_read.text
        assert "observed_total" not in legacy_read.text and "difference" not in legacy_read.text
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
    current_head = consumer.rights.current_head(requests["origin"].grant_id)
    assert consumer._verify(legacy_signed, queries["origin"], current_head) == origin_receipt.result
    with pytest.raises(SourceAccessRefusal, match="holder_compute_disclosure_decision_missing"):
        consumer.admit(_SCOPE, queries["origin"], legacy_signed, store=cas)

    from polisyos.runtime.http.services.source_retirement import (
        SourceDeliveryRefusedError,
        SourceRetirementService,
    )

    retirement = SourceRetirementService(
        cas=cas,
        rights=consumer.rights,
        served_scopes=frozenset({(_TENANT, _RECIPIENT.cell_id)}),
        use_purpose=requests["origin"].purpose,
        use_audience=requests["origin"].audience,
        holder_receiver=consumer,
    )
    consumer.require_selected_release(_SCOPE, refs["origin"], store=cas)
    with retirement.hold_current_delivery(refs["origin"], scope=_SCOPE) as fence:
        fence.require_current_time()
    without_receiver = replace(retirement, holder_receiver=None)
    with (
        pytest.raises(SourceDeliveryRefusedError),
        without_receiver.hold_current_delivery(refs["origin"], scope=_SCOPE),
    ):
        pytest.fail("selected holder receipt released without its verifier")
    with (
        pytest.raises(SourceDeliveryRefusedError, match="holder_disclosure_decision_invalid"),
        retirement.hold_current_delivery(legacy_ref, scope=_SCOPE),
    ):
        pytest.fail("historical receipt released without a disclosure decision")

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


def _bounded_worker_run(
    root: Path,
    authority_key: Ed25519PrivateKey,
    queries: dict[str, HolderComputeQuery],
) -> dict[str, Any]:
    (root / "commands.json").write_text(
        json.dumps({name: query.model_dump(mode="json") for name, query in queries.items()})
    )
    worker = subprocess.run(
        [
            sys.executable,
            "-B",
            __file__,
            str(root),
            authority_key.public_key().public_bytes_raw().hex(),
        ],
        capture_output=True,
        text=True,
        timeout=100,
        check=False,
    )
    assert worker.returncode == 0, worker.stderr
    assert "holder-private-canary" not in worker.stdout + worker.stderr
    return json.loads(worker.stdout.splitlines()[-1])


def _read_jurisdiction_release(root: Path) -> int:
    """Use a fresh process, a verified recipient credential and the native comparison reader."""
    profile = json.loads((root / "analyst-profile.json").read_text())
    request = json.load(sys.stdin)
    public_key = Ed25519PublicKey.from_public_bytes(bytes.fromhex(profile["analyst_public_key"]))
    signer = SPIFFEIdentityProvider(
        keycloak_issuer_url=_ANALYST_ISSUER,
        keycloak_jwks_uri=f"{_ANALYST_ISSUER}/jwks",
        expected_audience=_ANALYST_AUDIENCE,
        allowed_jwt_kids=frozenset({_ANALYST_KID}),
    )
    signer._get_jwks_client = lambda _: SimpleNamespace(
        get_signing_key_from_jwt=lambda _: SimpleNamespace(key=public_key)
    )
    scope = AccessScope.from_user_claims(
        signer.extract_user_claims(request["token"], expected_cell_id=_RECIPIENT.cell_id)
    )
    holder_config = profile["holders"]
    signed_holders = {
        name: SourceHolder.model_validate(site["holder"]) for name, site in holder_config.items()
    }
    rights = SourceRightsJournal(
        root / "recipient-rights.sqlite3",
        holder_keys={
            signed_holders[name]: bytes.fromhex(site["authority_public_key"])
            for name, site in holder_config.items()
        },
    )
    cas = FileSystemCAS(
        root / "recipient-cas",
        tenant_id=scope.tenant_id,
        cell_id=scope.cell_id,
        ownership_enforced=True,
    )
    receivers = {
        name: HolderComputeReceiver(
            rights=rights,
            holder=signed_holders[name],
            execution_profile=site["execution_profile"],
            signer_public_key=bytes.fromhex(site["holder_public_key"]),
            minimum_units=3,
            comparison_measure=HolderComputeMeasure.model_validate(site["measure"]),
        )
        for name, site in holder_config.items()
    }
    selections = {
        name: HolderJurisdictionSelection(
            receivers[site["receiver"]],
            HolderComputeQuery.model_validate(site["query"]),
            ArtifactRef.model_validate(site["ref"]),
        )
        for name, site in profile["selections"].items()
    }
    output = {}
    for name, release in request["releases"].items():
        try:
            record = read_holder_jurisdiction_comparison(
                scope,
                ArtifactRef.model_validate(release["ref"]),
                selections[release["left"]],
                selections[release["right"]],
                store=cas,
            )
        except SourceAccessRefusal as denied:
            output[name] = {"refusal": denied.reason}
        else:
            output[name] = record.model_dump(mode="json")
    print(json.dumps({"pid": os.getpid(), "releases": output}, sort_keys=True))
    return 0


def _launch_jurisdiction_reader(
    root: Path,
    key: Ed25519PrivateKey,
    subject: str,
    releases: dict[str, tuple[ArtifactRef, str, str]],
) -> dict[str, Any]:
    now = datetime.now(UTC)
    token = jwt.encode(
        {
            "sub": subject,
            "iss": _ANALYST_ISSUER,
            "aud": _ANALYST_AUDIENCE,
            "iat": now - timedelta(seconds=1),
            "exp": now + timedelta(minutes=1),
            "tenant_id": _TENANT,
            "cell_id": _RECIPIENT.cell_id,
            "realm_access": {"roles": ["polisyos_analyst"]},
            "amr": ["webauthn"],
        },
        key,
        algorithm="EdDSA",
        headers={"kid": _ANALYST_KID},
    )
    result = subprocess.run(
        [sys.executable, "-B", __file__, "--read-jurisdictions", str(root)],
        capture_output=True,
        input=json.dumps(
            {
                "token": token,
                "releases": {
                    name: {"ref": ref.model_dump(mode="json"), "left": left, "right": right}
                    for name, (ref, left, right) in releases.items()
                },
            }
        ),
        text=True,
        timeout=100,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert "holder-private-canary" not in result.stdout + result.stderr
    return json.loads(result.stdout.splitlines()[-1])


def test_jurisdiction_comparison_uses_two_independent_holders_and_current_lineage(
    tmp_path: Path, runtime_api_env: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """
    Read a local comparison through its exact CAS profile without disclosing source rows.
    """
    other_holder = SourceHolder(
        issuer_id="independent-holder-b",
        tenant_id="00000000-0000-0000-0000-000000000033",
        cell_id="holder-b",
    )
    holders = {"left": _HOLDER, "right": other_holder}
    signed_keys = {peer: Ed25519PrivateKey.generate() for peer in holders}
    authorities = {peer: Ed25519PrivateKey.generate() for peer in holders}
    keys = {
        holder: authorities[peer].public_key().public_bytes_raw()
        for peer, holder in holders.items()
    }
    recipient_rights = SourceRightsJournal(tmp_path / "recipient-rights.sqlite3", holder_keys=keys)
    roots = {peer: tmp_path / f"{peer}-holder" for peer in holders}
    input_bytes = {
        "left": (
            b"period,measure,protected_unit,restricted\n"
            b"2024-01-01,10,la,holder-private-canary-a\n"
            b"2024-01-02,20,lb,hidden\n2024-01-03,30,lc,hidden\n"
            b"2024-01-04,40,ld,hidden\n2024-01-05,67,le,hidden\n"
        ),
        "right": (
            b"period,measure,protected_unit,restricted\n"
            b"2024-01-01,4,ra,holder-private-canary-b\n"
            b"2024-01-02,11,rb,hidden\n2024-01-04,12,rc,hidden\n"
            b"2024-02-01,0,rd,hidden\n2024-02-02,0,re,hidden\n2024-02-04,0,rf,hidden\n"
        ),
    }
    definition = HolderMetricDefinition(
        metric_revision="completed-service-hours-v1",
        denominator_definition="distinct-eligible-service-recipients",
        time_origin="service-entry-date",
    )
    measures = {
        peer: HolderComputeMeasure(
            source_id="closed-source",
            source_sha256="sha256:" + sha256(payload).hexdigest(),
            unit=_UNIT,
            definition=definition,
        )
        for peer, payload in input_bytes.items()
    }
    profiles = {peer: measure.jurisdiction_profile_id() for peer, measure in measures.items()}
    january = SourceDateWindow(start=date(2024, 1, 1), end=date(2024, 1, 4))
    plans = {
        "left": {
            "left": january,
            "identical": january,
            "overlap": SourceDateWindow(start=january.start, end=date(2024, 1, 5)),
        },
        "right": {
            "right": january,
            "right_later": SourceDateWindow(start=date(2024, 2, 1), end=date(2024, 2, 4)),
        },
    }
    queries = {}
    grants = {}
    for peer, holder in holders.items():
        root = roots[peer]
        approved = root / "approved"
        approved.mkdir(parents=True)
        (approved / "approved.csv").write_bytes(input_bytes[peer])
        secret = root / "private-signing-key"
        fd = os.open(secret, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "wb") as file:
            file.write(signed_keys[peer].private_bytes_raw())
        (root / "site-profile.json").write_text(
            json.dumps(
                {
                    "holder": holder.model_dump(mode="json"),
                    "measure": measures[peer].model_dump(mode="json"),
                    "execution_profile": profiles[peer],
                }
            )
        )
        local_rights = SourceRightsJournal(
            root / "rights.sqlite3", holder_keys={holder: keys[holder]}
        )
        for name, window in plans[peer].items():
            use = _request(name, 1, digest=measures[peer].source_sha256).model_copy(
                update={"window": window}
            )
            signed_grant = _signed_grant(authorities[peer], use, holder=holder)
            grants[name] = local_rights.issue(signed_grant)
            assert recipient_rights.issue(signed_grant) == grants[name]
            queries[name] = HolderComputeQuery(
                use=use, execution_profile=profiles[peer], idempotency_key=name
            )

    left_run = _bounded_worker_run(roots["left"], authorities["left"], {"left": queries["left"]})
    right_run = _bounded_worker_run(
        roots["right"], authorities["right"], {name: queries[name] for name in plans["right"]}
    )
    assert left_run["pid"] != right_run["pid"]
    restarted = _bounded_worker_run(
        roots["left"],
        authorities["left"],
        {name: queries[name] for name in ("overlap", "identical")},
    )
    assert restarted["pid"] != left_run["pid"]
    assert restarted["results"]["overlap"] == "holder_compute_overlap_with_prior_release"
    left_receipt = left_run["results"]["left"]
    assert (
        restarted["results"]["identical"]["receipt"]["result"] == left_receipt["receipt"]["result"]
    )
    with closing(sqlite3.connect(roots["left"] / "queries.sqlite3")) as holder_db:
        assert holder_db.execute("SELECT * FROM holder_disclosed_windows").fetchall() == [
            ("2024-01-01", "2024-01-04")
        ]
        assert holder_db.execute("SELECT * FROM holder_disclosure_refusals").fetchall() == [
            ("overlap", "overlap")
        ]
    with (roots["left"] / "approved" / "approved.csv").open() as source:
        rows = list(csv.DictReader(source))
        windows = [plans["left"][key] for key in ("left", "overlap")]
        counts = [
            sum(window.start <= date.fromisoformat(row["period"]) <= window.end for row in rows)
            for window in windows
        ]
    assert counts == [4, 5]

    cas_root = tmp_path / "recipient-cas"
    cas = FileSystemCAS(
        cas_root, tenant_id=_TENANT, cell_id=_SCOPE.cell_id, ownership_enforced=True
    )

    def receiver(
        peer: str, *, measure: HolderComputeMeasure | None = None
    ) -> HolderComputeReceiver:
        return HolderComputeReceiver(
            rights=recipient_rights,
            holder=holders[peer],
            signer_public_key=signed_keys[peer].public_key().public_bytes_raw(),
            execution_profile=profiles[peer],
            minimum_units=3,
            comparison_measure=measure or measures[peer],
        )

    consumers = {peer: receiver(peer) for peer in holders}
    wires = {"left": left_run["results"], "right": right_run["results"]}
    for peer in holders:
        selected_receipt = wires[peer][peer]["receipt"]
        assert selected_receipt["schema_version"] == "2.0"
        assert selected_receipt["disclosure_decision"] == "admitted"
        assert selected_receipt["disclosure_query_sha256"].startswith("sha256:")
    assert (
        wires["left"]["left"]["receipt"]["query"]["use"]["source_sha256"]
        != wires["right"]["right"]["receipt"]["query"]["use"]["source_sha256"]
    )
    selections = {}
    for peer, consumer in consumers.items():
        wire = wires[peer]
        http, headers = _runtime_receiver(
            runtime_api_env, monkeypatch, cas_root, consumer, queries[peer].use
        )
        with http as session:
            for name, signed_receipt in wire.items():
                intake = session.post(
                    _RECEIVE,
                    headers=headers(_RECIPIENT.subject, f"jurisdiction-intake-{name}"),
                    json={
                        "query": queries[name].model_dump(mode="json"),
                        "receipt": signed_receipt,
                    },
                )
                assert intake.status_code == 200, intake.text
                selections[name] = HolderJurisdictionSelection(
                    consumer, queries[name], ArtifactRef.model_validate(intake.json())
                )

    def compare(left: str, right: str) -> ArtifactRef:
        return compare_holder_jurisdictions(_SCOPE, selections[left], selections[right], store=cas)

    same = compare("left", "right")
    later = compare("left", "right_later")
    changed_measure = measures["right"].model_copy(
        update={
            "definition": definition.model_copy(update={"time_origin": "consent-recorded-date"})
        }
    )
    with pytest.raises(SourceAccessRefusal, match="holder_compute_comparison_measure_not_admitted"):
        compare_holder_jurisdictions(
            _SCOPE,
            selections["left"],
            replace(selections["right"], receiver=receiver("right", measure=changed_measure)),
            store=cas,
        )
    with pytest.raises(SourceAccessRefusal, match="holder_comparison_independent_holders_required"):
        compare("right", "right_later")

    analyst_key = Ed25519PrivateKey.generate()
    (tmp_path / "analyst-profile.json").write_text(
        json.dumps(
            {
                "analyst_public_key": analyst_key.public_key().public_bytes_raw().hex(),
                "holders": {
                    name: {
                        "holder": holder.model_dump(mode="json"),
                        "authority_public_key": keys[holder].hex(),
                        "holder_public_key": signed_keys[name]
                        .public_key()
                        .public_bytes_raw()
                        .hex(),
                        "execution_profile": profiles[name],
                        "measure": measures[name].model_dump(mode="json"),
                    }
                    for name, holder in holders.items()
                },
                "selections": {
                    name: {
                        "receiver": "left" if name == "left" else "right",
                        "ref": selected.receipt_ref.model_dump(mode="json"),
                        "query": selected.query.model_dump(mode="json"),
                    }
                    for name, selected in selections.items()
                },
            }
        )
    )
    reader_before = _launch_jurisdiction_reader(
        tmp_path,
        analyst_key,
        _RECIPIENT.subject,
        {
            "same_window": (same, "left", "right"),
            "different_window": (later, "left", "right_later"),
        },
    )
    assert reader_before["pid"] not in {os.getpid(), left_run["pid"], right_run["pid"]}
    comparable = reader_before["releases"]["same_window"]
    separate = reader_before["releases"]["different_window"]
    assert comparable.get("status") == "comparable", comparable
    assert (comparable["difference_numerator"], comparable["difference_denominator"]) == (16, 1)
    assert [comparable[peer]["row_count"] for peer in holders] == [4, 3]
    assert separate.get("status") == "separate", separate
    assert separate["changed_axes"] == ["observation_window"]
    assert separate["difference_numerator"] is None
    assert separate["right"]["total"] == 0
    assert separate["right"]["row_count"] == 3

    withdrawal = SourceUseRevocation(
        grant_id=queries["left"].use.grant_id,
        grant_event_sha256=grants["left"],
        holder=_HOLDER,
        rights_revision=2,
        reason="source-use-withdrawn",
        issued_at=datetime.now(UTC),
    )
    signed_withdrawal = SignedSourceUseRevocation(
        revocation=withdrawal,
        signature=authorities["left"].sign(withdrawal.signature_payload()).hex(),
    )
    holder_rights = SourceRightsJournal(
        roots["left"] / "rights.sqlite3", holder_keys={_HOLDER: keys[_HOLDER]}
    )
    provider_withdrawal = holder_rights.revoke(signed_withdrawal)
    hold = recipient_rights.hold_source_currentness

    def receive_revocation_before_persist(*args: Any, **kwargs: Any) -> Any:
        assert recipient_rights.revoke(signed_withdrawal) == provider_withdrawal
        return hold(*args, **kwargs)

    with monkeypatch.context() as at_release:
        at_release.setattr(
            recipient_rights, "hold_source_currentness", receive_revocation_before_persist
        )
        with pytest.raises(SourceAccessRefusal, match="source_grant_revoked"):
            compare("left", "right")
    partial_ref = compare("left", "right")
    reader_after = _launch_jurisdiction_reader(
        tmp_path,
        analyst_key,
        _RECIPIENT.subject,
        {
            "historical": (same, "left", "right"),
            "after_withdrawal": (partial_ref, "left", "right"),
        },
    )
    assert reader_after["pid"] != reader_before["pid"]
    old = reader_after["releases"]["historical"]
    assert old == {"refusal": "holder_comparison_lineage_not_current"}
    partial = reader_after["releases"]["after_withdrawal"]
    foreign = _launch_jurisdiction_reader(
        tmp_path,
        analyst_key,
        "independent:unappointed",
        {
            "after_withdrawal": (partial_ref, "left", "right"),
        },
    )
    assert foreign["releases"]["after_withdrawal"] == {
        "refusal": "holder_comparison_source_not_enrolled"
    }
    http, headers = _runtime_receiver(
        runtime_api_env, monkeypatch, cas_root, receiver("right"), queries["right"].use
    )
    with http as fresh:
        remaining = fresh.post(
            _COMPARE,
            headers=headers(_RECIPIENT.subject, "unaffected-result"),
            json={
                "query": queries["right"].model_dump(mode="json"),
                "receipt_ref": selections["right"].receipt_ref.model_dump(mode="json"),
                "unit": _UNIT,
                "target": 40,
            },
        )
        assert remaining.status_code == 200, remaining.text
        assert (
            remaining.json()["observed_total"]
            == wires["right"]["right"]["receipt"]["result"]["total"]
        )
    assert partial.get("status") == "partial", partial
    assert partial["left"]["status"] == "withdrawn"
    assert partial["left"]["receipt_ref"] is None
    assert partial["left"]["row_count"] is partial["left"]["total"] is None
    assert partial["right"] == comparable["right"]
    assert partial["difference_numerator"] is None
    assert all(
        b"holder-private-canary" not in file.read_bytes()
        for file in cas_root.rglob("*")
        if file.is_file()
    )
    (tmp_path / "witness.json").write_text(
        json.dumps(
            {
                "holder_pids": [left_run["pid"], right_run["pid"]],
                "verification_keys": [
                    key.public_key().public_bytes_raw().hex() for key in signed_keys.values()
                ],
                "receipts": wires["left"] | wires["right"],
                "releases": {
                    "same_window": comparable,
                    "different_window": separate,
                    "after_withdrawal": partial,
                },
                "release_refs": {
                    name: ref.model_dump(mode="json")
                    for name, ref in {
                        "same_window": same,
                        "different_window": later,
                        "after_withdrawal": partial_ref,
                    }.items()
                },
                "old_release_refusal": old["refusal"],
                "unaffected_release_http_status": remaining.status_code,
                "reader_pids": [reader_before["pid"], reader_after["pid"], foreign["pid"]],
                "foreign_reader_refusal": foreign["releases"]["after_withdrawal"]["refusal"],
                "private_canary_egress": False,
                "overlap_after_holder_restart": restarted["results"]["overlap"],
                "still_authorized_identical_replay": restarted["results"]["identical"]["receipt"],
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
            holder_receiver=consumer,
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
    if sys.argv[1] == "--read-jurisdictions":
        raise SystemExit(_read_jurisdiction_release(Path(sys.argv[2])))
    raise SystemExit(_execute_holder(Path(sys.argv[1]), bytes.fromhex(sys.argv[2])))


def _synthetic_membership_fixture(root: Path, groups: dict[str, tuple[str, ...]]) -> dict[str, Any]:
    """Create holder-local synthetic slices on disjoint dates with linked unit IDs."""
    approved = root / "approved"
    approved.mkdir(parents=True)
    lines = ["period,measure,protected_unit,restricted"]
    months: dict[str, int] = {}
    unit_names: set[str] = set()
    for offset, (name, members) in enumerate(groups.items(), start=1):
        months[name] = offset
        for day, unit in enumerate(members, start=1):
            unit_names.add(unit)
            value = 90_000 + offset * 100 + day
            lines.append(f"2024-{offset:02d}-{day:02d},{value},{unit},hidden-private-value")
    payload = ("\n".join(lines) + "\n").encode()
    source_path = approved / "approved.csv"
    source_path.write_bytes(payload)
    authority_key = Ed25519PrivateKey.generate()
    holder_key = Ed25519PrivateKey.generate()
    holder_public = holder_key.public_key().public_bytes_raw()
    rights = SourceRightsJournal(
        root / "rights.sqlite3",
        holder_keys={_HOLDER: authority_key.public_key().public_bytes_raw()},
    )
    source = PrivateSourceService(
        rights,
        [
            PrivateSourceLocation(
                approved_folder=approved,
                relative_file=Path("approved.csv"),
                holder=_HOLDER,
                source_id="closed-source",
                storage_profile="holder-folder",
                date_column="period",
                value_column="measure",
                protected_unit_column="protected_unit",
            )
        ],
    )
    digest = "sha256:" + sha256(payload).hexdigest()
    queries: dict[str, HolderComputeQuery] = {}
    for name, members in groups.items():
        month = months[name]
        use = SourceUseRequest(
            grant_id=f"synthetic-grant-{name}",
            source_id="closed-source",
            source_sha256=digest,
            purpose="bounded-analysis",
            audience="team-a",
            window=SourceDateWindow(
                start=date(2024, month, 1), end=date(2024, month, len(members))
            ),
        )
        rights.issue(_signed_grant(authority_key, use, holder=_HOLDER))
        queries[name] = HolderComputeQuery(
            use=use, execution_profile=_PROFILE, idempotency_key=f"synthetic-{name}"
        )

    state_path = root / "queries.sqlite3"

    def open_service() -> HolderComputeService:
        return HolderComputeService(
            sources=source,
            state_path=state_path,
            signing_key=holder_key,
            holder=_HOLDER,
            execution_profile=_PROFILE,
            minimum_units=3,
            verify_lease=lambda _: True,
        )

    def execute(service: HolderComputeService, name: str) -> SignedHolderComputeReceipt:
        lease = HolderComputeLease(
            job_id=f"synthetic-job-{name}",
            attempt=1,
            lease_id="synthetic-worker",
            expires_at=datetime.now(UTC) + timedelta(minutes=1),
        )
        return asyncio.run(service.execute(_SCOPE, queries[name], lease))

    return {
        "execute": execute,
        "groups": groups,
        "open_service": open_service,
        "queries": queries,
        "source_path": source_path,
        "state_path": state_path,
        "unit_names": unit_names,
    }


def test_holder_disclosure_membership_refuses_single_person_group_intersection(
    tmp_path: Path,
) -> None:
    """Link disjoint-date totals by protected unit across grants and process restarts."""
    groups = {
        "january": ("person-raw-a", "person-raw-b", "person-raw-c"),
        "february": ("person-raw-c", "person-raw-d", "person-raw-e"),
        "independent": ("person-raw-x", "person-raw-y", "person-raw-z"),
        "repeat": ("person-raw-a", "person-raw-b", "person-raw-c"),
    }
    fixture = _synthetic_membership_fixture(tmp_path, groups)
    service = fixture["open_service"]()
    january = fixture["execute"](service, "january")
    repeated = fixture["execute"](service, "january")
    assert repeated == january
    assert january.receipt.result.state == "complete"
    assert january.receipt.query.use.window.end < fixture["queries"]["february"].use.window.start

    with pytest.raises(SourceAccessRefusal, match="holder_compute_single_participant_disclosure"):
        fixture["execute"](service, "february")
    independent = fixture["execute"](service, "independent")
    assert independent.receipt.result.row_count == 3
    repeat_group = fixture["execute"](service, "repeat")
    assert repeat_group.receipt.result.row_count == 3

    restarted = fixture["open_service"]()
    with pytest.raises(SourceAccessRefusal, match="holder_compute_single_participant_disclosure"):
        fixture["execute"](restarted, "february")

    with closing(sqlite3.connect(fixture["state_path"])) as db:
        audit = db.execute(
            "SELECT request_key, query_sha256, decision, reason "
            "FROM holder_disclosure_audit ORDER BY request_key"
        ).fetchall()
        member_digests = [
            row[0]
            for row in db.execute("SELECT unit_digest FROM holder_disclosed_units").fetchall()
        ]
        audit_columns = {row[1] for row in db.execute("PRAGMA table_info(holder_disclosure_audit)")}
    expected = {
        query.idempotency_key: "sha256:"
        + sha256(to_canonical_bytes(query.model_dump(mode="json"))).hexdigest()
        for query in fixture["queries"].values()
        if query.idempotency_key != "synthetic-february"
    }
    assert {row[0]: row[1] for row in audit} == expected | {
        "synthetic-february": "sha256:"
        + sha256(
            to_canonical_bytes(fixture["queries"]["february"].model_dump(mode="json"))
        ).hexdigest()
    }
    decisions = {row[0]: (row[2], row[3]) for row in audit}
    assert decisions == {
        "synthetic-february": ("refused", "holder_compute_single_participant_disclosure"),
        "synthetic-independent": ("admitted", ""),
        "synthetic-january": ("admitted", ""),
        "synthetic-repeat": ("admitted", ""),
    }
    assert audit_columns == {
        "grant_id",
        "request_key",
        "query_sha256",
        "decision",
        "reason",
        "unit_set_signature",
    }
    assert member_digests and all(len(value) == 64 for value in member_digests)
    database_bytes = fixture["state_path"].read_bytes()
    for name in fixture["unit_names"]:
        assert name.encode() not in database_bytes
    assert b"hidden-private-value" not in database_bytes


def test_holder_disclosure_membership_refuses_singleton_created_by_three_queries(
    tmp_path: Path,
) -> None:
    """Use the full prior membership partition to block a triple-query singleton."""
    groups = {
        "first": ("unit-a", "unit-b", "unit-c", "unit-d", "unit-e", "unit-f"),
        "second": ("unit-a", "unit-b", "unit-c", "unit-d", "unit-g", "unit-h"),
        "third": ("unit-a", "unit-e", "unit-g", "unit-j", "unit-k", "unit-l"),
    }
    fixture = _synthetic_membership_fixture(tmp_path, groups)
    service = fixture["open_service"]()
    first = fixture["execute"](service, "first")
    second = fixture["execute"](service, "second")
    third_query = fixture["queries"]["third"]
    assert first.receipt.query.use.window.end < second.receipt.query.use.window.start
    assert second.receipt.query.use.window.end < third_query.use.window.start
    assert len(set(groups["first"]) & set(groups["third"])) == 2
    assert len(set(groups["second"]) & set(groups["third"])) == 2
    with pytest.raises(SourceAccessRefusal, match="holder_compute_single_participant_disclosure"):
        fixture["execute"](service, "third")
    with closing(sqlite3.connect(fixture["state_path"])) as db:
        rows = db.execute(
            "SELECT request_key, query_sha256, decision, reason "
            "FROM holder_disclosure_audit ORDER BY request_key"
        ).fetchall()
    assert [row[2:] for row in rows] == [
        ("admitted", ""),
        ("admitted", ""),
        ("refused", "holder_compute_single_participant_disclosure"),
    ]
    assert all(row[1].startswith("sha256:") for row in rows)


@pytest.mark.parametrize("change", ["member", "member-and-audit", "receipt"])
def test_holder_reconciles_the_full_prior_selection_before_another_release(
    tmp_path: Path, change: str
) -> None:
    """A replacement at fixed cardinality must not silently change the audience history."""
    fixture = _synthetic_membership_fixture(
        tmp_path,
        {
            "first": ("person-raw-a", "person-raw-b", "person-raw-c"),
            "next": ("person-raw-d", "person-raw-e", "person-raw-f"),
        },
    )
    first = fixture["execute"](fixture["open_service"](), "first")
    assert first.receipt.result.row_count == 3
    with closing(sqlite3.connect(fixture["state_path"])) as db, db:
        if change == "receipt":
            changed = first.model_copy(update={"signature": "0" * 128})
            updates = db.execute(
                "UPDATE holder_queries SET receipt=?", (changed.model_dump_json().encode(),)
            )
        else:
            updates = db.execute(
                "UPDATE holder_disclosed_units SET unit_digest=? WHERE rowid="
                "(SELECT MIN(rowid) FROM holder_disclosed_units)",
                ("f" * 64,),
            )
            if change == "member-and-audit":
                current = sorted(
                    row[0] for row in db.execute("SELECT unit_digest FROM holder_disclosed_units")
                )
                unverified = sha256(
                    to_canonical_bytes([first.receipt.disclosure_query_sha256, *current])
                ).hexdigest()
                db.execute("UPDATE holder_disclosure_audit SET unit_set_signature=?", (unverified,))
        assert updates.rowcount == 1
        assert db.execute("SELECT COUNT(*) FROM holder_disclosed_units").fetchone() == (3,)
    with pytest.raises(SourceAccessRefusal, match="holder_compute_disclosure_history_unknown"):
        fixture["execute"](fixture["open_service"](), "next")
    with closing(sqlite3.connect(fixture["state_path"])) as db:
        delivered = db.execute(
            "SELECT request_key FROM holder_queries WHERE receipt IS NOT NULL"
        ).fetchall()
    assert delivered == [("synthetic-first",)]
