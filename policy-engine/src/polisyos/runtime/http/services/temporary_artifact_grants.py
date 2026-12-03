"""Persist exact local artifact grants and serialize revocation with release."""

from __future__ import annotations

import sqlite3
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Annotated, Self

from pydantic import (
    AwareDatetime,
    BaseModel,
    ConfigDict,
    StringConstraints,
    ValidationError,
    model_validator,
)

from polisyos.core.artifacts.manifest import ArtifactRef

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path


_Identifier = Annotated[str, StringConstraints(min_length=1, max_length=512, strict=True)]
GrantSelector = Annotated[str, StringConstraints(pattern=r"^[a-zA-Z0-9][a-zA-Z0-9_.:-]{0,127}$")]


class ArtifactGrantRecipient(BaseModel):
    """Name the exact authenticated identity and placement of the recipient."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    issuer: _Identifier
    audience: _Identifier
    subject: _Identifier
    tenant_id: _Identifier
    cell_id: _Identifier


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
        """Create the journal explicitly as the local grant operator."""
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

    @contextmanager
    def _connect(self, *, mode: str = "rw") -> Iterator[sqlite3.Connection]:
        try:
            connection = sqlite3.connect(
                f"{self.path.as_uri()}?mode={mode}",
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
