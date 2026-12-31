# Population-Weighted Cartograms Need a Bound Weight

## Decision

Keep a geographic overview and sorted exact denominator rows as the default. Permit a population-weighted view only when a separate, independently bound total-population weight is current, complete, and scope-matched to every area. For subgroup incidence, require that subgroup’s own bound denominator. Show the cartogram beside the geographic map with shared area IDs; avoid animated morphing because it moves landmarks while readers track identity. A view change must leave counts, eligibility, assignment, and policy status unchanged.

This extends the evidence-first map recommendation in `materials/research/policy-design/interactions/charts-05.md` by making the area weight explicit. For incidence, use population as area weight and rate as fill while retaining case and denominator counts. For access, weight by the established eligible target group. Resident population cannot establish reachable service, travel time, hours, or accessibility.

## Confirmed PolicyOS path

`policy_target_reachability.py::_basis` reads a measured decision, selected cohort members, measurement definitions, and world records. It binds each `PolicyTargetOutcomeBasis` to a `population_ref` and window, then sets the exact denominator to the frozen cohort size. It checks matching population scope, case, jurisdiction, and valid and transaction times. That denominator counts members of the frozen policy outcome cohort. A cartogram needs a separately bound population count.

The route `runtime/http/routes/control.py::estimate_causal_frontier_sae` calls `SAESpatialService.estimate_causal_frontier`. Its typed `CausalFrontierAreaRecord` carries an area ID, estimate, variance, optional sample size, and covariates. The result returns per-area estimates and borrowing diagnostics, with no typed population weight, vintage, or denominator artifact. On this inspected path, the cartogram weight-to-area join is `absent/unallocated`.

## Evidence and limits

Gastner and Newman’s 2004 paper frames the tension between case totals and rates. A conventional map can make dense places appear to have more cases because more people live there; rates hide where case totals are largest. Their value-by-area projection makes map area proportional to population and plots cases over it. The density input is coarse-grained. Policy scope and authority need separate verification. [Gastner and Newman, “Diffusion-based method for producing density-equalizing maps”](https://arxiv.org/pdf/physics/0401102#page=2)

The R package’s `cartogram_cont.sf` accepts a named weight and requires projected coordinates. Its North Carolina SIDS example projects polygons and uses 1974 births as the weight. The implementation defaults to `prepare = "adjust"`, which may trim extreme ratios and remove missing-weight features. It assigns zero targets a small drawable area. Preserve exact rows separately and disclose parameters and area error. [Function and example](https://github.com/sjewo/cartogram/blob/master/R/cartogram_cont.R#L38-L55) · [implementation source lines 142–332](https://github.com/sjewo/cartogram/blob/master/R/cartogram_cont.R#L142-L332)

Worldmapper’s “Population Year 2020” uses a gridded cartogram with cells proportional to population and names GPWv4 at 0.25-degree resolution in its technical notes. Its FAQ allows relative rates over count-weighted shapes and says some missing territory values are estimated from regional averages. This illustrates subnational concentration and the need to expose weight vintage and gap treatment. [Population Year 2020](https://worldmapper.org/maps/grid-population-2020/) · [Worldmapper FAQ](https://worldmapper.org/faq/)

## Inputs and interaction

Bind each weight to area ID, geography edition, target population, count or declared estimate, source, verifier, valid period, coverage, freshness, and uncertainty. Bind each metric to numerator, exact denominator, rate or interval, policy period, and status. Keep jurisdictional authority separate from statistical geography.

Use two maps with the same viewport. Selecting an area highlights the same ID in both maps and the sorted table. Keep the table keyboard-accessible, pair color with labels or patterns, and show status as text. Provide an option with motion disabled for reduced-motion settings. Missing, stale, or incomplete weights leave the geography map and exact rows available while the cartogram is unavailable. Do not reuse old weights, substitute land area, or encode missing as zero. A total-population projection remains eligible when subgroup counts are suppressed only if its total weight is independently bound; subgroup incidence stays “suppressed” or “unavailable” until its own denominator is bound.

## Numeric discriminator

In a synthetic fixture, A covers 900 km², has 10,000 residents and 800 cases, giving 8% incidence. B covers 100 km², has 90,000 residents and 1,800 cases, giving 2%. Geography gives A 90% of land area; ideal population weighting gives A 10% and B 90% of map area. Under a fixed rule assigning one outreach team to the largest case count, B remains assigned in both modes. Under an explicit highest-incidence rule, A wins in both. The view cannot choose the objective.

The negative control toggles views, reorders features, and pans the geographic map with rows fixed. Counts, denominators, rates, assignment, IDs, and status must stay identical. The removal control deletes B’s current population basis but leaves its label. The cartogram must become unavailable and its exact row must state why. These experiments were not run. Falsify the optional view if IDs or decisions change with display mode, or if routing and contiguous geography are decisive and deformation obscures them.

## Pattern pass

P03/P05 govern the visible non-authoritative projection. P04/P08 keep status and time roles distinct. P10 requires semantic controls. P14 prevents shared-source counts from posing as independent support. P19 limits area evidence from becoming individual access claims. P35 requires a complete named area set; P37 requires weight completeness and freshness to be recomputed or independently reconciled. The target is a typed, time-bound join between weight and area and display-only transform. The cartogram remains `absent/unallocated` until that join and its consumer exist. Acceptance requires one-to-one IDs, declared geometry error, stale-basis refusal, and unchanged policy outputs across views.
