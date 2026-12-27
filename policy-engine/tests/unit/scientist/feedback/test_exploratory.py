from __future__ import annotations

from fractions import Fraction
from math import comb

from polisyos.scientist.feedback.exploratory import evaluate_exploratory_family


def _family_reading(up: int, discordant: int, *, look: int = 1) -> bool:
    before = [0] * up + [1] * (discordant - up)
    current = [1] * up + [0] * (discordant - up)
    neutral = ([0] * 12, [0] * 12)
    readings = evaluate_exploratory_family(
        pairs={"tested": (before, current), "neutral": neutral},
        alpha_basis_points=500,
        look_number=look,
        planned_looks=2,
    )
    return next(row.candidate for row in readings if row.hypothesis_id == "tested")


def test_finite_exploratory_family_calibrates_null_bound_and_detectable_shift() -> None:
    """Enumerate the paired-sign null, then measure a predeclared 80% shift."""
    alpha = Fraction(1, 20)
    planned_tests = 2 * 2

    conditional_null_rates = []
    for look in (1, 2):
        for discordant in range(1, 13):
            rejected_signs = sum(
                comb(discordant, up)
                for up in range(discordant + 1)
                if _family_reading(up, discordant, look=look)
            )
            conditional_null_rates.append(Fraction(rejected_signs, 2**discordant))

    # Conditional on every possible discordant-pair count, all null sign
    # assignments were enumerated. Bonferroni permits arbitrary dependence
    # between the two hypotheses and two scheduled looks.
    one_test_bound = max(conditional_null_rates)
    familywise_error_bound = planned_tests * one_test_bound
    assert one_test_bound == Fraction(3, 256)
    assert familywise_error_bound == Fraction(3, 64)
    assert familywise_error_bound <= alpha

    alternative_probability = Fraction(4, 5)
    pair_count = 12
    power = sum(
        (
            comb(pair_count, up)
            * alternative_probability**up
            * (1 - alternative_probability) ** (pair_count - up)
            for up in range(pair_count + 1)
            if _family_reading(up, pair_count, look=1)
        ),
        Fraction(0),
    )
    assert power == Fraction(67_108_913, 244_140_625)
    assert power >= Fraction(1, 4)
