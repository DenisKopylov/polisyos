"""Bounded extraction of digitally encoded PDF text with stable page boundaries."""

from __future__ import annotations

import os
from dataclasses import dataclass
from io import BytesIO
from typing import Literal, Self

from pydantic import BaseModel, ConfigDict, model_validator
from pypdf import PdfReader, __version__
from pypdf.errors import PyPdfError

from polisyos.core.contracts import ResolvedLimit, resolve_limit, verify_limit

from ..errors import DocValidationError

PDF_TEXT_PAGE_LIMIT = 25
PDF_TEXT_CHARACTER_LIMIT = 1_000_000
PDF_TEXT_PAGE_LIMIT_ENV = "POLISYOS_FABRIC_PDF_MAX_PAGES"
PDF_TEXT_CHARACTER_LIMIT_ENV = "POLISYOS_FABRIC_PDF_MAX_TEXT_CHARACTERS"
PDF_RESOURCE_PROFILE_VERSION = "fabric.pdf.text_extraction.v2"
PDF_RESOURCE_PROFILE_SCHEMA = "fabric.pdf.extraction-profile.v1"

_PDF_RESOURCE_OPERATION = "fabric_pdf_text_extraction"
_PDF_RESOURCE_OWNER = "pdf_host_operator"
PdfLimitCode = Literal["pdf_page_limit", "pdf_page_without_text", "pdf_text_limit"]


class DocPdfExtractionError(DocValidationError):
    """The digital-text PDF profile could not extract a reliable document."""

    def __init__(self, reason: str) -> None:
        self.reason = reason
        super().__init__(reason)


