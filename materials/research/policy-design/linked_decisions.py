"""Falsify shortcuts in public policy synthesis. No PolicyOS calls."""
from fractions import Fraction as Q
from itertools import product, permutations

def extrema(seq):
    xs=list(seq)
    return min(xs),max(xs),len(xs)
bounds=extrema(Q(60+c,80+r) for r in range(21) for c in range(r+1))
assert bounds==(Q(3,5),Q(4,5),231)
print("registered rate bounds",bounds)
contrast=extrema((30+t)-(32+c) for t in range(51) for c in range(21))
assert contrast==(-22,48,1071)
print("difference among all assigned, points",contrast)
a=((62,4),(72,10))
b=((60,4),(70,10))
def robust(x,y):
    return all(u>=v and h<=k and (u>v or h<k) for (u,h),(v,k) in zip(x,y,strict=True))
def paired(x,y):
    assert set(x)==set(y)
    return robust([x[i] for i in x],[y[i] for i in x])
assert [robust(a,w) for w in permutations(b)]==[True,False]
assert paired(dict(enumerate(a)),dict(reversed(list(enumerate(b)))))
assert not paired(dict(enumerate(a)),dict(enumerate(reversed(b))))
print("reordered same keys",True,"changed association",False)
# Every deterministic pair of local rules. A valid offer requires eligibility.
worlds=list(product((0,1),repeat=2))
def value(p_a,p_b):
    outcomes=[p_a[i]+p_b[j] for i,j in worlds]
    if any(p_a[i]>i or p_b[j]>j or p_a[i]+p_b[j]>1 for i,j in worlds):return None
    return Q(sum(outcomes),len(worlds))
rules=list(product((0,1),repeat=2))
independent=[value(x,y) for x in rules for y in rules]
baseline=max(v for v in independent if v is not None)
assert baseline==Q(1,2)
joint=Q(sum(int(i or j) for i,j in worlds),4)
assert joint==Q(3,4)
def fraction(releases):
    return Q(sum(int(i or j and ok) for (i,j),ok in zip(worlds,releases,strict=True)),4)
results={}
for flags in product((0,1),repeat=4):
    results.setdefault(sum(flags),set()).add(fraction(flags))
assert results[3]=={baseline,joint}
print("same aggregate 3/4 timely",sorted(results[3]),"service ties 60 percent when conditional delivery is", (Q(3,5)-baseline)/(joint-baseline))
for deadline in [1,2,3]:
    pay=Q(1,2)*10 if deadline>=2 else 0
    print("expiry",deadline,"incremental value if cost 3 and observation arrives on day two",pay-3)
