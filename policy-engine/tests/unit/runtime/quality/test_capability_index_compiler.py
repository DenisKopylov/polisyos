from __future__ import annotations

# ruff: noqa: S101, S608, TC003
import hashlib
import json
from pathlib import Path
from typing import get_args

import duckdb
import pyarrow as pa
import pyarrow.parquet as pq
import pytest

import polisyos.runtime.quality.capability_index as capability_index
import polisyos.runtime.quality.capability_index_compiler as compiler
from polisyos.data_forge.domains.academic.knowledge import skg_versioning
from polisyos.data_forge.domains.legal.source_relation import (
    LegalSourceRelationVerificationMissingError,
)
from polisyos.runtime.quality.capability_index import (
    AuthorityEnvelope,
    CapabilityConflictRecord,
    CapabilityScope,
    EvidenceCapability,
    FailureModeNode,
    FreshnessEnvelope,
    LegalNormCandidateEvidence,
    LegalNormCandidateSelectionReason,
    QualityScore,
    RightsEnvelope,
)
from polisyos.runtime.quality.capability_index_compiler import (
    CapabilityIndexCompilerConfig,
    build_capability_discovery_snapshot,
    compile_capability_index,
    create_capability_index_fixture_inputs,
    validate_capability_authority,
)


def test_legal_candidate_reason_guard_tracks_literal_vocabulary() -> None:
    """Serialized reason validation follows the typed vocabulary automatically."""
    reasons = get_args(LegalNormCandidateSelectionReason)
    assert reasons
    assert all(
        capability_index._is_legal_norm_candidate_selection_reason(reason) for reason in reasons
    )
    assert not capability_index._is_legal_norm_candidate_selection_reason(
        "legal_candidate_reason_unknown"
    )


@pytest.mark.parametrize("row", [None, (), (7, 8), ("7",), (-1,), (True,)])
def test_legal_candidate_source_count_rejects_malformed_aggregate_rows(
    row: tuple[object, ...] | None,
) -> None:
    """The Legal count boundary fails closed unless DuckDB returns one valid count."""
    with pytest.raises(ValueError, match="legal_candidate_source_count_result_invalid"):
        compiler._legal_candidate_source_count_from_row(row)


def test_legal_candidate_source_count_accepts_one_nonnegative_integer() -> None:
    """The Legal aggregate count is preserved exactly when its row is well-shaped."""
    assert compiler._legal_candidate_source_count_from_row((7,)) == 7


def test_legal_capability_scope_preserves_unknown_jurisdiction() -> None:
    """An unknown source jurisdiction stays unresolved, while an explicit one is retained."""
    unknown = compiler._legal_capability_scope_from_row({"jurisdiction": None})
    explicit = compiler._legal_capability_scope_from_row({"jurisdiction": "UA"})

    assert unknown.jurisdiction is None
    assert unknown.geography == "unresolved"
    assert explicit.jurisdiction == "UA"
    assert explicit.geography == "UA"


