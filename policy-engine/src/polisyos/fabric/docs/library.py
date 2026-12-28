"""Exact immutable Fabric document representations and source-authorized reading."""

from __future__ import annotations

import sqlite3
from contextlib import closing
from typing import TYPE_CHECKING, Annotated, Literal, cast
from uuid import uuid4

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, model_validator

from polisyos.core.artifacts import (
    ArtifactManifest,
    ArtifactRef,
    PutOptions,
    SchemaInfo,
    artifact_manifest_profile_sha256,
    input_ref_from_artifact_ref,
    load_core_json_artifact,
    read_core_json_artifact_bytes,
)
from polisyos.core.canon import content_hash, to_canonical_bytes
from polisyos.core.security import (
    get_current_cell_id,
    get_current_tenant_id_or_none,
)
from polisyos.fabric.ingestion.source_rights import (
    SourceAccessRefusal,
    SourceHolder,
    SourceRecipient,
)
from polisyos.fabric.world import validate_doc_meta_ids
from polisyos.ir.loading import FragmentLocator
from polisyos.ir.world import DocMeta, EventKind, WorldEvent

from .backends.pdf import DocPdfExtractionError
from .errors import DocPipelineError, DocUnsupportedMimeError, DocValidationError
from .ingestion import ingest_doc_bytes
from .normalize import _replay_normalized_document_payload, normalize_doc
from .types import DOCUMENT_ROLE_VALUES, DocNormalizeOptions, DocumentRole

if TYPE_CHECKING:
    from pathlib import Path

    from polisyos.core.artifacts import FileSystemCAS
    from polisyos.core.security import AccessScope
    from polisyos.fabric.ingestion.source_rights import SourceRightsJournal, SourceUseRequest

    from .types import DocSourceSpec

_REPRESENTATION_KIND = "fabric.doc.http_representation"
_REPRESENTATION_SCHEMA = SchemaInfo(name=_REPRESENTATION_KIND, version="1.0")
_LOCAL_REPRESENTATION_KIND = "fabric.doc.local_representation"
_LOCAL_REPRESENTATION_SCHEMA = SchemaInfo(name=_LOCAL_REPRESENTATION_KIND, version="1.0")


class _DocumentContract(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)


class DocumentTransport(_DocumentContract):
    """Safe response metadata retained by the native pinned HTTP acquisition."""

    protocol: Literal["scholar.pinned_http.v1"] = "scholar.pinned_http.v1"
    requested_url: str
    final_url: str
    redirect_chain: tuple[str, ...]
    status_code: Literal[200]
    content_type: str
    etag: str | None = None
    last_modified: str | None = None
    retrieved_at: AwareDatetime
    byte_size: int = Field(ge=0)
    max_bytes: int = Field(gt=0)


class DocumentRepresentation(_DocumentContract):
    """Exact HTTP receipt bound to the original bytes, metadata, and extracted text."""

    schema_version: Literal["fabric.doc.http-representation.v1"] = (
        "fabric.doc.http-representation.v1"
    )
    canonical_url: str
    doc_source_id: str
    doc_version_id: str
    transport: DocumentTransport
    raw_ref: ArtifactRef
    doc_meta_ref: ArtifactRef
    fetch_event_ref: ArtifactRef
    normalized_ref: ArtifactRef | None
    format_error: str | None

    @model_validator(mode="after")
    def _complete_or_limited(self) -> DocumentRepresentation:
        if (self.normalized_ref is None) == (self.format_error is None):
            raise ValueError("document_format_disposition_invalid")
        return self

    def input_refs(self) -> dict[str, ArtifactRef]:
        """Return the payload-bound lineage roles for exact manifest verification."""
        refs = {
            "raw": self.raw_ref,
            "metadata": self.doc_meta_ref,
            "fetch_event": self.fetch_event_ref,
        }
        if self.normalized_ref is not None:
            refs["normalized"] = self.normalized_ref
        return refs


