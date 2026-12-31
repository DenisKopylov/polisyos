"""Finite ensemble checks for the interpretation of joint obligations, outside PolicyOS."""
from fractions import Fraction as F
from itertools import product

def exact_paths(rows, expect):
    assert not (rows.keys()-expect.keys())
    assert sum(expect.values())==1 and all(w>0 for w in expect.values())
    lo=hi=F(0)
    for key,w in expect.items():
        pair=rows.get(key,(None,None))
        if 1 in pair:lo+=w
        if pair!=(0,0):hi+=w
    return lo,hi

def by_enumeration(rows,expect):
    candidates=[]
    for key in expect:
        left,right=rows.get(key,(None,None))
        candidates.append([expect[key]*int(a+b>0) for a,b in product([0,1],repeat=2)
                          if (left is None or left==a) and (right is None or right==b)])
    return sum(min(g) for g in candidates),sum(max(g) for g in candidates)

def trace_failure_paths():
    cases=0
    for n in (1,2,3,4):
        pairs=list(product((None,0,1),repeat=2))
        for weights in ([1]*n,list(range(1,n+1))):
            e={i:F(w,sum(weights)) for i,w in enumerate(weights)}
            for path in product(pairs,repeat=n):
                d=dict(enumerate(path))
                assert exact_paths(d,e)==by_enumeration(d,e)
                cases+=1
    print("partial path cases",cases)
    e={0:F(1,2),1:F(1,2)}
    for rows in [{0:(0,0),1:(1,1)},{0:(0,1),1:(1,0)},{0:(0,None),1:(1,None)},{1:(1,0)}]:
        print(rows,*exact_paths(rows,e))

def joint():
    n=10
    def pass_masks():
        for mask in range(2**n):
            if mask.bit_count()==9:yield mask
    outcomes=[(a&b).bit_count() for a,b in product(pass_masks(),repeat=2)]
    assert sorted(set(outcomes))==[8,9]
    for k in {8,9}:print("joint",k,len([x for x in outcomes if k==x]),"pass",F(k,10)>=F(85,100))
    print("unlinked sharp bounds", F(min(outcomes),10),F(max(outcomes),10))

if __name__=="__main__":
    trace_failure_paths()
    joint()
