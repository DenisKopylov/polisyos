# Counterexample 02 — Equal pooled trial laws, opposite effects for a named version

**Decision.** May a pooled randomized-arm estimate support a design that fixes one hidden delivery version? Keep the trial result attached to its declared composite assignment. A version-specific policy needs a randomized arm for that version or a protocol-bound identified contrast. An epoch-bound receipt identifies delivery, not a causal effect.

This extends [the offer and receipt analysis](../interactions/versions-00.md), [arm identity](../interactions/versions-01.md), and [Part D receipt](../interactions/versions-04.md). [The surrogate note](surrogates-00.md) separates experimental dataset roles. Here one randomized label hides multiple treatment versions. Hernán and VanderWeele show that a compound-treatment effect depends on its version mix, while randomization can still identify the intention-to-treat effect of the broad label. [Compound Treatments and Transportability of Causal Inference](https://pmc.ncbi.nlm.nih.gov/articles/PMC3805254/)

**Observed path.** In `policy-engine/src/polisyos/runtime/quality/study_protocol.py`, `StudyRegistration` binds one `policy_ref` and a roster with only treatment and comparison arms. `StudyExposureUnit` records received, not received, or unknown plus a time. `StudyExposure` binds that chronology to the registered policy. `_window` reduces outcomes by assignment and records receipt bounds. It withholds a difference when confirmed treatment receipt is zero. It does not estimate an effect of receipt.

`confirmatory_feedback._candidate` checks the registration and institutional event against the same policy reference and window. Its `intervention_version` predicate is recomputed when registration precedes first exposure. Its `execution` predicate is independently reconciled when an event matches the strategy and receipt count. This proves a dated receipt for one registered policy. It does not encode per-unit versions inside a broad arm. `world_learning._effect` consumes the signed feedback but keeps operative confirmation withheld. The feedback artifact excludes effect validation and publication.

`MultiTreatmentData` accepts integer labels. `MultiArmAIPWEstimator` returns arm means and pairwise contrasts without binding labels to intervention bytes or assignment records. `CausalEstimate` stores intervention and comparison names. `DatasetEntry` records available intervention sets without treatment-version identity. The version-specific extension is `artifact_missing` for typed version arms and per-unit receipts, then `bridge_missing` to a version-bound causal claim. Existing integration cases check unknown and zero receipt. A same-law hidden-version probe remains `semantic_test_missing`.

**Exact finite pair.** Let U have four equally weighted states. Randomize R independently of U. Among R=1, randomize hidden V with equal weights. Both worlds share the same Y(0).

| U | Y(0) | World A Y(v1) | World A Y(v2) | World B Y(v1) | World B Y(v2) |
|---|---:|---:|---:|---:|---:|
| 1 | 1 | 1 | 0 | 0 | 1 |
| 2 | 1 | 1 | 0 | 0 | 1 |
| 3 | 0 | 1 | 0 | 0 | 1 |
| 4 | 0 | 0 | 1 | 1 | 0 |

In both worlds, P(Y=1 | R=0)=0.5 and P(Y=1 | R=1)=0.5. The full released binary outcome law and the version weights, 1/2 each, are identical. The composite-assignment ITT is zero in both. A v1 target has effect +0.25 in World A and −0.25 in World B. No transport or confounding difference is needed. The missing fact is the link between version identity and outcome.

**Design choice.** Pooling is valid when the decision itself targets the declared version mixture, or independent evidence establishes treatment-variation irrelevance for this population and measure. For a decision that selects v1, prefer control, v1, and v2 randomized arms in the same eligible population under one protocol. Those arms identify assignment effects for each version. They do not identify receipt effects under nonadherence.

A pre-specified conditional contrast also distinguishes the worlds when version, baseline covariates, positivity, outcome window, and an exchangeability basis are bound to the protocol. It identifies average effects only in supported strata. It does not recover individual potential-outcome pairs or effects at another epoch. VanderWeele explains why consistency and treatment-variation irrelevance are assumptions and distinguishes intervention from choice. [Concerning the consistency assumption in causal inference](https://pubmed.ncbi.nlm.nih.gov/19829187/)

**P37 and discriminator.** Rates recomputed from bound version-arm and outcome rows are `recomputed`. A version-to-delivery link checked against an independent receipt is `independently_reconciled`. A single institutional label is `institutionally_supplied`, the consumer’s requested v1 is `consumer_asserted`, and a pooled release leaves the version link `not_established`. P37 requires the last three to fail closed or degrade. P32 requires resolved, content-bound evidence. P38 names the proxy failure: integer label R=1 matches in both worlds while delivery of v1 differs.

Keep the pooled ITT as its own row. Show the requested version, epoch, version-arm evidence, receipt coverage, and limitation reason. In the finite replay, the pooled-only release must leave v1 limited and preserve ITT zero. Adding valid randomized version arms must reveal opposite v1 signs while control risk stays 0.5. If 40% of recipients at epoch E have reconciled v1 receipts and 60% are unknown, keep the version claim limited. Conflicting receipts make it contested. Falsify the preference for new randomized version arms if an independently reviewed, pre-specified conditional contrast separates these worlds on supported strata and a removal probe makes its version claim disappear while leaving pooled ITT unchanged. Falsify the missing-link finding if an existing consumer already resolves version-bound arms end to end.

ICH E9(R1) aligns estimand, design, conduct, and analysis, and defines ITT around analysis as randomized. It does not make a composite-label result version-specific. [Final guideline](https://ich.org/wp-content/uploads/2026/10/E9-R1_Step4_Guideline_2019_1203.pdf) SPIRIT 2013 calls for intervention detail sufficient to replicate each group and dated protocol amendments. It supports arm and epoch binding as reporting practice, not as an identification proof. [Statement, items 11 and 16](https://pmc.ncbi.nlm.nih.gov/articles/PMC5114123/)

The arithmetic is a synthetic witness. No real trial or product tests were run.
