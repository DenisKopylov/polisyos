# Test common-mode error with an independent measurement

## Decision

Should replica and critic agreement count as independent support when they share an upstream premise? Keep it for candidate search, but count it as one unresolved basis until lineage and a distinguishing measurement show what drives agreement. The decision is whether a policy claim remains supported or becomes limited.

## Existing work and local path

Prior notes cover shared wrong inputs, task attribution, capability choice, judge dependence, and measurement selection. This case isolates common error from shared data, repeated reasoning, or one adjudicator.

`scientist/agent/workers.py::build_self_moa_worker_envelopes` deep-copies one base envelope and changes task IDs and metadata. Its docstring calls these same-model Self-MoA replicas. The supervisor test shows a 2-to-1 vote with distinct synthetic citation IDs. The IDs do not establish independent evidence, and the test has no known answer. `scientist/agent/critic.py::LLMCriticAgent.critique` sends a candidate bundle and frame to an LLM, checks refs and structure, and returns a critique. It does not independently measure source facts.

Scope the Foundry observation to `foundry/validation/method_quality.py::_method_independence_report`, called by `build_foundry_method_report`. It groups methods with exactly equal extracted simulation-assumption refs. Its test confirms a shared ref yields effective count one. Missing refs increment the independent count in this helper, so it is a narrow lineage diagnostic. E02’s separate UQS replay already treats a shared prior, incomplete cohort, and missing dependency evidence as unestablished, with tamper controls. The finding here concerns general independence claims from replicas or methods without resolved lineage and a known-reference check.

## Research evidence

Knight and Leveson built 27 program versions at two universities and ran one million tests. Coincident failures exceeded their independent-failure model. A shared specification and gold reference could also hide faults common to every version and the reference. This is a design warning, not a policy failure rate. [Knight and Leveson, *An Experimental Evaluation of the Assumption of Independence in Multiversion Programming*](https://doi.org/10.1109/TSE.1986.6312924)

Repeated paths can help in some regimes. Wang et al. found sampled reasoning paths improved accuracy on checkable arithmetic and commonsense tasks. Ding’s 2026 preprint reports agreement as a positive but weak correctness signal across 53 runners and 265,000 GPQA and AIME samples. On GPQA, 48% of gpt-4.1 results with at least 80% agreement were wrong. Its cross-family check is exploratory and small. Benchmark gains do not make agreement a stand-alone confidence score. [Wang et al., *Self-Consistency Improves Chain of Thought Reasoning in Language Models*](https://arxiv.org/abs/2203.11171) · [Ding, *When LLMs Agree, Are They Right?*](https://arxiv.org/abs/2607.08065)

A second 2026 preprint reports mean error correlation of 0.206 for ten judges on 1,133 RewardBench pairs, an effective count near 3.5. Model-family and prompt-style changes did not reliably remove shared errors. Its filters did not improve results on 11 factuality and code settings, limiting transfer beyond tested judge tasks. [Hossain, Yousefi, and Lim, *Agreement Overstates Evidence*](https://arxiv.org/abs/2609.22512)

scikit-learn 1.8.0 implements `matthews_corrcoef`, the binary phi correlation. Its matching test compares it with NumPy correlation. Applied to two methods’ binary error flags, it measures pairwise error association. Retain the 2-by-2 counts and cluster uncertainty by case family. Missing reference labels or small samples leave dependence unestablished. Correlation alone does not identify cause. [Pinned implementation](https://github.com/scikit-learn/scikit-learn/blob/1.8.0/sklearn/metrics/_classification.py) · [Matching test](https://github.com/scikit-learn/scikit-learn/blob/1.8.0/sklearn/metrics/tests/test_classification.py#L3687-L3700)

## Distinguishing experiment

Use a synthetic evening-bus case with a signed rule requiring 100 accessible returns over 20 evenings. The timetable projects six a night, or 120. A sealed test oracle has four lift-failure nights among 20, so expected accessible count is 96. Keep this oracle out of candidate inputs. The alternate input is a separate row-level trip and lift log. This fixture says nothing about a real route.

Create 24 pre-specified variants with exact trip denominators and lift states. Cross three factors while holding objective, audience, threshold, source vintage, and budget fixed:

- Input basis: timetable projection or row-level trip and lift events.
- Calculation: three same-envelope replicas or direct event-row counting.
- Adjudication: shared LLM critic or versioned threshold reader over bound rows.

Score each cell against the sealed reference. Four outages yield 96 and miss the technical threshold. Three yield 102 and meet it. If changing the source alone corrects every path, the error follows the shared input. If direct counting is right while replicas fail on identical rows, it follows the inference path. If the critic changes its verdict only after candidate order changes, adjudicator sensitivity is implicated.

A negative control changes memo wording and candidate order while preserving source content and rule. Count and disposition should stay fixed. A fault on a separate daytime route should also leave this evening claim unchanged. Keep assigned variants and unresolved references in the denominator. Repeated prompts are not independent cases.

## Recommendation and boundary

Extend the method report only enough to distinguish shared source roots, assumptions, replica runs, and adjudicators. Pair lineage with a small known-reference error table and a controlled source knockout. Missing dependency refs leave the predicate `not_established`; they do not count as independence. P14 and P10 govern independence and semantic adequacy. P15 and P05 keep critique in the candidate lane. P37 requires decisive completeness and independence predicates to be recomputed or independently reconciled.

Expose the shared basis, changed measurement, and recomputed threshold result. Sources from the same institution remain institutionally supplied until a non-producing observer reconciles them. The experiment has not been run. The recommendation is falsified if a fresh consumer already resolves lineage, distinguishes planned from observed access, computes the threshold, and rejects the shared-source fault while passing both negative controls.
