# Backtesting (`polisyos.scientist.methods.backtesting`)

`backtesting` handles historical validation of policy outputs, collection of
trust/evaluation metrics, and production of diagnostic evidence consumed
directly by governance calibration and the backtest-matrix workflow.

## Role in the system

- **Depends on:** `ir.analytics`, `core.contracts`, `scientist.api`
- **Used by:** `scientist.governance`, CLI backtest commands, and monitoring feedback flows
- The package connects historical plans, prediction evaluation, trust scoring, and adversarial/
  temporal suites in one backtest runtime.

## Key concepts

- **HistoricalValidationPlan** — a scenario for validating predictions against historical data.
- **BacktestOrchestrator** — coordinates single and batch backtest runs.
- **TrustScorer** — computes a coverage-first trust score and grade.
- **Adversarial suites** — challenge sets for strategic gaming and related failure modes.
- **Temporal evaluation** — trajectory and safe-rejection checks for time-aware scenarios.
- **Trust eligibility** — degraded paths remain diagnostic and do not raise the trust profile.

## Scientist replay and replicas

For `prediction_source=scientist`, the backtest persists the cutoff mask as
`fabric.data_snapshot` and passes it to the same `run_experiment` in the same CAS.
The standard workflow enforces a strict check: `ModelSpec.data_snapshot_ref` must
point to this slice before Foundry inputs are bound. At the execution boundary,
the backtest rechecks the complete selected ref from `foundry.input_bindings`.

For the legacy Scientist replay, `n_simulation_runs=K` launches K separate workflows with unique `run_id` values
and seeds in the actual `ExecuteRequest.exec_config`. The
`scientist.backtest.replica_cohort` artifact stores the source request, runtime
seed source, references to `SimulationResult`/metrics, and the
`requested/started/completed/failed` denominator; the final backtest report
references this artifact. Its `foundry_execute_count` counts replicas that reached
Foundry, not individual step calls. A single successful replica can pass its trajectory to
the existing evaluator. For K > 1, results are stored per replica, and the
backtest explicitly records that no supported multi-run projection exists and
uses a naive diagnostic fallback; it does not average replicas into a scalar or
replicate one scalar across the horizon.

The opt-in `params.backtest_native_forecast` path supports ordered model
trajectories. It requires selected source, candidate, Trinity and registry
views, explicit prefix-only binding rules, registered target slots and units, and
matching source coordinates. Supplied outcomes must equal the withheld target
values in that selected source. It derives a Trinity bound to the historical
prefix and executes each future step through the configured Foundry port. The
trajectory and report link the selected execution inputs, results and state
snapshots, and the report records the distinct number of native step calls.
`load_native_forecast` recomputes the prefix, initial materialization,
selected execution basis, delta application, predecessor states and slot values; the opt-in
`load_native_backtest_report` also verifies report predictions and withheld values.
The public `load_backtest_report_for_consumption` admits legacy reports through
the IR owner and routes native reports through this verification. The low-level
IR report loader refuses a native report; its explicitly named candidate reader
only admits the typed bytes for subsequent verification. The decision-packet
reader uses the guarded loader. Calibration validation refuses native plans
before its scoring pipeline, and Runtime predictive calibration continues to
refuse native reports at the IR boundary. Native calibration and interval
evidence are outside this replay's supported scope.
The backtest matrix retains the same selected native trajectory and cohort
edges as the ordinary producer. A native-containing kind remains a calibration
gap: neither the matrix nor the leaderboard supplies a composite promotion
score. The leaderboard resolves the selected report through its configured CAS
and reconciles the kind census, scores and gaps before using a Matrix result.
An absent store, unselected or unreadable report, or inconsistent Matrix result
cannot supply a composite or promotion eligibility. A resolved, consistent
legacy Matrix retains its arithmetic as candidate diagnostic only. Its report
rows are not independently reconciled to a persisted forecast and holdout
source; Matrix and leaderboard carry `backtest_matrix_source_not_established`,
and C5b cannot promote until that producer and reconciliation path exists.
The shared trust projection withholds eligibility, score and grade as
`not_established` even when the report's exact-zero arithmetic reconciles;
that internal calculation does not establish source authority. New Matrix
reports and fresh reads of historical Matrix reports withhold trust markers;
the explicit raw candidate reader can still expose the stored historical bytes.
The backtest CLI projects the same limited trust status rather than printing
stored report-internal trust scores.
C5b records missing source verification as a low-confidence opportunity,
while an observed governance, adversarial or critical stress failure remains
a failure lesson.
Unbound leaderboard ranking cannot retain an input composite; callers may pass
the corresponding Matrix by entry ID for a fresh diagnostic recomputation.
Every Scientist cohort produced by the Matrix receives an exact selected profile, including
legacy cohorts; the ordinary legacy-only backtest producer keeps its existing
profile behavior and withholds trust without a reconciled source. Historical
raw candidate bytes may retain report-internal trust markers; those markers do
not establish the original forecast/holdout source binding.
The bounded coverage inspector marks reports as not measured when their rows
cannot be reconciled to selected forecast and holdout sources. It also does not
verify cohort semantics; the raw report remains available for technical inspection.
For multiple native replicas, the selected historical plan fixes the requested
cohort size, and each replica has a separate run and seed. Only a complete
cohort projects a pointwise arithmetic mean; the reader reopens every selected
request, trajectory, workflow and shared input basis before recomputing it.
This is an average of the retained simulations, not a prediction interval or
an assertion of independent draws. A failed multi-replica cohort remains
unavailable with its full denominator and retained trajectories; survivors are
not averaged. A failed selected native execution is unavailable rather than a
substituted forecast. If the
simulation node succeeds but the surrounding workflow later fails, the report
retains its verified values as `scientist_candidate`, records the actual failed
workflow and replica count, and stays degraded and ineligible for trust. The
native report reader reopens the workflow and cohort before accepting that status.
The selected run manifest links the engine's finalization and run-specific
workflow specification to the report; the reader checks the complete node
census and terminal status against that selected specification.
For an unavailable request, the requested and started replica counts remain
marked `not_established`: even where a selected plan is retained, the original
producer input and attempted-start facts are not independently established.

