# Reachable service is not a service guarantee

*Candidate research. Read-only source review; no PolicyOS tests or experiments were run.*

## Decision

For a finite policy program, should a service claim rest on reachability, a dated deadline, or eventual service across every allowed scheduler run? Keep bounded deadline checks primary when the duty is dated. Add fair-lasso checking for unbounded liveness only under an exact, evidence-bound scheduler guarantee. Report reachability, deadline outcome, and fairness-conditioned liveness separately.

## Current path and scope

`foundry/contracts/state.py::QueueRuntimeState` carries per-agent status, priority, queue time, and service-start/completion times. `foundry/coupling/des_kernel.py::QueueDESKernel.advance_to` emits service events; `_schedule_service_events` orders eligible queued slots by priority, queue time, then slot. `DefaultPolicyCoupler.merge` consumes service-complete messages to update agent savings and income. `test_queue_des_admits_high_priority_first_under_capacity` and `test_opt_in_service_release_completes_six_of_nine_queued_agents` exercise these transitions, not starvation freedom.

With `require_service_release=True`, `_service_releases` takes eligibility updates for agents queued at call start. Its docstring says the release is simulation input, not an authoritative eligibility decision, and is not stored in queue state. A stale update is rejected. Missing interval evidence therefore cannot establish continuous enablement. The separate `policy_trajectory.py::_calendar` and `read_policy_delivery_incidence` paths report finite, dated cohort/group outcomes from a persisted native receipt. Scope of this negative finding is the named queue → coupler and trajectory → delivery read paths. Alternate consumers and artifact surfaces were not census-checked.

`synthesis.md` and `followup.md` relate service to dated capacity and choices. `interactions/continuity-00.md` concerns continuity during disputes. `horizons/feasible-00.md` and `feasible-07.md` cover same-path evidence, fixed denominators and corrections. `burdenqueue-00.md` and `burdenqueue-02.md` address eligible age, queue capacity and deadline feasibility. This case isolates recurring enablement and starvation across an infinite execution.

## Formal distinction and OSS evidence

Alpern and Schneider classify starvation freedom and guaranteed service as liveness. A missed deadline becomes a finite safety violation once the deadline and outcome coverage are complete. ([Alpern and Schneider, “Defining Liveness,” 1985](https://www.cs.cornell.edu/fbs/publications/DefLiveness.pdf#page=1))

TLA weak fairness requires eventual execution when an action stays continuously enabled. Strong fairness applies when it is enabled repeatedly with interruptions; it is stronger and should be used only when needed. ([Lamport, *Specifying Systems*, chapter 8.6](https://lamport.azurewebsites.net/tla/book-01-08-21.pdf#page=122)) Spin’s `pan` uses `-a` for acceptance-cycle search and `-f` to add weak fairness. NuSMV says fairness constraints restrict evaluation to fair paths and provides justice and compassion conditions. A fairness assumption can therefore remove a reachable starvation cycle from the checked paths. ([Spin `pan` manual](https://spinroot.com/spin/Man/Pan.html), [NuSMV fairness declarations](https://nusmv.fbk.eu/userman/v21/nusmv_3.html))

Kubernetes v1.32.0’s `dispatchLocked` uses its fair-queuing policy to select a queue and dispatch its oldest request. The matching `TestDifferentFlowsExpectEqual` sets a two-flow, 40-second simulation, 1% fairness margin and all-requests expectation. This is a finite allocation test for a configured request queue, not a public-service deadline or institutional guarantee. ([queue-set implementation](https://github.com/kubernetes/kubernetes/blob/v1.32.0/staging/src/k8s.io/apiserver/pkg/util/flowcontrol/fairqueuing/queueset/queueset.go#L3335-L3384), [matching test](https://github.com/kubernetes/kubernetes/blob/v1.32.0/staging/src/k8s.io/apiserver/pkg/util/flowcontrol/fairqueuing/queueset/queueset_test.go#L734-L763))

## Exact discriminator

Model one service slot and stable request IDs `A-17` and `B-04`. `A-17` stays queued. Its service action is enabled at each even tick and disabled at odd ticks while an eligibility window closes and reopens. `B-04` can be served at every open tick. `serve(A-17)` is reachable, yet a scheduler may serve B, close A’s window, reopen it and repeat. B completes each cycle while A waits. The lasso enables `serve(A-17)` infinitely often without taking it. Weak fairness permits it because A is not continuously enabled; strong fairness excludes it.

Give A a two-cycle completion deadline. At the deadline, a complete event cut with no `service_complete(A-17)` is a finite safety failure even under strong fairness. Strong fairness can allow service after many cycles, so it gives no deadline bound. Group totals can hide A’s starvation when B completes. The model needs stable person/request identity, eligibility interval boundaries, queue entry, start, completion, cancellation and enabled-action state.

## Recommendation and falsifier

Check without fairness first. Add weak fairness only where the exact scheduler model establishes continuous enablement. Add strong fairness only when the institution’s schedule or contract supports recurring-service fairness. Bind scheduler/version/configuration, identity and class scope, capacity, rule edition, time cut, event coverage, and provenance for each fairness predicate. Keep a supplied guarantee distinct from a recomputed or independently reconciled predicate. Show `reachable`, `deadline_met` or `deadline_missed`, `liveness under WF/SF`, and `not_established` separately. PolicyOS can assess the candidate model; the institution owns service, priority rules and external guarantees.

Negative control: remove the eligibility toggle so A stays continuously enabled. A weak-fair lasso that always serves B should disappear. Missing interval evidence should return `not_established`. Falsify the need for strong fairness if the exact scheduler proves A remains enabled until service or explicit ineligibility, since weak and strong fairness then coincide for that action. This comparison is proposed, not run.

Pattern pass: P01/P02 for artifact-to-consumer bridge, P04/P05 for composed status and authority, P08/P09 for interval and warning lifecycle, P10/P21 for semantic adequacy and grounded capacity, and P35/P37/P38 for complete denominators, fairness-predicate provenance and property-level discrimination. In this inspected scope, fair-lasso support is `bridge_missing`, `verification_missing`, `surface_missing` and `semantic_test_missing`. A scheduler fairness producer is `producer_missing` until its exact guarantee is supplied and verified. No promotion authority is proposed.
