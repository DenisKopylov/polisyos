# An admission frontier preserves human budget and scheduling choices

Candidate research.

## Decision

Use a versioned admission frontier for thousands of waiting tasks. A progress percentage is meaningful only against a named, frozen plan. It cannot tell a reviewer what can start under current permissions, dependencies, costs, and deadlines. Humans set the budget envelope, fairness domain, priority bands, and hard deadline meanings. Runtime recomputes eligibility and cost, then orders eligible work. Priority edits cannot make blocked work admissible.

## Existing PolicyOS path

`BudgetState.remaining`, `reserve`, and `commit_reservation` in `policy-engine/src/polisyos/scientist/orchestration/engine/budget.py:25-105` separate `spent` from `reserved`; remaining budget subtracts both. `BudgetLedgerComputeReservation` and `BudgetLedgerSnapshot` in `policy-engine/src/polisyos/scientist/orchestration/engine/budget_ledger.py:677-729,949-982` persist reservations with `reserved`, `unknown`, or `settled` status. The `BudgetLedger` protocol at `policy-engine/src/polisyos/scientist/orchestration/engine/budget_ledger.py:1534-1605` exposes `reserve_compute_once` and `settle_compute`. This is a strong reuse point for held versus committed cost. Provider-bound settlement also requires a selected receipt.

`ScientistSupervisorAgent._plan_envelopes` and `_WorkerReservations` in `policy-engine/src/polisyos/scientist/agent/supervisor.py:106-146,246-303` cap supplied work within one run. Shared worker holds are in memory, and `_synthesize_results` sums worker-reported costs (`policy-engine/src/polisyos/scientist/agent/supervisor.py:555-575`). It exposes skipped IDs, not a durable cross-run queue with deadline or source eligibility.

`Control` cost projection in `policy-engine/src/polisyos/runtime/http/services/control/response_shapes.py:128-168` preserves origin, settlement status, durability, and receipts. `agentPipelineCostEventSchema` in `policy-engine/apps/runtime-dashboard/src/api/validators.ts:6331-6366` binds attributed events to ledger durability. `AgentsTab` routes to `AgentPipelinePanel`, which shows per-run attempt and step costs plus unknown and unattributed values (`policy-engine/apps/runtime-dashboard/src/features/runs/routes/tabs/AgentsTab.tsx:11-53`, `policy-engine/apps/runtime-dashboard/src/features/runs/components/AgentPipelinePanel.tsx:350-408,890-900,1076-1114`). It is an audit surface after work runs. In the paths inspected, no bridge recalculates dependencies, current permission, deadline, and group cost to expose a queue frontier. For this scoped capability the states are `bridge_missing` and `surface_missing`, not a whole-checkout absence claim.

## Evidence and alternatives

A progress bar with editable priorities is easy to scan for a fixed plan. Airflow 3.4.1 supports task weights from upstream or downstream descendants, plus pools that cap slots and let heavier work consume more. This separates priority from capacity, but a pool is not a cost ledger or permission check. [Airflow priority weights](https://airflow.apache.org/docs/apache-airflow/stable/administration-and-deployment/priority-weight.html) and [pools](https://airflow.apache.org/docs/apache-airflow/stable/administration-and-deployment/pools.html) are useful precedents.

Slurm combines eligible wait age, fair share, association, job size, partition, quality of service, and resource factors. `sprio` exposes the breakdown. Age does not grow while dependencies or holds block eligibility, and it can max out, so show total wait beside eligible wait. Fair Tree ranks through an association hierarchy. These make ordering inspectable, but priority alone does not prevent starvation under a stream of higher-ranked arrivals. [Slurm multifactor priority](https://slurm.schedmd.com/priority_multifactor.html) and [Fair Tree](https://slurm.schedmd.com/fair_tree.html).

The Borg paper separates quota admission from priority scheduling. Quota is a resource vector scoped to a priority and period. Lower-priority work can be admitted yet remain pending, with a why-pending explanation and usage history. This supports a hard-constraint frontier before ranking. [Google's Borg paper, sections 2.5 and 2.6](https://research.google.com/pubs/archive/43438.pdf)

Dominant Resource Fairness can inform sharing scarce heterogeneous resources by users' dominant shares, after hard checks. It does not decide which evidence, permission, or fairness constituency should count. [The original DRF paper](https://www.usenix.org/legacy/events/nsdi11/tech/full_papers/Ghodsi.pdf) Airflow deadline alerts distinguish queue time, logical date, fixed time, and history-based estimates. An alert is not an admission contract. [Airflow deadline alerts](https://airflow.apache.org/docs/apache-airflow/stable/howto/deadline-alerts.html)

## Interaction proposal

Show the ledger revision and counts by eligibility reason, plus held and committed amounts. Keep the denominator tied to that snapshot. Each row shows owner and group, permission freshness and source, deadline type and source, dependency closure, cost bound and provenance, and total versus eligible wait. Filters should preserve summary counts.

Let a reviewer change priority band, park a group, or propose trimming it. Before commit, preview recomputed dependencies, costs, permissions, deadlines, affected work, and held-budget delta. Human approval creates the next schedule revision and durable hold. Unknown cost, stale permission, or unverified deadline source stays unresolved and outside the ready frontier. Trimming counts only if the recomputed graph permits the subset.

Use semantic table headings, keyboard-operable review, screen-reader labels for status and cost provenance, no color-only signals, and honor reduced-motion settings.

## Distinguishing experiment

Replay 1,000 mixed-cost work groups under identical budgets, permissions, deadlines, and dependencies. Compare manual priority-only order with a frontier that applies wait age and a human-declared fair-share domain only among eligible groups while injecting higher-priority work. Track deadline completion, overspend, permission violations, oldest eligible wait by domain, and eligible groups repeatedly bypassed. A bounded live trial could reserve at most one in twenty discretionary admissions for the least-served eligible domain during a fixed window. Hard constraints do not change.

Case: a three-member group has two current permissions and one stale authorization plus unknown cost. Show partial eligibility and the stale basis. Do not admit the whole group or treat unknown as zero. Keep current human order as the control under identical hard constraints. Falsifier: the frontier admits stale or over-budget work, or continuously eligible work is bypassed indefinitely. Unknown or stale inputs are blocked, not counted as starved eligible work.

## Pattern pass

Relevant patterns are P01/P02 for the ledger-to-consumer bridge, P03 for a queue-wide audit surface, P04 for composed ready/blocked/partial/unknown outcomes, P13 for reusing the ledger, P26 for informed human choice, and P37/P38 for predicates and proxies. Acceptance requires a real producer and persisted frontier revision, a reviewed action that creates a bound hold, and a semantic test proving stale permission, unknown cost, or a removed dependency changes admission. No queue-level chain is demonstrated in the inspected paths.

Practical consequence: extend the ledger and cost projection into a reviewer-controlled frontier. A contrary implementation that already binds the full pending set, recomputes dependency closure and current permission, and persists a human-reviewed admission revision would falsify the gap.
