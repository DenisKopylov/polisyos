from pathlib import Path
import subprocess,json,gzip,hashlib,time,shutil,os,re,collections,datetime as dt
from urllib.parse import urlencode
here=Path(__file__).resolve().parent
base='https://www.federalregister.gov/api/v1/documents.json?'
fields=["document_number","action","type","docket_ids","regulation_id_numbers","comments_close_on","publication_date","dates","correction_of","corrections","significant","html_url"]
def page(year,n,size=500):
    if shutil.disk_usage(here).free<3*1024**3 or (Path(os.environ["D"])/".stop-local").exists():raise SystemExit("stop disk")
    url=base+urlencode([("conditions[type][]","PRORULE"),("conditions[publication_date][year]",year),("per_page",size),("page",n)]+[("fields[]",x) for x in fields])
    raw=subprocess.check_output(["curl","-sS","--max-filesize","6500000","--retry","2","--max-time","30",url])
    try:doc=json.loads(raw)
    except ValueError:raise ValueError('unreadable response',len(raw),year,n)
    if "results" not in doc:raise ValueError(str(doc)[:460])
    return doc,hashlib.sha256(raw).hexdigest()
when=dt.datetime.now(dt.timezone.utc).isoformat()
for year in range(2014,2026):
    p=here/f"fr-scan-{year}.json.gz"
    if p.is_file():
        print("verified year",year,len(json.loads(gzip.decompress(p.read_bytes()))["rows"]),flush=True)
        continue
    rows=[]; checks=[];seen=set();count=None
    while count is None or len(rows)<count:
        d,signature=page(year,len(checks)+1)
        assert count in (None,d["count"]),year
        count=d["count"]
        assert len(d["results"])==min(500,count-len(rows)),(year,len(d["results"]),count)
        for r in d["results"]:
            assert r["publication_date"].startswith(str(year)) and r["type"]=="Proposed Rule" and r["document_number"] not in seen,(r["document_number"],year)
            seen.add(r["document_number"])
            a=(r["action"] or "").lower()
            dates=(r["dates"] or "").lower()
            entry={k:r.get(k) for k in ("document_number","regulation_id_numbers","comments_close_on","publication_date")}
            for k,v in (("action",a),("dates",dates)):
                for kind,pattern in dict(reopen=r"\bre[- ]?open",extend=r"\bexten(?:d|s)",comment=r"comment",withdraw=r"withdraw",correct=r"correct").items():
                    entry[k+"_"+kind]=bool(re.search(pattern,v))
            entry.update(has_dates=bool(dates), has_action=bool(a),correction_of=bool(r["correction_of"]),has_corrections=bool(r["corrections"]))
            entry["dockets"]=len(r["docket_ids"] or [])
            rows.append(entry)
        checks.append(signature)
        time.sleep(.45)
    assert len(rows)==count==len(seen)
    with p.open("xb") as f:
        f.write(gzip.compress(json.dumps(dict(start=when,year=year,pages=checks,count=count,rows=rows),separators=(",",":")).encode(),mtime=0))
    print(year,count,len(checks),p.stat().st_size,flush=True)
