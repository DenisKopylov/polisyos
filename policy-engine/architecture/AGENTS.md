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

## Measurement rules for architecture

Write or update repository documentation in English, following the
[documentation language policy](../docs/reference/documentation-language.md).

Before adding or changing a checker, diagnostic, audit or absence verdict, follow
[Authoring repository measurement instruments](../docs/how-to/author-measurement-instruments.md).
Actual inputs, selection limits and named unresolved boundaries travel with the
verdict. Prove the original failure and the outside-selector counterexample through
the real caller. Register readers tokenize cells before assigning column roles.
