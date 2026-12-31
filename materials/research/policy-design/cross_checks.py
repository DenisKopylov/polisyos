"""Small, independent oracles for existing PolicyOS design cases. No production imports."""

from collections import defaultdict
from fractions import Fraction as F
from itertools import permutations, product


def value_of_observing(key):
    # The true district, actual high demand and the other district's unrelated signal.
    posterior = defaultdict(lambda: [F(0), F(0)])
    for d, high, noise in product((0, 1), repeat=3):
        mass = (F(1, 4) if high else F(3, 4)) / 4
        b, c = (high, noise) if d == 0 else (noise, high)
        losses = posterior[key(d, b, c)]
        losses[0] += mass
        losses[1] += mass * (0 if high else 4)
    assert sum(pair[0] for pair in posterior.values()) == 1
    return 1 - sum(min(pair) for pair in posterior.values())


def district():
    fixed = {
        indices: value_of_observing(lambda *v: tuple(v[i] for i in indices))
        for indices in [(), (0,), (1,), (2,), (0, 1), (0, 2)]
    }
    assert all(value == 0 for indices, value in fixed.items() if len(indices) <= 1)
    assert fixed[(0, 1)] == fixed[(0, 2)] == F(1, 8)
    # Pay for the selector once. Both reports are unaffordable together.
    cost = F(1, 20) + F(3, 20)
    assert cost == F(1, 5) < 2 * F(3, 20)
    follow = value_of_observing(lambda d, b, c: (d, (b, c)[d]))
    wrong = value_of_observing(lambda d, b, c: (d, (b, c)[1 - d]))
    assert follow == F(1, 4) and wrong == 0
    assert follow - cost == F(1, 20) and max(fixed.values()) - cost == -F(3, 40)
    print(
        "district: best affordable fixed pair, adaptive net, wrong signal gross",
        max(fixed.values()) - cost,
        follow - cost,
        wrong,
    )


def tail():
    mass = F(1, 50)
    nested = mass * F(1, 2)
    risk = nested * F(1, 50)
    ceiling = F(3, 20000)
    redraw = mass * nested * F(1, 50)
    assert risk == F(1, 5000) > ceiling > redraw == F(1, 250000)
    # A restart of the same descendant adds no mass. Two clones share one ancestor.
    weights = {("fragile", i): nested / 2 for i in range(2)}
    rows = [(*k, w) for k, w in weights.items()]
    seen = {tuple(row[:2]): row[2] for row in rows + [rows[0]]}
    assert sum(seen.values()) == nested
    assert sum(w for *_, w in rows + [rows[0]]) != nested
    print("rare path: retained, threshold, unconditional redraw", risk, ceiling, redraw)


def partition():
    losses = (0.5, 2.0**-54, 2.0**-54, 0.0)
    exact = sum(map(F.from_float, losses)) / 4
    assert exact == F(1, 8) + F(1, 2**55)
    trials = {}
    for order in permutations(range(4)):
        a, b, c, d = [losses[i] for i in order]
        trials[order] = ((a + b) + (c + d)) / 4
    assert len(trials) == 24 and set(map(F.from_float, trials.values())) == {F(1, 8), exact}
    print(
        "loss: rounded pass count on 24 assignments; exact all fail",
        sum(value <= 0.125 for value in trials.values()),
        exact,
    )


def during():
    at = [9 * 3600 + 30 * 60, 10 * 3600 + 15 * 60, 12 * 3600 + 30, 14 * 3600]

    def suspended(start, stop):
        return tuple(start <= t < stop for t in at)

    old = suspended(10 * 3600, 14 * 3600)
    new = suspended(9 * 3600, 11 * 3600 + 30 * 60)
    assert old == (False, True, True, False) and new == (True, True, False, False)
    print("suspension: old, corrected", old, new)
    before, after = ((3, 10), (1, 10)), ((2, 9), (2, 11))
    assert all(
        sum(x for x, _ in rows) == 4 and sum(n for _, n in rows) == 20 for rows in [before, after]
    )
    assert F(*before[0]) > F(1, 4) > F(*after[0])
    print(
        "group reassignment: same 4/20, second group still within limit",
        F(*before[0]),
        F(*after[0]),
    )


if __name__ == "__main__":
    district()
    tail()
    partition()
    during()
