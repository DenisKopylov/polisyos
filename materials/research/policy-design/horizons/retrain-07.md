# Frozen weights still permit retrieval interference

## Decision

For any future reusable-skill memory, scope candidate lookup by task family and content-bound rule, data and tool profile. Replay prior-family holdouts after each addition and report per-family BWT. Compare no-memory, frozen-prior, global and scoped retrieval. Keep the current one-item N4 advisory route as baseline.

## Confirmed PolicyOS route

`generation_cycle.py::_publish_n4_owner_bound_search_cue` writes an opportunity cue. The canonical `scientist/methods/search/lessons.py::LessonRegistry` persists a CAS-backed `LessonCard` with serialized `BalancedMemoryRecord` metadata. `LessonQuery` filters task family, domain, tenant, tags, candidate, source run and `as_of`. Index ordering favors provenance weight, occurrence count, then recency. The balanced reader widens its candidate query to at most 100, checks contamination, scope, TTL, decay and revocation, then tries failure, success and opportunity memories.

`scientist/orchestration/memory/authority.py::select_nl_advisory_memory` binds tenant, domain, `policy` family, purpose tag and application time, then asks for one result. Runtime verifies the selected source and influence readback. `runtime/quality/design_generation.py::_prepare_advisory_draft` inserts guidance under an “untrusted candidate-drafting data” label. The N4 query has no legal-rule epoch field. Its served selected/withdrawn integration test verifies fresh readback and withdrawal, not old-family behavior after another memory is added. I found no skill library or weight update on this route, and no observed cross-skill failure. The narrow gap is `semantic_test_missing`. Relevant patterns are P02, P05, P08, P10, P11, P13, P14, P15, P37 and P38.

## Evidence and alternatives

Hu, Long and Wang report BabyAI A-to-B BWT of −10 percentage points for Cond-Ind and +3 for Cond-Step. Cond-Ind also has +15 points of forward transfer on B, with 47% success versus 32% from scratch. Old A memories remained stored but became harder to retrieve as B entries accumulated. Appendix C says Ind and Step also developed different training-time pools because retrieval changed behavior and stored insights. Their BWT contrast therefore cannot isolate evaluation-time retrieval frequency. It is a numerical external-memory counterexample in tested BabyAI conditions with frozen LLM weights ([“When Continual Learning Moves to Memory,” §§2.3, 4.2–4.3, Appendix C](https://arxiv.org/html/2604.27003v1)).

Cheng et al. held proposals, gates and archived completions fixed while changing task-to-skill assignment. Family-scoped retrieval raised mean utility from 0.713 to 0.816 in eight main streams. All eight accepted skills passed same-family hidden probes, yet six reduced and two improved the next global checkpoint. Weights were never trained. This generated code-repair study uses known family labels and lexical top-1 retrieval, so it gives a test shape rather than a PolicyOS effect claim ([“Task-Specific Agent Memory,” §§5.2–5.3, 6, 8](https://arxiv.org/html/2609.29144v2)). SourceClash fixed task, skill and answer space while varying retrieved context. Valid answers averaged 25.7% with conflict and 78.2% with supportive retrieval across nine models ([SourceClash, §3](https://arxiv.org/html/2610.25827)).

Avalanche v0.5.0 defines BWT per key as last result minus first and provides an experience-level metric. Its `multihead.py` example reports experience forgetting during EWC training, where parameters change. GEM’s selective episodic replay constrains parameter updates with old-task examples ([Avalanche v0.5.0 BWT implementation](https://avalanche-api.continualai.org/en/v0.5.0/_modules/avalanche/evaluation/metrics/forgetting_bwt.html#BWT), [Avalanche example](https://github.com/ContinualAI/avalanche/blob/master/examples/multihead.py), [GEM, §2](https://arxiv.org/html/1706.08840v6#S2)).

## Distinguishing replay

For each family `j`, freeze model, prompt budget, tools, cases, objective and evaluator versions. Define `R[t,j]` as family `j`’s held-out action-relevant score after memory state `t`, then `BWT[j] = R[after new skill,j] − R[before new skill,j]`. Report each family, denominator and uncertainty plus a predeclared macro summary. Keep decision quality and observed policy effects separate. A changed reward or goal starts a new cohort with its own baseline.

A selector counterfactual follows from the current code. If A is a `SUCCESS` entry and B a `FAILURE` entry, both pass the same coarse `policy`/domain/tenant/purpose filters, and `limit=1`, `_select_balanced_memory_records` selects B first. B differs in a finer family absent from the query. This establishes selection only. Proposed held-out A scores are 7/8 before B, 5/8 after B, and 7/8 with a finer scoped arm, giving BWT −25 and 0 percentage points. An alias rename with unchanged artifact/input should keep 7/8. Downstream scores are hypothetical.

Compare no memory, frozen prior retrieval, global retrieval after B, and family-scoped retrieval with B still stored. Replay A’s same hidden cases after each addition. Log selected artifact, scope, source hash, prepared input, score version and retrieval budget. A partial or stale rule profile cannot establish scope. Return no applicable memory and leave the candidate limited while current evidence is gathered. Do not widen lookup to a similar skill.

Freezing retrieval is the cheapest retention control but prevents transfer. Global retrieval with replay detects regression after it occurs. Scoped retrieval can prevent mixing, while per-family replay catches a mistaken router. BWT measures retention under a fixed evaluator. It cannot admit evidence or authorize a recommendation.

**Practical consequence.** Keep current N4 behavior and add paired old-family replay only if a reusable-skill consumer appears. **Disconfirming observation.** If global retrieval has nonnegative BWT for every family, never selects an incompatible skill, and scoped retrieval adds no value under matched budgets, retain frozen retrieval. The proposed experiment was not run.
