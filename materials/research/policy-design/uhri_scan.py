"""Stream the English UHRI export. Retain institutional IDs and features only."""
from collections import Counter
from datetime import datetime, timezone
import codecs, gzip, hashlib, json, os, re, shutil, tempfile, urllib.request
from pathlib import Path

URL = "https://uhri.ohchr.org/api/uhri/export-results/export-full-en.json"
HERE = Path(__file__).resolve().parent
TARGET = HERE / "uhri"
CUES = {
    "resource": r"\b(?:budget\w*|resourc\w*|financ\w*|fund(?:ing|s)?|staff(?:ing)?|personnel)\b",
    "time": r"\b(?:by (?:the year )?(?:19|20)[0-9]{2}|within (?:\d+|one|two|three|four|five)|deadline\w*|time[- ]?(?:frame|limit)s?|timetables?)\b",
    "review": r"\b(?:monitor\w*|evaluat\w*|assess\w*|indicators?|follow[- ]?up|review\w*)\b",
    "delivery": r"\b(?:implement\w*|enforc\w*|operationali[sz]\w*|put into practice)\b",
    "local": r"\b(?:municipal\w*|local(?:ly)?|subnational|decentrali[sz]\w*|provincial|districts?|regional authorities)\b",
    "participation": r"\b(?:participat\w*|consult\w*|involv\w*|civil society|dialogue)\b",
    "remedy": r"\b(?:appeals?|remed\w*|redress|reparations?|compensation|complaints?)\b",
    "data": r"\b(?:data|statistics|disaggregat\w*|indicators?|baseline\w*)\b",
    "conjunction": r"\b(?:and|as well as)\b",
    "norm": r"\b(?:ratif\w*|accede|accession|adopt\w*|repeal\w*|amend\w*)\b",
}
MATCH = {name: re.compile(pattern,re.I) for name,pattern in CUES.items()}


def guard():
    if shutil.disk_usage(HERE).free < 3*1024**3 or (Path.home()/"Downloads/PolicyOS_Работа_1_2/Подготовка-2/.stop-local").exists():
        raise SystemExit("disk stop")


def objects(f, raw_hash, meta):
    dec = json.JSONDecoder()
    ws = re.compile(r"\s*")
    tail = ""
    opened = done = delim = False
    utf = codecs.getincrementaldecoder("utf-8-sig")()
    while True:
        guard()
        part = f.read(262144)
        raw_hash.update(part)
        meta["bytes"] += len(part)
        tail += utf.decode(part,final=not part)
        pos = 0
        while True:
            pos = ws.match(tail,pos).end()
            if pos == len(tail):
                break
            assert not done
            if not opened:
                assert tail[pos] == "["
                opened = True
                pos += 1
                continue
            if delim:
                if tail[pos] == "]":
                    done = True
                    pos += 1
                    continue
                assert tail[pos] == ","
                pos += 1
                delim = False
                continue
            try:
                row, end = dec.raw_decode(tail,pos)
            except json.JSONDecodeError:
                if not part:
                    raise
                break
            assert type(row) is dict
            pos, delim = end, True
            yield row
        tail = tail[pos:]
        if not part:
            break
    assert done and not tail.strip(), "truncated export"


def field(row,key):
    value = row.get(key)
    if value is None:
        return ""
    return "|".join(sorted(map(str,value))) if isinstance(value,list) else str(value)


def run():
    guard()
    assert not TARGET.exists() and not TARGET.is_symlink()
    raw = hashlib.sha256()
    counts,types,upr_bodies=Counter(),Counter(),Counter()
    meta = {"url":URL,"bytes":0,"utc":datetime.now(timezone.utc).isoformat(),"cues":CUES}
    with tempfile.TemporaryDirectory(dir=HERE) as tmp:
        out = Path(tmp)/"derived"
        out.mkdir()
        fields = "id doc symbol pub indexed body type cycle session state issuer position groups themes length key cues".split()
        meta["fields"]=fields
        with urllib.request.urlopen(URL,timeout=120) as response, gzip.GzipFile(filename=str(out/"rows.tsv.gz"),mode="wb",compresslevel=3,mtime=0) as g:
            assert response.status == 200 and response.getheader("Content-Type").startswith("application/json")
            meta["modified"]=response.getheader("last-modified")
            g.write(("\t".join(fields)+"\n").encode())
            for row in objects(response,raw,meta):
                counts["all"]+=1
                body=field(row,"Body")
                types[body]+=1
                if not ("UPR" in body or row.get("UprCycle") or row.get("UprSession")):
                    continue
                counts["upr_union"]+=1
                if counts["upr_union"]==1:
                    print("first fields", {k:field(row,k)[:60] for k in ("Body","UprCycle","UprPositions","UprSession","AnnotationType","Symbol")},flush=True)
                text=row.get("Text") or ""
                assert type(text) is str
                normalized=" ".join(text.casefold().split())
                key=hashlib.sha256(normalized.encode()).hexdigest() if normalized else ""
                cues=",".join(k for k,v in MATCH.items() if v.search(normalized))
                upr_bodies[(body,field(row,"AnnotationType"))]+=1
                vals=[field(row,k) for k in ("AnnotationId","DocumentId","Symbol","PublicationDate","PublicationDateOnUhri","Body","AnnotationType","UprCycle","UprSession","Countries","UprRecommendingCountry","UprPositions")]
                vals.extend([str(len(row.get("AffectedPersons") or [])),str(len(row.get("Themes") or [])),str(len(text)),key,cues])
                assert len(vals)==len(fields)
                vals=[re.sub(r"[\n\r\t]"," ",x) for x in vals]
                g.write(("\t".join(vals)+"\n").encode())
        meta.update(counts=counts,sha256=raw.hexdigest(),bodies=types,types={str(k):v for k,v in upr_bodies.items()})
        meta["derived_sha256"]=hashlib.sha256((out/"rows.tsv.gz").read_bytes()).hexdigest()
        print(counts,meta["bytes"],meta["sha256"],upr_bodies.most_common(8))
        assert counts['upr_union']>0
        (out/"frame.json").write_text(json.dumps(meta,indent=2,ensure_ascii=False)+"\n")
        guard()
        assert not TARGET.exists()
        os.rename(out,TARGET)


if __name__=="__main__":
    run()
