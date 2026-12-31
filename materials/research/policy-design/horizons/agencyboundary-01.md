# Late Evidence Needs an Atomic Work Revision

Choose the current runnable set when corrected deciding evidence arrives after dispatch and before synthesis. The candidate rule is to advance an immutable work revision, attach each completion against its active attempt lease, and admit it to selection only when its persisted input basis matches the current revision. This preserves unaffected work while keeping stale output as history.

## Current path

The search path is `ScientistAgentFabric._run_search_swarm` in `policy-engine/src/polisyos/scientist/agent/fabric.py:584`, which calls the supervisor near `:627`. Drafting and critique also use it (`fabric.py:902`, `:977`). `ScientistSupervisorAgent.run` in `policy-engine/src/polisyos/scientist/agent/supervisor.py:177` plans the supplied envelopes, executes them, then calls `_synthesize_results` once (`:195`, `:528`). The tier runner honors declared dependencies and returns one result with successes, failures, and winners.

`WorkerTaskEnvelope` has `input_payload` and open metadata but no typed work revision or evidence-basis ref. `WorkerTaskResult.bound_to` checks task/worker identity and section/vote routing (`workers.py:131`, `:179`, `:201`). The supervisor's dependency-DAG test proves roots precede children (`test_supervisor.py:261`). It does not revise evidence during a run or arbitrate work revisions.

N6's `GenerationCycleController.run` checks currentness at cycle start, then advances from a VOI decision and that cycle's revision request (`generation_cycle.py:13167`, `:13221`, `:13437`, `:13453`). It models terminal-driven progression without a concurrent source update against in-flight completion.

`ControlPlaneStore` offers a useful transaction pattern. `GenericModelInputEvaluationFrontierCAS` binds expected revision/ref and current basis. `complete_job` checks the active lease and applies the frontier CAS in the job transaction (`control_plane_store.py:1907`, `:8037`, `:10026`). Tests retain revision 1 for equivalent input, advance for changed input, and roll back stale expected refs (`test_control_plane_store_evaluation_frontier.py:1859`, `:2034`). That protects one evaluation frontier. A live lease can remain valid for its W4 attempt after W4's evidence basis ceases to be current for selection. These predicates must stay separate.

Closest notes cover the trigger from new matching facts (`../review-adaptation.md`), prompt-free replanning (`../interactions/autonomy-00.md`), and the later-source-to-task-revision bridge (`dispatch-01.md`). This note isolates concurrent work-revision choice and safe reuse during restart.

## Race and distinguishing control

Freeze a decision date and set a 100-seat eligibility threshold. W4 reads verified snapshot A=112, B=107 and dispatches `check-A`, `check-B`, plus a selector that depends on both and chooses the eligible route with the most seats. Since both qualify, W4 deterministically selects A (112 over 107). After dispatch but before selection, the source owner issues a verified correction for A, valid on that date, changing it to 82. Admission proposes W5.

Let W4 `check-A` finish while its attempt lease remains active. Record it under W4 as a candidate result, but exclude it from W5 selection because its persisted basis names the old A snapshot. W5 reruns A. If `check-B` finishes during restart, W5 may reuse it only if the persisted resolved-input fingerprint is identical. W5 then selects B. If the lease expired, reject attachment to W4. The fresh consumer resolves W5 and explains why W4's result is historical.

Test both orders. First, correction advances the head, then W4 A completes. Second, W4 A completes, then correction advances the head. Both occur before selection and both must select B. Atomic revision compare prevents a late W4 completion from moving selection backward. Reuse derives from persisted dispatch/input manifests. If dependency coverage is incomplete, mark currentness `not_established` and rerun the uncertain closure.

A negative control corrects unrelated route C from 95 to 96, with no dependency edge to the selector, or sends a matching correction whose valid-time interval excludes the decision date. No task reruns or head advances. A remains selected. This tests semantic impact against mere evidence arrival.

## Rival and recommendation

Cancel-everything is simple, but cancellation cannot undo provider spend or side effects and workers can return afterward. It discards B when its basis is unchanged and still needs a current-head check. A dependency-aware W5 preserves B, invalidates A and its downstream selector, and keeps late W4 output as history. Stable semantic task identity stays distinct from attempt ID and work revision.

The AAAI-25 PIE-D paper compares replanning affected agents with replan-all and uses old uncommitted paths as search guidance. Affected-only planning can time out as the changed set grows. Replan-all with guidance performs more reliably at scale. The study concerns delayed physical agents and supports cost/scale comparison, while PolicyOS currentness remains untested. [AAAI-25 PIE-D, method and experiments](https://ojs.aaai.org/index.php/AAAI/article/download/34506/36661)

Gradientsys describes parallel asynchronous agent calls and retry/replan after tool failures. Its evaluation tracks success, latency, and cost. It does not measure source-correction races. [Gradientsys preprint, sections 2 and 5–6](https://arxiv.org/abs/2507.06520)

Dagster 1.11.11's `_step_output_error_checked_user_event_sequence` rejects duplicate `mapping_key` values, and its matching dynamic-output test covers duplicate rejection and mapped outputs. The dynamic-graph guide demonstrates runtime fan-out and collection. Reuse stable task keys, then add PolicyOS content-bound basis and revision CAS. Dagster's identity check leaves evidence currentness to the caller. [Pinned function](https://github.com/dagster-io/dagster/blob/1.11.11/python_modules/dagster/dagster/_core/execution/plan/execute_step.py), [matching test](https://github.com/dagster-io/dagster/blob/1.11.11/python_modules/dagster/dagster_tests/execution_tests/dynamic_tests/test_dynamic_output.py), [dynamic graph example](https://dagster.io/docs/guides/build/ops/dynamic-graphs)

Extend the current manager with a verified source event, persisted task-basis manifest, and work-head CAS. The event carries source ref/hash, scope, valid time, and receipt time. LLM text can suggest a candidate replan. Only admitted typed evidence changes the authority-bearing basis. Expose current revision, invalidated tasks, reused basis, and late historical outputs to audit/API consumers. Publication remains under existing admissibility gates.

Pattern pass covers P02 evidence-to-runnable-set bridge, P05 candidate/authority, P08 valid and receipt time, P09 superseded-work lifecycle, and P10/P37 currentness bound to consumed evidence. This Supervisor path has `bridge_missing`, `semantic_test_missing`, and `surface_missing` for revision and reuse provenance.

The race experiment is proposed and unrun. Falsify this recommendation if equal persisted basis cannot safely reuse B, reversed arrival order changes current selection, or an active-lease W4 completion enters W5 selection after the A correction. Cancellation acknowledgement alone proves none of these properties.
