import runpy
from itertools import product
ns=runpy.run_path("src/polisyos/runtime/quality/consultation.py")
for topic,comment,response in [("A","A","A"),("A","B","A"),("A","A","B"),("A","A",None)]:
    r=ns["build_consultation_record"](consultation_id="C1",stakeholder_map={"stakeholders":[{"id":"P"}]},consultation_plan={"open_topic":topic},public_comments=[{"topic":comment,"id":"P"}],objection_records=[{"objection_id":"O1","severity":"high","status":"open","topic":topic,"claim_id":"claim-A"}],response_to_comment_reasoning=[{"objection_id":"O1","claim_id":"claim-"+response,"topic":response,"reasoning":"recorded"}] if response else [])
    v=ns["validate_consultation_record"](r)
    print(topic,comment,response,v["status"],v["summary"]["unresolved_objection_count"],[i["code"] if "code" in i else i for i in v["issues"]])
