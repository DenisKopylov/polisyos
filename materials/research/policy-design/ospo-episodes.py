from pathlib import Path
import datetime, hashlib, json, re, html, os, shutil, subprocess, time
q=Path(os.environ['Q'])
def guard():
 assert shutil.disk_usage(q).free>3221225472 and not (Path(os.environ['D'])/'.stop-local').exists()
def get(name):
 guard()
 u=f"https://www.ospo.noaa.gov/data/messages/{name[:4]}/{name[4:6]}/MSG_{name}.html"
 b=subprocess.check_output(['curl','-fsSL','--max-time','18','--max-filesize','400000',u])
 s=' '.join(html.unescape(re.sub('<[^>]*>', ' ',b.decode('utf-8','replace'))).split())
 return u,hashlib.sha256(b).hexdigest(),s

import itertools,collections,sys
# Human extraction. Only announcements about the same product/episode compete.
ledger={
"20220516_1123":{"fall":"Oct15-Nov11","summer":"Sep6"},
"20220524_2035":{"june":"test"},
"20220729_1401":{"summer":"Sep6","summer.GRB.ABI":"18","summer.GRB.GLM":"17"},
"20220908_1356":{"summer":"Sep8 16:01","postsummer.GRB":"until next window","postsummer.PDA":"about 6h for approved subscriptions"},
"20220927_2002":{"fall":"Oct13-Nov16"},
"20221205_1730":{"official":"planned"},
"20230104_1805":{"official":"confirmed","prior.broadcast":"disabled","prior.archive":"overlap"},
}
hashes=["28831550c36d08c0d66a207dde975bebada8bf8b560b38968448d03a1fab3a97","2477f87a883d9d086bf6b31ee00d9f38c5a00549384d3a8bb315b052573e081e","57ba2aa2436126c3bb3f847d801b9f53357bc740aea678e70975954bc87bb724","6ae0c06e8c0a443530b598ae4511089e00cfbf4c9597a2cefd32a8c312dd0d8b","acf231483914ba4f05900b150a2bc4c0362cdf72f3b6345aa543df8aa35d50c6","d783656f6556e97e3880501ad8a47fbd3d32a4bdd168d8c9b0908c6d41468bc7","9ea8e4ebe55047b1d07ff18cff50951331a48d701eefd6f8919e087f7ab36cfc"]
guard()
if "--source-check" in sys.argv:
 for n,h in zip(ledger,hashes,strict=True):
  u,v,text=get(n);assert h==v,(u,h,v);print(n,len(text),v);time.sleep(.6)
def resolve(inbox,cut):
 selected={}
 for version in inbox:
  if version>cut:continue
  for key,v in ledger[version].items():
   if key not in selected or selected[key][0]<version:selected[key]=(version,v)
 return {k:v for k,(_,v) in selected.items()}
expected={"fall":"Oct13-Nov16","summer":"Sep8 16:01","june":"test","summer.GRB.ABI":"18","summer.GRB.GLM":"17","postsummer.GRB":"until next window","postsummer.PDA":"about 6h for approved subscriptions","official":"confirmed","prior.broadcast":"disabled","prior.archive":"overlap"}
c=collections.Counter()
for inbox in itertools.permutations(ledger):
 c["orders"]+=1
 latest_arrival={}
 for key in inbox:latest_arrival.update(ledger[key])
 c['arrival_wrong']+=latest_arrival!=expected
 assert resolve(inbox,"20230104_1805")==expected
 assert resolve(inbox,"20230104_1802")['official']=='planned'
 assert resolve(inbox,"20220731_0000")['summer']=='Sep6'
 assert resolve(inbox,"20220909_0000")['fall']=='Oct15-Nov11'
 assert resolve(inbox+inbox[:1],"20230104_1805")==expected
# Independent rank count: A,C before D; A before E; F before G. B independent.
valid=sum(a<d and c<d and a<e and f<g for a,b,c,d,e,f,g in itertools.permutations(range(7)))
assert valid==525 and c['orders']==5040 and c['arrival_wrong']==5040-valid
print(c)
guard()
