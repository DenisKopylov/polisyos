# Lee consumer patch: focused verification plan

Run only after the long source-pinned jobs finish and the coordinator applies the candidate.

1. `tests/unit/foundry/methods/catalog/causal/test_bounds_engine.py`
   - Missing, non-finite, reversed, or malformed interval and missing/mismatched estimand, direction, or assumptions produce an unavailable warning and no numeric fallback.
   - Valid Lee output is tagged `ate_always_selected`; its UI has no invented confidence level.
   - A fake Lee interval does not enter the ATE intersection, ATE width ranking, consensus, or certified-tightening class; it remains visible in method summaries.
2. `tests/unit/ir/analytics/test_bounds_report.py`
   - A narrow `ate_always_selected` interval cannot change an ATE report's tightest method or intersection.
   - A mismatched single-result bundle has no ATE headline bounds but retains the tagged method summary and warning.
   - Legacy untyped same-report results still round-trip and preserve existing behavior.
3. `tests/unit/ir/test_partial_identification.py` and transport/measurement-error projection tests
   - Optional confidence serializes as null only where the method has not established that score; existing non-null confidence payloads remain unchanged.
   - Bounds bundle projection keeps each summary's target estimand and only aggregates comparable results.
4. After focused tests, run Ruff on changed source/tests and the generated/runtime contract check if `PartialIdentificationResult` is on the public ABI. Do not run a broad suite unless the final source diff expands the consumer surface.

Review the UI/API serialization of `confidence_semantics` and nullable `confidence` before release. No cloud run is part of this check.
