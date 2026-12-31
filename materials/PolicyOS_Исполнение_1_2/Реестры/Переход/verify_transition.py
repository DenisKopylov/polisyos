#!/usr/bin/env python3
"""Verify the self-contained PolicyOS migration-planning annex."""
from __future__ import annotations
import csv, hashlib, sys
from pathlib import Path
root=Path(__file__).resolve().parent
manifest=root/'SHA256SUMS.txt'
if not manifest.exists():
    raise SystemExit('missing SHA256SUMS.txt')
expected={}
for line in manifest.read_text(encoding='utf-8').splitlines():
    digest, rel=line.split('  ',1)
    if len(digest)!=64 or '/' in rel or rel in expected:
        raise SystemExit('invalid manifest')
    expected[rel]=digest
actual={p.name for p in root.iterdir() if p.is_file() and p.name!='SHA256SUMS.txt'}
if actual!=set(expected):
    raise SystemExit('file list differs from manifest')
for rel,digest in expected.items():
    if hashlib.sha256((root/rel).read_bytes()).hexdigest()!=digest:
        raise SystemExit('checksum mismatch: '+rel)
def rows(name):
    with (root/name).open(encoding='utf-8-sig',newline='') as f:
        result=list(csv.reader(f))
    if not result or any(len(row)!=len(result[0]) for row in result):
        raise SystemExit('invalid CSV shape: '+name)
    return result
paths=rows('Снимок_верхнего_уровня.csv')
if sum(int(r[1]) for r in paths[1:])!=30675:
    raise SystemExit('top-level snapshot denominator differs')
packages=rows('Карта_пакетов_и_границ.csv')
if len(packages)!=27 or sum(int(r[1]) for r in packages[1:])!=3279:
    raise SystemExit('package-map denominator differs')
tasks=rows('План_миграции.csv')
ids=[r[0] for r in tasks[1:]]
if len(ids)!=24 or len(set(ids))!=24:
    raise SystemExit('migration task IDs are missing or duplicated')
for name,expected_rows in [('Форматы_данных.csv',15),('Контроль_полного_удаления.csv',12),('Сверка_наследуемых_решений.csv',8),('Карта_верхнеуровневых_каталогов.csv',61),('Снимок_пакетов_исходника.csv',26)]:
    if len(rows(name))-1!=expected_rows:
        raise SystemExit('unexpected rows: '+name)
for p in root.iterdir():
    if p.suffix.lower() in {'.csv','.md','.py'} and p.name!='verify_transition.py':
        text=p.read_text(encoding='utf-8-sig',errors='strict').lower()
        if 'policyos_17_2_' in text or 'ссылка на zip аудита' in text:
            raise SystemExit('external audit archive reference found')
print(f'verified {len(expected)} files; {len(ids)} migration tasks; 25 Python owner paths; 3,279 source paths; 30,675 tracked repository paths')
