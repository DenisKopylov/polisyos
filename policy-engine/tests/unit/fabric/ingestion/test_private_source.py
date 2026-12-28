"""Verify approved-folder connector effects and actual stored snapshot readback."""

import json
import sqlite3
from contextlib import closing
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from hashlib import sha256
from pathlib import Path
from typing import Any

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

import polisyos.fabric.ingestion.source_rights as source_rights_module
from polisyos.core.artifacts import FileSystemCAS, load_core_json_artifact
from polisyos.core.canon import to_canonical_bytes
from polisyos.core.security import AccessScope, PIIAccessLevel, PolicyOSRole
from polisyos.fabric.connectors.base import ConnectionHandle
from polisyos.fabric.connectors.sources.file_tabular import FileTabularConnector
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
from polisyos.ir.connectors import FetchRequest, FetchResult

TENANT_A = "00000000-0000-0000-0000-000000000011"
TENANT_B = "00000000-0000-0000-0000-000000000022"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("name", "payload"),
    [
        (
            "closed.csv",
            b"period,measure,protected\n2024-01-01,3,forbidden-canary\n2024-02-01,50,outside\n",
        ),
        (
            "closed.jsonl",
            b'{"period":"2024-01-01","measure":3,"protected":"forbidden-canary"}\n'
            b'{"period":"2024-02-01","measure":50,"protected":"outside"}\n',
        ),
    ],
)
async def test_stock_file_to_effect_bound_snapshot(
    tmp_path: Path, name: str, payload: bytes
) -> None:
    holder = SourceHolder(issuer_id="holder", tenant_id=TENANT_B, cell_id="holder-cell")
    recipient = SourceRecipient(tenant_id=TENANT_A, cell_id="recipient-cell", subject="effective:A")
    scope = AccessScope(
        tenant_id=TENANT_A,
        cell_id=recipient.cell_id,
        principal_type="user",
        user_sub=recipient.subject,
        roles=frozenset({PolicyOSRole.VIEWER}),
        max_pii_tier=PIIAccessLevel.HIGH,
        mfa_verified=True,
    )
    now = datetime.now(UTC)
    start, end = date(2024, 1, 1), date(2024, 1, 31)
    request = SourceUseRequest(
        grant_id="initial",
        source_id="holder-dataset",
        source_sha256="sha256:" + sha256(payload).hexdigest(),
        purpose="analysis",
        audience="research",
        window=SourceDateWindow(start=start, end=end),
    )
    grant = SourceUseGrant(
        **request.model_dump(mode="python"),
        holder=holder,
        recipient=recipient,
        effects=("discover", "read", "store", "derive", "release"),
        rights_revision=1,
        legal_profile="local-training",
        storage_profile="selected-folder",
        issued_at=now - timedelta(minutes=1),
        effective_at=now - timedelta(seconds=30),
        expires_at=now + timedelta(minutes=5),
    )
    signer = Ed25519PrivateKey.generate()
    rights_path = tmp_path / "rights.sqlite3"
    rights = SourceRightsJournal(
        rights_path, holder_keys={holder: signer.public_key().public_bytes_raw()}
    )
    grant_event = rights.issue(
        SignedSourceUseGrant(grant=grant, signature=signer.sign(grant.signature_payload()).hex())
    )
    approved = tmp_path / "holder"
    approved.mkdir()
    path = approved / name
    path.write_bytes(payload)
    (approved / "unassigned.csv").write_text("other,scope\n99,other\n")
    location = PrivateSourceLocation(
        approved_folder=approved,
        relative_file=Path(name),
        holder=holder,
        source_id=request.source_id,
        storage_profile=grant.storage_profile,
        date_column="period",
        value_column="measure",
    )
    service = PrivateSourceService(rights, [location])
    cas_root = tmp_path / "recipient-cas"
    store = FileSystemCAS(
        cas_root, tenant_id=TENANT_A, cell_id=recipient.cell_id, ownership_enforced=True
    )
    description = await service.inspect(scope, request)
    assert description.dataset_id == "closed"
    assert description.request == request
    assert description.grant_event_sha256 == grant_event
    assert description.legal_profile == "local-training"
    ref = await service.materialize(scope, request, store=store)

    reopened = PrivateSourceService(
        SourceRightsJournal(
            rights_path, holder_keys={holder: signer.public_key().public_bytes_raw()}
        ),
        [],
    )
    snapshot = reopened.read_snapshot(scope, request, ref, store=store)
    assert snapshot.stats["row_count"] == 1
    values = load_core_json_artifact(store, snapshot.data_ref)
    assert values["rows"] == [{"observation_date": date(2024, 1, 1), "value": 3}]
    assert all(
        b"forbidden-canary" not in file.read_bytes()
        for file in cas_root.rglob("*")
        if file.is_file()
    )
    with pytest.raises(SourceAccessRefusal, match="source_grant_effect_forbidden") as refusal:
        reopened.read_snapshot(scope, request, ref, store=store, for_model=True)
    assert refusal.value.open_route == "public_catalog"
    for wrong in (replace(scope, tenant_id=TENANT_B), replace(scope, user_sub="effective:B")):
        with pytest.raises(SourceAccessRefusal, match="source_grant_recipient_mismatch"):
            await service.inspect(wrong, request)
    changed_window = request.model_copy(update={"window": SourceDateWindow(start=start, end=start)})
    with pytest.raises(SourceAccessRefusal, match="source_grant_request_mismatch"):
        await service.materialize(scope, changed_window, store=store)
    path.write_bytes(payload.replace(b"forbidden-canary", b"new-source-edition"))
    with pytest.raises(SourceAccessRefusal, match="private_source_version_not_admitted"):
        await service.materialize(scope, request, store=store)
    newer = grant.model_copy(
        update={
            "grant_id": "later-edition",
            "source_sha256": "sha256:" + sha256(path.read_bytes()).hexdigest(),
            "window": SourceDateWindow(start=date(2024, 2, 1), end=date(2024, 2, 29)),
            "rights_revision": 2,
        }
    )
    newer_use = SourceUseRequest.model_validate(
        newer.model_dump(mode="python", include=set(SourceUseRequest.model_fields))
    )
    rights.issue(
        SignedSourceUseGrant(
            grant=newer,
            signature=signer.sign(newer.signature_payload()).hex(),
        )
    )
    next_ref = await service.materialize(scope, newer_use, store=store)
    updated = reopened.read_snapshot(scope, newer_use, next_ref, store=store)
    assert load_core_json_artifact(store, updated.data_ref)["rows"] == [
        {"observation_date": date(2024, 2, 1), "value": 50}
    ]
    assert next_ref != ref
    revocation = SourceUseRevocation(
        grant_id=grant.grant_id,
        grant_event_sha256=grant_event,
        holder=holder,
        rights_revision=2,
        reason="operator-withdrawal",
        issued_at=datetime.now(UTC),
    )
    rights.revoke(
        SignedSourceUseRevocation(
            revocation=revocation,
            signature=signer.sign(revocation.signature_payload()).hex(),
        )
    )
    with pytest.raises(SourceAccessRefusal, match="source_grant_revoked"):
        reopened.read_snapshot(scope, request, ref, store=store)
    assert reopened.read_snapshot(scope, newer_use, next_ref, store=store) == updated
    with closing(sqlite3.connect(rights_path)) as db, db:
        erased = db.execute(
            "DELETE FROM source_bindings WHERE identity = ?",
            (to_canonical_bytes(next_ref.model_dump(mode="json")).decode(),),
        )
        assert erased.rowcount == 1
    with pytest.raises(SourceAccessRefusal, match="private_source_snapshot_binding_missing"):
        reopened.read_snapshot(scope, newer_use, next_ref, store=store)
    (tmp_path / "witness.json").write_text(
        json.dumps(
            {
                "description": description.model_dump(mode="json"),
                "current_projection": ref.model_dump(mode="json"),
                "new_projection": next_ref.model_dump(mode="json"),
                "snapshots": [snapshot.model_dump(mode="json"), updated.model_dump(mode="json")],
                "revoke_events": [rights.current_head(request.grant_id).model_dump(mode="json")],
            },
            indent=2,
        )
    )
    audit = rights_path.with_suffix(".access.jsonl").read_text()
    assert "source_grant_effect_forbidden" in audit and "source_grant_revoked" in audit
    assert "forbidden-canary" not in audit and str(approved) not in audit


