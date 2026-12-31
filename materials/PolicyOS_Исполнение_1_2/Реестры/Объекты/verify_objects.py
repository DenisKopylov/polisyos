#!/usr/bin/env python3
"""Verify the self-contained PolicyOS program-object register."""
from __future__ import annotations
import csv, gzip, hashlib, sys
from collections import Counter
from pathlib import Path

ROOT=Path(__file__).resolve().parent
EXPECTED={
 'Все_программные_объекты.csv.gz':425843,
 'Очередь_проверки_средних_высоких_сигналов.csv.gz':6655,
 'Рецензии_по_объектам.csv.gz':1190,
 'Связность_классов.csv.gz':20529,
 'Файлы_и_сверка_ревизии.csv.gz':30675,
 'Изменившиеся_после_снимка.csv':4,
}

def fail(message:str)->None:
    raise SystemExit(message)

def main()->int:
    manifest=ROOT/'SHA256SUMS.txt'
    if not manifest.is_file():fail('SHA256SUMS.txt is missing')
    rows=[]
    for line in manifest.read_text(encoding='utf-8').splitlines():
        digest,sep,name=line.partition('  ')
        if not sep or len(digest)!=64 or Path(name).name!=name or name=='SHA256SUMS.txt':fail('invalid manifest line')
        path=ROOT/name
        if not path.is_file():fail(f'missing {name}')
        h=hashlib.sha256()
        with path.open('rb') as stream:
            for block in iter(lambda:stream.read(1024*1024),b''):h.update(block)
        if h.hexdigest()!=digest:fail(f'hash mismatch for {name}')
        rows.append(name)
    actual={p.name for p in ROOT.iterdir() if p.is_file() and p.name!='SHA256SUMS.txt'}
    if set(rows)!=actual:fail('manifest does not cover the complete folder')
    identity=set()
    with gzip.open(ROOT/'Все_программные_объекты.csv.gz','rt',encoding='utf-8-sig',newline='') as stream:
        reader=csv.DictReader(stream)
        required={'object_id','path','line_start','line_end','kind','qualified_name','structural_action','file_freshness'}
        if not required<=set(reader.fieldnames or []):fail('object schema lacks required fields')
        n=0; freshness=Counter()
        for row in reader:
            n+=1; freshness[row['file_freshness']]+=1
            oid=row['object_id']
            if not oid or oid in identity:fail('duplicate or empty object ID')
            identity.add(oid)
            p=Path(row['path'])
            if p.is_absolute() or '..' in p.parts:fail('unsafe source path')
        if n!=EXPECTED['Все_программные_объекты.csv.gz']:fail(f'wrong full object count {n}')
        if freshness!=Counter({'same_blob_as_catalog':425691,'file_changed_since_catalog':152}):fail(f'wrong freshness counts {freshness}')
    queue_ids=set(); proposal=0; changed_candidates=0
    with gzip.open(ROOT/'Очередь_проверки_средних_высоких_сигналов.csv.gz','rt',encoding='utf-8-sig',newline='') as stream:
        reader=csv.DictReader(stream)
        for row in reader:
            queue_ids.add(row['object_id']);proposal+=bool(row['proposal_action'])
            changed_candidates+=row['file_freshness']!='same_blob_as_catalog'
    if len(queue_ids)!=EXPECTED['Очередь_проверки_средних_высоких_сигналов.csv.gz']:fail('duplicate candidate IDs')
    if proposal!=670 or changed_candidates!=1:fail('candidate/proposal or freshness count mismatch')
    reviews=Counter(); opinions=0
    with gzip.open(ROOT/'Рецензии_по_объектам.csv.gz','rt',encoding='utf-8-sig',newline='') as stream:
        for row in csv.DictReader(stream):reviews[row['object_id']]+=1;opinions+=1
    if opinions!=1190 or len(reviews)!=1162 or sum(n>1 for n in reviews.values())!=24:fail('review denominator mismatch')
    for name,wanted in EXPECTED.items():
        if name=='Все_программные_объекты.csv.gz':continue
        opener=gzip.open if name.endswith('.gz') else open
        with opener(ROOT/name,'rt',encoding='utf-8-sig',newline='') as stream:
            n=sum(1 for _ in csv.DictReader(stream))
        if n!=wanted:fail(f'{name} has {n} rows, expected {wanted}')
    print(f'OK {len(actual)} files; {len(identity)} objects; {len(queue_ids)} queue IDs; {opinions} reviews; all hashes and row counts verified')
    return 0
if __name__=='__main__':sys.exit(main())
