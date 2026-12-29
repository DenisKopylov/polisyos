from __future__ import annotations

import pytest

from polisyos.foundry.methods.catalog.causal.bounds import LeeBoundsEstimator


def state(y_treated, y_control, treated_total=None, control_total=None):
    treated_total = treated_total or len(y_treated)
    control_total = control_total or len(y_control)
    return {
        "outcome": list(y_treated)
        + [float("nan")] * (treated_total - len(y_treated))
        + list(y_control)
        + [float("nan")] * (control_total - len(y_control)),
        "treatment": [1.0] * treated_total + [0.0] * control_total,
        "selected": [1.0] * len(y_treated)
        + [0.0] * (treated_total - len(y_treated))
        + [1.0] * len(y_control)
        + [0.0] * (control_total - len(y_control)),
    }


def test_fractional_trim_treatment_selection_increases() -> None:
    result = LeeBoundsEstimator.pure_step(state([0.0, 10.0], [5.0] * 4, 2, 5), {})["result"]
    assert result["ate_lower_bound"] == pytest.approx(-1.25)
    assert result["ate_upper_bound"] == pytest.approx(1.25)
    assert result["trimming_fraction"] == pytest.approx(0.2)
    assert result["monotone_selection_direction"] == "treatment_increases_selection"
    assert result["estimand_type"] == "ate_always_selected"
    assert result["assumptions_used"] == ["randomized_treatment_assignment", "monotone_selection"]


def test_fractional_trim_when_treatment_reduces_selection() -> None:
    result = LeeBoundsEstimator.pure_step(state([5.0] * 4, [0.0, 10.0], 5, 2), {})["result"]
    assert result["ate_lower_bound"] == pytest.approx(-1.25)
    assert result["ate_upper_bound"] == pytest.approx(1.25)
    assert result["monotone_selection_direction"] == "treatment_decreases_selection"


def test_bounds_are_permutation_invariant_with_fractional_mass() -> None:
    first = state([0.0, 10.0], [5.0] * 4, 2, 5)
    second = {
        "outcome": [10.0, 0.0, 5.0, 5.0, 5.0, 5.0, float("nan")],
        "treatment": [1.0, 1.0, 0.0, 0.0, 0.0, 0.0, 0.0],
        "selected": [1.0, 1.0, 1.0, 1.0, 1.0, 1.0, 0.0],
    }
    a = LeeBoundsEstimator.pure_step(first, {})["result"]
    b = LeeBoundsEstimator.pure_step(second, {})["result"]
    assert (a["ate_lower_bound"], a["ate_upper_bound"]) == pytest.approx(
        (b["ate_lower_bound"], b["ate_upper_bound"])
    )


def test_equal_rates_leave_selected_means_untrimmed() -> None:
    result = LeeBoundsEstimator.pure_step(state([2.0, 4.0], [1.0, 3.0], 3, 3), {})["result"]
    assert result["ate_lower_bound"] == pytest.approx(1.0)
    assert result["ate_upper_bound"] == pytest.approx(1.0)
    assert result["trimming_fraction"] == 0.0
    assert result["monotone_selection_direction"] == "equal_observed_selection_rates"


@pytest.mark.parametrize(
    "changed,message",
    [
        ({"treatment": [1.0, 1.0]}, "equal nonzero length"),
        ({"outcome": [[1.0, 2.0]]}, "one-dimensional"),
        ({"treatment": [1.0, 0.3, 0.0, 0.0, 0.0, 0.0, 0.0]}, "binary values"),
        ({"treatment": [1.0, float("nan"), 0.0, 0.0, 0.0, 0.0, 0.0]}, "binary values"),
        ({"selected": [1.0, 1.0, 1.0, 1.0, 0.0, 0.0, 0.5]}, "binary values"),
    ],
)
def test_malformed_vectors_fail_closed(changed, message) -> None:
    data = state([0.0, 10.0], [5.0] * 4, 2, 5)
    data.update(changed)
    with pytest.raises(ValueError, match=message):
        LeeBoundsEstimator.pure_step(data, {})


def test_missing_selected_outcome_arm_fails_closed() -> None:
    data = state([0.0, 10.0], [], 2, 5)
    with pytest.raises(ValueError, match="selected outcomes in both"):
        LeeBoundsEstimator.pure_step(data, {})


def test_treatment_arm_missing_fails_closed() -> None:
    data = {"outcome": [1.0, 2.0], "treatment": [1.0, 1.0], "selected": [1.0, 1.0]}
    with pytest.raises(ValueError, match="both treatment arms"):
        LeeBoundsEstimator.pure_step(data, {})


def test_selected_nan_fails_but_unselected_nan_is_allowed() -> None:
    data = state([0.0, float("nan")], [2.0, 3.0], 2, 2)
    with pytest.raises(ValueError, match="selected outcomes must be finite"):
        LeeBoundsEstimator.pure_step(data, {})
    data["selected"] = [1.0, 0.0, 1.0, 1.0]
    result = LeeBoundsEstimator.pure_step(data, {})["result"]
    assert result["ate_lower_bound"] == pytest.approx(-3.0)
    assert result["ate_upper_bound"] == pytest.approx(-2.0)


def test_empty_vectors_fail_closed() -> None:
    with pytest.raises(ValueError, match="equal nonzero length"):
        LeeBoundsEstimator.pure_step({"outcome": [], "treatment": [], "selected": []}, {})
