# Candidate research: forming agent teams from demonstrated capabilities

## Finding

PolicyOS should form a team around what a policy case still needs to establish. Start with unanswered obligations, then select capabilities that produce and verify the required artifacts. A capability may be one worker, one tool, or a composition. A worker name, role prompt, or confidence statement does not prove that capability. A model may propose a missing capability and a falsifiable contract, but cannot register the producer or admit its output as evidence.

This matches PolicyOS's capability reality check: contract, producer, artifact, bridge, consumer, verification, visible surface or explicit scope decision, and a semantic test. A fixed list of professions would turn current organizational labels into product grammar. A more general unit is a typed evidence obligation connected to producers that can satisfy it in a given scope, time, and permission context. Domain skill can emerge by composition.

## Current implementation

The fabric contains a real but bounded worker route. `ScientistAgentFabric.run` builds handlers through `_search_supervisor_handlers`, returning a scholar-search worker and reflexion evaluator (`policy-engine/src/polisyos/scientist/agent/fabric.py:287-305,390-398`). When swarm mode and a web bundle exist, `_run_search_swarm` creates sectioned envelopes and calls the supervisor (`:584-632`). `WorkerTaskEnvelope` names the worker and carries objective, constraints, schema, source policy, budget, and dependencies (`scientist/agent/workers.py:128-145`). The registry binds names to callbacks (`:366-420`). `ScientistSupervisorAgent.run` accepts prebuilt envelopes; `_plan_envelopes` expands self-MoA or applies worker and budget caps (`scientist/agent/supervisor.py:177-209,260-335`). This path does not match case obligations to an open capability graph or discover an executable worker.

This is a bounded source trace, not proof that every ordinary request enters the conditional path. `agency-00.md` distinguishes recursive design generation from this separate worker mechanism. The narrower open question is how runtime selects and validates capabilities for a changing case. Relevant failure patterns are P02, P10, P13, P14, and P15.

## Research evidence

DyLAN offers a concrete way to test team selection. It runs a preliminary collaboration, estimates each agent's contribution from ratings, selects a smaller team, and can deactivate lower-ranked agents in later rounds. Its MMLU and HumanEval results show improved scores with fewer calls. Candidates and role prompts are supplied in advance, however, and contribution depends on peer ratings. It does not check whether a policy case closed every evidence obligation. Treat it as a dynamic-pruning baseline, not an admission gate. [DyLAN](https://arxiv.org/html/2310.02170v2)

MasRouter optimizes collaboration mode, role allocation, model choice, and cost together. Its search space assumes predefined roles and topologies. It is a useful comparison for allocating a known portfolio, not discovering missing capability contracts. [MasRouter](https://arxiv.org/html/2502.11133v1)

Meta-Debate asks each candidate model to produce a response for every role, then has peers score each role-specific proposal. Its GPQA results improve on homogeneous and random assignments. This tests context-specific role suitability, but roles remain predefined, evaluation grows with model-role pairs, and peer scores can share common model biases. Verifiable-answer benchmarks do not establish reliability for open-ended policy analysis. [Dynamic Role Assignment for Multi-Agent Debate](https://arxiv.org/html/2601.17152v1)

Agora calibrates self-reported competence against historical outcomes before allocating graph-linked task units by competence and cost. Its authors report that gains depend on calibration, degrade under distribution shift, and require tightly coupled tasks to be merged. This supports per-task-family uncertainty bounds and version-aware calibration. It does not address legal authority or evidence independence. [Agora](https://arxiv.org/html/2607.09600v2)

MetaCogAgent combines verbal confidence with historical capability profiles and delegates low-confidence tasks. Its limits are relevant: three-agent evaluation, stationary profile assumptions, single-run results, and GPT-4 shared by task generation and execution. Treat self-assessment as a routing hint, not proof of competence. [MetaCogAgent](https://arxiv.org/html/2605.17292v1)

PriorDynaflow learns successor choices from task reward and explores during cold start, but retains nine named roles and measures mainly pass@1 on code and mathematics. Agentic Neural Networks generate candidate teams and filter unstable changes, yet still start with human-authored prompts and team structures; inference candidate pools are fixed. These help compare adaptive planning and guarded revision, but are not turnkey policy systems. [PriorDynaflow](https://arxiv.org/html/2509.14547v1), [Agentic Neural Networks](https://arxiv.org/html/2506.09046v3).

AutoGen's SelectorGroupChat selects a next speaker from a fixed participant set. It demonstrates state-aware turn selection, but does not establish new capabilities or check evidence coverage. DyLAN publishes a public MIT-licensed research implementation, a plausible isolated reproduction reference after dependency and code review. [AutoGen selector](https://microsoft.github.io/autogen/stable/user-guide/agentchat-user-guide/selector-group-chat.html), [DyLAN implementation](https://github.com/SALT-NLP/DyLAN).

## Proposed mechanism

Represent the case as typed obligations with target claim, audience, place and time, acceptance evidence, dependencies, and unknowns. Each capability is an actual evidence-production chain. Version its producer, model, prompt, tools, permissions, validation, consumer, and tested conditions. Record independent verification. Repeated answers from one source do not become independent support (P14).

An LLM may propose subdivisions and candidate capability contracts. A typed admission layer resolves selected capabilities to registered producers. Unmatched obligations remain open. First enforce required coverage, dependency order, jurisdiction and source fit, permissions, independent verification for high-impact evidence, and budget. Then choose valid teams by expected quality, time, cost, and uncertainty. Calibrate estimates by task family and capability version. Sparse or shifted experience widens uncertainty and calls for a bounded proof task or explicit gap. Missing history never becomes zero or an unverified self-assessment. During execution, revisions must record case version, triggering artifact, and reason; a router score cannot promote evidence.

Use DyLAN for dynamic pruning, Agora for calibrated competence-versus-cost allocation, and Meta-Debate for role fit. Reuse PolicyOS's typed envelopes, artifacts, provenance, budget, and lifecycle first. Add a small capability matcher only after a measured gap. Full framework integration fails proportionality (P13) until it wins under equal capability pools and budgets.

## Falsifying experiment

Make two cases differ in one relevant fact. Both ask whether evening clinic access should improve. In one the last bus is too early; in the other the bus runs late but the station lift is unavailable. The selected executable capability should change with the missing evidence. In a third case, the needed legal producer is absent. The system should expose that gap, not invent a worker. Removing an artifact bridge or independent verifier must block only the affected strong claim and preserve unrelated results.

Compare a fixed team, DyLAN-style empirical selection, and an obligation-to-capability selector on the same held-out cases, models, tools, and total budget. Include raw self-confidence and calibrated task-family estimates as separate controls. Measure omitted obligations, false coverage, independently checked claim acceptance, calibration, novel-condition robustness, group-level harm, cost, elapsed time, retries, and verified spend. Keep failures in the denominator. Savings from dropping rare legal, accessibility, or distributional obligations do not count as improvement. If the fixed team covers all obligations at comparable cost, retain it.

**Practical consequence.** Start with an obligation-to-capability matcher and explicit missing-producer outcome, not a profession catalogue or free-form worker pool.

**Disconfirming observation.** Revise this finding if an existing PolicyOS route derives assignments from persisted, versioned capability evidence, handles missing producers and uncertainty, and demonstrates those decisions through an ordinary downstream consumer.
