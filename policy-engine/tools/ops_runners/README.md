# Operations Runners

- Owner: team-ops
- Purpose: executable operations tasks for release, migration, reporting, runtime cleanup, and data acquisition workflows.
- Allowed contents: owned operational runners, report generators, migration helpers, and command-specific fixtures or docs.
- Local verification: `uv run python tools/ops_runners/reports/dead_overrides.py --json-output _build/.tmp/wave7-closeout/dead-overrides.json`
- The dead-override report resolves Ruff per-file matchers from the active caller root
  recorded in `configs.ruff_project_root`. Product discovery and explicit product calls
  use `ruff.toml` with the root-colocated `ruff.generated.toml`; workspace-root calls use
  the manifest-declared workspace config and prefix. Workspace paths are normalized to
  product-root paths before existence and metadata checks. Missing or malformed configs
  produce `status = failed` and a non-zero exit, never a zero-selector report.
- Maintenance: production-impacting runners must document inputs and outputs; retired ops scripts belong in `tools/archive` or are removed.

## Local JSON inputs for policy commands

Package and lifecycle reviews, native policy routes, design search, candidate
generation, feedback, target, stress, scale, model comparisons, measured search,
and current, historical and value comparisons select one profile per invocation.
Trust files and references, including conditional model readback, use the control
limits. Direct and conditional requests use the data limits. A subsequent
invocation reopens the selected profile. Replacing the file between two reads
in the same invocation cannot raise or lower the selected limits.

The same reader handles single-draw binding references as controls and N5
actions as data. Sensitivity, stress, burn-in and calibration inputs may include
whole datasets. They use the data profile, as do reflection replay cases.

The default control profile is 128 KiB, depth 64, and
20,000 JSON elements. The default business-data profile is 32 MiB, depth
128, and 1,000,000 JSON elements.
An operator can select larger or smaller finite values with
`--local-json-input-limits PATH`. The following example shows the file format.

```json
{
  "schema_version": "polisyos.cli_local_json_input_limits.v1",
  "control": {
    "max_bytes": 131072,
    "max_depth": 64,
    "max_elements": 20000,
    "max_manifest_bytes": 131072
  },
  "data": {
    "max_bytes": 33554432,
    "max_depth": 128,
    "max_elements": 1000000,
    "max_manifest_bytes": 131072
  }
}
```

The profile file itself is a control file admitted under the default control
profile. Local readers open only regular files, read at most the selected byte
limit plus one, and enforce JSON depth and element bounds before JSON or
Pydantic parsing. Request and portfolio files use the data profile. Trust,
reference, and resource-profile files use the control profile. A refusal
occurs before a request is parsed or executed. These limits apply to local CLI
JSON only. `--read-limits` and other Core JSON profiles continue to bound
selected CAS artifacts independently.

## Candidate native policy routes

The `polisyos scientist` commands below operate on a local CAS selected with
`--cas-root`. Each requires `--read-limits` containing a `CoreJsonReadLimits`
object. A caller-supplied `--trust` file containing `PolicyPackageTrust` is required
for producing pages and for route or reconciliation operations. A candidate page
can be read without applying trust.
All four fields of
the limits object must be selected by the operator. The following small profile
is an example and may be adjusted for the selected artifact and machine.

```json
{"max_bytes": 131072, "max_depth": 64, "max_elements": 20000, "max_manifest_bytes": 131072}
```

- `route-native-policy` accepts `--request` with a `NativePolicyRouteRequest`,
  or `--read` with the exact selected route reference. A real single-intervention
  native trial takes the single branch. A policy with two or more enabled
  interventions requires a matching package request. The JSON result exposes
  the saved route reference and preserves the native and package statuses separately.
- `native-package-sweep-page` accepts `--request` with a
  `NativePackageSweepPageRequest`, or `--read` with an exact page reference.
  Each page names its candidate rows, selected search profile, coverage boundary,
  and continuation. It preserves each native joint observation, including limited
  and blocked outcomes. A page read applies
  no trust and does not establish verified evaluations.
- `reconcile-native-package-sweep` accepts `--request` with a
  `NativePackageSweepReconcileRequest`, or `--read` with an exact sweep receipt.
  Its reader reconciles the selected pages with current native package facts and
  reports outcomes by status, distinguishes the empty baseline from nonempty
  candidates, and reports the highest observed service-slot count among
  admissible nonempty candidates. It separately reports the selected-space
  boundary and native-search accounting.

When a selected subset has not been calculated, the same page command emits a
partial page with `observation = unresolved` and no service-slot value. Its
continuation starts at the next subset; reconciliation preserves measured rows
and unresolved rows separately and reports the ranking as not established.
Producing or reconciling such a page requires `--partial-page-limit` and
`--partial-inspection-limit`, each with an independently executor-selected
`ResolvedLimit`. Their operation/unit pairs are
`native_package_partial_candidate_page`/`candidate_rows` and
`native_package_partial_subset_inspection`/`subsets`. Reconciliation also
requires `--partial-replay-limit` with operation/unit
`native_package_partial_replay`/`subsets`, bounding the sum of replayed subsets
and, because every page contains at least one, the number of pages. Replay
compares the saved decisions with the executor's selected profiles. This is a
consumer-asserted operating budget, not independent infrastructure evidence.
Reading the package to determine whether partial paging is needed and nested
source admission remain outside these page and replay budgets.
This native sweep currently uses the inline portfolio roster and explicitly
refuses rosters above its owner-defined capacity. The reference-based portfolio
form exists separately and is not yet wired into this native sweep.

For a repeat read, save the returned `result_ref` or `page_ref` object as JSON
and pass its file with `--read`. Changing capacity, selected measures, or the
trusted composition or direct-read limit creates a new basis and cannot reuse an
old continuation. Direct-read limits bound an individual composition JSON read;
they do not establish a bound for nested source admission or total memory.
When supplied, trust origins remain `consumer_asserted`. These commands produce
candidate evidence. Source-use rights,
independent capacity, continuous currentness, and publication authority require
their own governed consumers.
