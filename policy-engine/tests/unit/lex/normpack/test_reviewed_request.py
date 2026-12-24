from __future__ import annotations

import pytest

from polisyos.core.artifacts import ArtifactRef
from polisyos.lex.exception_taxonomy import LexValidationError
from polisyos.lex.normpack.assemble_pack import _normalize_request
from polisyos.lex.normpack.types import NormPackBuildRequest


def _review_ref() -> ArtifactRef:
    return ArtifactRef(
        artifact_id="sha256:" + "a" * 64,
        kind="lex.corpus_review",
        media_type="application/json",
        manifest_profile_sha256="sha256:" + "b" * 64,
    )


def test_review_bound_request_requires_explicit_unique_action_ids() -> None:
    with pytest.raises(LexValidationError, match="legal_corpus_action_ids_required"):
        _normalize_request(
            NormPackBuildRequest(
                jurisdiction="ua",
                as_of="2025-06-01",
                domain="roads",
                legal_corpus_review_ref=_review_ref(),
            )
        )

    with pytest.raises(LexValidationError, match="legal_corpus_action_ids_duplicate"):
        _normalize_request(
            NormPackBuildRequest(
                jurisdiction="ua",
                as_of="2025-06-01",
                domain="roads",
                legal_corpus_review_ref=_review_ref(),
                legal_corpus_action_ids=("publish_notice", "publish_notice"),
            )
        )


def test_review_bound_request_canonicalizes_only_the_explicit_action_set() -> None:
    normalized, jurisdiction, as_of, domain = _normalize_request(
        NormPackBuildRequest(
            jurisdiction="ua",
            as_of="2025-06-01",
            domain="roads",
            legal_corpus_review_ref=_review_ref(),
            legal_corpus_action_ids=("review_exception", "publish_notice"),
        )
    )

    assert (jurisdiction, as_of, domain) == ("ua", "2025-06-01", "roads")
    assert normalized.legal_corpus_action_ids == ("publish_notice", "review_exception")
