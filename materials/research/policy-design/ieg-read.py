"""Read the full quarterly IEG snapshot and retain only the fields used in the join."""
import gzip, json, subprocess, hashlib, shutil, os, time
from pathlib import Path
here=Path(__file__).resolve().parent
base="https://datacatalogapi.worldbank.org/dexapps/fone/api/apiservice?datasetId=DS00053&resourceId=RS00055&type=json"
def read(skip):
    if shutil.disk_usage(here).free<3*1024**3 or (Path(os.environ["D"])/".stop-local").exists():raise SystemExit("stop disk")
    url=base+f"&top=1000&skip={skip}"
    raw=subprocess.check_output(["curl","-fSs","--max-filesize","5100000","--retry","2","--max-time","24",url])
    page=json.loads(raw)
    return page["count"],page["data"],hashlib.sha256(raw).hexdigest()
if __name__=="__main__":
    entries=[]; seen=set(); receipts=[]; total=None
    while total is None or len(entries)<total:
        n,rows,digest=read(len(entries))
        assert total in (n,None) and len(rows)==min(1000,n-len(entries))
        total=n
        receipts.append([len(entries),len(rows),digest])
        for r in rows:
            if r["project_id"] in seen: print("repeated project",r["project_id"],flush=True)
            seen.add(r["project_id"])
            entries.append(dict(record_sha=hashlib.sha256(json.dumps(r,sort_keys=True).encode()).hexdigest(),**{k:r.get(k) for k in ("project_id","as_of_date","evaluation_type","approval_fy","evaluation_fy","final_closing_fy","outcome","bank_performance","me_quality")}))
        print(len(entries),total,flush=True);time.sleep(.35)
    assert len({r["as_of_date"] for r in entries})==1
    for offset,count,sha in (receipts[0],receipts[-1]):
        n,rows,digest=read(offset)
        assert total==n and sha==digest
    print(entries[0]["as_of_date"],len(seen),len({r["record_sha"] for r in entries}))
    with (here/"ieg-fields.json.gz").open("xb") as f:
        f.write(gzip.compress(json.dumps(dict(base=base,pages=receipts,rows=entries),separators=(",",":")).encode(),mtime=0))
