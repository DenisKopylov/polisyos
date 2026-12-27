from __future__ import annotations

import hashlib
import json
from importlib import import_module
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

REPO_ROOT = Path(__file__).resolve().parents[4]
FIXTURE_DIR = REPO_ROOT / "tests/fixtures/layer3/g0"
EXPECTED_V2_SCHEMA_VERSION = "policyos.policy_design_case.layer3_g0_discovery_search.v2"
EXPECTED_V2_RULE_VERSION = "policyos.layer3.g0.discovery_search_free_growth.v2"
EXPECTED_HEALTH_METRICS = [
    "envelope-expansion-rate",
    "adapter-semantic-loss",
    "governance-throughput",
    "demand-pull-vs-abstention",
    "search-recall@known-seeds+index-staleness",
]
EXPECTED_DISCOVERY_STATUS_RULE_IDS = {
    "discoverable_without_adapter_candidate_only",
    "executable_without_conformance_candidate_only",
    "admitted_authority_invalid_in_g0",
    "stale_index_no_hit_is_search_ceiling",
    "recall_miss_domain_ceiling_invalid",
    "quarantine_dominates_adapter_candidate",
}


def _g0() -> Any:
    return import_module("polisyos.runtime.quality.proving_ground.pre_adapter_grounding_inventory")


def _fixture(name: str) -> dict[str, Any]:
    return json.loads((FIXTURE_DIR / name).read_text(encoding="utf-8"))


def _issue_codes(report: Any) -> set[str]:
    payload = report.model_dump() if hasattr(report, "model_dump") else report
    return {str(issue["code"]) for issue in payload["issues"]}


def _require_api(g0: Any, name: str) -> Any:
    api = getattr(g0, name, None)
    assert api is not None, f"{name} is missing from the Layer 3 G0 v2 contract"
    return api


def test_discovery_posture_uses_canonical_contract_without_narrowing_g0_resources() -> None:
    """Catch duplicated posture vocabulary or accidental narrowing of the G0 domain."""
    from polisyos.core.contracts.capability_discovery import DiscoveryPosture

    g0 = _g0()

    assert g0.DiscoveryPosture is DiscoveryPosture
    assert set(g0.ResourceKind.__args__) == {
        "dataset",
        "claim",
        "legal_norm",
        "method",
        "agent",
        "tool",
        "adapter",
        "case",
        "probe",
    }


def _assert_v2_fixture_fails(
    g0: Any,
    fixture_name: str,
    validator_name: str,
    payload_key: str | None = None,
) -> None:
    fixture = _fixture(fixture_name)
    expected_codes = set(fixture["expected_issue_codes"])
    assert expected_codes, f"{fixture_name} must declare expected issue codes"
    validator = _require_api(g0, validator_name)
    payload = fixture["payload"] if payload_key is None else fixture["payload"][payload_key]

    report = validator(payload)

    assert report.status == "fail"
    assert expected_codes <= _issue_codes(report)


def _assert_v2_fixture_passes(
    g0: Any,
    fixture_name: str,
    validator_name: str,
    payload_key: str | None = None,
) -> None:
    fixture = _fixture(fixture_name)
    validator = _require_api(g0, validator_name)
    payload = fixture["payload"] if payload_key is None else fixture["payload"][payload_key]

    report = validator(payload)

    assert report.status == "pass"
    assert _issue_codes(report) == set()


def _authority_boundary() -> dict[str, object]:
    return {
        "authoritative_for": ["layer3_g0_pre_adapter_triage"],
        "may_not_use_for": ["adapter_admission", "publication_authority"],
        "source_authority": "deterministic_producer",
        "posture": "shadow",
        "rule_version_refs": ["policyos.layer3.g0.grounding_subordination.v1"],
    }


def _triage_payload(**overrides: object) -> dict[str, object]:
    payload: dict[str, object] = {
        "capability_id": "scenario_family_authority_selector",
        "disposition": "quarantine",
        "rationale": "Scenario-family selectors are projection-only and cannot be adapter authority.",
        "evidence_refs": [
            "repo://src/polisyos/runtime/quality/scenario_evidence_contract.py#L349",
            "repo://architecture/shims.toml#L176",
        ],
        "missing_capability_labels": ["verification_missing"],
        "quarantine_ref": "quarantine://layer3-g0/scenario-family-authority-selector",
        "adapter_admissibility": "blocked",
        "authority_boundary": _authority_boundary(),
    }
    payload.update(overrides)
    return payload


def _quarantine_entry() -> dict[str, object]:
    return {
        "target_id": "scenario_family_authority_selector",
        "target_kind": "source_touchpoint",
        "reason": "Projection-only scenario-family evidence cannot become source authority.",
        "pattern_ids": ["P05", "P06", "P15"],
        "blocker_codes": ["layer3_g0_quarantined_source_admitted"],
        "enforcement_surface": "adapter_admission_registry",
        "release_condition": "human-governed adapter evidence and source-truth path are required",
    }


def _adapter_admission_record(**overrides: object) -> dict[str, object]:
    payload: dict[str, object] = {
        "adapter_id": "scenario-family-shadow-adapter",
        "source_ids": ["scenario_family_authority_selector"],
        "port_ids": ["evidence.source_quality"],
        "maturity": "fail_closed",
        "promotion_state": "shadow",
        "conformance_status": "not_run_pre_adapter",
        "quarantine_check": "blocked",
        "admission_state": "blocked",
        "admitted": False,
        "adapter_contract_path_refs": [],
        "source_touchpoint_refs": ["touchpoint://runtime-quality/scenario-family"],
    }
    payload.update(overrides)
    return payload


def test_capability_triage_record_rejects_unknown_disposition_and_extra_fields() -> None:
    g0 = _g0()

    with pytest.raises(ValidationError, match="disposition"):
        g0.CapabilityTriageRecord.model_validate(_triage_payload(disposition="candidate_maybe"))

    with pytest.raises(ValidationError, match="Extra inputs are not permitted"):
        g0.CapabilityTriageRecord.model_validate(
            _triage_payload(untracked_status="hidden_contract_only")
        )


