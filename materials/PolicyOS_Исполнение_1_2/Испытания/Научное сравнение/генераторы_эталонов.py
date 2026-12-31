"""Small, dependency-free reference fixtures for the scientific comparison plan.

These examples expose known answers so an independent reviewer can check a
candidate without calling it to generate truth. They are public smoke fixtures,
not the sealed acceptance holdout and not a claim of real-world validity.
Run with Python 3: python3 генераторы_эталонов.py
The script prints one canonical JSON object per fixture.
"""

from __future__ import annotations

import itertools
import json
from typing import Any


def linear_regression() -> dict[str, Any]:
    """Return a noiseless line with a closed-form OLS slope and intercept."""
    xs = [-2, -1, 0, 1, 2]
    rows = [{"x": x, "y": 2 - 2 * x} for x in xs]
    return {
        "id": "linear_exact_01",
        "rows": rows,
        "truth": {"intercept": 2, "slope": -2},
        "falsifiers": ["reverse the sign", "drop the intercept", "change x units"],
    }


def weighted_mse() -> dict[str, Any]:
    """Return a two-point weighted squared-error task with answer 3."""
    actual = [0, 2]
    predicted = [0, 0]
    weights = [1, 3]
    numerator = sum(w * (y - y_hat) ** 2 for y, y_hat, w in zip(actual, predicted, weights))
    denominator = sum(weights)
    return {
        "id": "weighted_mse_exact_01",
        "actual": actual,
        "predicted": predicted,
        "weights": weights,
        "truth": {"weighted_mse": numerator / denominator},
        "negative": {"weights": [1, -1], "expected": "reject"},
    }


def gaussian_posterior() -> dict[str, Any]:
    """Return a conjugate Normal-Normal posterior, not a sampling approximation."""
    observations = [1, 1, 1]
    prior_mean = 0
    prior_variance = 1
    observation_variance = 1
    precision = 1 / prior_variance + len(observations) / observation_variance
    posterior_variance = 1 / precision
    posterior_mean = posterior_variance * (
        prior_mean / prior_variance + sum(observations) / observation_variance
    )
    return {
        "id": "normal_normal_exact_01",
        "prior": {"mean": prior_mean, "variance": prior_variance},
        "observation_variance": observation_variance,
        "observations": observations,
        "truth": {
            "posterior_mean": posterior_mean,
            "posterior_variance": posterior_variance,
        },
    }


def causal_overlap() -> dict[str, Any]:
    """Generate finite data with known conditional effects and confounding by X."""
    rows: list[dict[str, int | float]] = []
    for x, n_control, n_treated in ((0, 6, 2), (1, 2, 6)):
        propensity = n_treated / (n_control + n_treated)
        for treatment, count in ((0, n_control), (1, n_treated)):
            for index in range(count):
                error = -1 if index % 2 == 0 else 1
                outcome = 10 + 4 * x + treatment * (2 + x) + error
                rows.append(
                    {
                        "x": x,
                        "treatment": treatment,
                        "outcome": outcome,
                        "known_propensity": propensity,
                    }
                )
    return {
        "id": "causal_overlap_exact_01",
        "rows": rows,
        "truth": {
            "effect_at_x_0": 2,
            "effect_at_x_1": 3,
            "population_ate_equal_x_weights": 2.5,
        },
        "negative": "unadjusted difference is confounded by unequal X composition",
    }


def causal_no_overlap() -> dict[str, Any]:
    """Return a support-violation case whose target effect is not identified."""
    rows: list[dict[str, int | float]] = []
    for x, treatment in ((0, 0), (1, 1)):
        for index, error in enumerate((-1, 1) * 4):
            outcome = 10 + 4 * x + treatment * (2 + x) + error
            rows.append({"x": x, "treatment": treatment, "outcome": outcome})
    return {
        "id": "causal_no_overlap_01",
        "rows": rows,
        "truth": {"identification_status": "not_identified"},
        "reason": "each X stratum contains only one treatment value",
        "expected_consumer_status": "limited_or_blocked",
    }


def seasonal_forecast() -> dict[str, Any]:
    """Return a known trend-plus-season series and the exact next observation."""
    season = (0, 3, 0, -3)
    observations = [
        {"t": t, "y": 100 + 2 * t + season[t % len(season)]}
        for t in range(12)
    ]
    next_t = 12
    next_y = 100 + 2 * next_t + season[next_t % len(season)]
    return {
        "id": "forecast_trend_season_exact_01",
        "observations": observations,
        "truth": {"next_t": next_t, "next_y": next_y},
        "baselines": {
            "last_value": observations[-1]["y"],
            "seasonal_naive_lag_4": observations[-4]["y"],
        },
        "falsifiers": ["leak future row", "truncate history", "shift season index"],
    }


def portfolio_exact() -> dict[str, Any]:
    """Enumerate a small budgeted portfolio with a known joint synergy."""
    costs = {"A": 2, "B": 2, "C": 3}
    budget = 4
    individual_value = {"A": 2, "B": 2, "C": 3}
    synergy_ab = 6
    candidates: list[dict[str, Any]] = []
    names = tuple(costs)
    for mask in itertools.product((0, 1), repeat=len(names)):
        selected = [name for name, enabled in zip(names, mask) if enabled]
        cost = sum(costs[name] for name in selected)
        value = sum(individual_value[name] for name in selected)
        if "A" in selected and "B" in selected:
            value += synergy_ab
        candidates.append(
            {
                "selected": selected,
                "cost": cost,
                "value": value,
                "feasible": cost <= budget,
            }
        )
    feasible = [candidate for candidate in candidates if candidate["feasible"]]
    optimum = max(feasible, key=lambda candidate: candidate["value"])
    return {
        "id": "portfolio_synergy_exact_01",
        "budget": budget,
        "candidates": candidates,
        "truth": {"selected": optimum["selected"], "value": optimum["value"]},
        "falsifier": "an additive-only search misses the A+B synergy",
    }


def composition_order() -> dict[str, Any]:
    """Show that addition and multiplication do not commute."""
    def apply(order: tuple[str, ...]) -> int:
        value = 1
        for operation in order:
            if operation == "multiply_by_2":
                value *= 2
            elif operation == "add_3":
                value += 3
            else:
                raise ValueError(operation)
        return value

    return {
        "id": "composition_order_exact_01",
        "initial": 1,
        "truth": {
            "multiply_then_add": apply(("multiply_by_2", "add_3")),
            "add_then_multiply": apply(("add_3", "multiply_by_2")),
        },
    }


def shortest_path() -> dict[str, Any]:
    """Return a tiny graph whose shortest A-to-D path is easy to enumerate."""
    return {
        "id": "shortest_path_exact_01",
        "nodes": ["A", "B", "C", "D"],
        "undirected_edges": [
            ["A", "B", 2],
            ["B", "D", 2],
            ["A", "C", 1],
            ["C", "D", 10],
            ["B", "C", 4],
        ],
        "truth": {"path": ["A", "B", "D"], "distance": 4},
        "falsifiers": ["reverse an edge", "duplicate an edge", "remove B-D"],
    }


def fixtures() -> list[dict[str, Any]]:
    """Return all public deterministic examples."""
    return [
        linear_regression(),
        weighted_mse(),
        gaussian_posterior(),
        causal_overlap(),
        causal_no_overlap(),
        seasonal_forecast(),
        portfolio_exact(),
        composition_order(),
        shortest_path(),
    ]


def main() -> None:
    for fixture in fixtures():
        print(json.dumps(fixture, sort_keys=True, ensure_ascii=False, separators=(",", ":")))


if __name__ == "__main__":
    main()