class PdfExtractionProfile(BaseModel):
    """Versioned, owner-resolved resource ceilings for a complete PDF extraction."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    schema_version: Literal["fabric.pdf.extraction-profile.v1"] = PDF_RESOURCE_PROFILE_SCHEMA
    pages: ResolvedLimit
    characters: ResolvedLimit

    @model_validator(mode="after")
    def _check_dimensions(self) -> Self:
        for record, unit in ((self.pages, "pages"), (self.characters, "characters")):
            if (
                record.operation != _PDF_RESOURCE_OPERATION
                or record.unit != unit
                or record.profile_version != PDF_RESOURCE_PROFILE_VERSION
                or record.reason != "bounded"
                or record.effective is None
                or record.effective < 1
            ):
                raise ValueError("PDF resource profile dimension is invalid")
        return self

    @property
    def uses_legacy_v1_limits(self) -> bool:
        """Return whether this profile is byte-compatible with the historical PDF v1 path."""
        return (
            self.pages.effective == PDF_TEXT_PAGE_LIMIT
            and self.characters.effective == PDF_TEXT_CHARACTER_LIMIT
        )


@dataclass(frozen=True, slots=True)
class PdfTextExtraction:
    """Bounded digital-text pages in their original order."""

    pages: tuple[str, ...]
    page_count: int
    limit_code: PdfLimitCode | None
    parser_version: str


def _read_host_limit(environment_name: str, default: int) -> int:
    raw = os.environ.get(environment_name)
    if raw is None:
        return default
    if not raw or not raw.isascii() or not raw.isdecimal():
        raise DocPdfExtractionError("pdf_resource_profile_invalid")
    try:
        value = int(raw, 10)
    except ValueError as exc:
        raise DocPdfExtractionError("pdf_resource_profile_invalid") from exc
    if value < 1:
        raise DocPdfExtractionError("pdf_resource_profile_invalid")
    return value


def _resolved_dimension(*, unit: str, operator_limit: int) -> ResolvedLimit:
    return resolve_limit(
        operation=_PDF_RESOURCE_OPERATION,
        unit=unit,
        constraints={_PDF_RESOURCE_OWNER: operator_limit},
        profile_version=PDF_RESOURCE_PROFILE_VERSION,
    )


def _profile_from_host_limits(*, page_limit: int, character_limit: int) -> PdfExtractionProfile:
    return PdfExtractionProfile(
        pages=_resolved_dimension(unit="pages", operator_limit=page_limit),
        characters=_resolved_dimension(unit="characters", operator_limit=character_limit),
    )


def resolve_pdf_resource_profile() -> PdfExtractionProfile:
    """Resolve the host's PDF page and text ceilings without accepting caller overrides.

    The operator may raise or lower the historical defaults through the documented environment
    variables. A source document or capture caller cannot supply the host-owned values.
    """
    return _profile_from_host_limits(
        page_limit=_read_host_limit(PDF_TEXT_PAGE_LIMIT_ENV, PDF_TEXT_PAGE_LIMIT),
        character_limit=_read_host_limit(PDF_TEXT_CHARACTER_LIMIT_ENV, PDF_TEXT_CHARACTER_LIMIT),
    )


def legacy_pdf_resource_profile() -> PdfExtractionProfile:
    """Build the implicit v1 profile used by historical normalized PDF artifacts."""
    return _profile_from_host_limits(
        page_limit=PDF_TEXT_PAGE_LIMIT,
        character_limit=PDF_TEXT_CHARACTER_LIMIT,
    )


def verify_pdf_resource_profile(profile: PdfExtractionProfile) -> PdfExtractionProfile:
    """Reconcile a bound profile with current host authorization before replay or extraction."""
    if type(profile) is not PdfExtractionProfile:
        raise DocPdfExtractionError("pdf_resource_profile_invalid")
    try:
        profile = PdfExtractionProfile.model_validate_json(profile.model_dump_json())
    except (TypeError, ValueError) as exc:
        raise DocPdfExtractionError("pdf_resource_profile_invalid") from exc
    current = resolve_pdf_resource_profile()
    dimensions = ((profile.pages, current.pages), (profile.characters, current.characters))
    for record, active in dimensions:
        constraints = dict(record.constraints)
        if set(constraints) != {_PDF_RESOURCE_OWNER}:
            raise DocPdfExtractionError("pdf_resource_profile_invalid")
        operator_limit = constraints[_PDF_RESOURCE_OWNER]
        if (
            operator_limit is None
            or type(operator_limit) is not int
            or operator_limit > (active.effective or 0)
        ):
            raise DocPdfExtractionError("pdf_resource_profile_disallowed")
        try:
            verify_limit(
                record,
                operation=_PDF_RESOURCE_OPERATION,
                unit=record.unit,
                constraints={_PDF_RESOURCE_OWNER: operator_limit},
                profile_version=PDF_RESOURCE_PROFILE_VERSION,
                requested=None,
            )
        except ValueError as exc:
            raise DocPdfExtractionError("pdf_resource_profile_invalid") from exc
    return profile


def extract_pdf_pages(
    raw_bytes: bytes, *, profile: PdfExtractionProfile | None = None
) -> PdfTextExtraction:
    """Preserve one text entry per visited page and expose incomplete coverage.

    Args:
        raw_bytes: Exact PDF bytes to parse.
        profile: Optional resolved profile to replay. It is checked against current host limits.

    Returns:
        Extracted page text and an explicit limitation whenever complete coverage is unavailable.
    """
    active = (
        resolve_pdf_resource_profile() if profile is None else verify_pdf_resource_profile(profile)
    )
    page_limit = active.pages.effective
    character_limit = active.characters.effective
    if page_limit is None or character_limit is None:
        raise DocPdfExtractionError("pdf_resource_profile_invalid")
    try:
        reader = PdfReader(BytesIO(raw_bytes), strict=True)
        if reader.is_encrypted:
            raise DocPdfExtractionError("pdf_encrypted")
        page_count = len(reader.pages)
        if not page_count:
            raise DocPdfExtractionError("pdf_no_pages")
        pages: list[str] = []
        char_count = 0
        for page_number in range(min(page_limit, page_count)):
            text = reader.pages[page_number].extract_text(extraction_mode="layout") or ""
            char_count += len(text)
            if char_count > character_limit:
                return PdfTextExtraction(tuple(pages), page_count, "pdf_text_limit", __version__)
            pages.append(text)
    except DocPdfExtractionError:
        raise
    except (AssertionError, KeyError, OSError, PyPdfError, TypeError, ValueError) as exc:
        raise DocPdfExtractionError("pdf_unreadable") from exc
    if page_count > page_limit:
        limit_code: PdfLimitCode | None = "pdf_page_limit"
    elif not all(page.strip() for page in pages):
        limit_code = "pdf_page_without_text"
    else:
        limit_code = None
    return PdfTextExtraction(tuple(pages), page_count, limit_code, __version__)


def normalize_pdf_to_text_v1(raw_bytes: bytes) -> str:
    """Normalize a complete digital-text PDF through the historical bounded v1 profile."""
    active = verify_pdf_resource_profile(legacy_pdf_resource_profile())
    extracted = extract_pdf_pages(raw_bytes, profile=active)
    if extracted.limit_code:
        raise DocPdfExtractionError(extracted.limit_code)
    return "\n".join(extracted.pages)
