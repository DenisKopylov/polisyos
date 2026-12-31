"""Exact small controls for decisions in 27–32, independent of the product."""
from fractions import Fraction as F
from itertools import combinations, product
from collections import Counter
import json

def plans(extra):
    options=[(4,4), (0,10), (10,0)] + ([(3,3)] if extra else [])
    rows = [tuple(F(a+b,2) for a,b in zip(s,t)) for s,t in product(options,repeat=2)]
    individual=[4-min(v[i] for v in rows) for i in (0,1)]
    shared=max(min(4-u,4-v) for u,v in rows)
    assert individual == [4,4] and shared == int(extra)
    return {"complete_rules":len(rows),"individual_upper_gains":list(map(int,individual)),
            "best_common_gain":int(shared)}
pairs=list(map(frozenset,combinations(range(4),2)))
def allocation(q):
    g=Counter()
    for a,b in product(pairs,repeat=2):
        mass=(1-q)/36+(q/6 if a==b else 0)
        g[(int(0 in a),int(0 in b))]+=mass
    assert sum(g.values())==1
    assert all(sum(v for k,v in g.items() if k[j])==F(1,2) for j in (0,1))
    return [str(g[k]) for k in product([0,1],repeat=2)]
assignment=[allocation(q) for q in [F(0),F(1),F(4,5)]]
assert assignment==[['1/4']*4,['1/2','0','0','1/2'],['9/20','1/20','1/20','9/20']]

def funding(allow):
    witnesses=[]
    for owners in product('AB',repeat=4):
        costs=(3,2,3,2)
        if any(owners[i]!='A' for i in range(2 if allow else 3)):continue
        if all(sum(c for c,o in zip(costs,owners) if o==w)<=5 for w in 'AB'):
            witnesses.append(''.join(owners))
    return witnesses
assert not funding(False) and funding(True)==['AABB']

def repairs():
    viable=set()
    for lease,cash,move in product([0,1],repeat=3):
        if all(10-move<=min(veh+lease,fin+cash) for veh,fin in [(9,10),(10,9)]):
            viable.add((lease,cash,move))
    minimal=sorted(x for x in viable if not any(y!=x and all(a<=b for a,b in zip(y,x)) for y in viable))
    assert minimal==[(0,0,1),(1,1,0)]
    return minimal
def sharing(slots):
    rows={}
    for a,b,shared in product([0,1],repeat=3):
        if shared and not a*b:continue
        gross=80*a+110*b-20*a*b
        cost=100*a+60*b-55*shared
        demand=4*(a+b) if shared else 0
        label=("shared" if shared else ("none","B","A","separate")[2*a+b])
        feasible=(None if demand and slots is None else demand<=(slots or 0))
        rows[label]=(gross-cost,feasible)
    best=max((v,k)for k,(v,eligible) in rows.items()if eligible)
    assert rows["separate"]==(10,True) and rows["A"]==(-20,True)
    assert best==((65,"shared")if slots==8 else (50,"B"))
    assert rows["shared"][1] is (None if slots is None else slots==8)
    return dict(options=rows,best_supported=best)

def terms():
    # Exercise before 10. Coverage for a timely exercise lasts until 13.
    def check(now,known,issuer,exercise,visible):
        if not visible or issuer!="guarantor" or known<8:return ("limited",None)
        if exercise is None:covered=6<=now<10
        else:covered=6<=exercise<10 and exercise<=now<13
        retained=9-4*covered
        return ("within" if retained<=6 else "exceeds",retained)
    rows=[check(*x) for x in [(6,7,"guarantor",None,True),(6,8,"guarantor",None,True),
          (10,10,"guarantor",None,True),(10,10,"guarantor",9,True),
          (10,10,"guarantor",10,True),(13,13,"guarantor",9,True),
          (9,9,"commenter",None,True),(9,9,"guarantor",None,False)]]
    assert [v for _,v in rows]==[None,5,9,5,9,9,None,None]
    return rows
print(json.dumps(dict(assignment=assignment,shared=[plans(x) for x in (False,True)],
                      funding=[funding(x) for x in (False,True)],repairs=repairs(),
                      sharing=[sharing(n) for n in (8,7,None)],terms=terms()),indent=2))
