# Who spends the next review minute when errors share a cause?

## Decision and inspected path

A review lead must decide whether a scarce minute buys another item check or a check of a shared source or derived checker. I recommend a lineage-led discriminator first, followed by item checks across residual strata. The discriminator can direct investigation. Only exact, individually bound evidence and a reviewer decision can settle an item.

The existing consumer path is `ReviewEffectivenessService.for_run` in `policy-engine/src/polisyos/runtime/http/services/review_effectiveness.py`. It scans retained audit bytes, resolves decision records, and exact-joins authorization, creation pointer, tenant, run, and record. It calls `build_human_review_calibration_report` in `policy-engine/src/polisyos/runtime/quality/human_review.py` and returns the result through `get_run_human_decision_review_effectiveness` in `policy-engine/src/polisyos/runtime/http/routes/human_decisions.py`. The DTO scopes coverage to retained trail bytes, labels review time `not_established`, and fixes posture to advisory with `blocking_permitted=False`. Tests cover fake authorization, missing records, and malformed audit bytes. The inspected path has no source/checker lineage or review-minute allocator. Its scoped gaps for this capability are `producer_missing`, `artifact_missing`, and `semantic_test_missing`. I did not establish a repo-wide absence.

## Exact six-minute replay

Consider twelve candidate rows. A1–A6 share one derived eligibility checker and source extract. B1–B5 have individually verified source chains, independent from A and from one another. B3 has an independent date shift. C has conflicting lineage. An unsigned package manifest names A’s checker, while a signed source receipt names another. Keep C’s membership `not_established`. Each item check costs one minute. The discriminator costs two minutes, one to resolve the source and one to replay the checker. This is a finite fixture, not an estimate of real workloads.

| Six-minute allocation | A mismatch observed | B3 observed | Scope result |
| --- | --- | --- | --- |
| FIFO per-item review of A1–A6 | Yes, six row failures | No | Six item checks, no root attribution, B3 untouched |
| Lineage discriminator, C investigation, stratified review | Yes, shared cause by replay | `3/5 = 60%` | A1–A6 limited pending individual replay, C contested, three B rows checked |
| Blind uniform sample of six from twelve | `923/924 = 99.89%` | `462/924 = 50%` | A mismatch has no established cohort scope, C may remain unresolved |

Lineage allocation spends two minutes on A, one attempting to reconcile C, and three uniformly sampling B1–B5. There are `C(12,6)=924` blind samples. Only one misses all six A rows, so at least one A mismatch appears in 923 samples. That does not prove the A rows share a cause. Exactly 462 include B3. One of those is the all-non-A sample, leaving `461/924 = 49.89%` that sample both B3 and at least one A row. This is joint symptom detection, not a probability of correct cause attribution. FIFO is unfavorable because this queue begins with A. Another order or a known item-risk signal changes that result. These figures compare only the stated designs. A sampled item never clears its neighbors.

## Recommendation and authority boundary

Resolve the content-bound source, transform, checker version, and verifier identity before assigning lineage. Split conflicting records into an unknown or contested stratum and keep both provenance claims. A shared checker mismatch can place proven dependents into `review_required` or `limited`. It cannot clear any member. Sampled B rows may be individually reviewed. Unsampled B rows stay unresolved. Correcting A requires per-item replay before any A authority returns.

B5 is a negative control. Injecting the A fault must leave B5 and its downstream claim unchanged. Removing the A fault must preserve B3’s date error. A synthetic replay should compare the three allocations at the same six-minute cap and trace each changed item status through the existing response. Falsify the recommendation if the lineage probe fails to improve shared-cause attribution while retaining B3 detection, or if an A-only change affects verified independent B rows. No experiment or service interaction was run.

## Evidence and pattern pass

NIST’s 1985 offshore proceedings describe common-cause analysis as a method for finding event correlation. The example is a shared cause defeating apparent redundancy. This is reliability framing, not review-cost evidence. Mosleh et al.’s 1991 abstract describes a common-cause method and a battery example. Its full text was inaccessible, so I rely only on that abstract. PCAOB AS 2315 §§.01–.07 and .29–.33 says sampling design affects inclusion risk and that the nature and cause of misstatements still require judgment. It governs financial audits. W3C PROV-O §3.1 models entities, activities, agents, and derivation chains. It does not prove provenance completeness or truth. [NIST SP 695, pp. 47–48](https://nvlpubs.nist.gov/nistpubs/Legacy/SP/nbsspecialpublication695.pdf#page=66), [Mosleh et al. (1991)](https://doi.org/10.1016/0951-8320(91)90104-F), [PCAOB AS 2315](https://pcaobus.org/oversight/standards/auditing-standards/details/AS2315), [W3C PROV-O](https://www.w3.org/TR/prov-o/#description-starting-point-terms).

Pinned in-toto v3.0.0 `verify_link_signature_thresholds` counts distinct authorized functionaries after signature checks. The matching `test_verify_subkey_thresholds` makes two subkeys under one master fail a threshold of two. This is a useful signer-independence guard. Separate keys still do not establish separate source data or methods. [Function](https://github.com/in-toto/in-toto/blob/v3.0.0/in_toto/verifylib.py#L372-L516), [matching test](https://github.com/in-toto/in-toto/blob/v3.0.0/tests/test_verifylib.py#L1329-L1350).

P14 covers effective independence, P26 mandate-bounded human decisions, P32 resolve-bind-verify, P37 predicate provenance, and P10 semantic adequacy. The target is a content-bound common-cause discriminator with residual item sampling and per-item authority. Acceptance requires isolating the shared fault, preserving B5, retaining B3’s fault after A is repaired, and leaving unsampled or contested records unresolved.
