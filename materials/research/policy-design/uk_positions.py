"""Check positions on each row of two pinned UK UPR reports in memory."""
from collections import Counter
from pathlib import Path
import hashlib
import io
import json
import os
import re
import shutil
import urllib.request
from pypdf import PdfReader
from pypdf._text_extraction import mult


def pages(url, expected):
    assert shutil.disk_usage(Path(__file__).resolve().parent).free>3*1024**3
    assert not (Path.home()/"Downloads/PolicyOS_Работа_1_2/Подготовка-2/.stop-local").exists()
    with urllib.request.urlopen(url,timeout=35) as res:
        data=res.read(5000000)
    assert hashlib.sha256(data).hexdigest()==expected, "Different source version, review layout before reuse"
    for n,page in enumerate(PdfReader(io.BytesIO(data)).pages,1):
        values=[]
        def visit(s,cm,tm,d,f):
            x,y=mult(tm,cm)[4:]
            if s.strip():
                values.append((round(x,2),round(y,2),s.strip()))
        page.extract_text(visitor_text=visit)
        yield n, values


def reconcile():
    earlier = {}
    for n,p in pages('https://assets.publishing.service.gov.uk/media/642158d7ba5ac9000cb1a949/addendum-uks-response-fourth-universal-periodic-review.pdf','e980d2aba9507bd6489fcab0fac7fb8b1e292d5267bf2a248ad5ab6f3320f696'):
        for x,y,s in p:
            if not 124<x<153 or s not in ('Support','Partially','Note'):
                continue
            line="".join(u.strip() for a,b,u in sorted(p) if a<116 and abs(b-y)<1.5)
            if not line:
                if s=='Support':
                    # second line of a label split over two lines
                    assert any(124<a<153 and v=='Partially' and 0<b-y<16 for a,b,v in p)
                    continue
                assert s=="Note" and n==9 and abs(y-741.58)<0.1
                # The status cell is lower than its neighbouring number.
                line="".join(u for a,b,u in sorted(p) if a<116 and abs(b-759.84)<1)
                assert line=="43.224"
            assert re.fullmatch(r"43\.\d+",line)
            num=int(line[3:])
            assert num not in earlier
            earlier[num]=(n,{"Support":"Supported","Note":"Noted","Partially":"Partially"}[s])
    later={}
    for n,p in pages('https://assets.publishing.service.gov.uk/media/68a5c3489dc94e840696a3cb/Universal_Periodic_Review_Mid-Term_Report_UK_Response_2025.pdf','00fed6565e489e6b03b14dc7c9fd925f1ce0ff2034cbf0f57fce2ece7a224019'):
        if n==1:
            continue
        ys=sorted({y for x,y,s in p if 362<x<392 and y<(410 if n==2 else 459) and s in ("Noted","Partially","Supported")},reverse=True)
        for y in ys:
            ident="".join(u for a,b,u in sorted(p) if a<103 and abs(b-y)<3 and u.isnumeric())
            if not ident and n==105 and abs(y-450.48)<.1:
                assert any(u=="Kazakhstan" and 108<a<118 and abs(b-y)<.1 for a,b,u in p)
                # Candidate inferred by placement. Exclude from confirmed ID count.
                ident="248"
            if not ident:
                assert any(362<a<392 and u=="Partially" and 0<b-y<16 for a,b,u in p),(n,y)
                continue
            labels=[u for a,b,u in sorted(p) if (362<a<392 or 531<a<555) and abs(y-b)<3 and u in ("Supported","Noted","Partially")]
            assert len(labels)==2 and int(ident) not in later,(n,ident,labels)
            later[int(ident)]=(n,*labels)
    assert set(earlier)==set(later)==set(range(1,303))
    drift = [dict(number=n,old=earlier[n],retrospective=later[n]) for n in earlier if earlier[n][1]!=later[n][1]]
    print("initial",Counter(v for p,v in earlier.values()))
    print("retrospective",Counter(a for p,a,b in later.values()))
    print("current",Counter(b for p,a,b in later.values()))
    print("drift",drift)
    print("later table pairs",Counter((a,b) for p,a,b in later.values()))
    print("initial and later pairs excluding unnumbered",Counter((earlier[n][1],later[n][2]) for n in earlier if n!=248))
    print("explicit later status changes",[(n,p,a,b) for n,(p,a,b) in later.items() if a!=b and a=='Supported'])


if __name__ == "__main__":
    reconcile()
