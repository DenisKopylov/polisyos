"""Exact toy counterexamples. No PolicyOS component, population or currency."""
from itertools import product
from collections import Counter
from fractions import Fraction

# (A) new request with contested payer, (B) remedy already funded, (C) regular.
due = (0, 0, 1)
def schedules(capacity, release):
    return tuple(t for t in product(range(3), repeat=3)
                 if all(s >= r for s, r in zip(t, release))
                 and all(t.count(d) <= n for d, n in enumerate(capacity)))
def outcomes(capacity, mandate, cash, credited, advance, priority=False):
    available = advance and mandate and cash
    release = (0 if available else 2, 0, 1)
    possible = schedules(capacity, release)
    def rank(t):
        return (t[0], t[1], t[2]) if priority else (t[1], t[2], t[0])
    chosen = min(possible, key=rank)
    timely = tuple(int(s <= d) for s, d in zip(chosen, due))
    outstanding = int(chosen[0] < 2 and available and not credited)
    assert all(s >= d for s,d in zip(chosen, release))
    return chosen, timely, outstanding, possible

def run():
    counts = Counter()
    for c0,c1,mandate,cash,credited in product(range(3),range(3),*[range(2)]*3):
        cap = c0,c1,3
        base,bt,_,_ = outcomes(cap,mandate,cash,credited,False)
        alt,at,debt,legal = outcomes(cap,mandate,cash,credited,True,True)
        prior,pt,_,_ = outcomes(cap,mandate,cash,credited,True,False)
        only,_,_,_ = outcomes(cap,mandate,cash,credited,False,True)
        assert only==base and prior[1:]==base[1:]
        counts["advance_only_earlier_A"]+=int(prior[0]<base[0])
        counts["advance_only_A_newly_timely"]+=int(pt[0]>bt[0])
        counts["fewer_timely_total"]+=int(sum(at)<sum(bt))
        assert (base == alt) if not (mandate and cash and c0+c1) else (alt[0]<base[0])
        assert (at[0] > bt[0]) == bool(mandate and cash and c0)
        assert debt == int(mandate and cash and c0+c1>0 and not credited)
        safe = any(t[0] <= due[0] and all(t[j]<=base[j] for j in (1,2)) for t in legal)
        assert safe == bool(mandate and cash and c0==2)
        counts["scenarios"]+=1
        counts["earlier_A"]+=int(alt[0]<base[0])
        counts["A_newly_timely"]+=int(at[0]>bt[0])
        counts["B_or_C_later"]+=int(any(alt[j]>base[j] for j in (1,2)))
        counts["A_timely_without_delay_to_others"]+=int(safe)
        counts["earlier_A_unreimbursed"]+=debt
    print(dict(counts))
    for cap in ((0,1,3),(1,1,3),(2,1,3)):
        print(cap,*(outcomes(cap,True,True,False,advance,priority)[:3] for advance,priority in ((False,False),(True,False),(True,True))))
    # Current extra unit is costly. Future amount depends on hitting a threshold.
    for can_respond,belief in product((False,True),[Fraction(0),Fraction(1,2),Fraction(1)]):
        def choose(linked):
            values = {q: -2*(q-5) + belief*3*int((not linked) or q>=6)
                      for q in ((5,6) if can_respond else (5,))}
            return max(values,key=values.get)
        assert choose(False)==5 and choose(True)==(6 if can_respond and belief==1 else 5)
        print("choice",can_respond,str(belief),choose(False),choose(True))

if __name__=="__main__":
    run()