def test_quarantine_registry_blocks_adapter_admission_for_scenario_family_authority() -> None:
    g0 = _g0()
    quarantines = [g0.QuarantineRegistryEntry.model_validate(_quarantine_entry())]
    admitted = g0.AdapterAdmissionRecord.model_validate(
        _adapter_admission_record(
            quarantine_check="not_blocked",
            admission_state="admitted",
            admitted=True,
        )
    )

    report = g0.validate_adapter_admission_registry(
        admission_records=[admitted],
        quarantine_registry=quarantines,
    )

    assert report.status == "fail"
    assert "layer3_g0_quarantined_source_admitted" in _issue_codes(report)


def test_port_map_is_derived_from_cluster_map_without_new_ports() -> None:
    g0 = _g0()
    cluster_map_path = REPO_ROOT / "architecture/policy_design_case/cluster_ownership_map.toml"

    port_map = g0.build_port_map_from_cluster_map(cluster_map_path)
    assert len(port_map.ports) == 27
    assert port_map.summary["port_count"] == 27
    assert all("cluster_ownership_map.toml" in port.source_line_ref for port in port_map.ports)
    assert all(
        port.source_line_ref.startswith(
            "repo://architecture/policy_design_case/cluster_ownership_map.toml#L"
        )
        for port in port_map.ports
    )

    mutated_payload = port_map.model_dump(mode="json")
    mutated_payload["ports"].append(
        {
            "port_id": "layer3.synthetic_new_port",
            "cluster": "LAYER3",
            "facet": "synthetic",
            "publishes": [],
            "consumes": [],
            "source_line_ref": "test://not-derived",
        }
    )
    report = g0.validate_port_map(
        persisted=g0.PortMap.model_validate(mutated_payload),
        cluster_map_path=cluster_map_path,
    )

    assert report.status == "fail"
    assert "layer3_g0_port_map_drift" in _issue_codes(report)


def test_port_line_ref_normalizes_only_paths_inside_selected_checkout(tmp_path: Path) -> None:
    g0 = _g0()
    external_source = tmp_path / "external-cluster-map.toml"
    external_source.write_text('"DESIGNER_ITSELF.cluster_evidence"\n', encoding="utf-8")

    ref = g0._line_ref(external_source, '"DESIGNER_ITSELF.cluster_evidence"', REPO_ROOT)

    assert ref == f"repo://{external_source.as_posix()}#L1"


def test_portless_capability_requires_governed_waist_change_open_question() -> None:
    g0 = _g0()
    payload = _fixture("malformed_portless_capability_missing_open_question.json")["payload"]

    report = g0.validate_capability_inventory_payload(payload)

    assert report.status == "fail"
    assert "layer3_g0_portless_capability_missing_open_question" in _issue_codes(report)


def test_data_asset_port_requires_lineage_rights_freshness_fitness_and_contamination_check() -> (
    None
):
    g0 = _g0()
    payload = _fixture("malformed_data_asset_missing_evidence.json")["payload"]["data_asset_ports"][
        0
    ]

    with pytest.raises(
        ValidationError,
        match=r"lineage_ref|rights_ref|freshness_ref|fitness_ref|contamination_check_ref",
    ):
        g0.DataAssetPort.model_validate(payload)


def test_adapter_admission_cannot_exceed_conformance_maturity() -> None:
    g0 = _g0()
    overclaim = g0.AdapterAdmissionRecord.model_validate(
        _adapter_admission_record(
            maturity="calibrated",
            conformance_status="not_run_pre_adapter",
            promotion_state="governed_promoted",
            admission_state="candidate_shadow_only",
        )
    )

    report = g0.validate_adapter_admission_registry(
        admission_records=[overclaim],
        quarantine_registry=[],
    )

    assert report.status == "fail"
    assert "layer3_g0_adapter_maturity_overclaim" in _issue_codes(report)


def test_inventory_requires_asset_level_data_and_processing_transform_entries() -> None:
    g0 = _g0()
    payload = {
        "required_roots": [
            {
                "root_id": "production_data",
                "path": "production_data",
                "discovered_assets": ["production_data/manifest.json"],
                "discovered_transforms": ["tools/ops_runners/ukraine_data/summarize.py"],
            }
        ],
        "data_assets": [
            {
                "asset_id": "production_data",
                "data_kind": "data_asset",
                "path": "production_data",
                "owning_root": "production_data",
                "owner_evidence_ref": "repo://production_data/manifest.json",
                "lineage_evidence_ref": "repo://production_data/manifest.json",
                "rights_evidence_ref": "repo://production_data/manifest.json",
                "freshness_evidence_ref": "repo://production_data/manifest.json",
                "fitness_evidence_ref": "repo://production_data/manifest.json",
                "contamination_check_ref": "repo://production_data/manifest.json",
            }
        ],
        "processing_transforms": [],
    }

    report = g0.validate_data_asset_inventory_payload(payload)

    assert report.status == "fail"
    assert "layer3_g0_data_asset_unclassified" in _issue_codes(report)
    assert "layer3_g0_processing_transform_unclassified" in _issue_codes(report)


def test_runtime_touchpoint_requires_registration_and_blocks_admission_without_contract() -> None:
    g0 = _g0()
    missing_registration = _fixture("malformed_touchpoint_missing_registration.json")["payload"]
    admission_without_contract = _fixture("malformed_touchpoint_admission_without_contract.json")[
        "payload"
    ]

    missing_report = g0.validate_runtime_quality_touchpoint_inventory(missing_registration)
    admission_report = g0.validate_runtime_quality_touchpoint_inventory(admission_without_contract)

    assert missing_report.status == "fail"
    assert "layer3_g0_source_touchpoint_registration_missing" in _issue_codes(missing_report)
    assert admission_report.status == "fail"
    assert "layer3_g0_touchpoint_admission_without_contract" in _issue_codes(admission_report)


