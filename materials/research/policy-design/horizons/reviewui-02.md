# Review UI 02 — Separate cue changes from rule changes in HumanDecisionGate

## Decision

Should the gate add a cue when a reviewer returns to an open decision? A generic cue on every return may attract attention but create false staleness. Exact revalidation protects binding but can leave a new basis hard to notice. Recommend testing a persistent text cue only when a newly resolved signed basis changes. An icon or accent cannot establish a rule change. Preserve a proceed path for a fresh unchanged basis. The `available` status reports submission availability under the signed request. Decision merit and publication status remain separate.

## Confirmed path

`routes/human_decisions.py::get_run_human_decision_gate` resolves the requested source and selector through `HumanDecisionService.resolve_gate_response`. Its non-authoritative continuation binds source and basis refs, request digest, principal, reviewer separation, presentation, exposure session, and action kind. Offered actions come from the signed request when the gate is available.

`HumanDecisionGate.tsx::humanDecisionFormScopeKey` binds tenant, run, source, request, continuation, mandate, role, and deadline identity. A changed basis or request clears local drafts. A visual cue has no field in the response or key. `CaseWorkspacePage.tsx::HumanDecisionWorkspace` revalidates the exact continuation, checks the same run and selector, and builds from the fresh packet. `HumanDecisionService.create_record` resolves again and requires an available gate and offered action. `HumanDecisionGate.test.tsx` covers retaining drafts for an identical read and clearing for a sibling basis. `test_human_decision_service.py::test_production_gate_stale_basis_requires_revalidation` covers an expired basis and confirms no record. This proves binding, not comprehension.

Revalidation replays its pinned selector. I found no event on this route that discovers a later basis head by itself. A rule-change trial must supply a newly resolved basis ref and selector. A badge alone cannot make an old selector stale.

## Evidence and limits

Mayr and Kliegl’s two-cues-per-task experiment separated cue-only switches from rule switches. Experiment 1 reports a 250 ms cue-switch component and a further 153 ms task-switch component on response-change trials. [Mayr and Kliegl, 2003](https://bpb-us-e1.wpmucdn.com/blogs.uoregon.edu/dist/b/15699/files/2019/11/MayrKliegl2003.pdf)

The interpretation is contested. Logan and Bundesen’s five experiments also used two cues per task. Task repetitions were slower than cue repetitions and close to task alternations, which they interpreted as evidence that explicit task cueing need not require an endogenous task-set switch. [Logan and Bundesen, 2003](https://pubmed.ncbi.nlm.nih.gov/12848327/) Monsell and Mizon replicated that result once, then found preparation-sensitive switch costs in other experiments. Their task-switch probability changed whether participants prepared for a switch. [Monsell and Mizon, 2006](https://pubmed.ncbi.nlm.nih.gov/16822121/)

Meiran controlled cue-to-target preparation time for distance from the prior response and found lower shift cost with longer preparation. [Meiran, 1996](https://tzin.bgu.ac.il/~nmeiran/index_files/Meiran%201996.pdf) Mayr and Kliegl’s earlier experiments used primary-task difficulty as a control and found retrieval-demand effects changed with preparation and explicit rule cues. [Mayr and Kliegl, 2000](https://cpb-us-e1.wpmucdn.com/blogs.uoregon.edu/dist/b/15699/files/2019/11/MayrKliegl2000JEPLMC.pdf)

Direct reading covered the Mayr and Kliegl (2003, 2000) and Meiran (1996) original PDFs, plus PubMed abstracts for Logan and Bundesen and Monsell and Mizon. These are controlled lab tasks with simple mappings. They do not estimate policy-review, accessibility, or high-stakes error rates.

## Distinguishing replay

Use a research-only, counterbalanced 2 × 2 comparison under a fixed workload of synthetic case reviews with one interruption. Cross cue unchanged or changed with signed rule basis unchanged or changed. Keep rule text byte-identical within cue-only pairs. Change the signed rule text in rule-switch cells. Match evidence, layout, time budget, offered actions, and gate status. Balance cue identities, switch frequency, and preparation time.

One sealed toy case has C1 requiring 100 current seats and an artifact reporting 120. A fresh available gate offers `approve`, `request_evidence`, and `reject`. Same rule and cue is the proceed control. Same rule with a new neutral cue must retain the correct proceed choice and one matching receipt. For the rule-only switch, keep cue and artifact fixed while C2’s signed text raises the floor to 125. The benchmark oracle marks approval incorrect. Change both cue and rule in the fourth cell. These values belong only to the synthetic study. Gate availability means submission is possible.

For the stale-candidate sequence, the reviewer opens evidence and enters an unsubmitted rationale under C1. The interruption crosses C1’s signed `valid_until` time, or a verified withdrawal makes it stale. The source owner supplies C2 with changed rule text, a new basis ref, and fresh validity while keeping the cue fixed. Revalidate C1 before retry and require revalidation required with zero old-basis POSTs. A new C2 alone does not make C1 stale. Show C1 as historical, clear its draft, then let the reviewer open C2’s exact continuation. If C2 currentness cannot be verified, withhold a decision action. The cue-only control must still proceed.

Measure correct first action, wrong-action attempts and commits separately, valid-proceed rate, time to identify the changed rule, evidence opens, stale-selector refusals, and no-response. Capture focus, keyboard activation, accessible text, request selector, server response, and receipt. Use text plus shape for the cue, keep focus stable, and avoid motion. A screenshot alone cannot show which basis reached the submit boundary. No human study or product test was run.

## Pattern pass

P04, P05, P08, P09, P10, P13, P26, P37, and P38 apply. Target pattern is a content-bound cue followed by exact revalidation. Existing gate binding and server recheck are present. A producer-to-gate transition for a newly current basis is `bridge_missing` in this route. A separate cue artifact is `absent/unallocated`. Human discernment of cue versus rule switches is `semantic_test_missing`. Falsify the cue recommendation if the replay shows no rule-only error reduction or cue-only changes reduce valid proceeds.
