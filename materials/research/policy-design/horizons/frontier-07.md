# Compare ordered policy effects with an independent state trace

Candidate research. The replay below is proposed and was not run.

## Decision

Add an independent reference interpreter for a small, deterministic one-step policy subset, first as a semantic integration test at the portfolio consumer. Compare each selector mask, write, and state transition under the exact same bound snapshot and composed candidate. Keep existing artifact readers for source and result binding. Their replay does not independently specify state semantics.

## Confirmed PolicyOS path

`policy-engine/src/polisyos/runtime/quality/candidate_mechanism_registry.py:1043-1094` (`_compose_policy_sequence`) assigns composed actions ordered priorities and predecessor prerequisites. `policy-engine/src/polisyos/foundry/compile/_graph.py:222-270` (`composition_edges`) links an earlier apply to later applies and their target masks. In `policy-engine/src/polisyos/foundry/execute/_internal/graph/__init__.py:4941-4973`, `execute_program_graph` flushes pending writes before a dependent mask and evaluates the selector against `visible_state`. The production path therefore supports guards that observe earlier writes.

`policy-engine/src/polisyos/runtime/quality/design_search_portfolio.py:790-874` (`_compile_input`) verifies the compile report and exact selected policy, graph, plan, and world refs, then creates a one-step `ExecuteRequest`. `_prepare` reopens the candidate registry and `execute_design_search_portfolio` calls `execute_composed_program` in `policy-engine/src/polisyos/runtime/quality/design_axes/executed_composition.py:476-533`. `read_executed_composition` recomputes `_describe` over the native result in `policy-engine/src/polisyos/runtime/quality/design_axes/executed_composition.py:536-572`. `_read_trial` reopens the execution basis and recomputes requested metrics and constraints from its state snapshot at `policy-engine/src/polisyos/runtime/quality/design_search_portfolio.py:1254-1360`. `read_candidate_mechanism_registry` also calls `_assemble` again at `policy-engine/src/polisyos/runtime/quality/candidate_mechanism_registry.py:1462-1490`. These checks bind lineage, execution scope, participants, and measured results. They share production composition and execution semantics.

There is useful contrary coverage. `policy-engine/tests/unit/foundry/runtime/test_semantic_horizon_steps.py:627-705`, `test_later_selector_uses_prior_period_income_after_targeted_subsidy`, checks a subsidy followed by an income-threshold selector, with reverse-order and threshold controls. It establishes sequential selector behavior for that production path. It does not compare the composed portfolio compiler and consumer to a second interpreter. The residual is `semantic_test_missing` for independent semantic agreement on the N4/N6 portfolio path.

This is distinct from selector equality in [derive-03.md](derive-03.md), projected candidate counts in [derive-06.md](derive-06.md), registered effect identity and selected metric readback in [novel-06.md](novel-06.md), and numerical result reuse versus current warrant in [proofreuse-03.md](proofreuse-03.md). [proofreuse-06.md](proofreuse-06.md) concerns evidence derivations and authority.

## Translation-validation evidence

Alive2 checks source and transformed LLVM IR against its own semantic model. Its `tv.cpp::verify` creates `TransformVerify`, checks typings, and calls `verifier.verify()` for the pair ([source](https://github.com/AliveToolkit/alive2/blob/master/tv/tv.cpp#L2304-L2345)). The README’s `alive-tv` example checks removal of `nsw` from addition and shows that reversing the direction yields a counterexample ([example](https://github.com/AliveToolkit/alive2/blob/master/README.md#L1311-L1348)). The PLDI 2021 paper describes per-transformation refinement checking with loop, time, and memory bounds that can miss bugs ([paper, §1](https://web.ist.utl.pt/nuno.lopes/pubs/alive2-pldi21.pdf#page=1)). This pattern is useful for checking one translation, while LLVM semantics and bounded completeness limits do not transfer directly to PolicyOS.

MLIR’s official conversion documentation allows unknown operations to remain under partial conversion and requires all input operations to become legal under full conversion ([Dialect Conversion](https://mlir.llvm.org/docs/DialectConversion/)). Legality does not prove meaning preservation. Csmith’s PLDI 2011 paper and project README show random differential testing over programs constrained to a single defined interpretation ([paper](https://users.cs.utah.edu/~regehr/papers/pldi11-preprint.pdf#page=1), [README](https://github.com/csmith-project/csmith/blob/main/README.md#use-csmith)). That can expand fixtures after semantics are pinned. It does not support voting among PolicyOS evaluators.

## Distinguishing trace

Use a single active resident at step 0 with `agents.income = 100`, `agents.reported_income = 100`, and `government.balance = 100`. Candidate A is `tax_subsidy` at rate `0.25`, selected by `id == 0`. Candidate B is `income_tax` at rate `0.25`, selected by `income >= 120`. `TaxSubsidy.emit_patches` reads current income and writes income plus balance. `IncomeTax.emit_patches` reads reported income and writes those outputs (`policy-engine/src/polisyos/foundry/execute/mechanisms/fiscal.py:55-149`). The test oracle uses those equations and hand-derived values, without calling the compiler, selector evaluator, executor, or patch merger.

| Ordered program | Trace | Final `(income, reported_income, balance)` |
| --- | --- | --- |
| A then B | A mask `[true]` gives `(125, 100, 75)`; B mask `[true]` applies tax `25` and balance `+25` | `(100, 100, 100)` |
| B then A | B mask `[false]`, no patch; A mask `[true]` gives `(125, 100, 75)` | `(125, 100, 75)` |

For a no-op control, change B’s guard to `income >= 200`. Both orders leave B inactive and end at `(125, 100, 75)`. Removing A makes B inactive and leaves the initial state unchanged. Compare traces as well as final metrics so hoisting a later selector over the prior write cannot pass on a summary. Bind both runs to the same snapshot, rule and schema versions, step, schedule, parameters, and selector payloads. Stale or unavailable state, unsupported operators, multi-step timing, or missing registered semantics keeps the result limited.

## Boundary and pattern pass

P10 asks whether the check establishes semantic adequacy. P29 asks for a real runtime property and a falsifier. P32 binds compared refs to exact content and role. P37 labels the independent trace `recomputed` only when it avoids production execution helpers. P38 names the proxy failure: registry replay and native output can agree while a hand-specified trace differs. P07/P08 require exact rule and source-time roles. A runtime comparator remains incomplete without its independent producer, persisted witness, bridge into the portfolio consumer, verification, and visible surface. This test-only increment covers one bounded probe. Its claim is limited to agreement under the declared subset and frozen input. It grants no causal, legal, institutional, or publication authority.

Practical consequence: existing replay remains useful for provenance and measured outputs, while one independent trace can expose a shared order or guard error. Falsify this recommendation if an existing portfolio test already compares each mask and write to a separately implemented interpreter on the same frozen input through the final consumer.