def test_runtime_touchpoint_scan_checks_the_entire_source_tree(tmp_path: Path) -> None:
    g0 = _g0()
    source = tmp_path / "src/polisyos/runtime/quality/consumer.py"
    source.parent.mkdir(parents=True)
    source.write_text(
        "".join(f"from polisyos.foundry.part_{i} import model\n" for i in range(501)),
        encoding="utf-8",
    )

    inventory = g0.build_runtime_quality_touchpoint_inventory(tmp_path)
    assert inventory.summary["runtime_quality_touchpoint_count"] == 501
    assert [row.line for row in inventory] == list(range(1, 502))
    assert all(not row.admission_allowed for row in inventory)
    payload = inventory.model_dump(mode="json")
    payload["registrations"][-1]["admission_allowed"] = True
    report = g0.validate_runtime_quality_touchpoint_inventory(payload)
    assert "layer3_g0_touchpoint_admission_without_contract" in _issue_codes(report)
    assert report.issues[0].path == "$.registrations[500].existing_source_truth_adapter_path_ref"

    missing = g0.validate_runtime_quality_touchpoint_inventory(
        {"discovered_touchpoints": payload["registrations"], "registrations": []}
    )
    assert missing.status == "fail"
    assert missing.summary["runtime_quality_touchpoints_without_registration"] == 501
    assert len(missing.issues) == 501
    assert missing.issues[-1].path == "$.discovered_touchpoints[500]"


def test_runtime_touchpoint_scan_includes_local_imports_in_producer_pipeline() -> None:
    g0 = _g0()

    touchpoints = g0.build_runtime_quality_touchpoint_inventory(REPO_ROOT)
    producer_pipeline_roots = {
        touchpoint.import_root
        for touchpoint in touchpoints
        if touchpoint.file == "src/polisyos/runtime/quality/producer_pipeline.py"
    }

    assert len(touchpoints) >= 35
    assert touchpoints.summary["runtime_quality_touchpoint_count"] == len(touchpoints)
    assert g0.SOURCE_TOUCHPOINT_SCAN_MODE == "ast_top_level_and_local_imports"
    assert producer_pipeline_roots >= {
        "fabric",
        "lex",
        "foundry",
        "scholar",
        "participation_requirement",
        "scholar_requirement",
    }


def test_g0_triage_registry_covers_inventory_and_quarantines_binary_lex() -> None:
    g0 = _g0()
    bundle = g0.build_layer3_g0_bundle(REPO_ROOT)

    triaged_ids = {record.capability_id for record in bundle.triage_registry}
    capability_ids = {entry.capability_id for entry in bundle.capability_inventory.entries}
    data_asset_ids = {entry.asset_id for entry in bundle.data_asset_inventory.data_assets}
    transform_ids = {
        entry.transform_id for entry in bundle.data_asset_inventory.processing_transforms
    }

    assert capability_ids <= triaged_ids
    assert data_asset_ids <= triaged_ids
    assert transform_ids <= triaged_ids
    assert any(
        record.capability_id == "lex_binary_status_candidate"
        and record.disposition in {"quarantine", "wrap_then_strangle"}
        for record in bundle.triage_registry
    )
    assert (
        bundle.data_asset_inventory.summary["data_asset_inventory_unclassified_discovered_count"]
        == 0
    )
    assert (
        bundle.data_asset_inventory.summary[
            "processing_transform_inventory_unclassified_discovered_count"
        ]
        == 0
    )


def test_g0_does_not_mutate_source_truth_lattice_adapter_paths() -> None:
    g0 = _g0()
    lattice_path = REPO_ROOT / "architecture/production_quality/source_truth_lattice.toml"

    adapter_paths = g0.load_source_truth_adapter_paths(lattice_path)
    assert len(adapter_paths) == 9

    report = g0.validate_source_truth_lattice_adapter_paths(
        adapter_paths=[*adapter_paths, "layer3_g0_shadow_adapter"],
        baseline_adapter_paths=adapter_paths,
    )

    assert report.status == "fail"
    assert "layer3_g0_source_truth_lattice_mutated_in_g0" in _issue_codes(report)


def test_status_composition_blocks_quarantine_and_premature_admission() -> None:
    g0 = _g0()

    matrix = g0.build_status_composition_matrix()
    report = g0.validate_status_composition_matrix(
        matrix,
        cases=[
            {
                "case_id": "quarantine_dominates_admission",
                "quarantine_check": "blocked",
                "admission_state": "admitted",
                "expected_issue_code": "layer3_g0_quarantined_source_admitted",
            },
            {
                "case_id": "promotion_before_g4",
                "conformance_status": "not_run_pre_adapter",
                "promotion_state": "governed_promoted",
                "expected_issue_code": "layer3_g0_status_composition_missing",
            },
        ],
    )

    assert len(matrix.rules) == 10
    assert report.status == "fail"
    assert "layer3_g0_quarantined_source_admitted" in _issue_codes(report)
    assert "layer3_g0_status_composition_missing" in _issue_codes(report)


def test_import_policy_constitution_conflict_must_be_recorded_as_followup() -> None:
    g0 = _g0()
    payload = {
        "adr_id": "0175",
        "adr_status": "Proposed",
        "import_policy_constitution_conflict_recorded": False,
        "policy_toml_pdc_allowlist_narrowing_followup_recorded": False,
        "registry_crosswalk_clarification_recorded": True,
        "open_questions_mode": "tracked_empirically_open",
        "human_acceptance_ref": None,
    }

    report = g0.validate_governance_followups(payload)

    assert report.status == "fail"
    assert "layer3_g0_import_policy_constitution_conflict_unrecorded" in _issue_codes(report)


def test_registry_crosswalk_clarifies_preservation_vs_admission_registry() -> None:
    g0 = _g0()
    payload = {
        "adr_id": "0175",
        "adr_status": "Proposed",
        "import_policy_constitution_conflict_recorded": True,
        "policy_toml_pdc_allowlist_narrowing_followup_recorded": True,
        "registry_crosswalk_clarification_recorded": False,
        "open_questions_mode": "tracked_empirically_open",
        "human_acceptance_ref": None,
    }

    report = g0.validate_governance_followups(payload)

    assert report.status == "fail"
    assert "layer3_g0_registry_conflation_unrecorded" in _issue_codes(report)


