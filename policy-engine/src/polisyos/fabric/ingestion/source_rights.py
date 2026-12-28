"""Current holder-issued authorization for bounded Fabric source effects."""

from __future__ import annotations

import json
import re
import sqlite3
import threading
from contextlib import closing, contextmanager
from datetime import UTC, date, datetime
from hashlib import sha256
from typing import TYPE_CHECKING, Annotated, Literal
from urllib.parse import urlsplit

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, field_validator, model_validator

from polisyos.core.artifacts import ArtifactRef
from polisyos.core.canon import to_canonical_bytes
from polisyos.core.security import assert_not_owner_delivery_reentry
from polisyos.fabric.security.access_control import (
    AccessAuditEvent,
    DataClassification,
    JsonlAccessAuditLog,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator, Mapping
    from pathlib import Path

    from polisyos.core.security import AccessScope

_Token = Annotated[str, Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9_.:@-]{0,127}$")]
_Digest = Annotated[str, Field(pattern=r"^sha256:[0-9a-f]{64}$")]
_Signature = Annotated[str, Field(pattern=r"^[0-9a-f]{128}$")]
_PolicyRevision = Annotated[int, Field(gt=0)]
SourceEffect = Literal["discover", "read", "store", "model", "derive", "release", "compute"]


class _SourceContract(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)


class SourceDateWindow(_SourceContract):
    """The exact inclusive period approved for a selected source use."""

    start: date
    end: date

    @field_validator("start", "end", mode="before")
    @classmethod
    def _parse_http_date(cls, value: object) -> object:
        if isinstance(value, str) and re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", value):
            return date.fromisoformat(value)
        return value

    @model_validator(mode="after")
    def _ordered(self) -> SourceDateWindow:
        if self.start > self.end:
            raise ValueError("source_date_window_invalid")
        return self


class SourceHolder(_SourceContract):
    """The source institution and deployment cell responsible for the data."""

    issuer_id: _Token
    tenant_id: _Token
    cell_id: _Token


class SourceRecipient(_SourceContract):
    """The authenticated analysis consumer, scoped to tenant and cell."""

    tenant_id: _Token
    cell_id: _Token
    subject: _Token

    def matches(self, scope: AccessScope) -> bool:
        """Bind this recipient to the effective authenticated user scope."""
        return scope.principal_type == "user" and (
            scope.tenant_id,
            scope.cell_id,
            scope.user_sub,
        ) == (self.tenant_id, self.cell_id, self.subject)


class SourceModelRecipient(_SourceContract):
    """One exact external model endpoint approved to receive derived source input."""

    provider: str = Field(min_length=1, max_length=128)
    model: str = Field(min_length=1, max_length=256)
    url: str = Field(min_length=1, max_length=2048)

    @field_validator("provider", "model")
    @classmethod
    def _opaque_route_identity(cls, value: str) -> str:
        if value != value.strip() or any(
            character.isspace() or not character.isprintable() for character in value
        ):
            raise ValueError("source_model_recipient_identity_invalid")
        return value

    @field_validator("url")
    @classmethod
    def _physical_endpoint(cls, value: str) -> str:
        if value != value.strip() or any(
            character.isspace() or not character.isprintable() for character in value
        ):
            raise ValueError("source_model_recipient_url_invalid")
        try:
            parsed = urlsplit(value)
            port = parsed.port
        except ValueError as exc:
            raise ValueError("source_model_recipient_url_invalid") from exc
        if (
            parsed.scheme not in {"http", "https"}
            or not parsed.hostname
            or parsed.username is not None
            or parsed.password is not None
            or "#" in value
            or (port is not None and not 1 <= port <= 65535)
        ):
            raise ValueError("source_model_recipient_url_invalid")
        return value


class SourceUseRequest(_SourceContract):
    """Resolve one exact source version and intended use under a named grant."""

    grant_id: _Token
    source_id: _Token
    source_sha256: _Digest
    purpose: _Token
    audience: _Token
    window: SourceDateWindow


class SourceUseGrant(SourceUseRequest):
    """Holder-signed admission for specified effects and an exact selected window."""

    schema_version: Literal["fabric.source-use-grant.v1"] = "fabric.source-use-grant.v1"
    holder: SourceHolder
    recipient: SourceRecipient
    effects: tuple[SourceEffect, ...] = Field(min_length=1)
    # Keep the empty extension out of v1 signatures and existing event digests.
    model_recipients: tuple[SourceModelRecipient, ...] = Field(
        default=(), exclude_if=lambda value: not value
    )
    rights_revision: _PolicyRevision
    legal_profile: _Token
    storage_profile: _Token
    issued_at: AwareDatetime
    effective_at: AwareDatetime
    expires_at: AwareDatetime

    @model_validator(mode="after")
    def _sequence(self) -> SourceUseGrant:
        if len(self.effects) != len(set(self.effects)):
            raise ValueError("source_grant_effects_repeat")
        if len(self.model_recipients) != len(set(self.model_recipients)):
            raise ValueError("source_grant_model_recipients_repeat")
        if self.model_recipients and "model" not in self.effects:
            raise ValueError("source_grant_model_effect_required")
        if not self.issued_at <= self.effective_at < self.expires_at:
            raise ValueError("source_grant_times_invalid")
        return self

    def signature_payload(self) -> bytes:
        """Return domain-separated canonical bytes for the issuing authority."""
        return b"polisyos.fabric.source-use-grant.v1\0" + to_canonical_bytes(
            self.model_dump(mode="json")
        )


class SignedSourceUseGrant(_SourceContract):
    """An immutable grant plus the source holder's detached Ed25519 signature."""

    grant: SourceUseGrant
    signature: _Signature


class SourceUseRevocation(_SourceContract):
    """Revoke one precise grant and receipt as a new facts revision."""

    schema_version: Literal["fabric.source-use-revocation.v1"] = "fabric.source-use-revocation.v1"
    grant_id: _Token
    grant_event_sha256: _Digest
    holder: SourceHolder
    rights_revision: _PolicyRevision
    reason: _Token
    issued_at: AwareDatetime

    def signature_payload(self) -> bytes:
        """Return domain-separated canonical bytes for source revocation."""
        return b"polisyos.fabric.source-use-revocation.v1\0" + to_canonical_bytes(
            self.model_dump(mode="json")
        )


class SignedSourceUseRevocation(_SourceContract):
    """Typed source revocation verified with the original configured holder key."""

    revocation: SourceUseRevocation
    signature: _Signature


class SourceBinding(_SourceContract):
    """Exact emitted artifact profile and its source rights dependency."""

    grant_id: _Token
    source_id: _Token
    source_sha256: _Digest
    grant_event_sha256: _Digest
    artifact_ref: ArtifactRef


class SourceRightsHead(_SourceContract):
    """Latest authoritative lifecycle receipt for a selected grant."""

    grant: SourceUseGrant
    grant_event_sha256: _Digest
    current_event_sha256: _Digest
    rights_revision: _PolicyRevision
    status: Literal["current", "not_yet_effective", "expired", "revoked"]

    def job_binding(self) -> dict[str, object]:
        """Project the signed grant terms that must survive job replay."""
        if self.status != "current" or self.rights_revision != self.grant.rights_revision:
            raise SourceAccessRefusal("source_grant_not_current")
        terms = self.grant.model_dump(
            mode="json",
            include={
                "grant_id",
                "rights_revision",
                "source_id",
                "source_sha256",
                "holder",
                "purpose",
                "audience",
                "expires_at",
                "recipient",
            },
        )
        terms["grant_event_sha256"] = self.grant_event_sha256
        terms["model_recipients"] = [
            route.model_dump(mode="json")
            for route in sorted(
                self.grant.model_recipients, key=lambda item: (item.provider, item.model, item.url)
            )
        ]
        return terms


class SourceAccessRefusalError(ValueError):
    """Source access failed. A public catalog remains a separate supported path."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason
        self.open_route = "public_catalog"


SourceAccessRefusal = SourceAccessRefusalError


def _event_digest(event: _SourceContract) -> str:
    return "sha256:" + sha256(to_canonical_bytes(event.model_dump(mode="json"))).hexdigest()


def _selected_identity(ref: ArtifactRef) -> str:
    if ref.manifest_profile_sha256 is None:
        raise SourceAccessRefusal("source_cas_profile_required")
    return to_canonical_bytes(ref.model_dump(mode="json")).decode("utf-8")


class SourceRightsJournal:
    """Verify holder signatures and serialize revocation with affected effects."""

    def __init__(self, path: Path, *, holder_keys: Mapping[SourceHolder, bytes]) -> None:
        self._path = path.resolve()
        self._installation_lock = threading.Lock()
        self._keys = {
            holder: Ed25519PublicKey.from_public_bytes(key) for holder, key in holder_keys.items()
        }
        self._audit = JsonlAccessAuditLog(self._path.with_suffix(".access.jsonl"))
        with self._write() as db:
            db.execute(
                "CREATE TABLE IF NOT EXISTS source_rights ("
                "grant_id TEXT NOT NULL, event_kind TEXT NOT NULL, signed BLOB NOT NULL, "
                "PRIMARY KEY(grant_id,event_kind))"
            )
            db.execute(
                "CREATE TABLE IF NOT EXISTS source_bindings ("
                "identity TEXT PRIMARY KEY, binding BLOB NOT NULL)"
            )
            db.execute(
                "CREATE TABLE IF NOT EXISTS source_organization_limits ("
                "singleton INTEGER PRIMARY KEY CHECK(singleton = 1), limits BLOB NOT NULL)"
            )

    @property
    def store_identity(self) -> str:
        """Return the canonical absolute path shared by wrappers over this SQLite journal."""
        return str(self._path)

    @staticmethod
    def model_recipient(*, provider: str, model: str, url: str) -> SourceModelRecipient:
        """Validate the actual route observed at dispatch without importing model clients."""
        return SourceModelRecipient(provider=provider, model=model, url=url)

    @staticmethod
    def _canonical_source_limits(
        limits: Mapping[tuple[str, str], frozenset[str]],
    ) -> bytes:
        rows = []
        for scope, source_ids in limits.items():
            if (
                not isinstance(scope, tuple)
                or len(scope) != 2
                or any(type(value) is not str or not value for value in scope)
            ):
                raise ValueError("source_organization_profile_scope_invalid")
            selected_ids = frozenset(source_ids)
            if any(type(source_id) is not str or not source_id for source_id in selected_ids):
                raise ValueError("source_organization_profile_source_invalid")
            rows.append(
                {
                    "tenant_id": scope[0],
                    "cell_id": scope[1],
                    "permitted_source_ids": sorted(selected_ids),
                }
            )
        rows.sort(key=lambda row: (row["tenant_id"], row["cell_id"]))
        return to_canonical_bytes(rows)

    @staticmethod
    def _source_limits_from_storage(payload: bytes) -> dict[tuple[str, str], frozenset[str]]:
        try:
            rows = json.loads(payload)
            if not isinstance(rows, list):
                raise ValueError
            result: dict[tuple[str, str], frozenset[str]] = {}
            for row in rows:
                if (
                    not isinstance(row, dict)
                    or set(row) != {"tenant_id", "cell_id", "permitted_source_ids"}
                    or type(row["tenant_id"]) is not str
                    or not row["tenant_id"]
                    or type(row["cell_id"]) is not str
                    or not row["cell_id"]
                    or not isinstance(row["permitted_source_ids"], list)
                    or any(
                        type(source_id) is not str or not source_id
                        for source_id in row["permitted_source_ids"]
                    )
                ):
                    raise ValueError
                scope = row["tenant_id"], row["cell_id"]
                source_ids = frozenset(row["permitted_source_ids"])
                if len(source_ids) != len(row["permitted_source_ids"]) or scope in result:
                    raise ValueError
                result[scope] = source_ids
            return result
        except (TypeError, ValueError, KeyError) as exc:
            raise SourceAccessRefusal("source_organization_profile_corrupt") from exc

    @contextmanager
    def installing_sources(
        self, limits: Mapping[tuple[str, str], frozenset[str]]
    ) -> Iterator[None]:
        """Persist and hold the immutable organization source ceiling through enrollment."""
        assert_not_owner_delivery_reentry()
        canonical = self._canonical_source_limits(limits)
        with self._installation_lock, self._write() as db:
            row = db.execute(
                "SELECT limits FROM source_organization_limits WHERE singleton=1"
            ).fetchone()
            if row is None:
                db.execute(
                    "INSERT INTO source_organization_limits(singleton,limits) VALUES(1,?)",
                    (canonical,),
                )
            elif bytes(row[0]) != canonical:
                raise SourceAccessRefusal("source_organization_profile_conflict")
            yield

    @contextmanager
    def _write(self) -> Iterator[sqlite3.Connection]:
        assert_not_owner_delivery_reentry()
        with closing(sqlite3.connect(self._path, timeout=5, check_same_thread=False)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            yield db

    def audit(
        self,
        scope: AccessScope,
        request: SourceUseRequest,
        *,
        effects: tuple[SourceEffect, ...],
        refusal: str = "",
        head: SourceRightsHead | None = None,
    ) -> None:
        """Append a safe access decision and verified holder-head provenance."""
        metadata: dict[str, object] = {
            "requested_source_sha256": request.source_sha256,
            "grant_id": head.grant.grant_id if head is not None else None,
            "source_sha256": head.grant.source_sha256 if head is not None else None,
            "audience": head.grant.audience if head is not None else None,
            "cell_id": scope.cell_id,
            "purpose": head.grant.purpose if head is not None else None,
            "issuer": head.grant.holder.issuer_id if head is not None else None,
            "verifier": "source_holder_ed25519_key" if head is not None else None,
            "rights_revision": head.rights_revision if head is not None else None,
            "grant_event_sha256": head.grant_event_sha256 if head is not None else None,
            "current_event_sha256": head.current_event_sha256 if head is not None else None,
            "effects": effects,
            "open_route": "public_catalog" if refusal else None,
        }
        self._audit.append(
            AccessAuditEvent(
                actor=scope.user_sub,
                tenant=scope.tenant_id,
                table=head.grant.source_id if head is not None else "unverified_source",
                classification=DataClassification.CONFIDENTIAL,
                decision="denied" if refusal else "admitted",
                denied_reason=refusal,
                purpose_of_use=(head.grant.purpose if head is not None else ""),
                metadata=metadata,
            )
        )

    def _audit_model_dispatch(
        self,
        scope: AccessScope,
        *,
        purpose: str,
        audience: str,
        model_recipient: SourceModelRecipient | None,
        heads: tuple[SourceRightsHead, ...],
        refusal: str = "",
    ) -> None:
        """Record one model dispatch decision using only verified, non-content facts."""
        metadata: dict[str, object] = {
            "cell_id": scope.cell_id,
            "purpose": purpose,
            "audience": audience,
            "model_recipient_sha256": (
                _event_digest(model_recipient) if model_recipient is not None else None
            ),
            "grants": [
                {
                    "grant_id": head.grant.grant_id,
                    "source_sha256": head.grant.source_sha256,
                    "issuer": head.grant.holder.issuer_id,
                    "verifier": "source_holder_ed25519_key",
                    "rights_revision": head.rights_revision,
                    "grant_event_sha256": head.grant_event_sha256,
                    "current_event_sha256": head.current_event_sha256,
                }
                for head in heads
            ],
        }
        self._audit.append(
            AccessAuditEvent(
                actor=scope.user_sub,
                tenant=scope.tenant_id,
                table="source_model_dispatch",
                classification=DataClassification.CONFIDENTIAL,
                decision="denied" if refusal else "admitted",
                denied_reason=refusal,
                purpose_of_use=purpose,
                metadata=metadata,
            )
        )

    def _verify(self, holder: SourceHolder, signature: str, payload: bytes) -> None:
        key = self._keys.get(holder)
        if key is None:
            raise SourceAccessRefusal("source_holder_unknown")
        try:
            key.verify(bytes.fromhex(signature), payload)
        except InvalidSignature as exc:
            raise SourceAccessRefusal("source_authority_signature_invalid") from exc

    def _grant(self, db: sqlite3.Connection, grant_id: str) -> SignedSourceUseGrant:
        row = db.execute(
            "SELECT signed FROM source_rights WHERE grant_id = ? AND event_kind = 'grant'",
            (grant_id,),
        ).fetchone()
        if row is None:
            raise SourceAccessRefusal("source_grant_unknown")
        signed = SignedSourceUseGrant.model_validate_json(row[0])
        if signed.grant.grant_id != grant_id:
            raise SourceAccessRefusal("source_grant_journal_mismatch")
        self._verify(signed.grant.holder, signed.signature, signed.grant.signature_payload())
        return signed

    def _revocation(
        self,
        db: sqlite3.Connection,
        grant: SignedSourceUseGrant,
    ) -> SignedSourceUseRevocation | None:
        row = db.execute(
            "SELECT signed FROM source_rights WHERE grant_id = ? AND event_kind = 'revoke'",
            (grant.grant.grant_id,),
        ).fetchone()
        if row is None:
            return None
        event = SignedSourceUseRevocation.model_validate_json(row[0])
        self._verify_revocation(grant, event)
        return event

    def _verify_revocation(
        self, grant: SignedSourceUseGrant, signed: SignedSourceUseRevocation
    ) -> None:
        event = signed.revocation
        if (
            event.grant_id != grant.grant.grant_id
            or event.holder != grant.grant.holder
            or event.grant_event_sha256 != _event_digest(grant)
            or event.rights_revision <= grant.grant.rights_revision
            or not grant.grant.issued_at <= event.issued_at <= datetime.now(UTC)
        ):
            raise SourceAccessRefusal("source_revocation_does_not_bind_grant")
        self._verify(event.holder, signed.signature, event.signature_payload())

    def issue(self, signed: SignedSourceUseGrant) -> str:
        """Persist an externally signed grant and return its immutable event digest."""
        grant = signed.grant
        self._verify(grant.holder, signed.signature, grant.signature_payload())
        if grant.issued_at > datetime.now(UTC):
            raise SourceAccessRefusal("source_grant_issued_in_future")
        with self._write() as db:
            self._append(db, grant.grant_id, "grant", signed)
        return _event_digest(signed)

    def revoke(self, signed: SignedSourceUseRevocation) -> str:
        """Persist a holder-signed revocation against the exact grant event."""
        grant_id = signed.revocation.grant_id
        with self._write() as db:
            self._verify_revocation(self._grant(db, grant_id), signed)
            self._append(db, grant_id, "revoke", signed)
        return _event_digest(signed)

    @staticmethod
    def _append(
        db: sqlite3.Connection,
        grant_id: str,
        kind: Literal["grant", "revoke"],
        signed: _SourceContract,
    ) -> None:
        payload = to_canonical_bytes(signed.model_dump(mode="json"))
        row = db.execute(
            "SELECT signed FROM source_rights WHERE grant_id = ? AND event_kind = ?",
            (grant_id, kind),
        ).fetchone()
        if row is None:
            db.execute("INSERT INTO source_rights VALUES (?, ?, ?)", (grant_id, kind, payload))
        elif row[0] != payload:
            raise SourceAccessRefusal("source_rights_event_conflict")

    def _head(self, db: sqlite3.Connection, grant_id: str) -> SourceRightsHead:
        signed = self._grant(db, grant_id)
        grant = signed.grant
        digest = _event_digest(signed)
        revocation = self._revocation(db, signed)
        if revocation is not None:
            return SourceRightsHead(
                grant=grant,
                grant_event_sha256=digest,
                current_event_sha256=_event_digest(revocation),
                rights_revision=revocation.revocation.rights_revision,
                status="revoked",
            )
        now = datetime.now(UTC)
        status: Literal["current", "not_yet_effective", "expired"] = "current"
        if now < grant.effective_at:
            status = "not_yet_effective"
        elif now >= grant.expires_at:
            status = "expired"
        return SourceRightsHead(
            grant=grant,
            grant_event_sha256=digest,
            current_event_sha256=digest,
            rights_revision=grant.rights_revision,
            status=status,
        )

    def current_head(self, grant_id: str) -> SourceRightsHead:
        """Read the latest independently signed grant or revocation facts."""
        with closing(sqlite3.connect(self._path, timeout=5)) as db, db:
            db.execute("BEGIN")
            return self._head(db, grant_id)

    def _require_current_head(
        self, db: sqlite3.Connection, head: SourceRightsHead
    ) -> SourceRightsHead:
        if head.status != "current":
            raise SourceAccessRefusal(f"source_grant_{head.status}")
        installed = db.execute(
            "SELECT limits FROM source_organization_limits WHERE singleton=1"
        ).fetchone()
        if installed is not None:
            who = head.grant.recipient
            limits = self._source_limits_from_storage(bytes(installed[0]))
            if head.grant.source_id not in limits.get((who.tenant_id, who.cell_id), frozenset()):
                raise SourceAccessRefusal("source_organization_profile_excludes_source")
        return head

    def _require_current(self, db: sqlite3.Connection, grant_id: str) -> SourceRightsHead:
        return self._require_current_head(db, self._head(db, grant_id))

    def _check_source_currentness(
        self,
        db: sqlite3.Connection,
        grant_ids: tuple[str, ...],
        *,
        scope: AccessScope | None,
        required_effects: tuple[SourceEffect, ...],
        purpose: str | None,
        audience: str | None,
        model_recipient: SourceModelRecipient | None,
        checked_heads: list[SourceRightsHead],
        require_model_grant: bool = False,
    ) -> None:
        if require_model_grant and not grant_ids:
            raise SourceAccessRefusal("source_model_grant_required")
        if model_recipient is not None and not grant_ids:
            raise SourceAccessRefusal("source_model_grant_required")
        if model_recipient is not None and "model" not in required_effects:
            raise SourceAccessRefusal("source_grant_effect_forbidden")
        for grant_id in dict.fromkeys(grant_ids):
            head = self._head(db, grant_id)
            checked_heads.append(head)
            current = self._require_current_head(db, head)
            grant = current.grant
            if scope is not None and not grant.recipient.matches(scope):
                raise SourceAccessRefusal("source_grant_recipient_mismatch")
            if not set(required_effects).issubset(grant.effects):
                raise SourceAccessRefusal("source_grant_effect_forbidden")
            if (purpose is not None and purpose != grant.purpose) or (
                audience is not None and audience != grant.audience
            ):
                raise SourceAccessRefusal("source_grant_request_mismatch")
            if model_recipient is not None and model_recipient not in grant.model_recipients:
                raise SourceAccessRefusal("source_model_recipient_not_admitted")
        if require_model_grant and model_recipient is None:
            raise SourceAccessRefusal("source_model_recipient_not_admitted")

    @contextmanager
    def hold_source_currentness(
        self,
        grant_ids: tuple[str, ...],
        *,
        scope: AccessScope | None = None,
        required_effects: tuple[SourceEffect, ...] = (),
        purpose: str | None = None,
        audience: str | None = None,
        model_recipient: SourceModelRecipient | None = None,
    ) -> Iterator[None]:
        """Hold current source and exact model-recipient rights through one effect."""
        checked_heads: list[SourceRightsHead] = []
        with self._write() as db:
            self._check_source_currentness(
                db,
                grant_ids,
                scope=scope,
                required_effects=required_effects,
                purpose=purpose,
                audience=audience,
                model_recipient=model_recipient,
                checked_heads=checked_heads,
            )
            yield

    @contextmanager
    def hold_model_dispatch_currentness(
        self,
        grant_ids: tuple[str, ...],
        *,
        scope: AccessScope,
        purpose: str,
        audience: str,
        model_recipient: SourceModelRecipient | None,
        record_admission: bool = True,
    ) -> Iterator[Callable[[str], None]]:
        """Hold signed source rights through model dispatch and record one terminal outcome.

        A non-recording preflight returns a refusal reporter bound to the verified
        heads from that same check. The physical dispatch check records admission
        immediately before its caller writes the request body.
        """
        checked_heads: list[SourceRightsHead] = []
        with self._write() as db:
            try:
                self._check_source_currentness(
                    db,
                    grant_ids,
                    scope=scope,
                    required_effects=("read", "model", "derive"),
                    purpose=purpose,
                    audience=audience,
                    model_recipient=model_recipient,
                    checked_heads=checked_heads,
                    require_model_grant=True,
                )
            except SourceAccessRefusal as exc:
                self._audit_model_dispatch(
                    scope,
                    purpose=purpose,
                    audience=audience,
                    model_recipient=model_recipient,
                    heads=tuple(checked_heads),
                    refusal=exc.reason,
                )
                raise
            terminal_recorded = False
            if record_admission:
                self._audit_model_dispatch(
                    scope,
                    purpose=purpose,
                    audience=audience,
                    model_recipient=model_recipient,
                    heads=tuple(checked_heads),
                )
                terminal_recorded = True

            def report_refusal(reason: str) -> None:
                nonlocal terminal_recorded
                if terminal_recorded:
                    raise RuntimeError("source_model_dispatch_outcome_already_recorded")
                self._audit_model_dispatch(
                    scope,
                    purpose=purpose,
                    audience=audience,
                    model_recipient=model_recipient,
                    heads=tuple(checked_heads),
                    refusal=reason,
                )
                terminal_recorded = True

            yield report_refusal

    @contextmanager
    def admit(
        self,
        scope: AccessScope,
        request: SourceUseRequest,
        effects: tuple[SourceEffect, ...],
    ) -> Iterator[SourceRightsHead]:
        """Hold and recheck exact signed rights through the protected effect."""
        head: SourceRightsHead | None = None
        try:
            with self._write() as db:
                head = self._head(db, request.grant_id)
                head = self._require_current_head(db, head)
                self._validate_request_head(scope, request, effects, head)
                yield head
                head = self._revalidate_admitted_request(
                    db,
                    scope,
                    request,
                    effects,
                    admitted=head,
                )
        except SourceAccessRefusal as exc:
            self.audit(scope, request, effects=effects, refusal=exc.reason, head=head)
            raise
        self.audit(scope, request, effects=effects, head=head)

    @staticmethod
    def _validate_request_head(
        scope: AccessScope,
        request: SourceUseRequest,
        effects: tuple[SourceEffect, ...],
        head: SourceRightsHead,
    ) -> None:
        grant = head.grant
        if not grant.recipient.matches(scope):
            raise SourceAccessRefusal("source_grant_recipient_mismatch")
        if any(
            getattr(request, field) != getattr(grant, field)
            for field in SourceUseRequest.model_fields
        ):
            raise SourceAccessRefusal("source_grant_request_mismatch")
        if not effects or not set(effects).issubset(grant.effects):
            raise SourceAccessRefusal("source_grant_effect_forbidden")

    def _revalidate_admitted_request(
        self,
        db: sqlite3.Connection,
        scope: AccessScope,
        request: SourceUseRequest,
        effects: tuple[SourceEffect, ...],
        *,
        admitted: SourceRightsHead,
    ) -> SourceRightsHead:
        """Require the exact grant to remain current through its protected effect."""
        head = self._require_current_head(db, self._head(db, request.grant_id))
        self._validate_request_head(scope, request, effects, head)
        if head.current_event_sha256 != admitted.current_event_sha256:
            raise SourceAccessRefusal("source_grant_changed_during_effect")
        return head

    @contextmanager
    def admit_many(
        self,
        scope: AccessScope,
        requests: tuple[SourceUseRequest, ...],
        effects: tuple[SourceEffect, ...],
    ) -> Iterator[tuple[SourceRightsHead, ...]]:
        """Hold exact rights for every source through one composed effect.

        A single journal transaction prevents revocation of any member while
        the receiver produces its result. No partial admission is returned.
        """
        with self._hold_requests(scope, requests, effects) as heads:
            yield heads

    @contextmanager
    def hold_release_projection(
        self,
        scope: AccessScope,
        requests: tuple[SourceUseRequest, ...],
        *,
        grant_events: tuple[str, ...],
    ) -> Iterator[tuple[SourceRightsHead | None, ...]]:
        """Resolve public read paths together. None means no access to this source.

        Only a verified revocation of the exact grant allows scoped withholding.
        Binding, identity, time and audience errors still fail the entire read.
        This is not an admission for a composed effect or for publication.
        """
        if len(requests) != len(grant_events) or any(r.audience != "public" for r in requests):
            raise SourceAccessRefusal("source_grant_request_mismatch")
        with self._hold_requests(
            scope, requests, ("read", "release"), projection_events=grant_events
        ) as heads:
            yield tuple(head if head.status == "current" else None for head in heads)

    @contextmanager
    def _hold_requests(
        self,
        scope: AccessScope,
        requests: tuple[SourceUseRequest, ...],
        effects: tuple[SourceEffect, ...],
        *,
        projection_events: tuple[str, ...] | None = None,
    ) -> Iterator[tuple[SourceRightsHead, ...]]:
        if not requests:
            raise SourceAccessRefusal("source_grant_request_missing")
        heads: list[SourceRightsHead] = []
        request = requests[0]
        head: SourceRightsHead | None = None
        try:
            with self._write() as db:
                for index, request in enumerate(requests):
                    # A failed lookup must never inherit the prior row's provenance.
                    head = None
                    head = self._head(db, request.grant_id)
                    if projection_events is not None and (
                        head.grant_event_sha256 != projection_events[index]
                    ):
                        raise SourceAccessRefusal("source_binding_integrity_mismatch")
                    if projection_events is None or head.status != "revoked":
                        head = self._require_current_head(db, head)
                    self._validate_request_head(scope, request, effects, head)
                    heads.append(head)
                yield tuple(heads)
                # A transaction excludes journal changes, but wall-clock expiry
                # can still occur while the protected effect is being produced.
                for request, admitted in zip(requests, heads, strict=True):
                    if projection_events is not None and admitted.status == "revoked":
                        continue
                    head = admitted
                    head = self._revalidate_admitted_request(
                        db,
                        scope,
                        request,
                        effects,
                        admitted=admitted,
                    )
        except SourceAccessRefusal as exc:
            self.audit(scope, request, effects=effects, refusal=exc.reason, head=head)
            raise
        for request, head in zip(requests, heads, strict=True):
            self.audit(
                scope,
                request,
                effects=effects,
                head=head,
                refusal="source_grant_revoked" if head.status == "revoked" else "",
            )

    def bind_artifacts(
        self,
        scope: AccessScope,
        request: SourceUseRequest,
        refs: tuple[ArtifactRef, ...],
    ) -> None:
        """Publish typed source dependencies for the actual selected artifact profiles."""
        effects: tuple[SourceEffect, ...] = ("store",)
        with self._write() as db:
            head = self._require_current(db, request.grant_id)
            grant = head.grant
            if (
                not grant.recipient.matches(scope)
                or not set(effects).issubset(grant.effects)
                or any(
                    getattr(request, field) != getattr(grant, field)
                    for field in SourceUseRequest.model_fields
                )
            ):
                raise SourceAccessRefusal("source_binding_not_admitted")
            for ref in refs:
                identity = _selected_identity(ref)
                binding = SourceBinding(
                    grant_id=grant.grant_id,
                    source_id=grant.source_id,
                    source_sha256=grant.source_sha256,
                    grant_event_sha256=head.grant_event_sha256,
                    artifact_ref=ref,
                )
                payload = to_canonical_bytes(binding.model_dump(mode="json"))
                db.execute(
                    "INSERT OR IGNORE INTO source_bindings VALUES (?, ?)", (identity, payload)
                )
                if db.execute(
                    "SELECT binding FROM source_bindings WHERE identity = ?", (identity,)
                ).fetchone() != (payload,):
                    raise SourceAccessRefusal("source_binding_conflict")

    def source_binding_for_ref(self, ref: ArtifactRef) -> SourceBinding | None:
        """Validate the immutable dependency of a fully selected CAS artifact."""
        if ref.manifest_profile_sha256 is None:
            return None
        identity = _selected_identity(ref)
        with closing(sqlite3.connect(self._path, timeout=5)) as db:
            row = db.execute(
                "SELECT binding FROM source_bindings WHERE identity = ?", (identity,)
            ).fetchone()
            if row is None:
                return None
            binding = SourceBinding.model_validate_json(row[0])
            grant = self._grant(db, binding.grant_id)
        if (
            _selected_identity(binding.artifact_ref) != identity
            or binding.source_id != grant.grant.source_id
            or binding.source_sha256 != grant.grant.source_sha256
            or binding.grant_event_sha256 != _event_digest(grant)
        ):
            raise SourceAccessRefusal("source_binding_integrity_mismatch")
        return binding
