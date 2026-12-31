# Substrate synthesis: keep evidence history, increment derivation

**Status: candidate research.** This note joins five engineering studies. It proposes a small evidence-update seam for PolicyOS and comparisons against existing owners. It is not a choice of new runtime or storage service.

## What each reference system actually solves

The five technologies address different operations.

| Need | Useful reference | What it does not establish |
|---|---|---|
| Update a graph or query after input differences | Differential Dataflow and DBSP | Whether an evidence correction is authentic, how law changes affect an old claim, or who may publish the result. Signed changes are computation inputs, not authorization. See [incremental dataflow study](substrate-01.md). |
| Resume a long-running process | Temporal workflow histories or Pekko entity journals | Exactly-once outside effects, semantic replay of law and source meaning, or claim authority. Durable process history and durable policy justification have different schemas. See [recovery study](substrate-02.md). |
| Admit competing work | Dominant Resource Fairness, Kueue, and Ray placement groups | Which task matters or which result is justified. Fair resource shares do not ensure short critical paths or equal access to an external provider quota. See [scheduling study](substrate-03.md). |
| Branch source data | Iceberg table refs and Nessie catalog branches | A complete model of claim dependencies. A coordinated table commit can still omit a legal basis, service condition, or affected conclusion. See [branching study](substrate-04.md). |
| Explain impact and support | Row/tuple provenance and claim dependency mapping | Whether the dependency declaration is complete. A missing edge can leave a stale claim green. See [claim-lineage study](substrate-05.md). |

The common architectural opportunity is a typed bridge from corrected or newly admitted evidence to affected claim records, followed by recomputation under pinned semantic versions. Each reference mechanism can implement one part after a measured need. A single new substrate cannot collapse evidence validity, derivation, queue admission, workflow recovery and publication into one meaning.

## Existing PolicyOS pieces and the unresolved join

There is useful real functionality to extend. Core resolves content-addressed manifests into a dependency graph and distinguishes present, missing, corrupted, depth-skipped and timed-out nodes (policy-engine/src/polisyos/core/artifacts/graph.py:16-26,59-87). The IR defines artifact and task vertices and typed produced, consumed, derived and invalidated relations (policy-engine/src/polisyos/ir/artifacts/lineage.py:23-85). Decision validity has scoped dependency indexes, records dependency events and triggers evaluation. A verified world-model correction event requires the expected snapshot key, stale status and source-bound predecessor refs (policy-engine/src/polisyos/scientist/validation/decision_validity.py:4106-4143). The existing claim resolver also binds dependency keys to exact claim-ledger bytes and a complete claim ID denominator (substrate-05.md, source refs there).

Foundry already reconciles actual method-output edges with persisted bytes in _reconcile_method_output_transfers (policy-engine/src/polisyos/foundry/execute/api.py:1927-1965). Its schedule check requires one completed sequential schedule (api.py:1895-1924). This is a meaningful narrow proof path. It does not by itself demonstrate a general incremental, cross-domain, claim-level engine. Conversely, the registry and lineage features above contradict the broad claim that PolicyOS has no dependency tracking. The remaining question is whether independently maintained mechanisms cover every affected claim on a real ordinary decision path, including rule changes, withdrawn facts and negative assertions.

## Proposed shape

Reuse the content-addressed artifact store, claim dependency resolver and current lifecycle bridge. Add an explicit change-to-impact contract only at demonstrated seams.

1. Preserve source-issued facts, corrections, expiry and withdrawal as distinct immutable events with exact source identity, schema/rule versions, purpose, scope and separate valid, observed, received and detected times. A retraction from a computation must reference its reason-bearing input event. It cannot erase an earlier signed justification.
2. Bind each derivation to exact input artifact IDs, rule version, producer, output claim IDs and dependency roles. Record positive support, counterevidence and closed-world assumptions separately. Unknown dependencies conservatively expand the invalidation set or make the claim limited.
3. Use the known dependency map to find candidate descendants. Recompute those descendants under the pinned rules and rebuild the current projection from verified results. Keep the prior version readable. Only the existing lifecycle and authority owner may move a recommendation to stale, contested, limited, superseded or publishable.
4. Reopen the selected results through their normal consumer and audit route. A scheduler, table branch or workflow receipt is evidence that work ran. It is not proof that the requested obligation is closed.

This keeps the provenance record append-only while allowing cheap derived views to be updated. It accommodates nonmonotone logic: a new row can defeat a previous no eligible record claim, a policy revision can alter interpretation with unchanged evidence, and two surviving derivations may still support a conclusion after one is removed. Until those cases are proved, stale every claim that might depend on the changed input.

## Test and adoption order

First compare full replay against the current artifact-key-to-claim mapping on a small frozen policy case. Change one admitted source row, withdraw it, replace it with an equal-valued row from another source/version, advance a rule, deliver one correction twice and out of order, and remove one of two alternative supports. Include one bounded negative claim whose no row premise is falsified by a later event. Assert exact affected claim IDs, exact retained unaffected IDs, status, rule/version binding and readable history against a full replay oracle. Remove each dependency edge while leaving the manifest and declaration in place. A green result reveals a false unaffected classification.

Measure total latency, p95 propagation delay, memory, stored history, bytes rewritten and human review time, including initial build and replay. Begin with selective re-evaluation over the current dependency index. Test Differential Dataflow or DBSP only if update fan-out and repeated recomputation are a measured cost. Test Temporal only if suspended cases, deployment changes or cross-service recovery fail under the current owner. Test Iceberg/Nessie only if candidate branches need independently readable multi-table consistency. Test a fairer admission layer only if offered-work traces show starvation or costly head-of-line blocking. Count every external service, retained state and operational burden. Stop at the simplest equal-cost design that preserves the exact semantic oracle.

Pattern pass: P01/P02 require producer, persisted event, bridge and actual claim consumer. P04/P05 preserve status and authority. P07/P08 bind exact rule versions and time roles. P13 prices complexity. P14 distinguishes independent evidence from shared lineage. P29/P37 require live recomputation and a falsifiable completeness predicate. Until the ordinary consumer reacts correctly to a removed or corrected input, name the actual missing bridge, verification or semantic test rather than claiming a general capability.

**Practical consequence:** strengthen the current source-to-claim impact path before evaluating an incremental engine. **Disconfirming observation:** if the existing resolver and full replay already produce the exact changed-claim set with acceptable latency and storage cost across the negative and rule-change controls, row-level provenance and new dataflow infrastructure are unnecessary.