@pytest.mark.asyncio
async def test_private_source_expiry_during_actual_read_prevents_persistence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    holder = SourceHolder(issuer_id="holder", tenant_id=TENANT_B, cell_id="holder-cell")
    recipient = SourceRecipient(tenant_id=TENANT_A, cell_id="recipient-cell", subject="effective:A")
    scope = AccessScope(
        tenant_id=TENANT_A,
        cell_id=recipient.cell_id,
        principal_type="user",
        user_sub=recipient.subject,
        roles=frozenset({PolicyOSRole.VIEWER}),
        max_pii_tier=PIIAccessLevel.HIGH,
        mfa_verified=True,
    )
    payload = b"period,measure\n2024-01-01,50\n"
    now = datetime.now(UTC)
    request = SourceUseRequest(
        grant_id="expires-during-read",
        source_id="holder-dataset",
        source_sha256="sha256:" + sha256(payload).hexdigest(),
        purpose="analysis",
        audience="research",
        window=SourceDateWindow(start=date(2024, 1, 1), end=date(2024, 12, 31)),
    )
    grant = SourceUseGrant(
        **request.model_dump(mode="python"),
        holder=holder,
        recipient=recipient,
        effects=("discover", "read", "store", "derive", "release"),
        rights_revision=1,
        legal_profile="local-training",
        storage_profile="selected-folder",
        issued_at=now - timedelta(minutes=1),
        effective_at=now - timedelta(seconds=30),
        expires_at=now + timedelta(minutes=5),
    )
    signer = Ed25519PrivateKey.generate()
    rights = SourceRightsJournal(
        tmp_path / "rights.sqlite3",
        holder_keys={holder: signer.public_key().public_bytes_raw()},
    )
    rights.issue(
        SignedSourceUseGrant(
            grant=grant,
            signature=signer.sign(grant.signature_payload()).hex(),
        )
    )
    approved = tmp_path / "holder"
    approved.mkdir()
    (approved / "closed.csv").write_bytes(payload)
    location = PrivateSourceLocation(
        approved_folder=approved,
        relative_file=Path("closed.csv"),
        holder=holder,
        source_id=request.source_id,
        storage_profile=grant.storage_profile,
        date_column="period",
        value_column="measure",
    )
    service = PrivateSourceService(rights, [location])
    cas_root = tmp_path / "recipient-cas"
    store = FileSystemCAS(
        cas_root,
        tenant_id=TENANT_A,
        cell_id=recipient.cell_id,
        ownership_enforced=True,
    )
    files_before = {path.relative_to(cas_root) for path in cas_root.rglob("*") if path.is_file()}

    class ControlledDatetime(datetime):
        current = datetime.now(UTC)

        @classmethod
        def now(cls, tz=None):
            return cls.current

    monkeypatch.setattr(source_rights_module, "datetime", ControlledDatetime)
    original_fetch = FileTabularConnector.fetch

    async def expire_after_fetch(
        self: FileTabularConnector,
        handle: ConnectionHandle,
        fetch_request: FetchRequest,
    ) -> FetchResult[Any]:
        result = await original_fetch(self, handle, fetch_request)
        ControlledDatetime.current = grant.expires_at + timedelta(seconds=1)
        return result

    monkeypatch.setattr(FileTabularConnector, "fetch", expire_after_fetch)
    with pytest.raises(SourceAccessRefusal, match="source_grant_expired"):
        await service.materialize(scope, request, store=store)

    files_after = {path.relative_to(cas_root) for path in cas_root.rglob("*") if path.is_file()}
    assert files_after == files_before
