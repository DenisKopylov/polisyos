# Worker parallelism reaches a verifier and reader bound

**Decision.** Keep the bounded DAG schedule and set candidate concurrency from measured resource capacity. Report downstream throughput when an exact verifier result reaches a fresh consumer. Stream verified results when that consumer can use a partial set. Change verifier concurrency or graph scheduling only when measurements show that stage is the bottleneck and the final gate remains intact.

## Confirmed path

`ScientistSupervisorAgent.run` in `policy-engine/src/polisyos/scientist/agent/supervisor.py` validates worker envelopes, builds topological tiers through `_worker_execution_tiers`, limits calls with `max_parallel_workers`, and completes each tier before moving on. `test_supervisor_executes_worker_dependency_dag_by_tiers` proves two roots finish before a dependent child starts.

The selected `scientist_policy_verified` workflow has one `RunSourceVerificationNode.execute` graph node. It recomputes frame, candidate-pack, and source-pack bindings, then persists a `SourceVerificationReport`. Inside that node, `_maybe_verify_with_llm` allows eight bundle calls at once and caps the selected bundle count by `max_verifier_calls` (default 500). LLM proposals become unresolved gaps. Its end-to-end test keeps verified claims empty and expert review required when semantic relation verification is missing. A single graph vertex still runs a bounded parallel service. Downstream report composition and authority checks remain separate.

`AsyncWorkflowExecutor._execute_tiers` and `_run_parallel_tier` also await the runnable tier as a group, with `max_parallelism`, optional resource-profile limiting, semaphore wait, and fail-fast handling. Metrics cover node/tier duration, status/retries, initial tier queue depth, and semaphore wait. `record_backpressure` receives `active_tasks=0` at tier entry. In this inspected metrics path, no joined measure follows a candidate through verifier disposition to fresh-consumer acceptance. This is `surface_missing` for this throughput measure only.

`PhaseBarrierLedger.assert_barrier_passed` requires a passed, scoped record. Its `test_ledger_rejects_scope_mismatch_inside_the_requested_run` rejects a foreign tenant. Configured slots are limits. Compute/provider capacity and consumer readiness need separate measurements.

## Work, span, and a miniature DAG

Cilk’s fully strict work-stealing bound is `T1/P + O(T∞)`, with `T1` work and `T∞` the critical path. Amdahl’s 1967 article describes sequential work as a speedup ceiling, though its Berkeley-hosted text is a retyped historical paper. Little’s law relates mean queue population, arrival rate, and time under finite stationary means. Remote services and human consumers need their own capacity terms. [Blumofe and Leiserson, *Scheduling Multithreaded Computations by Work Stealing*](https://www.cs.utexas.edu/~venkatar/sys_perf_analysis/ws_theory.pdf#page=1) · [Amdahl, “Validity of the Single Processor Approach”](https://www-inst.eecs.berkeley.edu/~n252/paper/Amdahl.pdf#page=1) · [Little, “A Proof for the Queuing Formula”](https://pubsonline.informs.org/doi/10.1287/opre.9.3.383)

Assume four independent candidate tasks take four minutes each. A tier barrier waits for all four. One verifier takes three minutes per check and one downstream reader takes one minute per verified item. Candidate C is `ambiguous` and needs a four-minute evidence rework plus a three-minute recheck. The tier duration is `G(P)=4*ceil(4/P)`, so P=1/2/4 takes 16/8/4 minutes. With rework overlapping D’s check, the last reader finishes at `G(P)+17`, or 33/25/21 minutes. A clear P=4 batch finishes in 17 minutes.

| Candidate cap | Candidate tier | Last item after C rework |
| ---: | ---: | ---: |
| 1 | 16 min | 33 min |
| 2 | 8 min | 25 min |
| 4 | 4 min | 21 min |

At steady state, this verifier checks at most 20 items per hour. One rework per four items lowers the successful-item ceiling to 16 per hour. P=4 can offer 60 candidates per hour, so work queues at verification. If the ready reader handles six items per hour, reader capacity becomes the end-to-end limit. C stays `review_required` until exact evidence and re-verification resolve it.

CPython 3.14.0's `asyncio.Semaphore.acquire` waits when its counter is exhausted. The matching `SemaphoreTests.test_acquire` exercises the cap and waiting tasks, including cancellation. These establish admission behavior, while a configured semaphore value does not measure downstream service rate. [Semaphore source](https://github.com/python/cpython/blob/v3.14.0/Lib/asyncio/locks.py#L323-L404) · [matching tests](https://github.com/python/cpython/blob/v3.14.0/Lib/test/test_asyncio/test_locks.py#L848-L953)

## Recommendation and discriminator

Compare the current bounded verifier and tier join with incremental release of verified items or parallel independent checks. Prefer stage-local backpressure and a verified stream when the consumer contract admits a partial set. Preserve final reconciliation and the authority barrier. Parallelize checks only when content binding, report status, and the final consumer predicate remain unchanged. Retry failed calls only under an existing idempotent operation and budget. An ambiguous or unavailable source remains limited while waiting for new evidence or owner review.

Measure the complete assigned-case denominator, exact input/profile and rule versions, candidate timing, verifier queue age and concurrency, `pass`/`limited`/`review_required`/`failed` dispositions, rework count, resource reservations, and fresh-consumer acceptance. Show states with source and report refs. Count candidate production, verifier checks, and accepted items separately. The null control changes only worker cap while inputs, reports, and consumer choices stay fixed. Timing can change while status, provenance, accepted set, and authority stay constant. Falsify this recommendation if matched replays show higher fresh-consumer throughput or lower accepted-result latency beyond today's cap at the same resource budget, without more queue age, rework, stale outputs, scope errors, or authority mismatches. That would show the assumed verifier or reader ceiling was wrong, or tier scheduling left usable capacity idle. No product tests or experiments were run.

Pattern pass: P02 bridge, P04/P07/P08 mixed status and exact replay, P05/P15 candidate boundary, P10/P29/P32 semantic and resolved evidence checks, P13 proportional cost, P21 grounded capacity, P35 complete denominator, and P37/P38 predicate provenance and a divergent case. The risk is to treat worker count or semaphore configuration as verified throughput. The target is an event-to-fresh-consumer measure on the same basis. `review-integration.md` already covers source-correction fan-out and ready-to-admitted lag. `interactions/hiddenwork-02.md` covers interrupted-job readback. `interactions/hiddenwork-03.md` covers software-update recutting. This note isolates within-run critical path and verifier/consumer capacity.
