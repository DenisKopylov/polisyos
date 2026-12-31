"""Exact menu comparison. This is an independent finite calculation, not a PolicyOS trial."""
from fractions import Fraction as F
from itertools import product
def evaluate(program, membership=True, c_line=11):
    p={0,1}; q={0,2} if membership else {2}
    y=[F(8)]*4
    path=[]
    for k in program:
        eligible,threshold,multiplier={
            "A":(p,0,F(9,8)),"G":(p&q,0,F(9,8)),"B":(q,9,F(5,4)),"C":(q,c_line,F(9,8))
        }[k]
        before=tuple(y)
        for i in eligible:
            if before[i]>=threshold:y[i]*=multiplier
        path.append(tuple(y))
    return y[0]>=F(23,2) and max(y[1:])<F(17,2),sum(y)-32,path
def series(chars):
    return {"".join(p):evaluate(p) for n in range(1,4) for p in product(chars,repeat=n)}
for chars in ("ABC","ABCG"):
    table=series(chars)
    wins={k:v for k,v in table.items() if v[0]}
    print(chars,len(table),"unique terminal vectors",len(set(x[2][-1] for x in table.values())),"meet primary",sum(x[2][-1][0]>=F(23,2) for x in table.values()),"both",len(wins))
    for k,v in wins.items():
        print(k,v[1],tuple(a[0] for a in v[2]),"if unknown membership resolves against",evaluate(k,False)[2][-1])
    if chars=="ABC":assert not wins
    else:
        exact=min(x[1] for x in wins.values())
        assert {k for k,v in wins.items() if v[1]==exact}=={"GBC","GBG","GGB"}
        assert exact==F(149,32) and not any(evaluate(k,False)[0] for k in table)
assert evaluate("ABC")[2][-1][1]==9
assert evaluate("GBC")[2][-1][0]==F(405,32)

for line in (11,F(23,2)):
 for at_two in (0,11):
    accepted={}
    for seq in series("ABCG"):
        good,cost,path=evaluate(seq,c_line=line)
        if good and ((len(path)>1 and path[1][0]>=at_two) or at_two==0):
            accepted[seq]=cost
    print("line",line,"at two",at_two,"minimum",[seq for seq,cost in accepted.items() if cost==min(accepted.values())])
    assert set(k for k,v in accepted.items() if v==F(149,32))==({"GBG"}|({"GBC"} if line==11 else set())|({"GGB"} if not at_two else set()))
