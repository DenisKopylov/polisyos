"""Optional table extraction from academic PDFs.

Dependencies (marker-pdf) are OPTIONAL — only installed on server.
Falls back gracefully when not available.
"""

from __future__ import annotations

import hashlib
import re
from typing import TYPE_CHECKING, Any

from polisyos.common.logger import get_logger

if TYPE_CHECKING:
    from pathlib import Path

logger = get_logger(__name__)

try:
    from marker.converters.pdf import PdfConverter  # type: ignore[import-untyped]

    _HAS_MARKER = True
except ImportError:
    _HAS_MARKER = False

# Regex patterns for extracting numeric estimates from table cells
_COEFF_RE = re.compile(r"[-+−]?\d[\d.,]*(?:[eE][-+]?\d+)?")
_SE_PAREN_RE = re.compile(r"\(([-+−]?\d[\d.,]*(?:[eE][-+]?\d+)?)\)")
_STAR_RE = re.compile(r"\*{1,3}")
_CI_RE = re.compile(
    r"[\[(]\s*([-+−]?\d[\d.,]*(?:[eE][-+]?\d+)?)\s*[,;]\s*"
    r"([-+−]?\d[\d.,]*(?:[eE][-+]?\d+)?)\s*[\])]"
)
_DECIMAL_COMMA_LOCALES = frozenset({"de", "es", "fr", "it", "nl", "pl", "pt", "ru", "tr", "uk"})
_DECIMAL_POINT_LOCALES = frozenset({"en", "ja", "ko", "zh"})


def is_available() -> bool:
    """Check if table extraction dependencies are installed."""
    return _HAS_MARKER


def extract_tables_from_pdf(pdf_path: Path, *, locale: str | None = None) -> list[dict[str, Any]]:
    """Extract structured tables from a PDF file.

    Returns a list of table dicts, each with:
      - table_index: int
      - headers: list[str]
      - rows: list[list[str]]
      - numeric_cells: list[dict] with row, col, value, std_error, significance

    Returns empty list if dependencies not installed or extraction fails.
    """
    if not _HAS_MARKER:
        return []

    if not pdf_path.exists():
        return []

    try:
        pdf_bytes = pdf_path.read_bytes()
        document_digest = hashlib.sha256(pdf_bytes).hexdigest()
        document_version = f"sha256:{document_digest}"
        converter = PdfConverter(str(pdf_path))
        document = converter()
    except Exception:
        logger.warning("table_extractor: failed to convert %s", pdf_path, exc_info=True)
        return []

    tables: list[dict[str, Any]] = []
    table_index = 0

    for page_number, page in enumerate(getattr(document, "pages", []), start=1):
        for block in getattr(page, "blocks", []):
            if getattr(block, "block_type", "") != "Table":
                continue

            cells = getattr(block, "cells", [])
            if not cells:
                continue

            headers: list[str] = []
            rows: list[list[str]] = []
            numeric_cells: list[dict[str, Any]] = []
            footnote_value = getattr(block, "footnotes", None) or getattr(block, "footnote", None)
            if isinstance(footnote_value, (list, tuple)):
                footnote_text = "\n".join(str(value).strip() for value in footnote_value if value)
            elif isinstance(footnote_value, str) and footnote_value.strip():
                footnote_text = footnote_value.strip()
            else:
                footnote_text = None

            for row_idx, row in enumerate(cells):
                row_values = [str(getattr(cell, "text", cell) or "").strip() for cell in row]
                if row_idx == 0:
                    headers = row_values
                else:
                    rows.append(row_values)

                for col_idx, cell_text in enumerate(row_values):
                    parsed = _parse_numeric_cell(cell_text, locale=_explicit_locale(locale))
                    if parsed is not None:
                        numeric_cells.append(
                            {
                                "row": row_idx,
                                "col": col_idx,
                                "page_number": page_number,
                                "table_index": table_index,
                                "header": headers[col_idx] if col_idx < len(headers) else "",
                                "source_content_sha256": document_digest,
                                "document_version": document_version,
                                "footnote_text": footnote_text,
                                "footnote_status": "extracted"
                                if footnote_text is not None
                                else "not_extracted",
                                **parsed,
                            }
                        )

            tables.append(
                {
                    "table_index": table_index,
                    "page_number": page_number,
                    "source_content_sha256": document_digest,
                    "document_version": document_version,
                    "headers": headers,
                    "rows": rows,
                    "numeric_cells": numeric_cells,
                    "footnote_text": footnote_text,
                    "footnote_status": "extracted"
                    if footnote_text is not None
                    else "not_extracted",
                }
            )
            table_index += 1

    return tables


