# Best-In-Class Benchmarking Record

Owner: `@runtime-owners`
Source of truth: `src/polisyos/runtime/quality/policy_benchmarking.py`, `src/polisyos/runtime/quality/policy_design_case.py`, and `tests/unit/runtime/quality/test_policy_benchmarking.py`

`policyos.runtime.policy_design_case.best_in_class_benchmarking.v1` is the Wave 31
Policy Design Case record that makes "best in class" claims falsifiable.

The record is a runtime quality evidence contract, not dashboard copy. A passing record
must bind the relevant claim ids to benchmark evidence for:

- external audit pass rate;
- human-team benchmark;
- reversal rate;
- retraction rate;
- calibration error;
- claim substantiation rate;
- triangulation coverage;
- operator time-to-root-cause.

Each metric carries an observed value, target value, direction, sample size,
runtime evidence ref, and runtime event ref. The record also consumes previous
Wave 30 run-cost and proportionality evidence through `run_cost_ledger_refs` and
`proportionality_evidence_refs`.

To satisfy the scorecard, `run_cost_ledger_artifact_refs` must carry the exact
selected CAS view for every declared run-cost ledger. Wave 30 V2 binds each
field to selected inputs and recomputes values from their current bytes. It also
binds the explicit terminal attempt to the ControlJob event, completion outbox,
effective profile, and indexed run. A current consumer must re-resolve that
owner source; the run id does not establish attempt or completion. V1 ledgers
remain readable as `historical_unverified` and cannot satisfy a claim. The older
string-only `run_cost_ledger_refs` field remains a locator; it does not establish
the selected view or satisfy closeout by itself.

For a serious canary, Wave 30 projects a runtime ledger only when the current
terminal attempt source, typed selected refs, explicit runtime event ref, and
observations and budgets for every required cost field are available. The runtime
producer and cold reader both recompute the ledger from selected source payloads.
Missing refs, measurements, a mismatched value, or a different terminal attempt
produce a blocking reason. An inline ledger row is accepted only when it matches
the selected persisted ledger artifact after a cold read. The scorecard exposes the selected ledger view at
`run_cost_proportionality_ledger_artifact_ref` and its content ID in `evidence_refs`.
Removing an input artifact causes the Wave 31 consumer to refuse the cost claim.

Scorecard gate:

- `policy_design_wave31_best_in_class_benchmarking`

Primary validator:

- `polisyos.runtime.quality.policy_benchmarking.validate_policy_benchmarking_record`

Negative control:

- best-in-class final major claims without a validated benchmarking record fail
  with `policy_design_best_in_class_benchmarking_record_missing`.
- a record without exact selected cost refs, with mismatched ledger identity, or
  with a missing cost source cannot satisfy the claim.

The record and scorecard gate do not independently establish the truth of
benchmark inputs or authorize publication. Evidence provenance and any
publication decision remain with their respective owners.