def test_scholar_compiler_consumes_bound_layer_vintage_before_forwarding_confidence(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    compiler._create_fixture_scholar_kg(tmp_path)
    db_path = (
        tmp_path
        / "policyos_academic_runtime_slim_20260411T112032Z"
        / "academic/graph/scholar_knowledge.duckdb"
    )
    with db_path.open("rb") as stream:
        digest = hashlib.file_digest(stream, "sha256").hexdigest()

    unregistered = compiler.load_scholar_capabilities(tmp_path, max_capabilities=1)
    assert unregistered[0].quality_score.breakdown["causal_edge_confidence"] == 0.82

    monkeypatch.setattr(skg_versioning, "_HISTORICAL_SNAPSHOT_SHA256", digest, raising=False)
    with pytest.raises(ValueError, match="not_reproducible_under_current_rule"):
        compiler.load_scholar_capabilities(tmp_path, max_capabilities=1)


def test_discovery_snapshot_projects_owner_kinds_and_never_world_agents(
    tmp_path: Path,
) -> None:
    input_root = create_capability_index_fixture_inputs(tmp_path / "production_data")
    result = compile_capability_index(
        CapabilityIndexCompilerConfig(
            production_data_root=input_root,
            output_dir=tmp_path / "out",
            mode="fixture",
            generated_at="2026-05-25T00:00:00Z",
        )
    )

    rows = build_capability_discovery_snapshot(result.capability_index)

    assert {row.resource_kind for row in rows} >= {"method", "dataset"}
    assert all(row.resource_kind != "agent" for row in rows)
    assert all("agent_registry" not in ref for row in rows for ref in row.provenance_refs)
    legal_rows = tuple(row for row in rows if row.resource_kind == "legal_norm")
    assert len(legal_rows) == 1
    assert type(legal_rows[0].owner_truth) is LegalNormCandidateEvidence
    assert legal_rows[0].owner_truth.trust_tier == "search_candidate"
    assert legal_rows[0].owner_truth.source_relation_refusal_status == "verification_missing"
    assert not legal_rows[0].owner_truth.selection_reasons
    assert result.capability_index.metadata["legal_source_relation_refusal"] == {
        "code": "legal_source_relation_verification_not_established",
        "status": "verification_missing",
    }
    assert not any(
        "lex_norm" in capability.modality or capability.evidence_mode == "legal_threshold"
        for capability in result.capability_index.capabilities
    )

    method = next(
        capability
        for capability in result.capability_index.capabilities
        if "foundry_method_contract" in capability.modality
    )
    no_source_method = method.model_copy(update={"source_assets": (), "lineage_refs": ()})
    fallback_index = result.capability_index.model_copy(
        update={"capabilities": (no_source_method,)}
    )

    fallback_rows = build_capability_discovery_snapshot(fallback_index)

    fallback_method = next(row for row in fallback_rows if row.resource_kind == "method")
    assert fallback_method.provenance_refs == (result.capability_index.release_ref,)
    assert any(
        row.resource_kind == "legal_norm"
        and isinstance(row.owner_truth, LegalNormCandidateEvidence)
        for row in fallback_rows
    )


@pytest.mark.parametrize(
    (
        "generated_at",
        "effective_from",
        "effective_to",
        "declared_state",
    ),
    [
        ("2026-05-25T12:34:56.123456+03:00", "2099-01-01", None, "effective"),
        ("2026-05-25T12:34:56.123456+03:00", "2022-02-01", "2026-05-24", "effective"),
        ("2026-05-25T12:34:56.123456+03:00", "2022-02-01", None, "superseded"),
        ("2026-05-25T12:34:56.123456+03:00", "2026-05-25", None, "effective"),
        (
            "2026-05-25T12:34:56.123456+03:00",
            "2022-02-01",
            "2026-05-25",
            "effective",
        ),
    ],
)
def test_lex_authority_projection_is_withheld_at_release_snapshots_without_relation_proof(
    tmp_path: Path,
    generated_at: str,
    effective_from: str,
    effective_to: str | None,
    declared_state: str,
) -> None:
    input_root = create_capability_index_fixture_inputs(tmp_path / "production_data")
    lex_path = next(input_root.glob("**/lex_knowledge_graph.duckdb"))
    with duckdb.connect(str(lex_path)) as con:
        con.execute(
            """
            UPDATE lex_normative_facts
            SET effective_from = ?, effective_to = ?, temporal_state = ?
            """,
            [effective_from, effective_to, declared_state],
        )

    result = compile_capability_index(
        CapabilityIndexCompilerConfig(
            production_data_root=input_root,
            output_dir=tmp_path / "out",
            mode="fixture",
            generated_at=generated_at,
        )
    )

    legal_rows = tuple(
        row
        for row in build_capability_discovery_snapshot(result.capability_index)
        if row.resource_kind == "legal_norm"
    )
    expected_eligible = (
        declared_state == "effective"
        and effective_from <= "2026-05-25"
        and (effective_to is None or effective_to >= "2026-05-25")
    )
    assert bool(legal_rows) is expected_eligible
    assert all(type(row.owner_truth) is LegalNormCandidateEvidence for row in legal_rows)
    assert all(
        row.owner_truth.source_relation_refusal_status == "verification_missing"
        for row in legal_rows
    )
    assert result.capability_index.metadata["legal_source_relation_refusal"]["status"] == (
        "verification_missing"
    )


def test_capability_release_snapshot_requires_timezone_for_temporal_truth(
    tmp_path: Path,
) -> None:
    input_root = create_capability_index_fixture_inputs(tmp_path / "production_data")

    with pytest.raises(ValueError, match="release snapshot must be timezone-aware"):
        compile_capability_index(
            CapabilityIndexCompilerConfig(
                production_data_root=input_root,
                output_dir=tmp_path / "out",
                mode="fixture",
                generated_at="2026-05-25T12:34:56.123456",
            )
        )


def test_quarantined_legal_norm_cannot_enter_discovery_owner_snapshot(
    tmp_path: Path,
) -> None:
    input_root = create_capability_index_fixture_inputs(tmp_path / "production_data")
    lex_path = next(input_root.glob("**/lex_knowledge_graph.duckdb"))
    with duckdb.connect(str(lex_path)) as con:
        con.execute("UPDATE lex_normative_facts SET canonical_status = 'quarantined'")

    result = compile_capability_index(
        CapabilityIndexCompilerConfig(
            production_data_root=input_root,
            output_dir=tmp_path / "out",
            mode="fixture",
            generated_at="2026-05-25T00:00:00Z",
        )
    )

    assert not any(
        row.resource_kind == "legal_norm"
        for row in build_capability_discovery_snapshot(result.capability_index)
    )


def test_fixture_compiler_promotes_l1_l7_assets_into_authority_scoped_index(
    tmp_path: Path,
) -> None:
    input_root = create_capability_index_fixture_inputs(tmp_path / "production_data")
    output_dir = tmp_path / "out"

    result = compile_capability_index(
        CapabilityIndexCompilerConfig(
            production_data_root=input_root,
            output_dir=output_dir,
            mode="fixture",
            generated_at="2026-05-25T00:00:00Z",
        )
    )

    assert result.primary_duckdb_path.name == "capability_index_v1.duckdb"
    assert result.summary_path.name == "capability_index_v1.summary.json"
    assert result.conflict_report_path.exists()
    assert result.white_space_report_path.exists()
    assert json.loads(result.conflict_report_path.read_text())["conflicts"] == []

    with duckdb.connect(str(result.primary_duckdb_path), read_only=True) as con:
        assert _count(con, "capabilities") > 0
        assert _count(con, "source_assets") > 0
        assert _count(con, "capability_source_assets") > 0
        assert (
            con.execute(
                """
            SELECT count(*)
            FROM source_assets
            WHERE source_layer = 'L1'
              AND table_name = 'ds_distributions'
              AND role = 'distribution_metadata'
            """
            ).fetchone()[0]
            >= 1
        )

        firm_rows = con.execute(
            """
            SELECT capability_id, source_refs_json, method_contract_targets_json
            FROM capabilities
            WHERE construct = 'firm_fundamentals'
              AND compatibility_only = false
            ORDER BY capability_id
            """
        ).fetchall()
        assert firm_rows, "firm_fundamentals must promote into a firm-outcome capability"
        assert any("firm_fundamentals_annual" in row[1] for row in firm_rows)
        assert any("survival_hazard_estimates" in row[1] for row in firm_rows)
        assert any("foundry.ml.survival_data.v1" in row[2] for row in firm_rows)

        assert (
            con.execute(
                """
            SELECT count(*)
            FROM capabilities
            WHERE modality_json LIKE '%lex_norm%'
               OR evidence_mode = 'legal_threshold'
            """
            ).fetchone()[0]
            == 0
        )
        assert (
            con.execute(
                """
            SELECT count(*)
            FROM index_metadata
            WHERE key = 'legal_source_relation_refusal'
              AND value_json LIKE '%verification_missing%'
            """
            ).fetchone()[0]
            == 1
        )
        assert (
            con.execute(
                """
            SELECT count(*)
            FROM capabilities
            WHERE modality_json LIKE '%scholar_claim%'
              AND source_refs_json LIKE '%ac_skg_edges%'
            """
            ).fetchone()[0]
            >= 1
        )
        assert (
            con.execute(
                """
            SELECT count(*)
            FROM capabilities
            WHERE compatibility_only = true
              AND source_refs_json LIKE '%data_contracts.json%'
            """
            ).fetchone()[0]
            >= 1
        )
        assert (
            con.execute(
                """
            SELECT count(*)
            FROM capabilities
            WHERE compatibility_only = false
              AND modality_json LIKE '%fabric_data%'
            """
            ).fetchone()[0]
            >= 1
        ), "L7 curated contracts cannot be the only data authority"

    summary = json.loads(result.summary_path.read_text())
    assert summary["primary_runtime_output"] == "capability_index_v1.duckdb"
    assert summary["exports_are_summary_only"] is True
    assert summary["legal_source_relation_refusal"]["status"] == "verification_missing"
    assert summary["performance_budget"]["status"] == "pass"
    assert summary["capability_floors"]["fabric_data"]["observed"] >= 1


def test_ukraine_panel_profiler_excludes_curated_and_simulation_parquets(
    tmp_path: Path,
) -> None:
    input_root = create_capability_index_fixture_inputs(tmp_path / "production_data")
    _write_test_parquet(
        input_root / "canonical/local_data_20260501/policy_engine_data/curated/agents.parquet",
        {"agent_id": [1], "salary": [10.0]},
    )
    _write_test_parquet(
        input_root
        / "ukraine_agent_simulation_baseline_20260410/production_bundle/bundles"
        / "runtime_bundle_v1/agent_registry_runtime.parquet",
        {"agent_id": [1], "state": ["simulated"]},
    )

    result = compile_capability_index(
        CapabilityIndexCompilerConfig(
            production_data_root=input_root,
            output_dir=tmp_path / "out",
            mode="fixture",
            generated_at="2026-05-25T00:00:00Z",
        )
    )

    with duckdb.connect(str(result.primary_duckdb_path), read_only=True) as con:
        assert (
            con.execute(
                """
            SELECT count(*)
            FROM source_assets
            WHERE source_layer = 'L4'
              AND (
                path LIKE '%policy_engine_data/curated%'
                OR path LIKE '%ukraine_agent_simulation_baseline%'
              )
            """
            ).fetchone()[0]
            == 0
        )


def test_incremental_l7_change_rebuilds_only_l7_assets(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    input_root = create_capability_index_fixture_inputs(tmp_path / "production_data")
    first = compile_capability_index(
        CapabilityIndexCompilerConfig(
            production_data_root=input_root,
            output_dir=tmp_path / "first",
            mode="fixture",
            generated_at="2026-05-25T00:00:00Z",
        )
    )
    contracts_path = (
        input_root / "canonical/local_data_20260501/policy_engine_data/curated/data_contracts.json"
    )
    payload = json.loads(contracts_path.read_text())
    payload["contracts"].append(
        {
            "metric_id": "us.macro.unemployment_rate",
            "display_name": "Unemployment rate",
            "jurisdiction": "US",
        }
    )
    contracts_path.write_text(json.dumps(payload, sort_keys=True), encoding="utf-8")

    def _unexpected_loader(*_args: object, **_kwargs: object) -> tuple[object, ...]:
        raise AssertionError("unchanged heavy loader called during L7-only incremental build")

    monkeypatch.setattr(compiler, "load_dataset_catalog_capabilities", _unexpected_loader)
    monkeypatch.setattr(compiler, "load_scholar_capabilities", _unexpected_loader)
    monkeypatch.setattr(compiler, "load_lex_capabilities", _unexpected_loader)

    second = compile_capability_index(
        CapabilityIndexCompilerConfig(
            production_data_root=input_root,
            output_dir=tmp_path / "second",
            mode="incremental",
            previous_manifest_path=first.manifest_path,
            generated_at="2026-05-25T00:00:00Z",
        )
    )

    assert second.summary["incremental"]["changed_input_labels"] == ["l7_curated_contracts"]
    assert second.summary["incremental"]["rebuilt_input_labels"] == ["l7_curated_contracts"]
    assert second.summary["incremental"]["reused_previous_index"] is False
    with duckdb.connect(str(second.primary_duckdb_path), read_only=True) as con:
        assert (
            con.execute(
                """
            SELECT count(*)
            FROM capabilities
            WHERE compatibility_only = true
              AND source_refs_json LIKE '%us.macro.unemployment_rate%'
            """
            ).fetchone()[0]
            == 1
        )


def test_incremental_detects_same_size_native_release_content(tmp_path: Path) -> None:
    from polisyos.runtime.quality.capability_discovery import load_capability_index_release

    input_root = create_capability_index_fixture_inputs(tmp_path / "production_data")
    catalog = next(input_root.rglob("dataset_catalog.duckdb"))
    with duckdb.connect(str(catalog)) as con:
        con.execute("UPDATE ds_datasets SET license = 'test_license_a'")

    def rewrite_catalog(path: Path, license_value: str) -> None:
        with duckdb.connect(str(path)) as con:
            source = str(catalog).replace("'", "''")
            con.execute(f"ATTACH '{source}' AS original (READ_ONLY)")
            tables = con.execute("SHOW TABLES FROM original").fetchall()
            for (table,) in tables:
                if table == "ds_datasets":
                    con.execute(
                        "CREATE TABLE ds_datasets AS "
                        "SELECT * REPLACE (? AS license) FROM original.ds_datasets",
                        [license_value],
                    )
                else:
                    con.execute(f"CREATE TABLE {table} AS SELECT * FROM original.{table}")
            con.execute("CHECKPOINT")

    def build(output: str, previous: Path | None = None) -> compiler.CapabilityIndexBuildResult:
        return compile_capability_index(
            CapabilityIndexCompilerConfig(
                production_data_root=input_root,
                output_dir=tmp_path / output,
                mode="fixture" if previous is None else "incremental",
                previous_manifest_path=previous,
                generated_at="2026-05-25T00:00:00Z",
            )
        )

    before = tmp_path / "native-before.duckdb"
    after = tmp_path / "native-after.duckdb"
    rewrite_catalog(before, "test_license_a")
    rewrite_catalog(after, "test_license_b")
    before.replace(catalog)
    old_size = catalog.stat().st_size
    first = build("first")
    unchanged = build("unchanged", first.manifest_path)
    assert unchanged.summary["incremental"]["reused_previous_index"] is True
    unchanged_release = load_capability_index_release(unchanged.primary_duckdb_path)
    assert unchanged_release.generated_at == first.capability_index.generated_at
    assert tuple(item.model_dump(mode="json") for item in unchanged_release.capabilities) == tuple(
        item.model_dump(mode="json") for item in first.capability_index.capabilities
    )

    after.replace(catalog)
    assert catalog.stat().st_size == old_size
    changed = build("changed", unchanged.manifest_path)
    assert changed.summary["incremental"]["changed_input_labels"] == ["l1_dataset_catalog"]
    assert changed.summary["incremental"]["rebuilt_input_labels"] == ["l1_dataset_catalog"]

    fresh = load_capability_index_release(changed.primary_duckdb_path)
    original = load_capability_index_release(first.primary_duckdb_path)
    assert {item.rights_envelope.license for item in fresh.capabilities} >= {"test_license_b"}
    assert {item.rights_envelope.license for item in original.capabilities} >= {"test_license_a"}

    catalog.unlink()
    removed = build("removed", changed.manifest_path)
    assert removed.summary["incremental"]["changed_input_labels"] == ["l1_dataset_catalog"]
    fresh = load_capability_index_release(removed.primary_duckdb_path)
    assert all(
        asset.source_layer != "L1"
        for capability in fresh.capabilities
        for asset in capability.source_assets
    )


def test_incremental_parquet_content_and_incomplete_previous_basis(tmp_path: Path) -> None:
    input_root = tmp_path / "production_data"
    parquet = (
        input_root
        / "ukraine_server_support_fixture/normalized_corpus/normalized"
        / "population/observations.parquet"
    )
    parquet.parent.mkdir(parents=True)

    def write_parquet(value: int) -> tuple[int, int, int, list[str]]:
        pq.write_table(pa.table({"population": [value]}), parquet, compression=None)
        reader = pq.ParquetFile(parquet)
        return (
            parquet.stat().st_size,
            reader.metadata.num_rows,
            reader.metadata.num_row_groups,
            reader.schema.names,
        )

    def build(output: str, previous: Path | None = None) -> compiler.CapabilityIndexBuildResult:
        return compile_capability_index(
            CapabilityIndexCompilerConfig(
                production_data_root=input_root,
                output_dir=tmp_path / output,
                mode="fixture" if previous is None else "incremental",
                previous_manifest_path=previous,
                generated_at="2026-05-25T00:00:00Z",
            )
        )

    profile = write_parquet(100)
    first = build("first")
    assert write_parquet(900) == profile
    changed = build("changed", first.manifest_path)
    assert changed.summary["incremental"]["changed_input_labels"] == ["l4_ukraine_panels"]
    assert set(changed.summary["incremental"]["rebuilt_input_labels"]) == set(
        compiler.INTERDEPENDENT_PANEL_GROUPS
    )

    manifest = json.loads(changed.manifest_path.read_bytes())
    del manifest["input_fingerprints"]["l1_dataset_catalog"]
    changed.manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    recovered = build("recovered", changed.manifest_path)
    assert recovered.summary["incremental"]["rebuild_strategy"] == "full_input_scan"
    assert set(recovered.manifest["input_fingerprints"]) == set(compiler.INPUT_GROUPS)


def test_incremental_reuse_reconciles_previous_issued_release(tmp_path: Path) -> None:
    from polisyos.runtime.quality.capability_discovery import (
        CapabilityProviderUnavailableError,
        load_capability_index_release,
    )

    input_root = tmp_path / "production_data"
    input_root.mkdir()
    generated_at = "2026-05-25T00:00:00Z"

    def build(output: str, previous: Path | None = None) -> compiler.CapabilityIndexBuildResult:
        return compile_capability_index(
            CapabilityIndexCompilerConfig(
                production_data_root=input_root,
                output_dir=tmp_path / output,
                mode="fixture" if previous is None else "incremental",
                previous_manifest_path=previous,
                generated_at=generated_at,
            )
        )

    first = build("first")
    first.summary_path.write_text(
        '{"capability_count":9999,"duckdb_table_row_counts":{"capabilities":9999}}',
        encoding="utf-8",
    )
    reused = build("reused", first.manifest_path)
    assert reused.summary["incremental"]["reused_previous_index"] is True
    assert reused.summary["capability_count"] == 0
    assert reused.manifest["duckdb_table_row_counts"]["capabilities"] == 0

    projections = reused.dcat_path.read_bytes()
    reused.dcat_path.write_bytes(b"changed projection")
    recovered = build("recovered", reused.manifest_path)
    assert recovered.summary["incremental"]["rebuild_strategy"] == "full_input_scan"
    assert recovered.dcat_path.read_bytes() == projections

    payload = json.loads(recovered.manifest_path.read_bytes())
    for wrong_time in ("malformed-time", "2025-08-11T00:00:00Z"):
        payload["generated_at"] = wrong_time
        recovered.manifest_path.write_text(json.dumps(payload), encoding="utf-8")
        with pytest.raises(
            CapabilityProviderUnavailableError, match="capability_index_release_invalid"
        ):
            load_capability_index_release(recovered.primary_duckdb_path)
    rebuilt = build("clock-reconciled", recovered.manifest_path)
    assert rebuilt.summary["incremental"]["rebuild_strategy"] == "full_input_scan"
    assert load_capability_index_release(rebuilt.primary_duckdb_path).generated_at == generated_at


def test_simulation_only_cannot_satisfy_production_authority() -> None:
    capability = EvidenceCapability(
        capability_id="capability:test_simulation_only",
        construct="firm_survival",
        modality=("simulation_state",),
        evidence_mode="simulation_only",
        concept_spine_refs=("concept:firm_survival",),
        scope=CapabilityScope(geography="UA", entity_scope="firm"),
        identification_mode="simulation_only",
        trust_tier="simulation_context",
        quality_score=QualityScore(composite=0.95, breakdown={"simulation_fit": 0.95}),
        source_assets=(),
        method_contract_targets=("foundry.ml.survival_data.v1",),
        authority_envelope=AuthorityEnvelope(
            research="advisory_context_only",
            governed_pilot="blocked_simulation_only",
            production="admissible",
            authoritative_for=("production_claim_evidence",),
            may_not_use_for=(),
        ),
        rights_envelope=RightsEnvelope(access_class="internal"),
        freshness_envelope=FreshnessEnvelope(freshness_class="synthetic"),
    )

    with pytest.raises(ValueError, match="simulation_only"):
        validate_capability_authority(capability)


def test_unverified_lex_capability_cannot_claim_production_admissibility(
    tmp_path: Path,
) -> None:
    input_root = create_capability_index_fixture_inputs(tmp_path / "production_data")
    result = compile_capability_index(
        CapabilityIndexCompilerConfig(
            production_data_root=input_root,
            output_dir=tmp_path / "out",
            mode="fixture",
            generated_at="2026-05-25T00:00:00Z",
        )
    )
    method = next(
        capability
        for capability in result.capability_index.capabilities
        if "foundry_method_contract" in capability.modality
    )
    lex_capability = method.model_copy(
        update={
            "modality": ("lex_norm",),
            "evidence_mode": "legal_threshold",
            "authority_envelope": AuthorityEnvelope(
                research="admissible",
                governed_pilot="admissible",
                production="admissible",
                authoritative_for=("legal_authority",),
            ),
        }
    )

    with pytest.raises(LegalSourceRelationVerificationMissingError):
        validate_capability_authority(lex_capability)


def test_capability_construct_alias_preserves_artifact_schema() -> None:
    capability = EvidenceCapability(
        capability_id="capability:test_alias",
        construct_id="firm_survival",
        modality=("fabric_data",),
        evidence_mode="observed",
        concept_spine_refs=("concept:firm_survival",),
        scope=CapabilityScope(geography="UA", entity_scope="firm"),
        identification_mode="point_identified",
        trust_tier="authoritative_partial_coverage",
        quality_score=QualityScore(composite=0.8),
        authority_envelope=AuthorityEnvelope(
            research="admissible",
            governed_pilot="admissible",
            production="blocked_rights_boundary",
        ),
        rights_envelope=RightsEnvelope(access_class="government_administrative"),
        freshness_envelope=FreshnessEnvelope(freshness_class="fresh"),
    )
    failure = FailureModeNode(
        failure_id="failure:test_alias",
        construct_id="credit_program_enrollment",
        geography="UA",
        cause_class="data_source_unavailable",
        severity="blocking_production",
        owner="team-data-acquisition",
        detected_at="2026-05-25",
    )
    conflict = CapabilityConflictRecord(
        conflict_id="conflict:test_alias",
        construct_id="firm_survival",
        geography="UA",
        conflict_class="empirical",
        conflict_resolution_route="new_evidence",
        capability_refs=("capability:test_alias",),
    )

    assert capability.construct_id == "firm_survival"
    assert failure.construct_id == "credit_program_enrollment"
    assert conflict.construct_id == "firm_survival"
    models = (capability, failure, conflict)
    for model in models:
        payload = model.model_dump(mode="json", by_alias=True)
        assert "construct" in payload
        assert "construct_id" not in payload
    assert (
        EvidenceCapability.model_validate_json(
            capability.model_dump_json(by_alias=True)
        ).construct_id
        == capability.construct_id
    )
    assert (
        FailureModeNode.model_validate_json(failure.model_dump_json(by_alias=True)).construct_id
        == failure.construct_id
    )
    assert (
        CapabilityConflictRecord.model_validate_json(
            conflict.model_dump_json(by_alias=True)
        ).construct_id
        == conflict.construct_id
    )


def test_fixture_build_is_deterministic_for_identical_release_snapshot(
    tmp_path: Path,
) -> None:
    input_root = create_capability_index_fixture_inputs(tmp_path / "production_data")
    first = compile_capability_index(
        CapabilityIndexCompilerConfig(
            production_data_root=input_root,
            output_dir=tmp_path / "a",
            mode="fixture",
            generated_at="2026-05-25T00:00:00Z",
        )
    )
    second = compile_capability_index(
        CapabilityIndexCompilerConfig(
            production_data_root=input_root,
            output_dir=tmp_path / "b",
            mode="fixture",
            generated_at="2026-05-25T00:00:00Z",
        )
    )

    assert first.sha256_path.read_text() == second.sha256_path.read_text()
    assert _manifest_without_generated_at(first.manifest_path) == _manifest_without_generated_at(
        second.manifest_path
    )


def test_same_construct_conflicts_are_materialized(tmp_path: Path) -> None:
    input_root = create_capability_index_fixture_inputs(tmp_path / "production_data")
    result = compile_capability_index(
        CapabilityIndexCompilerConfig(
            production_data_root=input_root,
            output_dir=tmp_path / "out",
            mode="fixture",
            inject_same_construct_conflict=True,
            generated_at="2026-05-25T00:00:00Z",
        )
    )

    conflict_report = json.loads(result.conflict_report_path.read_text())
    assert conflict_report["conflicts"]
    assert conflict_report["w8e_conflict_records"]
    assert conflict_report["w8e_conflict_records"][0]["schema_version"] == (
        "policyos.runtime.construct_conflict_record.v1"
    )


def _count(con: duckdb.DuckDBPyConnection, table: str) -> int:
    return int(con.execute(f"SELECT count(*) FROM {table}").fetchone()[0])


def _manifest_without_generated_at(path: Path) -> dict[str, object]:
    payload = json.loads(path.read_text())
    payload.pop("generated_at", None)
    return payload


def _write_test_parquet(path: Path, payload: dict[str, list[object]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    pq.write_table(pa.table(payload), path)


def test_empty_capability_index_persists_zero_capabilities(tmp_path: Path) -> None:
    """The index writer must preserve an honest zero-row capability table."""
    empty_index = compiler.CapabilityIndex(
        compiler_version="policyos.capability_index_compiler.v1",
        release_ref="capability-index:empty-fixture",
        mode="fixture",
        generated_at="2026-10-16T00:00:00Z",
    )
    output_path = tmp_path / "empty-capabilities.duckdb"

    row_counts = compiler.write_capability_index_duckdb(empty_index, output_path)

    with duckdb.connect(str(output_path), read_only=True) as connection:
        stored_rows = int(connection.execute("SELECT COUNT(*) FROM capabilities").fetchone()[0])
        stored_release = connection.execute(
            "SELECT value_json FROM index_metadata WHERE key = 'release_ref'"
        ).fetchone()[0]
    assert stored_rows == 0
    assert row_counts["capabilities"] == 0
    assert stored_release == json.dumps("capability-index:empty-fixture")
