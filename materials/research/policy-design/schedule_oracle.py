"""Exact scheduling controls. Run python3 -IB schedule_oracle.py. No product imports."""
import itertools as it
import json
from collections import Counter

def schedules(jobs, windows=(6,6), stale=None):
    for choice in it.product([-1,0,1], repeat=len(jobs)):
        lists = [[k for k,w in zip(jobs,choice) if w==idx] for idx in (0,1)]
        for seq in it.product(*(it.permutations(ls) for ls in lists)):
            plan=[]
            for start,limit,order in zip((0,20),windows,seq):
                clock=start
                for i,job in enumerate(order):
                    clock+=int(i!=0)
                    dur,deadline=jobs[job]
                    plan.append((job,clock,clock+dur))
                    clock+=dur
                    if clock > min(deadline,start+limit) or (stale and clock>=stale.get(job,99)):
                        break
                else:continue
                break
            else:yield plan

def best(jobs,windows=(6,6),stale=None):
    plans=list(schedules(jobs,windows,stale))
    n=max(map(len,plans))
    return sorted(p for p in plans if len(p)==n)
def greedy(jobs, order):
    pending=set(jobs)
    for start in (0,20):
        clock=start
        for name in order:
            if name not in pending:continue
            dur,end=jobs[name]
            after=clock+int(clock!=start)+dur
            if after<=min(start+6,end):
                pending.remove(name)
                clock=after
    return len(jobs)-len(pending)
jobs={'A':(4,31),'B':(3,5),'C':(2,7)}
assert best(jobs)==[[('B',0,3),('C',4,6),('A',20,24)]]
assert greedy(jobs,'ABC')==1
assert best(jobs,stale={'C':2})==[[('B',0,3),('A',20,24)]]
assert all('B' not in {k for k,_,_ in s} for s in best(jobs,(2,6)))

scores=Counter()
sample={}
for dur in it.product((1,3,5),repeat=3):
    for deadlines in it.product((4,6,23,26),repeat=3):
        j=dict(zip('ABC',zip(dur,deadlines)))
        opt=len(best(j)[0])
        methods={'age':list(j),'deadline':sorted(j,key=lambda k:j[k][1]),
                 'duration':sorted(j,key=lambda k:j[k][0]),
                 'deadline_duration':sorted(j,key=lambda k:(j[k][1],j[k][0]))}
        for name,order in methods.items():
            loss=opt-greedy(j,order)
            assert loss>=0
            scores[name,loss]+=1
            if loss and name not in sample:sample[name]=[j,order,best(j)[0]]
result={name:[scores[name,n] for n in range(4)] for name in methods}
assert all(sum(x)==1728 for x in result.values())
print(json.dumps(dict(optimal=best(jobs),loss=result,examples=sample),indent=2))