class LocalDocumentRepresentation(_DocumentContract):
    """Exact local bytes, source metadata, ingest event, and normalized text."""

    schema_version: Literal["fabric.doc.local-representation.v1"] = (
        "fabric.doc.local-representation.v1"
    )
    canonical_url: str
    doc_source_id: str
    doc_version_id: str
    raw_ref: ArtifactRef
    doc_meta_ref: ArtifactRef
    source_event_ref: ArtifactRef
    normalized_ref: ArtifactRef

    def input_refs(self) -> dict[str, ArtifactRef]:
        """Return the payload-bound local lineage roles."""
        return {
            "raw": self.raw_ref,
            "metadata": self.doc_meta_ref,
            "source_event": self.source_event_ref,
            "normalized": self.normalized_ref,
        }


class DocumentCaptureResult(_DocumentContract):
    """Produce an exact representation and its independent extraction/frontier outcomes."""

    representation_ref: ArtifactRef
    representation: DocumentRepresentation
    status: Literal["complete", "limited"]
    publication: Literal["current", "superseded"]


class DocumentSpan(_DocumentContract):
    """Quote selection in normalized text, with exact offsets and optional PDF page."""

    locator: FragmentLocator
    quote: Annotated[str, Field(min_length=1, max_length=16_384)]


class AuthorizedDocumentSpan(DocumentSpan):
    """Verified source text and provenance under the current exact-use grant."""

    context: str
    representation_ref: ArtifactRef
    doc_source_id: str
    doc_version_id: str
    raw_sha256: str
    grant_event_sha256: str
    holder: SourceHolder
    recipient: SourceRecipient
    purpose: str
    audience: str
    canonical_url: str
    source_type: str | None
    publisher: str | None
    document_role: DocumentRole | None
    document_role_authority: Literal["source_annotation_only"] = "source_annotation_only"


def document_role_from_meta(meta: DocMeta) -> DocumentRole | None:
    """Return the validated source-declared role; it never grants legal authority."""
    value = meta.props.get("document_role")
    if value is None:
        return None
    if type(value) is not str or value not in DOCUMENT_ROLE_VALUES:
        raise SourceAccessRefusal("document_role_invalid")
    return cast("DocumentRole", value)


def document_representation_sha256(ref: ArtifactRef) -> str:
    """Compute the exact source-use subject, including its kind and selected profile."""
    if (
        ref.kind not in {_REPRESENTATION_KIND, _LOCAL_REPRESENTATION_KIND}
        or ref.media_type != "application/json"
        or ref.manifest_profile_sha256 is None
    ):
        raise SourceAccessRefusal("document_representation_profile_required")
    return content_hash(to_canonical_bytes(ref.model_dump(mode="json")), prefix=True)


def _exact_ref(cas: FileSystemCAS, ref: ArtifactRef) -> ArtifactRef:
    if ref.manifest_profile_sha256 is not None:
        return ref
    manifest = cas.get_manifest(ref)
    return ref.model_copy(
        update={"manifest_profile_sha256": artifact_manifest_profile_sha256(manifest)}
    )


def _frontier_key(url: str) -> str:
    return content_hash(
        to_canonical_bytes([get_current_tenant_id_or_none(), get_current_cell_id(), url])
    )


def _frontier_db(cas: FileSystemCAS) -> sqlite3.Connection:
    db = sqlite3.connect(cas.root / "document-capture-frontier.sqlite3", timeout=5)
    db.execute(
        "CREATE TABLE IF NOT EXISTS document_frontier "
        "(source TEXT PRIMARY KEY, attempt TEXT NOT NULL, head TEXT)"
    )
    return db


def begin_document_capture(cas: FileSystemCAS, canonical_url: str) -> str:
    """Reserve the source's next attempt before network I/O so a slow writer cannot win."""
    attempt = uuid4().hex
    with closing(_frontier_db(cas)) as db, db:
        db.execute(
            "INSERT INTO document_frontier(source, attempt) VALUES (?, ?) "
            "ON CONFLICT(source) DO UPDATE SET attempt = excluded.attempt",
            (_frontier_key(canonical_url), attempt),
        )
    return attempt


