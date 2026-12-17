"""Persist exact local artifact grants and serialize revocation with release."""

from __future__ import annotations

import sqlite3
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from itertools import pairwise
from typing import TYPE_CHECKING, Annotated, Literal, Self
from uuid import uuid4

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
from pydantic import (
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    PositiveInt,
    StringConstraints,
    ValidationError,
    model_validator,
)

from polisyos.core.artifacts import ArtifactRef
from polisyos.core.canon import to_canonical_bytes

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path


_Identifier = Annotated[str, StringConstraints(min_length=1, max_length=512, strict=True)]
_Sha256 = Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{64}$")]
_DeliveryID = Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{32}$")]
_DeliveryPhase = Literal["prepared", "not_sent", "possibly_started", "confirmed"]
GrantSelector = Annotated[str, StringConstraints(pattern=r"^[a-zA-Z0-9][a-zA-Z0-9_.:-]{0,127}$")]


class ArtifactGrantRecipient(BaseModel):
    """Name the exact authenticated identity and placement of the recipient."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    issuer: _Identifier
    audience: _Identifier
    subject: _Identifier
    tenant_id: _Identifier
    cell_id: _Identifier


class ReviewResourceBinding(BaseModel):
    """Select the only review room and audience in which an attachment may be shared."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    review_id: _Identifier
    run_id: _Identifier | None = None
    resource_id: _Identifier
    audience: _Identifier

    @model_validator(mode="after")
    def _check_selectors(self) -> Self:
        if any(
            item != item.strip()
            for item in (self.review_id, self.run_id or "", self.resource_id, self.audience)
        ):
            raise ValueError("review selectors must be exact")
        return self


class TemporaryArtifactGrant(BaseModel):
    """One local appointment for one artifact view, recipient, purpose, and interval."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    grant_id: GrantSelector
    recipient: ArtifactGrantRecipient
    artifact_ref: ArtifactRef
    purpose: GrantSelector
    issued_at: AwareDatetime
    expires_at: AwareDatetime
    issued_by: _Identifier
    appointment_ref: _Identifier
    recipient_receipt_key_hex: _Sha256 | None = None
    review: ReviewResourceBinding | None = Field(
        default=None, exclude_if=lambda value: value is None
    )

    @model_validator(mode="after")
    def _check_exact_selection(self) -> Self:
        if (
            not self.artifact_ref.kind
            or not self.artifact_ref.media_type
            or self.artifact_ref.manifest_profile_sha256 is None
        ):
            raise ValueError("a temporary grant requires a fully selected manifest profile")
        if self.expires_at <= self.issued_at:
            raise ValueError("grant expiry must follow issuance")
        return self


class ArtifactDeliveryReceipt(BaseModel):
    """Independent recipient observation of the exact bytes received."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    delivery_id: _DeliveryID
    payload_sha256: _Sha256
    observed_at: AwareDatetime
    signature_hex: Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{128}$")]

    def signable_bytes(self) -> bytes:
        """Return the versioned statement signed by the recipient."""
        data = self.model_dump(mode="json", exclude={"signature_hex"})
        return to_canonical_bytes({"type": "polisyos.artifact_delivery_receipt.v1", **data})


class ArtifactDeliveryBinding(BaseModel):
    """Persist one preparation with its exact former authority and resource."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    delivery_id: _DeliveryID
    grant: TemporaryArtifactGrant
    surface: Literal["content", "download"]
    payload_sha256: _Sha256
    prepared_at: AwareDatetime
    membership_revision: PositiveInt | None = None


class ArtifactDeliveryEvent(BaseModel):
    """Report an ordered delivery transition or the independently observed receipt."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    phase: _DeliveryPhase
    recorded_at: AwareDatetime
    receipt: ArtifactDeliveryReceipt | None = None


class TemporaryArtifactGrantRefusedError(Exception):
    """The requested use has no current matching grant."""


