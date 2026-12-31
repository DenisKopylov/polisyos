"""Join IEG's latest project snapshots with separately retained report metadata. No inference on publication date."""
import collections as c, gzip, json, hashlib, datetime as dt
from pathlib import Path
Q=Path(__file__).resolve().parent
d=json.loads(gzip.decompress((Q/"ieg-fields.json.gz").read_bytes()))
rows=d["rows"]
projects=c.defaultdict(list)
for r in rows:projects[r["project_id"]].append(r)
print(len(rows),len(projects),len({r['record_sha'] for r in rows}),len(d['pages']),set(r['as_of_date'] for r in rows))
for k,v in projects.items():
    if len(v)>1:print(k,[(r["evaluation_type"],r["evaluation_fy"],r["outcome"],r["record_sha"][:10]) for r in v])
def year(x):
    try:return int(x)
    except (ValueError,TypeError): return None
def lag(r):
    if not year(r["evaluation_fy"]) or not year(r["final_closing_fy"]):return None
    return year(r["evaluation_fy"])-year(r["final_closing_fy"])
def stats(s):
    print(len(s),c.Counter(r["evaluation_type"] for r in s),c.Counter("missing" if lag(r) is None else "negative" if lag(r)<0 else "0-1" if lag(r)<=1 else "2-3" if lag(r)<=3 else "4+" for r in s))
    print("outcome", c.Counter(r["outcome"] for r in s))
singleton={key:items[0] for key,items in projects.items() if len(items)==1}
stats(rows)
for k in sorted({r["evaluation_type"] for r in singleton.values()}):
    stats([r for r in singleton.values() if r["evaluation_type"]==k])
def docread(kind):
    docs={}
    for path in sorted((Q/"wb").glob(f"{kind}-*.json.gz")):
        page=json.loads(gzip.decompress(path.read_bytes()))
        assert page["offset"]==len(docs)
        for row in page["rows"]:
            assert row["id"] not in docs
            docs[row["id"]]=row
    assert len(docs)==int(page["total"])
    singles=c.defaultdict(list)
    for row in docs.values():
        if len(row["project"])==1: singles[row["project"][0]].append(row)
    print(kind,len(docs),len(singles),len(set(singles)&set(singleton)))
    return {k:rs[0] for k,rs in singles.items() if len(rs)==1}
def fiscal(day):
    t=dt.date.fromisoformat(day)
    return t.year+int(t.month>=7)
review,later=(docread(k) for k in ("review","later"))
both=set(review)&set(later)&set(singleton)
print("by project with 1+1 documents",len(both),c.Counter(singleton[k]["evaluation_type"] for k in both))
clean=[k for k in sorted(both) if review[k]["date"]<later[k]["date"] and year(singleton[k]["evaluation_fy"])]
print("ordered unique",len(clean),c.Counter(singleton[k]["evaluation_type"] for k in clean))
for kind in sorted({singleton[k]["evaluation_type"] for k in clean}):
    seq=[k for k in clean if singleton[k]["evaluation_type"]==kind]
    laterfy=[k for k in seq if year(singleton[k]["evaluation_fy"])>fiscal(review[k]["date"])]
    print("later FY",kind,len(laterfy),"same as report",sum(year(singleton[k]["evaluation_fy"])==fiscal(later[k]["date"]) for k in laterfy))
    for k in laterfy[:2]+(["P045864"] if "P045864" in seq else []):print(k,review[k]["date"],review[k]["id"],later[k]["date"],later[k]["id"],singleton[k])
