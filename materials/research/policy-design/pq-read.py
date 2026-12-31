"""House of Commons. Compare the public written response texts within grouped questions."""
import collections,datetime as dt,gzip,hashlib,html,json,os,pathlib,re,shutil,subprocess,time
root=pathlib.Path(__file__).resolve().parent
def guard():
 if shutil.disk_usage(root).free<=3*1024**3 or (pathlib.Path(os.environ['D'])/'.stop-local').exists():raise SystemExit("STOP")
def fields(row):
 def clean(field):
  raw=row.get(field)
  if raw is None:return None
  return ' '.join(html.unescape(re.sub(r'<[^>]*>', ' ', raw)).split())
 return {**{k:row.get(k) for k in ('id','dateTabled','uin','answeringBodyId','dateAnswered','isNamedDay','dateForAnswer','dateHoldingAnswer','answerIsHolding','dateAnswerCorrected','answerIsCorrection','attachmentCount','groupedQuestionsDates','groupedQuestions')},**{k:clean(k) for k in ('questionText','answerText','originalAnswerText')}}
def get(url):
 guard()
 b=subprocess.check_output(['curl','--fail','--silent','--show-error','--max-time','55','--retry','3','--retry-delay','3',url])
 return hashlib.sha256(b).hexdigest(),json.loads(b)
url="https://questions-statements-api.parliament.uk/api/writtenquestions/questions?house=Commons&answeredWhenFrom=2024-07-01&answeredWhenTo=2024-12-31&includeQuestionGrouping=true&includeTotalResults=true"
if __name__=='__main__':
 guard()
 seen=set(); k=0; expected=None; manifest=[]
 try:
  with gzip.open(root/'pq24.jsonl.gz','xt',compresslevel=5) as out:
   while expected is None or k<expected:
    full=url+'&take=500&skip='+str(k)
    digest,r=get(full);total=r['totalResults']
    if expected is None: expected=total
    count=len(r['results'])
    assert expected==total and 0<count<=min(500,total-k),(total,expected,k,count)
    for row in r['results']:
     v=row['value']
     assert v['id'] not in seen and v['house']=='Commons' and '2024-07-01'<=v['dateAnswered'][:10]<='2024-12-31', (k,v['id'],v['house'],v['dateAnswered'])
     seen.add(v['id']);out.write(json.dumps(fields(v),ensure_ascii=False,separators=(',',':'))+'\n')
    manifest.append([full,digest,count]);k+=count
    print(k,expected,flush=True);time.sleep(.65)
   assert len(seen)==k==expected
 finally:
  guard()
  with (root/'pq24-pages.json').open('x') as f:json.dump(manifest,f,indent=1)
