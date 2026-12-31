# A Dynamic Panel Lag Needs a Declared Clock

**Decision.** Should `difference_gmm` and `system_gmm` treat the prior observed row as lag one when `time_ids` contain calendar-year gaps? For calendar-indexed models, require consecutive periods inside the balanced-panel scope and refuse common calendar gaps. Allow prior-row lags only for a declared event clock with actual dates retained separately. The decision belongs with `PanelData` and `dynamic_panel.py`.

## Confirmed PolicyOS path

`PanelData` carries `dependent`, `exog`, `entity_ids`, `time_ids`, optional `instrument_ids`, and an untyped metadata dictionary. Its declared slot calls time an index. The contract has no cadence, calendar-versus-event basis, or period-step field. `_balanced_panel_arrays` sorts by entity and time, counts unique times, and requires one row for every entity-time cell. It refuses a panel when one unit misses a year. It accepts a common hole when every unit has the same observed time labels, because the rectangular count still matches.

`_build_design` then computes `np.diff(y_i)` and selects lagged levels with `y_i[time_idx - lag]`. It uses the time labels to name time effects, but does not check the elapsed distance between labels. Thus a common 2019-to-2021 hole is treated as one model step. The risk is source-derived. No PolicyOS fit was executed.

Both registered estimators return an `EconometricResult` and an uncertainty envelope. The result records counts and diagnostics but no time basis, cadence, or supported lag pairs. `EconometricResult.to_uncertainty_envelope` projects a coefficient and interval; `FoundryMethodCompiler` invokes each `pure_step`. I found no estimator-specific decision reader that checks clock semantics. These are statistical outputs and do not establish policy admissibility or publication authority.

## Method and OSS comparison

Arellano and Bond define the dynamic equation using y(i,t−1) and use y(i,t−2) and earlier as instruments under their error assumptions. Their unbalanced-panel section permits different continuous histories and varies equation and instrument blocks by unit. It does not license compressing a calendar gap into one step. [Arellano and Bond 1991, model and unbalanced-panel sections](https://pages.stern.nyu.edu/~wgreene/Econometrics/Arellano-Bond.pdf)

Stata’s `xtabond` manual likewise defines lags by the model time t−j and GMM instruments by dated lags. The `xtdpd` formulas describe missing-data handling by dropping rows without the required data and filling zeroes in instrument columns where instruments are unavailable. This preserves support instead of moving an older record into a newer date. [Stata `xtabond` methods and formulas](https://www.stata.com/manuals/xtxtabond.pdf#page=19) · [Stata `xtdpd` missing-data formulas](https://www.stata.com/manuals/xtxtdpd.pdf#page=18)

The CRAN `plm` 2.6-7 manual makes the rival semantics explicit. Its `lag.pseries` defaults to `shift = "time"` and also offers `shift = "row"`. Its shipped `EmplUK` example removes 1978 for one unit. A time lag of two at 1979 reaches the 1977 value, while a two-row lag is unavailable. The project source dispatches the time case to `lagt.pseries` and `alagt`, which joins on t−k, and the row case to `lagr.pseries`. [CRAN `plm` 2.6-7 lag manual and example](https://cran.r-project.org/web/packages/plm/refman/plm.html) · [`plm` lag implementation](https://github.com/ycroissant/plm/blob/main/R/tool_transformations.R)

## Small discriminator

Consider an annual panel with one gapped unit.

| Unit | 2018 | 2019 | 2020 | 2021 | 2022 |
|---|---:|---:|---:|---:|---:|
| A | 10 | 12 | 13 | 14 | 16 |
| B | 7 | 8 | missing | 10 | 11 |

For B in 2021, annual L1 is missing and the annual difference y(2021)−y(2020) is unsupported. The 2019 value 8 is calendar L2 for 2021, but that differenced equation has no outcome row. A row shift returns 8 as L1, a two-year jump. At 2022, calendar L2 points to missing 2020; a compressed-row L2 reaches 2019, three calendar years earlier.

PolicyOS should currently refuse the ragged grid under its balanced-panel contract. This is a correct refusal for that contract and does not prove that dynamic GMM generally requires balanced panels. The key control removes 2020 from A as well. The common grid [2018, 2019, 2021, 2022] is balanced by count, so the current code accepts it and uses position-based differences and instruments. Under a declared annual clock, it must remain unsupported. An uninterrupted annual panel is the unchanged control and should retain its fitted coefficients and instrument support.

## Recommendation and falsifier

Keep the balanced-panel boundary and add a calendar-step check before differencing or instrument construction. Until then, describe `time_ids` as an observed-step index and avoid calling its lag one year. A future event-clock path may use contiguous event sequence indices when transitions are defined by event order; actual dates and spacing must remain visible, and output should say “per event step.” An irregular-calendar model needs interval-dependent transition and instrument rules. Do not impute missing years or shorten a requested lag.

The minimal semantic test should distinguish a ragged-year refusal, a common calendar hole, and an uninterrupted annual control. It should inspect equation and instrument support as well as the result metadata. The proposal is falsified if the canonical input already binds a declared clock and cadence, or if a current consumer verifies exact t−k pairs before using the result. Relevant patterns are P08 for time-role semantics, P10 for semantic adequacy, and P02 for the typed output-to-consumer path. The missing labels for this decision are `semantic_test_missing` and, if clock semantics remain absent from the result reader, `surface_missing`.

`horizons/partition-02.md` examines cluster-keyed score aggregation after fitting. It shares the dynamic GMM file but concerns a different mechanism. `followup.md` and `interactions/vintage-02.md` preserve historical rule and data-vintage distinctions; neither studies lag construction. No PolicyOS tests or experiments were run.
