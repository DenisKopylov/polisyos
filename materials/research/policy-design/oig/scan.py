"""Measure which projections lose decisions in OIG's public recommendations export.

Stream curl -fsSL https://oig.hhs.gov/recommendations/export-recs/ to this script.
Only counts and nonpersonal published identifiers are returned. Does not crawl reports.
"""
from collections import Counter, defaultdict
import csv, hashlib, io, json, os, shutil, sys
from pathlib import Path
from itertools import combinations

def check():
    assert shutil.disk_usage(Path.cwd()).free >= 3 * 1024**3
    assert not (Path.home()/"Downloads/PolicyOS_Работа_1_2/Подготовка-2/.stop-local").exists()

check()
payload=sys.stdin.buffer.read(32*1024**2+1)
assert len(payload)<=32*1024**2
reader=csv.DictReader(io.StringIO(payload.decode("utf-8").lstrip("\ufeff"),newline=""))
records=list(reader)
assert len(records)>0 and all(None not in x for x in records)
rec="Recommendation Number"
rep="Report Number"
status="Status"
by_report=defaultdict(list)
by_text=defaultdict(list)
by_id=defaultdict(list)
counts=Counter();cross=Counter();dates=Counter()
twin=Counter()
for item in records:
    s=item[status]
    res=item["Response"].strip()
    assert s and item[rec] and item[rep]
    by_id[item[rec]].append(item)
    by_report[item[rep]].append(item)
    counts[s]+=1
    cross[s,res]+=1
    dates[s,bool(item["Closed Date"].strip())]+=1
    text=' '.join(item["Recommendation"].casefold().split())
    if text:by_text[text].append(item)
def statuses(group):
    return {x[status] for x in group}
def project(s):
    return {"Open Unimplemented":"open","Closed Implemented":"implemented",
            "Closed Acceptable Alternative":"implemented","Closed Superseded":"closed",
            "Closed Unimplemented":"closed"}[s]
def pairs(counter):
    return [[k,v,n] for (k,v),n in sorted(counter.items())]
check()
mix=Counter(tuple(sorted(statuses(g))) for g in by_report.values())
examples={}
for report,rows in sorted(by_report.items()):
    for a,b in combinations(sorted(statuses(rows)),2):
        ref=a+" / "+b
        ids=[next(x[rec] for x in rows if x[status]==s) for s in (a,b)]
        examples.setdefault(ref,[report,ids])
        twin[a,b]+=1
result=dict(sha256=hashlib.sha256(payload).hexdigest(),source="https://oig.hhs.gov/recommendations/export-recs/",
 bytes=len(payload),rows=len(records),distinct_rec=len(by_id),distinct_report=len(by_report),
 reports_multiple_detail=sum(len(statuses(v))>1 for v in by_report.values()),
 reports_multiple_summary=sum(len(set(map(project,statuses(v))))>1 for v in by_report.values()),
 reports_all_closed_mixed_goal=sum(all(s.startswith("Closed") for s in statuses(v)) and len(set(map(project,statuses(v))))>1 for v in by_report.values()),
 text_nonempty=sum(map(len,by_text.values())),distinct_text=len(by_text),reused_text_divergent=sum(len(statuses(v))>1 for v in by_text.values()),
 detailed=counts,aggregate=Counter(project(x[status]) for x in records),responses=pairs(cross),close_date=pairs(dates),report_pair=pairs(twin),examples=examples)
check()
print(json.dumps(result,ensure_ascii=False,indent=2))
