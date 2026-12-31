# Agenda 06 — Preserve the original motion through a counterproposal

## Decision

Keep a challenger’s `ProblemFrame` as a sibling candidate for analysis by default. Treat extension or replacement as a separate authority-bearing act bound to the exact source frame, proposed scope, issuer, and current effective window. Keep each motion independently answerable. If both are approved, let the competent institution’s procedure determine precedence. A shared problem ID, branch save, or analyst selection must not transfer the original mandate.

This case concerns sponsor authority and scope succession. Review of whether the original brief is factually false is outside scope.

## Confirmed PolicyOS path

The `ProblemFrame` model describes a stable problem through objectives, constraints, stakeholders, and related criteria. It contains no sponsor or mandate field. In `runtime/quality/problem_framing.py`, `ProblemFramingSubmission` may hold up to eight distinct `ProblemFramingDraft` candidates, each marked `candidate_unverified` and anchored to literal source text. `common_basis()` intersects their shared facets and returns `limited` when more than one candidate remains. `ProblemFramingRepository.resolve_for_n4` writes an actor, tenant, cell, job, and run bound selection with purpose `conditional_n4_planning_only`. This supports conditional analysis of candidate frames. It does not record separate sponsors’ approvals or decide which institution may replace the submitted scope.

There is an exact-scope authority path in `runtime/quality/policy_package.py`. `PolicyPackageMandate` records party grants and withdrawals against content-addressed package and policy refs, scope, and time bounds. `read_mandated_policy_package` reopens selected mandate artifacts and calculates active-party scope intersection. Reuse its receipt, expiry, and append-only currentness semantics where they fit. It requires an existing selected package and policy, so it cannot serve as a pre-mandate checker for a proposed `ProblemFrame`.

The branch path is narrower. `PolicyRevisionService` retains an exact-base local candidate and checks resolutions against two fields, title and maximum wait days. Its declared purpose is `local_candidate_design`. It does not hand an external sponsor’s authority to a competing frame. [studio-09](studio-09.md) already covers returned documents as review receipts. The present question is the formal status of a competing sponsored motion and its approval conditions.

For this prospective scope-change capability, the inspected chain has `bridge_missing` between a candidate frame and a verified sponsor act that could change the governing scope. The combined comparison also has `surface_missing` and `semantic_test_missing`. Those are narrow findings about the cross-owner handoff. They do not negate the existing package mandate consumer.

## Formal precedent

Swiss Constitution Article 139b keeps a popular initiative and direct counter-proposal on the same ballot as separately answerable questions. Voters may approve both. A third preference question determines which one enters into force only if both pass. [Federal Constitution of the Swiss Confederation, Art. 139b](https://www.parlament.ch/centers/documents/en/20220228_BV-en.pdf#page=54)

The 2010 expulsion initiative followed that pattern. The Federal Chancellery published separate yes/no questions for the initiative and parliamentary counter-proposal, plus a conditional third question. Official results show 52.91% yes for the initiative and 54.21% no for the counter-proposal, so no preference result was needed. Each outcome remains legible without erasing the other proposal’s record. [Federal Chancellery, vote of 28 November 2010](https://www.bk.admin.ch/de/volksabstimmung-vom-28-november-2010), [Federal Department of Justice and Police, official results](https://www.ejpd.admin.ch/de/eidgenoessische-volksinitiative-fuer-die-ausschaffung-krimineller-auslaender-ausschaffungsinitiative)

The indirect route has explicit conditions too. Under Articles 73a and 75a of the Federal Act on Political Rights, an initiative committee may withdraw conditionally in favour of a federal act. The withdrawal takes effect only after the referendum deadline passes unused, a referendum request fails, or voters approve the counter-proposal. If voters reject it, the initiative returns to a vote. The Federal Council’s Cost-Brake page gives an operational example of an indirect counter-proposal with a stated entry condition. [Federal Act on Political Rights, Arts. 73a and 75a](https://www.parlament.ch/centers/documents/en/20240301_BV-en.pdf#page=222), [Federal Council, Cost-Brake Initiative](https://www.admin.ch/en/cost-brake-initiative)

These are institutional procedures, not PolicyOS authority grants. PolicyOS can consume and verify the relevant signed act as evidence for its own scoped projection. It cannot run the institution’s vote or infer a mandate transfer from a challenger’s text.

## Interaction and distinguishing replay

Put the original motion and counterproposal in parallel columns. Each shows its exact frame and revision, sponsor, source act, scope and overlap, rule version, issuer and verifier, validity window, and latest disposition. Show two independent approval records. Offer a precedence decision only when both approvals are current and the external procedure calls for one. Use text states such as `analysis only`, `awaiting authority`, `accepted for named scope`, `stale`, and `contested`. A missing or stale act leaves the challenger visible as a candidate and preserves the original’s as-issued record and separate currentness. A valid partial act may affect only its named overlap. Preserve both records and the decision event in the audit trail.

For a synthetic transport case, the original proposes evening service on four routes and the challenger proposes a two-route accessible pilot. If the challenger’s mandate receipt is stale or covers only two routes, show the proposal and partial overlap. Do not inherit the other routes’ scope or promote the candidate. If a current signed act authorizes exactly those two routes, issue a linked successor only for that scope. Keep unaffected claims and the earlier frame readable.

Replay both approvals, one approval plus one rejection, a missing act, a stale act, a conflicting act, and a partial-scope act through the actual consumers. Removing or expiring the challenger’s mandate must leave its proposal candidate-only. The 2010 one-yes/one-no result is a control: retain both recorded outcomes and do not manufacture a preference event. Use keyboard-operable actions and state announcements. Motion should add no meaning. Stop at an analysis-only comparison if ordinary signed records and current consumers already preserve the same distinctions. Extend the bridge only if a replay shows a mistaken promotion, lost condition, or material handoff cost that the exact receipt and dual-choice record can prevent.

Pattern pass: P02 for the missing bridge, P03 for the absent combined surface, P04 for mixed approval and currentness states, P05 and P22 for authority and mandate scope, P07 and P08 for replay and distinct time roles, P10 for semantic adequacy, P13 for a costed stop, and P26 for accountable approval.
