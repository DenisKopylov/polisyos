"""Tests for cross-fit schedule aggregation."""

import numpy as np
import pytest

from polisyos.foundry.methods.catalog.causal.cross_fit_schedule import (
    CrossFitSchedule,
    FoldAggregator,
    inject_cross_fitting,
)
from polisyos.foundry.methods.catalog.causal.estimand_compiler import (
    ExecutorGraph,
    ExecutorNode,
)


def _aggregate(
    state: dict[str, object],
    *,
    fold_assignments: tuple[object, ...],
    n_folds: int,
    aggregation_strategy: str = "stack_predictions",
) -> np.ndarray:
    result = FoldAggregator.pure_step(
        state,
        {
            "fold_assignments": fold_assignments,
            "n_folds": n_folds,
            "aggregation_strategy": aggregation_strategy,
        },
    )
    return np.asarray(result["oof_predictions"])


def test_aggregator_accepts_missing_output_for_empty_fold() -> None:
    result = _aggregate(
        {"fold_0_output": [10.0, 30.0], "fold_1_output": [20.0, 40.0]},
        fold_assignments=(0, 1, 0, 1),
        n_folds=3,
    )

    np.testing.assert_array_equal(result, [10.0, 20.0, 30.0, 40.0])


def test_aggregator_rejects_missing_output_for_assigned_fold() -> None:
    with pytest.raises(ValueError, match=r"fold 1.*assigned.*output"):
        _aggregate(
            {"fold_0_output": [10.0, 30.0]},
            fold_assignments=(0, 1, 0),
            n_folds=2,
        )


@pytest.mark.parametrize(
    "fold_assignments",
    [
        (0.5, 1),
        (False, 1),
        (-1, 1),
        (0, 2),
        (float("nan"), 1),
    ],
    ids=("fractional", "boolean", "negative", "out_of_range", "non_finite"),
)
def test_aggregator_rejects_invalid_fold_assignments_before_casting(
    fold_assignments: tuple[object, ...],
) -> None:
    with pytest.raises(ValueError, match="fold assignment"):
        _aggregate(
            {"fold_0_output": [10.0], "fold_1_output": [20.0]},
            fold_assignments=fold_assignments,
            n_folds=2,
        )


@pytest.mark.parametrize(
    "state",
    [
        {"fold_0_output": [10.0], "fold_1_output": [20.0]},
        {"fold_0_output": [[10.0, 30.0]], "fold_1_output": [20.0]},
        {"fold_0_output": [10.0, 30.0], "fold_1_output": [20.0, 40.0]},
    ],
    ids=("short", "wrong_shape", "long"),
)
def test_aggregator_rejects_wrong_fold_output_shape_or_length(
    state: dict[str, object],
) -> None:
    with pytest.raises(ValueError, match=r"fold .*length|fold .*shape"):
        _aggregate(state, fold_assignments=(0, 1, 0), n_folds=2)


def test_mean_scores_preserves_per_observation_fold_scores() -> None:
    result = _aggregate(
        {"fold_0_output": [1.0, 3.0], "fold_1_output": [2.0, 4.0]},
        fold_assignments=(0, 1, 0, 1),
        n_folds=2,
        aggregation_strategy="mean_scores",
    )

    np.testing.assert_array_equal(result, [1.0, 2.0, 3.0, 4.0])


def test_aggregator_accepts_one_unambiguous_output_without_assignments() -> None:
    result = _aggregate(
        {"fold_1_output": [2.0, 5.0]},
        fold_assignments=(),
        n_folds=3,
    )

    np.testing.assert_array_equal(result, [2.0, 5.0])


def test_aggregator_rejects_multiple_outputs_without_assignments() -> None:
    with pytest.raises(ValueError, match="multiple fold outputs"):
        _aggregate(
            {"fold_0_output": [2.0], "fold_1_output": [5.0]},
            fold_assignments=(),
            n_folds=2,
        )


def test_aggregator_rejects_non_finite_predictions_for_assigned_rows() -> None:
    with pytest.raises(ValueError, match="fold 0 output contains non-finite"):
        _aggregate(
            {"fold_0_output": [2.0, float("nan")], "fold_1_output": [5.0]},
            fold_assignments=(0, 0, 1),
            n_folds=2,
        )


def test_single_fold_schedule_aggregates_all_assigned_observations() -> None:
    result = _aggregate(
        {"fold_0_output": [2.0, 5.0, 8.0]},
        fold_assignments=(0, 0, 0),
        n_folds=1,
    )

    np.testing.assert_array_equal(result, [2.0, 5.0, 8.0])


def test_injected_schedule_consumer_aggregates_only_nonempty_folds() -> None:
    nuisance = ExecutorNode(
        node_id="nuisance",
        method_fqn="causal.test_nuisance",
        method_version="1.0.0",
        params={},
        depends_on=(),
        reads_slots=(),
        writes_slots=(),
        is_nuisance=True,
    )
    consumer = ExecutorNode(
        node_id="estimator",
        method_fqn="causal.test_estimator",
        method_version="1.0.0",
        params={},
        depends_on=("nuisance",),
        reads_slots=(),
        writes_slots=(),
    )
    graph = ExecutorGraph(
        nodes=(nuisance, consumer),
        edges=(("nuisance", "estimator"),),
        nuisance_schedule=("nuisance",),
    )
    schedule = CrossFitSchedule(
        n_folds=3,
        seed=7,
        fold_assignments=(0, 1, 0, 1),
        nuisance_node_ids=("nuisance",),
    )

    injected = inject_cross_fitting(graph, schedule)
    aggregator = next(node for node in injected.nodes if node.node_id == "nuisance_fold_agg")
    result = FoldAggregator.pure_step(
        {"fold_0_output": [10.0, 30.0], "fold_1_output": [20.0, 40.0]},
        aggregator.params,
    )

    assert aggregator.depends_on == (
        "nuisance_fold_0",
        "nuisance_fold_1",
        "nuisance_fold_2",
    )
    assert aggregator.params["fold_assignments"] == [0, 1, 0, 1]
    np.testing.assert_array_equal(result["oof_predictions"], [10.0, 20.0, 30.0, 40.0])
