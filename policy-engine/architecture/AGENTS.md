# Architecture Instructions

Scope: `policy-engine/architecture/`. Follow the [architecture owner map](README.md)
and [taxonomy index](index.toml) before changing governed files.

- For a gate definition, use the [gate directory and index](gates/README.md).
  Put the gate source under `gates/` and register it in `gates/index.toml`.
  Run `uv run pytest tests/repo_quality/architecture/test_architecture_taxonomy_closure.py -q`
  from `policy-engine/` to verify gate placement and index closure.
- For public-surface snapshots, use the [contract and writer](public_surface/README.md)
  and the [generated artifact lifecycle](../docs/reference/generated-artifacts.md).
  Run `uv run polisyos-tools architecture guardrails check` from `policy-engine/`
  after a public-surface or generated-artifact manifest change.
