# Release Fragments

PolicyOS release notes are drafted from structured TOML fragments under
`release-fragments/unreleased/` while changes are still landing.

Before a release tag is cut, commit the selected entries under
`release-fragments/unreleased/` with the versioned source. The release prepare
job binds those committed bytes to the triggering tag, freezes them under
`_build/release-fragments/<version>/`, and uploads the snapshot through the
workflow's pinned artifact handoff. Notes and operability consumers download
the same snapshot and verify its file count and SHA-256 before reading it.
The notes job binds its rendered Markdown bytes to a SHA-256 output, and the
publisher checks the downloaded notes against it before creating the release.
Future tags therefore use only the entries committed at their selected source
revision.

Each fragment becomes part of the published GitHub release notes and should stay
human-readable. These fields are required at the TOML root, as declared by
`ops/release/release-fragment-policy.toml`:

- `id`: stable fragment id, usually date plus short slug
- `title`: short label for the change
- `type`: one of `added`, `changed`, `deprecated`, `removed`, `fixed`, `security`
- `owner`: team that currently owns the release note
- `summary`: one concise sentence that will become the bullet body
- `evidence`: reviewed docs, tests, manifests, or reports that support the note

The `id`, `title`, `owner`, and `summary` values must be non-empty strings.
`evidence` must be a non-empty list of non-empty evidence references. `type` is
validated against the release policy and must be supported by the release-note
renderer. Nested tables do not replace any of these root-level fields.

Optional but strongly encouraged fields:

- `component`: subsystem or surface (`platform`, `runtime-dashboard`, `schemas`, ...)
- `compatibility`: compatibility note if operators or consumers must care
- `change_class`: optional legacy descriptive prose rendered in the `Change Classes` section; it is not enum-validated and does not drive compatibility gates. Put machine-readable compatibility claims in `[[compatibility_change]].change_class` instead.
- `surface_classification`: supported-surface impact in the format `public_stable: polisyos.runtime` / `public_experimental: polisyos.scholar` / `internal: internal-only` when the change touches a classified package surface
- `migration`: migration guidance if rollout steps are needed
- `api`: schema/runtime/API surface note
- `limitations`: known limitation that should ship with the release notes
- `generated_client_compatibility`: `not_applicable`, `declared_compatible`,
  `requires_regeneration`, or `breaking_requires_consumer_action`; every supplied
  value must match the policy enum, and schema/OpenAPI or JS package compatibility
  entries must use a value other than `not_applicable`
- `public_surface_inventory_reviewed`: optional TOML boolean at the fragment root
  or in a structured compatibility change; when supplied it must be `true` or
  `false`, and a `python-public-api` change requires an actual boolean `true` at
  either scope. The marker is consumer-asserted: this checker does not authenticate
  reviewer identity or independently establish that the inventory was reviewed.
- `migration_docs` / `runbook_docs`: repo-relative paths that must exist before
  the release candidate is promoted

Structured compatibility changes use repeated `[[compatibility_change]]` tables.
Each entry must include `id`, `change_class`, `impact`, `surface`, `owner`,
`version_owner`, `deprecation_window`, and `release_note`. Use these records for
breaking, deprecation, migration, generated-client, or public-surface promises so
release notes can render a machine-readable compatibility section.

For the structured field, the complete accepted value set comes from the compatibility-release gate in
`architecture/gates/compatibility_release.toml`. The six versioned compatibility categories and their labels
are owned by `architecture/extension_points.toml`; their `release_fragment_change_class` values are the
category-to-fragment mapping below. The gate also admits values outside that six-category map; those are listed
separately. Only `[[compatibility_change]].change_class` is checked against the gate enum. The top-level
`change_class` remains legacy descriptive prose as noted above.

<!-- compatibility-class-registry:start -->
~~~toml
allowed_structured_change_classes = [
  "python-public-api",
  "schema-openapi-abi",
  "extension-plugin-abi",
  "runtime-state-format",
  "persisted-artifact-format",
  "js-package-api",
  "tooling",
  "shim_sunset",
  "internal",
]

gate_only_structured_change_classes = [
  "internal",
  "shim_sunset",
  "tooling",
]

[[compatibility_category]]
id = "python_public_api"
label = "Python public API"
release_fragment_change_class = "python-public-api"

[[compatibility_category]]
id = "schema_openapi_abi"
label = "Schema/OpenAPI ABI"
release_fragment_change_class = "schema-openapi-abi"

[[compatibility_category]]
id = "extension_plugin_abi"
label = "Extension plugin ABI"
release_fragment_change_class = "extension-plugin-abi"

[[compatibility_category]]
id = "runtime_state_format"
label = "Runtime-state format"
release_fragment_change_class = "runtime-state-format"

[[compatibility_category]]
id = "persisted_artifact_format"
label = "Persisted artifact format"
release_fragment_change_class = "persisted-artifact-format"

[[compatibility_category]]
id = "js_package_api"
label = "JS package API"
release_fragment_change_class = "js-package-api"
~~~
<!-- compatibility-class-registry:end -->

Use `template.toml` as the starting point.

Release snapshots must cover `compatibility`, `migration`, `api`, and
`limitations` across the selected fragment set. User-visible compatibility changes should use `[[compatibility_change]]`
records when a machine-readable compatibility claim is needed. Their
`change_class` is checked against the compatibility-gate enum. The top-level
`change_class` remains legacy curated prose only; it is rendered for readers but
does not classify compatibility or satisfy a structured gate.

Release prep helper:

```bash
python3 policy-engine/tools/ops_runners/release/stage_release_snapshot.py \
  --version 0.1.0 \
  --source-dir policy-engine/release-fragments/unreleased \
  --release-root policy-engine/_build/release-fragments
```

This command is for local preview. CI stages the same committed inputs without
moving or overwriting source files.