def test_adr_acceptance_requires_human_principal_ref() -> None:
    g0 = _g0()
    payload = _fixture("malformed_adr_missing_human_acceptance.json")["payload"]

    report = g0.validate_layer3_g0_adr(payload)

    assert report.status == "fail"
    assert "layer3_g0_adr_human_acceptance_missing" in _issue_codes(report)


def test_first_vertical_case_keeps_corpus_case_id_and_construct_bundle_id_distinct() -> None:
    g0 = _g0()
    record = g0.FirstVerticalCaseRecord.model_validate(
        {
            "case_ref": "architecture/policy_design_case/layer3_first_vertical_case.json",
            "first_vertical_corpus_case_id": "ua-msme-affordable-loans-2022",
            "first_vertical_construct_bundle_id": "ukrainian_msme_credit_constructs",
            "authority_posture": "not_attempted_g0_pre_adapter",
        }
    )

    assert record.first_vertical_corpus_case_id == "ua-msme-affordable-loans-2022"
    assert record.first_vertical_construct_bundle_id == "ukrainian_msme_credit_constructs"

    report = g0.validate_first_vertical_case_record(
        {
            "case_ref": "architecture/policy_design_case/layer3_first_vertical_case.json",
            "first_vertical_corpus_case_id": "ukrainian_msme_credit_constructs",
            "first_vertical_construct_bundle_id": "ukrainian_msme_credit_constructs",
            "authority_posture": "not_attempted_g0_pre_adapter",
        }
    )

    assert report.status == "fail"
    assert "layer3_g0_first_case_id_mismatch" in _issue_codes(report)


def test_g0_requires_five_health_metrics_including_search_recall() -> None:
    g0 = _g0()
    bundle = g0.build_layer3_g0_bundle(REPO_ROOT)
    actual_metric_ids = [ledger.metric_id for ledger in bundle.health_metric_ledgers]

    assert {
        "schema_version": g0.LAYER3_G0_SCHEMA_VERSION,
        "rule_version": g0.LAYER3_G0_RULE_VERSION,
        "health_metric_ledger_count": len(actual_metric_ids),
        "health_metric_ids": actual_metric_ids,
    } == {
        "schema_version": EXPECTED_V2_SCHEMA_VERSION,
        "rule_version": EXPECTED_V2_RULE_VERSION,
        "health_metric_ledger_count": 5,
        "health_metric_ids": EXPECTED_HEALTH_METRICS,
    }


def test_discovery_postures_compose_with_status_lattice() -> None:
    g0 = _g0()
    matrix = g0.build_status_composition_matrix()
    actual_rule_ids = {rule.rule_id for rule in matrix.rules}

    assert actual_rule_ids >= EXPECTED_DISCOVERY_STATUS_RULE_IDS


def test_grounding_search_ledger_required_for_no_hit_abstention() -> None:
    g0 = _g0()

    _assert_v2_fixture_fails(
        g0,
        "malformed_search_no_ledger_abstention.json",
        "validate_grounding_search_discipline_payload",
    )


def test_known_groundable_seed_miss_blocks_domain_ceiling() -> None:
    g0 = _g0()

    _assert_v2_fixture_fails(
        g0,
        "malformed_search_seed_recall_miss_domain_ceiling.json",
        "validate_grounding_search_discipline_payload",
    )


def test_stale_index_blocks_abstention_and_free_growth() -> None:
    g0 = _g0()

    _assert_v2_fixture_fails(
        g0,
        "malformed_index_stale_free_growth.json",
        "validate_grounding_search_discipline_payload",
    )


def test_free_growth_fixture_requires_index_refresh_executable_use_and_no_code_change() -> None:
    g0 = _g0()
    valid_fixture = _fixture("valid_free_growth_metric_binding_fixture.json")["payload"][
        "free_growth_fixtures"
    ][0]
    assert valid_fixture["index_refresh_command_ref"]
    assert valid_fixture["expected_executable_use_path"]
    assert valid_fixture["no_code_change_assertion"] is True

    _assert_v2_fixture_fails(
        g0,
        "malformed_free_growth_discoverable_but_not_executable.json",
        "validate_grounding_search_discipline_payload",
    )


def test_mechanism_generality_fixture_requires_two_distinct_requests() -> None:
    g0 = _g0()

    _assert_v2_fixture_fails(
        g0,
        "malformed_mechanism_generality_single_request.json",
        "validate_grounding_search_discipline_payload",
    )


def test_data_asset_port_requires_source_contract_readiness() -> None:
    g0 = _g0()
    fixture = _fixture("malformed_data_asset_missing_source_contract_readiness.json")

    report = g0.validate_data_asset_inventory_payload(fixture["payload"])

    assert report.status == "fail"
    assert set(fixture["expected_issue_codes"]) <= _issue_codes(report)


def test_data_asset_port_reads_legacy_readiness_ref_as_unverified() -> None:
    g0 = _g0()
    manifest_ref = "repo://production_data/manifest.json"

    port = g0.DataAssetPort.model_validate(
        {
            "asset_id": "production-data-curated",
            "data_kind": "data_asset",
            "path": "production_data/curated",
            "owner_ref": None,
            "lineage_ref": manifest_ref,
            "rights_ref": manifest_ref,
            "freshness_ref": manifest_ref,
            "fitness_ref": manifest_ref,
            "contamination_check_ref": manifest_ref,
            "source_contract_ref": "source-contract://fabric/production-data-curated",
            "source_contract_readiness": (
                "source-contract-readiness://fabric/production-data-curated"
            ),
            "index_refs": ["production-data-manifest-index"],
            "port_ids": ["DESIGNER_ITSELF.cluster_evidence"],
        }
    )

    assert (
        port.source_contract_readiness.schema_version
        == "policyos.layer3.g0.source_contract_readiness.v2"
    )
    assert port.source_contract_readiness.status == "not_established"
    assert (
        port.source_contract_readiness.evidence_ref
        == "source-contract-readiness://fabric/production-data-curated"
    )
    with pytest.raises(
        ValidationError,
        match="positive source readiness requires a content-bound physical asset receipt",
    ):
        g0.SourceContractReadinessRecord(status="recomputed")


