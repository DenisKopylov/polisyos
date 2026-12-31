# A live connection cannot certify a quiet fleet

*Candidate research.*

## Decision

Keep SSE as a wake-up and query-invalidation path. Report “no current differences” only after a fresh, complete snapshot for a named authorized scope matches its prior complete snapshot. Matching snapshots establish current agreement. They cannot show whether a transient change occurred and reversed during the outage. Earlier interruption and long-case notes cover personal resumption and case visibility. Here the question is fleet completeness after lost delivery.

## Confirmed path

The dashboard’s RunsLiveProvider connects through SseRealtimeTransport to GET /api/v1/runs/live. runsLiveMachine.ts::reduceRunsLiveState updates lastHeartbeatAt for received messages and for heartbeat-timeout. The provider exposes that as lastEventAt and Header.tsx labels it Updated at. A local timeout can therefore advance the displayed time without any received event. EventSource opening marks transport live before a snapshot arrives. Errors and heartbeat timeouts trigger degraded or polling state and reconnect.

Runtime routes/runs.py accepts a cursor, but _build_runs_live_payload calls RunIndexService.list_runs(cursor=None), scoped to the reader’s tenant and cell, with a default page size of 50. RunsListSnapshot carries page.count, page.total, page.next_cursor, status counts, and first-page rows. Status counts cover only those returned rows. Count versus total and a next cursor reveal partial coverage.

The stream cursor and generated_at are the same second-truncated wall-clock time. _stream_payloads hashes the full payload and uses that time as the SSE event id, so a later timestamp can emit a data snapshot with identical facts. Reconnect sends the prior cursor, but this route does not replay changes or identify a delivery gap. Open state and recent time are not fleet checkpoints.

A broad claim that the run index lacks snapshot protection would be wrong. Ordinary /runs pagination binds continuation to query and recipient, checks source generation, and rejects a changed decision-validity generation as snapshot_stale. The source test test_run_cursor_rejects_changed_decision_validity_generation checks that behavior. It protects a different cursor from the live stream’s timestamp. Header.tsx::sampleComplete also checks count, total, and next cursor before presenting a complete review count.

A ControlJob has its own owner and lookup. useControlJobStatus reads GET /control/jobs/{job_id} without cache, keys results by job and scope, and polls every three seconds while pending or running. Runtime reads one durable job record. /control/workers projects worker leases. /control/outbox returns a state-filtered page capped at 500. The inspected paths do not join these owners into the runs stream. Any combined view needs separate scope, checkpoint, and permission for each source.

## Options and evidence

Trusting an incremental cursor is unsafe without a monotonic per-owner revision, replay window, or duplicate/gap contract. Prefer treating messages as refresh hints and reconciling owner-scoped snapshots. Keep distinct checkpoints for Core run inventory, ControlJob status, worker leases, and outbox events. If a source cursor expires or coverage is partial, discard the quiet claim and relist that source.

Kubernetes client-go provides a mature precedent. At one pinned source commit, Reflector.ListAndWatch seeds a cache from a list resourceVersion and starts a watch from that point. Its TestReflectorExpiredExactResourceVersion begins with four pods, gets an expired version, relists to eight, and checks resource versions 0, 10, and empty ([Reflector source](https://cos.googlesource.com/third_party/kubernetes/+/cd2959b798e15b43dbca94c59bf307df798f3fdc/staging/src/k8s.io/client-go/tools/cache/reflector.go), [matching test](https://cos.googlesource.com/third_party/kubernetes/+/cd2959b798e15b43dbca94c59bf307df798f3fdc/staging/src/k8s.io/client-go/tools/cache/reflector_test.go)). Kubernetes documents 410 Gone recovery by clearing cache and relisting. Watch bookmarks provide a synchronized point but have no guaranteed cadence ([API concepts](https://kubernetes.io/docs/reference/using-api/api-concepts/#410-gone-responses)). This protocol is per resource.

Automation studies caution against confidence cues. Across three terrain-image studies with university students, Dzindolet et al. found explanations increased trust and sometimes unwarranted reliance ([2003 study](https://doi.org/10.1016/S1071-5819(03)00038-7)). Du et al.’s simulated-surveillance study of 60 found predictive values or overall likelihood supported more appropriate reliance than hit/correct-rejection rates ([2020 study](https://doi.org/10.1177/0018720819862916)). They support scope-specific freshness labels.

## Interaction and discriminator

Show the selected tenant/cell and filters, last reconciled time, and one of complete, partial, stale, unavailable, or reconciling. After reconnect, retain the last verified snapshot and time, then offer Reconcile now. Show transport separately from data freshness. Announce a changed reconciliation result without moving focus. New timestamps change read time only. Announce job changes only from reconciled results. A complete snapshot may say “no current differences in this scope.” It cannot say “nothing happened while disconnected.”

## Synthetic sequence

At 12:00, a complete Core run snapshot contains run-101, run-102, and run-103, total three. Separately, ControlJob cj-17 is pending. Delivery stops. At 12:00:02 run-102 completes and cj-17 completes. At reconnect, reconcile the Core run list and GET cj-17 independently, showing both current states with separate owner checkpoints. Negative control: no states change while generated_at advances. Update read time without announcing a job change. Partial control: 51 Core runs yield 50 rows, total 51, and next_cursor. Keep the view partial and never count ControlJob IDs as Core runs. A late duplicate older than the accepted owner revision must not roll state back. An expired continuation must force a fresh reconciliation.

The deciding check is an end-to-end replay through the actual stream, list consumer, and authorized job read with lost delivery, late duplicate, expired continuation, and changed worker lease. The proposal is falsified if the current consumer already reconciles the same named scope and every required owner before claiming quiet, while rejecting late or out-of-order data. No browser or live-runtime experiment was run.

## Pattern pass

P01/P02 cover producer-consumer flow and the cross-owner bridge, P03 visible coverage, P04/P08 freshness and time roles, P05 authority limits, and P10 semantic adequacy. The proposed quiet-claim capability has surface_missing and semantic_test_missing. A combined job/lease/outbox view also has bridge_missing. Keep the stream as a refresh hint until owner-scoped reconciliation supports a bounded quiet claim.