These are predictive model outputs with no inferred intervals or trust authority.
Each step reinitializes Foundry with the same seed; the temporal stochastic law
and continuity of random state are not established by this route.
The source/model provenance, producer authenticity, external time meaning, observation independence,
calibration and causal validity remain unestablished by replay. In particular,
the supplied source and model may themselves contain information obtained after
the declared cutoff. The request and report carry these limitations explicitly.
A synthetic fixture demonstrates program behavior, not
production provenance or empirical calibration.

## Selected artifact profiles

`ForecastOwnerRequest` preserves the complete selected model and policy `ArtifactRefModel` when the caller supplies those typed refs, including `manifest_profile_sha256`. The owner resolves the requested manifest profile and records that exact profile in report lineage; same-ID sibling profiles are not substituted. The legacy scalar-ID form remains an explicitly unselected/default-manifest lookup and does not attest to an alternate profile.

### Dated issued-forecast replay

`polisyos scientist backtest --dated-replay SELECTION.json --cas-root CAS`
accepts a `DatedReplaySelection` with exact refs for one issued forecast, a
preselected prior observation used as the carry-forward baseline, and one
outcome revision. The three vintage artifacts retain their selected primary
release captures. The forecast cutoff precedes the target period end and
gates the issued forecast and baseline.
The evaluation cutoff separately gates the observed revision. Missing release
time withholds the affected calculation.

The report distinguishes an issued forecast from the reconstructed comparator
and records omitted branches and comparison limits. A new observed revision
produces its own result alongside the original selected report. The command
uses operator-normalized release times and checks the exact captured inputs.
Confirm the transcribed times and values against the named publishers. Use the
report for predictive comparison in the selected scope. Calibration, causal
assessment, and policy authorization use their respective evidence.

## Public API

- Forward-chaining CV and scalar bootstrap are public numerical helpers. A
  consumer can select a CV metric through `CVResult.metric_summary(name)`.
  It reports requested, evaluated, missing and invalid selected folds, with
  equal weight per evaluated fold. The original fold values remain available.
- Scalar bootstrap draws individual observations with replacement. Its
  intervals are conditional on exchangeability and describe the requested
  statistic. A caller declaration does not establish effective sample size
  or empirical coverage. Known temporal or clustered dependence is refused
  by this profile and needs a study-appropriate block or cluster method.
  The singleton standard-deviation result of zero is a numerical convention.
