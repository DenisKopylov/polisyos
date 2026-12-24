"""Facade for exact document capture, normalization, structure, and authorized reading."""

from __future__ import annotations

from polisyos.fabric.ingestion.source_rights import SourceHolder, SourceRecipient

from .chunking import chunk_doc
from .errors import (
    DocNotReadyError,
    DocPipelineError,
    DocUnsupportedMimeError,
    DocValidationError,
)
from .ingestion import ingest_doc_bytes
from .library import (
    AuthorizedDocumentSpan,
    DocumentCaptureResult,
    DocumentRepresentation,
    DocumentSpan,
    DocumentTransport,
    begin_document_capture,
    document_representation_sha256,
    document_role_from_meta,
    persist_http_document,
    read_document_span,
)
from .normalize import normalize_doc
from .structure import structure_doc
from .types import (
    DocChunkOptions,
    DocChunkResult,
    DocIngestOptions,
    DocIngestResult,
    DocNormalizeOptions,
    DocNormalizeResult,
    DocSourceSpec,
    DocStructureOptions,
    DocStructureResult,
    DocumentRole,
)

__all__ = [
    "AuthorizedDocumentSpan",
    "DocChunkOptions",
    "DocChunkResult",
    "DocIngestOptions",
    "DocIngestResult",
    "DocNormalizeOptions",
    "DocNormalizeResult",
    "DocNotReadyError",
    "DocPipelineError",
    "DocSourceSpec",
    "DocStructureOptions",
    "DocStructureResult",
    "DocUnsupportedMimeError",
    "DocValidationError",
    "DocumentCaptureResult",
    "DocumentRepresentation",
    "DocumentRole",
    "DocumentSpan",
    "DocumentTransport",
    "SourceHolder",
    "SourceRecipient",
    "begin_document_capture",
    "chunk_doc",
    "document_representation_sha256",
    "document_role_from_meta",
    "ingest_doc_bytes",
    "normalize_doc",
    "persist_http_document",
    "read_document_span",
    "structure_doc",
]
