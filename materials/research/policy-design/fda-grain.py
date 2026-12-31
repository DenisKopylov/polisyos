"""Measure granularity of one export. No lifecycle or current warning estimates."""
from pathlib import Path
from collections import Counter, defaultdict
import os, io, subprocess, json, zipfile, hashlib, datetime, shutil, sys
def guard():
 assert shutil.disk_usage(Path(os.environ["Q"])).free>=3*1024**3 and not (Path(os.environ["D"])/".stop-local").exists()
def fetch(url,cap):
 guard()
 return subprocess.check_output(["curl","-fsS","--max-time","45","--max-filesize",str(cap),url])
def sha(data):return hashlib.sha256(data).hexdigest()
index_url="https://api.fda.gov/download.json"
index=json.loads(fetch(index_url,3000000))['results']['food']['enforcement']
part,=index['partitions']
assert part["file"]=="https://download.open.fda.gov/food/enforcement/food-enforcement-0001-of-0001.json.zip"
raw=fetch(part['file'],16000000)
assert sha(raw)=='09399159eb2277623f0cf9269cbe4af1932366ef2d53a48765b1111c66ff8326','changed export; select an independent edition'
with zipfile.ZipFile(io.BytesIO(raw)) as z:
 info,=z.infolist()
 assert info.file_size<125_000_000 and info.filename.endswith(".json")
 payload=json.loads(z.read(info))
data=payload['results']
print('rows',len(data),index,sha(raw),info.file_size,sorted(data[0]))
assert len(data)==part["records"]==index["total_records"]
cols=('event_id','recall_number','report_date','classification','recall_initiation_date','center_classification_date')
rows=[tuple(str(r.get(k) or '').strip() for k in cols) for r in data]
del data, payload,raw
print('missing',dict(zip(cols,[sum(not v[i] for v in rows) for i,k in enumerate(cols)])))
print('unique vectors',len(set(rows)), 'unique recall number',len(set(v[1] for v in rows if v[1])))
groups=defaultdict(list)
for v in sorted(rows):
 if v[0] and v[1]:groups[v[0]].append(v)
print('groups,rows',len(groups),sum(map(len,groups.values())))
def keys(g,i):return {v[i] for v in g if v[i]}
multi=[g for g in groups.values() if len(keys(g,1))>=2]
print('multi-product groups,rows',len(multi),sum(map(len,multi)),max(len(keys(g,1)) for g in multi))
for i in (2,3,4,5):
 split=[g for g in multi if len(keys(g,i))>1]
 print(cols[i],len(split),sum(map(len,split)),[(g[0][0],sorted(keys(g,i))[:3]) for g in sorted(split,key=len)[:3]])
print('classes',Counter(r[3] for r in rows))
complete=[g for g in multi if all(all(v[:4]) for v in g)]
print('complete 4 columns',len(complete))
samedate=[g for g in complete if len(keys(g,2))==1]
mixed=[g for g in complete if len(keys(g,3))>1]
both=[g for g in mixed if len(keys(g,2))>1]
for name,gs in [('same report date',samedate),('mixed class',mixed),('two axes',both)]:
 print(name,len(gs),sum(map(len,gs)),[g[:3] for g in sorted(gs,key=len)[:2]])
beforelate=[g for g in complete if keys(g,3)!={v[3] for v in g if v[2]==min(keys(g,2))}]
print('class set differs from first report date',len(beforelate))
print('min impossible identical classifications across an event',sum(len(g)-max(Counter(v[3] for v in g).values()) for g in complete))
print('unweighted across records and event sets',Counter(r[3] for g in complete for r in g),Counter(c for g in complete for c in keys(g,3)))
for y in (2015,2020,2024,2025):
 d=str(y)+'1231'
 split=[g for g in complete if min(keys(g,2))<=d<max(keys(g,2))]
 print('across cut',y,len(split),sum(v[2]>d for g in split for v in g))
guard()

import sqlite3, gzip
c=sqlite3.connect(':memory:')
c.execute('create table e(ev text,num text,rpt text,cl text,init text,cd text)')
c.executemany('insert into e values (?,?,?,?,?,?)',rows)
assert c.execute("select sum(num=''),sum(cd='') from e").fetchone()==(1,1)
print('unbound',c.execute("select * from e where num='' or cd='' or cl='Not Yet Classified'").fetchall())
print('late',c.execute("select count(*),count(distinct ev),min(rpt),max(cd) from e where cd>rpt").fetchall())
print('91653',c.execute("select rpt,cl,cd,count(*) from e where ev='91653' group by rpt,cl,cd").fetchall())
print('staggered',c.execute("select count(*) from (select ev from e where num!='' group by ev having count(distinct rpt)>1)").fetchall())
c.execute("create view classes as select ev,cl,count(*) as n from e where num!='' group by ev,cl")
stats=c.execute("select count(*),sum(total),sum(total-highest) from (select ev,sum(n) as total,max(n) as highest from classes group by ev having count(*)>1)").fetchone()
print('cross-check',stats);assert stats==(179,3156,554)
assert not c.execute("select num from e where num!='' group by num having count(*)>1").fetchone()
print('overassign most severe',c.execute("select count(*) from e join (select ev,min(cl) as first from e where num!='' group by ev having count(distinct cl)>1 and max(cl)<='Class III') using(ev) where num!='' and cl!=first").fetchone())
guard()
w=Path(os.environ["Q"])/"fda-grain.json.gz"
b=gzip.compress(json.dumps([cols,sorted(rows)],separators=(',',':')).encode(),mtime=0)
assert len(b)<850000
if not w.exists():
 with w.open('xb') as f:f.write(b)
assert w.resolve()==w and gzip.decompress(w.read_bytes())==gzip.decompress(b)
print('kept',len(b),sha(gzip.decompress(b)))
