# A zero, a gap, and silence must keep separate meanings

Candidate research.

## Decision

Keep an exact text readback beside the chart as the baseline. Offer sonification only through an explicit user action on the same time-bound data. A chosen silent slot can render missingness in audio, while an independent label or transcript carries the fact. Silence alone cannot identify missing data because it also fits mute or interruption. A finite zero is a reported numeric value. Its observed status depends on the producer establishing an observation.

## Confirmed path

`SimulationResultsViewer.tsx:28-30` calls `normalizeSimulationPayload` before passing `model.timeSeries` to `MetricsPanel`. `simulation.ts:77-96` gives each point a nullable step and optional nullable numbers, without a per-point observation state or freshness field. `toAlignedNumberArray` at `simulation.ts:253-255` applies `asNumber`, preserving finite zero and mapping non-numbers to null. Short aligned arrays also become null at `simulation.ts:1132-1141`. The view therefore preserves zero as a scalar, while 0 alone does not establish observation. It also merges explicit nulls, invalid entries, and absent aligned entries before rendering.

`MetricsPanel.tsx:116-132` clears series values when the time coordinate is null. Its lines use `connectNulls={false}` and `dot={false}` at `MetricsPanel.tsx:354-363`, so null breaks the line and zero remains a scalar without a visible point glyph. The wrapper has `role="img"` and an axis-only label at `MetricsPanel.tsx:329-333`; this path has no exact selected-point readback.

A reusable distinction exists nearby. `quantityChartScalarPoint` uses finite-number validation, and `quantityChartSemantics.test.tsx:216-220` explicitly checks unknown as null and zero as 0. `CounterfactualMetricChart.tsx:117-158` renders a `Quantity` beside its bar. `Quantity.tsx:107-119` labels scalar and unknown separately, while its accessible description includes stale freshness at `Quantity.tsx:388-400`. I found no playback control or sonification producer in the inspected chart paths. `AnimatedNumber`'s nearby live region uses assistive-technology speech.

## Prior work and external evidence

`interactions/charts-08.md` already recommends exact-time readout and visible gaps. `horizons/zoom-07.md` adds a source-bound event table and stable keyboard selection. `followup.md` gives a missing-to-zero example whose estimated difference spans -28 to +12 percentage points, and warns that rounding a small value into a false zero changes meaning.

WHO data-quality guidance distinguishes observed zero from a missing report in health-indicator data. The context is specific to routine reporting. The BTS statistical guide explains how treating missing items as zero can bias totals and calls for documented, flagged imputation. ([WHO DQA Module 2, 2020](https://cdn.who.int/media/docs/default-source/data-quality-pages/2021_-dqa_module-2_desk-review-of-data-quality.pdf#page=34), [BTS Guide to Good Statistical Practice, §4.2](https://www.bts.gov/archive/publications/bts_guide_to_statistical_policy/chapter4))

W3C's chart guidance calls for text alternatives serving the same purpose and preserving information relationships across presentation changes. The WAI table tutorial explains how header associations preserve context during screen-reader reading. W3C advises user-initiated audio because playback can mask screen-reader speech. ([WCAG 2.2 SC 1.1.1](https://www.w3.org/WAI/WCAG22/Understanding/non-text-content.html), [SC 1.3.1](https://www.w3.org/WAI/WCAG22/Understanding/info-and-relationships), [WAI Tables Tutorial](https://www.w3.org/WAI/tutorials/tables/), [SC 1.4.2](https://www.w3.org/WAI/WCAG22/Understanding/audio-control.html))

The OSS R package `sieste/sonify` sets `na_freq` to 300 Hz by default, replaces NA with that frequency, then interpolates. Missingness therefore becomes a selected pitch rather than silence. Its `dnorm` example only demonstrates the mapping. ([sonify() implementation and example](https://github.com/sieste/sonify/blob/main/R/sonify.R#L720-L878))

## Proposed interaction

Carry timestamp, unit, value, source/run identity, role, and freshness. Keep `0` as a scalar. Label it observed only when the producer establishes observation. A model-produced `0` stays candidate. Missing means no value was supplied for a known point. Unavailable means the current value could not be resolved. Stale retains its older basis. If the producer cannot distinguish missing from unavailable, label the reason unknown or not established.

Use an accessible table with time, value, state, and source headers. Point selection reads exact timestamp, value, unit, status, and run. The visible chart should mark zero at its coordinate, leave a gap for a missing scalar, and keep stale points separate from the current run. The display gives evidence and freshness without conferring policy or publication authority.

An opt-in Play values action can add a time cue at each known point and a documented value mapping with an audible zero reference. Missing may occupy a silent value slot, paired with a caption or spoken “missing at [time]” label. Unavailable and stale states need labeled readback too. Keep pause and stop controls keyboard-operable. A text transcript remains available when audio is off.

## Probe, control, and falsifier

At UTC times 2026-01-01T09:00Z, 09:15Z, 09:30Z, and 09:45Z, R1's producer-backed observed series is `[12 visits, missing, 0 visits, 18 visits]`. Its 09:30 zero is explicitly observed. The same `observed_fitted` view has a model-produced fitted candidate zero at 09:30. R2's current 09:45 observation is unavailable, leaving R1's 18 stale. The table reads 12, missing, observed 0, then current unavailable with stale R1 18, plus candidate model 0 at 09:30. The chart should label observed and fitted traces, mark both zero roles at the shared time, and separate stale R1 from R2's gap. Audio labels the roles even if both zeros share a pitch, and names missing, unavailable, and stale.

Control: replace only 09:15 missing with observed zero. Only that point's row and chart/audio value event should change. Turning audio off leaves exact text and point selection unchanged. The proposal is falsified if any projection makes missing and zero identical, labels a candidate model zero as observed, carries stale 18 as R2's current value, or drops a known time. This semantic probe was not run and no audio was generated.

Pattern pass: P03, P04, P07, P08, and P10 cover projection, status composition, replay, time roles, and semantic adequacy. P01/P02 apply if point-state production and the reader bridge are extended. For this path, point-level freshness and null reason are not established; exact-status projection is `surface_missing` and its distinguishing test is `semantic_test_missing`.
