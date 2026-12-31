# Preserve subordinate obligations when a manager replans

**Decision.** Should a restarted or replanned run count as complete after its manager emits a plan that omits an unfinished subordinate goal? Reconcile every obligation in the admitted starting set against a verified result or a separately authorized retirement record. Plans can change while obligation identity persists.

## Confirmed PolicyOS path

`runtime/quality/design_axes/coupling_composition.py::RecursiveDesignGraph` gives a recursive graph node refs, parent-child edges, and a rule version. `runtime/quality/recursive_generation_cycle.py::RecursiveGenerationCyclePartialRunV2` binds partial execution to that graph and recomputes node membership, topology, pending nodes, and budget frontier. Its `recursive_partial_graph_denominator_mismatch` check catches a dropped node inside one graph snapshot. V3 records a failed child while preserving completed siblings and later pending siblings.

`tests/unit/runtime/quality/test_recursive_generation_cycle.py` exercises a nested partial failure with a later sibling still pending. It reloads the partial, checks a completed producer result, and rejects a removed completed sibling or a later sibling falsely marked complete. `runtime/http/routes/runs.py::_candidate_simulation_checkpoint` projects pending and completed refs into run details. `apps/runtime-dashboard/src/features/runs/routes/tabs/OverviewTab.tsx` displays both groups. This is meaningful same-run coverage with a consumer.

The reviewed path does not bind a starting obligation set across graph revisions. A node ref identifies a graph member and its hash binds it to one snapshot. I found no cross-revision relation saying a renamed child serves an old obligation, a new child replaces it, or an issuer authorized retirement. No runtime failure was established.

`scientist/agent/workers.py::WorkerTaskEnvelope` binds a task ID, dependencies, objective, and expected output. `ScientistSupervisorAgent.run` accepts a fresh envelope sequence, applies a per-run cap, and returns results plus skipped IDs. `scientist/agent/fabric.py::_run_draft_cycle` records draft ID, reviewed IR ref, stop reason, and iteration limit. Its result stays bound to the latest review. Neither trace carries an initial subordinate-obligation denominator across replans. For this boundary, capability gaps are `artifact_missing`, `bridge_missing`, and `semantic_test_missing`. An authorized retirement event is `producer_missing` in this route.

## Evidence and inference

Cemri et al. label 1,642 traces across seven systems with failures including premature termination, incomplete verification, context loss, and derailment. The study motivates independent end-state checks. It does not isolate cross-replan identity, and its task mix and LLM-assisted annotations do not estimate PolicyOS rates ([MAST study, 2025](https://arxiv.org/abs/2503.13657)). Li et al. define solvability, completeness, and non-redundancy. Their ICLR 2025 study reports over 15% of queries still had decomposition issues under instruction-only prompts, then uses a detector against the original request to suggest edits. This is a rival check for initial completeness, but it does not preserve durable obligation identity or retirement authority ([Agent-Oriented Planning in Multi-Agent Systems](https://arxiv.org/abs/2410.02189)).

Magentic-One treats its natural-language plan as a guide, resets agent context after task-ledger updates, and may return a best guess at termination ([paper, §4.1](https://arxiv.org/abs/2411.04468)). At pinned AutoGen commit `226b37d07b9e95e3e4759439758c0954d90e5b4c`, `_orchestrate_step` invokes replanning on stalls, `_update_task_ledger` rewrites the plan, and `_reenter_outer_loop` resets agents and clears the conversation thread ([source](https://github.com/microsoft/autogen/blob/226b37d07b9e95e3e4759439758c0954d90e5b4c/python/packages/autogen-agentchat/src/autogen_agentchat/teams/_group_chat/_magentic_one/_magentic_one_orchestrator.py)). The matching test round-trips saved task, facts, plan, and history and asserts equality. It does not check that a goal survives replan ([pinned test](https://github.com/microsoft/autogen/blob/226b37d07b9e95e3e4759439758c0954d90e5b4c/python/packages/autogen-agentchat/tests/test_magentic_one_group_chat.py)). This remains unproven here.

## Recommendation and boundary

Extend the canonical graph/checkpoint path with a content-bound obligation-set ref and lineage from each graph node or nested child to immutable obligation IDs. Preserve the admitted starting denominator across revisions. New obligations append. Rephrasing, splitting, or merging creates an explicit mapping while the original ID remains visible. A missing mapping leaves the old obligation open. Omission, summary wording, timeout, and completed siblings do not retire it.

Keep result and retirement records distinct. A result links to a leaf artifact and verifier. A retirement links the prior ID to an issuer, authority purpose, scope, rule version, reason, and effective time. PolicyOS can project a received, verified retirement into its justification. An LLM can propose mappings or flag review, not retire a public obligation. Extend existing graph and run-details owners.

Show coverage separately from completed-leaf correctness. Reviewers should see `3 original obligations: 1 verified, 1 partial, 1 open`, the open ID, latest revision, and missing evidence. A retired row shows its authorizing record. Use keyboard-readable text and announce changes without color or motion dependence. The starting set supports claims about its own coverage. Expose when completeness against the original request is unverified.

## Distinguishing sequence and falsifier

Start with obligations `A`, `B`, and `C`. Verify `A`; keep `B` open for a jurisdiction-specific source. Decompose `C` into nested children `C1` and `C2`, checkpointing verified `C1` and pending `C2`. Restart the manager and create revision 2 with `A` and a summary of `C1`, omitting `B` and `C2`. Expected state is `A` verified, `B` open, `C` partial. A copied current-plan ledger could call this complete.

For the retirement control, admit an issuer record retiring `B` for a named scope and period. Show `B` retired while `C2` stays pending. Reordering or rephrasing the same obligations with valid identity mappings preserves state. Corrupting `C1` leaves coverage accounted while correctness fails. This separates coverage, leaf correctness, and authorized retirement.

The recommendation is falsified if an ordinary PolicyOS path already reconciles the starting set through these revisions and readback shows the omitted IDs, or if reconciliation misses `B` after omission or flags a mapped, semantically unchanged rephrase as a new obligation. No experiment or product test was run.

**Pattern pass.** P02, P04, P05, P07, P08, P10, P15, P25, P35, P37, and P38 apply. Require a complete admitted denominator and replayable identity relation. Compose pending, partial, completed, and authorized-retired distinctly. Coverage does not certify correctness. Manager summaries remain candidate evidence until the appropriate producer or issuer validates them.
