from pathlib import Path
import io, os, hashlib, zipfile, shutil, subprocess, collections
from openpyxl import load_workbook
def guard():
 assert shutil.disk_usage(Path(os.environ["Q"])).free>=3*1024**3 and not (Path(os.environ["D"])/".stop-local").exists()
def book(name):
 guard()
 url='https://www.cao.go.jp/bunken-suishin/'+name
 data=subprocess.check_output(['curl','-fsSL','--max-time','42','--max-filesize','8000000',url])
 print(name,len(data),hashlib.sha256(data).hexdigest(),flush=True)
 assert sum(info.file_size for info in zipfile.ZipFile(io.BytesIO(data)).infolist())<132000000
 return load_workbook(io.BytesIO(data),data_only=True,read_only=True,keep_links=False)
register='doc/r08/db_teianbosyu_r8_06.xlsx'
intake='teianbosyu/doc/r05/tb_r5_ichiran_unite1.xlsx'
import re,unicodedata
from collections import Counter,defaultdict
def norm(s):
 return re.sub(r"\s+","",unicodedata.normalize("NFKC",str(s or "")))
def rows(name):
 w=book(name);sheet,=w.worksheets
 data=[tuple(map(norm,r)) for r in sheet.values]
 w.close();guard();return data
all_data=rows(register)
print('register',len(all_data),Counter(r[0] for r in all_data[3:]))
keyed=defaultdict(list)
for row in all_data[3:]:
 if row[0] and row[1]:keyed[row[:2]].append(row)
print('all keys',len(keyed),Counter(map(len,keyed.values())))

rt=[r for r in all_data if r[0]=='R5']
print('R5',len(rt),len({r[1] for r in rt}))
for k in ():
 for r in keyed['R5',k]:print(k,[v[:109] for v in r[11:]])
yr=defaultdict(list)
for path in ('unite1','unite2','unite3','taishougai'):
 data=rows(intake.replace('ichiran_unite1','taishougai') if path=='taishougai' else intake.replace('unite1',path))
 print(path,len([r for r in data[2:] if r[0]]), [r[0] for r in data[:4]])
 for r in data[3:]:
  if r[0]:yr[r[0]].append((path,r))
print('intake',len(yr),Counter(len(g) for g in yr.values()))
print('keys occur multiple',[(k,[v[0] for v in g]) for k,g in yr.items() if len(g)>1][:16])
print('unmatched',sorted(set(yr)-{r[1] for r in rt})[:25],sorted({r[1] for r in rt}-set(yr))[:25])


assert len(yr)==len(rt)==230 and len(keyed)==4255
assert all(len(g)==1 for g in yr.values())
print("numbers that repeat",sum(1 for k in yr if sum(1 for y,x in keyed if x==k)>1))
def filled(v):return v not in ('','―')
def group(r):return yr[r[1]][0][0]
for path in ('unite1','unite2','unite3','taishougai'):
 subset=[r for r in rt if group(r)==path]
 title=2 if path=='taishougai' else 4
 print(path,len(subset),'mismatch titles',[r[1] for r in subset if r[8]!=yr[r[1]][0][1][title]])
 print('filled 11..16', [sum(filled(r[i]) for r in subset) for i in range(11,17)])
 print('observed',Counter(''.join(str(int(filled(r[i]))) for i in range(12,17)) for r in subset))
 print('number of URLs in coordination field',len(set(r[11] for r in subset if r[11].startswith('https://'))))
 print('identical response text count',len(set(r[12] for r in subset if filled(r[12]))))
print('case 8',keyed['R5','8'][0][8],keyed['R5','8'][0][14][:480])

print('route distribution if materials unavailable',Counter(group(r) for r in rt if not filled(r[16])))
print('titles repeated in R5',len(rt)-len(set(r[8] for r in rt)))
print('duplicates across years',len(keyed)-len(set(r[8] for r in all_data[3:])))
print('different prose in later columns',[(r[1],r[13][:20]) for r in rt if filled(r[13]) and r[13]!=r[12]][:6])
guard()
