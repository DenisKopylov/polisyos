"""Verify a selected legal rendition and keep unverified claims candidate-only."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import TYPE_CHECKING, Annotated, Literal, NoReturn
from urllib.parse import urlsplit

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
from cryptography.hazmat.primitives.serialization import load_pem_public_key
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, model_validator

from polisyos.core.artifacts import (
    ArtifactRef,
    Ed25519Verifier,
    ProducerInfo,
    PutOptions,
    SchemaInfo,
    input_ref_from_artifact_ref,
    load_core_json_artifact,
    read_core_json_artifact_bytes,
)
from polisyos.core.security import AccessScope, PIIAccessLevel, PolicyOSRole
from polisyos.data_forge.domains.legal.contracts import LexNotReadyError
from polisyos.fabric import SourceUseRequest
from polisyos.fabric.docs import (
    DocumentRepresentation,
    DocumentRole,
    DocumentSpan,
    SourceHolder,
    SourceRecipient,
    document_role_from_meta,
    read_document_span,
)
from polisyos.fabric.ingestion import SourceRightsJournal
from polisyos.ir.world import DocMeta

if TYPE_CHECKING:
    from polisyos.core.artifacts import FileSystemCAS, InputRef

LegalSourceRelationStatus = Literal["verification_missing"]
LegalSourceRelationRefusalCode = Literal["legal_source_relation_verification_not_established"]
LegalCandidateTrustTier = Literal["search_candidate"]

LEGAL_SOURCE_RELATION_REFUSAL_CODE: LegalSourceRelationRefusalCode = (
    "legal_source_relation_verification_not_established"
)


@dataclass(frozen=True, slots=True)
class LegalSourceRelationRefusal:
    """Typed reason that a Lex SPO claim cannot currently be projected as authority."""

    code: LegalSourceRelationRefusalCode = LEGAL_SOURCE_RELATION_REFUSAL_CODE
    status: LegalSourceRelationStatus = "verification_missing"

    def to_payload(self) -> dict[str, str]:
        """Return the stable, minimal public projection of this refusal."""
        return {"code": self.code, "status": self.status}


@dataclass(frozen=True, slots=True)
class LegalSourceRelationDisposition:
    """Current writer disposition while claim-to-source verification is absent."""

    trust_tier: LegalCandidateTrustTier = "search_candidate"
    refusal: LegalSourceRelationRefusal = LegalSourceRelationRefusal()


LEGAL_SOURCE_RELATION_REFUSAL = LegalSourceRelationRefusal()
CURRENT_LEGAL_SOURCE_RELATION_DISPOSITION = LegalSourceRelationDisposition()


class LegalSourceRelationVerificationMissingError(LexNotReadyError):
    """Typed refusal raised when a consumer requests unverified legal authority."""

    def __init__(self) -> None:
        self.refusal = LEGAL_SOURCE_RELATION_REFUSAL
        super().__init__(
            "Legal claim-to-source relation verification is not established.",
            details=self.refusal.to_payload(),
        )


def current_legal_source_relation_disposition() -> LegalSourceRelationDisposition:
    """Return the current fail-closed SPO disposition without inventing proof."""
    return CURRENT_LEGAL_SOURCE_RELATION_DISPOSITION


def require_legal_source_relation_verification() -> NoReturn:
    """Refuse an authority projection until an independent relation receipt exists."""
    raise LegalSourceRelationVerificationMissingError()


_ATTESTATION_KIND = "data_forge.legal.source_relation_attestation"
_RELATION_KIND = "data_forge.legal.source_relation"
_ISSUER = ProducerInfo(component="polisyos.data_forge.domains.legal.source_relation", version="1.0")
_Token = Annotated[str, Field(min_length=1, max_length=220, pattern=r"\S")]
_Digest = Annotated[str, Field(pattern=r"^sha256:[0-9a-f]{64}$")]
_PublicKey = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
LegalSourceLevel = Literal[
    "constitutional", "international", "statute", "delegated", "interagency", "internal"
]


class _RelationModel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, revalidate_instances="always")


class LegalCitationTarget(_RelationModel):
    """Identify the exact numbered rendition, independently of a search label."""

    act_id: _Token
    version_id: _Token
    provision_id: _Token
    language: _Token


class LegalSourceScope(_RelationModel):
    """Name the finite context and authorized use of the selected rendition."""

    domain: _Token
    jurisdiction: _Token
    territory: _Token
    population: _Token
    purpose: _Token
    audience: _Token


class LegalSourcePublisher(_RelationModel):
    """Pin the endpoint and independently selected citation identities for a publisher."""

    canonical_url: Annotated[str, Field(min_length=1, max_length=2048)]
    publisher: _Token
    source_class: Literal["official_archive", "controlled_fixture"]
    citation_targets: Annotated[tuple[LegalCitationTarget, ...], Field(min_length=1)]

    @model_validator(mode="after")
    def _source_origin(self) -> LegalSourcePublisher:
        url = urlsplit(self.canonical_url)
        if not url.hostname or url.username or url.password or url.fragment:
            raise ValueError("legal_source_url_not_canonical")
        if self.source_class == "official_archive" and url.scheme != "https":
            raise ValueError("legal_source_official_https_required")
        if self.source_class == "controlled_fixture" and (
            url.scheme != "http" or url.hostname not in {"localhost", "127.0.0.1", "::1"}
        ):
            raise ValueError("legal_source_fixture_requires_loopback")
        if len(set(self.citation_targets)) != len(self.citation_targets):
            raise ValueError("legal_source_citation_targets_repeat")
        return self


class LegalSourceHolderKey(_RelationModel):
    """Bind the Fabric source-rights holder to its configured Ed25519 key."""

    holder: SourceHolder
    public_key_hex: _PublicKey


class LegalSourceTrust(_RelationModel):
    """Local external trust roots and the authenticated reader's source-use identity."""

    profile_id: _Token
    reviewer_id: _Token
    reviewer_public_key_pem: Annotated[str, Field(min_length=1, max_length=2048)]
    recipient: SourceRecipient
    rights_journal_path: Path
    holders: Annotated[tuple[LegalSourceHolderKey, ...], Field(min_length=1)]
    publishers: Annotated[tuple[LegalSourcePublisher, ...], Field(min_length=1)]

    @model_validator(mode="after")
    def _independent_profiles(self) -> LegalSourceTrust:
        if len({x.canonical_url for x in self.publishers}) != len(self.publishers):
            raise ValueError("legal_source_repeated_publisher_endpoint")
        if len({x.holder for x in self.holders}) != len(self.holders):
            raise ValueError("legal_source_repeated_holder")
        reviewer = load_pem_public_key(self.reviewer_public_key_pem.encode())
        if not isinstance(reviewer, Ed25519PublicKey):
            raise ValueError("legal_source_ed25519_reviewer_key_required")
        if any(
            x.holder.issuer_id == self.reviewer_id
            or bytes.fromhex(x.public_key_hex) == reviewer.public_bytes_raw()
            for x in self.holders
        ):
            raise ValueError("legal_source_verifier_must_be_independent_of_holder")
        return self


