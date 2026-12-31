from pathlib import Path
import subprocess,json,gzip,hashlib,time,shutil,os,re,collections,datetime as dt
from urllib.parse import urlencode
here=Path(__file__).resolve().parent
base='https://www.federalregister.gov/api/v1/documents.json?'
fields=["document_number","action","dates","abstract","publication_date","comments_close_on","type"]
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
    dest=here/f'fr-abstract-{year}.json.gz'
    old=json.loads(gzip.decompress((here/f'fr-scan-{year}.json.gz').read_bytes()))
    previous={r['document_number']:r for r in old["rows"]}
    if dest.is_file():
        saved=json.loads(gzip.decompress(dest.read_bytes()))
        assert set(saved['flags'])==set(previous)
        print(year,"cached",len(saved['flags']),flush=True)
        continue
    flags={};hashes=[]
    while len(flags)<len(previous):
        d,sig=page(year,len(hashes)+1)
        assert d['count']==len(previous) and len(d["results"])==min(500,len(previous)-len(flags))
        for r in d['results']:
            k=r['document_number'];assert k not in flags and k in previous,k
            prev=previous[k]
            assert r["publication_date"]==prev['publication_date'] and r["comments_close_on"]==prev['comments_close_on'] and r['type']=='Proposed Rule'
            a=(r['action'] or '').lower();b=(r['dates'] or '').lower();t=(r['abstract'] or '').lower()
            assert all(bool(re.search(r"\bre[- ]?open",v))==prev[c+"_reopen"] and ("comment" in v)==prev[c+"_comment"] for c,v in [("action",a),("dates",b)])
            text=' '.join((a,b,t))
            codes=[]
            if t:codes.append('has')
            if re.search(r"\bre[- ]?open",t) and 'comment' in t:codes.append('abc')
            if re.search(r'(?:not|no longer|decline to|refus\w* to|without) (?:be |to )?re[- ]?open',text):codes.append('neg')
            if re.search(r'\b(?:need not|do not need to|not (?:be )?necessary to|no need to|not required to) (?:re[- ]?(?:submit|send|file)|submit (?:them|those comments) again)',text):codes.append('carry')
            if re.search(r'\b(?:previously (?:submitted|provided|received|filed)|(?:received|submitted|provided|filed) (?:during|in response to) (?:the )?(?:initial|earlier|previous|original))',text):codes.append("previous")
            if re.search(r'\b(?:only|limited to|solely)\b',text) and 'comment' in text:codes.append("limit")
            if re.search(r'\bwithdra',a):codes.append("withdraw")
            flags[k]=','.join(codes)
        hashes.append(sig)
        time.sleep(.85)
    assert set(flags)==set(previous)
    with dest.open("xb") as f:
        f.write(gzip.compress(json.dumps(dict(year=year,at=when,flags=flags,pages=hashes),separators=(',',':')).encode(),mtime=0))
    print(year,len(flags),len(hashes),dest.stat().st_size,flush=True)