class TemporaryArtifactGrantUnavailableError(Exception):
    """The local grant owner could not attest to the current record."""


@dataclass(frozen=True, slots=True)
class LocalArtifactGrantStore:
    """Trusted local operator journal for immutable issuance and revocation."""

    path: Path

    def __post_init__(self) -> None:
        if not self.path.is_absolute():
            raise ValueError("the local artifact grant journal requires an absolute path")

    def initialize(self) -> None:
        """Create the grant and durable delivery journals as the local operator."""
        with self._connect(mode="rwc") as connection:
            connection.executescript(
                """
                CREATE TABLE IF NOT EXISTS artifact_grants (
                    grant_id TEXT PRIMARY KEY,
                    grant_json TEXT NOT NULL
                ) STRICT;
                CREATE TABLE IF NOT EXISTS artifact_grant_revocations (
                    grant_id TEXT PRIMARY KEY REFERENCES artifact_grants(grant_id),
                    revoked_at TEXT NOT NULL,
                    revoked_by TEXT NOT NULL
                ) STRICT;
                """
            )
        with self._connect(mode="rwc", delivery=True) as connection:
            connection.executescript(
                """
                CREATE TABLE IF NOT EXISTS artifact_deliveries (
                    delivery_id TEXT PRIMARY KEY,
                    binding_json TEXT NOT NULL
                ) STRICT;
                CREATE TABLE IF NOT EXISTS artifact_delivery_events (
                    delivery_id TEXT NOT NULL REFERENCES artifact_deliveries(delivery_id),
                    phase TEXT NOT NULL,
                    event_json TEXT NOT NULL,
                    PRIMARY KEY (delivery_id, phase)
                ) STRICT;
                """
            )

    def issue(self, grant: TemporaryArtifactGrant) -> None:
        """Append a verified local appointment without overwriting grant history."""
        payload = TemporaryArtifactGrant.model_validate_json(grant.model_dump_json())
        with self._connect() as connection, connection:
            connection.execute(
                "INSERT INTO artifact_grants VALUES (?, ?)",
                (payload.grant_id, payload.model_dump_json()),
            )

    def revoke(self, grant_id: str, *, revoked_by: str) -> None:
        """Append revocation of one issued grant, keeping the first revocation."""
        if not revoked_by.strip():
            raise ValueError("a revocation requires an operator")
        with self._connect() as connection, connection:
            connection.execute(
                """
                INSERT INTO artifact_grant_revocations VALUES (?, ?, ?)
                ON CONFLICT(grant_id) DO NOTHING
                """,
                (grant_id, datetime.now(UTC).isoformat(), revoked_by),
            )

    def require_current(self, grant_id: str) -> TemporaryArtifactGrant:
        """Read one active grant from the live journal."""
        with self._connect(mode="ro") as connection:
            return self._current(connection, grant_id)

    @contextmanager
    def admit_egress(self, expected: TemporaryArtifactGrant) -> Iterator[None]:
        """Hold the current grant across byte emission.

        The SQLite reservation serializes a cooperating local revocation against
        emission. It is released on completion, failure, or cancellation.
        """
        with self._connect() as connection, connection:
            connection.execute("BEGIN IMMEDIATE")
            if self._current(connection, expected.grant_id) != expected:
                raise TemporaryArtifactGrantRefusedError
            yield

    def prepare_delivery(
        self,
        grant: TemporaryArtifactGrant,
        *,
        surface: Literal["content", "download"],
        payload_sha256: str,
        membership_revision: int | None = None,
    ) -> ArtifactDeliveryBinding:
        """Append preparation before entering the live authorization fence."""
        now = datetime.now(UTC)
        binding = ArtifactDeliveryBinding(
            delivery_id=uuid4().hex,
            grant=grant,
            surface=surface,
            payload_sha256=payload_sha256,
            prepared_at=now,
            membership_revision=membership_revision,
        )
        with self._connect(delivery=True) as connection, connection:
            connection.execute(
                "INSERT INTO artifact_deliveries VALUES (?, ?)",
                (binding.delivery_id, binding.model_dump_json()),
            )
            self._append_event(connection, binding.delivery_id, "prepared", now)
        return binding

    def mark_send_boundary(
        self, binding: ArtifactDeliveryBinding, *, may_have_started: bool
    ) -> None:
        """Record a preflight refusal or reserve an attempt before transport."""
        phase = "possibly_started" if may_have_started else "not_sent"
        with self._connect(delivery=True) as connection, connection:
            connection.execute("BEGIN IMMEDIATE")
            actual, events = self._delivery_history(connection, binding.delivery_id)
            if actual != binding or tuple(event.phase for event in events) != ("prepared",):
                raise TemporaryArtifactGrantRefusedError
            self._append_event(connection, binding.delivery_id, phase, datetime.now(UTC))

    def reconcile_receipt(self, receipt: ArtifactDeliveryReceipt) -> None:
        """Verify the pinned recipient's observation before recording confirmation."""
        with self._connect(delivery=True) as connection, connection:
            connection.execute("BEGIN IMMEDIATE")
            binding, events = self._delivery_history(connection, receipt.delivery_id)
            self._require_historical_grant(binding.grant)
            if events[-1].phase == "confirmed" and events[-1].receipt == receipt:
                return
            if events[-1].phase != "possibly_started":
                raise TemporaryArtifactGrantRefusedError
            now = datetime.now(UTC)
            self._verify_receipt(binding, receipt, events[-1].recorded_at, now)
            self._append_event(connection, receipt.delivery_id, "confirmed", now, receipt=receipt)

    def read_delivery_history(
        self, delivery_id: str
    ) -> tuple[ArtifactDeliveryBinding, tuple[ArtifactDeliveryEvent, ...]]:
        """Reopen the historical authority and verify any recorded recipient proof."""
        with self._connect(mode="ro", delivery=True) as connection:
            connection.execute("BEGIN")
            binding, events = self._delivery_history(connection, delivery_id)
            self._require_historical_grant(binding.grant)
            return binding, events

    def _require_historical_grant(self, expected: TemporaryArtifactGrant) -> None:
        with self._connect(mode="ro") as connection:
            row = connection.execute(
                "SELECT grant_json FROM artifact_grants WHERE grant_id = ?", (expected.grant_id,)
            ).fetchone()
            if row is None:
                raise TemporaryArtifactGrantUnavailableError
            try:
                actual = TemporaryArtifactGrant.model_validate_json(row[0])
            except (TypeError, ValidationError) as exc:
                raise TemporaryArtifactGrantUnavailableError from exc
            if actual != expected:
                raise TemporaryArtifactGrantUnavailableError

    @staticmethod
    def _append_event(
        connection: sqlite3.Connection,
        delivery_id: str,
        phase: _DeliveryPhase,
        now: datetime,
        *,
        receipt: ArtifactDeliveryReceipt | None = None,
    ) -> None:
        event = ArtifactDeliveryEvent(phase=phase, recorded_at=now, receipt=receipt)
        connection.execute(
            "INSERT INTO artifact_delivery_events VALUES (?, ?, ?)",
            (delivery_id, phase, event.model_dump_json()),
        )

    @classmethod
    def _delivery_history(
        cls, connection: sqlite3.Connection, delivery_id: str
    ) -> tuple[ArtifactDeliveryBinding, tuple[ArtifactDeliveryEvent, ...]]:
        row = connection.execute(
            "SELECT binding_json FROM artifact_deliveries WHERE delivery_id = ?", (delivery_id,)
        ).fetchone()
        if row is None:
            raise TemporaryArtifactGrantRefusedError
        try:
            binding = ArtifactDeliveryBinding.model_validate_json(row[0])
            records = connection.execute(
                """
                SELECT phase, event_json FROM artifact_delivery_events
                WHERE delivery_id = ? ORDER BY rowid
                """,
                (delivery_id,),
            ).fetchall()
            events = tuple(ArtifactDeliveryEvent.model_validate_json(item[1]) for item in records)
        except (TypeError, ValidationError) as exc:
            raise TemporaryArtifactGrantUnavailableError from exc
        phases = tuple(event.phase for event in events)
        if binding.delivery_id != delivery_id or phases != tuple(row[0] for row in records):
            raise TemporaryArtifactGrantUnavailableError
        if phases not in {
            ("prepared",),
            ("prepared", "not_sent"),
            ("prepared", "possibly_started"),
            ("prepared", "possibly_started", "confirmed"),
        }:
            raise TemporaryArtifactGrantUnavailableError
        if (
            events[0].recorded_at != binding.prepared_at
            or any(a.recorded_at > b.recorded_at for a, b in pairwise(events))
            or any(event.receipt is not None for event in events if event.phase != "confirmed")
        ):
            raise TemporaryArtifactGrantUnavailableError
        if phases[-1] == "confirmed":
            receipt = events[-1].receipt
            if receipt is None:
                raise TemporaryArtifactGrantUnavailableError
            try:
                cls._verify_receipt(
                    binding, receipt, events[-2].recorded_at, events[-1].recorded_at
                )
            except TemporaryArtifactGrantRefusedError as exc:
                raise TemporaryArtifactGrantUnavailableError from exc
        return binding, events

    @staticmethod
    def _verify_receipt(
        binding: ArtifactDeliveryBinding,
        receipt: ArtifactDeliveryReceipt,
        attempt_at: datetime,
        read_at: datetime,
    ) -> None:
        key = binding.grant.recipient_receipt_key_hex
        if (
            key is None
            or binding.delivery_id != receipt.delivery_id
            or binding.payload_sha256 != receipt.payload_sha256
            or not attempt_at <= receipt.observed_at <= read_at
        ):
            raise TemporaryArtifactGrantRefusedError
        try:
            Ed25519PublicKey.from_public_bytes(bytes.fromhex(key)).verify(
                bytes.fromhex(receipt.signature_hex), receipt.signable_bytes()
            )
        except InvalidSignature as exc:
            raise TemporaryArtifactGrantRefusedError from exc

    @contextmanager
    def _connect(self, *, mode: str = "rw", delivery: bool = False) -> Iterator[sqlite3.Connection]:
        # A separate journal commits the start marker while live grant revocation
        # remains serialized on the authority connection.
        path = self.path.with_name(f"{self.path.name}.delivery") if delivery else self.path
        try:
            connection = sqlite3.connect(
                f"{path.as_uri()}?mode={mode}",
                uri=True,
                timeout=2.0,
                check_same_thread=False,
            )
            try:
                connection.execute("PRAGMA foreign_keys = ON")
                yield connection
            finally:
                connection.close()
        except sqlite3.Error as exc:
            raise TemporaryArtifactGrantUnavailableError from exc

    @staticmethod
    def _current(connection: sqlite3.Connection, grant_id: str) -> TemporaryArtifactGrant:
        row = connection.execute(
            """
            SELECT grant_json
            FROM artifact_grants
            LEFT JOIN artifact_grant_revocations USING (grant_id)
            WHERE grant_id = ? AND revoked_at IS NULL
            """,
            (grant_id,),
        ).fetchone()
        if row is None:
            raise TemporaryArtifactGrantRefusedError
        try:
            grant = TemporaryArtifactGrant.model_validate_json(row[0])
        except (TypeError, ValidationError) as exc:
            raise TemporaryArtifactGrantUnavailableError from exc
        if grant.grant_id != grant_id:
            raise TemporaryArtifactGrantUnavailableError
        if not grant.issued_at <= datetime.now(UTC) < grant.expires_at:
            raise TemporaryArtifactGrantRefusedError
        return grant
