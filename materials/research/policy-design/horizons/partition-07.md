# Wait for conflict clearance before recycling discoveries

*Candidate research. The fixture is analytic. No product tests or experiments were run.*

## Decision and confirmed path

Decide whether O2 needs adaptive online findings across asynchronous shard completions or whether its signed finite-family rule remains the runtime path. The closest prior note, [explore-06.md](explore-06.md), concerns analysts' outcome exposure and adaptive comparison history.

`ddm/calibration/multiple_testing.py:26` implements a two-sided exact paired-sign test. Its documented null requires independent pairs and fair discordant signs. `allocate_conservative_budget` at `:115` uses a Bonferroni union bound over sorted unique IDs. `OnlineFDRController.test` at `:95` spends from mutable wealth in call order. The ID is not bound to decision history. It stores no event times, lineage, conflict set, or replayable history. Only `test_stationary_replay.py` smoke-tests one rejection; its mirror contract test is static.

The actual O2 path calls `scientist/feedback/exploratory.py::evaluate_exploratory_family` from `runtime/quality/exploratory_monitoring.py::_paired_look`. It allocates across every preregistered hypothesis and scheduled look, then emits `q = min(1, m p)`. `_align_pairs` requires each full pair denominator and rejects a pair identity repeated across looks. `execute_exploratory_monitoring` reserves one look under a scope lock and persists a receipt; `read_exploratory_monitoring` replays the receipt prefix. A finite-family test enumerates null signs and checks the bound. The Control NL route reopens commissioned candidates in `candidate_unverified` and `candidate_only` state. DDM documents no admitted production source.

## Two methods and their limits

Zrnic, Ramdas and Jordan define a conflict set from prior tests that are unfinished or locally dependent. Test levels may reuse only nonconflicting outcomes. Conflict sets must be monotone, and each null p-value must be super-uniform conditional on the nonconflicting filtration. Their general guarantee is mFDR. Strict FDR for their asynchronous LORD and SAFFRON procedures requires null p-values independent of one another and non-null p-values, plus monotone updates. Thus “overlap unknown” cannot be silently treated as “no conflict.” [The paper, conflict-set framework and §§6.1–6.2](https://www.jmlr.org/papers/v22/19-910.html)

For a complete fixed family, BY controls FDR under arbitrary joint dependence by dividing BH step-up cutoffs by the harmonic factor `H_m`. BY waits for the complete family. The paper authors' `LORD_async_proc_batch.run_fdr` is explicitly plot-reproduction simulation code; it samples finish times and uses strict `<` at its rejection comparison. It does not replay conflicts or test the LOND* fixture below. Statsmodels 0.14.5 implements BY through `fdrcorrection(..., method='n')`; its matching tests map BY to `fdr_n` and compare against stored reference values. [Benjamini and Yekutieli, Theorem 1.3](https://www.math.tau.ac.il/~ybenja/MyPapers/benjamini_yekutieli_ANNSTAT2001.pdf#page=3) · [statsmodels implementation](https://github.com/statsmodels/statsmodels/blob/v0.14.5/statsmodels/stats/multitest.py#L255-L321) · [matching tests](https://github.com/statsmodels/statsmodels/blob/v0.14.5/statsmodels/stats/tests/test_multi.py#L26-L85) · [authors' simulation function and README](https://github.com/tijana-zrnic/async-online-FDR-code/blob/master/LORD_async_batch.py#L20-L59) · [simulation scope](https://github.com/tijana-zrnic/async-online-FDR-code/blob/master/README.md#L1-L12)

## Numeric discriminator

For paper Algorithm 2's LOND* (a LORD* special case), use `α = .05` and gamma weights `(1/2, 1/8, 5/64, 1/20, 1/20, 1/20, 1/20, 1/20, 3/64, 0, …)`. They are nonincreasing and sum to one. Three hypotheses start in order `H1,H2,H3`, with p-values `(1/1024, 1/256, 1/128)`. They are paired-sign exact values for 11, 9 and 8 discordant pairs, all signs in one direction. `H2` finishes at logical tick `E2=2`. `H1` and `H3` have no local dependence in this fixture.

| H1 completion | H3 start conflict | `α3` | H3 at `p3=1/128` |
| --- | --- | ---: | --- |
| `E1=2` | H1 has cleared | `2 × .05 × 5/64 = 1/128` | Reject at the exact `≤` tie |
| `E1=3` | H1 remains conflicting because `E1 ≥ 3` | `.05 × 5/64 = 1/256` | Do not reject |

H1 and H2 reject earlier; only H1's completion tick changes. At t=2, `E1=2` still satisfies `E1 ≥ 2`, so H1 is withheld from `α2` and clears before t=3. At `E1=3`, H1 still conflicts at H3's start. Algorithm 2 rejects the exact `P_t ≤ α_t` tie. The authors' separate LORD++ simulator uses `<` and does not test this LOND* result. For the same three p-values, fixed BY has `H3=11/6` and rank cutoffs about `.00909, .01818, .02727`; it rejects all three regardless of completion timing. The current Bonferroni path also calls all three candidates at `.05/3` when the plan has one look.

## Controls, authority and pattern pass

Unchanged control: permute transport and write order while plan, IDs, logical times and p-values stay fixed. Replay must return identical decisions. For unresolved overlap, keep H1 in H3's conflict set even after H1 completes, or fall back to the fixed family. Bonferroni and BY tolerate arbitrary dependence *between* valid test p-values. Neither repairs a paired-sign p-value whose pairs violate the independent-pair null.

The real-family control starts with BY p-values `(.001,.01,.02)`, `m=3`, for which all reject at `.05`. Add a real preregistered H4 with `p=.03`. For `m=4`, `H4=25/12` and rank cutoffs are `.006,.012,.018,.024`, so only the first two reject. A duplicate completion event or unregistered placeholder must not change the family denominator. This control catches silent family drift.

Pattern pass: P01/P02 apply because `OnlineFDRController` is `implemented_but_not_orchestrated`. Proposed async support has `producer_missing` for conflict sets, `artifact_missing` for event history, `consumer_missing`, and `semantic_test_missing`. P04/P05 hold candidate authority. P07/P08 bind rule version and time roles. P10/P12/P14 require valid nulls, producer-bound overlap and honest dependence accounting. Async LORD/SAFFRON may reduce time to an early candidate and recover power when conflicts are sparse. Unknown or long-lived conflicts remove that gain. No PolicyOS latency or power comparison has been run. Keep the existing finite family until a measured need justifies an event-history extension. Falsify this recommendation if an ordinary route must publish partial-family candidates before the next complete look and can bind every dependency and completion event to a replayable, correctly scoped test history. No candidate result here licenses promotion.
