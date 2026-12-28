"""Document normalization stage for Fabric claim and legal pipelines.

Normalization decodes raw bytes, chooses a MIME-specific text extractor, applies deterministic
newline/whitespace cleanup, persists a normalized text artifact, updates ``DocMeta.normalized_ref``,
and records a ``NORMALIZE_DOC`` world event.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import asdict
from datetime import UTC, datetime
from typing import TYPE_CHECKING

from polisyos.core.artifacts.ids import ArtifactID
from polisyos.core.artifacts.manifest import (
    ArtifactRef,
    InputRef,
    SchemaInfo,
    input_ref_from_artifact_ref,
)
from polisyos.core.artifacts.store import FileSystemCAS, PutOptions
from polisyos.core.backends import BackendDispatcher, BackendNotAvailableError
from polisyos.core.canon import to_canonical_bytes
from polisyos.fabric.world import (
    append_world_segment_index,
    emit_doc_meta_facts,
    emit_world_event_facts,
    event_world_provenance_v1,
    persist_doc_meta,
    persist_world_event,
    stable_world_provenance_v1,
    validate_doc_meta_ids,
    write_world_fact_segment,
)
from polisyos.ir.world.doc import DocMeta
from polisyos.ir.world.event import (
    EventKind,
    ProvActivity,
    ProvActivityType,
    ProvAgent,
    ProvAgentType,
    WorldEvent,
    WorldObjectRef,
)
from polisyos.ir.world.ids import world_event_id_from_payload

from .backends.pdf import (
    PDF_TEXT_PAGE_LIMIT,
    DocPdfExtractionError,
    PdfExtractionProfile,
    extract_pdf_pages,
    legacy_pdf_resource_profile,
    resolve_pdf_resource_profile,
    verify_pdf_resource_profile,
)
from .backends.text_html import normalize_html_visible_text_v1
from .backends.text_plain import normalize_plain_text_v1
from .errors import DocUnsupportedMimeError, DocValidationError
from .types import DocNormalizeOptions, DocNormalizeResult

if TYPE_CHECKING:
    from pathlib import Path

_NORMALIZED_SCHEMA = SchemaInfo(name="fabric.doc.normalized", version="1.0")
DocTextNormalizer = Callable[[str], str]


def _resolve_text_normalizer(mime: str) -> DocTextNormalizer:
    if mime == "text/html":
        return normalize_html_visible_text_v1
    if mime == "text/plain" or mime.startswith("text/"):
        return normalize_plain_text_v1
    raise BackendNotAvailableError(mime, reason="unsupported mime")


_TEXT_NORMALIZER_DISPATCHER = BackendDispatcher[str, DocTextNormalizer](
    factory=_resolve_text_normalizer
)


def _decode_bytes(raw_bytes: bytes, options: DocNormalizeOptions) -> str:
    for enc in options.encoding_order:
        try:
            return raw_bytes.decode(enc, errors=options.errors)
        except Exception:  # pragma: no cover - exercised via fallback
            pass
    # Deterministic fallback
    try:
        return raw_bytes.decode(options.encoding_order[0], errors="replace")
    except Exception as exc:  # pragma: no cover - defensive
        raise DocValidationError(f"failed to decode bytes: {exc}") from exc


def _normalize_text(text: str, options: DocNormalizeOptions) -> str:
    if options.normalize_newlines:
        text = text.replace("\r\n", "\n").replace("\r", "\n")
    if options.strip_trailing_whitespace:
        lines = text.split("\n")
        lines = [line.rstrip(" \t") for line in lines]
        text = "\n".join(lines)
    if options.collapse_blank_lines:
        lines = text.split("\n")
        collapsed: list[str] = []
        prev_blank = False
        for line in lines:
            blank = line.strip() == ""
            if blank:
                if prev_blank:
                    continue
                prev_blank = True
                collapsed.append("")
            else:
                prev_blank = False
                collapsed.append(line)
        text = "\n".join(collapsed)
    return text


def _normalized_document_payload(
    raw_bytes: bytes,
    mime: str,
    options: DocNormalizeOptions,
    *,
    pdf_profile: PdfExtractionProfile | None = None,
) -> dict[str, object]:
    payload: dict[str, object] = {
        "schema_version": "1.0",
        "algorithm": "normalize_v1",
        "input_mime": mime,
        "options": asdict(options),
    }
    if mime == "application/pdf":
        profile = (
            resolve_pdf_resource_profile()
            if pdf_profile is None
            else verify_pdf_resource_profile(pdf_profile)
        )
        extracted = extract_pdf_pages(raw_bytes, profile=profile)
        if extracted.limit_code:
            raise DocPdfExtractionError(extracted.limit_code)
        pages = [_normalize_text(page, options) for page in extracted.pages]
        page_offsets: list[dict[str, int]] = []
        offset = 0
        for page_number, page in enumerate(pages, start=1):
            page_offsets.append({"page": page_number, "start": offset, "end": offset + len(page)})
            offset += len(page) + 1
        normalized_text = "\n".join(pages)
        if profile.uses_legacy_v1_limits:
            payload.update(
                algorithm="pdf_text_layout_v1",
                parser_version=extracted.parser_version,
                page_limit=PDF_TEXT_PAGE_LIMIT,
                page_offsets=page_offsets,
            )
        else:
            payload.update(
                schema_version="2.0",
                algorithm="pdf_text_layout_v2",
                parser_version=extracted.parser_version,
                page_limit=profile.pages.effective,
                page_offsets=page_offsets,
                resource_profile=profile.model_dump(mode="json"),
            )
    else:
        try:
            normalizer = _TEXT_NORMALIZER_DISPATCHER.resolve(mime)
        except BackendNotAvailableError as exc:
            raise DocUnsupportedMimeError(f"unsupported mime type: {mime}") from exc
        normalized_text = _normalize_text(normalizer(_decode_bytes(raw_bytes, options)), options)
    payload["text"] = normalized_text
    payload["stats"] = {
        "char_count": len(normalized_text),
        "line_count": normalized_text.count("\n") + (1 if normalized_text else 0),
    }
    return payload


def _replay_normalized_document_payload(
    raw_bytes: bytes,
    mime: str,
    options: DocNormalizeOptions,
    persisted_payload: dict[str, object],
) -> dict[str, object]:
    """Replay the exact bound PDF profile, subject to the current host authorization."""
    if mime != "application/pdf":
        return _normalized_document_payload(raw_bytes, mime, options)
    schema_version = persisted_payload.get("schema_version")
    algorithm = persisted_payload.get("algorithm")
    if schema_version == "1.0" and algorithm == "pdf_text_layout_v1":
        profile = verify_pdf_resource_profile(legacy_pdf_resource_profile())
    elif schema_version == "2.0" and algorithm == "pdf_text_layout_v2":
        bound_profile = persisted_payload.get("resource_profile")
        if not isinstance(bound_profile, dict):
            raise DocPdfExtractionError("pdf_resource_profile_missing")
        try:
            profile = PdfExtractionProfile.model_validate_json(to_canonical_bytes(bound_profile))
        except (TypeError, ValueError) as exc:
            raise DocPdfExtractionError("pdf_resource_profile_invalid") from exc
        profile = verify_pdf_resource_profile(profile)
    else:
        raise DocPdfExtractionError("pdf_resource_profile_mismatch")
    return _normalized_document_payload(raw_bytes, mime, options, pdf_profile=profile)


def _normalized_artifact_schema(payload: dict[str, object]) -> SchemaInfo:
    version = payload.get("schema_version")
    if not isinstance(version, str) or version not in {"1.0", "2.0"}:
        raise DocValidationError("normalized_schema_version_invalid")
    return SchemaInfo(name=_NORMALIZED_SCHEMA.name, version=version)


def _load_json_artifact(cas: FileSystemCAS, artifact_id: str) -> dict[str, object]:
    from polisyos.core.artifacts import load_core_json_artifact

    try:
        aid = ArtifactID.model_validate(artifact_id)
        payload: object = load_core_json_artifact(cas, aid)
    except Exception as exc:  # pragma: no cover - defensive
        raise DocValidationError(f"failed to load artifact {artifact_id}: {exc}") from exc
    if not isinstance(payload, dict):
        raise DocValidationError(f"artifact {artifact_id} payload must be a JSON object")
    string_keyed_payload: dict[str, object] = {}
    for key, value in payload.items():
        if not isinstance(key, str):
            raise DocValidationError(f"artifact {artifact_id} object keys must be strings")
        string_keyed_payload[key] = value
    return string_keyed_payload


def _load_doc_meta(cas: FileSystemCAS, artifact_id: str) -> DocMeta:
    payload = _load_json_artifact(cas, artifact_id)
    meta = DocMeta.model_validate(payload)
    validate_doc_meta_ids(meta)
    return meta


def normalize_doc(
    *,
    cas: FileSystemCAS,
    fact_log_root: Path,
    doc_meta_artifact_id: str,
    options: DocNormalizeOptions | None = None,
    selected_raw_ref: ArtifactRef | None = None,
    segment_name: str | None = None,
) -> DocNormalizeResult:
    """Convert a raw document artifact into normalized text and updated ``DocMeta`` metadata.

    Args:
        cas: Artifact store containing the input ``DocMeta`` and raw artifact.
        fact_log_root: Fact-log root for emitted ``DocMeta`` and world-event facts.
        doc_meta_artifact_id: Artifact id of the document metadata row produced by ingest.
        options: Optional decoding order, whitespace policy, and output kind settings.
        selected_raw_ref: Exact raw manifest selected during acquisition, when available.
        segment_name: Optional world segment name.

    Returns:
        Updated document metadata references and the normalized text artifact id.

    Raises:
        DocUnsupportedMimeError: If no text extractor exists for ``DocMeta.mime``.
        DocValidationError: If the raw artifact cannot be decoded or persisted payloads are invalid.
    """
    opts = options or DocNormalizeOptions()

    meta = _load_doc_meta(cas, doc_meta_artifact_id)
    if selected_raw_ref is None:
        raw_id = ArtifactID.model_validate(meta.raw_ref)
        raw_bytes = cas.get_bytes(raw_id)
        inputs = [InputRef(artifact_id=raw_id, role="raw_ref")]
    else:
        if (
            str(selected_raw_ref.artifact_id) != meta.raw_ref
            or selected_raw_ref.media_type != meta.mime
        ):
            raise DocValidationError("selected raw representation does not match document metadata")
        raw_bytes = cas.get_bytes(selected_raw_ref)
        inputs = [input_ref_from_artifact_ref(selected_raw_ref, role="raw_ref")]
    payload = _normalized_document_payload(raw_bytes, meta.mime, opts)

    normalized_ref = cas.put_json(
        payload,
        opts=PutOptions(
            kind=opts.normalized_kind,
            media_type="application/json",
            schema=_normalized_artifact_schema(payload),
            inputs=inputs,
        ),
        return_selected_profile=True,
    )
    normalized_artifact_id = str(normalized_ref.artifact_id)

    meta2 = meta.model_copy(update={"normalized_ref": normalized_artifact_id})
    meta_ref = persist_doc_meta(cas, meta2)
    meta_artifact_id = str(meta_ref.artifact_id)

    now = datetime.now(UTC)
    agent = ProvAgent(
        agent_id="prov.agent.fabric_docs",
        agent_type=ProvAgentType.SYSTEM,
        label="Fabric Docs",
    )
    activity = ProvActivity(
        activity_id="prov.activity.fabric_docs.normalize",
        activity_type=ProvActivityType.NORMALIZE_DOC,
        label="Normalize doc",
        started_at=now,
        ended_at=now,
    )
    inputs_refs = [
        WorldObjectRef(world_id=meta.doc_version_id),
        WorldObjectRef(artifact_id=meta.raw_ref),
    ]
    outputs = [
        WorldObjectRef(artifact_id=normalized_artifact_id),
        WorldObjectRef(artifact_id=meta_artifact_id),
    ]
    event_payload = {
        "event_kind": EventKind.NORMALIZE_DOC,
        "agent": agent,
        "activity": activity,
        "inputs": inputs_refs,
        "outputs": outputs,
        "evidence_ref": None,
        "provenance_ref": None,
    }
    event_id = world_event_id_from_payload(event_payload=event_payload)
    event = WorldEvent(
        event_id=event_id,
        event_kind=EventKind.NORMALIZE_DOC,
        agent=agent,
        activity=activity,
        inputs=inputs_refs,
        outputs=outputs,
        evidence_ref=None,
        provenance_ref=None,
        props={},
    )
    event_ref = persist_world_event(cas, event)
    event_artifact_id = str(event_ref.artifact_id)

    stable_prov = stable_world_provenance_v1()
    event_prov = event_world_provenance_v1(event_id)
    facts = []
    facts.extend(
        emit_doc_meta_facts(
            meta2,
            meta_artifact_id=meta_artifact_id,
            provenance=stable_prov,
        )
    )
    facts.extend(
        emit_world_event_facts(
            event,
            event_artifact_id=event_artifact_id,
            provenance=event_prov,
        )
    )

    manifest = write_world_fact_segment(
        facts,
        fact_log_root=fact_log_root,
        segment_name=segment_name or "doc_normalize",
    )
    append_world_segment_index(manifest, fact_log_root=fact_log_root)

    return DocNormalizeResult(
        doc_source_id=meta2.doc_source_id,
        doc_version_id=meta2.doc_version_id,
        raw_ref=meta2.raw_ref,
        normalized_ref=normalized_artifact_id,
        structure_ref=meta2.structure_ref,
        chunks_ref=meta2.chunks_ref,
        doc_meta_artifact_id=meta_artifact_id,
        world_event_id=event_id,
        world_event_artifact_id=event_artifact_id,
        world_segment_manifest=manifest,
        normalized_artifact_ref=normalized_ref,
    )


__all__ = ["normalize_doc"]
