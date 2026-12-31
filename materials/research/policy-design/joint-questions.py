"""Finite policy comparison for complementary observations, separate from PolicyOS."""
from itertools import product
from fractions import Fraction as F
from functools import cache

worlds=tuple(product([False,True],repeat=3))
def payoff(w):
    return 2 if all(w) else 8

@cache
def choose(S, learned, budget, rounds, price):
    alt=F(sum(map(payoff,S)),len(S))
    options=[(min(F(5),alt),())]
    if rounds and budget:
        for subset in range(1,8):
            if subset & learned or subset.bit_count()>budget:continue
            groups={}
            for w in S:
                key=tuple(w[j] for j in range(3) if 1<<j&subset)
                groups.setdefault(key,[]).append(w)
            total=subset.bit_count()*price
            for g in groups.values():
                child=choose(tuple(g),learned|subset,budget-subset.bit_count(),rounds-1,price)
                total+=len(g)*child[0]/len(S)
            options.append((total,(subset,)))
    return min(options)
for price in (F(2,100),F(15,100),F(20,100),F(25,100)):
    for budget in (2,3):
        for r,n in enumerate([3,2,F(7,4)],1):
            cost,first=choose(worlds,0,budget,r,price)
            actual=F(5)-cost
            expected=max(0,F(3,8)-n*price) if budget==3 else 0
            assert actual==expected and bool(first)==bool(actual)
            print(price,budget,r,float(actual),first)
