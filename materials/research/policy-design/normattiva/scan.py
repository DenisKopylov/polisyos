from io import BytesIO
import hashlib,zipfile,json,re,sys,collections,unicodedata,xml.etree.ElementTree as ET
src=sys.stdin.buffer.read()
z=zipfile.ZipFile(BytesIO(src))
def text(e):return ' '.join(unicodedata.normalize('NFC',''.join(e.itertext())).split())
def at(e,key):return e.find('.//{*}'+key)
def ident(el):
 u=at(el,"FRBRWork")
 return at(u,'FRBRuri').get('value')
refs=re.compile(r"/(?:decretoLegge|decreto-legge)/stato/(\d{4}-\d\d-\d\d)/(\d+)/!main(?:#([\w\-]+))?",re.I)
keys=set(); samples=[]; counts=collections.Counter()
links=collections.defaultdict(set);raw=hashlib.sha256(); errors=[]
for f in sorted(z.namelist()):
 if not f.endswith('.xml'):continue
 b=z.read(f);raw.update(len(b).to_bytes(8,'big'));raw.update(b)
 counts['xml']+=1
 try:doc=ET.fromstring(b)
 except ET.ParseError as e:errors.append([f,str(e)]);continue
 key=ident(doc)
 if key in keys:counts['duplicates']+=1
 keys.add(key)
 m=at(doc,'body')
 if m is None:counts['body_absent']+=1;continue
 body=text(m).lower()
 if not body:counts['empty_body']+=1;continue
 counts['texts']+=1
 counts['body_chars']+=len(body)
 if 'restano validi' in body:counts['validi']+=1
 if 'fatti salvi' in body:counts['salvi']+=1
 counts['paragraphs']+=len(m.findall('.//{*}paragraph'))
 hit=False
 for par in m.findall('.//{*}paragraph'):
  line=text(par).lower()
  if "fatti salvi" not in line or "restano validi" not in line: continue
  hit=True;counts['selected_paragraphs']+=1
  if "abrogat" in line:counts['includes_repeal']+=1
  found=set()
  for e in par.findall('.//{*}ref'):
   match=refs.search(e.get('href',''))
   if match:
    date,number,article=match.groups()
    target=date+'/'+number
    if article:counts['article_refs']+=1
    links[target].add((key,article or ''))
    found.add(target)
  counts['with_ref' if found else 'without_ref']+=1
 if hit: counts['selected_docs']+=1
multi={k:sorted(v) for k,v in links.items() if len(set(row[0] for row in v))>1}
print(json.dumps(dict(sha256=hashlib.sha256(src).hexdigest(),content=raw.hexdigest(),counts=counts,identities=len(keys),errors=errors,targets=len(links),multi=multi,targets92=sorted(links.get("2015-07-04/92",[]))),ensure_ascii=False,indent=1))