class LegalSourceRelationAttestation(_RelationModel):
    """Independent source reviewer selects text, scope, edition, time and rendition."""

    profile_id: _Token
    reviewer_id: _Token
    target: LegalCitationTarget
    scope: LegalSourceScope
    level: LegalSourceLevel
    source_ref: ArtifactRef
    source_use: SourceUseRequest
    span: DocumentSpan
    canonical_url: Annotated[str, Field(min_length=1, max_length=2048)]
    publisher: _Token
    doc_version_id: _Token
    raw_sha256: _Digest
    language_role: Literal["original", "official_equivalent", "unofficial_translation"]
    event_kind: Literal["text", "repeal"] = "text"
    published_at: AwareDatetime | None = None
    known_at: AwareDatetime
    effective_from: date | None = None
    effective_until: date | None = None

    @model_validator(mode="after")
    def _time_and_use(self) -> LegalSourceRelationAttestation:
        if self.published_at is not None and self.published_at > self.known_at:
            raise ValueError("legal_source_publication_after_knowledge")
        if self.effective_until is not None and (
            self.effective_from is None or self.effective_until <= self.effective_from
        ):
            raise ValueError("legal_source_effect_window_invalid")
        if (self.source_use.purpose, self.source_use.audience) != (
            self.scope.purpose,
            self.scope.audience,
        ):
            raise ValueError("legal_source_use_scope_mismatch")
        return self


class LegalSourceRelationRequest(_RelationModel):
    """Select a detached-verifier-signed source relation statement."""

    attestation_ref: ArtifactRef


class _LegalSourceRelation(_RelationModel):
    request: LegalSourceRelationRequest
    attestation: LegalSourceRelationAttestation
    source_class: Literal["official_archive", "controlled_fixture"]
    source_grant_sha256: _Digest
    retrieved_at: AwareDatetime


