"""Read a Brazilian SIOP annual ASCII archive on stdin. Emit counted contrasts."""
import zipfile,io,sys,csv,hashlib,collections,json
from decimal import Decimal
src=sys.stdin.buffer.read()
z=zipfile.ZipFile(io.BytesIO(src))
def get(f):
 return csv.DictReader(io.TextIOWrapper(z.open(f),encoding="cp1252",errors="strict",newline=""),delimiter=";")
def rows(name):
 return get(next(f for f in z.namelist() if name in f))
names='exercicio tipocaptacao esfera unidadeorcamentaria funcao subfuncao programa acao localizador codigo_po'.split()
def key(d):
 return tuple(d[x].strip() for x in names)
from datetime import datetime
def amount(d,x):
 v=d[x].strip().replace(',','.')
 if not v:return None
 n=Decimal(v)
 assert n.is_finite()
 return n
def identity(d):
 k=key(d)
 kind=k[1].replace('Captação por ','').replace('Perguntas Estruturadas ','')
 assert kind==('Plano Orçamentário' if k[-1] else 'Localizador'),(k,kind)
 return (k[0],kind)+k[2:]
cases=collections.defaultdict(list)
for d in rows('FisicoFinanceiro'):
 cases[identity(d)].append(d)
year,={k[0] for k in cases}
form,question,stem={'2024':('64','4','O alcance da meta física foi influenciado'), '2025':('67','1','1) O processo orçamentário influenciou')}[year]
q=collections.defaultdict(list)
qrows=0
for d in rows('Perguntas'):
 qrows+=1
 if d['num_questionario'].strip()==form and d['num_pergunta'].strip()==question:
  assert d['desc_pergunta'].strip().startswith(stem)
  q[identity(d)].append(d['desc_resposta'].strip())
assert not set(q)-set(cases)
def check(d):
 if d['elementosemcaptacao'].strip()!='N':return 'no collection'
 if d['codigo_po'].strip()=='0000':return 'PO 0000'
 suffix='_po' if d['codigo_po'].strip() else ''
 if not d['produto'+suffix].strip() or not d['unidademedida'+suffix].strip():return 'no product or unit'
 if any(amount(d,n) is None or amount(d,n)<=0 for n in ['qtdemetaloa','qtdemetaatual']):return 'absent or nonpositive plan'
 a=amount(d,'realizadoloa')
 if a is None or a<0:return 'absent or negative realized'
 if not d['dataapuracaorealizadoloa'].strip():return 'missing date'
 datetime.strptime(d['dataapuracaorealizadoloa'].strip(),'%d/%m/%Y')
 return 'paired'
def mark(a,x,y):
 return ['below both','newly meets','no longer meets','meets both'][2*int(a>=x)+int(a>=y)]
slices={}
examples={}
for k,ds in cases.items():
 s=slices.setdefault(k[1],{name:collections.Counter() for name in ['denominator','LOA vs current','LOA vs internal','current vs internal','agreement','answers','answer and change']})
 if len(ds)>1:
  s['denominator']['ambiguous rows']+=len(ds)
  continue
 d,=ds
 quality=check(d)
 s['denominator'][quality]+=1
 if quality!='paired':continue
 a,b,c,h=(amount(d,n) for n in ['realizadoloa','qtdemetaloa','qtdemetaatual','reprogramadofisico'])
 flip=mark(a,b,c)
 s['LOA vs current'][flip]+=1
 s['agreement']['same threshold' if b==c else 'different thresholds']+=1
 ans=q.get(k,[])
 aa=ans[0] if len(ans)==1 else ('ambiguous' if ans else 'absent')
 s['answers'][aa]+=1
 s['answer and change'][aa+' | '+flip]+=1
 if h is not None and h>0:
  s['LOA vs internal'][mark(a,b,h)]+=1
  s['current vs internal'][mark(a,c,h)]+=1
 if flip in ('newly meets','no longer meets') and flip not in examples:
  examples[flip]=[k,str(a),str(b),str(c),str(h),d['dataapuracaorealizadoloa'].strip(),aa]
for s in slices.values():
 assert s['denominator']['paired']==sum(s['LOA vs current'].values())==sum(s['answers'].values())
 assert sum(s['LOA vs internal'].values())==sum(s['current vs internal'].values())
assert sum(sum(s['denominator'].values()) for s in slices.values())==sum(map(len,cases.values()))
print(json.dumps(dict(year=year,archive=hashlib.sha256(src).hexdigest(),files=z.namelist(),physical_rows=sum(map(len,cases.values())),keys=len(cases),question_rows=qrows,questionnaire=form,budget_question=question,answer_keys=len(q),examples=examples,slices=slices),ensure_ascii=False,indent=2))
