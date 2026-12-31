"""Check rank sensitivity in the existing PolicyOS candidate method, no promotion."""

from itertools import permutations

from polisyos.foundry.methods.catalog.policy.mcda import TOPSISEstimator

MATRIX = {"A": [9, 5], "B": [5, 10], "C": [0, 5]}


def run(order):
    result = TOPSISEstimator.pure_step({
        "decision_matrix": [MATRIX[k] for k in order],
        "weights": [0.5, 0.5],
        "is_benefit": [True, True],
    }, {})["result"]
    return order[result["best_alternative"]], dict(zip(order, result["closeness_coefficients"], strict=True))


if __name__ == "__main__":
    for basis, expected in [("AB", "B"), ("ABC", "A")]:
        winner, scores = run(basis)
        assert winner == expected
        assert all(run(order) == (winner, scores) for order in permutations(basis))
        print(basis, winner, scores)
