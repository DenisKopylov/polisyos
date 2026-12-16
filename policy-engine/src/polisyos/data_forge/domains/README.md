# Data Forge Domains (`polisyos.data_forge.domains`)

Owner: `team-data-forge`
Last updated: 2026-05-05

## Purpose

`polisyos.data_forge.domains` hosts builtin Data Forge domain packages for
academic, catalog, legal, and Ukraine data build pipelines.

## Public API

The runtime import surface is `polisyos.data_forge.read_api`. Domain packages
remain implementation owners; runtime consumers use the Legal material owner
only through `read_api.legal`, where it resolves the source-pinned local model
and exposes an owner-issued checked handle. That controlled profile does not
establish production source selection or authority.

Ukraine's historical build-time domain exports remain available through
`polisyos.data_forge.domains.ukraine`; the compatibility package resolves
them lazily to their existing provider modules. Importing
`polisyos.data_forge.read_api.ukraine` therefore does not initialize the
demography source-inventory pipeline. The canonical runtime interface
remains `polisyos.data_forge.read_api.ukraine`.

## Internal Layout

Ukraine adapters and builders share `ukraine/identity.py`. A registered agent
reference or a unique key in a declared registry namespace can bind a record.
A bare endpoint without a declared namespace stays unresolved. Name matches
and manual seeds remain candidates, with no right to select a beneficiary.

The legal domain's `legal/source_relation.py` owner verifies a signed reviewer
attestation against a selected Fabric document representation, its exact source
version, publisher endpoint, source-use grant, and quoted text. Its receipt supports
the selected source text in the declared local profile. It does not establish a
complete legal claim, legal effect, institutional authority, or publication
permission. Runtime consumers reach the refusal and disposition contracts through
`polisyos.data_forge.read_api.legal`. The local verification command is
`uv run polisyos lex verify-source-relation`; request mode uses `--request`,
`--cas-root`, and `--trust`, and readback mode uses `--read` with the same CAS and
trust profile.

| Path | Role |
| --- | --- |
| `academic/` | Academic literature and knowledge build pipelines. |
| `catalog/` | Source catalog build, curation, and registry materialization. |
| `legal/` | Legal corpus extraction and normalization. |
| `ukraine/` | Ukraine data domain build surfaces. |

The internal catalog resource owner `catalog/_resources.py` resolves the four
curated defaults authored under `data/dataset_catalog`. Source checkouts retain
those original paths; unpacked installations use exact Hatch projections in the
private catalog `_resources/` directory. Raw observations and mutable batch
outputs remain external. The nested runtime function
`polisyos.data_forge.read_api.catalog.catalog_default_resource_path` is an additive
`public_experimental` facade contract: one canonical function, four allowed names,
a durable `Path`, and `ValueError` for other names. Explicit loader paths still
override defaults; the provider remains internal and no root export is added.
See [catalog defaults](../../../../docs/reference/data-forge/catalog-default-resources.md).

## Extension Points

External domains use the `polisyos.data_forge_domains` entry-point group and
must ship a small offline materialization smoke test.

## Tests

Use `tests/unit/data_forge/` and domain-local test subtrees under that root.

## Operability Links

- `docs/reference/fabric/source-platform.md`
- `docs/reference/fabric/product-api-integration.md`
- `architecture/extension_points.toml`

## Known Shims/Deprecations

Domain package moves or source registry changes require migration notes and
fixture compatibility tests before old paths are removed.
