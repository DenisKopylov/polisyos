# Keep Each Prespecified Null in the BH Denominator

Candidate research. The discriminator below is proposed and unrun.

## Decision and confirmed path

Decide how a batch Benjamini–Hochberg family behaves when one real preregistered null has no current p-value. Keep membership fixed by a versioned family manifest. Preserve `unavailable` or `stale` per member, keep that member in the denominator, and show the family as incomplete. R documents a conservative missing-as-one convention for adjustment, but that arithmetic must not erase the missing state or authorize a result.

`network/embedding_fidelity.py::compute_embedding_fidelity_certificate` normalizes every `ci_spec`, then `_residual_dependence_diagnostics` skips a spec when either source vector cannot be resolved. `_benjamini_hochberg` receives only the surviving mapping and sets its total to that mapping’s length. The certificate still records all `target_ci_specs`, while `adjusted_p_values` omits the skipped name and exposes no member status or explicit family count. `_aggregate_status` reports incomplete residual diagnostics only when no score survives, so a partial family can reach `green` if the remaining metrics pass. This is a source-confirmed observability and verification gap, not a reproduced policy failure.

Network analysis attaches the certificate to `NetworkResult`. `scientist/methods/discovery/latent_producers.py::_proxy_input_from_report` reads the representation status and residual scores. The scanned source does not consume `adjusted_p_values` downstream. The two `test_embedding_fidelity.py` cases use one CI spec each and assert status, not adjusted values or missing-member behavior. The current output therefore carries a BH map without a demonstrated decision consumer.

A nearby comparison already has stronger family completeness controls. `_align_pairs` in `runtime/quality/exploratory_monitoring.py` requires the registered hypothesis set, the full pair denominator per hypothesis, and unique pair identities across prior looks. `evaluate_exploratory_family` allocates Bonferroni across planned hypotheses and looks. The separate `ddm/calibration/multiple_testing.py::OnlineFDRController` spends mutable wealth in call order and has no runtime bridge from this path. The earlier [partition and online-testing note](partition-07.md) covers conflict-set mechanics.

## What the sources establish

The original BH procedure rejects through the largest rank `k` satisfying `p_(k) <= kq/m`. Its 1995 proof assumes independent test statistics. Benjamini and Yekutieli later give an adjustment for arbitrary dependence, with a more conservative cutoff. [Benjamini and Hochberg, §3.1](https://www.stat.cmu.edu/~ryantibs/journalclub/benjamini_1995.pdf) · [Benjamini and Yekutieli, Theorem 1.3](https://doi.org/10.1214/aos/1013699998)

For an incomplete family, pass `n` explicitly as the manifest’s comparison count, for example `p.adjust(available, method="BH", n=4)`. R’s docs treat each unobserved comparison as p=1 for BH. Its source uses `n / rank` for available p-values, giving an unavailable member no rejection in that calculation. This is a numeric convention, not proof of membership or freshness, so preserve those states in the family record. [R `p.adjust` reference](https://stat.ethz.ch/R-manual/R-devel/RHOME/library/stats/html/p.adjust.html) · [R `p.adjust` source](https://github.com/wch/r-source/blob/trunk/src/library/stats/R/p.adjust.R#L66-L71)

Pinned statsmodels v0.14.5 `fdrcorrection` accepts a one-dimensional p-value vector. Its matching test compares BH and BY adjustments with R-generated reference results. SciPy v1.16’s API also takes a p-value array and provides BH or BY, with the array axis defining each correction slice. These implementations verify arithmetic and ordering. They do not bind family membership, stale evidence, or an absent producer. [statsmodels function](https://github.com/statsmodels/statsmodels/blob/v0.14.5/statsmodels/stats/multitest.py#L255-L337) · [statsmodels reference test](https://github.com/statsmodels/statsmodels/blob/v0.14.5/statsmodels/stats/tests/test_multi.py#L188-L210) · [SciPy v1.16 documentation](https://docs.scipy.org/doc/scipy-1.16.0/reference/generated/scipy.stats.false_discovery_control.html)

Zrnic, Ramdas, and Jordan’s asynchronous online-testing paper treats temporal and data overlap through conflict sets. That setting needs event history and local-dependence assumptions. A batch BH adjustment cannot stand in for a repeated-look controller. [JMLR 2021](https://www.jmlr.org/papers/v22/19-910.html)

## Exact discriminator and controls

At `q = .05`, suppose the family manifest names `H_A`, `H_B`, `H_C`, and `H_D`. Current p-values are `.01`, `.03`, and `.049`; `H_D` has no usable result. If the family shrinks to three, the adjusted values are `.03`, `.045`, and `.049`, so all three reject. Keeping `H_D` in a four-member family as a conservative no-rejection value gives rank cutoffs `.0125`, `.025`, `.0375`, and `.05`. Only `H_A` rejects. An unregistered empty storage row has no hypothesis identity and leaves the three-member result unchanged.

The outcome-deletion check removes `H_C` only after seeing `.049`. With `H_D` still unavailable, the remaining three-member values `.01`, `.03`, and `1` now reject `H_B` because `.03 <= .0333`. The complete four-member family did not reject `H_B`. This is the exact flip to guard against. A stale `H_D` result of `.001` from a retired measurement revision must stay unavailable. Reusing it would make all four reject. A current valid `.9` completes the family while leaving only `H_A` rejected.

For prior online overlap, test `H_B` once on a measurement revision and again in the batch with overlapping observations. Preserve the online event, test identity, data revision, and logical time. Do not count a prior outcome as a fresh independent batch result or silently treat the repeated look as one ordinary BH family. Unknown overlap should keep the case limited until an online error-control path with replayable dependencies is available.

The negative control adds a storage-only row, reorders records, or replays a duplicate receipt. Family membership and results must stay fixed. The stale control supplies an old `H_D` p-value with a retired revision and must show `unavailable`, not carry forward the old p-value. These probes are proposed and unrun. BH’s assumptions also need checking because the local CI tests share observations and embedding-derived quantities. If independence or PRDS is unestablished, compare with BY or an already wired conservative finite-family rule.

## Pattern pass

P04 and P05 require a distinct incomplete candidate status that cannot imply permission. P07 and P08 bind the calculation rule, measurement revision, and test times. P10 and P37 require semantic verification of the member set and its missingness. P14 covers reuse of overlapping evidence. P35 requires the complete family denominator. The target repair is one typed family manifest with stable hypothesis IDs, per-member validity and freshness, raw p-value provenance, rule version, family size, and an explicit completeness state. Retain the adjusted map only as a candidate diagnostic. The current mechanism is `verification_missing` for family completeness and `semantic_test_missing` for the membership, deletion, stale, and overlap controls.
