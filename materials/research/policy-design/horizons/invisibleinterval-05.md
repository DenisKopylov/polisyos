# A verified snapshot cannot prove an uninterrupted interval

## Decision

On reconnect, a fresh snapshot may support a current-state claim. A history-sensitive claim needs bounded occurrence recovery from the existing source owner. If that owner cannot prove coverage, keep the snapshot and set the positive `uninterrupted` claim to `not_established`. Missing history does not prove an interruption.

## Confirmed path and primary evidence

In `policy-engine/src/polisyos/runtime/http/routes/runs.py`, `_build_run_live_payload` reads a current run and timeline projection. `_stream_payloads` emits changed snapshots and keepalives. `stream_run_live` accepts a `cursor` query parameter, but the inspected path does not use it for recovery. Its event ID is timestamp-derived. The dashboard transport can pass a cursor, while `useRunLiveUpdates` handles a matching snapshot by invalidating run queries. No occurrence interval is reconciled there. Inspected tests `test_hidden_runs_sse_channels_emit_versioned_contracts` and `test_runs_sse_snapshot_and_timeout_share_final_data_encoder` cover snapshots, not interval completeness. This is a snapshot contract with an interval link absent in this path, not a verified product failure.

I read etcd's v3.5 watch API, v3.5.28 `watchableStore.syncWatchers` and `kvsToEvents`, and `TestStartWatcherFromCompactedRevision` plus `TestDeleteEventDrop_Issue18089`. The API defines inclusive `start_revision`, scoped ranges and filters, progress responses with no events, and cancellation when the requested history was compacted. The code reads retained revision history and filters keys. A store revision is a cursor coordinate, not a count of events for a filtered reader. These are etcd semantics, not evidence that PolicyOS has this retention. [etcd Watch Streams](https://etcd.io/docs/v3.5/learning/api/#watch-streams), [etcd v3.5.28 watchable store](https://github.com/etcd-io/etcd/blob/v3.5.28/server/mvcc/watchable_store.go), [etcd v3.5.28 watch tests](https://github.com/etcd-io/etcd/blob/v3.5.28/tests/e2e/watch_test.go).

Kubernetes documents relisting after a 410 Gone history-expiry response. That restores a current view and restarts watching. It does not reconstruct expired occurrences or prove consumer use in the gap. [Kubernetes API change detection](https://kubernetes.io/docs/reference/using-api/api-concepts/#efficient-detection-of-changes).

## Recovery choice

Ask the existing source owner for occurrences in `(c0, w1]`, where `c0` is the last durably acknowledged cursor and `w1` is the verified snapshot watermark. Bind the query to source and partition, tenant or audience, run or object, event filter, and schema or rule version. The result needs `complete`, `partial`, `compacted`, or `unavailable` coverage, exact scope, cursor bounds, retention floor, provenance, and occurrence references. An empty result proves no matching occurrence only with complete coverage for the full scope. Deduplicate inclusive boundary records by stable source identity. Do not require every numeric revision to occur in a filtered result.

Snapshot-only is useful for current state, but cannot establish that no suspension occurred or that nobody acted while the reader was away. A full rerun can rebuild a derived result only if immutable inputs and the applicable rule version survive. It cannot prove what a consumer actually used without a separate consumer or action receipt. Prefer bounded recovery because it fetches only the disputed interval through the existing owner. If unavailable, preserve the snapshot and leave continuity unresolved.

## Exact sequence and interaction

At revision 104, object A is active and the reader durably acknowledges 104. It disconnects. A is suspended at 105 and reinstated at 106. B changes at 107. The source compacts through 106. Reconnect starts at 105 and gets compacted-history status. A fresh snapshot at 107 verifies A active, yet cannot erase the missed occurrences or establish whether a consumer used A while suspended.

For the disjoint control, revisions 105 and 106 affect B only. A complete query scoped to A returns empty. The numeric jump from 104 to 107 does not imply a missing A business event.

Show `snapshot verified at 107` separately from `interval complete`. On recovery failure, keep the snapshot visible and show `continuity not established`, with an action to retry the same scoped owner query when available. Put the status in accessible text beside the run summary. The recovery result can change the claim. A reconnect indicator alone cannot.

## Gate and falsifier

For a path claim, require a verified snapshot at `w1`, complete coverage for the exact scope, and no disqualifying occurrence. Missing, compacted, partial, or mismatched coverage yields `not_established` and denies positive `uninterrupted`. It does not assert interruption. A source receipt cannot prove consumer use. That needs a complete receipt from the consumer or action owner. Under P37, only a `recomputed` or `independently_reconciled` decisive predicate can support this gate. `consumer_asserted`, `institutionally_supplied`, and `not_established` fail closed. Relevant patterns are P01/P02 for the interval artifact and bridge, P04/P05 for status and authority, P07/P08 for replay and time scope, P10/P32 for semantics and binding, and P37 for predicate evidence class.

Register state for continuity adjudication in the inspected SSE/read path is `absent/unallocated`. I found no producer or consumer for a scoped interval result there. An extension would need a typed coverage artifact from an owner that can prove retained history and exact scope, orchestration that binds it to the snapshot and decision, and a consumer that distinguishes path completeness from consumer-use evidence. Semantic tests must include a compacted denial and the disjoint empty-interval control. These are prerequisites, not a claim that a capability exists.

A distinguishing test should retain A's suspend and reinstate records, return complete coverage, and deny `uninterrupted`. Then compact them and preserve the snapshot while denying the claim. Moving both occurrences to B should let only A's complete-empty path control pass. Removing scope binding or coverage proof must fail the gate. These tests were not run. The recommendation is falsified if the existing owner already provides independently reconciled, scope-bound coverage and the consumer plus semantic tests verify positive and negative outcomes. If no decision depends on interval history, snapshot-only may suffice. No local product tests were run.
