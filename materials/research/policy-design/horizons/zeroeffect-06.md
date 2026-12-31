# A zero-candidate horizon closes a search, not an effect claim

**Decision.** Keep the design finite. A first look, a complete horizon, and an owner-stopped task are distinct states. Zero candidates at the horizon close this registered search only. A different measurement needs decision value, an independent source, and a fresh commission. It cannot reopen the old stream or make a signal-only case opener from residual doubt. Define futility prospectively in a future plan.

## Confirmed PolicyOS path

`runtime/quality/exploratory_monitoring.py::ExploratoryMonitoringPlan` registers one to twelve non-overlapping looks under a fixed paired test rule. `ExploratoryQuestionAccounting` reports planned and observed opportunities and candidate counts. `read_exploratory_monitoring` replays the signed history. `test_balanced_exploratory_fluctuations_open_no_candidate_or_posterior` uses twelve matched outcomes split six increases and six decreases, recomputes p=1, and emits no candidate.

`_selected_plan` reopens bound VOI and checks scope, objective, budget, and deadline. `_ledger_for_look` skips candidate creation unless a preregistered hypothesis crosses its rule. The case opener requires a candidate in the latest replay, a matching signed commission and recipient, and active deadlines. Its output is `candidate_unverified`, `candidate_only`. A signed stop also sets `remaining_looks` to zero when none were observed, so counts and the stop reason must distinguish early termination from completion.

The specific gap is `bridge_missing` from a completed no-signal read to an owner-reviewed follow-up. The measurement producer and Decision Packet reader already exist. `scientist/methods/search/measurement_voi.py::_rank_request` computes `on_time_probability × gross EVSI − cost` and requires feasible access, comparable units, cost under ceiling, timely delivery, an option-changing signal, and positive net value. In `test_joint_portfolio_changes_choice_after_full_cost_and_reaches_reader`, either component alone has gross EVSI 0 and no request. Together they yield gross 1.5, cost 1.25, net 0.25, and a request. This values a next measurement, not extra looks under the old commission.

## Prior work and alternatives

`interactions/agenda-05.md` tracks funding by source version and financial stage. `teamscience-04.md` binds rival forecasts before a shared observation. `followup.md` asks which issue a design missed and who may act. This case adds a distinct early-look, full-horizon, and early-stop boundary.

Claxton separates choosing under current information from buying more under a service budget ([1997 paper](https://www.york.ac.uk/che/pdf/tp8.pdf#page=3)). Pocock treats interim groups as planned stop-or-continue decisions ([1977 paper](https://academic.oup.com/biomet/article-abstract/64/2/191/384776)). Lan and DeMets bound repeated looks with prospective error spending ([1983 paper](https://academic.oup.com/biomet/article-abstract/70/3/659/247777)). Zhu, Yu, and Mercante make futility a rule in a binary-outcome sequential design ([2017 paper](https://pubmed.ncbi.nlm.nih.gov/28251815/)). These clinical-trial guarantees do not transfer automatically to O2.

Pinned OSS example: `keaven/gsDesign` v3.6.3 documents a four-analysis non-binding lower-bound design using user-specified spending ([example](https://github.com/keaven/gsDesign/blob/v3.6.3/R/gsDesign.R#L399-L416)). Its `gsDesign()` dispatch uses beta spending for lower bounds in test types 3–4 and null spending in types 5–6 before selecting a calculation routine ([function](https://github.com/keaven/gsDesign/blob/v3.6.3/R/gsDesign.R#L433-L523)). This illustrates prospective futility accounting, not an O2 closure rule.

| Approach | Property and limit |
| --- | --- |
| Fixed horizon | Exact denominator; no early cost saving |
| Prospective futility | Early savings require a predeclared conditional value, stop cost, and distinct status |
| Follow-up outside opener | Preserves uncertainty; requires an independent source, owner, new budget, and actionable response |

## Synthetic public-service case

A clinic has evening missed visits. Rival mechanisms are poor late-bus access and slots ending after the last return service. Each of two planned windows has twelve matched route-days. At the first window, six pairs improve and six worsen. There is no candidate, one of two opportunities is observed, and one look remains. If the second is also balanced, zero candidates across two of two opportunities close this finite search. They do not show no effect.

With equal prior and owner-approved $1,000 loss units, shuttle losses are (access 0, scheduling 8) and slot-shift losses (12, 0). Current expected losses are 4 and 6. An independent transit-agency return-trip audit at 75% accuracy reduces expected loss to 2.5: gross EVSI 1.5, cost 1, net 0.5. Request it only after verifying source access, deadline, response authority, and funding.

Mixed input: the contractor’s AVL extract lacks confirmed 21:00 return-trip rows and has a stale schedule revision. If typed access is not `feasible`, `_rank_request` reports an access limitation. It consumes the supplied signal law and cannot establish its accuracy or freshness. Hidden stale rows under the same 75% law require a separate content-bound check. If no authorized alternative changes the timetable, VOI should decline because the measurement cannot change options.

Keep the fixed horizon for this run. A future futility branch needs a predeclared conditional-value rule and cost for stopping incorrectly. Do not relabel `budget_exhausted` after results arrive. A post-horizon review may carry replay, accounting, source access, authorized alternatives, cost, deadline, expected decision change, and commissioner. It cannot create an NL case by itself. Old outcomes remain exploratory and cannot become confirmation. A new window needs a fresh commission.

**Distinguishing replay, proposed and not run.** Compare a complete balanced run with a signed stop after registration. Require `2/2 observed` for completion and `0/2` plus stop reason for early termination. Remove one signed pair and require denominator refusal. Bind the independent audit to the loss table. An uninformative signal or delivery at the decision horizon removes the request. Keep a signal-positive, active-commission opener as unchanged control. Falsify this recommendation if the current consumer already exposes a separately costed, owner-authorized follow-up from a completed no-signal run, or no independent measure changes an authorized option.

**Pattern pass.** P02/P04/P05/P07/P08/P09/P10/P13/P14/P15/P32 apply. Preserve signed replay and candidate-only authority. Keep completion, early stop, and unresolved follow-up distinct. The gap is `bridge_missing`. No product tests or experiments were run.