def _publish_capture(
    cas: FileSystemCAS, canonical_url: str, attempt: str, ref: ArtifactRef
) -> Literal["current", "superseded"]:
    with closing(_frontier_db(cas)) as db, db:
        cursor = db.execute(
            "UPDATE document_frontier SET head = ? WHERE source = ? AND attempt = ?",
            (ref.model_dump_json(), _frontier_key(canonical_url), attempt),
        )
        return "current" if cursor.rowcount == 1 else "superseded"


def current_document_ref(cas: FileSystemCAS, canonical_url: str) -> ArtifactRef | None:
    """Read the exact current representation reference for this tenant and source."""
    with closing(_frontier_db(cas)) as db:
        row = db.execute(
            "SELECT head FROM document_frontier WHERE source = ?",
            (_frontier_key(canonical_url),),
        ).fetchone()
    return ArtifactRef.model_validate_json(row[0]) if row and row[0] is not None else None


def persist_http_document(
    *,
    cas: FileSystemCAS,
    fact_log_root: Path,
    source: DocSourceSpec,
    mime: str,
    raw_bytes: bytes,
    transport: DocumentTransport,
    attempt: str,
) -> DocumentCaptureResult:
    """Materialize the native response and atomically publish its exact current reference."""
    if not (
        source.canonical_url
        and source.retrieved_at == transport.retrieved_at
        and len(raw_bytes) == transport.byte_size <= transport.max_bytes
    ):
        raise DocValidationError("document_transport_receipt_mismatch")
    ingest = ingest_doc_bytes(
        cas=cas,
        fact_log_root=fact_log_root,
        source=source,
        raw_bytes=raw_bytes,
        mime=mime,
        segment_name=f"native_doc_ingest_{attempt}",
    )
    raw_ref = ingest.raw_artifact_ref
    if raw_ref is None:
        raise DocValidationError("document_raw_profile_missing")
    normalized_ref = None
    format_error = None
    meta_id = ingest.doc_meta_artifact_id
    try:
        normalized = normalize_doc(
            cas=cas,
            fact_log_root=fact_log_root,
            doc_meta_artifact_id=meta_id,
            selected_raw_ref=raw_ref,
            segment_name=f"native_doc_normalize_{attempt}",
        )
    except DocPdfExtractionError as exc:
        format_error = exc.reason
    except DocUnsupportedMimeError:
        format_error = "document_mime_unsupported"
    else:
        normalized_ref = normalized.normalized_artifact_ref
        meta_id = normalized.doc_meta_artifact_id
    meta_ref = _exact_ref(
        cas,
        ArtifactRef(
            artifact_id=meta_id, kind="fabric.world.doc_meta", media_type="application/json"
        ),
    )
    event_ref = _exact_ref(
        cas,
        ArtifactRef(
            artifact_id=ingest.world_event_artifact_id,
            kind="fabric.world.event",
            media_type="application/json",
        ),
    )
    representation = DocumentRepresentation(
        canonical_url=source.canonical_url,
        doc_source_id=ingest.doc_source_id,
        doc_version_id=ingest.doc_version_id,
        transport=transport,
        raw_ref=raw_ref,
        doc_meta_ref=meta_ref,
        fetch_event_ref=event_ref,
        normalized_ref=normalized_ref,
        format_error=format_error,
    )
    ref = cas.put_json(
        representation.model_dump(mode="json"),
        PutOptions(
            kind=_REPRESENTATION_KIND,
            media_type="application/json",
            schema=_REPRESENTATION_SCHEMA,
            inputs=[
                input_ref_from_artifact_ref(member, role=role)
                for role, member in representation.input_refs().items()
            ],
        ),
        return_selected_profile=True,
    )
    return DocumentCaptureResult(
        representation_ref=ref,
        representation=representation,
        status="limited" if format_error else "complete",
        publication=_publish_capture(cas, source.canonical_url, attempt, ref),
    )


