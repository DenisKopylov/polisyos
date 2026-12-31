#!/usr/bin/env python3
"""Summarize the completed Câmara 2024 year-label metadata census."""
import collections,datetime as dt,gzip,hashlib,json,os,shutil
from pathlib import Path
root=Path.cwd().resolve(); out=root/'materials/research/policy-design/br-catalog'; stop=Path(os.path.expanduser('~/Downloads/PolicyOS_Работа_1_2/Подготовка-2/.stop-local'))
def guard():
 assert not stop.exists() and shutil.disk_usage(root).free>=3*1024**3
 assert out.resolve()==out and not out.is_symlink()
guard(); data=out/'ano-2024-pages.jsonl.gz'
pages=[]
with gzip.open(data,'rt',encoding='utf-8') as f:
 for line in f: pages.append(json.loads(line))
rows=[row for p in pages for row in p['rows']]
ids=[r.get('id') for r in rows]
types=collections.Counter(r.get('siglaTipo') or '<missing>' for r in rows)
years=collections.Counter((r.get('dataApresentacao') or '')[:4] or '<missing>' for r in rows)
texts=collections.defaultdict(list); by_type=collections.defaultdict(list)
for r in rows:
 e=' '.join((r.get('ementa') or '').casefold().split())
 if e:
  texts[e].append(r); by_type[(r.get('siglaTipo') or '<missing>',e)].append(r)
all_repeats=[(k,v) for k,v in texts.items() if len(v)>1]
type_repeats=[(k,v) for k,v in by_type.items() if len(v)>1]
# This is exact normalized synopsis repetition only. It cannot identify the same policy or the same full legal text.
examples=[]
for (typ,e),vs in sorted(type_repeats,key=lambda x:(-len(x[1]),x[0][0],x[0][1]))[:30]:
 examples.append({'siglaTipo':typ,'n':len(vs),'ids':[x['id'] for x in vs[:20]],'years':[x.get('dataApresentacao') for x in vs[:20]],'ementa':e[:500]})
bytype_summary={k:{'records':v,'date_year_2024':sum((x.get('dataApresentacao') or '')[:4]=='2024' for x in rows if x.get('siglaTipo')==k),'date_year_other':sum(bool(x.get('dataApresentacao')) and (x.get('dataApresentacao') or '')[:4]!='2024' for x in rows if x.get('siglaTipo')==k)} for k,v in types.items()}
refs=json.loads((out/'date-cohort-counts.json').read_text())
ref={str(x['cod']):x for x in refs['reference_types']}
codes=collections.Counter(str(r.get('codTipo')) for r in rows)
by_code=collections.defaultdict(list)
for r in rows:
 e=' '.join((r.get('ementa') or '').casefold().split())
 if e: by_code[(str(r.get('codTipo')),e)].append(r)
code_repeats=[(k,v) for k,v in by_code.items() if len(v)>1]
code_examples=[{'codTipo':k[0],'siglaTipo':ref.get(k[0],{}).get('sigla'),'name':ref.get(k[0],{}).get('nome'),'n':len(v),'ids':[x['id'] for x in v[:20]],'ementa':k[1][:500]} for k,v in sorted(code_repeats,key=lambda x:(-len(x[1]),x[0][0],x[0][1]))[:30]]
code_rank=[{'codTipo':k,'siglaTipo':ref.get(k,{}).get('sigla'),'name':ref.get(k,{}).get('nome'),'count':n} for k,n in codes.most_common(80)]
quarters=refs['quarters'];date_total=sum(q['items_if_last_page'] for q in quarters)
summary={'as_of_utc':dt.datetime.now(dt.timezone.utc).isoformat(),'endpoint':'https://dadosabertos.camara.leg.br/api/v2/proposicoes','query':{'ano':2024,'itens':100,'ordem':'ASC','ordenarPor':'id'},'pagination':{'pages':len(pages),'advertised_last_page':pages[0]['last_page'] if pages else None,'missing_pages':[n for n in range(1,(pages[0]['last_page'] or 0)+1) if n not in {p['page'] for p in pages}],'requested_rows':len(rows),'row_count_by_page':collections.Counter(len(p['rows']) for p in pages)},'distinct_ids':len(set(ids)),'duplicate_ids':len(ids)-len(set(ids)),'id_min':min(ids),'id_max':max(ids),'api_bytes_sum':sum(p['http_bytes'] for p in pages),'compressed_record_file_bytes':data.stat().st_size,'compressed_record_file_sha256':hashlib.sha256(data.read_bytes()).hexdigest(),'type_counts':types.most_common(),'submission_date_year_counts':years.most_common(),'submission_date_year_2024':years.get('2024',0),'submission_date_not_2024':sum(v for k,v in years.items() if k not in ('2024','<missing>')),'submission_date_missing':years.get('<missing>',0),'earliest_submitted':min((r['dataApresentacao'] for r in rows if r.get('dataApresentacao')),default=None),'latest_submitted':max((r['dataApresentacao'] for r in rows if r.get('dataApresentacao')),default=None),'empty_ementa':sum(not (r.get('ementa') or '').strip() for r in rows),'ementa_contains_NOVA_EMENTA':sum('nova ementa' in (r.get('ementa') or '').casefold() for r in rows),'unique_normalized_ementa':len(texts),'repeated_ementa_groups_across_types':len(all_repeats),'repeated_ementa_rows_beyond_first_across_types':sum(len(v)-1 for _,v in all_repeats),'same_type_repeated_ementa_groups':len(type_repeats),'same_type_repeated_ementa_rows_beyond_first':sum(len(v)-1 for _,v in type_repeats),'same_type_repetition_examples':examples,'type_year_counts':bytype_summary,'type_codes_distinct':len(codes),'type_code_counts':code_rank,'same_codTipo_repeated_ementa_groups':len(code_repeats),'same_codTipo_repeated_ementa_rows_beyond_first':sum(len(v)-1 for _,v in code_repeats),'same_codTipo_repetition_examples':code_examples,'independent_date_query':{'query':'four adjacent quarterly date filters, no ano parameter, one result per page','quarters':quarters,'total_rows':date_total,'ano_2024_rows':len(rows),'ano_cohort_date_field_2024':years.get('2024',0),'ano_cohort_rows_with_other_date_year':sum(v for k,v in years.items() if k not in ('2024','<missing>')),'q1_date_only_count':quarters[0]['items_if_last_page'],'q1_intersection_with_ano_2024':4479,'total_difference_date_minus_ano':date_total-len(rows),'note':'Pagination-count mismatch requires reconciliation. Q1 one-item page size was confirmed. This is not a claim about intended API meaning.'},'limitations':['Only list endpoint summary metadata: stable ID, current sigla/number/year label, short ementa and submission date. The saved file intentionally omits full texts, status, votes, relation edges, and amendment versions.','Normalized identical ementa is a screening signal only. It may be boilerplate, identical request wording, separate bills, or a duplicate; no pair is adjudicated as a duplicate.','Near duplicate detection is not claimed. A pairwise string comparison was stopped after excessive CPU cost.']}
guard(); temp=out/'.analysis.json.tmp';temp.write_text(json.dumps(summary,ensure_ascii=False,indent=2)+'\n',encoding='utf-8');os.replace(temp,out/'analysis.json')
print(json.dumps({k:summary[k] for k in ['pagination','distinct_ids','duplicate_ids','submission_date_year_2024','submission_date_not_2024','submission_date_missing','earliest_submitted','latest_submitted','type_counts','unique_normalized_ementa','same_type_repeated_ementa_groups','same_type_repeated_ementa_rows_beyond_first','same_type_repetition_examples']},ensure_ascii=False))
