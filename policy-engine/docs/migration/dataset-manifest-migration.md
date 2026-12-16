# Dataset manifest migration

The `DatasetManifest` schema and its historical `0.9` to `1.0` converter are
owned by Fabric identity at
`polisyos.fabric.identity.migrations.migrate_manifest_0_9_to_1_0`.

The converter is a format-only operation:

- `datasetName` and `rawHash` are renamed only when their snake-case aliases
  are absent;
- unknown fields and absent fields remain observable;
- equal or conflicting duplicate aliases are not silently resolved;
- no missing `raw_hash`, `created_at`, provenance, or admission fact is
  fabricated.

The generic Common migration engine remains Fabric-neutral and has no default
`dataset_manifest` edge. The canonical CLI resolves the Fabric converter from
the migration contract and supplies it through the per-call `selected_edges`
argument. This leaves the process-global Common registry unchanged. Other
compositions may explicitly call Fabric's `register_manifest_migration()`;
merely importing Common or Fabric does not register a route. The legacy
`polisyos.common.migrations.manifest` module re-exports only the deprecated
version constant and contains no callback or fallback.

This package characterizes the supported legacy profile and registration
paths. It does not establish that every historical `0.9` payload satisfies
the current `DatasetManifest` DTO or that its raw content has been verified;
those are separate validation and provenance decisions.
