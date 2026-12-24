from __future__ import annotations

import numpy as np

from polisyos.foundry.methods.components.consensus import (
    ConsensusTarget,
    EstimandSpec,
    run_cross_method_consensus,
)


def _target(
    result_id: str,
    *,
    horizon: str = "one_month",
    point: float = 0.2,
) -> ConsensusTarget:
    return ConsensusTarget(
        result_id=result_id,
        method_family="test",
        method_name=result_id,
        estimand=EstimandSpec(
            query_id="query_1",
            estimand_id="effect_1",
            outcome="outcome",
            treatment_or_exposure="treatment",
            population="region_a",
            time_horizon=horizon,
        ),
        target_kind="causal_effect",
        point=np.asarray([point], dtype=float),
        covariance=np.asarray([[0.04]], dtype=float),
    )


def test_consensus_keeps_distinct_targets_separate_and_non_admitting() -> None:
    report = run_cross_method_consensus(
        {"query_id": "query_1"},
        (
            _target("short", horizon="one_week"),
            _target("long", horizon="one_month", point=0.5),
        ),
    )

    assert report.status == "not_comparable"
    assert report.recommendation_allowed is False
    assert report.estimand_id is None
    assert {group.method_ids for group in report.target_groups} == {("long",), ("short",)}
    assert all(group.status == "not_enough_methods" for group in report.target_groups)
    assert any(not pair.comparable for pair in report.pairwise)


def test_consensus_reports_each_group_when_one_target_has_multiple_methods() -> None:
    report = run_cross_method_consensus(
        {"query_id": "query_1"},
        (
            _target("same_a"),
            _target("same_b", point=0.21),
            _target("other_horizon", horizon="one_year"),
        ),
    )

    assert report.status == "not_comparable"
    assert report.recommendation_allowed is False
    assert {group.method_ids for group in report.target_groups} == {
        ("same_a", "same_b"),
        ("other_horizon",),
    }
    same_target_group = next(group for group in report.target_groups if len(group.method_ids) == 2)
    assert same_target_group.status == "pass"
    assert same_target_group.recommendation_allowed is True
    assert set(report.noncomparable_method_ids) == {"same_a", "same_b", "other_horizon"}


def test_consensus_refuses_unavailable_target_even_when_other_methods_agree() -> None:
    report = run_cross_method_consensus(
        {"query_id": "query_1"},
        (
            _target("same_a"),
            _target("same_b", point=0.21),
            {"result_id": "unavailable"},
        ),
    )

    assert report.status == "not_comparable"
    assert report.recommendation_allowed is False
    assert "unavailable" in report.unavailable_method_reasons
    assert "unavailable" in report.noncomparable_method_ids
    assert len(report.target_groups) == 1
    assert report.target_groups[0].status == "pass"