- `HistoricalValidationPlan`, `MaskingStrategy`, `PredictionSource`
- `BacktestOrchestrator`, `OutcomeMasker`, `PredictionEvaluator`, `TrustScorer`
- `run_phase_d4_challenge_suites(...)` and adversarial challenge models
- `evaluate_temporal_trajectory(...)`, `evaluate_temporal_safe_rejection(...)`,
  `build_temporal_backtest_report(...)`

Details: [Reference →](../../../../../docs/reference/scientist/index.md)

## Current state

- Last updated: 2026-10-09
- Python modules: 17
- Exports: 25
- Recent delta: the package now provides the upstream implementation for `BacktestMatrixRunner`
  in `scientist.governance`.
- `bootstrap_metric` and `bootstrap_scenario_metrics` validate a finite one-dimensional
  observation vector before constructing the RNG or evaluating a statistic. Named statistic
  identity is retained in the result; matrix flattening is refused because it would change the
  bootstrap sampling unit. The B175 falsifier and focused verification are recorded in the E02 S3
  empirical handoff.

## Predictive Calibration Owner Facade\n\nThe package root lazily exports `ForecastOwner` and its typed request/result contracts: `ForecastOwnerRequest`, `ForecastOwnerResult`, `CalibrationRuleBinding`, `ForecastMethodParams`, `ForecastTemporalRoles`, and `TrainHoldoutSplit`. `run_forecast_owner` delegates to the same owner class. The evidence is predictive-only and bridge-pending; it does not establish causal-effect authority, treatment assignment, or S10 promotion.

## Selected EMP-01 forecast member

When Runtime supplies a selected profile, `ForecastOwnerRequest` carries the
typed Core `ForecastProfileMemberV1` receipt with the exact profile, activated
projection, observed snapshot/data references, metric, unit, ordered periods,
and observed-series digest. The owner checks the receipt against the resolved
observed bytes and preserves the profile/member edges in the uncertainty bundle
and report. Scientist does not load or interpret Data Forge projection
internals. The receipt remains predictive-only: population scope, completeness,
source relation, source time/currentness, treatment assignment, and causal
calibration remain not established.


## Phase D.4 case replay and current selected roster

`phase_d4_source` owns deterministic replay of Phase D.4 challenge suites from selected
persisted inputs. Its versioned `PhaseD4ReplaySource` records run, loop, candidate, the exact
selected `policy_selection` evaluation, and only the allowlisted parameters and artifact refs
consumed by the canonical suite evaluator. The owner verifies candidate and selection lineage
before persisting those refs as direct input edges.

The runtime resolves the current rotating-evaluation refs from the run's benchmark registry.
`PhaseD4SuiteRoster` reloads every selected ref from CAS, derives D.4 membership from the typed
replay-source edge, and binds each suite and version to the exact evaluation and replay-source
profiles, candidate, run, loop, and selection evaluation. D.4 suite order is canonicalized by
suite ID. A missing roster is not an empty roster; only an explicit selected ref list can
establish that no D.4 suite is in the current rotation.

Report composition replaces older D.4 components by their typed suite/evaluation bindings,
not component or source display IDs. The fresh score resolver, Level5 consumer, and promotion
bundle consumer each recompute the roster from their own selected refs and compare it with the
report's direct selected-evaluation edges. A missing, duplicate, stale, or extra suite source
cannot produce an available recomputed score. Non-D.4 finite evidence remains independently
resolvable; a D.4 component without the selected roster remains limited.

Legacy schema 1.1 D.4 bases remain aggregate diagnostics. Without a selected replay source they
do not establish per-case truth and cannot produce an available protected score or
`robust=true`, regardless of component or source label. Historical artifacts are not rewritten.

Replay checks consistency against selected persisted inputs. It does not establish external
empirical truth, calibration authority, selection authority, source currentness, or full Stage
execution. The source, roster, and consumer changes are candidate-only at this frame; adoption
and runtime verification remain pending. Focused test targets are
`tests/unit/scientist/search/test_phase_d4_runtime_integration.py`,
`tests/unit/scientist/search/test_phase_d4_challenge_suites.py`, and
`tests/unit/scientist/nodes/builtins/decide/test_policy_blueprint_runtime_benchmarks.py`.