def _parse_numeric_cell(text: str, *, locale: str | None = None) -> dict[str, Any] | None:
    """Parse a table cell while preserving its raw spelling and locale uncertainty."""
    locale = _explicit_locale(locale)
    text = text.strip()
    if not text or not _COEFF_RE.search(text):
        return None

    significance = len(_STAR_RE.findall(text))
    text_clean = _STAR_RE.sub("", text).strip()

    se_match = _SE_PAREN_RE.search(text_clean)
    ci_match = _CI_RE.search(text_clean)

    coeff_text = _SE_PAREN_RE.sub("", text_clean)
    coeff_text = _CI_RE.sub("", coeff_text).strip()
    coeff_match = _COEFF_RE.search(coeff_text)

    if coeff_match is None:
        return None

    raw_value = coeff_match.group().replace("−", "-")
    value = _parse_locale_number(raw_value, locale=locale)
    parse_status = "parsed" if value is not None else "unknown_locale"

    result: dict[str, Any] = {
        "value": value,
        "significance_stars": significance,
        "raw_text": text,
        "raw_value": coeff_match.group(),
        "locale": locale or "not_established",
        "locale_status": "explicit" if locale else "not_established",
        "parse_status": parse_status,
        "scale": "as_reported",
        "conversion_rule": "identity" if value is not None else "not_applied",
    }

    if se_match:
        raw_se = se_match.group(1).replace("−", "-")
        parsed_se = _parse_locale_number(raw_se, locale=locale)
        result["raw_std_error"] = se_match.group(1)
        if parsed_se is not None:
            result["std_error"] = parsed_se
        else:
            result["std_error_status"] = "unknown_locale"
    if ci_match:
        raw_ci = [ci_match.group(1), ci_match.group(2)]
        parsed_ci = [_parse_locale_number(value, locale=locale) for value in raw_ci]
        result["raw_confidence_interval"] = raw_ci
        if all(value is not None for value in parsed_ci):
            result["confidence_interval"] = parsed_ci
        else:
            result["confidence_interval_status"] = "unknown_locale"

    return result


def _explicit_locale(locale: str | None) -> str | None:
    """Return a supplied locale while treating the missing-value sentinel as absent."""
    if not isinstance(locale, str):
        return None
    normalized = locale.strip()
    if not normalized or normalized.casefold() == "not_established":
        return None
    return normalized


def _parse_locale_number(token: str, *, locale: str | None) -> float | None:
    """Parse a number only when its decimal/grouping separators are unambiguous."""
    candidate = token.strip().replace("−", "-")
    if not candidate:
        return None
    language = locale.split("-", 1)[0].split("_", 1)[0].casefold() if locale else ""
    decimal_comma = language in _DECIMAL_COMMA_LOCALES
    decimal_point = language in _DECIMAL_POINT_LOCALES

    if "," in candidate:
        if not decimal_comma and not decimal_point:
            return None
        if decimal_comma:
            if "." in candidate:
                if not re.fullmatch(r"[-+]?\d{1,3}(?:\.\d{3})+,\d+", candidate):
                    return None
                candidate = candidate.replace(".", "").replace(",", ".")
            elif candidate.count(",") == 1:
                candidate = candidate.replace(",", ".")
            else:
                return None
        else:
            if "," in candidate and "." in candidate:
                if not re.fullmatch(r"[-+]?\d{1,3}(?:,\d{3})+\.\d+", candidate):
                    return None
                candidate = candidate.replace(",", "")
            elif re.fullmatch(r"[-+]?\d{1,3}(?:,\d{3})+", candidate):
                candidate = candidate.replace(",", "")
            else:
                return None
    elif "." in candidate and decimal_comma:
        if not re.fullmatch(r"[-+]?\d{1,3}(?:\.\d{3})+", candidate):
            return None
        candidate = candidate.replace(".", "")

    try:
        value = float(candidate)
    except ValueError:
        return None
    return value if value == value and abs(value) != float("inf") else None