def _replay_normalized_member(
    cas: FileSystemCAS,
    ref: ArtifactRef,
    raw: bytes,
    mime: str,
    manifest: ArtifactManifest,
) -> dict[str, object]:
    """Recompute normalized text from its stored profile and exact raw input."""
    if ref.kind != "fabric.doc.normalized" or ref.media_type != "application/json":
        raise SourceAccessRefusal("document_text_member_kind_mismatch")
    persisted = load_core_json_artifact(cas, ref)
    if not isinstance(persisted, dict):
        raise SourceAccessRefusal("document_text_payload_invalid")
    version = persisted.get("schema_version")
    if not isinstance(version, str) or manifest.artifact_schema != SchemaInfo(
        name=ref.kind, version=version
    ):
        raise SourceAccessRefusal("document_text_schema_binding_mismatch")
    try:
        normalized = _replay_normalized_document_payload(
            raw, mime, DocNormalizeOptions(), persisted
        )
    except DocPdfExtractionError as exc:
        raise SourceAccessRefusal(exc.reason) from exc
    if to_canonical_bytes(normalized) != read_core_json_artifact_bytes(cas, ref):
        raise SourceAccessRefusal("document_extraction_replay_mismatch")
    return normalized


def _validate_local_document_members(
    cas: FileSystemCAS,
    rep: LocalDocumentRepresentation,
    source_id: str,
) -> tuple[DocMeta, dict[str, object]]:
    """Reopen and validate exact local lineage without inventing HTTP transport."""
    try:
        if (
            rep.raw_ref.kind != "fabric.doc.raw"
            or rep.doc_meta_ref.kind != "fabric.world.doc_meta"
            or rep.source_event_ref.kind != "fabric.world.event"
            or rep.normalized_ref.kind != "fabric.doc.normalized"
            or any(
                ref.media_type != "application/json"
                for ref in (
                    rep.doc_meta_ref,
                    rep.source_event_ref,
                    rep.normalized_ref,
                )
            )
        ):
            raise SourceAccessRefusal("local_document_member_kind_mismatch")
        meta = DocMeta.model_validate(load_core_json_artifact(cas, rep.doc_meta_ref))
        validate_doc_meta_ids(meta)
        raw = cas.get_bytes(rep.raw_ref)
        if (
            rep.doc_source_id != source_id
            or meta.doc_source_id != rep.doc_source_id
            or meta.doc_version_id != rep.doc_version_id
            or meta.canonical_url != rep.canonical_url
            or meta.official_id is not None
            or meta.raw_ref != str(rep.raw_ref.artifact_id)
            or meta.normalized_ref != str(rep.normalized_ref.artifact_id)
            or meta.mime != rep.raw_ref.media_type
        ):
            raise SourceAccessRefusal("document_metadata_binding_mismatch")
        source_event = WorldEvent.model_validate(load_core_json_artifact(cas, rep.source_event_ref))
        if (
            source_event.event_kind != EventKind.FETCH_DOC
            or rep.doc_source_id not in {item.world_id for item in source_event.outputs}
            or rep.doc_version_id not in {item.world_id for item in source_event.outputs}
            or str(rep.raw_ref.artifact_id)
            not in {item.artifact_id for item in source_event.outputs}
        ):
            raise SourceAccessRefusal("document_fetch_provenance_mismatch")
        normalized_manifest = cas.get_manifest(rep.normalized_ref)
        if normalized_manifest.inputs != [input_ref_from_artifact_ref(rep.raw_ref, role="raw_ref")]:
            raise SourceAccessRefusal("document_text_source_binding_mismatch")
        normalized = _replay_normalized_member(
            cas, rep.normalized_ref, raw, meta.mime, normalized_manifest
        )
    except SourceAccessRefusal:
        raise
    except (DocPipelineError, OSError, ValueError) as exc:
        raise SourceAccessRefusal("document_representation_unavailable") from exc
    return meta, normalized