def test_data_asset_port_does_not_promote_a_v1_positive_readiness_record() -> None:
    g0 = _g0()
    port = g0.DataAssetPort.model_validate(
        {
            "asset_id": "production-data-legacy-positive",
            "data_kind": "data_asset",
            "path": "production_data/legacy.json",
            "owner_ref": "repo://production_data/legacy-contract.json#/owner",
            "lineage_ref": "repo://production_data/legacy.json",
            "rights_ref": "repo://production_data/legacy-contract.json#/terms",
            "freshness_ref": "repo://production_data/legacy.json",
            "fitness_ref": "repo://production_data/legacy.json",
            "contamination_check_ref": "repo://production_data/legacy.json",
            "source_contract_ref": "source-contract://legacy",
            "source_contract_readiness": {
                "schema_version": "policyos.layer3.g0.source_contract_readiness.v1",
                "status": "recomputed",
                "evidence_ref": "sha256:" + "a" * 64,
                "source_contract_binding_ref": "production_data:legacy-binding",
            },
            "index_refs": ["production-data-manifest-index"],
            "port_ids": ["DESIGNER_ITSELF.cluster_evidence"],
        }
    )

    assert port.source_contract_readiness.schema_version == (
        "policyos.layer3.g0.source_contract_readiness.v2"
    )
    assert port.source_contract_readiness.status == "not_established"
    assert port.source_contract_readiness.evidence_ref is None
    assert port.source_contract_readiness.source_contract_binding_ref is None


def test_g0_data_asset_ports_cover_every_asset_and_do_not_invent_source_authority() -> None:
    g0 = _g0()
    bundle = g0.build_layer3_g0_bundle(REPO_ROOT)

    assets = {asset.asset_id: asset for asset in bundle.data_asset_inventory.data_assets}
    ports = {port.asset_id: port for port in bundle.data_asset_ports}
    production_asset_ids = {
        asset.asset_id
        for asset in bundle.data_asset_inventory.data_assets
        if asset.owning_root == "production_data"
    }

    assert set(ports) == set(assets)
    assert all(assets[asset_id].owner_evidence_ref is None for asset_id in assets)
    assert all(assets[asset_id].rights_evidence_ref is None for asset_id in assets)
    assert all(ports[asset_id].owner_ref is None for asset_id in assets)
    assert all(ports[asset_id].rights_ref is None for asset_id in assets)
    assert all(ports[asset_id].source_contract_ref is None for asset_id in production_asset_ids)
    assert all(
        ports[asset_id].source_contract_readiness.status == "not_established"
        for asset_id in production_asset_ids
    )
    assert all(
        ports[asset_id].source_contract_readiness.status == "not_required"
        for asset_id in set(assets) - production_asset_ids
    )
    assert bundle.readiness_manifest.counts[
        "data_asset_source_contract_readiness_required_count"
    ] == len(production_asset_ids)
    assert bundle.readiness_manifest.counts["data_asset_source_contract_readiness_coverage"] == 0.0
    assert (
        bundle.readiness_manifest.counts["data_asset_source_contract_readiness_status"]
        == "not_established"
    )


def _positive_source_contract_index(tmp_path: Path, dataset_id: str) -> Any:
    from polisyos.fabric import SourceContract
    from polisyos.runtime.quality.production_data_contract_index import (
        ProductionDataContractIndex,
    )

    root = tmp_path / "production_data"
    curated = root / "canonical/test/policy_engine_data/curated"
    curated.mkdir(parents=True)
    (root / "datasets_v1").mkdir(parents=True)
    asset_path = f"production_data/{dataset_id}.json"
    asset_bytes = json.dumps(
        {"dataset_id": dataset_id, "rows": [{"value": 1}]}, sort_keys=True
    ).encode()
    (tmp_path / asset_path).write_bytes(asset_bytes)
    source_contract_ref = "source_contract.layer3_asset_test.v1"
    connector_id = "layer3.test"
    profile_id = "layer3_asset_test"
    contract_payload = json.loads(
        (REPO_ROOT / "schemas/snapshots/fabric/source_contracts_v2.json").read_text(
            encoding="utf-8"
        )
    )["contracts"]["ckan.catalog.generic"]["contract"]
    contract_payload["id"] = source_contract_ref
    contract_payload["version"] = "1.0.0"
    contract_payload["status"] = "active"
    contract_payload["source"] = {
        **contract_payload["source"],
        "connector_id": connector_id,
        "dataset_pattern": dataset_id,
        "profile_id": profile_id,
    }
    contract_payload["terms"] = {
        **contract_payload["terms"],
        "allowed_uses": ["policy_analysis"],
    }
    source_contract_record = SourceContract.model_validate(contract_payload).to_snapshot_record()
    files = {
        "data_contracts.json": {
            "schema_version": "1.0",
            "contracts": [
                {
                    "contract_id": "contract.layer3_asset_test",
                    "source_family": "layer3_asset_test",
                    "source_contract_ref": source_contract_ref,
                }
            ],
        },
        "source_bindings.json": {
            "schema_version": "1.0",
            "bindings": [
                {
                    "binding_id": "binding.layer3_asset_test",
                    "contract_id": "contract.layer3_asset_test",
                    "scenario_source_family": "layer3_asset_test",
                    "connector_id": connector_id,
                    "dataset_id": dataset_id,
                    "profile_id": profile_id,
                    "asset_path": asset_path,
                    "asset_size_bytes": len(asset_bytes),
                    "asset_content_hash": "sha256:" + hashlib.sha256(asset_bytes).hexdigest(),
                }
            ],
        },
        "source_contracts_v2.json": {
            "schema_version": "fabric.source_contract.v2",
            "contracts": {source_contract_ref: source_contract_record},
        },
    }
    for name, payload in files.items():
        (curated / name).write_text(json.dumps(payload), encoding="utf-8")
    required_files = list(files)
    (root / "manifest.json").write_text(
        json.dumps(
            {
                "schema_version": "1.0",
                "generated_at": "2026-05-01T00:00:00Z",
                "bundles": {
                    "curated": {
                        "role": "fabric_curated_catalog",
                        "version_id": "test",
                        "readiness": "ready",
                        "path": "canonical/test/policy_engine_data/curated",
                        "required_files": required_files,
                        "artifact_checksums": {
                            name: "sha256:"
                            + hashlib.sha256((curated / name).read_bytes()).hexdigest()
                            for name in required_files
                        },
                    },
                    "datasets": {
                        "role": "dataset_catalog_snapshot",
                        "version_id": "datasets_v1",
                        "readiness": "ready",
                        "source_family": "datasets",
                        "path": "datasets_v1",
                    },
                },
            }
        ),
        encoding="utf-8",
    )
    return ProductionDataContractIndex.load(root)


