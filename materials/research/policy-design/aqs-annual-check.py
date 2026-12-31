"""Compare official annual summaries. Does not determine compliance or exposure."""
from pathlib import Path
from collections import defaultdict,Counter
from decimal import Decimal
import os,io,hashlib,csv,zipfile,shutil,subprocess
def guard():
 assert shutil.disk_usage(Path(os.environ["Q"])).free>=3*1024**3 and not (Path(os.environ["D"])/".stop-local").exists()
guard()
url='https://aqs.epa.gov/aqsweb/airdata/annual_conc_by_monitor_2021.zip'
b=subprocess.check_output(['curl','-fsS','--max-time','60','--max-filesize','17000000',url])
print(len(b),hashlib.sha256(b).hexdigest())
z=zipfile.ZipFile(io.BytesIO(b));info,=z.infolist()
assert info.filename=='annual_conc_by_monitor_2021.csv' and info.file_size<500_000_000
with z.open(info) as f:
 reader=csv.reader(io.TextIOWrapper(f,encoding='utf-8-sig',errors='strict',newline=''))
 head=next(reader); assert len(head)==len(set(head))
 sums=Counter();combined=defaultdict(list); target=[]; standards=Counter()
 def get(col):return head.index(col)
 keys=list(map(get,('State Code','County Code','Site Num','Parameter Code','POC','Sample Duration','Pollutant Standard','Year','Units of Measure')))
 typ=get('Event Type');mean=get('Arithmetic Mean');count=get('Observation Count')
 for i,r in enumerate(reader,1):
  assert len(r)==len(head)
  if i%30000==0:guard()
  simple=tuple(r[j] for j in keys)
  if simple[3]!='88101':continue
  flag=r[typ]
  sums[flag]+=1
  standards[simple[6],flag]+=1
  if simple[:3]==('06','057','0005'):
   target.append((simple,flag,r[mean],r[count]))
  combined[simple].append((flag,r[mean],r[count]))
print(i, sums)
print('target',len(target),[v[0][4:7]+v[1:] for v in target if v[0][6] in ('PM25 Annual 2012','PM25 24-hour 2012')])
print('flags',len(combined),Counter(tuple(sorted(a for a,b,c in v)) for v in combined.values()).most_common(9))
print('annual totals',sum(sums.values()))
diff=Counter()
for k,vals in combined.items():
 flags={flag:(Decimal(m),int(n)) for flag,m,n in vals}
 assert len(flags)==len(vals)
 for flag,(m,n) in flags.items():
  if flag.endswith('Excluded') and 'Events Included' in flags:
   inc,count=flags['Events Included']
   diff[(flag,m!=inc,n!=count)]+=1
print(diff)
guard()
