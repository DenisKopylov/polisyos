"""Signal reliability with identical early and terminal marginals."""
from datetime import timedelta
from fractions import Fraction as F
from tempfile import TemporaryDirectory
from pathlib import Path
from math import isclose
import runpy
api=runpy.run_path("tests/unit/scientist/search/test_measurement_voi.py")
b=api["_basis"]()
d=b.model_dump(mode="python")
for opt,(high,low) in {"A":(0,10),"B":(4,4)}.items():
 d["alternatives"][opt]["loss_by_state_and_group"]={"H":{"all":high},"L":{"all":low}}
b=api["MeasurementDecisionBasis"].model_validate(d)
rows=[]
with TemporaryDirectory(prefix='policyos-reliability-') as temp:
 store=api["FileSystemCAS"](Path(temp)/"artifacts")
 src=api["_source"](store,"synthetic early regime")
 for qi in range(50,101):
  q=F(qi,100)
  for cost,ontime in [(1,F(1)),(1,F(1,2)),(F(5,2),F(1))]:
   exp=api["MeasurementExperiment"](decision_id=b.decision_id,scope=b.scope,source=src,source_addressee='synthetic analyst',access="feasible",required_precision=1,deliver_by=b.as_of+timedelta(days=5),on_time_probability=float(ontime),signal_probabilities={"H":{"early":float(q),"other":float(1-q)},"L":{"early":float(1-q),"other":float(q)}})
   p=api["_projection"](store,b,exp,total_cost=float(cost))
   assert len(p['objectives'])==1,p
   obj=p['objectives'][0]
   expected=ontime*max(0,5*q-3)-cost
   assert p["authority"]=="recommendation_only"
   rows.append((qi,float(cost),float(ontime),float(expected),obj["net_value"],obj["next_action"],obj['limitation']))
   assert isclose(obj["net_value"],float(expected),abs_tol=1e-12) and (expected>0)==(obj["next_action"]=="request_measurement"),rows[-1]
print(len(rows),'ok',sum(r[5]=='request_measurement' for r in rows))
print(*[r for r in rows if r[0] in (50,80,81,100) and (r[0]==100 or r[1:3]==(1,1))],sep="\n")
