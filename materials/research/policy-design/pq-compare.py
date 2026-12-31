import gzip,json,os,collections,re,hashlib
from pathlib import Path
qroot=Path(os.environ["Q"])
rows=[json.loads(x) for x in gzip.open(qroot/'pq24.jsonl.gz','rt')]
assert len(rows)==len({x['id'] for x in rows})==20891
def tag(d): return d["dateTabled"][:10],d["uin"]
def members(d):return tuple(sorted({tag(d)}|{(x['dateTabled'][:10],x['questionUin']) for x in d["groupedQuestionsDates"] or []}))
ix={tag(q):q for q in rows}
print("rows",len(rows),len(ix))
groups=collections.defaultdict(list)
for r in rows:
 if r["groupedQuestionsDates"]:groups[members(r)].append(r)
def closed(k):return all(m in ix and k==members(ix[m]) for m in k)
full={k:v for k,v in groups.items() if closed(k)}
def nvar(v,k):return len({r[k] for r in v})
print('groups',len(groups),sum(map(len,groups.values())),len(full),sum(map(len,full.values())), 'sizes',collections.Counter(map(len,full)))
print('field',[(k,sum(bool(r[k]) for r in rows),sum(bool(r[k]) for v in full.values() for r in v),sum(nvar(v,k)>1 for v in full.values())) for k in ('questionText','answerText','dateHoldingAnswer','answerIsHolding','dateAnswerCorrected','answerIsCorrection','originalAnswerText','attachmentCount','dateAnswered','isNamedDay','answeringBodyId')])

print("exports",sum(1 for r in rows if set(r['groupedQuestions'])!={t['questionUin'] for t in r['groupedQuestionsDates']}))
for lab,cond in [
('corr',lambda v: v[0]["dateAnswerCorrected"]),
('same text diff time',lambda v:nvar(v,"questionText")==1 and nvar(v,"isNamedDay")>1),
('holding',lambda v: v[0]['dateHoldingAnswer'] and nvar(v,'isNamedDay')>1),
('cost',lambda v: nvar(v,'isNamedDay')>1 and re.search('cost|not held|available|not collect|not possible',v[0]['answerText'],re.I)),
('dates',lambda v:nvar(v,'dateForAnswer')>1)]:
 pop=[v for v in full.values() if cond(v)];print(lab,len(pop))
 if pop:
  v=min(pop,key=lambda v:len(v)+len(v[0]['answerText'])/500)
  print([(tag(q),q['questionText'][-103:],q['isNamedDay'],q['dateForAnswer']) for q in v[:3]],v[0]['answerText'][:280])
print("date due varied",sum(nvar(v,'dateForAnswer')>1 for v in full.values()))
print("out",[(k[:3],len(v),[m for m in k if m not in ix][:2]) for k,v in groups.items() if not closed(k)])
assert set(ix)=={tag(r) for r in rows} and len(ix)==len(rows)
assert all(set(r["groupedQuestions"])=={x['questionUin'] for x in r["groupedQuestionsDates"]} for r in rows)
assert all(m in ix for k in groups for m in k)
print("shortened",sum(r["answerText"].endswith('...') for r in rows),sum(v[0]["answerText"].endswith("...") for v in full.values()))
print("asymmetric",[(list(k),[m for m in k if not ix[m]['groupedQuestions']]) for k in groups if not closed(k)])
print("dates changed",sum((v[0]['dateAnswerCorrected'] is not None) for v in full.values()))
print("truncated questions",sum(q["questionText"].endswith('...') for q in rows),max(len(q['questionText']) for q in rows))
