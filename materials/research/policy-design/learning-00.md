# Learning cycle synthesis: policy effects and target decisions

*Candidate research synthesis. The five public-policy studies and the inspected PolicyOS surfaces are not evidence of an integrated capability.*

## A causal estimate answers a narrower question than its headline

The five studies examine threshold assignment, staggered rollout, transport to another population, targeting, and adaptive decisions. They do not identify a universal “policy effect.” The answer depends on the rule version, who was assigned and who actually received the intervention, the population, comparison, outcome, period, implementation, other people’s exposure, and any adaptation over time.

Chicago’s school-promotion rule used test thresholds. Density tests did not find bunching, yet separate records documented answer-sheet alteration in the school system. The causal estimate was also local to students whose treatment changed at the threshold. Separating summer school from retention required an additional comparison with groups the authors acknowledged differed. The 1,500-gram neonatal threshold has a documented reanalysis dispute about a heaped measurement value. A threshold and an apparently smooth score distribution cannot certify every step that produced the score or isolate each component of a package. ([learning-01](learning-01.md))

Staggered Medicaid rollout shows how a pooled fixed-effects estimate can mix cohorts and use already-treated areas as controls. Group-by-time estimates make comparisons clearer, but still require defensible trends and do not prove that eligibility on paper became enrollment or receipt. GAO recorded launch-readiness and review failures in the operating systems around the policy. The legal start date and service delivered need separate evidence. ([learning-02](learning-02.md))

Oregon’s Medicaid lottery drew from an interest-based wait list, and winners still had to apply and qualify. Later outreach experiments had different effects in a motivated registration pool and a broader linked population while the environment changed. Both can be valid randomized trials. Their difference does not identify which unobserved modifier caused it. Reweighting observed variables cannot solve unknown effect modification or target strata lacking overlap. Keep bounds or a limitation where assumptions cannot be checked. ([learning-03](learning-03.md))

Targeting requires a declared objective. Baseline risk does not tell who benefits from treatment. JTPA results diverged between survey and administrative earnings measures, and the study lacked enough support for an excluded population. An effect-based allocation may improve an average welfare score while small groups retain uncertain harm. Lack of evidence for harm is not evidence of safety. ([learning-04](learning-04.md))

An adaptive rule needs evidence about its sequence. A Kenyan randomized trial tested specific later actions after defined histories. It found that early response did not mean continuing support was unnecessary. An Oklahoma welfare-to-work trial shows that assigned offers can become different interventions when understaffing and caseloads alter delivery. Distinguish policy rule, assignment, actual treatment and outcome. ([learning-05](learning-05.md))

## Existing PolicyOS mechanisms narrow the diagnosis

Transport is already represented. `scientist/policy_design/schema.py:199-207` defines source and target contexts and compatible population tags. At lines 397–414, schema checks reject certain conflicts with candidate target population. `scientist/policy_design/output.py:1511-1564` produces a transport report, lists unsupported needs, and carries identification statuses and caveats. `scientist/orchestration/orchestrator/decision_card.py:1342-1349` projects a transport badge. The cross-graph compiler also models transport states. This is meaningful counterevidence to a claim that PolicyOS has no external-validity mechanism.

The gap is more specific. A typed declared assumption and a supplied cross-graph profile do not prove that the normal user path identifies the appropriate estimand, actual receipt, omitted modifiers, or a valid bound. The schema checks known compatibility conflicts. It does not empirically validate an assumption written in the candidate. This audit did not verify that a target-population change triggers correct reanalysis through every consumer. Keep any future finding at `verification_missing` or `semantic_test_missing` for that richer claim. Do not label the whole causal feature absent.

Another positive mechanism is `runtime/quality/native_generic_context.py:267-285`. A changed candidate lever or transport context requires an evidence reissue. That is a useful stale-evidence guard. It does not calculate the target effect itself.

## Design and verification proposal

Reuse typed claim, causal, cross-graph and policy artifact owners. Attach a versioned estimand record to each supported policy claim. Bind rule version, target population, setting, horizon, assignment and compliance, treatment delivered, comparator, outcome and missingness, interference, identifying assumptions, and transport scope. Preserve method provenance and source data version. Point estimates require a design that identifies them. Otherwise retain bounds, unsupported strata and review obligations. Institutions supply the value function and lawful action. Model output can suggest an analysis. It cannot prove the assumptions or choose public values.

Use a small falsification suite before scaling:

1. Hold the school threshold and outcomes fixed. Change only credible evidence that recorded scores were manipulated. A density test must not keep the assignment-integrity claim green. Remove the observation for one component of a bundle and refuse to claim its isolated effect.
2. Hold state outcomes fixed. Add staggered adoption dates or plausible neighbor exposure. Recompute the declared cohort estimand or limit it. Earlier treated states do not silently become unaffected controls.
3. Keep a source trial fixed. Shift a target modifier beyond observed overlap. A weighted point estimate must become bounded or unsupported when its transport premise is removed.
4. Give two groups equal predicted risk but different randomized treatment effects. Expose risk-only assignment as distinct from a benefit-targeting rule. If a harm interval crosses a predeclared group ceiling, retain review.
5. Keep an early response fixed and randomize continued support. A positive continuation effect defeats the shortcut “responded, therefore stop.” Vary capacity in the adaptive rule and inspect portability.

For a positive case, an independent reader must reopen the saved artifact and recover the same estimand, assumptions, uncertainty and public-facing limitation. Include removal and stale-version controls. Compare simple and stronger estimators on the same outcomes, budget and cases. Measure interval coverage, unsupported target mass, subgroup harm, regret, time and cost. Added complexity needs an improvement on these measures.

Pattern pass: P05 for authority, P07/P08 for replay and time roles, P10 for semantic adequacy, P14 for independence, and P17/P24 for joint effects and behavior. Existing typed transport machinery is real. The richer producer-to-consumer evidence chain remains unverified.

**Practical consequence:** tie each effect to the exact rule, delivery, population, period and outcome studied, with a bound or review obligation wherever transport or group safety is unproven. **Disconfirming observation:** a pre-registered held-out evaluation across threshold rules, rollout cohorts, target populations and adaptive programs shows the present generic transport report achieves equivalent calibration, coverage, subgroup safety and decision regret. That result would remove the case for the proposed extra estimand fields in those settings.
