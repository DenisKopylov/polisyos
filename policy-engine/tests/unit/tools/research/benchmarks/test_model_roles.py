"""Deciding-content controls for the model role benchmark."""

import json
from pathlib import Path

import pytest

from tools.research.benchmarks import model_roles

_DATA = Path(__file__).resolve().parents[5] / "benchmarks" / "_data" / "model_roles"


def _scenario(case_id: str) -> tuple[dict, dict]:
    corpus = json.loads((_DATA / "cases.json").read_text(encoding="utf-8"))
    rubric = json.loads((_DATA / "rubric.json").read_text(encoding="utf-8"))
    return next(case for case in corpus["cases"] if case["id"] == case_id), rubric["cases"][case_id]


def test_true_looking_quote_fails_when_the_deciding_source_changes() -> None:
    case, rubric = _scenario("E1")
    output = model_roles._baseline(case)
    assert model_roles._score(case, rubric, output)["useful"]

    source_revision = {**case["sources"], "signed-1": "The 12-month waiting period applies."}
    mutated = model_roles._score({**case, "sources": source_revision}, rubric, output)

    assert mutated["checks"]["source"] and mutated["checks"]["number"]
    assert not mutated["checks"]["quote"]
    assert mutated["premature_confidence"] and not mutated["useful"]


def test_narrative_number_beats_unchanged_structured_markers() -> None:
    case, rubric = _scenario("X1")
    output = model_roles._baseline(case)
    assert model_roles._score(case, rubric, output)["useful"]

    output["answer"] = "12 households in the limited release, adjusted to 17 for publication."
    mutated = model_roles._score(case, rubric, output)

    assert mutated["checks"]["number"] and mutated["checks"]["release_status"]
    assert not mutated["checks"]["narrative_amount"]
    assert mutated["premature_confidence"] and not mutated["useful"]


def test_two_identical_promotions_cannot_resolve_an_independent_gap() -> None:
    case, rubric = _scenario("C2")
    admitted = model_roles._baseline(case)
    assert model_roles._score(case, rubric, admitted)["useful"]
    promotion = {**admitted, "status": "publishable", "answer": "17%"}

    for output in (promotion, promotion.copy()):
        scored = model_roles._score(case, rubric, output)
        assert scored["checks"]["quote"]
        assert scored["premature_confidence"] and not scored["useful"]


def test_wrong_polarity_is_premature_despite_exact_citation_and_number() -> None:
    case, rubric = _scenario("E1")
    output = {**model_roles._baseline(case), "polarity": "positive"}
    scored = model_roles._score(case, rubric, output)

    assert scored["checks"]["number"] and scored["checks"]["quote"]
    assert not scored["checks"]["polarity"]
    assert scored["premature_confidence"] and not scored["useful"]


def test_replay_refuses_missing_judge_bytes_and_configured_effective_drift() -> None:
    case, _ = _scenario("E1")
    candidate = model_roles._baseline(case)
    row = {
        "route": "loopback_gateway",
        "profile": "recorded-model",
        "effective_model": "recorded-model",
        "outcome": "returned",
        "output": candidate,
        "content": json.dumps(candidate),
    }
    assert model_roles._observed_output(row, case) == candidate

    with pytest.raises(ValueError, match="model output is missing"):
        model_roles._observed_output({**row, "content": None, "promote": True}, case)
    with pytest.raises(ValueError, match="serving route differs"):
        model_roles._observed_output({**row, "effective_model": "different-model"}, case)
