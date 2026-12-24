"""Read-only original-document and retained source-rights basis for Epoch inputs.

This owner composes the canonical document replay verifier with holder-signed
source-rights history. It reports a bounded historical basis at an explicit
cutoff; it does not issue or assert live source-use authority.
"""

from __future__ import annotations

import sqlite3
from contextlib import closing
from datetime import date, datetime
from typing import TYPE_CHECKING, Annotated, Literal, Protocol

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, model_validator

from polisyos.core.artifacts import (
    ArtifactRef,
    FileSystemCAS,
    artifact_manifest_profile_sha256,
)
from polisyos.core.canon import content_hash, to_canonical_bytes
from polisyos.fabric.docs.library import (
    _REPRESENTATION_KIND,
    _REPRESENTATION_SCHEMA,
    _read_document,
    document_representation_sha256,
    document_role_from_meta,
)
from polisyos.fabric.docs.types import DocumentRole
from polisyos.fabric.ingestion.source_rights import (
    SignedSourceUseGrant,
    SignedSourceUseRevocation,
    SourceAccessRefusal,
    SourceEffect,
    SourceHolder,
    SourceRecipient,
    SourceUseRequest,
)

if TYPE_CHECKING:
    from collections.abc import Mapping
    from pathlib import Path

_Digest = Annotated[str, Field(pattern=r"^sha256:[0-9a-f]{64}$")]


