"""Persist current organization identity and independently verified authority."""

from __future__ import annotations

import hashlib
import json
import sqlite3
from contextlib import closing, contextmanager
from contextvars import ContextVar
from datetime import UTC, datetime, timedelta
from threading import Condition
from typing import TYPE_CHECKING, Annotated, Literal

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
from pydantic import BaseModel, ConfigDict, Field, StringConstraints

from polisyos.core.canon import to_canonical_bytes
from polisyos.core.security import PolicyOSRole, action_commit_bound, hold_action_commit

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator
    from contextlib import ExitStack
    from pathlib import Path

    from polisyos.core.security import UserIdentityClaims
    from polisyos.runtime.http.services.organization_appointments import (
        OrganizationMandateTrust,
    )

_Id = Annotated[str, StringConstraints(pattern=r"^\S+$", min_length=1, max_length=512)]
_Key = Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{64}$")]
_Signature = Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{128}$")]
_SIGN_MEMBERSHIP = b"polisyos.organization.membership.v1\x00"


def _membership_now() -> datetime:
    """Return the UTC instant used to validate current membership evidence."""
    return datetime.now(UTC)


_SCHEMA = """
CREATE TABLE IF NOT EXISTS organization_managed_scopes (
    tenant TEXT NOT NULL, cell TEXT NOT NULL, PRIMARY KEY (tenant,cell)
);
CREATE TABLE IF NOT EXISTS organization_owners (
    tenant TEXT NOT NULL, cell TEXT NOT NULL, owner_json TEXT NOT NULL,
    PRIMARY KEY (tenant, cell)
);
CREATE TABLE IF NOT EXISTS organization_members (
    tenant TEXT NOT NULL, cell TEXT NOT NULL, subject TEXT NOT NULL, member_json TEXT NOT NULL,
    PRIMARY KEY (tenant, cell, subject)
);
CREATE TABLE IF NOT EXISTS organization_membership_events (
    tenant TEXT NOT NULL, cell TEXT NOT NULL, subject TEXT NOT NULL, revision INTEGER NOT NULL,
    event_json TEXT NOT NULL, recorded_at TEXT NOT NULL,
    PRIMARY KEY (tenant, cell, subject, revision)
);
CREATE TABLE IF NOT EXISTS organization_expired_snapshots (
    tenant TEXT NOT NULL, cell TEXT NOT NULL, subject TEXT NOT NULL, revision INTEGER NOT NULL,
    payload_sha256 TEXT NOT NULL, observed_at TEXT NOT NULL,
    PRIMARY KEY (tenant,cell,subject,revision,payload_sha256)
);
CREATE TABLE IF NOT EXISTS organization_operator_events (
    event_id INTEGER PRIMARY KEY, tenant TEXT NOT NULL, cell TEXT NOT NULL,
    kind TEXT NOT NULL, record_json TEXT NOT NULL, recorded_at TEXT NOT NULL
);
"""


class OrganizationAuthorityDenied(ValueError):  # noqa: N818
    """Refuse organization admission with a stable diagnostic reason."""


class OrganizationAuthorityUnavailable(RuntimeError):  # noqa: N818
    """Report that the authoritative local owner cannot be read."""


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)


class OrganizationPrincipal(_Strict):
    """Bind the exact external OIDC identity to an organization cell."""

    issuer: _Id
    audience: _Id
    subject: _Id
    tenant_id: _Id
    cell_id: _Id

    @property
    def effective_subject(self) -> str:
        """Return the stable issuer-qualified actor used by existing runtime owners."""
        raw = to_canonical_bytes([self.issuer, self.audience, self.subject])
        return f"org-user:{hashlib.sha256(raw).hexdigest()}"

    @classmethod
    def from_claims(cls, claims: UserIdentityClaims) -> OrganizationPrincipal:
        """Bind an already verified external JWT identity before role projection."""
        return cls(
            issuer=claims.iss,
            audience=claims.aud,
            subject=claims.sub,
            tenant_id=claims.tenant_id,
            cell_id=claims.cell_id,
        )


