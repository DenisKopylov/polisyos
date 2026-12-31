"""Compare official daily summaries. Does not determine compliance or exposure."""
from pathlib import Path
from collections import defaultdict,Counter
from decimal import Decimal
import os,io,hashlib,csv,zipfile,shutil,subprocess
def guard():
 assert shutil.disk_usage(Path(os.environ["Q"])).free>=3*1024**3 and not (Path(os.environ["D"])/".stop-local").exists()
guard()
url='https://aqs.epa.gov/aqsweb/airdata/daily_88101_2021.zip'
b=subprocess.check_output(['curl','-fsS','--max-time','60','--max-filesize','17000000',url])
print(len(b),hashlib.sha256(b).hexdigest())
z=zipfile.ZipFile(io.BytesIO(b));info,=z.infolist()
assert info.filename=='daily_88101_2021.csv' and info.file_size<500_000_000
with z.open(info) as f:
 reader=csv.reader(io.TextIOWrapper(f,encoding='utf-8-sig',errors='strict',newline=''))
 head=next(reader); print(head)
 sums=Counter();combined=defaultdict(list); target=[]; standards=Counter()
 def get(col):return head.index(col)
 keys=list(map(get,('State Code','County Code','Site Num','Parameter Code','POC','Sample Duration','Pollutant Standard','Date Local','Units of Measure','Method Code')))
 typ=get('Event Type');mean=get('Arithmetic Mean');count=get('Observation Count')
 for i,r in enumerate(reader,1):
  assert len(r)==len(head)
  if i%30000==0:guard()
  simple=tuple(r[j] for j in keys)
  flag=r[typ]
  sums[flag]+=1
  standards[simple[6],flag]+=1
  if simple[:3]==('06','057','0005') and simple[7]=='2021-04-20':
   target.append((simple,flag,r[mean],r[count]))
  if flag!='No Events':combined[simple].append((flag,r[mean],r[count]))
print(i, sums)
print('target',len(target),target[:14])
print('flags',len(combined),Counter(tuple(sorted(a for a,b,c in v)) for v in combined.values()).most_common(9))
print('standards',standards.most_common(17))
guard()