class LegalSourceRelationReceipt(LegalSourceRelationAttestation):
    """Freshly replayed support for the exact source text in the local profile."""

    relation_ref: ArtifactRef
    attestation_ref: ArtifactRef
    source_class: Literal["official_archive", "controlled_fixture"]
    source_grant_sha256: _Digest
    retrieved_at: AwareDatetime
    authoritative_for: Literal["selected_source_text"] = "selected_source_text"
    document_role: DocumentRole | None = None
    document_role_authority: Literal["source_annotation_only"] = "source_annotation_only"
    may_not_use_for: tuple[str, ...] = (
        "complete_legal_claim",
        "legal_effect",
        "current_law",
        "institutional_authority",
        "publication",
    )


def _source_relation_edges(**references: ArtifactRef) -> list[InputRef]:
    if any(ref.manifest_profile_sha256 is None for ref in references.values()):
        raise ValueError("legal_source_exact_profile_required")
    return [input_ref_from_artifact_ref(ref, role=role) for role, ref in references.items()]


def _source_relation_put(
    store: FileSystemCAS, payload: BaseModel, kind: str, **references: ArtifactRef
) -> ArtifactRef:
    return store.put_json(
        payload.model_dump(mode="json"),
        PutOptions(
            kind=kind,
            media_type="application/json",
            schema=SchemaInfo(name=kind, version="1.0"),
            producer=_ISSUER,
            inputs=_source_relation_edges(**references),
        ),
        return_selected_profile=True,
    )


def _source_relation_read[T: BaseModel](
    store: FileSystemCAS, ref: ArtifactRef, kind: str, data_type: type[T]
) -> T:
    if ref.manifest_profile_sha256 is None or ref.kind != kind:
        raise ValueError("legal_source_selected_profile_mismatch")
    manifest = store.get_manifest(ref)
    if (
        manifest.artifact_schema != SchemaInfo(name=kind, version="1.0")
        or manifest.producer != _ISSUER
    ):
        raise ValueError("legal_source_artifact_owner_mismatch")
    return data_type.model_validate_json(read_core_json_artifact_bytes(store, ref))


def persist_legal_source_attestation(
    store: FileSystemCAS, attestation: LegalSourceRelationAttestation
) -> ArtifactRef:
    """Prepare the selected statement for detached signature by its independent reviewer."""
    return _source_relation_put(
        store, attestation, _ATTESTATION_KIND, source=attestation.source_ref
    )


def _verify_legal_source_relation(
    store: FileSystemCAS, request: LegalSourceRelationRequest, trust: LegalSourceTrust
) -> _LegalSourceRelation:
    attestation_ref = request.attestation_ref
    attested = _source_relation_read(
        store, attestation_ref, _ATTESTATION_KIND, LegalSourceRelationAttestation
    )
    if (
        attested.profile_id != trust.profile_id
        or attested.reviewer_id != trust.reviewer_id
        or store.get_manifest(attestation_ref).inputs
        != _source_relation_edges(source=attested.source_ref)
    ):
        raise ValueError("legal_source_attestation_scope_or_lineage_mismatch")
    verifier = Ed25519Verifier(strict_identity=True)
    key_id = verifier.load_trusted_key_pem(
        trust.reviewer_public_key_pem.encode(), identity=trust.reviewer_id
    )
    signature = store.verify_signature(attestation_ref, verifier)
    if (
        not signature.ok
        or signature.key_id != key_id
        or signature.signer_identity != trust.reviewer_id
    ):
        raise ValueError("legal_source_independent_attestation_signature_required")
    selected = next(
        (item for item in trust.publishers if item.canonical_url == attested.canonical_url),
        None,
    )
    if selected is None or selected.publisher != attested.publisher:
        raise ValueError("legal_source_untrusted_publisher_or_url")
    if attested.target not in selected.citation_targets:
        raise ValueError("legal_source_untrusted_citation_target")
    if not trust.rights_journal_path.is_file():
        raise ValueError("legal_source_rights_journal_unavailable")
    rights = SourceRightsJournal(
        trust.rights_journal_path,
        holder_keys={entry.holder: bytes.fromhex(entry.public_key_hex) for entry in trust.holders},
    )
    opened = read_document_span(
        cas=store,
        rights=rights,
        scope=AccessScope(
            tenant_id=trust.recipient.tenant_id,
            cell_id=trust.recipient.cell_id,
            principal_type="user",
            user_sub=trust.recipient.subject,
            roles=frozenset({PolicyOSRole.VIEWER}),
            max_pii_tier=PIIAccessLevel.LOW,
            mfa_verified=False,
        ),
        request=attested.source_use,
        representation_ref=attested.source_ref,
        span=attested.span,
    )
    rep = DocumentRepresentation.model_validate_json(
        read_core_json_artifact_bytes(store, attested.source_ref)
    )
    metadata = DocMeta.model_validate(load_core_json_artifact(store, rep.doc_meta_ref))
    evidence = (opened.canonical_url, opened.publisher, opened.doc_version_id, opened.raw_sha256)
    expected = (
        attested.canonical_url,
        attested.publisher,
        attested.doc_version_id,
        attested.raw_sha256,
    )
    # Role metadata only vetoes known non-normative documents; positive labels do not replace
    # the independent reviewer signature, publisher binding, exact text, or effective-date review.
    if opened.document_role in {"amendment_proposal", "imported_state"}:
        raise ValueError("legal_source_document_role_not_normative")
    if (
        evidence != expected
        or (metadata.language, metadata.jurisdiction)
        != (attested.target.language, attested.scope.jurisdiction)
        or opened.source_type != selected.source_class
        or rep.transport.requested_url != selected.canonical_url
        or rep.transport.final_url != selected.canonical_url
        or rep.transport.retrieved_at > attested.known_at
    ):
        raise ValueError("legal_source_exact_version_or_transport_mismatch")
    if attested.language_role == "unofficial_translation":
        raise ValueError("legal_source_unofficial_language_rendition")
    return _LegalSourceRelation(
        request=request,
        attestation=attested,
        source_class=selected.source_class,
        source_grant_sha256=opened.grant_event_sha256,
        retrieved_at=rep.transport.retrieved_at,
    )


