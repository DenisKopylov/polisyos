"""Independent, offline check against retained narrow columns only."""
from pathlib import Path
import json,os,gzip,hashlib,collections,datetime
raw=gzip.decompress((Path(os.environ['Q'])/'fda-grain.json.gz').read_bytes())
assert hashlib.sha256(raw).hexdigest()=='906135554fc892677122d4f828c1b3395107f94c7da182dd4924dceb77631a75'
fields,rows=json.loads(raw)
assert fields==['event_id','recall_number','report_date','classification','recall_initiation_date','center_classification_date']
assert len(rows)==29717
def valid(v):
 e,n,r,c,i,d=v
 return n not in ('','N/A') and c in ('Class I','Class II','Class III') and d
ok=[x for x in rows if valid(x)]
print('excluded', [v for v in rows if not valid(v)])
by=collections.defaultdict(list)
for ev,n,r,c,i,d in ok:
 for s in [r,i,d]:assert len(s)==8 and datetime.date.fromisoformat(s)
 by[ev].append((n,r,c,i,d))
assert len({v[1] for v in ok})==len(ok)
print('classified',len(ok),len(by))
s=[g for g in by.values() if len(g)>1]
t=[g for g in s if len(set(x[2] for x in g))>1]
print('multi',len(s),sum(map(len,s)),'mixed',len(t),sum(map(len,t)))
for ix in [1,2,3,4]:
 print('varies',fields[ix+1],sum(len(set(v[ix] for v in g))>1 for g in s))
print('late',sum(x[5]>x[2] for x in ok),len({x[0] for x in ok if x[5]>x[2]}))
a=b=0
for g in s:
 labels=[v[2] for v in g]; mistakes=[sum(x!=k for x in labels) for k in set(labels)]
 a+=min(mistakes); b+=sum(x!=min(labels) for x in labels)
print(a,b);assert (len(t),sum(map(len,t)),a,b)==(179,3156,554,1191)
print('91653',collections.Counter(v[4] for v in by['91653']))
print('examples',by['61531'],by['63792'])
