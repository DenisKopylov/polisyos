"""Build and admit pytest-owned Catalog inputs through the selected-source owner."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

from polisyos.core.contracts import CatalogRunProfile
from polisyos.runtime.quality.substrate_registry import (
    CatalogServingSourcePaths,
    CatalogServingSourceSelection,
    resolve_catalog_serving_source,
)


def admit_fixture_catalog_source(
    *,
    repo_root: Path,
    database_path: Path,
    catalog_run_profile: CatalogRunProfile = "preflight_core",
) -> CatalogServingSourcePaths:
    """Admit the actual existing fixture path without copying bytes or identities."""

    root = repo_root.resolve(strict=True)
    relative = database_path.absolute().relative_to(repo_root.absolute())
    snapshot = root
    if database_path.parent.name == "graph" and database_path.parent.parent.name == "datasets":
        snapshot = database_path.parents[2].resolve(strict=False)
        relative = Path("datasets/graph") / database_path.name
    selection = CatalogServingSourceSelection(
        snapshot_root=snapshot,
        database_relative_path=relative,
        catalog_run_profile=catalog_run_profile,
    )
    return resolve_catalog_serving_source(
        root, selection=selection, requested_profile=catalog_run_profile
    )


def _write_catalog_fixture_json(path: Path, payload: dict[str, object]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8")


def _write_fixture_database(
    path: Path,
    *,
    table_statements: tuple[tuple[str, str, str], ...],
    version_table: str,
    version_value: str,
) -> None:
    import duckdb

    path.parent.mkdir(parents=True, exist_ok=True)
    connection = duckdb.connect(str(path))
    try:
        for table_name, create_statement, insert_statement in table_statements:
            connection.execute(create_statement)
            if table_name == version_table:
                connection.execute(insert_statement, [version_value])
            else:
                connection.execute(insert_statement)
    finally:
        connection.close()


def _write_substrate_catalog_fixture(root: Path, *, include_graphs: bool = True) -> None:
    """Build synthetic registry inputs, optionally composing existing owner graphs.

    ``include_graphs=False`` emits the same L5/root/epoch/L6 fixture inputs;
    the caller supplies its already-produced real L1/L2/L3 graph inputs.
    """

    production_data = root / "production_data"
    manifest_path = production_data / "manifest.json"
    l5_dir = (
        production_data
        / "canonical/local_data_20260501/ukraine_server_support_20260410"
        / "runtime_calibration_internals/calibration/d2"
    )
    schema_v1 = {
        "schema_regime_id": "ukraine_schema_v1",
        "source_version": "fixture-v1",
        "effective_start": "2020-01-01",
        "effective_end": None,
        "boundary_buffer_periods": 0,
    }
    schema_v2 = {
        "schema_regime_id": "ukraine_schema_v2",
        "source_version": "fixture-v2",
        "effective_start": "2023-01-01",
        "effective_end": None,
        "boundary_buffer_periods": 0,
    }
    scope_identity_ref = "sha256:" + hashlib.sha256(b"unit fixture scope").hexdigest()
    relation_ref = "sha256:" + hashlib.sha256(b"unit fixture relation").hexdigest()
    relations = [
        {
            "schema_regime_id": regime["schema_regime_id"],
            "scope_identity_refs": [scope_identity_ref],
            "relation_provenance_ref": {
                "artifact_id": relation_ref,
                "kind": "l5.schema_regime_scope_relation",
                "media_type": "application/json",
            },
            "visibility_knowledge_from": "2020-01-01T00:00:00Z",
            "purpose_admission_from": "2020-01-01T00:00:00Z",
        }
        for regime in (schema_v1, schema_v2)
    ]
    trust_tiers = {
        "administrative_noisy": {
            "tier": "administrative_noisy",
            "trust_cap": 0.10,
            "trust_multiplier": 0.50,
            "min_coverage": 0.0,
            "max_coverage": 0.10,
        },
        "weak_anchor": {
            "tier": "weak_anchor",
            "trust_cap": 0.25,
            "trust_multiplier": 0.60,
            "min_coverage": 0.10,
            "max_coverage": 0.39,
        },
        "derived_proxy": {
            "tier": "derived_proxy",
            "trust_cap": 0.50,
            "trust_multiplier": 0.75,
            "min_coverage": 0.30,
            "max_coverage": 0.59,
        },
        "authoritative_partial_coverage": {
            "tier": "authoritative_partial_coverage",
            "trust_cap": 0.70,
            "trust_multiplier": 0.90,
            "min_coverage": 0.40,
            "max_coverage": 0.79,
        },
        "authoritative_high_coverage": {
            "tier": "authoritative_high_coverage",
            "trust_cap": 0.90,
            "trust_multiplier": 1.0,
            "min_coverage": 0.80,
            "max_coverage": 1.0,
        },
    }
    _write_catalog_fixture_json(
        l5_dir / "measurement_registry.json",
        {
            "coverage_rules": {
                "firm_fundamentals": 0.70,
                "household_distribution": 0.30,
                "distress_enforcement": 0.60,
            },
            "trust_tiers": trust_tiers,
            "proxy_mappings": {
                "household_distribution": {"proxy_source_id": "fixture:household_proxy"}
            },
        },
    )
    _write_catalog_fixture_json(
        l5_dir / "identification_mode_registry.json",
        {
            "firm_fundamentals": {"selected_mode": "partially_identified"},
            "household_distribution": {"selected_mode": "proxy_identified"},
            "distress_enforcement": {"selected_mode": "partially_identified"},
        },
    )
    _write_catalog_fixture_json(
        l5_dir / "schema_regime_registry.json",
        {"regimes": {"ukraine_schema_v1": schema_v1}},
    )
    _write_catalog_fixture_json(
        root / "architecture/policy_design_case/layer3_gy_l5_schema_regime_registry.json",
        {"regimes": {"ukraine_schema_v2": schema_v2}, "changepoints": []},
    )
    _write_catalog_fixture_json(
        root / "architecture/policy_design_case/layer3_gy_l5_schema_regime_scope_registry.json",
        {"relations": relations},
    )

    _write_catalog_fixture_json(
        manifest_path,
        {
            "bundles": {
                "datasets": {
                    "role": "dataset_catalog",
                    "path": "datasets_full_phase3full_20260327_183054",
                    "version_id": "unit-fixture-datasets-v1",
                    "readiness": "ready_with_partial_coverage",
                    "required_files": [],
                    "extra": {
                        "blocking_source_statuses": {},
                        "source_publish_blocking": {},
                    },
                },
                "scholar": {
                    "role": "academic_knowledge",
                    "path": "fixture_scholar",
                    "version_id": "unit-fixture-scholar-v1",
                    "readiness": "ready",
                    "required_files": [],
                },
                "legal": {
                    "role": "legal_knowledge",
                    "path": "fixture_legal",
                    "version_id": "unit-fixture-legal-v1",
                    "readiness": "ready",
                    "required_files": [],
                },
                "policy_context": {
                    "role": "domain_context",
                    "path": "fixture_policy_context",
                    "version_id": "unit-fixture-context-v1",
                    "readiness": "ready_with_partial_coverage",
                    "required_files": [],
                },
                "ukraine_simulation": {
                    "role": "simulation_bundle",
                    "path": "fixture_ukraine_simulation",
                    "version_id": "unit-fixture-simulation-v1",
                    "readiness": "ready",
                    "required_files": [],
                },
            }
        },
    )

    if include_graphs:
        import duckdb

        dcat_path = (
            production_data / "datasets_full_phase3full_20260327_183054/dataset_catalog.duckdb"
        )
        dcat_path.parent.mkdir(parents=True, exist_ok=True)
        connection = duckdb.connect(str(dcat_path))
        try:
            connection.execute(
                """
            CREATE TABLE ds_datasets (
                source VARCHAR,
                quality_execution_readiness_score DOUBLE,
                quality_description_score DOUBLE,
                quality_machine_readable_score DOUBLE,
                quality_parser_support_score DOUBLE,
                quality_freshness_score DOUBLE
            )
            """
            )
            connection.execute("CREATE TABLE ds_metric_bindings (source VARCHAR)")
            connection.executemany(
                "INSERT INTO ds_datasets VALUES (?, ?, ?, ?, ?, ?)",
                [
                    ("fixture_dataset_source", 0.16, 0.70, 0.80, 0.90, 0.60),
                    ("fixture_dataset_source", 0.40, 0.80, 0.85, 0.95, 0.70),
                ],
            )
            connection.execute(
                "INSERT INTO ds_metric_bindings VALUES (?)",
                ["fixture_dataset_source"],
            )
        finally:
            connection.close()

        l2_table_statements = (
            (
                "ac_parameter_estimates",
                "CREATE TABLE ac_parameter_estimates (fixture_row INTEGER)",
                "INSERT INTO ac_parameter_estimates VALUES (1)",
            ),
            (
                "ac_causal_claims",
                "CREATE TABLE ac_causal_claims (fixture_row INTEGER)",
                "INSERT INTO ac_causal_claims VALUES (1)",
            ),
            (
                "ac_skg_edges",
                "CREATE TABLE ac_skg_edges (fixture_row INTEGER)",
                "INSERT INTO ac_skg_edges VALUES (1)",
            ),
            (
                "ac_skg_transport_scores",
                "CREATE TABLE ac_skg_transport_scores (fixture_row INTEGER)",
                "INSERT INTO ac_skg_transport_scores VALUES (1)",
            ),
            (
                "ac_skg_contested_edges",
                "CREATE TABLE ac_skg_contested_edges (fixture_row INTEGER)",
                "INSERT INTO ac_skg_contested_edges VALUES (1)",
            ),
            (
                "ac_claim_adjudications",
                "CREATE TABLE ac_claim_adjudications (fixture_row INTEGER)",
                "INSERT INTO ac_claim_adjudications VALUES (1)",
            ),
            (
                "ac_skg_variables",
                "CREATE TABLE ac_skg_variables (fixture_row INTEGER)",
                "INSERT INTO ac_skg_variables VALUES (1)",
            ),
            (
                "ac_context_attributes",
                "CREATE TABLE ac_context_attributes (fixture_row INTEGER)",
                "INSERT INTO ac_context_attributes VALUES (1)",
            ),
            (
                "ac_simulation_parameters",
                "CREATE TABLE ac_simulation_parameters (fixture_row INTEGER)",
                "INSERT INTO ac_simulation_parameters VALUES (1)",
            ),
            (
                "ac_boundary_conditions",
                "CREATE TABLE ac_boundary_conditions (fixture_row INTEGER)",
                "INSERT INTO ac_boundary_conditions VALUES (1)",
            ),
            (
                "ac_skg_versions",
                "CREATE TABLE ac_skg_versions (version_id VARCHAR)",
                "INSERT INTO ac_skg_versions VALUES (?)",
            ),
        )
        _write_fixture_database(
            production_data
            / "policyos_academic_runtime_slim_20260411T112032Z/academic/graph/scholar_knowledge.duckdb",
            table_statements=l2_table_statements,
            version_table="ac_skg_versions",
            version_value="unit-fixture-scholar-v1",
        )
        l3_table_statements = (
            (
                "lex_provisions",
                "CREATE TABLE lex_provisions (fixture_row INTEGER)",
                "INSERT INTO lex_provisions VALUES (1)",
            ),
            (
                "lex_normative_ready_facts",
                "CREATE TABLE lex_normative_ready_facts (fixture_row INTEGER)",
                "INSERT INTO lex_normative_ready_facts VALUES (1)",
            ),
            (
                "lex_rule_thresholds",
                "CREATE TABLE lex_rule_thresholds (fixture_row INTEGER)",
                "INSERT INTO lex_rule_thresholds VALUES (1)",
            ),
            (
                "lex_rule_clauses",
                "CREATE TABLE lex_rule_clauses (fixture_row INTEGER)",
                "INSERT INTO lex_rule_clauses VALUES (1)",
            ),
            (
                "lex_amendments",
                "CREATE TABLE lex_amendments (effective_from VARCHAR)",
                "INSERT INTO lex_amendments VALUES (?)",
            ),
            (
                "lex_entities",
                "CREATE TABLE lex_entities (fixture_row INTEGER)",
                "INSERT INTO lex_entities VALUES (1)",
            ),
            (
                "lex_doc_domains",
                "CREATE TABLE lex_doc_domains (fixture_row INTEGER)",
                "INSERT INTO lex_doc_domains VALUES (1)",
            ),
            (
                "lex_temporal_audit",
                "CREATE TABLE lex_temporal_audit (fixture_row INTEGER)",
                "INSERT INTO lex_temporal_audit VALUES (1)",
            ),
        )
        _write_fixture_database(
            production_data
            / "lex/lex-amendment-only-optimized-20260501-v3/finalize/lex_knowledge_graph.duckdb",
            table_statements=l3_table_statements,
            version_table="lex_amendments",
            version_value="2026-01-01",
        )

    l6_root = production_data / "fixture_ukraine_simulation/production_bundle/bundles"
    l6_payloads = (
        (
            "intervention_bundle_v1/intervention_knob_dictionary.json",
            "fixture_intervention_knob",
        ),
        ("intervention_bundle_v1/lex_intervention_map.json", "fixture_lex_intervention"),
        (
            "method_contract_bundle_v1/observation_to_contract_manifest.json",
            "fixture_observation_contract",
        ),
        (
            "intervention_bundle_v1/policy_scenario_templates.json",
            "fixture_policy_scenario",
        ),
    )
    for relative_path, route_id in l6_payloads:
        _write_catalog_fixture_json(
            l6_root / relative_path,
            {"routes": [{"route_id": route_id}], "artifacts": []},
        )
