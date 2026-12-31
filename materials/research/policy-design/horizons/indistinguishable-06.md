# Finite randomized dose arms leave the interior response unidentified

## Decision to make

Should a policy choice between randomized dose arms carry a set-valued response and explicit shape assumptions, with an interior dose added only when admissible curves imply different actions? Assume a fixed population, intervention version, outcome and follow-up, randomized doses 0, 1, and 2, delivery equal to assignment, and no interference. Pilot-to-rollout delivered-dose confounding is covered separately in `structure-05.md`.

## Inspected path

`ContinuousTreatmentData` in `policy-engine/src/polisyos/foundry/methods/catalog/causal/protocols.py` carries outcomes, treatment values, covariates, optional evaluation points, and feature names. Its validators check shapes, finite values, and nonzero treatment variance. They do not record randomized support, assignment probabilities, outcome vintage, or target range. `_build_eval_grid` in `continuous_treatment.py` accepts supplied evaluation points unchanged or uses treatment quantiles. `GeneralizedPropensityScoreEstimator.pure_step` fits a normal GPS and polynomial outcome model, then emits bootstrap bands in `DoseResponseResult`. That DTO stores grid, estimates, bands, method, sample size, and bandwidth without support or shape-restriction fields. I found no static downstream policy consumer for `dose_response_result`. Existing tests cover output shape and band ordering only. Tests were not run.

`StressScoreResolution.selected_finite_scenarios()` can project a recomputed, available set of declared cases. `_run_finite_stress_refutation` passes the evaluated projection to a Level5 gate that reads `finite_binary_scenario_v1`. This is a real finite-objective consumer. P25 search-frontier completeness and identification between experimental doses are separate questions.

## Direct literature read

Imbens’ original 2000 §§2–4 define mean potential outcomes by treatment level and derive identification under weak unconfoundedness. For ordered levels, smoothness is a modeling choice ([paper](https://www.nber.org/system/files/working_papers/t0237/t0237.pdf)). Kennedy, Ma, McHugh, and Small’s §§2.2–3, 5 require consistency, positivity at each target dose, and ignorability for their nonparametric continuous-dose estimator. Three assigned arms do not provide data at every interior real dose ([paper](https://repository.upenn.edu/bitstreams/49081475-97b7-44b0-9276-bbeeac590d4f/download)). Fong, Hazlett, and Imai’s §3.1 specifies common support and unconfoundedness for continuous treatment in an observational political-advertising study ([paper](https://chadhazlett.com/assets/papers/fong_hazlett_imai_2018_cbps_continuous.pdf)). ICH E4 recommends randomized studies across several fixed doses and allows response-surface analysis for some in-between doses, with low- and high-end exceptions. This 1994 drug-development guidance is not universal public-policy authority ([§§3.1, 4.1](https://www.ema.europa.eu/en/documents/scientific-guideline/ich-e-4-dose-response-information-support-drug-registration-step-5_en.pdf)).

## Equal-law pair

Let `Y | do(d) ~ Bernoulli(p(d))` for `0 <= d <= 2`. Consider

```
p_A(d) = 0.30 + 0.05 d
p_B(d) = 0.30 + 0.05 d + 0.01 sin^2(pi d)
```

Holding the covariate and assignment laws fixed, both models give the same full observed law in arms 0, 1, and 2. Their success probabilities are 0.30, 0.35, and 0.40. Both curves are C-infinity and increasing. For B, `p'_B(d) >= 0.05 - 0.01 pi > 0`. At unsupported dose 0.5, A gives 0.325 and B gives 0.335. Under an illustrative rule choosing a dose when success probability is at least 0.33, A declines and B chooses it. Even monotonicity plus smoothness does not identify this action.

## What assumptions and one new arm buy

Monotonicity alone bounds `p(0.5)` by `[0.30, 0.35]`, so the 0.33 threshold remains inside the identified set. If independent evidence justifies `|p''(d)| <= M` on `[0, 1]`, the linear-interpolation remainder gives `|p(0.5) - 0.325| <= M/8`. With `M = 0.05`, the band `[0.31875, 0.33125]` still crosses the threshold. With `M = 0.02`, `[0.3225, 0.3275]` is entirely below it. These are population bands. Endpoint sampling uncertainty widens them. A curvature cap must come from a versioned, same-population and same-outcome basis. The three arm values cannot establish it.

A distinguishing experiment preserves prior arm records and adds dose 0.5 through a prospectively expanded randomization with new probabilities recorded, or a concurrent block reproducing dose 0 and needed comparators under the same protocol. Keep the projected supported dose-0 contrast as control. With enough observations, the new arm separates A from B locally. It does not identify the full curve. `p_C(d) = p_A(d) + 0.001 sin^2(2 pi d)` is smooth and increasing, agrees at `{0, 0.5, 1, 2}`, yet differs at 0.25. A finite sample at 0.5 gives an interval.

A partial and stale case: 80 of 100 assigned participants at dose 1 have current 30-day outcomes and 20 remain due, while a prior report gives 35% using a 28-day instrument. Keep the prior result as historical evidence. If current dose-0 and dose-2 outcomes are 0.30 and 0.40, monotonicity only bounds dose 0.5 by `[0.30, 0.40]`, which crosses the threshold. Do not blend the stale endpoint into the current curve. Keep the recommendation limited or contested until the endpoint is current or the target dose is measured.

## Recommendation, authority, and falsifier

Reuse the estimator as a candidate producer where treatment is genuinely continuous and support assumptions hold. For finite arms, the scoped state is `implemented_but_not_orchestrated`: a component exists, but no target-support policy consumer was found. Bind support, endpoint and treatment versions, assignment design, and justified shape restrictions at that consumer. Expose the response interval and whether it crosses the authorized threshold. The institution owns feasible doses and the threshold.

Pattern pass: P01/P02 for producer-to-consumer wiring, P04/P08 for partial and stale outcomes with explicit time roles, P05/P10 for keeping a fitted curve candidate-grade until semantic adequacy is shown, and P25 for separating a finite search frontier from unsupported continuum values. The negative control retains the historical dose-0 record unchanged and checks the concurrent block’s dose-0 distribution. The recommendation is falsified for a named caller if it already rejects unsupported doses or recomputes a provenance-bound shape interval, and a removal probe shows the decision degrades when support evidence is removed. If every admissible curve gives the same action, an extra dose is not decision-useful.
