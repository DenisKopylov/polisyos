import io,sys,zipfile,hashlib,re,collections,json
from xml.etree import ElementTree as et
b=sys.stdin.buffer.read()
z=zipfile.ZipFile(io.BytesIO(b))
sheets=[k.get('name') for k in et.fromstring(z.read('xl/workbook.xml')).findall('.//{*}sheet')]
import openpyxl,datetime
w=openpyxl.load_workbook(io.BytesIO(b),read_only=True,data_only=True,keep_links=False)
sheet=w.worksheets[1]
sheet.reset_dimensions()
rows=sheet.iter_rows(values_only=True,max_col=19)
header=next(rows)
older=header[0].startswith('Older')
fields=['Jurisdiction','Decision Date','Decision','Link Status','Lead Case','Received Date','Start Date','Procedure','Type of Casework']
ix=[0]+[header.index(c) for c in fields]
roster=collections.defaultdict(list)
unkeyed=0
blank_types=collections.Counter()
for values in rows:
 if values[0] is None:
  if any(x is not None for x in values):blank_types[str(values[1])]+=1
  unkeyed+=int(any(x is not None for x in values))
  continue
 id,*row=[values[i] for i in ix]
 roster[str(id).strip()].append(row)
w.close()
printable={'sha256':hashlib.sha256(b).hexdigest(),'sheet':sheet.title,'nonempty_without_key':unkeyed,'rows':sum(map(len,roster.values())),'unique':len(roster),'ambiguous_rows':sum(len(v) for v in roster.values() if len(v)!=1)}
data={k:v[0] for k,v in roster.items() if len(v)==1}
c=collections.Counter
def valid(date):
 return isinstance(date,(datetime.date,datetime.datetime))
printable.update(jurisdiction=c(str(r[0]) for r in data.values()),links=c(str(r[3]) for r in data.values()),with_lead=c(str(r[3]) for r in data.values() if r[4] is not None),by_decision=c(str((r[0],r[2])) for r in data.values()),dates=c(str((r[0],valid(r[1]),valid(r[5]),valid(r[6]))) for r in data.values()))
edge=collections.Counter()
families=collections.defaultdict(list)
for key,r in data.items():
 if r[4] is None:continue
 lead=str(r[4]).strip()
 if lead==key:
  edge['self']+=1
  continue
 if lead not in data:
  edge['missing_or_ambiguous']+=1
  continue
 a=data[lead]
 edge['resolved']+=1
 edge['parent_is_'+str(a[3])]+=1
 if a[0]!=r[0]:edge['different_jurisdiction']+=1
 if a[7]!=r[7]:edge['different_procedure']+=1
 if a[8]!=r[8]:edge['different_type']+=1
 if valid(a[1]) and valid(r[1]):
  edge['same_date' if a[1]==r[1] else 'different_date']+=1
 if a[2] is not None and r[2] is not None:
  edge['same_outcome' if a[2]==r[2] else 'different_outcome']+=1
  if a[1]==r[1] and valid(a[1]) and a[2]!=r[2]:edge['same_date_diff_outcome']+=1
  if a[1]==r[1] and valid(a[1]) and a[2]!=r[2] and a[8]==r[8] and a[0]==r[0]:edge['same_date_type_jur_diff_outcome']+=1
 families[lead].append(r)
printable.update(edge=edge,reached_leads=len(families),groups_with_mixed_outcomes=sum(len(set(v[2] for v in [data[k]]+cs if v[2] is not None))>1 for k,cs in families.items()))
strict=collections.Counter(); opposite=collections.Counter()
groups=collections.defaultdict(list)
for key,r in data.items():
 if r[3]!='Child':continue
 strict['children']+=1
 lead=str(r[4]).strip()
 if r[4] is None:strict['no_pointer']+=1;continue
 if lead not in data:strict['no_unique_target']+=1;continue
 a=data[lead]
 if a[3]!='Lead':strict['not_lead']+=1;continue
 strict['Child to Lead']+=1
 if not valid(a[1]) or not valid(r[1]) or r[1]!=a[1] or a[0]!='Transferred' or r[0]!='Transferred' or r[8]!=a[8] or r[7]!=a[7] or not a[7] or not a[8]: continue
 strict['role_date_type_procedure']+=1
 if a[2] in ('Allowed','Dismissed') and r[2] in ('Allowed','Dismissed'):
  groups[lead].append(r)
  strict['binary']+=1
  if a[2]!=r[2]:
   strict['opposite']+=1
   opposite[r[8]]+=1
   strict['lead_'+a[2]]+=1
strict['groups']=len(groups)
strict['groups_mixed']=sum(any(r[2]!=data[k][2] for r in cs) for k,cs in groups.items())
assert strict['children']==sum(strict[x] for x in ['Child to Lead','no_pointer','no_unique_target','not_lead'])
printable.update(strict=strict,opposite=opposite,blank_casework=blank_types)
print(json.dumps(printable,indent=2,ensure_ascii=False))
