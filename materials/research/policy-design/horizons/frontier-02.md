# Repeated benchmark scores are an information channel

**Decision.** Keep adaptive score feedback on `selection`. Release a `hidden_holdout` or `rotating_challenge` score once after candidate commitment, then retire that epoch before score-driven search resumes. If iterative feedback is necessary, use a bounded-release protocol and account each disclosure. The score supports only candidate performance under its benchmark rule. It cannot establish a policy claim or its authority.

## Confirmed path and missing link

`BenchmarkSplitManifest` rejects duplicate and cross-split IDs and, when a family map is supplied, labels that cross splits. Its docstring says family-label provenance and custody need separate evidence. `precedent-04.md` already covers that split-integrity issue. This note isolates the information in the score emitted after a valid split.

The evaluation-to-search bridge is real. `SearchLoopRunner._evaluate_candidate` persists `BenchmarkEvaluation` and returns its metric with promotion feedback. `BayesianCandidateGenerator._history_score` consumes that metric while making later proposals. `BenchmarkExecutionAccounting` binds code/model revision, split, repeat and per-attempt usage/cost; `BenchmarkRegistry.record_evaluation` and `resolve_family_bundle` retain and resolve evaluation refs. A registry row may carry `visibility`, but the path has no per-disclosure record binding exact visible score, recipient, time, candidate and rule epoch, or guard excluding a spent hidden score from proposal history. `FileBudgetLedger.reserve_invocation` counts durable physical calls and reuses an identical operation idempotently. It does not account for score information. The score-exposure artifact is `artifact_missing`, its disclosure check `verification_missing`, and this probe `semantic_test_missing`. No public score UI is proposed, so `surface_out_of_scope`.

## Competition protocols

The M4 paper says training data was available at launch, while the test set stayed secret until contest end and was then released for organizer evaluation. It is a terminal-evaluation example. The paper does not establish that every M4 development channel was one-shot. [Makridakis, Spiliotis and Assimakopoulos, *The M4 Competition: 100,000 time series and 61 forecasting methods*, §3.1](https://doi.org/10.1016/j.ijforecast.2019.04.014)

M5 used live validation scores with a daily cap, then a final phase with no feedback, one selected forecast set and end-only ranks. This separates method development from final evaluation. [Makridakis, Spiliotis and Assimakopoulos, *The M5 competition: Background, organization, and implementation*, §§3–4](https://doi.org/10.1016/j.ijforecast.2021.07.007) Zalo AI Challenge 2026 rules similarly allow real-time public scores with five daily submissions, then require a frozen solution before private-test scoring. These rules apply to that challenge. [Zalo AI Challenge 2026 Regulations, §§5–6](https://dl-challenge.zalo.ai/zalo-ai-challenge-regulations-en.pdf)

Blum and Hardt’s Ladder releases a score only for a significant improvement, addressing adaptive holdout overfit. Dwork and colleagues give reusable-holdout methods under privacy or description-length assumptions. These are controlled-channel precedents. I read their introductions and mechanism descriptions. Their guarantees assume bounded statistical loss and specified data-access conditions, so they do not validate a policy metric or grant authority to a competition result. [Blum and Hardt, *The Ladder*](https://proceedings.mlr.press/v37/blum15.html) · [Dwork et al., *Generalization in Adaptive Data Analysis and Holdout Reuse*](https://proceedings.neurips.cc/paper_files/paper/2015/file/bad5f33780c42f2588878a9d07405083-Paper.pdf)

## Exact synthetic replay

Development cases are disjoint from three hidden cases with distinct family IDs. Their secret labels are `011`. Exact accuracy over the hidden cases yields this transcript.

| Submitted bits | Correct count | Score |
| --- | ---: | ---: |
| `000` | 1 | 1/3 |
| `100` | 0 | 0 |
| `010` | 2 | 2/3 |
| `001` | 2 | 2/3 |

Against `000`, flipping the first bit lowers score and reveals hidden bit 0. Flipping the other bits raises it, revealing 1 and 1. Four scores reconstruct `011` despite disjoint development and hidden families. One score leaves three possible label vectors. Each score-driven proposal expands the frontier’s information.

Set the proposed exposure budget to four. Refuse a fifth distinct score request. An identical event ID and request digest reads its prior receipt without a second unit. Missing `h3` or stale rule `r1` after an epoch change to `r2` yields `unavailable` or `not_established` for the current frontier. Keep the old score under r1 and never turn a partial denominator into zero. The invariant control changes only hidden labels while holding development data fixed, so its development score must remain unchanged. The one-shot control commits `000` before scoring. Its later score can be archived but cannot create a proposal or change the committed digest. If it does, the score was not terminal.

## Recommendation and boundary

Extend the evaluation path with a score-disclosure record binding recipient, candidate digest, suite/split/rule epoch, metric precision, visibility, sequence and commit state. Check it before `BayesianCandidateGenerator._history_score` admits a value. Reserve hidden challenge feedback for one post-commit read, or qualify a Ladder-style release when iteration is essential. Keep call-cost separate from disclosure units. The organizer owns official score and rules. PolicyOS can replay whether scoring preceded commitment; leaderboard rank alone cannot support an admissible recommendation.

**Pattern pass.** P04/P05 bound status and authority. P07/P08 bind rule and feedback time. P10/P37/P38 require the actual disclosure predicate and a test where it diverges from case disjointness. P14 preserves independence claims. P15 keeps search-generated candidates from becoming authority. This was a hand-checked synthetic transcript and source inspection only. No product tests or competition-platform run was performed.
