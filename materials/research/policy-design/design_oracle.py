"""Exact finite controls for proposing a rival and valuing an observation.

Run python3 -IB probe.py. This isolated oracle never imports the product.
"""
from collections import Counter
from fractions import Fraction as F
from itertools import product
import json

def programs(demand, slots, cap=100):
    return tuple(min(demand+extra,slots+capacity,cap)
                 for extra,capacity in [(0,0),(20,0),(0,25),(20,25)])

worlds=[(d,c) for d,c in product(range(101),repeat=2) if min(d,c)==40]
gains=Counter()
for d,c in worlds:
    baseline,sub,service,joint=programs(d,c)
    assert baseline==40
    gains["subsidy" if sub>service else "service" if sub<service else "tie"]+=1
    if max(sub,service)<joint:gains["strictly_complementary"]+=1
    assert joint>=max(service,sub)>=baseline
assert gains=={"subsidy":60,"service":60,"tie":1,"strictly_complementary":44}
assert programs(100,100)==(100,)*4
# The decision rule permits a change only on a verified high reading.
# A non-reply cannot establish the underlying state.
def verification(high, low, *, population=100, setup=2):
    assert 0<=high<=40 and 0<=low<=60
    verified_episodes=(["high"]*high + ["low"]*low +
                       ["silent_high"]*(40-high) + ["silent_low"]*(60-low))
    observed_loss=sum(0 if x=="high" else 10 for x in verified_episodes)
    assert len(verified_episodes)==population
    return F(10*population-observed_loss,population)-setup

possible=[verification(h,40-h) for h in range(41)]
assert (min(possible),max(possible))==(-2,2)
assert possible[30]==1 and possible[0]==-2 and possible[16]==F(-2,5)
assert Counter("gain" if v>0 else "loss" if v<0 else "zero" for v in possible)=={"gain":20,"loss":20,"zero":1}
# Explore every reachable state of a one-off replenishment rule.
def maximum(gate,initial=100,cost=15,increment=5):
    seen={(initial,0,False)}; todo=list(seen)
    while todo:
        remaining,count,received=todo.pop()
        choices=[]
        if remaining>=cost:choices.append((remaining-cost,count+1,received))
        if count>=gate and not received:choices.append((remaining+increment,count,True))
        for nxt in choices:
            if nxt not in seen:
                seen.add(nxt);todo.append(nxt)
    return max(n for _,n,_ in seen)
assert [maximum(k) for k in (0,6,7)]==[7,7,6]
print(json.dumps(dict(worlds=len(worlds),gains=gains,examples={f"{d},{s}":programs(d,s)
   for d,s in [(40,40),(70,40),(40,80),(100,100)]},
   verification={str(i):str(possible[i]) for i in (0,16,20,30,40)},tables=len(possible),
   replenishment={str(i):maximum(i) for i in (0,6,7)}),indent=2))
