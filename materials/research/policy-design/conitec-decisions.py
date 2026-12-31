"""Read the public Conitec decision table in memory and measure loss by grouping level."""
import hashlib,io,zipfile,urllib.request,collections,datetime,unicodedata,re
from openpyxl import load_workbook
url="https://www.gov.br/conitec/pt-br/midias/dados-em-excel/recomendacoesdaconitec_20260615.xlsx/@@download/file"
with urllib.request.urlopen(url,timeout=20) as r:
 b=r.read(1024*1024+1)
assert len(b)<1024*1024 and sum(f.file_size for f in zipfile.ZipFile(io.BytesIO(b)).infolist())<32*1024*1024
h=hashlib.sha256(b).hexdigest()
book=load_workbook(io.BytesIO(b),read_only=True,data_only=True,keep_links=False)
assert h=="0ea07b9c976896791f5c401a88e1f97e41f997d56367f6020d3b76132b951fc7"
rows=list(book["Export"].values)
titles,rows=rows[0],rows[1:]
def canon(v):
 return " ".join(unicodedata.normalize("NFKC",str(v or "")).casefold().split())
C=collections.Counter
assert len(rows)==1251 and all(len(r)==10 and isinstance(r[7],datetime.datetime) for r in rows)
assert titles[4:7]==('RECOMENDAÇÃO DA CONITEC FINAL', 'DECISÃO DO MS', 'PORTARIA')
def groups(key):
 d=collections.defaultdict(list)
 for row in rows:
  d[tuple(canon(row[i]) for i in key)].append(row)
 return d
def profile(key):
 g=groups(key)
 freq=[C(canon(r[5]) for r in items) for items in g.values()]
 mixed=[c for c in freq if len(c)>1]
 modal=sum(c.total()-max(c.values()) for c in mixed)
 return dict(keys=len(g),shared_keys=sum(len(v)>1 for v in g.values()),mixed_keys=len(mixed),
             mixed_rows=sum(c.total() for c in mixed),min_row_errors_if_one_label_per_key=modal)
profiles={"+".join(map(str,key)):profile(key) for key in [(2,),(6,),(2,6),(2,6,1),(2,6,1,9)]}
decision_differences=[(i,str(r[2]),str(r[4]),str(r[5]),r[7].date().isoformat()) for i,r in enumerate(rows,2) if canon(r[4])!=canon(r[5])]
assert [d[0] for d in decision_differences]==[453,881]
year_conflicts=[i for i,r in enumerate(rows,2) if r[7].year!=r[0]]
assert len(year_conflicts)==6
sample=groups((6,))[(canon("SCTIE/MS nº 49/2026"),)]
assert C(canon(r[5]) for r in sample)=={"incorporar":3,"não incorporar":2}
assert len(set(r[2] for r in sample))==1
result={"source":url,"sha256":h,"sheet":"Export","rows":len(rows),
 "columns":list(titles),"profiles":profiles,"authority_differences":decision_differences,
 "year_date_review_rows":year_conflicts,"portaria_49_2026_rows":len(sample),
 "rows_missing_society_report":sum(not canon(r[3]) for r in rows)}
import json
print(json.dumps(result,ensure_ascii=False,indent=2))
