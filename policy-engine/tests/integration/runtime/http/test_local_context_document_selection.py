"""Exercise locally owned documents through the exact ContextSelection reader."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from polisyos.core.artifacts import ArtifactRef, FileSystemCAS, load_core_json_artifact
from polisyos.core.security import AccessScope, PIIAccessLevel, PolicyOSRole
from polisyos.core.security.tenant_context import tenant_scope
from polisyos.fabric.docs.ingestion import ingest_doc_bytes
from polisyos.fabric.docs.library import (
    DocumentSpan,
    document_representation_sha256,
    persist_local_document_representation,
)
from polisyos.fabric.docs.normalize import normalize_doc
from polisyos.fabric.docs.types import DocSourceSpec
from polisyos.fabric.ingestion.source_rights import (
    SignedSourceUseGrant,
    SourceAccessRefusal,
    SourceDateWindow,
    SourceHolder,
    SourceRecipient,
    SourceRightsJournal,
    SourceUseGrant,
    SourceUseRequest,
)
from polisyos.ir.loading.citations import AnchorKind, FragmentLocator
from polisyos.runtime.http.services.control.model_context import (
    ContextSelection,
    ContextSourceSelection,
    _assemble_context,
)

_TEXT = (
    "Source: FCC, Universal Service Monitoring Report 2025 (DOC-418505A1), "
    "Introduction and Summary, page 5. Fact: Use September 2025 as the report's "
    "default information endpoint; when an individual item supplies a different "
    "date, that item-specific date governs."
)
_QUOTE = (
    "Use September 2025 as the report's default information endpoint; when an "
    "individual item supplies a different date, that item-specific date governs."
)
_URL_A = "https://docs.fcc.gov/public/attachments/DOC-418505A1.pdf#page=5"
_URL_B = "https://example.test/other-record#page=5"
_RAW_SHA256 = "d2e155fac1570a550ea882f2078e2958ba3a6f60da6a11c01c3d8474513f90b9"


def _local_document(
    *,
    cas: FileSystemCAS,
    fact_log_root: Path,
    canonical_url: str,
) -> tuple[ArtifactRef, str]:
    """Persist local bytes through the native ingest and normalize owners."""
    source = DocSourceSpec(
        canonical_url=canonical_url,
        license="policyos_local_test_only_no_external_grant",
        source_type="local_fact_only_derivative",
        title=(
            "Universal Service Monitoring Report 2025 (DOC-418505A1), p. 5 — "
            "PolicyOS local fact-only projection"
        ),
        publisher="PolicyOS local fact-projection test author",
        jurisdiction="US",
        language="en",
    )
    ingested = ingest_doc_bytes(
        cas=cas,
        fact_log_root=fact_log_root,
        source=source,
        raw_bytes=_TEXT.encode("utf-8"),
        mime="text/plain",
    )
    raw_ref = ingested.raw_artifact_ref
    if raw_ref is None:
        raise AssertionError("native ingestion omitted its selected raw profile")
    normalized = normalize_doc(
        cas=cas,
        fact_log_root=fact_log_root,
        doc_meta_artifact_id=ingested.doc_meta_artifact_id,
        selected_raw_ref=raw_ref,
    )
    normalized_ref = normalized.normalized_artifact_ref
    if normalized_ref is None:
        raise AssertionError("native normalization omitted its selected profile")
    representation_ref = persist_local_document_representation(
        cas=cas,
        raw_ref=raw_ref,
        doc_meta_ref=ArtifactRef(
            artifact_id=normalized.doc_meta_artifact_id,
            kind="fabric.world.doc_meta",
            media_type="application/json",
        ),
        source_event_ref=ArtifactRef(
            artifact_id=ingested.world_event_artifact_id,
            kind="fabric.world.event",
            media_type="application/json",
        ),
        normalized_ref=normalized_ref,
    )
    return representation_ref, normalized.doc_source_id


def _issue_current_local_read(
    *,
    request: SourceUseRequest,
    rights: SourceRightsJournal,
    key: Ed25519PrivateKey,
    holder: SourceHolder,
    recipient: SourceRecipient,
    expired: bool = False,
) -> None:
    now = datetime.now(UTC)
    issued_at = now - timedelta(minutes=3 if expired else 1)
    effective_at = now - timedelta(minutes=2 if expired else 0, seconds=1)
    expires_at = now - timedelta(minutes=1) if expired else now + timedelta(hours=1)
    grant = SourceUseGrant(
        **request.model_dump(mode="python"),
        holder=holder,
        recipient=recipient,
        effects=("read", "derive", "release"),
        rights_revision=1,
        legal_profile="isolated-test-fixture",
        storage_profile="temporary-cas",
        issued_at=issued_at,
        effective_at=effective_at,
        expires_at=expires_at,
    )
    rights.issue(
        SignedSourceUseGrant(
            grant=grant,
            signature=key.sign(grant.signature_payload()).hex(),
        )
    )


def _selection(
    request: SourceUseRequest,
    representation_ref: ArtifactRef,
) -> ContextSelection:
    offset = _TEXT.index(_QUOTE)
    return ContextSelection(
        case_id="local-context-case",
        case_edition="edition-r01",
        task_role="local-factual-projection",
        audience="reviewer",
        question="What does the selected source state?",
        max_context_chars=500,
        sources=(
            ContextSourceSelection(
                request=request,
                representation_ref=representation_ref,
                span=DocumentSpan(
                    locator=FragmentLocator(
                        anchor_kind=AnchorKind.PARAGRAPH,
                        offset_start=offset,
                        offset_end=offset + len(_QUOTE),
                    ),
                    quote=_QUOTE,
                ),
            ),
        ),
    )


@pytest.mark.integration
def test_local_representation_flows_through_context_selection_without_implicit_model_right(
    tmp_path: Path,
) -> None:
    cas = FileSystemCAS(tmp_path / "cas")
    with tenant_scope(None, tenant_id="local-tenant", cell_id="local-cell"):
        representation_ref, source_id = _local_document(
            cas=cas,
            fact_log_root=tmp_path / "facts-a",
            canonical_url=_URL_A,
        )
    assert representation_ref.kind == "fabric.doc.local_representation"
    assert len(_TEXT.encode("utf-8")) == 258
    representation = load_core_json_artifact(cas, representation_ref)
    assert "transport" not in representation
    assert representation["canonical_url"] == _URL_A
    meta_ref = ArtifactRef.model_validate(representation["doc_meta_ref"])
    meta = load_core_json_artifact(cas, meta_ref)
    assert meta["props"]["title"] == (
        "Universal Service Monitoring Report 2025 (DOC-418505A1), p. 5 — "
        "PolicyOS local fact-only projection"
    )
    assert meta["props"]["publisher"] == "PolicyOS local fact-projection test author"
    assert representation["raw_ref"]["artifact_id"] == f"sha256:{_RAW_SHA256}"

    holder = SourceHolder(
        issuer_id="local-test-holder",
        tenant_id="holder-tenant",
        cell_id="holder-cell",
    )
    recipient = SourceRecipient(tenant_id="reader-tenant", cell_id="reader-cell", subject="reader")
    scope = AccessScope(
        tenant_id=recipient.tenant_id,
        cell_id=recipient.cell_id,
        principal_type="user",
        user_sub=recipient.subject,
        roles=frozenset({PolicyOSRole.VIEWER}),
        max_pii_tier=PIIAccessLevel.LOW,
        mfa_verified=True,
    )
    key = Ed25519PrivateKey.generate()
    rights = SourceRightsJournal(
        tmp_path / "rights.sqlite3",
        holder_keys={holder: key.public_key().public_bytes_raw()},
    )
    today = date.today()
    request = SourceUseRequest(
        grant_id="local-read",
        source_id=source_id,
        source_sha256=document_representation_sha256(representation_ref),
        purpose="local-factual-projection",
        audience="reviewer",
        window=SourceDateWindow(
            start=today - timedelta(days=1),
            end=today + timedelta(days=1),
        ),
    )
    _issue_current_local_read(
        request=request,
        rights=rights,
        key=key,
        holder=holder,
        recipient=recipient,
    )
    selection = _selection(request, representation_ref)
    assert rights.current_head(request.grant_id).status == "current"

    pack = _assemble_context(
        cas=cas,
        rights=rights,
        scope=scope,
        selection=selection,
        effect="release",
    )
    assert len(pack.citations) == 1
    assert pack.citations[0].quote == _QUOTE
    assert pack.citations[0].source_id == source_id
    assert pack.citations[0].canonical_url == _URL_A
    assert pack.citations[0].source_type == "local_fact_only_derivative"

    with pytest.raises(SourceAccessRefusal, match="source_grant_effect_forbidden"):
        _assemble_context(
            cas=cas,
            rights=rights,
            scope=scope,
            selection=selection,
            effect="model",
        )
    with pytest.raises(SourceAccessRefusal, match="source_grant_recipient_mismatch"):
        _assemble_context(
            cas=cas,
            rights=rights,
            scope=replace(scope, tenant_id="different-tenant"),
            selection=selection,
            effect="release",
        )

    expired_request = request.model_copy(update={"grant_id": "local-expired"})
    _issue_current_local_read(
        request=expired_request,
        rights=rights,
        key=key,
        holder=holder,
        recipient=recipient,
        expired=True,
    )
    with pytest.raises(SourceAccessRefusal, match="source_grant_expired"):
        _assemble_context(
            cas=cas,
            rights=rights,
            scope=scope,
            selection=_selection(expired_request, representation_ref),
            effect="release",
        )

    with tenant_scope(None, tenant_id="local-tenant", cell_id="local-cell"):
        swapped_ref, swapped_source_id = _local_document(
            cas=cas,
            fact_log_root=tmp_path / "facts-b",
            canonical_url=_URL_B,
        )
    assert swapped_source_id != source_id
    assert swapped_ref.kind == representation_ref.kind
    original = load_core_json_artifact(cas, representation_ref)
    swapped = load_core_json_artifact(cas, swapped_ref)
    assert original["raw_ref"]["artifact_id"] == swapped["raw_ref"]["artifact_id"]
    assert original["doc_version_id"] == swapped["doc_version_id"]
    with pytest.raises(SourceAccessRefusal, match="document_exact_representation_mismatch"):
        _assemble_context(
            cas=cas,
            rights=rights,
            scope=scope,
            selection=_selection(request, swapped_ref),
            effect="release",
        )
