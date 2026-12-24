"""Fetches URL-backed Scholar seed sources into the normalized acquire payload shape."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime
from typing import TYPE_CHECKING, cast
from urllib.error import HTTPError, URLError

from polisyos.fabric.docs import (
    DocSourceSpec,
    DocumentRole,
    DocumentTransport,
    begin_document_capture,
    persist_http_document,
)
from polisyos.scholar.discover.transport import (
    RawFetchResult,
    RawFetchSizeError,
    _fetch_raw_with_target,
    _UnsupportedProxyRouteError,
)
from polisyos.scholar.orchestrator.errors import ScholarAcquireError, ScholarValidationError
from polisyos.scholar.orchestrator.types import AcquireResult
from polisyos.scholar.search.models import SearchConstraints
from polisyos.scholar.search.security import _resolve_fetch_target, validate_content_type

if TYPE_CHECKING:
    from pathlib import Path

    from polisyos.core.artifacts import FileSystemCAS
    from polisyos.core.contracts.scholar import SourceSpec
    from polisyos.fabric.docs import DocumentCaptureResult


def _doc_source_from_source(source: SourceSpec, *, canonical_url: str) -> DocSourceSpec:
    props = source.props
    return DocSourceSpec(
        canonical_url=canonical_url,
        official_id=None,
        source_locator=None,
        license=source.license,
        jurisdiction=props.get("jurisdiction"),
        language=props.get("language"),
        source_type=props.get("source_type"),
        title=props.get("title"),
        publisher=props.get("publisher"),
        document_role=cast("DocumentRole | None", props.get("document_role")),
    )


def _extract_mime(content_type: str | None, fallback: str | None) -> str:
    if content_type:
        return content_type.split(";", 1)[0].strip() or "application/octet-stream"
    if fallback:
        return fallback.strip()
    return "application/octet-stream"


def _has_complete_identity_body(response: RawFetchResult, max_bytes: int | None) -> bool:
    if max_bytes is None or max_bytes < 1 or response.status_code != 200:
        return False
    headers = {key.lower(): value for key, value in response.headers.items()}
    if (
        "content-range" in headers
        or headers.get("content-encoding", "identity").lower() != "identity"
    ):
        return False
    if response.transfer_encodings:
        return (
            tuple(value.lower() for value in response.transfer_encodings) == ("chunked",)
            and not response.content_lengths
        )
    if not response.content_lengths:
        return True
    (length, *duplicate) = response.content_lengths
    return (
        not duplicate
        and length.isascii()
        and length.isdecimal()
        and (length.lstrip("0") or "0") == str(len(response.raw_bytes))
    )


def fetch_url(
    source: SourceSpec,
    *,
    timeout_s: float,
    user_agent: str,
    max_bytes: int | None,
    constraints: SearchConstraints | None = None,
) -> AcquireResult:
    """Download a URL seed source, enforce byte limits, and return an ``AcquireResult``."""
    if source.kind != "url":
        raise ScholarValidationError(
            "fetch_url expects kind=url",
            stage="acquire",
            source_identity=source.canonical_url,
        )

    request_url = source.url or source.canonical_url
    canonical_url = source.canonical_url or source.url
    if not request_url or not canonical_url:
        raise ScholarValidationError(
            "url source requires canonical_url/url",
            stage="acquire",
            source_identity=source.canonical_url,
        )

    fetch_constraints = constraints or SearchConstraints()
    try:
        resolved_target = _resolve_fetch_target(request_url, fetch_constraints)
    except ValueError as exc:
        raise ScholarAcquireError(
            f"blocked URL fetch: {exc}",
            source_identity=canonical_url,
            details={"url": request_url},
        ) from exc

    try:
        raw = _fetch_raw_with_target(
            request_url,
            constraints=fetch_constraints,
            timeout_s=timeout_s,
            user_agent=user_agent,
            max_bytes=max_bytes,
            target=resolved_target,
        )
        raw_bytes = raw.raw_bytes
        content_type = raw.content_type
    except RawFetchSizeError as exc:
        raise ScholarAcquireError(
            "URL payload exceeds max_bytes_per_doc",
            source_identity=canonical_url,
            details={"bytes": exc.observed_bytes, "max_bytes": exc.max_bytes},
        ) from exc
    except _UnsupportedProxyRouteError as exc:
        raise ScholarAcquireError(
            "URL fetch refused: unsupported proxy route",
            source_identity=canonical_url,
            details={"url": request_url, "route": "proxy_unsupported"},
        ) from exc
    except HTTPError as exc:
        raise ScholarAcquireError(
            f"HTTP error while fetching URL: {exc.code}",
            source_identity=canonical_url,
            details={"status": exc.code, "url": request_url},
        ) from exc
    except URLError as exc:
        raise ScholarAcquireError(
            f"URL fetch failed: {exc}",
            source_identity=canonical_url,
            details={"url": request_url},
        ) from exc
    except ValueError as exc:
        raise ScholarAcquireError(
            f"blocked URL fetch: {exc}",
            source_identity=canonical_url,
            details={"url": request_url},
        ) from exc

    try:
        mime = validate_content_type(
            _extract_mime(content_type, source.mime_hint),
            constraints or SearchConstraints(),
        )
    except ValueError as exc:
        raise ScholarAcquireError(
            f"blocked content type: {exc}",
            source_identity=canonical_url,
            details={"url": request_url, "content_type": content_type},
        ) from exc
    doc_source = _doc_source_from_source(source, canonical_url=canonical_url)
    transport = None
    headers = {key.lower(): value for key, value in raw.headers.items()}
    if max_bytes is not None and _has_complete_identity_body(raw, max_bytes):
        retrieved_at = datetime.now(UTC)
        transport = DocumentTransport(
            requested_url=request_url,
            final_url=raw.final_url,
            redirect_chain=tuple(raw.redirect_chain),
            status_code=200,
            content_type=content_type,
            etag=headers.get("etag"),
            last_modified=headers.get("last-modified"),
            retrieved_at=retrieved_at,
            byte_size=len(raw_bytes),
            max_bytes=max_bytes,
        )
        doc_source = replace(doc_source, retrieved_at=retrieved_at)
    return AcquireResult(
        source=source,
        source_identity=canonical_url,
        raw_bytes=raw_bytes,
        mime=mime,
        doc_source=doc_source,
        transport=transport,
    )


def capture_url_document(
    source: SourceSpec,
    *,
    cas: FileSystemCAS,
    fact_log_root: Path,
    timeout_s: float,
    user_agent: str,
    max_bytes: int,
    constraints: SearchConstraints | None = None,
) -> DocumentCaptureResult:
    """Capture an authorized configured URL through Scholar transport and Fabric custody."""
    canonical_url = source.canonical_url
    if source.kind != "url" or not canonical_url or max_bytes < 1:
        raise ScholarValidationError(
            "exact capture requires a canonical URL and positive byte limit",
            stage="acquire",
        )
    attempt = begin_document_capture(cas, canonical_url)
    acquired = fetch_url(
        source,
        timeout_s=timeout_s,
        user_agent=user_agent,
        max_bytes=max_bytes,
        constraints=constraints,
    )
    if acquired.transport is None:
        raise ScholarAcquireError(
            "URL response does not establish a complete identity representation",
            source_identity=canonical_url,
        )
    return persist_http_document(
        cas=cas,
        fact_log_root=fact_log_root,
        source=acquired.doc_source,
        mime=acquired.mime,
        raw_bytes=acquired.raw_bytes,
        transport=acquired.transport,
        attempt=attempt,
    )


__all__ = ["capture_url_document", "fetch_url"]
