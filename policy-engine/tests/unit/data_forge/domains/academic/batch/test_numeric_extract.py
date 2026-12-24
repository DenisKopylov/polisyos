from __future__ import annotations

from polisyos.data_forge.domains.academic.batch.numeric_extract import _raw_numeric_rows
from polisyos.ir.analytics.literature import ArticleExtractionResult, EvidenceParameter


def _result() -> ArticleExtractionResult:
    return ArticleExtractionResult(
        openalex_id="W1",
        title="A reported estimate",
        empirical_parameters=[EvidenceParameter(name="effect", value=0.2, unit="percent")],
        extraction_model="local-fixture",
        extraction_timestamp="2026-01-01T00:00:00Z",
        extraction_confidence=0.9,
    )


def test_model_extracted_numeric_row_discloses_missing_source_binding() -> None:
    row = _raw_numeric_rows(_result(), {})[0]

    assert row["unit"] == "percent"
    assert row["unit_status"] == "reported"
    assert row["locale"] == "not_established"
    assert row["locale_status"] == "not_established"
    assert row["conversion_rule"] == "not_applied"
    assert row["source_locator"] is None
    assert row["source_locator_status"] == "not_established"
    assert row["source_binding_status"] == "not_established"
    assert row["extraction_authority"] == "candidate_unverified"


def test_numeric_locator_supplied_by_source_context_remains_candidate() -> None:
    row = _raw_numeric_rows(
        _result(),
        {"locale": "en-US", "numeric_source_locator": {"page_number": 2}},
    )[0]

    assert row["locale"] == "en-US"
    assert row["locale_status"] == "candidate_unverified"
    assert row["source_locator"] == {"page_number": 2}
    assert row["source_locator_status"] == "candidate_unverified"
    assert row["source_binding_status"] == "not_established"


def test_missing_locale_sentinel_is_not_promoted_to_a_supplied_locale() -> None:
    row = _raw_numeric_rows(_result(), {"locale": "not_established"})[0]

    assert row["locale"] == "not_established"
    assert row["locale_status"] == "not_established"
