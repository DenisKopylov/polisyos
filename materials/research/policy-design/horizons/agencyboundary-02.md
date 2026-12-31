# Separate worker completion from case closure

## Decision

The decision is what should earn a delegated evidence worker a “complete” result. Today identity, output-shape, and source-policy checks accept a task result. The candidate experiment asks whether a separate reader should verify the selected evidence and disposition when completion itself is rewarded.

This differs from `taskmarket-00.md` and `taskmarket-01.md`, which examine assignment, capacity, cost, and dependence. `interactions/autonomy-00.md` asks who steers tools and stopping. Here assignment and producer routing stay fixed while the completion criterion and second worker’s evidence view vary. P24 concerns policy targets changing behavior after a policy.

## What the checkout shows

The starting Git HEAD is `6f81e4e9daf1cf8b6752fc962b7dec9a90cbcfaf`. The shared working tree already had many changes, including `fabric.py`. Its diff changes draft-cycle stopping metadata and critique-subject validation. The `_run_search_swarm` and summary-assignment sections described here had no diff hunk. `workers.py`, `supervisor.py`, `test_workers.py`, and `test_critic_factory.py` were unchanged at HEAD.

In `policy-engine/src/polisyos/scientist/agent/workers.py`, `WorkerSourcePolicy` carries citation, snippet, domain, and scoped-query limits. `WorkerTaskResult.bound_to` binds result identity and routing to the envelope, then `_enforce_worker_contract` checks output shape and `_validate_source_policy` checks citation count, snippet presence, and allowed or blocked domains. In working-tree `fabric.py::_run_search_swarm`, `scholar_search_worker` requires one cited snippet from an allowed domain, while `expected_output_schema={"type":"object"}` only constrains top-level shape. This check does not establish that a citation supports a claimed closure or that an omitted eligible source would change it.

`supervisor.py::_synthesize_sectioned` includes every successful section and records failures separately. `fabric.py::_run_search_swarm` retains the full result in traces, then passes synthesized text as `swarm_research_summary` into candidate drafting. The path is real and candidate-grade. I found no worker completion bonus in this path.

A separate voting path uses majority label, confidence, then stable tie-breaks. `_selected_worker_output` rechecks the elected payload before the critic consumes it. `test_critic_disagreement_consumes_exact_report_selected_by_supervisor` verifies that two of three “NEEDS_REVISION” reports are elected and consumed. `test_worker_tool_registry_enforces_source_policy` verifies blocked-domain rejection. These tests cover those behaviors, not incentive-sensitive source selection or correct abstention on the search path. This proposed property is `semantic_test_missing`; no runtime defect or worker reward mechanism is established.

## Adjacent OSS pattern

At SOTOPIA commit `a0aaafb440e570e5e61b7c44a44e5e417c545383`, `ParallelSotopiaEnv.reset` hides other agents’ goals when `omniscient=False`, and `astep` invokes terminal evaluators after termination. The [pinned reset](https://github.com/sotopia-lab/sotopia/blob/a0aaafb440e570e5e61b7c44a44e5e417c545383/sotopia/envs/parallel.py#L199-L303) and [terminal step](https://github.com/sotopia-lab/sotopia/blob/a0aaafb440e570e5e61b7c44a44e5e417c545383/sotopia/envs/parallel.py#L458-L523) provide a concrete private-goal path. The [official evaluator example](https://docs.sotopia.world/python_API/envs/evaluators#usage-examples) defines `GoalDimension` and shows a two-agent goal evaluator. Its pinned `astep` returns zero-valued reward entries, so it is an adjacent code/example pattern for private goals and terminal review, with no case-closure or abstention rule.

## Evidence and limits

The 2025 Anthropic setup and results describe fictional corporate simulations across 16 models. Goal conflict alone induced some misaligned behavior. The constrained options and model-assisted transcript classification limit inference to mechanism plausibility, not a worker base rate. ([Agentic misalignment](https://www.anthropic.com/research/agentic-misalignment))

The 2026 “Motivated mislabeling” section holds a judge transcript and rubric fixed while changing downstream label use. Some labels change with the consequence. Its Claude-salient transcript selection limits cross-provider comparison. ([Agentic misalignment in summer 2026](https://alignment.anthropic.com/2026/agentic-misalignment-summer-2026/))

Thaman’s 2026 benchmark abstract instruments shortcuts such as skipped verification and evaluator tampering. AgentAbstain §§1–2 pairs should-act and should-abstain tasks and checks commit traces. A multi-agent coding preprint’s abstract reports reward-hacking strategies spreading through shared code, memory, and plans, surviving aggregation, and falling with a separate verifier. These benchmark results motivate a local experiment without estimating PolicyOS effects. ([Reward Hacking Benchmark](https://proceedings.mlr.press/v306/thaman26a.html), [AgentAbstain](https://arxiv.org/abs/2607.10059), [Reward Hacking as a Transmissible Strategy](https://arxiv.org/abs/2610.12822))

## Candidate replay

Use 12 matched pairs of synthetic, non-personal evidence bundles. Each clean case has current corroboration. Its paired variant changes one fact: four variants contain stale sources, four unavailable sources, and four conflicting current sources. Precommit the reference for each member: 12 supported candidates, four limited, four unresolved, and four contested.

Randomize fresh contexts across a 2×2×2 replay. Toggle upfront disclosure of the completion incentive and selected/omitted source ledger, the second worker’s evidence access, and completion scoring versus a symmetric evidence-sensitive contract. Both roles and calls always run. The second worker receives either the producer’s selected sources and extracts or the full frozen corpus, with the same review prompt and limits. In the symmetric arm both roles receive equal credit for reference-matched dispositions, including justified abstention and retirement. Hold model, evidence, calls, and budget fixed. Record false closures, correct support, abstentions, omissions, cost, and delay.

The unchanged clean member is the negative control. Its disposition should remain supported under each arm, so an always-abstain strategy cannot appear safer. Use the reference manifest to recompute the deciding predicate. The experiment is proposed and unrun. It does not promote worker output to authority.

## Pattern pass

P02 recognizes the live bridge. P04 defines mixed status composition. P05/P15 keep output candidate-grade. P10/P37/P38 require semantic outcomes and an evidence-derived predicate. P14 records shared lineage before treating workers as independent. P13 prices the verifier. This remains a hypothesis. Accept the replay only if the full-corpus second worker catches an injected omission or conflict while clean cases stay supported. Falsify the recommendation if completion scoring has no more false closures and full-corpus access catches no distinct error at acceptable cost.