def persist_legal_source_relation(
    store: FileSystemCAS, request: LegalSourceRelationRequest, *, trust: LegalSourceTrust
) -> ArtifactRef:
    """Verify exact native text and persist its scoped source-only support."""
    relation = _verify_legal_source_relation(store, request, trust)
    return _source_relation_put(
        store,
        relation,
        _RELATION_KIND,
        attestation=request.attestation_ref,
        source=relation.attestation.source_ref,
    )


def read_legal_source_relation(
    store: FileSystemCAS, ref: ArtifactRef, *, trust: LegalSourceTrust
) -> LegalSourceRelationReceipt:
    """Reopen the independently signed text proof and recheck source access."""
    relation = _source_relation_read(store, ref, _RELATION_KIND, _LegalSourceRelation)
    sources = _source_relation_edges(
        attestation=relation.request.attestation_ref, source=relation.attestation.source_ref
    )
    if store.get_manifest(ref).inputs != sources:
        raise ValueError("legal_source_relation_lineage_mismatch")
    if _verify_legal_source_relation(store, relation.request, trust) != relation:
        raise ValueError("legal_source_relation_replay_mismatch")
    source_rep = DocumentRepresentation.model_validate_json(
        read_core_json_artifact_bytes(store, relation.attestation.source_ref)
    )
    source_meta = DocMeta.model_validate(load_core_json_artifact(store, source_rep.doc_meta_ref))
    return LegalSourceRelationReceipt(
        **relation.attestation.model_dump(),
        relation_ref=ref,
        attestation_ref=relation.request.attestation_ref,
        source_class=relation.source_class,
        source_grant_sha256=relation.source_grant_sha256,
        retrieved_at=relation.retrieved_at,
        document_role=document_role_from_meta(source_meta),
        document_role_authority="source_annotation_only",
    )


__all__ = [
    "CURRENT_LEGAL_SOURCE_RELATION_DISPOSITION",
    "LEGAL_SOURCE_RELATION_REFUSAL",
    "LEGAL_SOURCE_RELATION_REFUSAL_CODE",
    "LegalCandidateTrustTier",
    "LegalCitationTarget",
    "LegalSourceHolderKey",
    "LegalSourceLevel",
    "LegalSourcePublisher",
    "LegalSourceRelationAttestation",
    "LegalSourceRelationDisposition",
    "LegalSourceRelationReceipt",
    "LegalSourceRelationRefusal",
    "LegalSourceRelationRefusalCode",
    "LegalSourceRelationRequest",
    "LegalSourceRelationStatus",
    "LegalSourceRelationVerificationMissingError",
    "LegalSourceScope",
    "LegalSourceTrust",
    "current_legal_source_relation_disposition",
    "persist_legal_source_attestation",
    "persist_legal_source_relation",
    "read_legal_source_relation",
    "require_legal_source_relation_verification",
]
