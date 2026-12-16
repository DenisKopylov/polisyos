# Migration test inputs (08.13)

`team-quality` maintains the fixtures. Fabric, Runtime, IR and Platform own their respective converters.

All inputs here are repository-owner-authorized synthetic examples for local migration tests. The repository license reserves all rights. This manifest grants no third-party data rights. Inputs are not client data, production sources, or benchmark substitutes. Static hand-authored inputs use `not_applicable_static_or_deterministic` as their seed record. Population and estimand are intentionally absent because these exact-format fixtures do not assert population portability.

`manifest.json` binds each input and independent golden by SHA-256, schema pair, rule version when published, owner, purpose, use restrictions, and fixture identity. The six-status capture is a working example. An independent author constructed the blind pair from the legacy request framing after the converter was written, without consulting the converter or the working examples. Both files are now visible for regression testing.

The canonical current Policy IR input reuses `_canonical_trinity_payload()` from `tests/unit/remediation/test_mig_05.py`; its function source hash is bound in the manifest. Data Forge currently has no default registered edges; a fresh graph must refuse an absent path. The database example pins the logical rows, column types and expected key of a small local table. The case uses a fixed tenant and a private disposable database. Its test schema describes only this example. Database files contain engine metadata, so the reproducible digest covers the ordered rows.

See `tests/unit/remediation/test_migration_fixture_manifest.py` and the existing `tests/unit/remediation/test_mig_04.py`, `test_mig_05.py`, `test_migration_run_manifest_consumers.py`, and `tests/unit/fabric/data_plane/test_record_replay.py`. The expected JSON records are hand-authored compatibility oracles; never regenerate them from the converter under test.
