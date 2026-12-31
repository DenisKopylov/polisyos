# Investigate shared dependencies once while each decision stays live

*Candidate research from source review. No product tests, live interactions, or prototype experiment were run.*

## Decision

Represent one diagnosis with one cohort action only when each member binds to the same current dependency content hash, owner and audience scope, rule version, and next action. Keep every affected decision addressable. A child with different authority, deadline, evidence basis, audience, or required action stays individually actionable. Hash-bound readback can close the common investigation. Each decision still needs its own current-validity re-evaluation. A membership or dependency revision invalidates the cohort and triggers recomputation. This adds replay continuity through fan-out and churn to earlier cause-aware grouping work.

## Confirmed PolicyOS path

`RunIndexService.list_runs` and `GET /api/v1/runs` produce authorized tenant and cell scoped run summaries with pages capped at 200 and query-bound cursors. `_record_page` pins an index generation and refuses a continuation when the current decision-validity generation changes. `with_current_validity` overlays decision status and review-required fields. This is useful read context. It carries no agent-job membership or actionable-job state.

`DashboardActionQueueContent` reads a 24-run sample, selects the first four artifact-bearing runs, and displays ID, duration, artifact count, and status. Sample scope is labeled complete, partial, or unknown from total and cursor state. It cannot establish a fleet job denominator.

`CycleBoardProjectionService._compose` builds typed rows from governed owner packets and known N10 capstone and legacy fixture cohorts. `CycleBoardCoverageGap` sets `exhaustive=False`, names future production recursive-cycle `DesignProblem`s as unknown, and lists `artifact_missing` and `bridge_missing`. The authorized `CycleBoardPage` displays the rows and gap. In these inspected paths the revision-bound fleet cohort remains `producer_missing`, `bridge_missing`, and `surface_missing`, with `semantic_test_missing`.

## Evidence and transfer limits

Laberge and colleagues’ available abstract describes 24 certified operators in a simulated process-control comparison. An equipment-area alarm tracker with a formal response strategy produced more process-event responses and fewer false responses than a traditional list. The result supports cause-oriented navigation. The simulation did not test policy decisions or grouped closure. [Laberge et al., alarm-flood study](https://www.sciencedirect.com/science/article/pii/S0169814113001388)

Sarter and Woods’ NASA paper combines pilot reports, transition training, and a part-task simulator study with 20 airline pilots. It identifies high-tempo demands to track what automation is doing and what it may do next. Its 1995 cockpit setting limits transfer to a policy runtime. [Sarter and Woods, supervisory mode awareness study](https://ntrs.nasa.gov/api/citations/19940008774/downloads/19940008774.pdf#page=55)

A 22-person dynamic-positioning simulation found change-detection support improved situation-awareness recovery after interruption but raised workload without interruption. A full-scope nuclear simulator with licensed crews found awareness increased with higher automation, with no predicted workload or failure-task effects. These simulator contexts support testing actual attention and exception capture. [van der Kleij et al., 2018 experiment](https://www.sciencedirect.com/science/article/abs/pii/S0169814117300136) · [Jamieson and Skraaning, 2020 study](https://pubmed.ncbi.nlm.nih.gov/31348685/)

Prometheus Alertmanager v0.28.1 groups alerts by configured labels and route. `Dispatcher.processAlert` locates a route group by fingerprint and inserts the alert. `TestGroupLabels` checks that selected labels `a` and `b` remain while `c` is excluded. `TestAggrGroup` checks wait and later batch timing. Docs describe earlier delivery with a shorter group wait and more collection time with a longer wait. Label equality alone establishes no causal edge or admissible policy action. [Alertmanager grouping function](https://github.com/prometheus/alertmanager/blob/v0.28.1/dispatch/dispatch.go#L294) · [group-label test](https://github.com/prometheus/alertmanager/blob/v0.28.1/dispatch/dispatch_test.go#L279) · [aggregation-group timing test](https://github.com/prometheus/alertmanager/blob/v0.28.1/dispatch/dispatch_test.go#L35) · [group configuration](https://github.com/prometheus/alertmanager/blob/v0.28.1/docs/configuration.md#L189)

## Exact synthetic replay

At 09:00, a future producer emits a complete tenant T and cell C snapshot R17 with 3,201 pending jobs across 65 decision references. Only a completed traversal under that scope establishes the 3,201 denominator. Of the jobs, 3,200 across 64 decisions bind to dependency hash D, one owner route, rule v4, and the same repair action. The remaining decision has conflicting evidence and a 09:08 deadline. Show 3,201 jobs and 65 decisions, with one 3,200-job investigation cohort and one separately actionable exception. Include the cohort’s revision and oldest eligible wait, and the exception’s conflict, deadline source, and permitted next action. Oldest and newest arrival counts describe the burst. They leave the distinct impact and tail at risk unresolved.

At 09:02, one cohort member binds to rule v5 and a new retry appears. R17 no longer certifies membership. Recompute under R18 and show changed or unavailable members. At 09:04, verified repair changes D to D2. Close the shared investigation after hash-bound readback, then re-evaluate the 64 decisions individually. Keep the exception open until its conflicting basis is resolved. Show oldest eligible wait and at-risk deadlines by declared fairness domain so the large cohort cannot starve a small eligible tail.

As the negative control, preserve failure text and owner but change one child’s dependency hash. That child must leave the group. Repairing D must not change an untouched decision. Either failure would show the grouping proxy is wrong.

## Surface, boundary, and test

Use a semantic list with a parent disclosure and individually keyed children. “Open shared diagnosis” starts the common investigation. Child links open current decisions. On revision change, keep focus stable, show stale or recomputing state, announce changed counts, and honor reduced motion. Keep partial, tenant-bounded, stale, or unavailable denominators explicit.

PolicyOS may custody scoped justification and evidence binding. Cohort membership cannot supply external authority or promote an LLM-suggested cause to a verified dependency. Relevant patterns are P02, P03, P04, P05, P08, P09, P10, P13, P32, P35, P37, P38, and P40. Reuse the scoped run index and revision checks. Add a job producer and replay bridge only if the queue owner can bind each job to its decision, dependency, rule version, and audience.

Compare a flat list with this cohort view on the same 3,201-job fixture. Measure false joins, missed disjoint deadlines, membership reconciliation, child decisions changed after repair, and oldest eligible wait by fairness domain. Keep the current decision-validity signal and an unaffected decision as controls. The recommendation is falsified if an existing production consumer already binds a complete scoped job set to verified common dependencies and rechecks each child across source revisions while preserving the disjoint decision.
