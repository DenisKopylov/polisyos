from __future__ import annotations

import hashlib
import json
from types import SimpleNamespace

from polisyos.data_forge.domains.academic.batch import table_extractor
from polisyos.data_forge.domains.academic.batch.table_extractor import (
    _parse_numeric_cell,
    extract_tables_from_pdf,
    tables_to_parameters,
)


def test_numeric_table_cell_conversion_preserves_estimate_uncertainty_and_source() -> None:
    raw_cell = "0.21 (0.03)* [0.14, 0.28]"
    parsed = {
        "value": 0.21,
        "significance_stars": 1,
        "raw_text": raw_cell,
        "raw_value": "0.21",
        "locale": "not_established",
        "locale_status": "not_established",
        "parse_status": "parsed",
        "scale": "as_reported",
        "conversion_rule": "identity",
        "raw_std_error": "0.03",
        "std_error": 0.03,
        "raw_confidence_interval": ["0.14", "0.28"],
        "confidence_interval": [0.14, 0.28],
    }

    assert _parse_numeric_cell(raw_cell) == parsed
    assert _parse_numeric_cell(f"  {raw_cell}  ") == parsed
    assert _parse_numeric_cell("estimate not reported") is None

    parameters = tables_to_parameters(
        [
            {
                "numeric_cells": [
                    {"header": "Wage effect", **parsed},
                ]
            }
        ],
        openalex_id="W123",
    )

    assert len(parameters) == 1
    assert parameters[0] == {
        "name": "wage_effect",
        "display_name": "Wage effect",
        "parameter_type": "quantitative",
        "value": 0.21,
        "unit": "",
        "raw_value": "0.21",
        "locale": "not_established",
        "locale_status": "not_established",
        "scale": "as_reported",
        "conversion_rule": "identity",
        "parse_status": "parsed",
        "source_locator": {
            "document_version": None,
            "source_content_sha256": None,
            "page_number": None,
            "table_index": None,
            "row_index": None,
            "column_index": None,
            "header": "Wage effect",
            "footnote_text": None,
            "footnote_status": "not_extracted",
        },
        "source_binding_status": "candidate_unverified",
        "evidence_strength": "unknown",
        "source": "table_extraction",
        "openalex_id": "W123",
        "std_error": 0.03,
        "confidence_interval": [0.14, 0.28],
    }


def test_ambiguous_comma_number_stays_unknown_until_locale_is_supplied() -> None:
    ambiguous = _parse_numeric_cell("1,234")
    assert ambiguous is not None
    assert ambiguous["value"] is None
    assert ambiguous["raw_value"] == "1,234"
    assert ambiguous["parse_status"] == "unknown_locale"
    assert ambiguous["conversion_rule"] == "not_applied"

    assert _parse_numeric_cell("1,234", locale="en-US")["value"] == 1234.0
    assert _parse_numeric_cell("1,234", locale="de-DE")["value"] == 1.234

    table = {"numeric_cells": [{"header": "Estimate", **ambiguous}]}
    unknown = tables_to_parameters([table])[0]
    assert unknown["value"] is None
    assert unknown["locale"] == "not_established"
    assert unknown["locale_status"] == "not_established"
    assert unknown["parse_status"] == "unknown_locale"
    sentinel = tables_to_parameters([table], locale="not_established")[0]
    assert sentinel["value"] is None
    assert sentinel["locale_status"] == "not_established"

    us_parameter = tables_to_parameters([table], locale="en-US")[0]
    assert us_parameter["value"] == 1234.0
    assert us_parameter["raw_value"] == "1,234"
    assert us_parameter["locale"] == "en-US"
    assert us_parameter["locale_status"] == "explicit"
    assert us_parameter["parse_status"] == "parsed"

    de_parameter = tables_to_parameters([table], locale="de-DE")[0]
    assert de_parameter["value"] == 1.234
    assert de_parameter["raw_value"] == "1,234"

    persisted = json.loads(json.dumps(us_parameter))
    assert persisted["value"] == 1234.0
    assert persisted["raw_value"] == "1,234"
    assert persisted["locale"] == "en-US"


def test_pdf_table_locator_binds_cells_to_page_hash_and_header(tmp_path, monkeypatch) -> None:
    pdf_path = tmp_path / "paper.pdf"
    pdf_bytes = b"%PDF-local-fixture"
    pdf_path.write_bytes(pdf_bytes)

    class _Cell:
        def __init__(self, text: str) -> None:
            self.text = text

    table = SimpleNamespace(
        block_type="Table",
        cells=[[_Cell("Effect")], [_Cell("0,21")]],
        footnote="",
    )
    page = SimpleNamespace(blocks=[table])
    document = SimpleNamespace(pages=[page])

    class _Converter:
        def __init__(self, _path: str) -> None:
            pass

        def __call__(self) -> SimpleNamespace:
            return document

    monkeypatch.setattr(table_extractor, "_HAS_MARKER", True)
    monkeypatch.setattr(table_extractor, "PdfConverter", _Converter, raising=False)

    tables = extract_tables_from_pdf(pdf_path)
    assert len(tables) == 1
    cell = tables[0]["numeric_cells"][0]
    assert cell["value"] is None
    assert cell["parse_status"] == "unknown_locale"
    assert cell["page_number"] == 1
    assert cell["table_index"] == 0
    assert cell["row"] == 1
    assert cell["col"] == 0
    assert cell["header"] == "Effect"
    assert cell["source_content_sha256"] == hashlib.sha256(pdf_bytes).hexdigest()
    assert cell["document_version"] == f"sha256:{hashlib.sha256(pdf_bytes).hexdigest()}"
    assert cell["footnote_status"] == "not_extracted"

    parameters = tables_to_parameters(tables, openalex_id="W1")
    assert parameters[0]["source_locator"]["page_number"] == 1
    assert parameters[0]["source_locator"]["header"] == "Effect"
    assert parameters[0]["source_binding_status"] == "candidate_unverified"

    de_tables = extract_tables_from_pdf(pdf_path, locale="de-DE")
    de_cell = de_tables[0]["numeric_cells"][0]
    assert de_cell["value"] == 0.21
    assert de_cell["locale"] == "de-DE"
    assert de_cell["locale_status"] == "explicit"
