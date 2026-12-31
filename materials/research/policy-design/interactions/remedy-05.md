# Remedy 05 — Keep the phase-out remedy open until execution

## Decision

The decision is whether to preserve residual electricity allocations for transfer or compensate unusable residuals and reliance investments during Germany’s peaceful phase-out. This concerns remedy design, not plant operations.

## Confirmed record

The Federal Constitutional Court largely upheld Germany’s phase-out in 2016. It identified an Article 14 gap where fixed shutdown dates prevented substantial use within affected corporate groups of 2002 allocations without adequate compensation. It separately required a remedy for 2010-extension investments made in justified reliance and later devalued. The legislature could extend individual periods, enable transfers at economically tolerable terms, or pay an adequate amount. Its deadline was 30 June 2018. ([BVerfG, 6 December 2016](https://www.bundesverfassungsgericht.de/SharedDocs/Entscheidungen/DE/2016/12/rs20161206_1bvr282111.html))

Enacted in July 2018, the 16th amendment conditioned commencement on European Union state-aid action. The Court held in 2020 that it never took effect, the repair duty remained, and its design still would have been inadequate even if effective. Enactment alone did not resolve the original obligation. ([BVerfG, 29 September 2020](https://www.bundesverfassungsgericht.de/SharedDocs/Entscheidungen/DE/2020/09/rs20200929_1bvr155019.html))

The 18th amendment and a public-law contract signed on 25 March 2021 replaced it. Bundestag records the contract as effective with the law. It preserves specified transfers and pays for unusable residuals and defined frustrated investments. Current §7e fixes payment categories and amounts. The federal ministry says the law took effect on 31 October 2021. ([Bundestag, signed contract, Drucksache 19/29015](https://dserver.bundestag.de/btd/19/290/1929015.pdf), [Atomic Energy Act §7e](https://www.gesetze-im-internet.de/atg/__7e.html), [Federal ministry account of the amendments](https://www.bundesumweltministerium.de/themen/nukleare-sicherheit/ueberblick-nukleare-sicherheit/gesetze-zur-aenderung-des-atomgesetzes))

Execution is documented after the first judgment. Vattenfall reports compensation paid on 30 November 2021 and the last residual-quantity sales and transfers completed on 3 December. ICSID’s case record confirms formal discontinuance of Vattenfall’s international arbitration on 9 November. These events do not make the 2018 amendment operative retroactively. ([Vattenfall, settlement implemented](https://group.vattenfall.com/de/newsroom/news/2021/einigung-mit-der-bundesrepublik-deutschland-zum-kernkraftausstieg-umgesetzt), [ICSID case record ARB/12/12](https://icsid.worldbank.org/cases/case-database/case-detail?caseno=ARB%2F12%2F12&tab=PRD))

## Options and recommendation

Transfer preserves the assigned entitlement where an eligible recipient, lawful transfer, and usable period remain. It may realize value without public payment, yet depends on counterparties, disputed ownership, and remaining capacity. Compensation closes the gap where transfer cannot realize the residual and separately addresses reliance investments. It needs defensible valuation and a rule against paying twice for the same quantity.

Use the hybrid design shown in the 18th amendment. Keep transfer eligibility visible while actionable. Reconcile each transferred quantity against its original allocation. Pay only for the substantiated unusable remainder and separately identified reliance investments. The objective is an adequate remedy while fixed phase-out dates remain in place.

## Existing path and candidate seam

In `legal_action_applicability.py`, `LegalActionApplicabilityRequest` binds a policy action to legal `as_of` and separate `known_at` times. `read_legal_action_applicability` replays the pinned corpus and docket. Its publication verifier keeps even an admissible local result limited. In `policy_trajectory.py`, `_legal_status` consumes that assessment for an exact action, scope, and effective date before allowing a policy transition. `institutional_event_intake.py::InstitutionalEvidenceEvent` preserves issue, receipt, and effective times; its producer and reader reconcile source cuts and retain refused or incomplete records.

The inspected path carries legal rules into scoped candidate trajectories and admits later institutional events. It does not expose a remedy-specific link from the 2016 duty through the ineffective 16th amendment to the 18th amendment, transfer and payment performance, and eventual claim closure. This is an inspected seam, not a repo-wide absence claim. Remedy closure remains `bridge_missing`, `surface_missing`, and `semantic_test_missing` here.

A proposed review panel would show the court duty, attempted repairs, the amendment’s commencement condition, the signed settlement, and one row per transfer or payment. Each row carries issuer, source, quantity or amount, rule version, valid time, receipt time, and status. Show `pending`, `effective`, `partial`, or `contested` in text. For example, the law is effective and transfer records reconcile, but one payment receipt is unavailable. Keep that obligation partial. PolicyOS may report the evidence and its effect on its own claims. The court, legislature, parties, and payment institutions retain their authority.

## Discriminator and pattern pass

One semantic test should feed the consumer a 2018 amendment with commencement unmet, then a current 18th amendment with the signed contract and reconciled performance records. The first branch leaves the original duty open. The second closes only evidenced items. Keep the 2011 phase-out schedule unchanged as the control when only remedy evidence changes. Falsify this recommendation if the Court required transfers as the exclusive remedy, or an existing consumer already binds and exposes this whole duty-to-performance chain under mixed inputs.

Relevant patterns are P02 for the bridge, P04 for mixed status, P05 for scoped authority, P07 for rule-versioned replay, P08 for distinct legal and receipt times, P10 for semantic adequacy, and P32/P37 for resolved evidence and constructed gate predicates. The closest local precedent, [frontiers-07.md](frontiers-07.md), separates study evidence from an effective institutional expansion act. This case adds the failure and execution history of a specific constitutional remedy.
