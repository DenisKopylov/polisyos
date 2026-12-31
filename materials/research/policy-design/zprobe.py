import runpy
from fractions import Fraction as F
from polisyos.foundry.methods.catalog.causal.data_fusion import fuse_experimental_observational,multi_study_fusion
from polisyos.foundry.methods.catalog.causal.id_engine import z_id_algorithm
from polisyos.ir.analytics.data_fusion import FusionDataset
dag=runpy.run_path('tests/unit/foundry/methods/catalog/causal/test_data_fusion.py')['_dag']
for edges,z in [([("X","Y")],["X"]),([("X","M"),("M","Y")],["M"]),([("X","M"),("M","Y")],[])]:
    args=dict(graph=dag(edges),treatment="X",outcome="Y")
    ds=FusionDataset(dataset_ref="study-A",domain_id="domain-A",n_obs=1000,available_interventions=tuple(z))
    m=multi_study_fusion(datasets=[ds],**args)
    x=z_id_algorithm(treatment=frozenset({"X"}),outcome=frozenset({"Y"}),graph=args["graph"],z_interventions=frozenset(z),dataset_ref="obs")
    r=fuse_experimental_observational(exp_interventions=z,obs_data_ref="obs",exp_data_ref="trial",**args)
    print(z,x.status,x.estimand_ast.to_latex() if x.estimand_ast else None)
    print("  mZ",m.is_identified,m.required_datasets,m.required_interventions,m.fusion_formula_latex)
    print("  z",r.is_identified,r.required_datasets,r.required_interventions,r.fusion_formula_latex)
    if x.estimand_ast:
        for leaf in x.estimand_ast.collect_distribution_refs():
            print(" ",leaf.dataset_ref,leaf.domain,leaf.variables,leaf.conditioning,leaf.intervention_set)
def risks(mlaw):return [F(1,10)*(1-p)+F(9,10)*p for p in mlaw]
assert risks([F(1,5),F(4,5)])==[F(13,50),F(37,50)]
assert risks([F(2,5),F(3,5)])==[F(21,50),F(29,50)]
assert risks([F(1,2)]*2)==[F(1,2)]*2
print("oracle reference cases pass")
