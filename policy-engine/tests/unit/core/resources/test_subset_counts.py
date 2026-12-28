"""Check both shared subset operations against exhaustive small and sparse wide spaces."""

from itertools import combinations
from math import comb

import pytest

from polisyos.core.resources import subset_count, subset_positions


@pytest.mark.parametrize("population", range(10))
def test_count_and_page_start_match_size_then_lexical_order(population: int) -> None:
    """Every ordinal selects exactly the corresponding ordinary combination."""
    members = range(population)
    for bound in (*range(population + 2), None):
        limit = population if bound is None else bound
        expected = [c for size in range(limit + 1) for c in combinations(members, size)]
        for minimum in range(population + 2):
            assert subset_count(population, min_size=minimum, max_size=bound) == sum(
                len(c) >= minimum for c in expected
            )
        for index, selection in enumerate(expected):
            assert subset_positions(population, index, max_size=bound) == selection
        with pytest.raises(ValueError, match="outside"):
            subset_positions(population, len(expected), max_size=bound)


def test_bounded_inspection_and_wide_population_do_not_need_a_cardinality_table() -> None:
    """The final pair is reachable directly even when the population is huge."""
    n = 100_001
    assert subset_count(n, min_size=2) == (1 << n) - n - 1
    assert subset_count(n, min_size=n - 2) == subset_count(n, max_size=2)
    pairs = comb(n, 2)
    assert subset_positions(n, n + pairs, max_size=2) == (n - 2, n - 1)
    with pytest.raises(ValueError, match="outside"):
        subset_positions(n, n + pairs + 1, max_size=2)


@pytest.mark.parametrize("bad", [-1, True, 1.0, "1"])
def test_invalid_count_or_offset_does_not_change_selected_space(bad: int) -> None:
    """Reject negative, coerced, and boolean bounds before arithmetic."""
    with pytest.raises(ValueError, match="population"):
        subset_count(bad)
    with pytest.raises(ValueError, match="min_size"):
        subset_count(2, min_size=bad)
    with pytest.raises(ValueError, match="max_size"):
        subset_positions(2, 0, max_size=bad)
    with pytest.raises(ValueError, match="ordinal"):
        subset_positions(2, bad)
