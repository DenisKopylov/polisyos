# Revocable bridge-donor evidence changes the claim while the plan stays fixed

**Candidate research.** Should a planned non-simultaneous chain support a current claim that its next segment remains available, or should that claim depend on source-bound evidence of the bridge donor’s voluntary participation? Reuse the obligation and claim-reissue path. OPTN and transplant hospitals retain matching, consent, clinical, scheduling, and transplant authority. This note uses public evidence and opaque synthetic IDs.

## Evidence and decision

The current HRSA OPTN Policies PDF is dated December 10, 2026. Policy 13 itself is effective December 10, 2025. Its bridge-donor definition refers to a donor who chooses future match-run participation. Section 13.4.E says the donor may decline at any time and sets or revises the willingness period; the hospital documents verbal consent each time the donor is identified as a bridge donor in an accepted exchange. Sections 13.10.B–D set a 21-day window and chain-ending events, including reported decline. These are program and recordkeeping rules. They give PolicyOS no donor duty to enforce and do not show a particular donor’s current choice. [OPTN Policies, Policy 13 §13.4.E, p. 268](https://www.hrsa.gov/sites/default/files/hrsa/optn/optn_policies.pdf#page=268) · [Policy 13 §§13.10.B–D, pp. 281–282](https://www.hrsa.gov/sites/default/files/hrsa/optn/optn_policies.pdf#page=281)

Rees and colleagues report one NEAD chain with ten transplants over eight months. Five bridge donors continued it as long as five months after their paired recipients were transplanted. This demonstrates separated segments, not a general withdrawal rate. [A Nonsimultaneous, Extended, Altruistic-Donor Chain](https://www.nejm.org/doi/full/10.1056/NEJMoa0803645)

Roth, Sönmez, and Ünver provide a static exchange baseline. Dickerson, Procaccia, and Sandholm model failures using UNOS match runs and dynamic simulation. Bray and colleagues use Alliance for Paired Donation data across eight runs to compare fallbacks, reporting up to 40% more transplants under simulated uncertainty. These OR studies separate graph selection from failure-aware matching; none establishes current consent or authority for a policy claim. [Kidney Exchange](https://www.nber.org/papers/w10002) · [Failure-Aware Kidney Exchange](https://www.cs.cmu.edu/~sandholm/failure-aware%20kidney%20exchange.ec13.pdf#page=1) · [Planning for Uncertainty and Fallbacks](https://www.amjtransplant.org/article/S1600613522004063/pdf#page=1)

## Existing PolicyOS route

`policy-engine/src/polisyos/data_requirement/compiler.py:1042` `DataRequirementCompiler.compile_obligation_basis()` compiles policy grammar, governed rules, and the W6.C obligation graph. The graph carries scope, time window, remedy, and rule version. Its source basis is `not_established` and its blocking frontier stays empty. `policy-engine/src/polisyos/runtime/quality/workspace/foundry_consumption.py:1608-1627` persists the graph; `_obligation_graph_source_unestablished()` returns `True`, so `_unverified_obligation_candidate_entries()` emits warning candidates. It emits candidate obligations, not current bridge status.

`policy-engine/src/polisyos/runtime/quality/institutional_event_intake.py:230,337,916-927` is a reuse point for institution-signed events with exact scope, source cut, sequence, and separate issue, receipt, and effective times. Current fact types do not represent a bridge donor’s willingness period. `policy-engine/src/polisyos/runtime/quality/decision_basis_reissue.py:338,662` selects adopted acts by source, norm, and provision before mapping changed evidence to claims. That query cannot select a current KPD participation fact. On this inspected route, the KPD event producer is `producer_missing` and the event-to-claim bridge is `bridge_missing`.

## Same graph, different claims

Use one planned graph `G = NDD→A, dA→B, dB→C`, with no alternate edge. Hold G, the rule edition, and the institution-recorded transplant of A fixed. Policy 13.10.B gives the next matched donor recovery a 21-day window after the paired candidate’s transplant.

Both histories start with the same day-0 hospital record of dA’s voluntary willingness through day 21 and verbal consent for the accepted exchange. On a day-7 read, history one has no newer event, so a claim that the next segment may still be considered remains conditional on other exchange evidence. G does not establish that dA will donate.

History two contains dA’s decline effective on day 7. G stays unchanged, but a continuation claim for days 7–21 is blocked. A’s completed-transplant claim remains supported by its own record. Any alternative for B or C stays unresolved until the matching institution supplies another match result.

Missing sequence coverage or a stale cut leaves willingness limited. A day-7 decline received on day 22 corrects any still-published claim for days 7–21. The day-7 read preserves what was known then. By day 22 the policy window has expired, so the late record does not create current availability. An event about an unrelated donor in a disconnected chain is the neutral control and must leave this branch unchanged.

## Recommendation and discriminator

Static rematching is cheaper and sufficient for graph-reachability claims when an authoritative match graph contains current changes. It cannot distinguish these histories while G stays identical. Extend the existing evidence and claim path with a narrow, time-bounded participation record. Bind opaque donor, exchange, and segment references; rule edition; source institution; voluntary period; sequence; and issue, receipt, and effective times. Let verified evidence change only dependent claims. Keep incomplete reads limited and donor choice revocable in every projection. PolicyOS evaluates evidence for its own claims; institutions retain participant duties and matching authority.

Replay the same G under current willingness, explicit decline, incomplete coverage, and late decline. Compare status and affected claim IDs with static rematching. A’s completion claim and the unrelated-chain control must remain unchanged. Falsify the extension if an existing reader resolves current participation, distinguishes unknown from decline, and reissues only dependent claims after late evidence. The replay is proposed; no product tests, live service, or real-person experiment was run.

**Pattern pass.** P02 covers the evidence-to-claim bridge. P04/P05 preserve claim-scoped status and authority. P07/P08 bind the rule edition and separate valid, received, and known times. P10/P32/P37 require resolved evidence and fail-closed source predicates. The KPD-specific semantic replay remains `semantic_test_missing`.

**Practical consequence.** Keep the graph as a candidate and qualify continuation claims from current voluntary evidence. **Disconfirming observation.** An existing reader that passes the withdrawal, stale-record, late-arrival, and unrelated-chain controls removes the case for this extension.
