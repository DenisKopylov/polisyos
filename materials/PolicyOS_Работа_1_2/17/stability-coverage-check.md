# Bootstrap stability coverage

Local change record for the resampling coverage control in PolicyOS. This file records targeted checks only; no cloud run was performed.

## Behavior

- Each new hypothesis summary records requested, actual discovery-run, completed, and unusable resample counts with exact failure-reason totals.
- Query analysis records its own denominator, completion counts, failure reasons, and the number of resamples that produced an adjustment set.
- Coverage is `complete`, `incomplete`, or `not_established`. Historical summaries with a mean but no denominator remain readable and are not treated as complete.
- Aggregation excludes conditional edge frequencies from confidence when coverage is incomplete or unknown and reports the coverage state. Utility ranking uses edge and adjustment-set stability only when each metric has full coverage; otherwise it uses a neutral score and retains a diagnostic. Active planning treats unknown edge stability as neutral.
- Stability and edge-matrix schemas are versioned `1.1`; source replay binds to those current versions.

## Verification

Branch: `codex/policyos-unified`; HEAD observed after checks: `4d808502c55091d00fd43463746c10b03b613b13`. The working tree also contains local changes, so this is not a commit-bound receipt.

- Ruff check on changed discovery source and test paths plus the source-replay consumer: passed.
- Focused unit selection across `test_stability.py`, `test_aggregator.py`, `test_utility_judge.py`, `test_active.py`, `test_output.py`, and `test_workers.py`: **53 passed**. Pytest emitted one environment warning for the unrecognized `cache_dir` option.
- Source-replay integration `test_actual_discovery_producer_source_chain_is_recomputed_by_fresh_consumer`: **1 passed**. Pytest also emitted environment deprecation warnings from OpenTelemetry and Torch.

## Limits

No full backend suite was run. Results do not establish performance or cloud behavior. Free disk at closeout was about 12.4 GiB.
