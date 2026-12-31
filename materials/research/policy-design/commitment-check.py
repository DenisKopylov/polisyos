"""Compare identical first actions under different rights in the existing N4 and N6 readers."""
from pathlib import Path
import tempfile, asyncio, json, itertools
from tests._helpers.candidate_mechanism_registry import build_candidate_mechanism_case, district_funding_action, district_funding_policy
from polisyos.ir.governance.game_design import MechanismDesignSpec
from polisyos.runtime.quality.candidate_mechanism_registry import execute_candidate_mechanism_registry,read_candidate_mechanism_registry
from polisyos.runtime.quality.design_search_portfolio import _strategy_family
from polisyos.scientist.methods.search.finite_programs import FiniteProgramCandidate,FiniteProgramBudget,finite_program_schedule
with tempfile.TemporaryDirectory(prefix="policy-rights-") as directory:
    case=build_candidate_mechanism_case(Path(directory))
    refs=[]
    for label in "ABC":
        policy=district_funding_policy("program_"+label.lower(), district_funding_action("aid",target=int(label=="C")))
        game=MechanismDesignSpec(design_id="award",representation="normal_form",
              players=("agency","provider"),
              action_spaces={"agency":("pay","withdraw") if label!="B" else ("pay",),"provider":("invest","decline")})
        policy=type(policy).model_validate({**policy.model_dump(),"mechanism_design":game})
        refs.append(case.persist_grammar(policy))
    request=case.request.model_copy(update={"grammar_refs":tuple(refs),"composition_depth":1})
    ref=asyncio.run(execute_candidate_mechanism_registry(case.store,request,trust=case.trust))
    registry=read_candidate_mechanism_registry(case.store,ref,trust=case.trust)
    print("registry",registry.rule_version,len(registry.candidates))
    rows={r.policy.policy_id[-1].upper():r for r in registry.candidates if r.policy.policy_id.startswith("program_")}
    print("observed",list(rows),[x.reason_code for x in registry.excluded][:10])
    assert set(rows)==set("ABC")
    families={k:_strategy_family(r,rule_version=registry.rule_version) for k,r in rows.items()}
    print("family",families)
    assert len({r.mechanism_key for r in rows.values()})==3
    assert families["A"]==families["B"]!=families["C"]
    names={r.candidate_id:k for k,r in rows.items()}
    def trial(order,*,split,slots,strategy):
        candidates=[FiniteProgramCandidate(candidate_id=rows[k].candidate_id,
            mechanism_id=families[k]+("-binding" if split and k=="B" else ""),
            cheap_score={"A":.9,"B":.8,"C":.1}[k],effort_limit=1) for k in order]
        budget=FiniteProgramBudget(joint_trials=slots,work_units=slots)
        _,planned=finite_program_schedule(candidates,budget,strategy)
        return "".join(names[x] for x in planned)
    trials={}
    for split,slots,strategy in itertools.product((False,True),(1,2,3),("approximation_first","coverage_reserved")):
        results={trial(order,split=split,slots=slots,strategy=strategy) for order in itertools.permutations("ABC")}
        assert len(results)==1
        expected=("ACB" if strategy=="coverage_reserved" and not split else "ABC")[:slots]
        assert results=={expected},(strategy,results,expected)
        trials[f"{strategy} split={split} slots={slots}"]=expected
    print(json.dumps(trials,indent=2))
    print("72 schedules checked, prior to native program evaluation. No effects established.")
