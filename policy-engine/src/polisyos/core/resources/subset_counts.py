"""Exact subset counts and deterministic random access without a table of sizes."""

from __future__ import annotations


def _natural(value: int, name: str) -> int:
    if type(value) is not int or value < 0:
        raise ValueError(f"{name} must be a nonnegative integer")
    return value


def _bounds(population: int, max_size: int | None) -> int:
    _natural(population, "population")
    return population if max_size is None else min(population, _natural(max_size, "max_size"))


def _prefix(population: int, through: int) -> int:
    # Reflect the shorter tail, so unrestricted counts take one shift. In
    # particular, a small configured order never visits the middle layers.
    reverse = through > population // 2
    end = population - through - 1 if reverse else through
    total = 0
    ways = 1
    for size in range(end + 1):
        total += ways
        ways = ways * (population - size) // (size + 1)
    return (1 << population) - total if reverse else total


def subset_count(population: int, *, min_size: int = 0, max_size: int | None = None) -> int:
    """Count subsets over an inclusive size range, including the empty set at zero.

    Bounds must be nonnegative integers. A reversed or unreachable interval
    contains no subsets. The exact count is not a resource or feasibility claim.
    """
    maximum = _bounds(population, max_size)
    minimum = _natural(min_size, "min_size")
    if minimum > maximum:
        return 0
    if minimum > population // 2:
        minimum, maximum = population - maximum, population - minimum
    return _prefix(population, maximum) - _prefix(population, minimum - 1)


def subset_positions(
    population: int, ordinal: int, *, max_size: int | None = None
) -> tuple[int, ...]:
    """Unrank a zero-based subset by size, then in lexicographic position order.

    Adjacent binomial coefficients and branch counts use exact integer
    recurrences. Only the selected positions and a constant number of big
    integers are retained. Skipped subsets are never materialized.
    """
    maximum = _bounds(population, max_size)
    rank = _natural(ordinal, "ordinal")
    if rank.bit_length() > population:
        raise ValueError("subset ordinal outside the selected space")
    ways = 1
    size = 0
    while rank >= ways:
        if size == maximum:
            raise ValueError("subset ordinal outside the selected space")
        rank -= ways
        ways = ways * (population - size) // (size + 1)
        size += 1

    selected: list[int] = []
    position = 0
    while size:
        if not rank:
            selected.extend(range(position, position + size))
            break
        if size == 1:
            selected.append(position + rank)
            break
        # C(n - 1, k - 1) of the C(n, k) remaining subsets take this position.
        taking = ways * size // (population - position)
        if rank < taking:
            selected.append(position)
            ways = taking
            size -= 1
        else:
            rank -= taking
            ways -= taking
        position += 1
    return tuple(selected)
