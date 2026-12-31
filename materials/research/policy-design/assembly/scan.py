"""Screen public Assembly written questions and published answers without saving source text."""
from collections import Counter,defaultdict
from pathlib import Path
from datetime import date
import hashlib, html, io, json, os, re, shutil, sys, unicodedata, zipfile

def guard():
    assert shutil.disk_usage(Path.cwd()).free>=3*1024**3
    assert not (Path.home()/'Downloads/PolicyOS_Работа_1_2/Подготовка-2/.stop-local').exists()
def seq(v):
    return [] if v is None else v if isinstance(v,list) else [v]
def key(x):
    raw=x.get("texte")
    if raw is None: return None
    if not isinstance(raw,str):raise ValueError(type(raw).__name__)
    cleaned=unicodedata.normalize("NFC"," ".join(html.unescape(re.sub(r"<[^>]+>", " ",raw)).split()))
    return hashlib.sha256(cleaned.encode()).digest() if cleaned else None
def jo(x):
    return (x.get("infoJO") or {}).get("dateJO")
def entries(q,what):
    return seq((q.get("textes"+what) or {}).get("texte"+what))
guard()
leg=sys.argv[1]
archive=sys.stdin.buffer.read(90*1024**2+1)
assert len(archive)<90*1024**2
ids=set(); answers=defaultdict(list); counts=Counter(); code=Counter(); route=Counter();versions=Counter();question_text=set()
samples=defaultdict(list)
def example(label,uid):
    counts[label]+=1
    if len(samples[label])<4:samples[label].append(uid)
with zipfile.ZipFile(io.BytesIO(archive)) as z:
    members=[i for i in z.infolist() if not i.is_dir()]
    for i,member in enumerate(members):
        if i%1000==0:guard()
        assert member.file_size<5*1024**2 and member.filename.endswith(".json")
        q=json.loads(z.read(member))["question"]
        uid=q["uid"];assert uid not in ids and q["identifiant"]["legislature"]==leg and q["type"]=="QE"
        ids.add(uid)
        qs=entries(q,"Question");rs=entries(q,"Reponse")
        attrs=seq((q.get("minAttribs") or {}).get("minAttrib"))
        offices={((v.get('denomination') or {}).get('organeRef')) for v in attrs}-{None}
        closure=(q.get("cloture") or {}).get("codeCloture") or "absent"
        qkeys={key(v) for v in qs}-{None};question_text.update(qkeys)
        akeys={key(v) for v in rs}-{None}
        code[closure,bool(akeys)]+=1
        route[len(offices),bool(akeys)]+=1
        versions[len(qs),len(rs)]+=1
        if len(offices)>1:example('several_offices',uid)
        if len(akeys)>1:example('several_answer_bodies',uid)
        if len(qkeys)>1:example('several_question_bodies',uid)
        if (closure=='REP_PUB')!=bool(akeys):example('response_code_mismatch',uid)
        if rs and not akeys:example('empty_answer_text',uid)
        if not qkeys:example('missing_question_text',uid)
        if not akeys:continue
        counts['answered']+=1
        for answer in akeys:
            answers[answer].append((uid,frozenset(qkeys),tuple(sorted({jo(x) for x in rs if jo(x)}))))
        firstq=min((jo(x) for x in qs if jo(x)),default=None)
        firstr=min((jo(x) for x in rs if jo(x)),default=None)
        if firstq and firstr:
            n=(date.fromisoformat(firstr)-date.fromisoformat(firstq)).days
            if n<0:example('inverted_publication_dates',uid)
            if n>180:counts['answer_after_180_days']+=1
        else:example("absent_publication_date",uid)
guard()
shared=[v for v in answers.values() if len(v)>1]
disjoint=[v for v in shared if len({x[1] for x in v})>1]
later=[v for v in disjoint if len({x[2] for x in v})>1]
def groups(p):
    return dict(groups=len(p),questions=len({q[0] for g in p for q in g}),max_size=max(map(len,p),default=0),largest=[x[0] for x in max(p,key=len,default=[])[:6]])
def triples(c):
    return [[a,b,n] for (a,b),n in sorted(c.items())]
out=dict(legislature=leg,archive_bytes=len(archive),sha256=hashlib.sha256(archive).hexdigest(),members=len(members),question_ids=len(ids),
    distinct_question_texts=len(question_text),distinct_response_texts=len(answers),counts=counts,closures=triples(code),
    offices=triples(route),versions=triples(versions),samples=samples,shared=groups(shared),different_question_sets=groups(disjoint),different_dates=groups(later))
assert len(ids)==sum(code.values())==sum(route.values())==len(members)
guard()
print(json.dumps(out,ensure_ascii=False,indent=2))