def persist_local_document_representation(
    *,
    cas: FileSystemCAS,
    raw_ref: ArtifactRef,
    doc_meta_ref: ArtifactRef,
    source_event_ref: ArtifactRef,
    normalized_ref: ArtifactRef,
) -> ArtifactRef:
    """Persist exact native local document lineage for the shared authorized span reader."""
    raw = _exact_ref(cas, raw_ref)
    metadata = _exact_ref(cas, doc_meta_ref)
    source_event = _exact_ref(cas, source_event_ref)
    normalized = _exact_ref(cas, normalized_ref)
    refs = (raw, metadata, source_event, normalized)
    if (
        raw.kind != "fabric.doc.raw"
        or metadata.kind != "fabric.world.doc_meta"
        or source_event.kind != "fabric.world.event"
        or normalized.kind != "fabric.doc.normalized"
        or any(ref.media_type != "application/json" for ref in refs[1:])
    ):
        raise SourceAccessRefusal("local_document_member_kind_mismatch")
    try:
        meta = DocMeta.model_validate(load_core_json_artifact(cas, metadata))
        if meta.canonical_url is None or meta.official_id is not None:
            raise SourceAccessRefusal("local_document_public_url_required")
        rep = LocalDocumentRepresentation(
            canonical_url=meta.canonical_url,
            doc_source_id=meta.doc_source_id,
            doc_version_id=meta.doc_version_id,
            raw_ref=raw,
            doc_meta_ref=metadata,
            source_event_ref=source_event,
            normalized_ref=normalized,
        )
        _validate_local_document_members(cas, rep, rep.doc_source_id)
        result = cas.put_json(
            rep.model_dump(mode="json"),
            PutOptions(
                kind=_LOCAL_REPRESENTATION_KIND,
                media_type="application/json",
                schema=_LOCAL_REPRESENTATION_SCHEMA,
                inputs=[
                    input_ref_from_artifact_ref(member, role=role)
                    for role, member in rep.input_refs().items()
                ],
            ),
            return_selected_profile=True,
        )
    except SourceAccessRefusal:
        raise
    except (DocPipelineError, OSError, ValueError) as exc:
        raise SourceAccessRefusal("local_document_representation_unavailable") from exc
    return result


def _read_document(
    cas: FileSystemCAS, ref: ArtifactRef, source_id: str
) -> tuple[DocumentRepresentation | LocalDocumentRepresentation, DocMeta, dict[str, object]]:
    try:
        if ref.kind == _REPRESENTATION_KIND:
            rep: DocumentRepresentation | LocalDocumentRepresentation = (
                DocumentRepresentation.model_validate_json(read_core_json_artifact_bytes(cas, ref))
            )
            schema = _REPRESENTATION_SCHEMA
        elif ref.kind == _LOCAL_REPRESENTATION_KIND:
            rep = LocalDocumentRepresentation.model_validate_json(
                read_core_json_artifact_bytes(cas, ref)
            )
            schema = _LOCAL_REPRESENTATION_SCHEMA
        else:
            raise SourceAccessRefusal("document_representation_kind_unsupported")
        manifest = cas.get_manifest(ref)
        expected_inputs = {
            role: input_ref_from_artifact_ref(member, role=role)
            for role, member in rep.input_refs().items()
        }
        if (
            manifest.artifact_schema != schema
            or len(manifest.inputs or ()) != len(expected_inputs)
            or {entry.role: entry for entry in manifest.inputs or ()} != expected_inputs
            or rep.doc_source_id != source_id
        ):
            raise SourceAccessRefusal("document_representation_binding_mismatch")
        if isinstance(rep, LocalDocumentRepresentation):
            meta, normalized = _validate_local_document_members(cas, rep, source_id)
            return rep, meta, normalized
        if rep.format_error or rep.normalized_ref is None:
            raise SourceAccessRefusal(rep.format_error or "document_format_unknown")
        meta = DocMeta.model_validate(load_core_json_artifact(cas, rep.doc_meta_ref))
        validate_doc_meta_ids(meta)
        raw = cas.get_bytes(rep.raw_ref)
        if (
            (meta.doc_source_id, meta.doc_version_id) != (rep.doc_source_id, rep.doc_version_id)
            or meta.canonical_url != rep.canonical_url
            or meta.raw_ref != str(rep.raw_ref.artifact_id)
            or meta.normalized_ref != str(rep.normalized_ref.artifact_id)
            or meta.mime != rep.raw_ref.media_type
            or meta.mime != rep.transport.content_type.split(";", 1)[0].strip().lower()
            or meta.retrieved_at != rep.transport.retrieved_at
            or len(raw) != rep.transport.byte_size
        ):
            raise SourceAccessRefusal("document_metadata_binding_mismatch")
        fetch_event = WorldEvent.model_validate(load_core_json_artifact(cas, rep.fetch_event_ref))
        if (
            fetch_event.event_kind != EventKind.FETCH_DOC
            or rep.doc_source_id not in {item.world_id for item in fetch_event.outputs}
            or rep.doc_version_id not in {item.world_id for item in fetch_event.outputs}
            or str(rep.raw_ref.artifact_id)
            not in {item.artifact_id for item in fetch_event.outputs}
        ):
            raise SourceAccessRefusal("document_fetch_provenance_mismatch")
        normalized_manifest = cas.get_manifest(rep.normalized_ref)
        if normalized_manifest.inputs != [input_ref_from_artifact_ref(rep.raw_ref, role="raw_ref")]:
            raise SourceAccessRefusal("document_text_source_binding_mismatch")
        normalized = _replay_normalized_member(
            cas, rep.normalized_ref, raw, meta.mime, normalized_manifest
        )
    except SourceAccessRefusal:
        raise
    except (DocPipelineError, OSError, ValueError) as exc:
        raise SourceAccessRefusal("document_representation_unavailable") from exc
    return rep, meta, normalized


