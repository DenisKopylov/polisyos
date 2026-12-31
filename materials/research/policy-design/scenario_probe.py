"""Compare three saved user interventions on one synthetic local run."""
from tempfile import TemporaryDirectory
from pathlib import Path
from _helpers.runtime_http import build_runtime_api_env

with TemporaryDirectory() as root:
    env = build_runtime_api_env(Path(root))
    with env['client'] as client:
        base = '/api/v1/runs/' + env['core_run_id']
        q = next(x for x in client.get(base + '/quantities').json()['quantities']
                 if x['metric_id']=='policy_cost')
        vals = []
        for suffix, factor in [('low',0.9),('constant',1),('high',1.1)]:
            sid = 'scn_changed_' + suffix
            target = dict(q, point=round(float(q['point']) * factor, 6))
            b = dict(id=sid, policy_question='Policy cost under a new cap',author='analyst',
                     model_family='operator-specified',
                     interventions=[dict(field='policy_cost', operator='set',value=target,
                                         baseline_value=q, constraint_ids=[])],
                     assumptions=[dict(id='asm_same',label='No behavior change',
                                       status='operator_assumption',
                                       lineage=dict(id='scenario:durable:assumption',status='pending',
                                                    freshness='current',summary={'source':'test'}))])
            saved = client.post(base+'/scenarios',json=b)
            assert saved.status_code == 200,(saved.status_code,saved.text[:285])
            manifest=saved.json()['scenario']
            assert manifest['interventions'][0]['value']['point'] == target['point']
            rsp=client.get(base+'/metrics',params={'scenario_id':sid})
            assert rsp.status_code == 200,(rsp.status_code,rsp.text[:285])
            returned=rsp.json()['scenario']
            assert returned['id']==sid and returned['interventions'][0]['value']['point']==target['point']
            metric=rsp.json()['metrics']['policy_cost']
            cf=metric['counterfactual']
            vals.append((sid, returned['status'], target['point'], metric['actual']['point'],
                         cf['point'], metric['delta']['point'], cf['lineage']['status'],cf['quantity_class']))
        print('scenario status set actual projected delta lineage class')
        for row in vals:
            print(*row)
        print('different inputs',len(set(x[2] for x in vals)),
              'different projections',len(set(x[4] for x in vals)))
