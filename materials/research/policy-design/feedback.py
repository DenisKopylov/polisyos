"""Exact toy counterexamples, independent of the application's predictions."""

from itertools import product
from collections import Counter


def fish():
    # Action in the next season may use only signals that have arrived.
    for on_time in [False, True]:
        observations = {}
        for growth in (20,30):
            stock = 100 + growth - 30
            observed = (min(100,2*stock), stock if on_time else None)
            observations[growth] = observed
        signals = sorted(set(observations.values()))
        feasible = []
        for choices in product((10,30),repeat=len(signals)):
            policy = dict(zip(signals,choices,strict=True))
            catches = [policy[observations[g]] for g in observations]
            final = [100 + 2*g - 30 - take for g,take in zip(observations,catches,strict=True)]
            if min(final) >= 85:
                feasible.append((sum(catches),catches,final))
        score, actions, result = max(feasible)
        assert actions == ([10,30] if on_time else [10,10])
        print("timely survey",on_time,"safe rules",len(feasible),"actions",actions,
              "stocks",result,"equal-weight mean harvest",score/2)
    assert 100 + 2*20 - 30 - 26 == 84
    print("weaker case, observed removal 26 in place of 10, actual stock",84)


def funding():
    outcomes = Counter()
    for cause, eligible, time, paid_twice in product((False, True),repeat=4):
        credited = set()
        for payment_id in ["one"]*(1+int(paid_twice)):
            if cause and eligible and time:
                credited.add(payment_id)
        funds = 80 + 8 + 12 * len(credited)
        gap = max(0,100-funds)
        assert gap == (0 if cause and eligible and time else 12)
        outcomes[gap] += 1
    print("funding gap cases",dict(outcomes))


if __name__ == "__main__":
    fish()
    funding()