def _span_text(normalized: dict[str, object], span: DocumentSpan) -> str:
    locator = span.locator
    text = normalized.get("text")
    start, end = locator.offset_start, locator.offset_end
    if (
        not isinstance(text, str)
        or start is None
        or end is None
        or not 0 <= start < end <= len(text)
        or text[start:end] != span.quote
    ):
        raise SourceAccessRefusal("document_quote_mismatch")
    pages = normalized.get("page_offsets")
    if not isinstance(pages, list):
        if locator.page_start is not None or locator.anchor_path is not None:
            raise SourceAccessRefusal("document_area_mismatch")
        return text
    if (
        locator.page_start is None
        or locator.page_start != locator.page_end
        or not 1 <= locator.page_start <= len(pages)
        or locator.anchor_path is not None
    ):
        raise SourceAccessRefusal("document_page_required")
    page = pages[locator.page_start - 1]
    if not page["start"] <= start < end <= page["end"]:
        raise SourceAccessRefusal("document_page_mismatch")
    return text[page["start"] : page["end"]]


def read_document_span(
    *,
    cas: FileSystemCAS,
    rights: SourceRightsJournal,
    scope: AccessScope,
    request: SourceUseRequest,
    representation_ref: ArtifactRef,
    span: DocumentSpan,
    effect: Literal["release", "model"] = "release",
) -> AuthorizedDocumentSpan:
    """Verify the retained raw document, then release only its authorized exact selection."""
    ref = ArtifactRef.model_validate_json(representation_ref.model_dump_json())
    selection = DocumentSpan.model_validate_json(span.model_dump_json())
    if effect not in ("release", "model"):
        raise SourceAccessRefusal("document_use_effect_invalid")
    with rights.admit(scope, request, ("read", "derive", effect)) as head:
        if request.source_sha256 != document_representation_sha256(ref):
            raise SourceAccessRefusal("document_exact_representation_mismatch")
        rep, meta, normalized = _read_document(cas, ref, request.source_id)
        context = _span_text(normalized, selection)
        return AuthorizedDocumentSpan(
            locator=selection.locator,
            quote=selection.quote,
            context=context,
            representation_ref=ref,
            doc_source_id=rep.doc_source_id,
            doc_version_id=rep.doc_version_id,
            raw_sha256=str(rep.raw_ref.artifact_id),
            grant_event_sha256=head.grant_event_sha256,
            holder=head.grant.holder,
            recipient=head.grant.recipient,
            purpose=head.grant.purpose,
            audience=head.grant.audience,
            canonical_url=rep.canonical_url,
            source_type=meta.props.get("source_type"),
            publisher=meta.props.get("publisher"),
            document_role=document_role_from_meta(meta),
        )
