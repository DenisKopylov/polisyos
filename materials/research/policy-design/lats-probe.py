"""Offline adversarial menu, no external model, no execution authorization."""
from itertools import permutations
from collections import Counter
from polisyos.scientist.agent.reasoning import LATSAgentSearch,LATSConfig,ReasoningAction,ReasoningPolicyGate
import hashlib, inspect
print('module_sha256',hashlib.sha256(open(inspect.getfile(LATSAgentSearch),'rb').read()).hexdigest())
def run(order,cap,enabled):
 visits=Counter()
 actions=[ReasoningAction(action_id=x,description=x,prior_score=len(order)-i) for i,x in enumerate(order)]
 def actions_for(node):return actions if node.depth==0 else []
 def evaluate(node):
  x=node.action.action_id if node.action else '_'
  visits[x]+=1
  return {'A':1,'B':4,'C':2,'D':7,'_':0}[x]
 report=LATSAgentSearch(config=LATSConfig(max_iterations=cap,max_depth=1,branching_factor=len(actions)),gate=ReasoningPolicyGate(enabled=enabled,offline_validation_ref="fixture://isolated-prior-reversal" if enabled else None)).run(objective="fixture",legal_actions=actions_for,transition=lambda node,a:{"objective":a.description},evaluate=evaluate)
 return report,visits
r,v=run("ABCD",4,False)
assert not v and r.status.value=='offline_gated'
for cap in (1,4,32,4096):
 out=Counter()
 for order in permutations("ABCD"):
  r,v=run(order,cap,True)
  out['runs']+=1
  out['one_branch']+=len(v)==1
  out['winner_seen']+='D' in v
  out['chosen_winner']+=r.best_action_path==['D']
  out['root_selected']+=not r.best_action_path
  out['evaluations']+=sum(v.values())
 print(cap,dict(out))
