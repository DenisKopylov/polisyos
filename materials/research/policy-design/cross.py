"""Counterfactual enumeration for one dated vote and a synthetic reservation problem.

Weights from Annex III of the Council Rules of Procedure as amended by
Article 1 of Decision (EU, Euratom) 2023/2827, year 2024 only.
Vote from ST 11308/24, page 2. The exercise holds unanimous participation,
six negative votes and one abstention fixed. It implements no general voting rule.
"""
from itertools import combinations, product
from math import comb

POP = {
    "Germany": 84311244,
    "France": 68070697,
    "Italy": 59691110,
    "Spain": 48063694,
    "Poland": 37723532,
    "Romania": 19051562,
    "Netherlands": 17956453,
    "Belgium": 11754004,
    "Czechia": 10833385,
    "Sweden": 10541000,
    "Portugal": 10516621,
    "Greece": 10415585,
    "Hungary": 9599744,
    "Austria": 9087000,
    "Bulgaria": 6498567,
    "Denmark": 5921952,
    "Finland": 5593070,
    "Slovakia": 5454629,
    "Ireland": 5194336,
    "Croatia": 3850894,
    "Lithuania": 2857279,
    "Slovenia": 2116972,
    "Latvia": 1883008,
    "Estonia": 1365884,
    "Cyprus": 920701,
    "Luxembourg": 658278,
    "Malta": 542051
}
NO = {"Italy", "Hungary", "Netherlands", "Poland", "Finland", "Sweden"}
ABSTAIN = {"Belgium"}
YES = set(POP) - NO - ABSTAIN
TOTAL = sum(POP.values())
assert len(POP)==27 and TOTAL == 450_473_252 and len(YES)==20

def represented(votes):
    return sum(POP[c] for c in votes)

def covered(n):
    return 100*n >= 65*TOTAL

def vote():
    historical = represented(YES)
    assert historical == 297_614_339 and covered(historical)
    counter = represented(YES - {"Romania"} | ABSTAIN)
    assert counter == 290_316_781 and not covered(counter)
    margin = historical - (65*TOTAL + 99)//100
    lost = 0
    smallest_pass = TOTAL
    largest_fail = 0
    for complement in combinations(POP.values(),7):
        w = TOTAL-sum(complement)
        if covered(w):
            smallest_pass = min(smallest_pass,w)
        else:
            largest_fail = max(largest_fail,w)
            lost += 1
    n=comb(27,7)
    near = [(i,j,historical-POP[i]+POP[j]) for i in sorted(YES) for j in sorted(NO|ABSTAIN)]
    flips=[row for row in near if not covered(row[2])]
    print("weights",historical,counter,"margin",margin,"sets",n,"pass",n-lost,"fail",lost,
          "closest",largest_fail,smallest_pass,"swaps",len(near),"flip",len(flips))
    assert len(near)==140 and 0 < lost < n and 0 < len(flips)<140
    assert {covered(w) for _,_,w in near}=={True,False}
    assert all(covered(historical-POP[i]+POP[j]) for i in YES if POP[i] <= margin for j in NO|ABSTAIN)

def reserve():
    # A needs one available funded slot by 09:00. B's referral names X or Y.
    # An independent Z, when present, works for A only. No service on credit
    # unless the provider accepted that credit before the cutoff.
    counts = {}
    for known, spare, cash, credit in product([False, True], repeat=4):
        choices = ["wait"] + ((["X","Y","Z"] if spare else ["X","Y"]) if cash or credit else [])
        def both(action, need):
            return action!="wait" and action!=need
        clairvoyant = all(any(both(a,b) for a in choices) for b in "XY")
        # A policy can branch only on what is known at the time of reservation.
        robust = any(both(x,"X") and both(y,"Y") for x,y in product(choices,repeat=2) if known or x==y)
        assert clairvoyant == (cash or credit)
        assert robust == ((cash or credit) and (known or spare))
        counts[clairvoyant,robust]=counts.get((clairvoyant,robust),0)+1
    print("reserve", counts)
    assert counts=={(False,False):4,(True,True):9,(True,False):3}

def premises():
    """Three labelled voters. Each accepts the package exactly when both premises hold."""
    from collections import Counter
    profiles = tuple(product((False, True), repeat=2))
    outcomes = Counter()
    for votes in product(profiles, repeat=3):
        separate = all(sum(column) >= 2 for column in zip(*votes, strict=True))
        package = sum(all(vote) for vote in votes) >= 2
        outcomes[separate, package] += 1
        if separate != package:
            assert set(votes) == {(True, True), (True, False), (False, True)}
    assert outcomes == {(True, True): 10, (False, False): 48, (True, False): 6}
    print("premise and package votes", outcomes)


def buy_signal():
    """Both actions are always admissible, reward one for choosing the correct state."""
    from fractions import Fraction as F
    def reward(rule, timely):
        return sum(F(1, 2) * (F(4, 5) if signal == state else F(1, 5))
                   for state, signal in product((0, 1), repeat=2)
                   if rule[signal if timely else 0] == state)
    def best(timely):
        return max(reward(rule, timely) for rule in product((0, 1), repeat=2))
    base, informed = best(False), best(True)
    assert (base, informed) == (F(1, 2), F(4, 5))
    assert [best(early) - F(cost,100) > base for early, cost in
            [(True, 29), (True, 31), (False, 1)]] == [True, False, False]
    print("always feasible, baseline", base, "on time", informed, "gross gain", informed-base)


if __name__ == "__main__":
    premises()
    buy_signal()
    vote()
    reserve()
