"""Read Canada's open monthly public ATI summaries CSV from standard input.

Return aggregate counts. No individual subjects, request text, identifiers,
or labels are written. Repeated wording is a diagnostic, not record linkage.
"""
import csv,hashlib,io,sys,os,shutil,json,unicodedata
from pathlib import Path
from collections import Counter, defaultdict
from itertools import combinations

def check():
    assert shutil.disk_usage(Path.cwd()).free>=3*1024**3 and not (Path.home() / 'Downloads/PolicyOS_Работа_1_2/Подготовка-2/.stop-local').exists()

def normal(text):
    return " ".join(unicodedata.normalize("NFC",text).casefold().split())
def compact(*fields):
    return hashlib.sha256("\0".join(fields).encode()).digest()
def stream():
    global size
    for line in sys.stdin.buffer:
        size+=len(line)
        digest.update(line)
        yield line.decode("utf-8")
check()
size=0
digest=hashlib.sha256()
csv.field_size_limit(4*1024**2)
r=csv.DictReader(stream())
r.fieldnames[0]=r.fieldnames[0].lstrip("\ufeff")
assert {"owner_org","request_number","disposition","pages","summary_en","summary_fr","year","month"}<=set(r.fieldnames)
counts=Counter(); matrix=Counter(); coverage=Counter(); orgs=set();ids=set();ids2=set()
# Each matched text period group keeps its first institution and outcome.
# Upgrade to distinct pairs only on observed reuse.
matched={};repeated=defaultdict(set)
for i,x in enumerate(r,1):
    if not i%2048:check()
    assert None not in x and None not in x.values()
    s=x["disposition"].strip()
    p=x["pages"].strip()
    m=x["month"].strip().zfill(2)
    y=x["year"].strip()
    org=x["owner_org"].strip()
    num=x["request_number"].strip()
    counts[s]+=1;orgs.add(org);coverage[y]+=1
    matrix[s,("zero" if int(p)==0 else "positive") if p.isdecimal() else "unreadable"]+=1
    if num and org:
        ids.add(compact(num));ids2.add(compact(org,num))
    en,fr=normal(x["summary_en"]),normal(x["summary_fr"])
    if not (org and len(en)>=80 and len(fr)>=80 and en!=fr and m.isdecimal() and 1<=int(m)<=12 and y.isdecimal() and s in {"DA","DP","EC","EX","NE"}):continue
    key=compact(y,m,en,fr)
    if key in matched:repeated[key].update([matched[key],(org,s)])
    else:matched[key]=(org,s)
check()
def compare(group):
    return {(s,t) for (a,s),(b,t) in combinations(sorted(group,key=lambda x:(x[1],x[0])),2) if a!=b}
cross=Counter();divergent=zero_vs_access=both_hidden=0;total=0
for group in repeated.values():
    outcome=compare(group)
    if not outcome:continue
    total+=1;cross.update(outcome)
    divergent+=any(a!=b for a,b in outcome)
    zero_vs_access+=any(b=="NE" and a in ("DA","DP") for a,b in outcome)
    both_hidden+=any(b=="NE" and a in ("EC","EX") for a,b in outcome)
check()
assert sum(matrix.values())==sum(counts.values())==i
print(json.dumps(dict(bytes=size,sha256=digest.hexdigest(),rows=i,statuses=counts,institutions=len(orgs),year=coverage,distinct_number=len(ids),distinct_scoped_number=len(ids2),
 pages=[[a,b,c] for (a,b),c in sorted(matrix.items())],matched_keys=len(matched),multi_org_keys=total,
 mixed_keys=divergent,absence_vs_access=zero_vs_access,absence_vs_unavailable=both_hidden,cross=[[a,b,c] for (a,b),c in sorted(cross.items())]),indent=2))
