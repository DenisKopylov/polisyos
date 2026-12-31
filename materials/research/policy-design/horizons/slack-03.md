# Predict the useful handoff start from receiver readiness

*Candidate research from direct source review and primary references. No product tests, benchmark runs, or live service interaction were performed.*

## Decision

Estimate the latest useful handoff request from when the next authorized recipient can resolve and re-verify the exact persisted basis. Producer time, heartbeat, and broker delivery confirmation describe earlier transfer steps. If availability, current scope, or verification time is unknown, report `not_established`, wait on a durable workflow/event read for a stated interval, or seek an authorized alternate. The forecast is advisory and grants no authority.

For deadline `D` and request time `t`, estimate eligible start as `max(t + transfer/queue, next_authorized_availability) + resolve_and_reverify`. Add decision/action duration and an explicit safety margin. Latest request is the final `t` whose end-to-end service bound fits before `D`.

## Existing path and gap

Under `policy-engine/src/polisyos/scientist`, `governance/human_review/packets.py::persist_review_packet` stores a schema-versioned packet in CAS. `governance/human_review/queue.py::enqueue_review_packet` and `governance/human_review/queue.py::assign_review` attach its exact reference and reviewer. Assignments have `assigned_at` and optional `due_at`; queue snapshots have `updated_at`. `policy-engine/tests/unit/scientist/governance/human_review/test_queue.py::test_review_queue_assigns_and_persists_packet` proves readback. No production caller for these queue helpers was found.

The consumer path is `nodes/builtins/decide/decision_packet/enrichment.py::_attach_human_review_projection`, which calls `governance/human_review/admission.py::resolve_human_review_admission` on selected packet, decision, and decision-packet refs. `governance/human_review/decisions.py::human_review_status` requires admission bound to exact packet and decision refs before projecting approval. The resolver marks appointment, currentness, and review-duration provenance `not_established`, and `is_admitted` is false. `policy-engine/tests/unit/scientist/governance/human_review/test_admission.py::test_stale_caller_timestamps_do_not_establish_currentness_or_duration` rejects timestamps supplied by a caller. This is candidate evidence with a fail-closed consumer, not a completed handoff.

Recipient-ready receipt and latest-start producer are missing, with their queue bridge, visible forecast, and semantic test. The queue helper is `implemented_but_not_orchestrated`; this clock capability has `producer_missing`, `artifact_missing`, `bridge_missing`, `surface_missing`, and `semantic_test_missing`.

## Competing approaches and sources

Transport age, lag, or heartbeat is useful for service health. Temporal separates task scheduling from worker pickup, while a heartbeat reports a running worker’s progress. Schedule-to-start measures queue wait, not human availability or basis review ([Temporal task and timeout semantics](https://docs.temporal.io/encyclopedia/detecting-activity-failures)). RabbitMQ’s publisher confirm is broker-side and distinct from consumer acknowledgement ([RabbitMQ 4.1 confirms](https://blog.rabbitmq.com/docs/4.1/confirms)).

Celery v5.5.2’s `Request.on_success` acknowledges a late-ack task after successful processing; `test_on_success_acks_late` checks it ([source](https://github.com/celery/celery/blob/v5.5.2/celery/worker/request.py#L502-L515), [matching test](https://github.com/celery/celery/blob/v5.5.2/t/unit/worker/test_request.py#L682-L687)). That certifies task completion, not reviewer eligibility.

Zanzibar’s 2019 paper makes post-change authorization checks respect ACL causal order ([USENIX paper](https://www.usenix.org/system/files/atc19-pang.pdf)). etcd v3.6 contrasts quorum linearizable reads with possibly stale serializable reads. Its listed benchmark is etcd 3.2.0 on named hardware, illustrating freshness/latency cost rather than PolicyOS timings ([etcd guide](https://etcd.io/docs/v3.6/op-guide/performance/)).

A 1998–2001 study of 1,346 invitations to 690 reviewers at one Croatian medical journal found a 29-day median and 52.4% on time ([Kljaković-Gaspić et al.](https://pubmed.ncbi.nlm.nih.gov/14602513/)). This historical single-journal setting is not a PolicyOS baseline. Measure by role and route.

## Exact sequence and discriminator

For a synthetic 17:00 deadline, R1 is available at 16:42. Assume deterministic bounds of 4 minutes for transfer/queue, 7 for basis resolution and scope re-check, 5 for decision/action, plus a 4-minute safety margin. Then `max(t + 4, 16:42) + 7 + 5 + 4 <= 17:00`; 16:40 is the latest useful request. At 16:41 the bound reaches 17:01. These are fixture bounds, not observed PolicyOS service levels.

Do not add separately estimated p90s as if they formed an end-to-end p90. In 100 held-out synthetic handoffs, suppose 10 exceed the queue p90 by 5 minutes and a disjoint 10 exceed the verification p90 by 5 minutes. Both marginal p90s hold, but only 80 cases meet both and the 4-minute margin does not cover either overrun. A forecast needs a measured joint end-to-end completion law, or component exceedance budgets whose sum is bounded. For example, `P(queue overrun) <= .02`, `P(verification overrun) <= .05`, and `P(action overrun) <= .03` give at least 90% joint coverage by the union bound, if those held-out bounds are calibrated. Keep any fixed safety margin separate.

At 16:31 packet A v7 is persisted and the broker confirms at 16:34. The institution revokes R1’s scoped appointment at 16:39; PolicyOS admits the source event at 16:41. At 16:42 a fresh read sees the revocation and refuses R1. A delayed “start review v7” arrives out of order at 16:45 and cannot restore eligibility. If R2 is next available at 17:08, no useful start remains. Independently authorized sibling packet B is re-read at 16:44 and stays current. Removing the revocation should let A complete on the same fixture bounds; B must remain unchanged.

Show `queued`, `recipient available`, `basis re-read`, `scope current`, `verification complete`, and `decision due` as separate states. Include audience, tenant/cell/resource scope, exact artifact ref/hash, rule version, and source/admission/receipt/read/action times. Offer a bounded wait or authorized reassignment when the recipient is offline or out of scope. Keep keyboard order and focus stable across refresh, and announce changed eligibility.

Compare receipt-based timing with producer-age and delivery-ack estimates on identical persisted cases and deadlines. The recommendation is falsified if an existing durable reader provides the same fresh recipient-ready boundary and predicts deadlines at least as well without added observable error or queue cost.

## Pattern pass and continuity

P01/P02/P03 cover the missing producer-to-consumer bridge and surface. P05/P32 require current scope and exact content-bound refs. P08 separates event, admission, receipt, read, and action clocks. P09 preserves deadline warnings. P10/P37/P38 require the actual “can this recipient act in time?” predicate. P12 applies to the issuer/queue/reader handshake.

`../synthesis.md` and `../followup.md` discuss late evidence and durable returns; this case isolates pre-deadline handoff latency. `timing-00.md` studies event timing. `../interactions/returnloop-00.md` and `../interactions/continuity-00.md` cover reconciliation and reopening; `../interactions/flight-00.md` and `../interactions/flight-08.md` cover controls and readback.