def test_g0_builds_source_readiness_from_native_content_verified_contract(tmp_path: Path) -> None:
    g0 = _g0()
    dataset_id = "layer3-asset-test"
    index = _positive_source_contract_index(tmp_path, dataset_id)
    candidates = [
        candidate
        for candidate in index.candidates
        if candidate.raw_source_binding.get("dataset_id") == dataset_id
    ]
    assert len(candidates) == 1
    candidate = candidates[0]
    assert candidate.source_contract_validation["status"] == "pass"

    asset = g0.DataAssetInventoryEntry(
        asset_id=dataset_id,
        data_kind="data_asset",
        path="production_data/layer3-asset-test.json",
        owning_root="production_data",
        lineage_evidence_ref="repo://production_data/layer3-asset-test.json",
        freshness_evidence_ref="repo://production_data/layer3-asset-test.json",
        fitness_evidence_ref="repo://production_data/layer3-asset-test.json",
        contamination_check_ref="repo://production_data/layer3-asset-test.json",
    )

    port = g0.build_data_asset_port(asset, index, tmp_path)

    assert port.source_contract_required is True
    assert port.source_contract_ref == candidate.source_contract_ref
    assert port.source_contract_readiness.status == "recomputed"
    assert (
        port.source_contract_readiness.evidence_ref
        == candidate.source_contract_validation["computed_content_hash"]
    )
    assert port.source_contract_readiness.source_contract_binding_ref == candidate.candidate_ref
    assert (
        port.source_contract_readiness.asset_path_ref
        == "repo://production_data/layer3-asset-test.json"
    )
    assert (
        port.source_contract_readiness.asset_physical_path_ref
        == "repo://production_data/layer3-asset-test.json"
    )
    asset_bytes = (tmp_path / asset.path).read_bytes()
    assert port.source_contract_readiness.asset_size_bytes == len(asset_bytes)
    assert port.source_contract_readiness.asset_content_hash == (
        "sha256:" + hashlib.sha256(asset_bytes).hexdigest()
    )
    assert port.owner_ref and port.owner_ref.endswith("/owner")
    assert port.rights_ref and port.rights_ref.endswith("/terms")
    inventory = g0.DataAssetInventory(
        required_roots=[
            g0.RequiredDataAssetRoot(
                root_id="production_data",
                path="production_data",
                discovered_assets=[asset.path],
            )
        ],
        data_assets=[
            asset.model_copy(
                update={
                    "owner_evidence_ref": port.owner_ref,
                    "rights_evidence_ref": port.rights_ref,
                }
            )
        ],
    )

    report = g0.validate_data_asset_inventory_payload(inventory, data_asset_ports=[port])

    assert report.status == "pass", report.issues
    assert report.issues == []


def test_g0_source_readiness_requires_unchanged_canonical_asset_bytes_and_path(
    tmp_path: Path,
) -> None:
    g0 = _g0()
    dataset_id = "layer3-source-identity-test"
    index = _positive_source_contract_index(tmp_path, dataset_id)
    asset = g0.DataAssetInventoryEntry(
        asset_id=dataset_id,
        data_kind="data_asset",
        path=f"production_data/{dataset_id}.json",
        owning_root="production_data",
        lineage_evidence_ref=f"repo://production_data/{dataset_id}.json",
        freshness_evidence_ref=f"repo://production_data/{dataset_id}.json",
        fitness_evidence_ref=f"repo://production_data/{dataset_id}.json",
        contamination_check_ref=f"repo://production_data/{dataset_id}.json",
    )
    asset_file = tmp_path / asset.path
    original_bytes = asset_file.read_bytes()

    assert g0.build_data_asset_port(asset, index, tmp_path).source_contract_readiness.status == (
        "recomputed"
    )

    moved_asset = asset.model_copy(update={"path": "production_data/moved-source.json"})
    assert (
        g0.build_data_asset_port(moved_asset, index, tmp_path).source_contract_readiness.status
        == "not_established"
    )

    asset_file.unlink()
    assert g0.build_data_asset_port(asset, index, tmp_path).source_contract_readiness.status == (
        "not_established"
    )
    asset_file.write_bytes(original_bytes)

    modified_bytes = original_bytes.replace(b'"value": 1', b'"value": 2')
    assert modified_bytes != original_bytes
    assert len(modified_bytes) == len(original_bytes)
    asset_file.write_bytes(modified_bytes)
    assert g0.build_data_asset_port(asset, index, tmp_path).source_contract_readiness.status == (
        "not_established"
    )
    asset_file.write_bytes(original_bytes)

    moved_file = asset_file.with_name("moved-source.json")
    asset_file.rename(moved_file)
    assert g0.build_data_asset_port(asset, index, tmp_path).source_contract_readiness.status == (
        "not_established"
    )
    moved_file.rename(asset_file)

    foreign_file = tmp_path.parent / f"{tmp_path.name}-foreign-source.json"
    foreign_file.write_bytes(original_bytes)
    asset_file.unlink()
    asset_file.symlink_to(foreign_file)
    assert g0.build_data_asset_port(asset, index, tmp_path).source_contract_readiness.status == (
        "not_established"
    )
    asset_file.unlink()
    foreign_file.unlink()