class OrganizationOwnership(_Strict):
    """Project the current human owner and the monotonic transfer revision."""

    tenant_id: _Id
    cell_id: _Id
    owner: OrganizationPrincipal
    standby_successor: OrganizationPrincipal | None = None
    revision: int = Field(ge=1)
    recorded_at: datetime


class MembershipGroupBinding(_Strict):
    """Assign one runtime role using the identity provider's stable group ID."""

    group_id: _Id
    role: PolicyOSRole


class OrganizationMembershipSource(_Strict):
    """Pin source scope, signing key, stable groups, and optional freshness bound."""

    tenant_id: _Id
    cell_id: _Id
    issuer: _Id
    audience: _Id
    verification_key: _Key
    group_bindings: tuple[MembershipGroupBinding, ...]
    max_event_age_seconds: int | None = Field(default=None, ge=1, le=86_399_999_999_999)


class OrganizationMembershipEvent(_Strict):
    """Represent a full source-revision snapshot so old events cannot resurrect access."""

    schema_version: Literal["polisyos.organization.membership.v1"] = (
        "polisyos.organization.membership.v1"
    )
    principal: OrganizationPrincipal
    revision: int = Field(ge=1, le=2**63 - 1)
    state: Literal["active", "inactive", "removed"]
    group_ids: frozenset[_Id]
    event_at: datetime = Field()

    def signature_payload(self) -> bytes:
        """Return deterministic identity, revision and stable groups for signature."""
        value = self.model_dump(mode="json")
        value["group_ids"] = sorted(self.group_ids)
        return _SIGN_MEMBERSHIP + to_canonical_bytes(value)


class SignedOrganizationMembership(_Strict):
    """Bind a source group snapshot to its configured external signing key."""

    event: OrganizationMembershipEvent
    signature: _Signature


class OrganizationMembership(_Strict):
    """Persist effective roles separately from feed and emergency state."""

    principal: OrganizationPrincipal
    revision: int = Field(ge=1)
    source_revision: int = Field(default=0, ge=0)
    state: Literal["active", "inactive", "removed"]
    emergency_disabled: bool = False
    roles: frozenset[PolicyOSRole]
    recorded_at: datetime


class _ExpiredSnapshot(OrganizationAuthorityDenied):
    """Record expiry of a verified head even if the protected action rolls back."""

    def __init__(self, event: OrganizationMembershipEvent, observed_at: datetime) -> None:
        super().__init__("organization_membership_snapshot_stale")
        who = event.principal
        self.observation = (
            who.tenant_id,
            who.cell_id,
            who.effective_subject,
            event.revision,
            hashlib.sha256(event.signature_payload()).hexdigest(),
            observed_at.isoformat(),
        )


class _WriterLifetime:
    """Keep a local writer held until nested owner operations have returned."""

    def __init__(self) -> None:
        self._condition = Condition()
        self._open = True
        self._borrowers = 0

    @contextmanager
    def borrow(self) -> Iterator[None]:
        with self._condition:
            if not self._open:
                raise OrganizationAuthorityDenied("organization_transaction_closed")
            self._borrowers += 1
        try:
            yield
        finally:
            with self._condition:
                self._borrowers -= 1
                self._condition.notify_all()

    def close(self) -> None:
        with self._condition:
            self._open = False
            self._condition.wait_for(lambda: self._borrowers == 0)


