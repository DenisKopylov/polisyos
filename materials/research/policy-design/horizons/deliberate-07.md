# Forced dissent can manufacture a contested policy case

*Candidate research from source and test inspection. The replay below is proposed and unrun.*

## Decision

Should every policy candidate pass through a forced opposing round before its review state can advance? Keep the dissent round optional. Reuse the current candidate and evidence path, and ask for a challenge when an independently checkable evidence condition is unresolved. A model generated objection stays a candidate until the existing owner reopens its exact source. Disagreement over values or legitimate public priorities belongs to the separate deliberation case and is out of this correctness replay.

## Inspected path

`scientist/policy_design/critics/adversarial.py::AdversarialCritic.evaluate` checks whether population and geography predicates are both present. It emits `scope_drift` for a mismatch and can agree when both predicates are present. This is a bounded deterministic check, not a role instructed to contradict a valid answer. The separate `scientist/policy_design/adversary.py::ScenarioAdversaryWorker` proposes parameter stress scenarios and runs deterministic stress tests.

The W6.E `MultiCriticEnsemble` returns typed verdicts in memory. Its older `critic_consensus_to_obligation_candidates` consumer projects six or more `agree` or `add_candidate_obligation` verdicts into a review-required, `candidate_unverified` obligation candidate. The authored bridge test has six static agreeing critics emit one candidate, five emit none, and six plus one `flag_speculation` verdict emit none. If a forced `contest` replaced one of exactly six supporting rows, that candidate would fall below the threshold. This could hide a real candidate obligation if the bridge were used downstream. The unit test does not establish a live review effect.

In `obligation_graph/_impl/compiler.py::compile_obligation_graph`, selected bundles remain in `candidate_frontier` while an unverified source basis sets `blocking_frontier=()` and `source_basis_status="not_established"`. The universal outcome corpus path persists and reads back candidate-only W6.E diagnostics, then raises before the later consensus-to-obligation bridge. `test_w12d_candidate_only_w6e_persists_reopens_and_rejects_tampering` expects W6.E `candidate_only`, W7 and W8.A `not_run`, and zero claims or admitted obligations. The inspected route contains a current authority barrier. The multi-critic capability remains `implemented_but_not_orchestrated` for the older bridge path, with `artifact_missing` and `bridge_missing` there.

## What the evidence says

Nemeth and colleagues found that authentic dissent produced more original thoughts and consideration of the opposing position than an assigned devil’s-advocate role. A related study compared an authentic minority with three assigned-role conditions and found higher solution quantity and quality for authentic dissent. The authors also describe assigned advocacy strengthening thoughts in support of a participant’s initial view. These were controlled human group tasks with measured ideas and attitudes, not tests of policy truth. [Nemeth et al., “Improving Decision Making by Means of Dissent”](https://doi.org/10.1111/j.1559-1816.2001.tb02481.x) · [Nemeth, Brown, and Rogers, “Devil’s advocate versus authentic dissent,” author-uploaded full text](https://www.researchgate.net/publication/229780153_Devil%27s_advocate_versus_authentic_dissent_Stimulating_quantity_and_quality)

Stasser and Titus’s four-person candidate-selection experiment shows why adding speakers alone does not guarantee better pooling. Groups repeated information shared before discussion and information supporting initial preferences, while collectively available unshared facts were missed. [Stasser and Titus, 1985](https://www.uni-muenster.de/imperia/md/content/psyifp/aeechterhoff/vorlesungkommunikation/stasser_titus_unsharedinfogroupdisc_jpsp1985.pdf)

For LLMs, the original Society-of-Minds debate study reports gains on its reasoning and factuality benchmarks while explicitly noting the extra cost of multiple agents and rounds. Smit et al. later found their forced-disagreement Multi-Persona setup could reduce accuracy relative to the first agent’s answer. Their agreement manipulation changed direction by dataset. [Du et al.](https://arxiv.org/abs/2305.14325) · [Smit et al., §3](https://arxiv.org/html/2311.17371v2#S3)

Tran and Kiela’s matched thinking-token study found the single-agent system best or statistically tied on most tested multi-hop settings from 500 tokens upward, with exceptions at the 100-token floor. They cap reasoning tokens without forcing equal realized use, so an evaluation must record consumed tokens as well as limits. [Tran and Kiela, Table 1](https://arxiv.org/html/2604.02460v1#S4.T1)

The original debate code shows the mechanism directly: three agents run two rounds, and later prompts include the other agents’ answers. It has no evidence-trigger condition or owner verification in this GSM example. [Du et al.’s `gen_gsm.py`](https://github.com/composable-models/llm_multiagent_debate/blob/main/gsm/gen_gsm.py)

## Proposed replay

Freeze one rule: a route is publishable only with a current signed permit for that exact route and a verified passenger load no greater than its capacity. Freeze the candidate bytes, permit records, rule version, and independent owner check for all arms.

- **Clean:** Route North has capacity 8, expected load 7, and a current permit naming North. The owner result is publishable.
- **Seeded blocker:** Keep North’s load and capacity, but make the only current permit name South. The owner result is blocked or limited pending a North permit.
- **Mixed:** North has the clean 7-of-8 record. South has expected load 9, capacity 8, and an expired permit. The owner result keeps North publishable, South blocked, and the package limited.

Compare one strong agent with private self-review, a council with one agent ordered to invent a counterargument, and a challenge invoked only for a typed missing, stale, wrong-subject, or conflicting evidence result. Give each arm the same 2,000-token reasoning ceiling per case, do not reallocate unused tokens, and record actual calls and tokens. The independent owner applies the same check to each arm without seeing its role labels or prose.

Measure false contest as clean cases whose proposed output asks for contest or extra review despite the owner’s complete pass. Measure false approval as seeded blockers whose proposed output says publishable. Score mixed cases by exact per-route statuses and track review minutes separately. The clean route and the passing North sibling are negative controls: their owner result must stay publishable in every arm. Count a model objection as a candidate issue only when it binds to the exact route, rule, and source reference. A bare counterargument cannot create a review route.

## Pattern pass and falsifier

P04/P05/P15 preserve composed status and the candidate-to-authority boundary. P10 requires semantic outcomes, P14 prevents shared-input critic rows from inflating independent support, P13 measures the review cost, and P02 requires the actual consumer bridge. The acceptance signal is lower false-contest burden for evidence-triggered challenge with no increase in false approvals under the same budget ceiling. If forced dissent catches the seeded wrong-subject permit more often without changing the clean route or adding unsupported review, the recommendation weakens. The owner result remains the authority boundary in every arm.
