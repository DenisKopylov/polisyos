import json,gzip,hashlib,collections,datetime as dt
from pathlib import Path
here=Path(__file__).resolve().parent
allrows={}
def hist(rows):
    a=lambda r:r["action_reopen"] and r["action_comment"]
    b=lambda r:r["dates_reopen"] and r["dates_comment"]
    sel=[r for r in rows if a(r) or b(r)]
    return dict(total=len(rows),action=sum(a(r) for r in rows),dates=sum(b(r) for r in rows),both=sum(a(r) and b(r) for r in rows),either=len(sel),docket_count=sorted(collections.Counter(min(2,r["dockets"]) for r in sel).items()),no_rin=sum(not r["regulation_id_numbers"] for r in sel),no_close=sum(not r["comments_close_on"] for r in sel),multi_rin=sum(len(r["regulation_id_numbers"] or [])>1 for r in sel),has_both=sum(bool(r["regulation_id_numbers"]) and bool(r["dockets"]) for r in sel))
pages=0
for year in range(2014,2026):
    raw=(here/f"fr-scan-{year}.json.gz").read_bytes()
    d=json.loads(gzip.decompress(raw))
    assert year==d["year"] and len(d["rows"])==d["count"] and len(d["pages"])==(d["count"]+499)//500
    pages+=len(d["pages"])
    for r in d["rows"]:
        k=r["document_number"]
        assert k not in allrows and dt.date.fromisoformat(r['publication_date']).year==year
        allrows[k]=r
    print(year,hist(d["rows"])["total"],hist(d["rows"])["either"],hashlib.sha256(raw).hexdigest()[:12])
rows=list(allrows.values())
print(pages,hist(rows))
for x in ["2025-04443","2015-05468"]:
    print(x,allrows[x])
for u,v in [("action","dates"),("dates","action")]:
    grp=[r for r in rows if r[u+"_reopen"] and r[u+"_comment"] and not (r[v+"_reopen"] and r[v+"_comment"])]
    print(u,len(grp),[r["document_number"] for r in grp if not r["comments_close_on"]][:8], [r["document_number"] for r in grp if r["comments_close_on"]][-8:])
flags={}
for year in range(2014,2026):
    e=json.loads(gzip.decompress((here/f"fr-abstract-{year}.json.gz").read_bytes()))
    assert year==e["year"] and len(e["pages"])==(len(e["flags"])+499)//500 and not set(flags).intersection(e["flags"])
    flags.update({k:set(v.split(",")) for k,v in e["flags"].items()})
assert flags.keys()==allrows.keys()
def pre(r):return (r["action_reopen"] and r["action_comment"]) or (r["dates_reopen"] and r["dates_comment"])
p={k for k,r in allrows.items() if pre(r)}
a={k for k,v in flags.items() if "abc" in v}
for z in ['has','abc','neg','withdraw','previous','carry','limit']:
 s={k for k,v in flags.items() if z in v}
 print(z,len(s),len(p&s),len((a-p)&s),len(s-p-a),sorted((a-p)&s)[-5:],sorted(p&s)[-4:])
print(len(a|p),[(k,sorted(flags[k])) for k in ['2025-04443','2015-05468','2023-00207','2025-02220','2024-25419']])