def tables_to_parameters(
    tables: list[dict[str, Any]],
    *,
    openalex_id: str = "",
    locale: str | None = None,
) -> list[dict[str, Any]]:
    """Convert extracted table numeric cells to EvidenceParameter-like dicts."""
    supplied_locale = _explicit_locale(locale)
    parameters: list[dict[str, Any]] = []
    for table in tables:
        for cell in table.get("numeric_cells", []):
            cell = _cell_with_locale(cell, locale=supplied_locale)
            header = str(cell.get("header") or "").strip()
            if not header:
                continue
            cell_locale = (
                _explicit_locale(cell.get("locale"))
                if cell.get("locale_status") == "explicit"
                else None
            )
            resolved_locale = cell_locale or supplied_locale
            param: dict[str, Any] = {
                "name": header.lower().replace(" ", "_"),
                "display_name": header,
                "parameter_type": "quantitative",
                "value": cell.get("value"),
                "unit": cell.get("unit") or table.get("unit") or "",
                "raw_value": cell.get("raw_value"),
                "locale": resolved_locale or "not_established",
                "locale_status": "explicit" if resolved_locale else "not_established",
                "scale": cell.get("scale") or "as_reported",
                "conversion_rule": cell.get("conversion_rule") or "not_established",
                "parse_status": cell.get("parse_status") or "not_established",
                "source_locator": {
                    "document_version": cell.get("document_version")
                    or table.get("document_version"),
                    "source_content_sha256": cell.get("source_content_sha256")
                    or table.get("source_content_sha256"),
                    "page_number": cell.get("page_number") or table.get("page_number"),
                    "table_index": cell.get("table_index") or table.get("table_index"),
                    "row_index": cell.get("row"),
                    "column_index": cell.get("col"),
                    "header": header,
                    "footnote_text": cell.get("footnote_text") or table.get("footnote_text"),
                    "footnote_status": cell.get("footnote_status")
                    or table.get("footnote_status", "not_extracted"),
                },
                "source_binding_status": "candidate_unverified",
                "evidence_strength": "unknown",
                "source": "table_extraction",
                "openalex_id": openalex_id,
            }
            if "std_error" in cell:
                param["std_error"] = cell["std_error"]
            if "confidence_interval" in cell:
                param["confidence_interval"] = cell["confidence_interval"]
            parameters.append(param)
    return parameters


def _cell_with_locale(cell: dict[str, Any], *, locale: str | None) -> dict[str, Any]:
    """Reparse an unlocalized cell when the caller supplies its exact locale."""
    result = dict(cell)
    existing_locale = _explicit_locale(result.get("locale"))
    if result.get("locale_status") == "explicit" and existing_locale is not None:
        return result

    supplied_locale = _explicit_locale(locale)
    if supplied_locale is None:
        return result

    raw_text = result.get("raw_text")
    parsed = (
        _parse_numeric_cell(raw_text, locale=supplied_locale)
        if isinstance(raw_text, str) and raw_text.strip()
        else None
    )
    if parsed is None:
        raw_value = result.get("raw_value")
        if isinstance(raw_value, str) and raw_value.strip():
            parsed_value = _parse_locale_number(raw_value, locale=supplied_locale)
            parsed = {
                "value": parsed_value,
                "parse_status": "parsed" if parsed_value is not None else "unknown_locale",
                "conversion_rule": "identity" if parsed_value is not None else "not_applied",
            }
    if parsed is not None:
        result.update(parsed)
    result["locale"] = supplied_locale
    result["locale_status"] = "explicit"
    return result


__all__ = [
    "extract_tables_from_pdf",
    "is_available",
    "tables_to_parameters",
]
