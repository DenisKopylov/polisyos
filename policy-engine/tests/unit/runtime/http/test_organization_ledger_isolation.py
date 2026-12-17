"""Exercise independent local ledger partitions over an identical external subject."""

from __future__ import annotations

from pathlib import Path

import pytest

from polisyos.runtime.http.services.organization_authority import (
    OrganizationAuthorityDenied,
    OrganizationAuthorityLedger,
    OrganizationPrincipal,
)


def _principal(tenant: str, cell: str, subject: str) -> OrganizationPrincipal:
    return OrganizationPrincipal(
        issuer="https://directory.invalid",
        audience="local-test",
        subject=subject,
        tenant_id=tenant,
        cell_id=cell,
    )


def test_sqlite_owner_and_emergency_removal_are_scoped_after_reopen(tmp_path: Path) -> None:
    path = tmp_path / "shared.sqlite"
    ledger = OrganizationAuthorityLedger(path)
    scopes = (("alpha", "west"), ("beta", "west"), ("alpha", "east"))
    pairs = [(_principal(*scope, "owner"), _principal(*scope, "colleague")) for scope in scopes]
    for owner, colleague in pairs:
        ledger.create_organization(owner, successor=colleague)
    actor = pairs[0][1].effective_subject
    assert {member.effective_subject for _, member in pairs} == {actor}

    reopened = OrganizationAuthorityLedger(path)
    for scope, (owner, colleague) in zip(scopes, pairs, strict=True):
        record = reopened.get_ownership(*scope)
        assert record is not None and record.owner == owner
        assert reopened.require_active_subject(*scope, actor).principal == colleague
        for _, foreign in pairs:
            if foreign != colleague:
                with pytest.raises(OrganizationAuthorityDenied, match="target_scope_mismatch"):
                    reopened.revoke_member(owner, foreign, 1)
    with pytest.raises(OrganizationAuthorityDenied, match="membership_inactive"):
        reopened.require_active_subject("beta", "east", actor)
    reopened.revoke_member(*pairs[0], 1)
    final = OrganizationAuthorityLedger(path)
    with pytest.raises(OrganizationAuthorityDenied, match="membership_inactive"):
        final.require_active_subject(*scopes[0], actor)
    remaining = [final.require_active_subject(*scope, actor).principal for scope in scopes[1:]]
    assert remaining == [member for _, member in pairs[1:]]
    with final.connection() as connection:
        removals = connection.execute(
            "SELECT tenant,cell FROM organization_operator_events WHERE kind=?",
            ("organization_member_emergency_disabled",),
        ).fetchall()
    assert removals == [scopes[0]]


@pytest.mark.parametrize("foreign_scope", [("beta", "west"), ("alpha", "east")])
@pytest.mark.parametrize("changed", ["owner", "standby_successor", "whole_record"])
def test_sqlite_owner_read_rejects_substituted_record(
    tmp_path: Path,
    foreign_scope: tuple[str, str],
    changed: str,
) -> None:
    path = tmp_path / "shared.sqlite"
    ledger = OrganizationAuthorityLedger(path)
    local = ("alpha", "west")
    first, second = [
        ledger.create_organization(
            _principal(*scope, "owner"), successor=_principal(*scope, "colleague")
        )
        for scope in (local, foreign_scope)
    ]
    # Keep the selected SQL tuple and revision intact. Only the stored assertion differs.
    substituted = (
        second
        if changed == "whole_record"
        else first.model_copy(update={changed: getattr(second, changed)})
    )
    with ledger.connection(locked=True) as connection:
        connection.execute(
            "UPDATE organization_owners SET owner_json=? WHERE tenant=? AND cell=?",
            (substituted.model_dump_json(), *local),
        )
    reopened = OrganizationAuthorityLedger(path)
    assert reopened.get_ownership(*foreign_scope) == second
    with pytest.raises(OrganizationAuthorityDenied, match="ownership_scope_mismatch"):
        reopened.get_ownership(*local)


@pytest.mark.parametrize("foreign_scope", [("alpha", "east"), ("beta", "west")])
def test_emergency_removal_cannot_follow_a_foreign_membership_payload(
    tmp_path: Path,
    foreign_scope: tuple[str, str],
) -> None:
    path = tmp_path / "partitions.sqlite"
    ledger = OrganizationAuthorityLedger(path)
    local = ("alpha", "west")
    actor = _principal(*local, "owner")
    member = _principal(*local, "colleague")
    ledger.create_organization(actor, successor=member)
    other = _principal(*foreign_scope, "colleague")
    ledger.create_organization(_principal(*foreign_scope, "owner"), successor=other)
    subject = member.effective_subject
    before = ledger.require_active_subject(*foreign_scope, subject)
    with ledger.connection(locked=True) as connection:
        connection.execute(
            "UPDATE organization_members SET member_json=? WHERE tenant=? AND cell=? AND subject=?",
            (before.model_dump_json(), *local, subject),
        )
    with pytest.raises(OrganizationAuthorityDenied, match="membership_wrong_subject"):
        ledger.revoke_member(actor, member, 1)
    assert (
        OrganizationAuthorityLedger(path).require_active_subject(*foreign_scope, subject) == before
    )
    with ledger.connection() as connection:
        assert connection.execute(
            "SELECT count(*) FROM organization_operator_events WHERE kind=?",
            ("organization_member_emergency_disabled",),
        ).fetchone() == (0,)
