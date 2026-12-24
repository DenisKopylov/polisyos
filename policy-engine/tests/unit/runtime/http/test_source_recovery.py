from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from hashlib import sha256
from pathlib import Path
from types import SimpleNamespace

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from polisyos.core.security import AccessScope, PIIAccessLevel, PolicyOSRole
from polisyos.fabric.ingestion.source_rights import (
    SignedSourceUseGrant,
    SourceDateWindow,
    SourceHolder,
    SourceRecipient,
    SourceRightsJournal,
    SourceUseGrant,
)
from polisyos.runtime.http.services.source_recovery import LocalSourceRecovery


def test_managed_copy_refuses_shared_link_then_confirms_exclusive_deletion(
    tmp_path: Path,
) -> None:
    """Never unlink a managed copy while another path still names the same bytes."""
    source = tmp_path / "managed.csv"
    alias = tmp_path / "other-owner.csv"
    payload = b"approved managed source\\n"
    source.write_bytes(payload)
    alias.hardlink_to(source)

    recovery = object.__new__(LocalSourceRecovery)
    object.__setattr__(recovery, "workspace", tmp_path)
    object.__setattr__(recovery, "managed_filename", source.name)

    expected = f"sha256:{sha256(payload).hexdigest()}"
    with pytest.raises(ValueError, match="source_recovery_managed_copy_not_exclusive"):
        recovery._remove_managed_copy(expected)
    assert source.read_bytes() == payload
    assert alias.read_bytes() == payload

    alias.unlink()
    assert recovery._remove_managed_copy(expected) == "deleted"
    assert not source.exists()


@pytest.mark.asyncio
async def test_expired_grant_does_not_authorize_local_source_decommission(
    tmp_path: Path,
) -> None:
    """Expiry stops source use but is not an owner instruction to delete copies."""
    holder = SourceHolder(issuer_id="holder-a", tenant_id="holder-tenant", cell_id="holder-cell")
    scope = AccessScope(
        tenant_id="tenant-a",
        cell_id="cell-a",
        principal_type="user",
        user_sub="operator-a",
        roles=frozenset({PolicyOSRole.ADMIN}),
        max_pii_tier=PIIAccessLevel.CRITICAL,
        mfa_verified=True,
    )
    recipient = SourceRecipient(
        tenant_id=scope.tenant_id,
        cell_id=scope.cell_id,
        subject=scope.user_sub,
    )
    signer = Ed25519PrivateKey.generate()
    public_key = signer.public_key().public_bytes(
        serialization.Encoding.Raw,
        serialization.PublicFormat.Raw,
    )
    journal = SourceRightsJournal(
        tmp_path / "source-rights.sqlite3",
        holder_keys={holder: public_key},
    )
    now = datetime.now(UTC)
    grant = SourceUseGrant(
        grant_id="grant-expired",
        source_id="source-a",
        source_sha256="sha256:" + "a" * 64,
        purpose="research",
        audience="policy-analysis",
        window=SourceDateWindow(start=date(2026, 1, 1), end=date(2026, 12, 31)),
        holder=holder,
        recipient=recipient,
        effects=("read", "store", "derive"),
        rights_revision=1,
        legal_profile="test-profile",
        storage_profile="dedicated-local",
        issued_at=now - timedelta(days=3),
        effective_at=now - timedelta(days=2),
        expires_at=now - timedelta(hours=1),
    )
    event_sha256 = journal.issue(
        SignedSourceUseGrant(
            grant=grant,
            signature=signer.sign(grant.signature_payload()).hex(),
        )
    )
    assert journal.current_head(grant.grant_id).status == "expired"

    managed = tmp_path / "managed.csv"
    managed.write_bytes(b"owner-retained source\n")

    class _Scheduler:
        stopped = False

        async def stop(self) -> None:
            self.stopped = True

    class _Cache:
        removed: int | None = None

        def hard_delete(self, *, connector_id: str) -> int:
            self.removed = 1
            return 1

    scheduler = _Scheduler()
    cache = _Cache()
    delivery = SimpleNamespace(rights=journal, covers=lambda _scope: True)
    recovery = LocalSourceRecovery(
        journal=journal,
        delivery=delivery,
        operator_subjects=frozenset({scope.user_sub}),
        workspace=tmp_path,
        connector_id="files.tabular",
        managed_filename=managed.name,
        shared_cas_retain_until=now + timedelta(days=1),
        scheduler=scheduler,
        cache=cache,
    )

    with pytest.raises(
        PermissionError,
        match="source_recovery_current_revocation_not_established",
    ):
        await recovery.decommission(
            scope=scope,
            grant_id=grant.grant_id,
            revocation_sha256=event_sha256,
        )

    assert managed.read_bytes() == b"owner-retained source\n"
    assert scheduler.stopped is False
    assert cache.removed is None
    assert not (tmp_path / ".retired-sources").exists()
