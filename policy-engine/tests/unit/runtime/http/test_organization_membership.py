"""Prove signed organization membership scope, ordering, and freshness."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Literal

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from pydantic import ValidationError

import polisyos.runtime.http.services.organization_authority as authority
from polisyos.core.security import PolicyOSRole
from polisyos.runtime.http.services.organization_authority import (
    MembershipGroupBinding,
    OrganizationAuthorityDenied,
    OrganizationAuthorityLedger,
    OrganizationMembership,
    OrganizationMembershipEvent,
    OrganizationMembershipSource,
    OrganizationPrincipal,
    SignedOrganizationMembership,
)

_ISSUER = "https://directory.example.test"
_AUDIENCE = "polisyos-membership-tests"
_SUBJECT = "same-external-subject"


def _principal(tenant_id: str, cell_id: str, subject: str = _SUBJECT) -> OrganizationPrincipal:
    return OrganizationPrincipal(
        issuer=_ISSUER,
        audience=_AUDIENCE,
        subject=subject,
        tenant_id=tenant_id,
        cell_id=cell_id,
    )


def _source(
    principal: OrganizationPrincipal,
    key: Ed25519PrivateKey,
    group_id: str,
    role: PolicyOSRole,
    *,
    max_event_age_seconds: int | None = 300,
) -> OrganizationMembershipSource:
    return OrganizationMembershipSource(
        tenant_id=principal.tenant_id,
        cell_id=principal.cell_id,
        issuer=principal.issuer,
        audience=principal.audience,
        verification_key=key.public_key().public_bytes_raw().hex(),
        group_bindings=(MembershipGroupBinding(group_id=group_id, role=role),),
        max_event_age_seconds=max_event_age_seconds,
    )


def _signed(
    principal: OrganizationPrincipal,
    key: Ed25519PrivateKey,
    revision: int,
    group_ids: frozenset[str],
    *,
    state: Literal["active", "inactive", "removed"] = "active",
    event_at: datetime | None = None,
) -> SignedOrganizationMembership:
    event = OrganizationMembershipEvent(
        principal=principal,
        revision=revision,
        state=state,
        group_ids=group_ids,
        event_at=event_at if event_at is not None else datetime.now(UTC),
    )
    return SignedOrganizationMembership(
        event=event, signature=key.sign(event.signature_payload()).hex()
    )


def test_same_issuer_subject_is_partitioned_by_exact_tenant_and_cell(
    tmp_path: Path,
) -> None:
    key_a = Ed25519PrivateKey.generate()
    key_b = Ed25519PrivateKey.generate()
    principal_a = _principal("tenant-a", "cell-west")
    principal_b = _principal("tenant-b", "cell-east")
    source_a = _source(principal_a, key_a, "groups/a-analysts", PolicyOSRole.ANALYST)
    source_b = _source(
        principal_b,
        key_b,
        "groups/b-viewers",
        PolicyOSRole.VIEWER,
        max_event_age_seconds=None,
    )
    path = tmp_path / "organization.sqlite3"
    ledger = OrganizationAuthorityLedger(path, membership_sources=(source_a, source_b))
    assert principal_a.effective_subject == principal_b.effective_subject
    assert ledger.membership_source_policy_for(principal_a) == source_a
    assert ledger.membership_source_policy_for(principal_b) == source_b
    assert source_a.max_event_age_seconds == 300
    assert source_b.max_event_age_seconds is None

    event_a = _signed(principal_a, key_a, 1, frozenset({"groups/a-analysts"}))
    event_b = _signed(principal_b, key_b, 1, frozenset({"groups/b-viewers"}))
    member_a = ledger.apply_membership(event_a)
    member_b = ledger.apply_membership(event_b)
    assert member_a.roles == frozenset({PolicyOSRole.ANALYST})
    assert member_b.roles == frozenset({PolicyOSRole.VIEWER})
    changed_scope = event_a.event.model_copy(update={"principal": principal_b})
    with pytest.raises(OrganizationAuthorityDenied, match="signature_invalid"):
        ledger.apply_membership(
            SignedOrganizationMembership(event=changed_scope, signature=event_a.signature)
        )

    reopened = OrganizationAuthorityLedger(path, membership_sources=(source_a, source_b))
    member_a = reopened.require_active_subject(
        principal_a.tenant_id, principal_a.cell_id, principal_a.effective_subject
    )
    member_b = reopened.require_active_subject(
        principal_b.tenant_id, principal_b.cell_id, principal_b.effective_subject
    )
    assert member_a.roles == frozenset({PolicyOSRole.ANALYST})
    assert member_b.roles == frozenset({PolicyOSRole.VIEWER})
    absent = reopened.membership_source_policy_for(_principal("tenant-c", "cell-west"))
    assert absent is None


def test_group_snapshot_is_required_and_owner_admin_requires_a_mapped_group(
    tmp_path: Path,
) -> None:
    owner = _principal("tenant-a", "cell-a", "organization-owner")
    key = Ed25519PrivateKey.generate()
    source = _source(owner, key, "groups/administrators", PolicyOSRole.ADMIN)
    with pytest.raises(ValidationError):
        OrganizationMembershipEvent.model_validate(
            {
                "principal": owner,
                "revision": 1,
                "state": "active",
                "event_at": datetime.now(UTC),
            }
        )

    legacy = OrganizationAuthorityLedger(tmp_path / "legacy.sqlite3")
    legacy.create_organization(owner)
    assert legacy.require_active_subject(
        owner.tenant_id, owner.cell_id, owner.effective_subject
    ).roles == frozenset({PolicyOSRole.ADMIN})

    ledger = OrganizationAuthorityLedger(
        tmp_path / "organization.sqlite3", membership_sources=(source,)
    )
    ledger.create_organization(owner)
    with pytest.raises(OrganizationAuthorityDenied, match="source_snapshot_required"):
        ledger.require_active_subject(owner.tenant_id, owner.cell_id, owner.effective_subject)
    now = datetime.now(UTC)
    empty = ledger.apply_membership(
        _signed(owner, key, 1, frozenset(), event_at=now - timedelta(seconds=2))
    )
    assert empty.state == "inactive"
    assert not empty.roles
    with pytest.raises(OrganizationAuthorityDenied, match="membership_inactive"):
        ledger.require_active_subject(owner.tenant_id, owner.cell_id, owner.effective_subject)

    mapped = ledger.apply_membership(
        _signed(
            owner,
            key,
            2,
            frozenset({"groups/administrators"}),
            event_at=now - timedelta(seconds=1),
        )
    )
    assert mapped.state == "active"
    assert mapped.roles == frozenset({PolicyOSRole.ADMIN})
    assert ledger.require_active_subject(
        owner.tenant_id, owner.cell_id, owner.effective_subject
    ).roles == frozenset({PolicyOSRole.ADMIN})


def test_revision_gaps_conflicts_and_old_replays_do_not_change_the_head(
    tmp_path: Path,
) -> None:
    principal = _principal("tenant-a", "cell-a")
    key = Ed25519PrivateKey.generate()
    source = OrganizationMembershipSource(
        tenant_id=principal.tenant_id,
        cell_id=principal.cell_id,
        issuer=principal.issuer,
        audience=principal.audience,
        verification_key=key.public_key().public_bytes_raw().hex(),
        group_bindings=(
            MembershipGroupBinding(group_id="groups/analysts", role=PolicyOSRole.ANALYST),
            MembershipGroupBinding(group_id="groups/viewers", role=PolicyOSRole.VIEWER),
        ),
        max_event_age_seconds=300,
    )
    path = tmp_path / "organization.sqlite3"
    ledger = OrganizationAuthorityLedger(path, membership_sources=(source,))
    base = datetime.now(UTC)
    first = _signed(
        principal,
        key,
        1,
        frozenset({"groups/analysts"}),
        event_at=base - timedelta(seconds=40),
    )
    with pytest.raises(OrganizationAuthorityDenied, match="revision_gap"):
        ledger.apply_membership(_signed(principal, key, 2, frozenset({"groups/viewers"})))
    ledger.apply_membership(first)
    with pytest.raises(OrganizationAuthorityDenied, match="revision_gap"):
        ledger.apply_membership(_signed(principal, key, 3, frozenset({"groups/viewers"})))

    regressed = _signed(
        principal,
        key,
        2,
        frozenset({"groups/viewers"}),
        event_at=base - timedelta(seconds=41),
    )
    with pytest.raises(OrganizationAuthorityDenied, match="time_regressed"):
        ledger.apply_membership(regressed)
    second = _signed(
        principal,
        key,
        2,
        frozenset({"groups/viewers"}),
        event_at=base - timedelta(seconds=30),
    )
    current = ledger.apply_membership(second)
    assert current.source_revision == 2
    assert current.roles == frozenset({PolicyOSRole.VIEWER})
    assert ledger.apply_membership(first) == current
    changed_first = _signed(principal, key, 1, frozenset({"groups/viewers"}))
    with pytest.raises(OrganizationAuthorityDenied, match="revision_conflict"):
        ledger.apply_membership(changed_first)

    removed = _signed(
        principal,
        key,
        3,
        frozenset(),
        state="removed",
        event_at=base - timedelta(seconds=20),
    )
    final = ledger.apply_membership(removed)
    assert final.state == "removed" and not final.roles
    assert ledger.apply_membership(first) == final
    reopened = OrganizationAuthorityLedger(path, membership_sources=(source,))
    with pytest.raises(OrganizationAuthorityDenied, match="membership_inactive"):
        reopened.require_active_subject(
            principal.tenant_id, principal.cell_id, principal.effective_subject
        )
    with reopened.connection() as connection:
        rows = connection.execute(
            "SELECT revision FROM organization_membership_events "
            "WHERE tenant=? AND cell=? AND subject=? ORDER BY revision",
            (principal.tenant_id, principal.cell_id, principal.effective_subject),
        ).fetchall()
    assert rows == [(1,), (2,), (3,)]


def test_freshness_policy_checks_ingest_use_future_and_legacy_absence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    principal = _principal("tenant-a", "cell-a")
    key = Ed25519PrivateKey.generate()
    source = _source(
        principal,
        key,
        "groups/analysts",
        PolicyOSRole.ANALYST,
        max_event_age_seconds=30,
    )
    path = tmp_path / "organization.sqlite3"
    ledger = OrganizationAuthorityLedger(path, membership_sources=(source,))
    clock = {"now": datetime.now(UTC)}

    def fake_now() -> datetime:
        return clock["now"]

    monkeypatch.setattr(authority, "_membership_now", fake_now)
    too_old = _signed(
        principal,
        key,
        1,
        frozenset({"groups/analysts"}),
        event_at=clock["now"] - timedelta(seconds=31),
    )
    with pytest.raises(OrganizationAuthorityDenied, match="snapshot_stale"):
        ledger.apply_membership(too_old)
    clock["now"] -= timedelta(seconds=2)
    reopened = OrganizationAuthorityLedger(path, membership_sources=(source,))
    with pytest.raises(OrganizationAuthorityDenied, match="snapshot_stale"):
        reopened.apply_membership(too_old)
    clock["now"] += timedelta(seconds=2)
    future = _signed(
        principal,
        key,
        1,
        frozenset({"groups/analysts"}),
        event_at=clock["now"] + timedelta(seconds=1),
    )
    with pytest.raises(OrganizationAuthorityDenied, match="event_time_in_future"):
        ledger.apply_membership(future)
    naive = _signed(
        principal,
        key,
        1,
        frozenset({"groups/analysts"}),
        event_at=datetime.now(),
    )
    with pytest.raises(OrganizationAuthorityDenied, match="event_time_invalid"):
        ledger.apply_membership(naive)

    event_at = clock["now"] - timedelta(seconds=10)
    accepted = ledger.apply_membership(
        _signed(principal, key, 1, frozenset({"groups/analysts"}), event_at=event_at)
    )
    assert accepted.source_revision == 1
    clock["now"] = event_at + timedelta(seconds=31)
    with pytest.raises(OrganizationAuthorityDenied, match="snapshot_stale"):
        ledger.require_active_subject(
            principal.tenant_id, principal.cell_id, principal.effective_subject
        )
    clock["now"] = event_at - timedelta(seconds=1)
    with pytest.raises(OrganizationAuthorityDenied, match="event_time_in_future"):
        ledger.require_active_subject(
            principal.tenant_id, principal.cell_id, principal.effective_subject
        )

    legacy_principal = _principal("tenant-legacy", "cell-legacy")
    legacy_key = Ed25519PrivateKey.generate()
    legacy_source = _source(
        legacy_principal,
        legacy_key,
        "groups/analysts",
        PolicyOSRole.ANALYST,
        max_event_age_seconds=None,
    )
    legacy_ledger = OrganizationAuthorityLedger(
        tmp_path / "legacy-source.sqlite3", membership_sources=(legacy_source,)
    )
    clock["now"] = datetime.now(UTC)
    old_but_not_future = _signed(
        legacy_principal,
        legacy_key,
        1,
        frozenset({"groups/analysts"}),
        event_at=clock["now"] - timedelta(days=365),
    )
    legacy = legacy_ledger.apply_membership(old_but_not_future)
    assert legacy.roles == frozenset({PolicyOSRole.ANALYST})
    policy = legacy_ledger.membership_source_policy_for(legacy_principal)
    assert policy is not None and policy.max_event_age_seconds is None


@pytest.mark.parametrize(
    "corruption", ["revision_rollback", "revision_zero", "missing_head", "missing_member"]
)
def test_membership_source_head_cannot_be_rolled_back_or_removed(
    tmp_path: Path, corruption: str
) -> None:
    principal = _principal("tenant-a", "cell-a")
    key = Ed25519PrivateKey.generate()
    source = OrganizationMembershipSource(
        tenant_id=principal.tenant_id,
        cell_id=principal.cell_id,
        issuer=principal.issuer,
        audience=principal.audience,
        verification_key=key.public_key().public_bytes_raw().hex(),
        group_bindings=(
            MembershipGroupBinding(group_id="groups/analysts", role=PolicyOSRole.ANALYST),
            MembershipGroupBinding(group_id="groups/viewers", role=PolicyOSRole.VIEWER),
        ),
        max_event_age_seconds=300,
    )
    path = tmp_path / "organization.sqlite3"
    ledger = OrganizationAuthorityLedger(path, membership_sources=(source,))
    base = datetime.now(UTC)
    ledger.apply_membership(
        _signed(
            principal,
            key,
            1,
            frozenset({"groups/analysts"}),
            event_at=base - timedelta(seconds=2),
        )
    )
    ledger.apply_membership(
        _signed(
            principal,
            key,
            2,
            frozenset({"groups/viewers"}),
            event_at=base - timedelta(seconds=1),
        )
    )
    with ledger.connection(locked=True) as connection:
        row = connection.execute(
            "SELECT member_json FROM organization_members WHERE tenant=? AND cell=? AND subject=?",
            (principal.tenant_id, principal.cell_id, principal.effective_subject),
        ).fetchone()
        assert row is not None
        if corruption == "missing_member":
            connection.execute(
                "DELETE FROM organization_members WHERE tenant=? AND cell=? AND subject=?",
                (principal.tenant_id, principal.cell_id, principal.effective_subject),
            )
        else:
            member = OrganizationMembership.model_validate_json(row[0])
            revision = {"revision_rollback": 1, "revision_zero": 0}.get(corruption)
            if revision is not None:
                member = member.model_copy(update={"source_revision": revision})
                connection.execute(
                    "UPDATE organization_members SET member_json=? "
                    "WHERE tenant=? AND cell=? AND subject=?",
                    (
                        member.model_dump_json(),
                        principal.tenant_id,
                        principal.cell_id,
                        principal.effective_subject,
                    ),
                )
            elif corruption == "missing_head":
                connection.execute(
                    "DELETE FROM organization_membership_events "
                    "WHERE tenant=? AND cell=? AND subject=? AND revision=2",
                    (principal.tenant_id, principal.cell_id, principal.effective_subject),
                )

    reopened = OrganizationAuthorityLedger(path, membership_sources=(source,))
    with pytest.raises(OrganizationAuthorityDenied, match="provenance_changed"):
        reopened.require_active_subject(
            principal.tenant_id, principal.cell_id, principal.effective_subject
        )


def test_expired_snapshot_stays_expired_after_clock_reversal_and_reopen(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    principal = _principal("tenant-a", "cell-a")
    key = Ed25519PrivateKey.generate()
    source = _source(principal, key, "readers", PolicyOSRole.VIEWER, max_event_age_seconds=30)
    path = tmp_path / "membership.sqlite"
    directory = OrganizationAuthorityLedger(path, membership_sources=(source,))
    start = datetime.now(UTC)
    observed = start
    monkeypatch.setattr(authority, "_membership_now", lambda: observed)
    current = _signed(principal, key, 1, frozenset({"readers"}), event_at=start)
    directory.apply_membership(current)
    lookup = (principal.tenant_id, principal.cell_id, principal.effective_subject)
    observed = start + timedelta(seconds=31)
    with (
        pytest.raises(OrganizationAuthorityDenied, match="snapshot_stale"),
        directory.hold_active_subject(*lookup),
    ):
        pytest.fail("an expired grant reached the consumer")
    observed = start + timedelta(seconds=29)
    reopened = OrganizationAuthorityLedger(path, membership_sources=(source,))
    with pytest.raises(OrganizationAuthorityDenied, match="snapshot_stale"):
        reopened.require_active_subject(*lookup)
    with pytest.raises(OrganizationAuthorityDenied, match="snapshot_stale"):
        reopened.apply_membership(current)
    observed = start + timedelta(seconds=32)
    renewed = _signed(principal, key, 2, frozenset({"readers"}), event_at=observed)
    reopened.apply_membership(renewed)
    assert reopened.require_active_subject(*lookup).source_revision == 2


def test_handoff_does_not_promote_a_signed_reader_or_reactivate_a_disabled_member(
    tmp_path: Path,
) -> None:
    owner = _principal("tenant-a", "cell-a", "original")
    standby = _principal("tenant-a", "cell-a", "next")
    disabled = _principal("tenant-a", "cell-a", "disabled")
    key = Ed25519PrivateKey.generate()
    source = _source(owner, key, "readers", PolicyOSRole.VIEWER)
    ledger = OrganizationAuthorityLedger(tmp_path / "handoff.sqlite", membership_sources=(source,))
    for who in (owner, standby, disabled):
        ledger.apply_membership(_signed(who, key, 1, frozenset({"readers"})))
    ledger.create_organization(owner, successor=standby)
    assert ledger.require_active_subject(
        owner.tenant_id, owner.cell_id, owner.effective_subject
    ).roles == frozenset({PolicyOSRole.VIEWER})
    ledger.revoke_member(owner, disabled, 1)
    with pytest.raises(OrganizationAuthorityDenied, match="membership_inactive"):
        ledger.transfer_owner(owner, disabled, 1)
    transfer = ledger.transfer_owner(owner, standby, 1, accepted_by=standby)
    assert transfer.owner == standby
    successor = ledger.require_active_subject(
        standby.tenant_id, standby.cell_id, standby.effective_subject
    )
    assert successor.roles == frozenset({PolicyOSRole.VIEWER}) and successor.source_revision == 1
    with pytest.raises(OrganizationAuthorityDenied, match="membership_inactive"):
        ledger.require_active_subject(owner.tenant_id, owner.cell_id, owner.effective_subject)
