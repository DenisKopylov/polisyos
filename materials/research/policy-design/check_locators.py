"""Check public source locators without retaining any downloaded source."""
from pathlib import Path
import concurrent.futures
import hashlib
import json
import os
import re
import shutil
import tempfile
import time
import urllib.request
import urllib.error

root = Path(__file__).resolve().parent
def guard():
    if shutil.disk_usage(root).free < 3*1024**3 or (Path.home()/"Downloads/PolicyOS_Работа_1_2/Подготовка-2/.stop-local").exists():
        raise SystemExit(94)

def probe(link):
    guard()
    path=link.replace("https://github.com/","https://raw.githubusercontent.com/").replace("/blob/","/",1)
    if not re.fullmatch(r"https://raw.githubusercontent.com/[A-Za-z0-9._-]+/[A-Za-z0-9._-]+/[A-Za-z0-9._-]+/[A-Za-z0-9_./%+@-]+",path) or '..' in path:
        return link,{"status":"unverified_url"}
    req=urllib.request.Request(path,headers={"User-Agent":"PolicyOS-reference-check/1.0"})
    try:
        with urllib.request.urlopen(req,timeout=9) as f:
            buf=f.read(2**21+1)
            if len(buf)>2**21:
                return link,{"status":"size_unchecked"}
            return link,{"status":f.status,"lines":len(buf.splitlines()),"sha256":hashlib.sha256(buf).hexdigest()}
    except urllib.error.HTTPError as err:
        return link,{"status":err.code}
    except OSError as err:
        return link,{"status":type(err).__name__}

if __name__=="__main__":
    guard()
    notes=list(root.glob("*-[0-9][0-9].md"))+list(root.glob("review-*.md"))
    links=sorted({item.split('#')[0] for p in notes for item in re.findall(r'\]\((https://github.com/[^/\s]+/[^/\s]+/blob/[^)\s]+)',p.read_text())})
    with concurrent.futures.ThreadPoolExecutor(max_workers=3) as pool:
        data=dict(pool.map(probe,links))
    guard()
    dest=root/'oss-links.json'
    assert not dest.is_symlink() and (not dest.exists() or dest.stat().st_nlink==1)
    with tempfile.NamedTemporaryFile(dir=root,mode='w',delete=False) as f:
        json.dump({"observed_utc":time.strftime("%Y-%m-%dT%H:%M:%SZ",time.gmtime()),"sources":data},f,indent=2)
    os.replace(f.name,dest)
    print(len(data),sum(x.get("status")==200 for x in data.values()))
