# Equal policy endpoints can leave different choices open

Expose the basis of a tie in the existing rollout review and keep each candidate addressable. The practical question is which distinction can change this reader’s decision. `frontier-00.md` studied what search adds, `derive-00.md` studied canonical candidate derivation, and `interactions/refute-00.md` compared causal questions across editions. This study starts with distinct candidates in one edition and follows their tie into review.

## A finite tie that splits two ways

The independent `frontier-check.py` enumerates 84 words of lengths one through three over A, B, C, and G. Four satisfy both baseline outcome bounds. GBC, GBG, and GGB share the cheapest terminal vector `(405/32, 8, 8, 8)` and toy cost `149/32`, defined as terminal surplus above the opening total. GBB passes at a higher cost. The cheaper programs exhibit two numerical paths.

| Programs | Target at step one | Target at step two | Target at step three |
| --- | ---: | ---: | ---: |
| GBC and GBG | 9 | 45/4 | 405/32 |
| GGB | 9 | 81/8 | 405/32 |

An added floor of 11 at step two excludes GGB. Raising C’s activation threshold from 11 to 23/2 leaves GBC at 45/4, below the terminal goal, while GBG still passes. Both changes together leave GBG the unique minimum. Excluding unit 0 from q returns all three to their opening state and removes every feasible word in this menu. These results distinguish measurement of common feasibility, a rule that splits a pair, and an intermediate obligation. Conditional on inclusion, GBG already survives both named changes. Paying to resolve either change needs a separate action or loss that the answer could improve.

## Which differences matter

| Reader or operation | Observable distinction |
| --- | --- |
| [Resident and institutional review](sameend-01.md) | A shared work-order count can coexist with different line materials and coverage. Give each reader the relevant denominator and access to the individual basis. |
| [Order of authority](sameend-02.md) | The same work and invoice can follow prior authorization or verified later ratification. Keep the actual event order, the applicable remedy, and the source cut. |
| [Operational performance](sameend-03.md) | Equal terminal storage and total shortage can conceal different peak hourly shortages. Fix units, time window and margin before comparing. |
| [Pre-harm intervention](sameend-04.md) | A modeled crossing time becomes decision-relevant only with observation, receipt, response authority and lead time. |
| [Symbolic and temporal checks](sameend-05.md) | Compare terminal functions or timed traces over a declared domain. A verified counterexample settles inequality within that domain. |
| [Tests and measurements](sameend-06.md) | A generated witness can split a modeled tie. A source-backed measurement needs a feasible response, arrival law and a decision worth changing. |
| [Shared computation](sameend-07.md) | GBC and GBG share GB in the toy. Reuse the exact verified intermediate where its input basis matches and record each route’s use separately. |

PyPSA 1.4.0 bounds the difference between consecutive dispatch values in `define_ramp_limit_constraints`. Its published 10,000 MW unit ramps up by at most 1,000 MW per snapshot. Swap its 5,000 and 6,000 MW dispatches at snapshots one and two and adjust gas to cover the same demand. In this hand calculation terminal dispatch and aggregate generation by fuel agree. The initial ramp becomes 2,000 MW and fails the constraint. [PyPSA source](https://github.com/PyPSA/PyPSA/blob/v1.4.0/pypsa/optimization/constraints.py#L969-L985) · [Published unit commitment example](https://docs.pypsa.org/v1.4.0/examples/unit-commitment/#ramp-rate-limits)

Canada’s 2020 Nova Scotia agreement assessed cumulative emissions effects and separately examined residents’ investigation rights. Its quantitative comparison judged the provincial scenario at least equivalent over 2015–2029 even though the provincial cap exceeded modeled federal emissions in 2018–2019. The 2014 final order and 2022 replacement proposal also carried the same nonapplication declaration, with the proposal specifying cessation tied to the agreement. A reviewer needs the instrument’s status and expiry as well as its operative text. [2020 agreement, §§2 and 5](https://www.canada.ca/en/environment-climate-change/services/canadian-environmental-protection-act-registry/agreements/equivalency/canada-nova-scotia-greenhouse-gas-electricity-producers-2020.html) · [Quantitative analysis, Table 1](https://www.canada.ca/en/environment-climate-change/services/canadian-environmental-protection-act-registry/agreements/equivalency/canada-nova-scotia-greenhouse-gas-electricity-producers-2020/quantitative-analysis-equivalency-determination-final.html) · [2014 order](https://gazette.gc.ca/rp-pr/p2/2014/2014-12-03/html/sor-dors265-eng.html) · [2022 proposal](https://gazette.gc.ca/rp-pr/p1/2022/2022-05-07/html/reg1-eng.html)

## Carry the existing selection basis through

`runtime/quality/design_search_portfolio.py::_read_trial` measures a verified step-zero snapshot. `frontier_for_trials` retains tied IDs because dominance requires a strict gain. A direct multi-step comparison through that reader hits its declared single-step boundary. The trajectory owner already replays a calendar and compares peak queue, maximum wait, timely completion and incurred cost. The rollout owner’s `_as_read` returns `equal_cost_strategy_ids` and `selection_criteria`. It can retain a qualifying trajectory choice or select observation when equal minima lack a selection basis.

The dev reviewer route `GET /api/v1/runs/{run_id}/design-workspace` carries separate alternatives. `run_design_workspace.py::_read_selected_workspace` drops the computed tie membership and selection criteria when building the response. `CaseRolloutWorkspace` presents cost, feasibility, study and selected strategy, leaving the reader to infer why a tie led to observation. This is `surface_missing` at that handoff. The costly alternatives are eager candidate merging or full path comparisons for every reader. The first loses reviewable differences and the second spends effort on distinctions some decisions never read. Wire the verified reason and its tied IDs into the existing review and link to the exact rollout basis. Use the existing per-option detail for a decision-relevant calendar difference.

**Acceptance.** Bring the existing `adapted` and `second_week` tie through the fresh reviewer route. The reader should recover both IDs and the reason for observation with release held. Rename and reorder the options as a neutral control. Withhold the signed source for a required week and verify that the replay reports a conditional arm without presenting it as a qualified minimum. Repeat with a trajectory choice already among the qualified minima and verify the distinct selection basis. These route experiments remain to be run. P03 and P27 favor carrying the existing fields. P05 and P37 preserve scoped authority. P07 and P08 bind edition and cutoff. P25, P35 and P38 bound each comparison to its denominator and distinguish its actual observable from a proxy. The downstream semantic test remains `semantic_test_missing` for this proposed extension.

**Next question.** What must a proof preserve for separately equivalent programs to remain interchangeable after adding a third intervention that uses a shared resource?