def test_g0_drops_owner_rights_refs_when_source_contract_changes_after_index_read(
    tmp_path: Path,
    monkeypatch: Any,
) -> None:
    g0 = _g0()
    dataset_id = "layer3-source-change-test"
    index = _positive_source_contract_index(tmp_path, dataset_id)
    candidate = next(
        candidate
        for candidate in index.candidates
        if candidate.raw_source_binding.get("dataset_id") == dataset_id
    )
    source_contracts_path = index.source_contracts_path
    assert source_contracts_path is not None
    payload = json.loads(source_contracts_path.read_text(encoding="utf-8"))
    payload["contracts"][candidate.source_contract_ref]["contract"]["owner"] = "@different-owner"
    source_contracts_path.write_text(json.dumps(payload), encoding="utf-8")
    monkeypatch.setattr(
        g0,
        "_source_asset_content_receipt",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            AssertionError("contract denial must happen before source bytes are streamed")
        ),
    )
    asset = g0.DataAssetInventoryEntry(
        asset_id=dataset_id,
        data_kind="data_asset",
        path="production_data/layer3-source-change-test.json",
        owning_root="production_data",
        lineage_evidence_ref="repo://production_data/layer3-source-change-test.json",
        freshness_evidence_ref="repo://production_data/layer3-source-change-test.json",
        fitness_evidence_ref="repo://production_data/layer3-source-change-test.json",
        contamination_check_ref="repo://production_data/layer3-source-change-test.json",
    )

    port = g0.build_data_asset_port(asset, index, tmp_path)

    assert port.source_contract_readiness.status == "not_established"
    assert port.source_contract_ref is None
    assert port.owner_ref is None
    assert port.rights_ref is None


def test_g0_data_asset_inventory_requires_one_port_for_every_discovered_asset() -> None:
    g0 = _g0()
    inventory = g0.DataAssetInventory(
        data_assets=[
            g0.DataAssetInventoryEntry(
                asset_id="fixture-asset",
                data_kind="data_asset",
                path="tests/fixtures/asset.json",
                owning_root="tests/fixtures",
                lineage_evidence_ref="repo://tests/fixtures/asset.json",
                freshness_evidence_ref="repo://tests/fixtures/asset.json",
                fitness_evidence_ref="repo://tests/fixtures/asset.json",
                contamination_check_ref="repo://tests/fixtures/asset.json",
            )
        ]
    )

    report = g0.validate_data_asset_inventory_payload(inventory, data_asset_ports=[])

    assert report.status == "fail"
    assert "layer3_g0_data_asset_port_asset_mismatch" in _issue_codes(report)


def test_g0_inventory_rejects_same_count_asset_replacement_across_root_census() -> None:
    g0 = _g0()
    root_path = "tests/fixtures"
    expected_path = f"{root_path}/expected.json"
    replacement_path = f"{root_path}/replacement.json"
    inventory = g0.DataAssetInventory(
        required_roots=[
            g0.RequiredDataAssetRoot(
                root_id="fixture-root",
                path=root_path,
                discovered_assets=[expected_path],
            )
        ],
        data_assets=[
            g0.DataAssetInventoryEntry(
                asset_id="replacement-asset",
                data_kind="data_asset",
                path=replacement_path,
                owning_root=root_path,
                lineage_evidence_ref=f"repo://{root_path}/README.md",
                freshness_evidence_ref=f"repo://{root_path}/README.md",
                fitness_evidence_ref=f"repo://{root_path}/README.md",
                contamination_check_ref=f"repo://{root_path}/README.md",
            )
        ],
    )
    port = g0.DataAssetPort(
        asset_id="replacement-asset",
        data_kind="data_asset",
        path=replacement_path,
        lineage_ref=f"repo://{root_path}/README.md",
        freshness_ref=f"repo://{root_path}/README.md",
        fitness_ref=f"repo://{root_path}/README.md",
        contamination_check_ref=f"repo://{root_path}/README.md",
        source_contract_readiness={"status": "not_required"},
        index_refs=["fixture-index"],
        port_ids=["fixture.consumer"],
    )

    report = g0.validate_data_asset_inventory_payload(inventory, data_asset_ports=[port])

    census_issues = [
        issue for issue in report.issues if issue.code == "layer3_g0_data_asset_unclassified"
    ]
    assert report.status == "fail"
    assert {issue.path for issue in census_issues} == {
        "$.data_asset_inventory.data_assets[0].path",
        "$.data_asset_inventory.required_roots[0].discovered_assets",
    }


def test_g0_inventory_rejects_duplicate_root_and_asset_identities() -> None:
    g0 = _g0()
    asset_rows = []
    roots = []
    ports = []
    for index in range(2):
        root_path = f"tests/fixtures/root-{index}"
        asset_path = f"{root_path}/asset.json"
        roots.append(
            g0.RequiredDataAssetRoot(
                root_id="duplicate-root",
                path=root_path,
                discovered_assets=[asset_path],
            )
        )
        asset_rows.append(
            g0.DataAssetInventoryEntry(
                asset_id="duplicate-asset",
                data_kind="data_asset",
                path=asset_path,
                owning_root=root_path,
                lineage_evidence_ref=f"repo://{root_path}/README.md",
                freshness_evidence_ref=f"repo://{root_path}/README.md",
                fitness_evidence_ref=f"repo://{root_path}/README.md",
                contamination_check_ref=f"repo://{root_path}/README.md",
            )
        )
        ports.append(
            g0.DataAssetPort(
                asset_id="duplicate-asset",
                data_kind="data_asset",
                path=asset_path,
                lineage_ref=f"repo://{root_path}/README.md",
                freshness_ref=f"repo://{root_path}/README.md",
                fitness_ref=f"repo://{root_path}/README.md",
                contamination_check_ref=f"repo://{root_path}/README.md",
                source_contract_readiness={"status": "not_required"},
                index_refs=["fixture-index"],
                port_ids=[f"fixture.consumer.{index}"],
            )
        )
    inventory = g0.DataAssetInventory(required_roots=roots, data_assets=asset_rows)

    report = g0.validate_data_asset_inventory_payload(inventory, data_asset_ports=ports)

    unclassified_paths = {
        issue.path for issue in report.issues if issue.code == "layer3_g0_data_asset_unclassified"
    }
    assert report.status == "fail"
    assert "$.data_asset_inventory.required_roots[1]" in unclassified_paths
    assert "$.data_asset_inventory.data_assets[1]" in unclassified_paths


