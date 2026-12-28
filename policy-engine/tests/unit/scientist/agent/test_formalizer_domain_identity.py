"""Test domain preservation at the actual formalizer boundary."""

from __future__ import annotations

import asyncio

import pytest

from polisyos.ir.governance.problem_frame import ProblemDomain
from polisyos.scientist.agent.formalizer import (
    MockFormalizerAgent,
    _normalize_problem_frame_metric_aliases_for_validation,
)
from polisyos.scientist.agent.protocols import DraftResult


def test_unknown_domain_is_preserved_as_candidate_on_formalizer_input() -> None:
    payload = {"problem_frame": {"domain": "regional coastal logistics"}}
    changes = _normalize_problem_frame_metric_aliases_for_validation(payload)
    frame = payload["problem_frame"]
    assert frame["domain"] == "custom"
    assert frame["domain_identity"]["name"] == "regional coastal logistics"
    assert frame["domain_identity"]["namespace"] is None
    assert changes


def test_unrecognized_domain_cannot_be_replaced_with_other_candidate() -> None:
    payload = {"problem_frame": {"domain": "domain A", "domain_identity": {"name": "domain B"}}}
    with pytest.raises(ValueError, match="disagree"):
        _normalize_problem_frame_metric_aliases_for_validation(payload)


def test_canonical_and_alias_domains_do_not_lose_original_identity() -> None:
    canonical = {"problem_frame": {"domain": "fiscal"}}
    _normalize_problem_frame_metric_aliases_for_validation(canonical)
    assert canonical["problem_frame"]["domain"] == "fiscal"
    assert "domain_identity" not in canonical["problem_frame"]
    custom_alias = {"problem_frame": {"domain": "industrial"}}
    _normalize_problem_frame_metric_aliases_for_validation(custom_alias)
    assert custom_alias["problem_frame"]["domain"] == "custom"
    assert custom_alias["problem_frame"]["domain_identity"]["name"] == "industrial"


def test_draft_only_frame_reference_does_not_infer_domain_from_keywords() -> None:
    draft = DraftResult(
        draft_id="draft_domain",
        problem_frame_ref="frame_original",
        narrative="A school uses a health budget for improved access.",
    )
    bundle = asyncio.run(MockFormalizerAgent().formalize(draft))
    assert bundle.problem_frame.domain == ProblemDomain.CUSTOM
    assert "formalizer_domain_not_declared_in_draft" in bundle.problem_frame.notes