class OrganizationAuthorityLedger:
    """Own one local directory and serialize membership checks with revocation."""

    def __init__(
        self,
        path: Path,
        *,
        membership_sources: tuple[OrganizationMembershipSource, ...] = (),
        mandate_trust: tuple[OrganizationMandateTrust, ...] = (),
        _install_profiles: Callable[[OrganizationAuthorityLedger], None] | None = None,
    ) -> None:
        self._path = path.resolve()
        self._writer: ContextVar[_WriterLifetime | None] = ContextVar(
            "organization_writer", default=None
        )
        self._sources = {
            (source.tenant_id, source.cell_id, source.issuer, source.audience): source
            for source in membership_sources
        }
        if len(self._sources) != len(membership_sources):
            raise ValueError("duplicate organization membership source")
        for source in membership_sources:
            groups = {binding.group_id for binding in source.group_bindings}
            if len(groups) != len(source.group_bindings):
                raise ValueError("organization membership group IDs must be unique")
        from polisyos.runtime.http.services.organization_appointments import (
            OrganizationAppointmentBook,
        )

        # The constructing ledger has not yet been published to the runtime. Its
        # services must observe each other's provisional writes on this connection.
        self._opening_connection: sqlite3.Connection | None = None
        try:
            with closing(sqlite3.connect(self._path, timeout=5)) as connection, connection:
                connection.executescript(_SCHEMA)
                OrganizationAppointmentBook.prepare_schema(connection)
                connection.execute("BEGIN IMMEDIATE")
                self._opening_connection = connection
                connection.execute(
                    "INSERT OR IGNORE INTO organization_managed_scopes "
                    "SELECT tenant,cell FROM organization_owners"
                )
                connection.executemany(
                    "INSERT OR IGNORE INTO organization_managed_scopes VALUES(?,?)",
                    [(tenant_id, cell_id) for tenant_id, cell_id, *_ in self._sources],
                )
                self.appointments = OrganizationAppointmentBook(self, mandate_trust)
                if _install_profiles is not None:
                    _install_profiles(self)
        except sqlite3.Error as exc:
            raise OrganizationAuthorityUnavailable("organization_directory_unavailable") from exc
        finally:
            self._opening_connection = None

    @contextmanager
    def connection(self, *, locked: bool = False) -> Iterator[sqlite3.Connection]:
        """Open a current owner transaction and optionally exclude concurrent writers."""
        if self._opening_connection is not None:
            yield self._opening_connection
            return
        try:
            with closing(
                sqlite3.connect(
                    f"{self._path.as_uri()}?mode=rw",
                    uri=True,
                    timeout=5,
                    check_same_thread=not locked,
                )
            ) as connection:
                try:
                    with connection:
                        if locked:
                            connection.execute("BEGIN IMMEDIATE")
                        if not locked or not action_commit_bound():
                            # A socket can enter and release a read fence in
                            # different task contexts. It has no action commits.
                            yield connection
                        else:
                            lifetime = _WriterLifetime()
                            token = self._writer.set(lifetime)
                            try:
                                yield connection
                                if connection.total_changes:
                                    # The owner already holds the membership writer lock
                                    # through commit. A refusal here rolls back its rows.
                                    with hold_action_commit():
                                        pass
                            finally:
                                self._writer.reset(token)
                                lifetime.close()
                except _ExpiredSnapshot as exc:
                    # The failed operation has rolled back. Commit only the expiry,
                    # so clock corrections cannot reactivate this same signed head.
                    with connection:
                        connection.execute(
                            "INSERT OR IGNORE INTO organization_expired_snapshots "
                            "(tenant,cell,subject,revision,payload_sha256,observed_at) "
                            "VALUES(?,?,?,?,?,?)",
                            exc.observation,
                        )
                    raise
        except sqlite3.Error as exc:
            raise OrganizationAuthorityUnavailable("organization_directory_unavailable") from exc

    @staticmethod
    def _ownership(
        connection: sqlite3.Connection, tenant_id: str, cell_id: str
    ) -> OrganizationOwnership | None:
        row = connection.execute(
            "SELECT owner_json FROM organization_owners WHERE tenant=? AND cell=?",
            (tenant_id, cell_id),
        ).fetchone()
        if row is None:
            return None
        ownership = OrganizationOwnership.model_validate_json(row[0])
        expected_scope = (tenant_id, cell_id)
        owner_scope = (ownership.owner.tenant_id, ownership.owner.cell_id)
        standby_scope = (
            None
            if ownership.standby_successor is None
            else (ownership.standby_successor.tenant_id, ownership.standby_successor.cell_id)
        )
        if (
            (ownership.tenant_id, ownership.cell_id) != expected_scope
            or owner_scope != expected_scope
            or (standby_scope is not None and standby_scope != expected_scope)
        ):
            raise OrganizationAuthorityDenied("organization_ownership_scope_mismatch")
        owner_membership = OrganizationAuthorityLedger._membership(
            connection, tenant_id, cell_id, ownership.owner.effective_subject
        )
        if owner_membership is None or owner_membership.principal != ownership.owner:
            raise OrganizationAuthorityDenied("organization_ownership_scope_mismatch")
        if ownership.standby_successor is not None:
            standby_membership = OrganizationAuthorityLedger._membership(
                connection,
                tenant_id,
                cell_id,
                ownership.standby_successor.effective_subject,
            )
            if (
                standby_membership is None
                or standby_membership.principal != ownership.standby_successor
            ):
                raise OrganizationAuthorityDenied("organization_ownership_scope_mismatch")
        return ownership

    @staticmethod
    def _membership(
        connection: sqlite3.Connection, tenant_id: str, cell_id: str, subject: str
    ) -> OrganizationMembership | None:
        row = connection.execute(
            "SELECT member_json FROM organization_members WHERE tenant=? AND cell=? AND subject=?",
            (tenant_id, cell_id, subject),
        ).fetchone()
        head_revision = OrganizationAuthorityLedger._membership_event_head_revision_for_scope(
            connection, tenant_id, cell_id, subject
        )
        if row is None:
            if head_revision:
                raise OrganizationAuthorityDenied("organization_membership_provenance_changed")
            return None
        membership = OrganizationMembership.model_validate_json(row[0])
        principal = membership.principal
        if (principal.tenant_id, principal.cell_id, principal.effective_subject) != (
            tenant_id,
            cell_id,
            subject,
        ):
            raise OrganizationAuthorityDenied("organization_membership_wrong_subject")
        if membership.source_revision != head_revision:
            raise OrganizationAuthorityDenied("organization_membership_provenance_changed")
        return membership

    @staticmethod
    def _write_membership(
        connection: sqlite3.Connection, membership: OrganizationMembership
    ) -> None:
        who = membership.principal
        connection.execute(
            "INSERT INTO organization_members VALUES (?, ?, ?, ?) "
            "ON CONFLICT(tenant,cell,subject) DO UPDATE SET member_json=excluded.member_json",
            (who.tenant_id, who.cell_id, who.effective_subject, membership.model_dump_json()),
        )

    @staticmethod
    def _record_operator(
        connection: sqlite3.Connection, who: OrganizationPrincipal, kind: str, record: _Strict
    ) -> None:
        connection.execute(
            "INSERT INTO organization_operator_events "
            "(tenant,cell,kind,record_json,recorded_at) VALUES(?,?,?,?,?)",
            (
                who.tenant_id,
                who.cell_id,
                kind,
                record.model_dump_json(),
                datetime.now(UTC).isoformat(),
            ),
        )

    def get_ownership(self, tenant_id: str, cell_id: str) -> OrganizationOwnership | None:
        """Read the persisted owner after restart."""
        with self.connection() as connection:
            return self._ownership(connection, tenant_id, cell_id)

    def applies_to(self, tenant_id: str, cell_id: str | None) -> bool:
        """Identify an enrolled organization cell or independently pinned feed scope."""
        with self.connection() as connection:
            return (
                connection.execute(
                    "SELECT 1 FROM organization_managed_scopes "
                    "WHERE tenant=? AND (cell=? OR ? IS NULL) LIMIT 1",
                    (tenant_id, cell_id, cell_id),
                ).fetchone()
                is not None
            )

    def membership_source_policy_for(
        self, principal: OrganizationPrincipal
    ) -> OrganizationMembershipSource | None:
        """Return configuration for the principal's exact tenant/cell and issuer scope."""
        return self._sources.get(
            (principal.tenant_id, principal.cell_id, principal.issuer, principal.audience)
        )

    def _require_active(
        self, connection: sqlite3.Connection, tenant_id: str, cell_id: str, subject: str
    ) -> OrganizationMembership:
        member = self._membership(connection, tenant_id, cell_id, subject)
        if member is None or member.state != "active" or member.emergency_disabled:
            raise OrganizationAuthorityDenied("organization_membership_inactive")
        if (
            member.source_revision == 0
            and self.membership_source_policy_for(member.principal) is not None
        ):
            raise OrganizationAuthorityDenied("organization_membership_source_snapshot_required")
        if member.source_revision:
            member = self._revalidate_membership_head(connection, member)
        return member

    @staticmethod
    def _membership_event_head_revision_for_scope(
        connection: sqlite3.Connection, tenant_id: str, cell_id: str, subject: str
    ) -> int:
        row = connection.execute(
            "SELECT MAX(revision) FROM organization_membership_events "
            "WHERE tenant=? AND cell=? AND subject=?",
            (tenant_id, cell_id, subject),
        ).fetchone()
        return 0 if row is None or row[0] is None else int(row[0])

    @staticmethod
    def _signed_membership_event_for_revision(
        connection: sqlite3.Connection, principal: OrganizationPrincipal, revision: int
    ) -> SignedOrganizationMembership:
        row = connection.execute(
            "SELECT event_json FROM organization_membership_events "
            "WHERE tenant=? AND cell=? AND subject=? AND revision=?",
            (principal.tenant_id, principal.cell_id, principal.effective_subject, revision),
        ).fetchone()
        if row is None:
            raise OrganizationAuthorityDenied("organization_membership_provenance_missing")
        try:
            value = json.loads(row[0])
            payload = bytes.fromhex(value["event"])
            if not payload.startswith(_SIGN_MEMBERSHIP):
                raise ValueError("wrong domain")
            event = OrganizationMembershipEvent.model_validate_json(
                payload[len(_SIGN_MEMBERSHIP) :]
            )
            signed = SignedOrganizationMembership(event=event, signature=value["signature"])
        except (KeyError, TypeError, ValueError) as exc:
            raise OrganizationAuthorityDenied("organization_membership_provenance_invalid") from exc
        if event.principal != principal or event.revision != revision:
            raise OrganizationAuthorityDenied("organization_membership_provenance_changed")
        return signed

    def _revalidate_membership_head(
        self, connection: sqlite3.Connection, member: OrganizationMembership
    ) -> OrganizationMembership:
        who = member.principal
        signed = self._signed_membership_event_for_revision(connection, who, member.source_revision)
        roles = self._verified_source_roles(connection, signed)
        event = signed.event
        expected_state = event.state if roles or event.state != "active" else "inactive"
        if member.state != expected_state or member.roles != roles:
            raise OrganizationAuthorityDenied("organization_membership_projection_changed")
        return member

    @contextmanager
    def hold_membership_projection(
        self, member: OrganizationMembership
    ) -> Iterator[frozenset[str]]:
        """Read the authenticated snapshot and its orders under one directory revision."""
        who = member.principal
        with self.connection(locked=True) as connection:
            current = self._require_active(
                connection, who.tenant_id, who.cell_id, who.effective_subject
            )
            if current != member:
                raise OrganizationAuthorityDenied("organization_membership_changed")
            # _require_active revalidates the signature, freshness and role mapping.
            if not current.source_revision:
                yield frozenset()
                return
            snapshot = self._signed_membership_event_for_revision(
                connection, who, current.source_revision
            )
            yield snapshot.event.group_ids

    def require_active_subject(
        self, tenant_id: str, cell_id: str, subject: str
    ) -> OrganizationMembership:
        """Read current membership for the exact runtime actor and cell."""
        with self.connection() as connection:
            return self._require_active(connection, tenant_id, cell_id, subject)

    @contextmanager
    def share_delivery_reads(self, fence: ExitStack) -> Iterator[None]:
        """Allow several membership checks to share one response's revision lock.

        Admission runs synchronously. Only the database lock and its borrowers
        survive until the response finishes, potentially in a different task.
        """
        if self._writer.get() is not None:
            yield
            return
        fence.enter_context(self.connection(locked=True))
        if self._writer.get() is not None:
            yield
            return
        lifetime = _WriterLifetime()
        fence.callback(lifetime.close)
        token = self._writer.set(lifetime)
        try:
            yield
        finally:
            self._writer.reset(token)

    @contextmanager
    def hold_active_subject(
        self, tenant_id: str, cell_id: str, subject: str
    ) -> Iterator[OrganizationMembership]:
        """Fence one release against a concurrent local membership revision."""
        writer = self._writer.get()
        if writer is not None:
            # The guarded artifact store may move a write to a local worker.
            # Read committed state on a separate connection while its caller
            # keeps the organization transaction open, without sharing cursors.
            with writer.borrow():
                yield self.require_active_subject(tenant_id, cell_id, subject)
            return
        with self.connection(locked=True) as connection:
            yield self._require_active(connection, tenant_id, cell_id, subject)

    def create_organization(
        self, owner: OrganizationPrincipal, *, successor: OrganizationPrincipal | None = None
    ) -> OrganizationOwnership:
        """Persist the bootstrap actor already admitted by the onboarding owner."""
        if successor is not None and (
            (successor.tenant_id, successor.cell_id) != (owner.tenant_id, owner.cell_id)
            or successor == owner
        ):
            raise OrganizationAuthorityDenied("organization_successor_scope_mismatch")
        now = datetime.now(UTC)
        record = OrganizationOwnership(
            tenant_id=owner.tenant_id,
            cell_id=owner.cell_id,
            owner=owner,
            standby_successor=successor,
            revision=1,
            recorded_at=now,
        )
        with self.connection(locked=True) as connection:
            if self._ownership(connection, owner.tenant_id, owner.cell_id) is not None:
                raise OrganizationAuthorityDenied("organization_already_enrolled")
            connection.execute(
                "INSERT INTO organization_owners VALUES (?, ?, ?)",
                (owner.tenant_id, owner.cell_id, record.model_dump_json()),
            )
            connection.execute(
                "INSERT OR IGNORE INTO organization_managed_scopes VALUES(?,?)",
                (owner.tenant_id, owner.cell_id),
            )
            self._write_owner_member(connection, owner, now)
            if (
                successor is not None
                and self._membership(
                    connection, successor.tenant_id, successor.cell_id, successor.effective_subject
                )
                is None
            ):
                self._write_membership(
                    connection,
                    OrganizationMembership(
                        principal=successor,
                        revision=1,
                        state="active",
                        roles=frozenset({PolicyOSRole.VIEWER}),
                        recorded_at=now,
                    ),
                )
            self._record_operator(connection, owner, "organization_created", record)
        return record

    def _write_owner_member(
        self, connection: sqlite3.Connection, principal: OrganizationPrincipal, now: datetime
    ) -> None:
        scope = (principal.tenant_id, principal.cell_id, principal.effective_subject)
        previous = self._membership(connection, *scope)
        if previous is not None:
            previous = self._require_active(connection, *scope)
        # A handoff changes responsibility. The source still owns its role projection.
        source_backed = previous is not None and previous.source_revision > 0
        self._write_membership(
            connection,
            OrganizationMembership(
                principal=principal,
                revision=1 if previous is None else previous.revision + 1,
                source_revision=0 if previous is None else previous.source_revision,
                state="active",
                roles=previous.roles
                if previous is not None and source_backed
                else frozenset({PolicyOSRole.ADMIN}),
                recorded_at=now,
            ),
        )

    def transfer_owner(
        self,
        current: OrganizationPrincipal,
        successor: OrganizationPrincipal,
        expected_revision: int,
        *,
        accepted_by: OrganizationPrincipal | None = None,
    ) -> OrganizationOwnership:
        """Atomically replace the current owner and immediately disable the old actor."""
        tenant_id, cell_id = current.tenant_id, current.cell_id
        if (successor.tenant_id, successor.cell_id) != (tenant_id, cell_id) or successor == current:
            raise OrganizationAuthorityDenied("organization_successor_scope_mismatch")
        now = datetime.now(UTC)
        with self.connection(locked=True) as connection:
            if accepted_by is None:
                ownership = self._require_owner(connection, current)
            else:
                ownership = self._ownership(connection, tenant_id, cell_id)
                if (
                    ownership is None
                    or ownership.owner != current
                    or ownership.standby_successor != accepted_by
                    or accepted_by != successor
                ):
                    raise OrganizationAuthorityDenied("organization_successor_not_appointed")
                self._require_active(connection, tenant_id, cell_id, accepted_by.effective_subject)
            if ownership.revision != expected_revision:
                raise OrganizationAuthorityDenied("organization_owner_revision_not_current")
            previous = self._membership(connection, tenant_id, cell_id, current.effective_subject)
            if previous is None:
                raise OrganizationAuthorityDenied("organization_owner_membership_missing")
            if not previous.emergency_disabled:
                self._disable(connection, previous, now)
            self._write_owner_member(connection, successor, now)
            record = ownership.model_copy(
                update={
                    "owner": successor,
                    "standby_successor": None,
                    "revision": ownership.revision + 1,
                    "recorded_at": now,
                }
            )
            connection.execute(
                "UPDATE organization_owners SET owner_json=? WHERE tenant=? AND cell=?",
                (record.model_dump_json(), tenant_id, cell_id),
            )
            self._record_operator(connection, successor, "organization_owner_transferred", record)
        return record

    def _require_owner(
        self, connection: sqlite3.Connection, operator: OrganizationPrincipal
    ) -> OrganizationOwnership:
        result = self._ownership(connection, operator.tenant_id, operator.cell_id)
        if result is None or result.owner != operator:
            raise OrganizationAuthorityDenied("organization_operator_is_not_current_owner")
        self._require_active(
            connection, operator.tenant_id, operator.cell_id, operator.effective_subject
        )
        return result

    @classmethod
    def _disable(
        cls, connection: sqlite3.Connection, person: OrganizationMembership, now: datetime
    ) -> OrganizationMembership:
        changed = person.model_copy(
            update={"revision": person.revision + 1, "emergency_disabled": True, "recorded_at": now}
        )
        cls._write_membership(connection, changed)
        return changed

    def revoke_member(
        self, operator: OrganizationPrincipal, target: OrganizationPrincipal, expected_revision: int
    ) -> OrganizationMembership:
        """Disable a member immediately without clearing the desired source revision."""
        if (operator.tenant_id, operator.cell_id) != (
            target.tenant_id,
            target.cell_id,
        ) or operator == target:
            raise OrganizationAuthorityDenied("organization_target_scope_mismatch")
        with self.connection(locked=True) as connection:
            self._require_owner(connection, operator)
            person = self._membership(
                connection, target.tenant_id, target.cell_id, target.effective_subject
            )
            if person is None or person.revision != expected_revision:
                raise OrganizationAuthorityDenied("organization_membership_revision_not_current")
            changed = self._disable(connection, person, datetime.now(UTC))
            self._record_operator(
                connection, operator, "organization_member_emergency_disabled", changed
            )
            return changed

    def _verified_membership_source(
        self, signed: SignedOrganizationMembership, *, at: datetime
    ) -> tuple[OrganizationMembershipSource, datetime]:
        event = signed.event
        who = event.principal
        source = self._sources.get((who.tenant_id, who.cell_id, who.issuer, who.audience))
        if source is None:
            raise OrganizationAuthorityDenied("organization_membership_source_untrusted")
        try:
            Ed25519PublicKey.from_public_bytes(bytes.fromhex(source.verification_key)).verify(
                bytes.fromhex(signed.signature), event.signature_payload()
            )
        except InvalidSignature as exc:
            raise OrganizationAuthorityDenied("organization_membership_signature_invalid") from exc
        if event.event_at.utcoffset() is None:
            raise OrganizationAuthorityDenied("organization_membership_event_time_invalid")
        event_at = event.event_at.astimezone(UTC)
        if event_at > at:
            raise OrganizationAuthorityDenied("organization_membership_event_time_in_future")
        return source, event_at

    @staticmethod
    def _require_membership_freshness(
        connection: sqlite3.Connection,
        source: OrganizationMembershipSource,
        event: OrganizationMembershipEvent,
        event_at: datetime,
        *,
        at: datetime,
    ) -> None:
        max_age_seconds = source.max_event_age_seconds
        if max_age_seconds is not None and at - event_at > timedelta(seconds=max_age_seconds):
            raise _ExpiredSnapshot(event, at)
        who = event.principal
        observed = connection.execute(
            "SELECT 1 FROM organization_expired_snapshots "
            "WHERE tenant=? AND cell=? AND subject=? AND revision=? AND payload_sha256=?",
            (
                who.tenant_id,
                who.cell_id,
                who.effective_subject,
                event.revision,
                hashlib.sha256(event.signature_payload()).hexdigest(),
            ),
        ).fetchone()
        if observed is not None:
            raise OrganizationAuthorityDenied("organization_membership_snapshot_stale")

    @staticmethod
    def _roles_from_membership_event(
        source: OrganizationMembershipSource, event: OrganizationMembershipEvent
    ) -> frozenset[PolicyOSRole]:
        if event.state != "active":
            return frozenset()
        return frozenset(
            binding.role for binding in source.group_bindings if binding.group_id in event.group_ids
        )

    def _verified_source_roles(
        self, connection: sqlite3.Connection, signed: SignedOrganizationMembership
    ) -> frozenset[PolicyOSRole]:
        checked_at = _membership_now()
        source, event_at = self._verified_membership_source(signed, at=checked_at)
        self._require_membership_freshness(
            connection, source, signed.event, event_at, at=checked_at
        )
        return self._roles_from_membership_event(source, signed.event)

    def apply_membership(self, signed: SignedOrganizationMembership) -> OrganizationMembership:
        """Verify one complete signed revision and only advance its scoped ledger head."""
        event = signed.event
        who = event.principal
        now = _membership_now()
        source, event_at = self._verified_membership_source(signed, at=now)
        serialized = to_canonical_bytes(
            {"event": event.signature_payload().hex(), "signature": signed.signature}
        ).decode("utf-8")
        key = (who.tenant_id, who.cell_id, who.effective_subject, event.revision)
        with self.connection(locked=True) as connection:
            prior = connection.execute(
                "SELECT event_json FROM organization_membership_events "
                "WHERE tenant=? AND cell=? AND subject=? AND revision=?",
                key,
            ).fetchone()
            if prior is not None and prior[0] != serialized:
                raise OrganizationAuthorityDenied("organization_membership_revision_conflict")
            previous = self._membership(
                connection, who.tenant_id, who.cell_id, who.effective_subject
            )
            current_revision = 0 if previous is None else previous.source_revision
            if previous is not None and event.revision <= current_revision:
                return self._revalidate_membership_head(connection, previous)
            if current_revision:
                previous_signed = self._signed_membership_event_for_revision(
                    connection, who, current_revision
                )
                _, previous_event_at = self._verified_membership_source(previous_signed, at=now)
                if event_at < previous_event_at:
                    raise OrganizationAuthorityDenied(
                        "organization_membership_event_time_regressed"
                    )
            if event.revision != current_revision + 1:
                raise OrganizationAuthorityDenied("organization_membership_revision_gap")
            self._require_membership_freshness(connection, source, event, event_at, at=now)
            roles = self._roles_from_membership_event(source, event)
            record = OrganizationMembership(
                principal=who,
                revision=1 if previous is None else previous.revision + 1,
                source_revision=event.revision,
                state=event.state
                if roles
                else "inactive"
                if event.state == "active"
                else event.state,
                emergency_disabled=False if previous is None else previous.emergency_disabled,
                roles=roles,
                recorded_at=now,
            )
            if prior is None:
                connection.execute(
                    "INSERT INTO organization_membership_events VALUES (?, ?, ?, ?, ?, ?)",
                    (*key, serialized, now.isoformat()),
                )
            self._write_membership(connection, record)
            return record
