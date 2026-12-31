# Queue competing research reviews within a declared attention window

## Decision

Use one delivery scheduler across research agents. Defer to the next declared review boundary if the review still fits before its decision deadline. Interrupt only within the declared attention window when waiting would pass the latest safe start. Count delay and interruption, including resumption cost, separately. An agent confidence label does not determine timing. Gate availability can filter which action a card offers, and grounded uncertainty can affect the estimated loss from waiting; neither lets delivery grant authority or change candidate state.

Per-agent alerts spend attention repeatedly. A fixed digest can arrive too late. Use a coalesced queue with a deadline-bounded exception.

## Confirmed local path

`policy-engine/src/polisyos/scientist/governance/human_review/voi_escalation.py::build_human_escalation_voi_decision` returns `request_human_review` or `defer` from a mandatory-review flag, risk reduction, and `review_cost`. A source search found its definition, export, and tests, but no production caller or delivery-time input.

`CaseWorkspacePage.tsx::HumanDecisionWorkspace` fetches a gate for `HumanDecisionGate.tsx::HumanDecisionGate`, which presents status, evidence actions, mandate, and decision controls. Its draft key binds `decision_due_at` and `decidable_until`; no delivery schedule follows. Separately, `RunsLiveProvider.tsx::RunsLiveProvider.onMessage` promptly announces run-status and governance-waiting events while invalidating queries. `LiveAnnouncerProvider::announce` replaces polite or assertive live-region text after 10 ms. `RunsListPage` gives active-run status a persistent polite region. This is event awareness, not an agent queue; tests assert DOM text, not assistive-technology speech.

`interactions/interruption-00.md` preserves focus and selection on live recovery; `interruption-05.md` binds speech to accepted readback. `horizons/studio-01.md` covers multi-day checkpoints. `quarter-00.md` studies reviewer capacity; `quarter-02.md` projects named-decision readiness. This case is prompt timing before a review boundary.

## Evidence and competing mechanisms

Horvitz, Jacobs, and Hovel weigh interruption cost against time-dependent loss from delayed review. Their email criticality and attention inferences are scheduling inputs, not PolicyOS authority. [Attention-Sensitive Alerting, UAI 1999](https://interruptions.net/literature/Horvitz-UAI99-attention-sensitive-alerting.pdf#page=3)

Adamczyk and Bailey tested 16 students doing editing, searching, and media tasks. Modeled best moments reduced annoyance and frustration, while approximate resumption-lag differences were not significant. A boundary does not guarantee easier recovery. [If Not Now, When?, CHI 2004](https://interruptions.net/literature/Adamczyk-CHI04-p271-adamczyk.pdf#page=2)

In Iqbal and Bailey’s short 2005 study, best workload-aligned moments averaged 2.06 seconds to resume versus 6.69 at worst moments and 5.66 at random moments. [Investigating the Effectiveness of Mental Workload, CHI EA 2005](https://interruptions.net/literature/Iqbal-CHI05-p1489-iqbal.pdf#page=1)

OASIS accepted a breakpoint policy and maximum wait for each notification, then released it at a matching boundary or expiry. On novel task sequences, models detected boundaries 55.5% on average and poorly differentiated their type. In programming and diagram editing, scheduled notifications lowered frustration and improved reaction time with under 90 seconds average deferral. Resumption time did not reliably improve. This supports bounded waiting, with limits from lab tasks outside policy work. [Effects of Intelligent Notification Management, CHI 2008](https://interruptions.net/literature/Iqbal-CHI08.pdf#page=1)

## Proposal and replay

Inputs are candidate identity and agent provenance, exact run/case and artifact refs, epistemic state, bound decision deadline, declared attention window and next boundary, plus a sourced review-duration estimate. Keep detected time distinct from source and decision times. If deadline or duration is unknown or stale, show `timing unknown` and keep it queued. Manual opening stays available.

Show `queued`, `ready at boundary`, `interrupt now`, and `window missed`. Put candidate and deadline first, then evidence state and origin, with **Review now**, **Keep until next boundary**, and **Open evidence** actions. Coalesce updates for one candidate and basis while retaining agent provenance. Announce ordinary changes politely; use one assertive summary per window only when a known deadline makes the next boundary unsafe. Keep it visible without stealing focus. Use no motion. WAI-ARIA distinguishes polite status from assertive alerts, but neither role proves a person heard the message. [WAI-ARIA 1.2 live regions](https://www.w3.org/TR/wai-aria-1.2/#aria-live)

In a synthetic replay, it is 09:27 in a declared 09:00–09:45 window and the next boundary is 09:30. Candidate A needs eight minutes and is due at 10:30, so it can wait. Candidate B needs twelve minutes and is due at 09:40. Waiting completes review at 09:42; interrupting now could complete it at 09:39 if the reviewer acts immediately. The suspended task has a separate 09:48 deadline, leaving five minutes of slack for its estimated four-minute resumption. Alert once for B and leave A queued. A notice does not guarantee review or preserve the option; keep B pending until a human decision is recorded, and show any missed deadline. If B’s due time is stale, show timing unknown and do not issue the urgent alert. As a negative control, swap only the agents’ confidence labels with deadline, review time, and window fixed. Delivery and candidate authority states must remain unchanged. This replay is proposed, not run. Falsify the recommendation if boundary-only delivery preserves decisions without crossing deadlines, or if the notice gains no time after resumption cost.

**Pattern pass.** P02/P03 cover the missing candidate-to-surface bridge; P04/P08/P09 cover delivery state and distinct time roles; P05/P15 keep delivery from promoting candidate output; P10/P26 require an informed human choice; P13 limits alert volume. The candidate-scheduling capability is `producer_missing`, `artifact_missing`, `bridge_missing`, `consumer_missing`, `surface_missing`, and `semantic_test_missing`. No product change, live service use, or human experiment was performed.
