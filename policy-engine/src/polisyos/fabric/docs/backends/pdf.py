"""Bounded extraction of digitally encoded PDF text with stable page boundaries."""

from __future__ import annotations

from dataclasses import dataclass
from io import BytesIO
from typing import Literal

from pypdf import PdfReader, __version__
from pypdf.errors import PyPdfError

from ..errors import DocValidationError

PDF_TEXT_PAGE_LIMIT = 25
_MAX_NORMALIZED_CHARACTERS = 1_000_000
PdfLimitCode = Literal["pdf_page_limit", "pdf_page_without_text", "pdf_text_limit"]


class DocPdfExtractionError(DocValidationError):
    """The digital-text PDF profile could not extract a reliable document."""

    def __init__(self, reason: str) -> None:
        self.reason = reason
        super().__init__(reason)


@dataclass(frozen=True, slots=True)
class PdfTextExtraction:
    """Bounded digital-text pages in their original order."""

    pages: tuple[str, ...]
    page_count: int
    limit_code: PdfLimitCode | None
    parser_version: str


def extract_pdf_pages(raw_bytes: bytes) -> PdfTextExtraction:
    """Preserve one text entry per visited page and expose incomplete coverage."""
    try:
        reader = PdfReader(BytesIO(raw_bytes), strict=True)
        if reader.is_encrypted:
            raise DocPdfExtractionError("pdf_encrypted")
        page_count = len(reader.pages)
        if not page_count:
            raise DocPdfExtractionError("pdf_no_pages")
        pages: list[str] = []
        char_count = 0
        for page_number in range(min(PDF_TEXT_PAGE_LIMIT, page_count)):
            text = reader.pages[page_number].extract_text(extraction_mode="layout") or ""
            char_count += len(text)
            if char_count > _MAX_NORMALIZED_CHARACTERS:
                return PdfTextExtraction(tuple(pages), page_count, "pdf_text_limit", __version__)
            pages.append(text)
    except DocPdfExtractionError:
        raise
    except (AssertionError, KeyError, OSError, PyPdfError, TypeError, ValueError) as exc:
        raise DocPdfExtractionError("pdf_unreadable") from exc
    if page_count > PDF_TEXT_PAGE_LIMIT:
        limit_code: PdfLimitCode | None = "pdf_page_limit"
    elif not all(page.strip() for page in pages):
        limit_code = "pdf_page_without_text"
    else:
        limit_code = None
    return PdfTextExtraction(tuple(pages), page_count, limit_code, __version__)


def normalize_pdf_to_text_v1(raw_bytes: bytes) -> str:
    """Normalize a complete digital-text PDF through the bounded parser."""
    extracted = extract_pdf_pages(raw_bytes)
    if extracted.limit_code:
        raise DocPdfExtractionError(extracted.limit_code)
    return "\n".join(extracted.pages)