class _EpochSourceBasisModel(BaseModel):
    """Strict immutable DTOs for one verified document source basis."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)


class DocumentSourceObservation(_EpochSourceBasisModel):
    """Document metadata recomputed from one exact selected representation."""

    representation_ref: ArtifactRef
    raw_ref: ArtifactRef
    document_source_id: str = Field(min_length=1)
    document_version_id: str = Field(min_length=1)
    raw_sha256: _Digest
    retrieved_at: AwareDatetime
    document_role: DocumentRole | None = None
    document_role_authority: Literal["source_annotation_only"] = "source_annotation_only"

    @model_validator(mode="after")
    def _refs_are_selected(self) -> DocumentSourceObservation:
        if (
            self.representation_ref.kind != _REPRESENTATION_KIND
            or self.representation_ref.media_type != "application/json"
            or self.representation_ref.manifest_profile_sha256 is None
        ):
            raise ValueError("document_source_representation_selection_invalid")
        if self.raw_ref.manifest_profile_sha256 is None or self.raw_sha256 != str(
            self.raw_ref.artifact_id
        ):
            raise ValueError("document_source_raw_selection_invalid")
        return self


class ReadOnlySourceRightsReader(Protocol):
    """Narrow read-only interface for exact retained signed lifecycle bytes."""

    def read_signed_events(self, grant_id: str) -> tuple[tuple[str, bytes], ...]:
        """Return stored grant/revocation rows for one grant id, without mutation."""

    def holder_public_key_bytes(self, holder: SourceHolder) -> bytes:
        """Return the governed configured Ed25519 public key for this exact holder."""


class SQLiteSourceRightsReader:
    """Read the canonical Fabric source-rights journal in SQLite read-only mode.

    Each method opens its own query-only connection. The reader retains no
    database handle, so concurrent callers do not share SQLite connection state.
    Holder keys are supplied from the application's governed public-key config.
    """

    __slots__ = ("_holder_public_keys", "_path")

    def __init__(
        self,
        path: Path,
        *,
        holder_public_keys: Mapping[SourceHolder, bytes],
    ) -> None:
        self._path = path
        keys: dict[SourceHolder, bytes] = {}
        for holder, public_key in holder_public_keys.items():
            if (
                type(holder) is not SourceHolder
                or type(public_key) is not bytes
                or len(public_key) != 32
            ):
                raise ValueError("source_holder_public_key_configuration_invalid")
            keys[holder] = public_key
        self._holder_public_keys = keys

    def read_signed_events(self, grant_id: str) -> tuple[tuple[str, bytes], ...]:
        """Read all retained lifecycle rows for one grant from a read-only DB view."""

        try:
            uri = f"{self._path.resolve(strict=True).as_uri()}?mode=ro"
            with closing(sqlite3.connect(uri, uri=True, timeout=5)) as db:
                db.execute("PRAGMA query_only = ON")
                rows = db.execute(
                    "SELECT event_kind, signed FROM source_rights "
                    "WHERE grant_id = ? ORDER BY event_kind",
                    (grant_id,),
                ).fetchall()
        except (OSError, sqlite3.Error) as exc:
            raise SourceAccessRefusal("source_rights_history_unavailable") from exc
        events: list[tuple[str, bytes]] = []
        for kind, signed in rows:
            if not isinstance(kind, str) or not isinstance(signed, bytes):
                raise SourceAccessRefusal("source_rights_history_record_invalid")
            events.append((kind, signed))
        return tuple(events)

    def holder_public_key_bytes(self, holder: SourceHolder) -> bytes:
        """Resolve the governed public key using the complete typed holder identity."""

        public_key = self._holder_public_keys.get(holder)
        if public_key is None:
            raise SourceAccessRefusal("source_holder_unknown")
        return public_key


class DocumentSourceBasis(DocumentSourceObservation):
    """Signed, exact document-use basis valid at a bounded historical cutoff."""

    request: SourceUseRequest
    recipient: SourceRecipient
    holder: SourceHolder
    grant_effects: tuple[SourceEffect, ...] = Field(min_length=1)
    required_effects: tuple[SourceEffect, ...] = Field(min_length=1)
    effect_date: date
    as_of: AwareDatetime
    signed_grant: SignedSourceUseGrant
    grant_event_sha256: _Digest
    signed_revocation: SignedSourceUseRevocation | None = None
    revocation_event_sha256: _Digest | None = None
    rights_history_scope: Literal["retained_signed_history_as_of"] = "retained_signed_history_as_of"
    live_authority: Literal["not_established"] = "not_established"

    @model_validator(mode="after")
    def _basis_is_bound(self) -> DocumentSourceBasis:
        grant = self.signed_grant.grant
        expected_request = SourceUseRequest.model_validate(
            grant.model_dump(mode="python", include=set(SourceUseRequest.model_fields))
        )
        if (
            self.request != expected_request
            or self.recipient != grant.recipient
            or self.holder != grant.holder
            or self.grant_effects != grant.effects
            or not set(self.required_effects).issubset(grant.effects)
            or self.request.source_id != self.document_source_id
            or self.request.source_sha256 != document_representation_sha256(self.representation_ref)
            or not self.request.window.start <= self.effect_date <= self.request.window.end
            or self.grant_event_sha256 != _source_event_sha256(self.signed_grant)
        ):
            raise ValueError("document_source_basis_binding_mismatch")
        if not (grant.issued_at <= grant.effective_at <= self.as_of < grant.expires_at):
            raise ValueError("document_source_basis_cutoff_mismatch")
        if self.retrieved_at > self.as_of:
            raise ValueError("document_source_basis_cutoff_mismatch")
        if (self.signed_revocation is None) != (self.revocation_event_sha256 is None):
            raise ValueError("document_source_revocation_binding_mismatch")
        if self.signed_revocation is not None:
            revocation = self.signed_revocation.revocation
            if (
                revocation.grant_id != grant.grant_id
                or revocation.holder != grant.holder
                or revocation.grant_event_sha256 != self.grant_event_sha256
                or revocation.rights_revision <= grant.rights_revision
                or revocation.issued_at <= self.as_of
                or self.revocation_event_sha256 != _source_event_sha256(self.signed_revocation)
            ):
                raise ValueError("document_source_revocation_binding_mismatch")
        return self


def _source_event_sha256(
    event: SignedSourceUseGrant | SignedSourceUseRevocation,
) -> str:
    """Compute the canonical content identity used by SourceRightsJournal."""

    return content_hash(to_canonical_bytes(event.model_dump(mode="json")), prefix=True)


def _require_selected_document_ref(cas: FileSystemCAS, ref: ArtifactRef) -> ArtifactRef:
    """Resolve exact representation profile identity before canonical document replay."""

    selected = ArtifactRef.model_validate_json(ref.model_dump_json())
    if (
        selected.kind != _REPRESENTATION_KIND
        or selected.media_type != "application/json"
        or selected.manifest_profile_sha256 is None
    ):
        raise SourceAccessRefusal("document_source_representation_profile_required")
    try:
        manifest = cas.get_manifest(selected)
        report = cas.verify(selected)
    except FileNotFoundError as exc:
        raise SourceAccessRefusal("document_source_representation_profile_mismatch") from exc
    except (LookupError, OSError, ValueError) as exc:
        raise SourceAccessRefusal("document_source_representation_unavailable") from exc
    if (
        manifest.kind != _REPRESENTATION_KIND
        or manifest.media_type != "application/json"
        or manifest.artifact_schema != _REPRESENTATION_SCHEMA
        or manifest.artifact_id != selected.artifact_id
        or artifact_manifest_profile_sha256(manifest) != selected.manifest_profile_sha256
        or not report.ok
    ):
        raise SourceAccessRefusal("document_source_representation_profile_mismatch")
    return selected


def read_document_source_observation(
    cas: FileSystemCAS,
    representation_ref: ArtifactRef,
    *,
    source_id: str,
) -> DocumentSourceObservation:
    """Recompute one document observation from its exact canonical representation.

    No grant, recipient, rights status, or permission is inferred by this reader.
    """

    selected = _require_selected_document_ref(cas, representation_ref)
    try:
        rep, meta, _normalized = _read_document(cas, selected, source_id)
        raw = cas.get_bytes(rep.raw_ref)
    except SourceAccessRefusal:
        raise
    except (LookupError, OSError, ValueError) as exc:
        raise SourceAccessRefusal("document_source_representation_unavailable") from exc
    raw_sha256 = content_hash(raw, prefix=True)
    if raw_sha256 != str(rep.raw_ref.artifact_id):
        raise SourceAccessRefusal("document_source_raw_digest_mismatch")
    return DocumentSourceObservation(
        representation_ref=selected,
        raw_ref=rep.raw_ref,
        document_source_id=rep.doc_source_id,
        document_version_id=rep.doc_version_id,
        raw_sha256=raw_sha256,
        retrieved_at=rep.transport.retrieved_at,
        document_role=document_role_from_meta(meta),
    )


def _read_lifecycle(
    rights_reader: ReadOnlySourceRightsReader,
    grant_id: str,
) -> tuple[SignedSourceUseGrant, SignedSourceUseRevocation | None]:
    """Decode exactly one retained grant and at most one revocation row."""

    try:
        rows = rights_reader.read_signed_events(grant_id)
    except SourceAccessRefusal:
        raise
    except (AttributeError, OSError, sqlite3.Error, TypeError, ValueError) as exc:
        raise SourceAccessRefusal("source_rights_history_unavailable") from exc
    by_kind: dict[str, bytes] = {}
    try:
        for kind, signed in rows:
            if kind not in {"grant", "revoke"} or kind in by_kind:
                raise SourceAccessRefusal("source_rights_history_denominator_invalid")
            if not isinstance(signed, bytes):
                raise SourceAccessRefusal("source_rights_history_record_invalid")
            by_kind[kind] = signed
    except SourceAccessRefusal:
        raise
    except (TypeError, ValueError) as exc:
        raise SourceAccessRefusal("source_rights_history_record_invalid") from exc
    if "grant" not in by_kind:
        raise SourceAccessRefusal("source_grant_unknown")
    try:
        signed_grant = SignedSourceUseGrant.model_validate_json(by_kind["grant"])
        signed_revocation = (
            SignedSourceUseRevocation.model_validate_json(by_kind["revoke"])
            if "revoke" in by_kind
            else None
        )
    except ValueError as exc:
        raise SourceAccessRefusal("source_rights_history_record_invalid") from exc
    if to_canonical_bytes(signed_grant.model_dump(mode="json")) != by_kind["grant"]:
        raise SourceAccessRefusal("source_rights_history_record_not_canonical")
    if (
        signed_revocation is not None
        and to_canonical_bytes(signed_revocation.model_dump(mode="json")) != by_kind["revoke"]
    ):
        raise SourceAccessRefusal("source_rights_history_record_not_canonical")
    return signed_grant, signed_revocation


def _verify_holder_signature(
    rights_reader: ReadOnlySourceRightsReader,
    holder: SourceHolder,
    signature: str,
    payload: bytes,
) -> None:
    """Verify signed lifecycle bytes with the configured public key for its holder."""

    try:
        public_key_bytes = rights_reader.holder_public_key_bytes(holder)
        if len(public_key_bytes) != 32:
            raise ValueError("Ed25519 public key must be 32 bytes")
        Ed25519PublicKey.from_public_bytes(public_key_bytes).verify(
            bytes.fromhex(signature), payload
        )
    except SourceAccessRefusal:
        raise
    except (InvalidSignature, TypeError, ValueError) as exc:
        raise SourceAccessRefusal("source_authority_signature_invalid") from exc


def resolve_document_source_basis(
    cas: FileSystemCAS,
    representation_ref: ArtifactRef,
    *,
    rights_reader: ReadOnlySourceRightsReader,
    request: SourceUseRequest,
    recipient: SourceRecipient,
    effect_date: date,
    required_effects: tuple[SourceEffect, ...],
    as_of: datetime,
) -> DocumentSourceBasis:
    """Verify an original document and its signed rights basis at one explicit cutoff.

    The selected source representation, original raw bytes, request, recipient,
    effects, effect date, and retrieved-at visibility are all recomputed or
    compared with retained signed records. The result describes retained
    history as of ``as_of`` only; current source-use authority remains unknown.
    """

    selected_request = SourceUseRequest.model_validate_json(request.model_dump_json())
    selected_recipient = SourceRecipient.model_validate_json(recipient.model_dump_json())
    if not isinstance(as_of, datetime) or as_of.tzinfo is None or as_of.utcoffset() is None:
        raise SourceAccessRefusal("source_basis_cutoff_must_be_aware")
    if not isinstance(effect_date, date) or isinstance(effect_date, datetime):
        raise SourceAccessRefusal("source_effect_date_invalid")
    if type(required_effects) is not tuple or not required_effects:
        raise SourceAccessRefusal("source_effect_required")
    if len(required_effects) != len(set(required_effects)):
        raise SourceAccessRefusal("source_effect_repeated")

    observation = read_document_source_observation(
        cas, representation_ref, source_id=selected_request.source_id
    )
    if observation.retrieved_at > as_of:
        raise SourceAccessRefusal("document_retrieved_after_visibility_cutoff")
    if not selected_request.window.start <= effect_date <= selected_request.window.end:
        raise SourceAccessRefusal("source_effect_date_outside_grant_window")
    if selected_request.source_sha256 != document_representation_sha256(
        observation.representation_ref
    ):
        raise SourceAccessRefusal("document_exact_representation_mismatch")

    signed_grant, signed_revocation = _read_lifecycle(rights_reader, selected_request.grant_id)
    grant = signed_grant.grant
    if grant.grant_id != selected_request.grant_id:
        raise SourceAccessRefusal("source_grant_journal_mismatch")
    _verify_holder_signature(
        rights_reader, grant.holder, signed_grant.signature, grant.signature_payload()
    )
    if (
        SourceUseRequest.model_validate(
            grant.model_dump(mode="python", include=set(SourceUseRequest.model_fields))
        )
        != selected_request
    ):
        raise SourceAccessRefusal("source_grant_request_mismatch")
    if grant.recipient != selected_recipient:
        raise SourceAccessRefusal("source_grant_recipient_mismatch")
    if not set(required_effects).issubset(grant.effects):
        raise SourceAccessRefusal("source_grant_effect_forbidden")
    if not grant.issued_at <= grant.effective_at <= as_of < grant.expires_at:
        raise SourceAccessRefusal("source_grant_not_valid_at_cutoff")

    revocation_event_sha256: str | None = None
    if signed_revocation is not None:
        revocation = signed_revocation.revocation
        _verify_holder_signature(
            rights_reader,
            revocation.holder,
            signed_revocation.signature,
            revocation.signature_payload(),
        )
        if (
            revocation.grant_id != grant.grant_id
            or revocation.holder != grant.holder
            or revocation.grant_event_sha256 != _source_event_sha256(signed_grant)
            or revocation.rights_revision <= grant.rights_revision
            or revocation.issued_at < grant.issued_at
        ):
            raise SourceAccessRefusal("source_revocation_does_not_bind_grant")
        if revocation.issued_at <= as_of:
            raise SourceAccessRefusal("source_grant_revoked_at_cutoff")
        revocation_event_sha256 = _source_event_sha256(signed_revocation)

    return DocumentSourceBasis(
        **observation.model_dump(),
        request=selected_request,
        recipient=selected_recipient,
        holder=grant.holder,
        grant_effects=grant.effects,
        required_effects=required_effects,
        effect_date=effect_date,
        as_of=as_of,
        signed_grant=signed_grant,
        grant_event_sha256=_source_event_sha256(signed_grant),
        signed_revocation=signed_revocation,
        revocation_event_sha256=revocation_event_sha256,
    )


__all__ = [
    "DocumentSourceBasis",
    "DocumentSourceObservation",
    "ReadOnlySourceRightsReader",
    "SQLiteSourceRightsReader",
    "read_document_source_observation",
    "resolve_document_source_basis",
]
