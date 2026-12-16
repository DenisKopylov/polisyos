# Common Migrations (`polisyos.common.migrations`)

`polisyos.common.migrations` owns the neutral local migration registry and
shared traversal. The `dataset_manifest` schema and converter are owned by
Fabric identity. Common defines no `dataset_manifest` callback and registers no
fallback edge. Its deprecated `MANIFEST_CURRENT_VERSION` export remains only for
legacy imports.

## Role in System

- **Depends on:** the local migration registry and artifact-specific migration handlers.
- **Used by:** migration tooling that applies owner-selected version edges.
- **Boundary function:** provides shared traversal without importing artifact owners.

## Key Concepts

- **Registry** - migrations are registered per artifact and chained by version.
- **Executor** - `migrate_artifact()` applies a selected chain to a target version.
  An optional `selected_edges` mapping supplies per-call version edges without
  changing the global registry. Calls without a selected or registered edge fail
  closed.
- **Manifest routing** - only `polisyos.fabric.identity.migrations` defines the
  `dataset_manifest` converter. The operational CLI resolves that callable from
  its contract and passes it through `selected_edges`; Common has no parallel
  callback or implicit fallback.

## Public API

- `register_migration`
- `migrate_artifact`
- `LinearMigrationProfile` and `run_linear_migration` expose the shared traversal
  objects used by artifact-specific migration owners such as IR.
- `MANIFEST_CURRENT_VERSION` remains as a deprecated compatibility constant; it
  does not register or select a migration.

## Fabric-owned manifest route

The supported conversion edge remains `0.9 -> 1.0`.

| Import or action | Effect |
| --- | --- |
| `polisyos.common.migrations` | Loads the neutral engine; does not import Fabric or register `dataset_manifest`. |
| `polisyos.common.migrations.manifest` | Re-exports only the deprecated version constant; defines no converter and has no registration side effect. |
| `polisyos.fabric.identity.migrations` | Defines the owner converter and explicit registration function; importing it alone does not register the edge. |
| `polisyos.fabric.identity.migrations.register_manifest_migration()` | Explicitly installs the Fabric-owned converter in Common's generic registry. |
| Operational artifact CLI | Resolves the contract-bound Fabric callable and supplies it per call through `selected_edges`; it does not mutate the process-global registry. |

[MIG-04 tests](../../../../tests/unit/remediation/test_mig_04.py) exercise
both fresh-process import orders, prove that neither import order creates a
fallback, and verify that explicit Fabric registration installs the sole edge.
The converter retains the finite rename behavior: equal or conflicting aliases,
unknown nested content, and missing fields remain visible; no provenance or
timestamps are fabricated. The Common engine copies caller data and stamps the
selected target version.

This evidence covers the named modules and supplied synthetic cases, not all
external import strings or historical production manifests. The complete
historical corpus and non-editable installed-package behavior remain
unqualified. See [release bindings and windows](../../../../tools/ops_runners/migrations/README.md)
and [callback configuration boundary](../../ir/migrations/README.md).

## Current State

- The supported format conversion is the Fabric-owned `dataset_manifest` `0.9 -> 1.0` edge.
- Common has no default manifest migration or alternate callback.
- The package does not export `POLICY_IR_CURRENT_VERSION`; IR migrations remain owned by `polisyos.ir.migrations`.