def test_g0_bundle_rejects_declared_readiness_from_a_manifest_path() -> None:
    g0 = _g0()
    bundle = g0.build_layer3_g0_bundle(REPO_ROOT)
    payload = bundle.model_dump(mode="json")
    production_port = next(
        port for port in payload["data_asset_ports"] if port["path"].startswith("production_data/")
    )
    manifest_ref = "repo://production_data/manifest.json"
    production_port.update(
        {
            "owner_ref": manifest_ref,
            "rights_ref": manifest_ref,
            "source_contract_ref": "source-contract://fabric/declared-without-artifact",
            "source_contract_readiness": {
                "schema_version": "policyos.layer3.g0.source_contract_readiness.v1",
                "status": "recomputed",
                "evidence_ref": manifest_ref,
            },
        }
    )

    report = g0.validate_layer3_g0_bundle(REPO_ROOT, payload)

    assert report.status == "fail"
    assert "layer3_g0_manifest_runtime_drift" in _issue_codes(report)
    assert "layer3_g0_data_asset_source_contract_readiness_not_established" in _issue_codes(report)


def test_engineering_quality_check_blocks_eager_or_unbounded_scans() -> None:
    g0 = _g0()

    _assert_v2_fixture_fails(
        g0,
        "malformed_engineering_quality_unbounded_scan.json",
        "validate_engineering_quality_check_payload",
    )


def test_no_hardcode_enumeration_lint_rejects_capability_lists() -> None:
    g0 = _g0()

    _assert_v2_fixture_fails(
        g0,
        "malformed_hardcoded_construct_list_unregistered.json",
        "validate_no_hardcode_enumeration_lint_payload",
        payload_key="no_hardcode_lint_report",
    )


def test_governed_vocabulary_exception_does_not_fail_lint() -> None:
    g0 = _g0()

    _assert_v2_fixture_passes(
        g0,
        "valid_discovery_search_minimal_bundle.json",
        "validate_no_hardcode_enumeration_lint_payload",
        payload_key="no_hardcode_lint_report",
    )


def test_discoverable_or_executable_resource_cannot_be_admitted_authority() -> None:
    g0 = _g0()

    _assert_v2_fixture_fails(
        g0,
        "malformed_discoverable_resource_admitted_authority.json",
        "validate_resource_discovery_inventory_payload",
    )


def test_g0_admits_zero_adapters() -> None:
    g0 = _g0()
    bundle = g0.build_layer3_g0_bundle(REPO_ROOT)

    assert {
        "schema_version": g0.LAYER3_G0_SCHEMA_VERSION,
        "no_adapter_admission_in_g0": getattr(g0, "NO_ADAPTER_ADMISSION_IN_G0", None),
        "admitted_adapter_count": sum(
            1 for record in bundle.adapter_admission_registry if record.admitted
        ),
    } == {
        "schema_version": EXPECTED_V2_SCHEMA_VERSION,
        "no_adapter_admission_in_g0": True,
        "admitted_adapter_count": 0,
    }


def test_no_hardcode_lint_scans_targeted_paths_and_reports_strangled_fallbacks() -> None:
    g0 = _g0()

    report = g0.build_no_hardcode_lint_report(REPO_ROOT)
    backlog = g0.build_hardcode_enumeration_backlog(REPO_ROOT)
    backlog_ids = {entry.backlog_id for entry in backlog.entries}
    violations_by_pattern = {violation.pattern: violation for violation in report.violations}

    assert report.status == "pass"
    assert report.scan_profile == "targeted_search_adapter_paths"
    assert "src/polisyos/runtime/quality/capability_index_compiler.py" in report.scanned_paths
    assert "src/polisyos/runtime/quality/capability_resolver.py" in report.scanned_paths
    assert "KNOWN_CONSTRUCTS" not in violations_by_pattern
    assert "REQUIRED_SCENARIO_FAMILY_CONSTRUCT_MAPPINGS" not in violations_by_pattern
    assert {violation.registered_backlog_ref for violation in report.violations} <= backlog_ids
    assert all(violation.fallback_forbidden for violation in report.violations)
    assert g0.validate_no_hardcode_enumeration_lint_payload(report).status == "pass"


def test_grounding_search_gate_accepts_valid_fixture_and_reports_pass_statuses() -> None:
    g0 = _g0()
    discipline = g0.build_grounding_search_contracts(REPO_ROOT)
    valid_bundle_payload = _fixture("valid_discovery_search_minimal_bundle.json")["payload"][
        "discovery_search_discipline"
    ]
    valid_free_growth_payload = _fixture("valid_free_growth_metric_binding_fixture.json")["payload"]

    bundle_report = g0.validate_grounding_search_discipline_payload(discipline)
    fixture_report = g0.validate_grounding_search_discipline_payload(valid_bundle_payload)
    free_growth_report = g0.validate_grounding_search_discipline_payload(valid_free_growth_payload)

    assert bundle_report.status == "pass"
    assert fixture_report.status == "pass"
    assert free_growth_report.status == "pass"
    assert bundle_report.summary["search_recall_seed_status"] == "pass"
    assert bundle_report.summary["index_freshness_status"] == "pass"
    assert bundle_report.summary["free_growth_fixture_status"] == "pass"
    assert bundle_report.summary["mechanism_generality_fixture_status"] == "pass"
    assert all(
        fixture.index_refresh_receipt_ref.startswith("receipt://")
        for fixture in discipline.free_growth_fixtures
    )


def test_source_contract_bound_data_seed_participates_in_recall_and_freshness_gate() -> None:
    g0 = _g0()

    discipline = g0.build_grounding_search_contracts(REPO_ROOT)
    source_contract_seed = next(
        seed
        for seed in discipline.recall_seeds
        if seed.seed_id == "production-data-source-contract-seed"
    )
    freshness_by_index = {record.index_id: record for record in discipline.index_freshness_records}

    assert source_contract_seed.target_resource_ref.startswith("source-contract://fabric/")
    assert source_contract_seed.required_index_refs == ["production-data-manifest-index"]
    assert freshness_by_index["production-data-manifest-index"].staleness_status == "fresh"
