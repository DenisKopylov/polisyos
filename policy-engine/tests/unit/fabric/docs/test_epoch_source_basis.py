"""Exercise exact original-document and retained signed rights intake for Epoch."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from polisyos.core.artifacts import ArtifactRef, FileSystemCAS
from polisyos.fabric.docs.epoch_source_basis import (
    DocumentSourceBasis,
    SQLiteSourceRightsReader,
    read_document_source_observation,
    resolve_document_source_basis,
)
from polisyos.fabric.docs.library import (
    DocumentTransport,
    begin_document_capture,
    document_representation_sha256,
    persist_http_document,
)
from polisyos.fabric.docs.types import DocSourceSpec, DocumentRole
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


@dataclass(frozen=True)
class _Case:
    store: FileSystemCAS
    rights_path: Path
    rights_reader: SQLiteSourceRightsReader
    rights: SourceRightsJournal
    representation_ref: ArtifactRef
    request: SourceUseRequest
    recipient: SourceRecipient
    holder: SourceHolder
    signer: Ed25519PrivateKey
    signed_grant: SignedSourceUseGrant
    grant_event_sha256: str
    effect_date: date
    as_of: datetime
    retrieved_at: datetime


def _case(tmp_path: Path, *, document_role: DocumentRole | None = None) -> _Case:
    store = FileSystemCAS(tmp_path / "cas")
    canonical_url = "https://source.example.test/policy/one"
    retrieved_at = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)
    raw = b"<html><body><p>Original policy source text.</p></body></html>"
    transport = DocumentTransport(
        requested_url=canonical_url,
        final_url=canonical_url,
        redirect_chain=(),
        status_code=200,
        content_type="text/html; charset=utf-8",
        retrieved_at=retrieved_at,
        byte_size=len(raw),
        max_bytes=8192,
    )
    captured = persist_http_document(
        cas=store,
        fact_log_root=tmp_path / "facts",
        source=DocSourceSpec(
            canonical_url=canonical_url,
            license="controlled test source",
            retrieved_at=retrieved_at,
            jurisdiction="US",
            language="en",
            source_type="controlled_fixture",
            publisher="Source Holder",
            document_role=document_role,
        ),
        mime="text/html",
        raw_bytes=raw,
        transport=transport,
        attempt=begin_document_capture(store, canonical_url),
    )

    holder = SourceHolder(
        issuer_id="source-holder",
        tenant_id="holder-tenant",
        cell_id="holder-cell",
    )
    recipient = SourceRecipient(
        tenant_id="policy-tenant",
        cell_id="policy-cell",
        subject="epoch-source-reader",
    )
    effect_date = retrieved_at.date()
    request = SourceUseRequest(
        grant_id="epoch-source-v1",
        source_id=captured.representation.doc_source_id,
        source_sha256=document_representation_sha256(captured.representation_ref),
        purpose="policy-epoch-evidence",
        audience="policyos-epoch-runtime",
        window=SourceDateWindow(start=effect_date, end=effect_date),
    )
    now = datetime.now(UTC)
    signer = Ed25519PrivateKey.generate()
    grant = SourceUseGrant(
        **request.model_dump(mode="python"),
        holder=holder,
        recipient=recipient,
        effects=("read", "derive", "release"),
        rights_revision=1,
        legal_profile="controlled-source-policy",
        storage_profile="retained-original",
        issued_at=now - timedelta(days=2),
        effective_at=now - timedelta(days=1),
        expires_at=now + timedelta(days=30),
    )
    signed_grant = SignedSourceUseGrant(
        grant=grant,
        signature=signer.sign(grant.signature_payload()).hex(),
    )
    rights_path = tmp_path / "rights.sqlite"
    rights = SourceRightsJournal(
        rights_path,
        holder_keys={holder: signer.public_key().public_bytes_raw()},
    )
    grant_event_sha256 = rights.issue(signed_grant)
    reader = SQLiteSourceRightsReader(
        rights_path,
        holder_public_keys={holder: signer.public_key().public_bytes_raw()},
    )
    return _Case(
        store=store,
        rights_path=rights_path,
        rights_reader=reader,
        rights=rights,
        representation_ref=captured.representation_ref,
        request=request,
        recipient=recipient,
        holder=holder,
        signer=signer,
        signed_grant=signed_grant,
        grant_event_sha256=grant_event_sha256,
        effect_date=effect_date,
        as_of=now,
        retrieved_at=retrieved_at,
    )


def _basis(case: _Case, **updates: object) -> DocumentSourceBasis:
    arguments: dict[str, object] = {
        "cas": case.store,
        "representation_ref": case.representation_ref,
        "rights_reader": case.rights_reader,
        "request": case.request,
        "recipient": case.recipient,
        "effect_date": case.effect_date,
        "required_effects": ("read", "derive"),
        "as_of": case.as_of,
    }
    arguments.update(updates)
    return resolve_document_source_basis(**arguments)  # type: ignore[arg-type]


def test_observation_replays_selected_document_without_rights_authority(
    tmp_path: Path,
) -> None:
    case = _case(tmp_path)

    observation = read_document_source_observation(
        case.store,
        case.representation_ref,
        source_id=case.request.source_id,
    )

    assert observation.representation_ref == case.representation_ref
    assert observation.document_source_id == case.request.source_id
    assert observation.raw_sha256 == str(observation.raw_ref.artifact_id)
    assert observation.retrieved_at == case.retrieved_at
    assert observation.document_role is None
    assert observation.document_role_authority == "source_annotation_only"


def test_basis_verifies_signed_grant_and_leaves_rights_ledger_unchanged(
    tmp_path: Path,
) -> None:
    case = _case(tmp_path)
    original_ledger = case.rights_path.read_bytes()

    basis = _basis(case)

    assert basis.representation_ref == case.representation_ref
    assert basis.document_source_id == case.request.source_id
    assert basis.document_version_id
    assert basis.raw_sha256 == str(basis.raw_ref.artifact_id)
    assert basis.retrieved_at == case.retrieved_at
    assert basis.request == case.request
    assert basis.recipient == case.recipient
    assert basis.holder == case.holder
    assert basis.grant_effects == ("read", "derive", "release")
    assert basis.required_effects == ("read", "derive")
    assert basis.effect_date == case.effect_date
    assert basis.request.window.start == basis.request.window.end == case.effect_date
    assert basis.grant_event_sha256 == case.grant_event_sha256
    assert basis.signed_grant == case.signed_grant
    assert basis.rights_history_scope == "retained_signed_history_as_of"
    assert basis.live_authority == "not_established"
    assert basis.document_role is None
    assert basis.document_role_authority == "source_annotation_only"
    legacy_payload = basis.model_dump(mode="python")
    legacy_payload.pop("document_role")
    legacy_payload.pop("document_role_authority")
    assert DocumentSourceBasis.model_validate(legacy_payload) == basis
    assert case.rights_path.read_bytes() == original_ledger


def test_observation_and_basis_replay_source_declared_document_role(tmp_path: Path) -> None:
    case = _case(tmp_path, document_role="amendment_proposal")

    observation = read_document_source_observation(
        case.store, case.representation_ref, source_id=case.request.source_id
    )
    basis = _basis(case)

    assert observation.document_role == "amendment_proposal"
    assert observation.document_role_authority == "source_annotation_only"
    assert basis.document_role == "amendment_proposal"
    assert basis.live_authority == "not_established"


def test_observation_rejects_missing_and_alternate_representation_profiles(
    tmp_path: Path,
) -> None:
    case = _case(tmp_path)

    missing = case.representation_ref.model_copy(update={"manifest_profile_sha256": None})
    with pytest.raises(SourceAccessRefusal, match="representation_profile_required"):
        read_document_source_observation(case.store, missing, source_id=case.request.source_id)

    alternate = case.representation_ref.model_copy(
        update={"manifest_profile_sha256": "sha256:" + "0" * 64}
    )
    with pytest.raises(SourceAccessRefusal, match="representation_profile_mismatch"):
        read_document_source_observation(case.store, alternate, source_id=case.request.source_id)


def test_basis_rejects_request_recipient_effect_date_and_effect_mismatches(
    tmp_path: Path,
) -> None:
    case = _case(tmp_path)

    with pytest.raises(SourceAccessRefusal, match="source_grant_request_mismatch"):
        _basis(case, request=case.request.model_copy(update={"purpose": "other-purpose"}))
    with pytest.raises(SourceAccessRefusal, match="source_grant_recipient_mismatch"):
        _basis(
            case,
            recipient=case.recipient.model_copy(update={"subject": "different-reader"}),
        )
    with pytest.raises(SourceAccessRefusal, match="source_effect_date_outside_grant_window"):
        _basis(case, effect_date=case.effect_date + timedelta(days=1))
    with pytest.raises(SourceAccessRefusal, match="source_grant_effect_forbidden"):
        _basis(case, required_effects=("model",))


def test_basis_rejects_visibility_cutoff_before_document_retrieval(tmp_path: Path) -> None:
    case = _case(tmp_path)

    with pytest.raises(SourceAccessRefusal, match="document_retrieved_after_visibility_cutoff"):
        _basis(case, as_of=case.retrieved_at - timedelta(microseconds=1))


def test_basis_verifies_lifecycle_as_of_cutoff_without_live_rights_claim(
    tmp_path: Path,
) -> None:
    case = _case(tmp_path)
    revocation = SourceUseRevocation(
        grant_id=case.request.grant_id,
        grant_event_sha256=case.grant_event_sha256,
        holder=case.holder,
        rights_revision=2,
        reason="holder-withdrawal",
        issued_at=datetime.now(UTC),
    )
    signed_revocation = SignedSourceUseRevocation(
        revocation=revocation,
        signature=case.signer.sign(revocation.signature_payload()).hex(),
    )
    revocation_sha256 = case.rights.revoke(signed_revocation)

    historical = _basis(case)
    assert historical.signed_revocation == signed_revocation
    assert historical.revocation_event_sha256 == revocation_sha256
    assert historical.live_authority == "not_established"

    with pytest.raises(SourceAccessRefusal, match="source_grant_revoked_at_cutoff"):
        _basis(case, as_of=revocation.issued_at + timedelta(seconds=1))


def test_basis_rejects_a_grant_signed_by_an_unconfigured_holder_key(tmp_path: Path) -> None:
    case = _case(tmp_path)
    untrusted_reader = SQLiteSourceRightsReader(
        case.rights_path,
        holder_public_keys={
            case.holder: Ed25519PrivateKey.generate().public_key().public_bytes_raw()
        },
    )

    with pytest.raises(SourceAccessRefusal, match="source_authority_signature_invalid"):
        _basis(case, rights_reader=untrusted_reader)
