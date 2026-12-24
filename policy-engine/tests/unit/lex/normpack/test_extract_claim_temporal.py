"""Keep extracted claims bound to the same resolved legal time metadata as selection."""

from datetime import UTC, datetime
from decimal import Decimal

import pytest

from polisyos.fabric.claims.types import ClaimCandidate
from polisyos.ir.world.doc import DocMeta
from polisyos.lex.normpack.extract_norm_claims import (
    ProvisionSelection,
    _candidate_to_norm_claim,
)


def _extract(props: dict[str, object]) -> tuple[object, list[str]]:
    meta = DocMeta(
        doc_source_id="notice-act",
        doc_version_id="notice-act-v1",
        canonical_url="https://example.test/notice-act",
        retrieved_at=datetime(2026, 1, 1, tzinfo=UTC),
        mime="text/plain",
        license="test-only",
        raw_ref="sha256:" + "1" * 64,
        props=props,
    )
    provision = ProvisionSelection(
        fragment_id="notice-section-4",
        doc_source_id=meta.doc_source_id,
        doc_version_id=meta.doc_version_id,
        doc_meta_artifact_id="sha256:" + "2" * 64,
        provision_index_artifact_id="sha256:" + "3" * 64,
        provision_key="notice-section-4",
        anchor_path="section-4",
        citation_label="Notice Act section 4",
        kind="article",
        offset_start=0,
        offset_end=10,
    )
    candidate = ClaimCandidate(
        predicate_id="norm.notice.period",
        value_text="fourteen days",
        citation_fragment_id=provision.fragment_id,
        confidence=Decimal("0.8"),
    )
    warnings: list[str] = []
    claim = _candidate_to_norm_claim(
        candidate,
        meta=meta,
        provision=provision,
        jurisdiction_norm="ua",
        domain_norm=None,
        extractor_id="test-extractor",
        warnings=warnings,
    )
    return claim, warnings


def test_nested_resolved_temporal_metadata_is_used_for_claim_validity() -> None:
    claim, warnings = _extract(
        {
            "lex": {
                "temporal": {
                    "effective_from": "2025-01-01",
                    "effective_to": "2025-12-31",
                    "effective_to_status": "bounded",
                }
            }
        }
    )
    assert claim is not None
    assert claim.valid_from == datetime(2025, 1, 1, tzinfo=UTC)
    assert claim.valid_to == datetime(2025, 12, 31, tzinfo=UTC)
    assert warnings == []


@pytest.mark.parametrize(
    ("temporal", "warning"),
    [
        (
            {
                "effective_from": "2025-01-01",
                "effective_to": "not-a-date",
                "effective_to_status": "bounded",
            },
            "warning:norm_claim_effective_to_invalid:notice-act-v1",
        ),
        (
            {
                "effective_from": "not-a-date",
                "effective_to": None,
                "effective_to_status": "open",
            },
            "warning:norm_claim_effective_from_invalid:notice-act-v1",
        ),
        (
            {
                "effective_from": "2025-01-01",
                "effective_to": None,
                "effective_to_status": "bounded",
            },
            "warning:norm_claim_bounded_effective_to_missing:notice-act-v1",
        ),
        (
            {
                "effective_from": "2025-01-01",
                "effective_to": None,
                "effective_to_status": "unknown",
            },
            "warning:norm_claim_effective_to_unresolved:notice-act-v1",
        ),
        (
            {"effective_from": "2025-01-01", "effective_to": None},
            "warning:norm_claim_effective_to_unresolved:notice-act-v1",
        ),
        (
            {
                "effective_from": "2025-01-01",
                "effective_to": None,
                "effective_to_status": {"open": True},
            },
            "warning:norm_claim_effective_to_status_invalid:notice-act-v1",
        ),
        (
            {
                "effective_from": "2025-06-01",
                "effective_to": "2025-05-31",
                "effective_to_status": "bounded",
            },
            "warning:norm_claim_effective_interval_invalid:notice-act-v1",
        ),
        (
            {
                "effective_from": None,
                "effective_to": None,
                "effective_to_status": "open",
            },
            "warning:norm_claim_effective_from_unresolved:notice-act-v1",
        ),
    ],
)
def test_unresolved_or_invalid_temporal_metadata_cannot_produce_a_claim(
    temporal: dict[str, object], warning: str
) -> None:
    claim, warnings = _extract({"lex": {"temporal": temporal}})
    assert claim is None
    assert warnings == [warning]


def test_explicit_open_end_is_preserved_and_conflicting_end_is_rejected() -> None:
    open_claim, open_warnings = _extract(
        {
            "lex": {
                "temporal": {
                    "effective_from": "2025-01-01",
                    "effective_to": None,
                    "effective_to_status": "open",
                }
            }
        }
    )
    assert open_claim is not None and open_claim.valid_to is None
    assert open_warnings == []

    conflicting_claim, warnings = _extract(
        {
            "lex": {
                "temporal": {
                    "effective_from": "2025-01-01",
                    "effective_to": "2025-12-31",
                    "effective_to_status": "open",
                }
            }
        }
    )
    assert conflicting_claim is None
    assert warnings == ["warning:norm_claim_effective_to_status_conflict:notice-act-v1"]


def test_legacy_top_level_temporal_fields_are_read_consistently() -> None:
    claim, warnings = _extract(
        {
            "lex": {
                "effective_from": "2025-01-01",
                "effective_to": "2025-12-31",
                "effective_to_status": "bounded",
            }
        }
    )
    assert claim is not None
    assert claim.valid_to == datetime(2025, 12, 31, tzinfo=UTC)
    assert warnings == []


def test_valid_end_date_is_bounded_when_legacy_status_is_unknown() -> None:
    claim, warnings = _extract(
        {
            "lex": {
                "temporal": {
                    "effective_from": "2025-01-01",
                    "effective_to": "2025-12-31",
                    "effective_to_status": "unknown",
                }
            }
        }
    )
    assert claim is not None
    assert claim.valid_to == datetime(2025, 12, 31, tzinfo=UTC)
    assert warnings == []


@pytest.mark.parametrize(
    ("nested_status", "expected_claim", "expected_warning"),
    [
        ("open", True, None),
        (
            "unknown",
            False,
            "warning:norm_claim_effective_to_unresolved:notice-act-v1",
        ),
    ],
)
def test_explicit_nested_null_does_not_fall_back_to_stale_legacy_end_date(
    nested_status: str, expected_claim: bool, expected_warning: str | None
) -> None:
    claim, warnings = _extract(
        {
            "lex": {
                "temporal": {
                    "effective_from": "2025-01-01",
                    "effective_to": None,
                    "effective_to_status": nested_status,
                },
                "effective_from": "2025-01-01",
                "effective_to": "2025-12-31",
                "effective_to_status": "bounded",
            }
        }
    )
    assert (claim is not None) is expected_claim
    if expected_claim:
        assert claim is not None and claim.valid_to is None
        assert warnings == []
    else:
        assert claim is None
        assert warnings == [expected_warning]


@pytest.mark.parametrize("malformed_temporal", [None, "not-an-object", []])
def test_malformed_nested_temporal_metadata_does_not_fall_back_to_legacy(
    malformed_temporal: object,
) -> None:
    claim, warnings = _extract(
        {
            "lex": {
                "temporal": malformed_temporal,
                "effective_from": "2025-01-01",
                "effective_to": "2025-12-31",
                "effective_to_status": "bounded",
            }
        }
    )
    assert claim is None
    assert warnings == ["warning:norm_claim_temporal_metadata_invalid:notice-act-v1"]
