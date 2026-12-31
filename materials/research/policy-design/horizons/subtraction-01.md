# Keep the Dormant Empty-Stage Default Until the Producer Can Omit a Stage

## Decision

Do not remove `_stage_scores`’s empty-stage `1.0` in isolation. In this checkout, the ordinary scorecard builder always adds at least one gate for every fixed stage, so the empty branch is dormant in produced scorecards. This is a narrow research finding, not a reason to display an empty stage as a success if a future producer can omit it. The decision to revisit is then typed `not_assessed` or explicit `not_applicable`, with a versioned aggregation rule.

`1.0` is a valid neutral value for some Boolean conjunctions. It is not the arithmetic identity for this code’s mean. An unobserved stage should not become a perfect numeric assessment. The current helper is safe only because the producer makes the branch unreachable. No observed user or gate failure was found.

## Confirmed runtime path

`policy-engine/src/polisyos/runtime/quality/scorecard.py::_stage_scores` reads each gate’s `stage` and `status`, mapping `pass` to 1.0, `warn` to 0.5, and `fail` to 0.0. It assigns 1.0 when a stage has no matching gate. `_build_quality_scorecard_impl` averages all eight values into `overall_score`.

The current producer closes that gap. Every ordinary build starts with `_execution_gate` for `ops`, `_llm_gates` for `llm`, `_materialization_gate` for `materialization`, and `_scientist_gate` for `scientist`. `_report_gates` is called unconditionally and iterates base specs covering `materialization`, `lex`, `fabric`, `foundry`, `policy_output`, and `ops`. A missing report becomes a fail gate rather than an empty stage. Those sources cover all eight names in `STAGES`. A changed helper therefore leaves ordinary builder output unchanged today.

`build_quality_scorecard` emits `policyos.quality_scorecard.v1`, but the runtime quality README reports no production caller. The private owner-source wrapper also has no repository caller found. The producer is `implemented_but_not_orchestrated`. `ControlPlaneStore._progress_with_quality_scorecard_summary` preserves incoming scores in progress, while `_derive_quality_summary` reads quality status, gates, and blocking failures for its decision. `build_universality_assurance_case` copies stage scores into context. A dashboard search found no numeric score consumer beyond a fixture.

`tools/ops_runners/runtime/replay_canary_bundle.py::_quality_summary` copies supplied scorecard values into replay manifests. `runtime/quality/replay.py::explain_replay_drift` compares those summaries and marks `overall_score` differences medium impact. Any unexplained difference fails replay production readiness. This consumer matters for a changed scorecard artifact. It does not make the dormant default affect current builder output.

## Alternatives and evidence

An empty conjunction can mean “no failing obligation.” It cannot by itself say a stage was assessed. Python’s `all([]) == True` supports the Boolean identity case ([Python 3.12 built-ins](https://docs.python.org/3.12/library/functions.html#all)). The current score is an average. The closest OSS analogue makes the policy explicit: OpenSSF Scorecard v5.7.0’s plain `CreateProportionalScore` returns zero for an empty total, while its weighted helper skips zero-total groups and returns inconclusive `-1` when none contribute. Matching tests cover both the `empty` case and “no total, results in inconclusive score” ([implementation](https://github.com/ossf/scorecard/blob/v5.7.0/checker/check_result.go), [tests](https://github.com/ossf/scorecard/blob/v5.7.0/checker/check_result_test.go)). Its conformance output tracks unevaluated requirements separately and defines a passed log over evaluated requirements only ([conformance output](https://github.com/ossf/scorecard/blob/main/docs/conformance.md#results)). These are software-design comparisons, not evidence of a PolicyOS failure.

`pytest` distinguishes all collected tests passing, exit code 0, from no tests collected, exit code 5 ([exit codes](https://docs.pytest.org/en/stable/reference/exit-codes.html)). `scikit-learn` makes undefined metric behavior explicit and permits `np.nan` values to be excluded from an average ([metric API](https://scikit-learn.org/stable/modules/generated/sklearn.metrics.precision_recall_fscore_support.html)). The common lesson is to name the denominator and missing state before aggregation.

Closest prior notes are `interactions/flight-03.md`, which already found the scorecard builder un-orchestrated and examined its triage ledger, and `horizons/teach-02.md`, where 1.0 is an identity factor for empty scenario metrics. The latter is a different input contract. `horizons/rankchoice-05.md` says empty samples are not measured. `horizons/replacement-05.md` examines closeout gates rather than score aggregation. `synthesis.md` and `followup.md` stress denominator-aware claims and tracing the real consumer, with no specific stage-score rule.

## Separating probe

Use a complete builder input with unchanged gates as the negative control. Every stage should remain represented, and changing the dormant fallback should leave the v1 payload and replay summary identical. Remove only the `normative_evidence` report from a second builder case. `_report_gates` should still emit a `lex` fail gate, with its score and `quality_status` reflecting that gate. This distinguishes missing evidence from an absent stage.

A future direct helper input with one `ops` fail gate and seven absent stages produces `overall_score = 7/8 = 0.875` today. A versioned successor could report `ops=0`, seven `not_assessed` states, and a mean of 0 over one assessed stage. A real passing `fabric` gate would then make the two-stage mean 0.5. For zero assessed stages, the aggregate should be absent. These are proposed fixtures and were not run.

Pattern pass: `P04` covers assessed, unassessed, and out-of-scope status composition. `P05` keeps score projections outside approval authority. `P10` asks whether a pass indicates semantic adequacy. `P13` favors leaving a dormant helper alone until a real producer path needs a contract change. Revisit if a production producer can omit a stage, if a live consumer treats empty-stage `1.0` as evidence, or if replay history must accept a new score semantics version.
