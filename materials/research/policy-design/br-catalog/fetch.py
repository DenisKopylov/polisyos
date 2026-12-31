#!/usr/bin/env python3
"""Fetch bounded metadata pages from the official Chamber API with resumable gzip records."""
from __future__ import annotations
import collections, datetime as dt, difflib, gzip, hashlib, json, os, re, shutil, sys, time, urllib.parse, urllib.request
from pathlib import Path

ROOT=Path.cwd().resolve()
OUT=ROOT/'materials/research/policy-design/br-catalog'
STOP=Path(os.path.expanduser('~/Downloads/PolicyOS_Работа_1_2/Подготовка-2/.stop-local'))
DATA=OUT/'ano-2024-pages.jsonl.gz'
BASE='https://dadosabertos.camara.leg.br/api/v2/proposicoes'
HEAD={'Accept':'application/json','User-Agent':'PolicyOS public research; bounded metadata study'}

def guard():
    if STOP.exists() or shutil.disk_usage(ROOT).free < 3*1024**3:
        raise SystemExit('STOP: marker present or free space below 3 GiB')
    assert OUT.resolve()==OUT and OUT.is_dir() and not OUT.is_symlink()

def read_pages():
    done={}
    if not DATA.exists(): return done
    guard()
    with gzip.open(DATA,'rt',encoding='utf-8') as f:
        for line in f:
            row=json.loads(line)
            done[int(row['page'])]=row
    return done

def req(page):
    guard()
    q=urllib.parse.urlencode({'ano':2024,'pagina':page,'itens':100,'ordem':'ASC','ordenarPor':'id'})
    u=BASE+'?'+q
    with urllib.request.urlopen(urllib.request.Request(u,headers=HEAD),timeout=35) as r:
        raw=r.read(); link=r.headers.get('Link','')
    data=json.loads(raw)
    last=re.search(r'[?&]pagina=(\d+)[^>]*>;\s*rel="last"',link)
    last_page=int(last.group(1)) if last else None
    rows=data.get('dados') or []
    return {'page':page,'last_page':last_page,'requested':q,'http_bytes':len(raw),
            'rows':[{'id':x.get('id'),'uri':x.get('uri'),'siglaTipo':x.get('siglaTipo'),
                     'codTipo':x.get('codTipo'),'numero':x.get('numero'),'ano':x.get('ano'),
                     'dataApresentacao':x.get('dataApresentacao'),'ementa':x.get('ementa')}
                    for x in rows]}

def append(row):
    guard()
    with gzip.open(DATA,'at',encoding='utf-8',compresslevel=6) as f:
        f.write(json.dumps(row,ensure_ascii=False,separators=(',',':'))+'\n')

def main():
    pages=read_pages()
    advertised=next((p.get('last_page') for p in pages.values() if p.get('last_page')),None)
    if advertised is not None:
        missing=sorted(set(range(1,advertised+1))-pages.keys())
        if not missing and len(pages)>=advertised:
            rows=sum(len(p['rows']) for p in pages.values())
            print(json.dumps({'complete':True,'pages':len(pages),'last':advertised,'rows':rows,
                              'file_bytes':DATA.stat().st_size},separators=(',',':')),flush=True)
            return
        next_page=missing[0] if missing else max(pages)+1
    else:
        next_page=1
    for _ in range(999):
        guard()
        time.sleep(1.15)
        row=req(next_page)
        if row['last_page'] is None:
            raise RuntimeError(f'No pagination rel=last on page {next_page}')
        append(row)
        pages[next_page]=row
        advertised=row['last_page']
        print(json.dumps({'page':next_page,'last':advertised,'rows':len(row['rows']),
                          'bytes':row['http_bytes']},separators=(',',':')),flush=True)
        missing=sorted(set(range(1,advertised+1))-pages.keys())
        if missing:
            next_page=missing[0]
            continue
        if len(pages)>=advertised:
            break
        next_page=max(pages)+1
    else:
        raise RuntimeError('Pagination exceeded 999 requests')
    guard()
    rows=sum(len(p['rows']) for p in pages.values())
    print(json.dumps({'complete':True,'pages':len(pages),'last':advertised,'rows':rows,
                      'file_bytes':DATA.stat().st_size},separators=(',',':')),flush=True)

if __name__=='__main__':main()
