from __future__ import annotations

import hashlib
import json
from pathlib import Path

from polisyos.data_forge.domains.catalog.batch.source_registry import load_source_registry
from polisyos.data_forge.domains.catalog.registry import CatalogSourceRegistryEntry
from polisyos.fabric.connectors.contracts import SourceContract, load_source_contracts
from polisyos.fabric.connectors.profiles.models import SourceProfile
from polisyos.fabric.connectors.profiles.registry import SourceProfileRegistry
from polisyos.fabric.connectors.profiles.resolver import resolve_connection_config
from polisyos.fabric.connectors.sources.eurostat import EurostatConnector
from polisyos.fabric.connectors.sources.wvs import WVSConnector
from tools.quality.validation import fabric_source_contracts

REPO_ROOT = Path(__file__).resolve().parents[3]


def _catalog_reconciliation_fixture() -> tuple[
    CatalogSourceRegistryEntry,
    SourceProfile,
    SourceContract,
]:
    template = next(
        contract
        for contract in fabric_source_contracts.build_source_contracts()
        if contract.source.connector_id == "worldbank.wdi"
    )
    source = next(
        row
        for row in fabric_source_contracts.load_catalog_source_registry().sources
        if row.connector_id == template.source.connector_id
        and row.profile_id == template.source.profile_id
    )
    profile = SourceProfileRegistry.get_instance().get(template.source.profile_id)
    assert profile is not None
    source_contract_source = template.source.model_copy(
        update={
            "source_url": "https://metadata.example.test/source-description",
        }
    )
    terms = template.terms.model_copy(update={"terms_url": "https://example.test/terms"})
    contract = template.model_copy(
        update={"source": source_contract_source, "terms": terms},
        deep=True,
    )
    return source, profile, contract


def test_catalog_reconciliation_binds_exact_pair_and_keeps_terms_unestablished() -> None:
    source, profile, contract = _catalog_reconciliation_fixture()

    report = fabric_source_contracts.build_catalog_source_contract_reconciliation(
        catalog_sources=(source,),
        contracts=(contract,),
        profiles=(profile,),
    )

    assert fabric_source_contracts.validate_catalog_source_contract_reconciliation(report) == []
    assert report["summary"]["structural_binding_complete"] is True
    assert report["summary"]["exact_connector_profile_contract_match_count"] == 1
    assert report["summary"]["profile_endpoint_compatible_entry_count"] == 1
    assert report["summary"]["rights_use_admissibility"] == "not_established"
    row = report["sources"][0]
    assert row["binding_status"] == "profile_base_compatible"
    assert row["contract"]["contract_id"] == contract.id
    assert row["contract"]["contract_version"] == contract.version
    assert row["contract"]["contract_content_hash"] == contract.content_hash
    assert row["contract"]["contract_status"] == "active"
    assert contract.content_hash.startswith("sha256:")
    assert contract.source.source_url != source.endpoint
    assert row["contract"]["source_contract_endpoint_field"] == "absent"
    assert row["catalog_family"] == source.family
    assert row["catalog_wave"] == source.wave
    assert row["supplier_declaration"]["status"] == "declaration_only"
    assert row["supplier_identity_status"] == "not_established"
    assert row["source_release_identity_status"] == "not_established"
    assert row["read_object_identity_status"] == "not_established"
    assert row["contract"]["replay"]["fixture_content_status"] == (
        "matches_contract_generated_fixture"
    )
    assert row["contract"]["replay"]["fixture_is_provider_observation"] is False
    assert row["contract"]["terms"] == {
        "authority_status": "not_established",
        "allowed_use_declarations": list(contract.terms.allowed_uses),
        "disallowed_use_declarations": list(contract.terms.disallowed_uses),
        "reference_present": True,
        "reference_is_independent_evidence": False,
    }
    assert "https://example.test/terms" not in json.dumps(report)
    assert row["live_availability"] == "not_checked"
    assert report["digest"] == fabric_source_contracts._checksum(
        {key: value for key, value in report.items() if key != "digest"}
    )


def test_reconciliation_checks_fixture_bytes_but_never_calls_them_a_provider_release(
    tmp_path: Path,
    monkeypatch,
) -> None:
    source, profile, contract = _catalog_reconciliation_fixture()
    fixture_ref = "tests/_data/fabric/shared/source_contracts/wdi-d08.replay.json"
    contract_payload = contract.model_dump(mode="json", by_alias=True)
    contract_payload["replay"]["fixture_ref"] = fixture_ref
    contract = SourceContract.model_validate(contract_payload)
    monkeypatch.setattr(fabric_source_contracts, "REPO_ROOT", tmp_path)
    fixture_path = tmp_path / fixture_ref
    fixture_path.parent.mkdir(parents=True)
    expected = fabric_source_contracts.source_replay_fixture_json(contract)
    fixture_path.write_text(expected, encoding="utf-8")

    report = fabric_source_contracts.build_catalog_source_contract_reconciliation(
        catalog_sources=(source,), contracts=(contract,), profiles=(profile,)
    )
    row = report["sources"][0]
    assert report["summary"]["contract_replay_fixture_matches"] == 1
    assert row["contract"]["replay"]["fixture_content_status"] == (
        "matches_contract_generated_fixture"
    )
    assert row["contract"]["replay"]["fixture_content_sha256"] == (
        "sha256:" + hashlib.sha256(expected.encode()).hexdigest()
    )
    assert row["source_release_identity_status"] == "not_established"
    assert row["read_object_identity_status"] == "not_established"
    assert row["contract"]["replay"]["fixture_is_provider_observation"] is False
    assert fabric_source_contracts.validate_catalog_source_contract_reconciliation(report) == []

    changed_payload = contract.model_dump(mode="json", by_alias=True)
    changed_payload["version"] = "2.0.0"
    changed_payload["terms"]["allowed_uses"] = ["different-declaration"]
    changed_contract = SourceContract.model_validate(changed_payload)
    assert changed_contract.content_hash != contract.content_hash
    changed_report = fabric_source_contracts.build_catalog_source_contract_reconciliation(
        catalog_sources=(source,), contracts=(changed_contract,), profiles=(profile,)
    )
    changed_row = changed_report["sources"][0]
    assert changed_row["endpoint"] == row["endpoint"]
    assert changed_row["contract"]["contract_version"] == "2.0.0"
    assert (
        changed_row["contract"]["contract_content_hash"] != row["contract"]["contract_content_hash"]
    )
    assert changed_row["contract"]["replay"]["fixture_content_status"] == (
        "matches_contract_generated_fixture"
    )
    assert changed_report["summary"]["rights_use_admissibility"] == "not_established"
    assert changed_row["source_release_identity_status"] == "not_established"

    fixture_path.unlink()
    missing_report = fabric_source_contracts.build_catalog_source_contract_reconciliation(
        catalog_sources=(source,), contracts=(contract,), profiles=(profile,)
    )
    missing_row = missing_report["sources"][0]
    assert missing_row["contract"]["replay"]["fixture_content_status"] == "missing"
    assert missing_row["binding_status"] == "blocked"
    assert "source_replay_fixture_unavailable" in {issue["code"] for issue in missing_row["issues"]}

    fixture_path.write_text(expected + "\n", encoding="utf-8")
    changed_bytes_report = fabric_source_contracts.build_catalog_source_contract_reconciliation(
        catalog_sources=(source,), contracts=(contract,), profiles=(profile,)
    )
    changed_bytes_row = changed_bytes_report["sources"][0]
    assert changed_bytes_row["contract"]["replay"]["fixture_content_status"] == "content_mismatch"
    assert changed_bytes_row["binding_status"] == "blocked"
    assert "source_replay_fixture_content_mismatch" in {
        issue["code"] for issue in changed_bytes_row["issues"]
    }


def test_catalog_reconciliation_rejects_endpoint_and_identity_ambiguity() -> None:
    source, profile, contract = _catalog_reconciliation_fixture()
    outside_endpoint = source.model_copy(
        update={"endpoint": "https://api.example.test/v10/records"}
    )
    duplicate_contract = contract.model_copy(deep=True)
    duplicate_profile = profile.model_copy(deep=True)

    report = fabric_source_contracts.build_catalog_source_contract_reconciliation(
        catalog_sources=(source, source.model_copy(deep=True)),
        contracts=(contract, duplicate_contract),
        profiles=(profile, duplicate_profile),
    )

    finding_codes = {finding["code"] for finding in report["findings"]}
    assert "duplicate_catalog_source_id" in finding_codes
    assert "duplicate_source_profile_id" in finding_codes
    assert "duplicate_source_contract_id" in finding_codes
    assert "duplicate_source_contract_binding" in finding_codes
    assert "source_profile_ambiguous" in finding_codes
    assert "source_contract_ambiguous" in finding_codes
    assert report["summary"]["structural_binding_complete"] is False

    endpoint_report = fabric_source_contracts.build_catalog_source_contract_reconciliation(
        catalog_sources=(outside_endpoint,),
        contracts=(contract,),
        profiles=(profile,),
    )
    endpoint_row = endpoint_report["sources"][0]
    assert endpoint_row["endpoint_binding_status"] == "outside_profile_base"
    assert endpoint_row["binding_status"] == "endpoint_unbound"
    assert "catalog_endpoint_outside_profile_base" in {
        finding["code"] for finding in endpoint_report["findings"]
    }
    assert fabric_source_contracts.validate_catalog_source_contract_reconciliation(
        endpoint_report
    ) == ["catalog-to-SourceContract reconciliation has unresolved bindings"]


def test_catalog_reconciliation_uses_exact_additional_endpoint_scopes() -> None:
    source, profile, contract = _catalog_reconciliation_fixture()
    additional_base = "https://api.example.test/v2"
    scoped_profile = profile.model_copy(
        update={"additional_endpoint_base_urls": (additional_base,)},
    )
    in_scope = source.model_copy(update={"endpoint": f"{additional_base}/records"})

    report = fabric_source_contracts.build_catalog_source_contract_reconciliation(
        catalog_sources=(in_scope,),
        contracts=(contract,),
        profiles=(scoped_profile,),
    )
    row = report["sources"][0]
    assert row["binding_status"] == "profile_base_compatible"
    assert row["profile_endpoint_bases"] == [profile.base_url, additional_base]
    assert row["endpoint_bound_base_url"] == additional_base
    assert fabric_source_contracts.validate_catalog_source_contract_reconciliation(report) == []

    outside = in_scope.model_copy(update={"endpoint": "https://api.example.test/v20/records"})
    outside_report = fabric_source_contracts.build_catalog_source_contract_reconciliation(
        catalog_sources=(outside,),
        contracts=(contract,),
        profiles=(scoped_profile,),
    )
    outside_row = outside_report["sources"][0]
    assert outside_row["endpoint_binding_status"] == "outside_profile_base"
    assert outside_row["endpoint_bound_base_url"] is None
    assert fabric_source_contracts.validate_catalog_source_contract_reconciliation(
        outside_report
    ) == ["catalog-to-SourceContract reconciliation has unresolved bindings"]


def test_catalog_reconciliation_reports_missing_and_wrong_connector_contracts() -> None:
    source, profile, contract = _catalog_reconciliation_fixture()
    missing_source = source.model_copy(
        update={
            "source_id": "missing_source",
            "connector_id": "absent.connector",
            "profile_id": "absent_profile",
        }
    )
    wrong_connector_contract = contract.model_copy(
        update={"source": contract.source.model_copy(update={"connector_id": "other.connector"})},
        deep=True,
    )

    missing_report = fabric_source_contracts.build_catalog_source_contract_reconciliation(
        catalog_sources=(missing_source,),
        contracts=(contract,),
        profiles=(profile,),
    )
    missing_codes = {finding["code"] for finding in missing_report["findings"]}
    assert "source_profile_missing" in missing_codes
    assert "source_contract_missing" in missing_codes
    assert missing_report["sources"][0]["contract"] is None
    assert missing_report["sources"][0]["terms_authority_status"] == "not_established"

    mismatch_report = fabric_source_contracts.build_catalog_source_contract_reconciliation(
        catalog_sources=(source,),
        contracts=(wrong_connector_contract,),
        profiles=(profile,),
    )
    assert "source_contract_connector_mismatch" in {
        finding["code"] for finding in mismatch_report["findings"]
    }


def test_catalog_reconciliation_cli_emits_full_current_denominators(capsys) -> None:
    exit_code = fabric_source_contracts.main(["--catalog-reconciliation"])
    captured = capsys.readouterr()
    report = json.loads(captured.out)

    assert exit_code == 1
    assert "unresolved bindings" in captured.err
    assert report["inputs"][0]["record_count"] == 35
    assert report["inputs"][1]["record_count"] == 20
    assert report["inputs"][2]["record_count"] == 38
    assert report["inputs"][0]["root"] == (
        "src/polisyos/data_forge/domains/catalog/source_registry.yaml"
    )
    assert report["inputs"][0]["file_type"] == "YAML"
    assert report["inputs"][1]["file_types"] == ["Python"]
    assert report["inputs"][1]["roots"] == [
        "tools/quality/validation/fabric_source_contracts.py::build_source_contracts",
        "src/polisyos/fabric/connectors/components.py::_builtin_components",
        "src/polisyos/fabric/connectors/sources/",
        "src/polisyos/fabric/connectors/sources/_contracts/__init__.py::ALL_SOURCE_CONTRACTS",
        "src/polisyos/fabric/connectors/contracts/source_contract.py::SourceContract",
        "src/polisyos/fabric/connectors/sdk/scaffold.py::build_source_contract_scaffold",
    ]
    assert report["inputs"][2]["file_type"] == "Python"
    assert report["inputs"][2]["roots"] == [
        "src/polisyos/fabric/connectors/profiles/models.py::SourceProfile",
        "src/polisyos/fabric/connectors/profiles/builtin_profiles.py::BUILTIN_PROFILES",
        "src/polisyos/fabric/connectors/profiles/registry.py::SourceProfileRegistry.snapshot_all",
    ]
    assert report["summary"]["shared_catalog_endpoint_binding_count"] == 7
    assert report["summary"]["exact_connector_profile_contract_match_count"] == 14
    assert report["summary"]["profile_endpoint_compatible_entry_count"] == 34
    assert report["summary"]["contract_replay_fixture_matches"] == 14
    assert report["summary"]["error_count"] == 23
    assert report["summary"]["structural_binding_complete"] is False
    assert report["summary"]["supplier_identity_not_established_entry_count"] == 35
    assert report["summary"]["source_release_identity_not_established_entry_count"] == 35
    assert report["summary"]["read_object_identity_not_established_entry_count"] == 35
    rows_by_source = {row["source_id"]: row for row in report["sources"]}
    for source_id in ("eurostat", "ukons"):
        row = rows_by_source[source_id]
        assert row["endpoint_binding_status"] == "within_profile_base"
        assert row["endpoint_bound_base_url"] in row["profile_endpoint_bases"]
        assert row["binding_status"] == "profile_base_compatible"
    assert rows_by_source["ukons"]["endpoint"] == ("https://api.beta.ons.gov.uk/v1/datasets")
    wvs_row = rows_by_source["wvs"]
    assert wvs_row["endpoint"] == "https://api.worldvaluessurvey.org/v1"
    assert wvs_row["endpoint_binding_status"] == "within_profile_base"
    assert wvs_row["endpoint_bound_base_url"] == "https://api.worldvaluessurvey.org/v1"
    assert wvs_row["binding_status"] == "profile_base_compatible"
    assert wvs_row["live_availability"] == "not_checked"
    assert wvs_row["supplier_identity_status"] == "not_established"
    assert wvs_row["source_release_identity_status"] == "not_established"
    assert wvs_row["read_object_identity_status"] == "not_established"
    eurostat_profile = SourceProfileRegistry.get_instance().get("eurostat_public")
    assert eurostat_profile is not None
    assert eurostat_profile.additional_endpoint_base_urls == (
        EurostatConnector._SDMX_BASE_URL,
        EurostatConnector._ASYNC_BASE_URL,
    )
    assert report["summary"]["rights_use_admissibility"] == "not_established"
    assert report["summary"]["terms_authority_not_established_entry_count"] == 35
    assert len({row["source_id"] for row in report["sources"]}) == 35
    worldbank_row = rows_by_source["worldbank"]
    assert worldbank_row["binding_status"] == "profile_base_compatible"
    assert worldbank_row["catalog_enabled"] is True
    assert worldbank_row["contract"]["contract_status"] == "active"
    assert worldbank_row["live_availability"] == "not_checked"
    assert worldbank_row["terms_authority_status"] == "not_established"
    assert worldbank_row["supplier_declaration"]["status"] == "declaration_only"
    assert worldbank_row["supplier_identity_status"] == "not_established"
    assert worldbank_row["source_release_identity_status"] == "not_established"
    assert worldbank_row["read_object_identity_status"] == "not_established"
    assert worldbank_row["contract"]["replay"]["fixture_content_status"] == (
        "matches_contract_generated_fixture"
    )
    assert worldbank_row["contract"]["replay"]["fixture_is_provider_observation"] is False
    assert worldbank_row["contract"]["terms"]["authority_status"] == "not_established"
    assert worldbank_row["contract"]["terms"]["reference_is_independent_evidence"] is False
    assert {
        "schema",
        "semantics",
        "security",
        "quality",
        "lineage",
        "replay",
        "freshness",
        "retention",
    } <= set(worldbank_row["contract"])
    outside_profile_findings = [
        finding
        for finding in report["findings"]
        if finding["code"] == "catalog_endpoint_outside_profile_base"
    ]
    assert outside_profile_findings == []
    assert fabric_source_contracts.validate_catalog_source_contract_reconciliation(report) == [
        "catalog-to-SourceContract reconciliation has unresolved bindings"
    ]


def test_wvs_registry_separates_retrieval_endpoint_from_documentation_url() -> None:
    source_registry_path = fabric_source_contracts.default_catalog_source_registry_path()
    source_registry = fabric_source_contracts.load_catalog_source_registry(source_registry_path)
    wvs_source = next(source for source in source_registry.sources if source.source_id == "wvs")
    wvs_profile = SourceProfileRegistry.get_instance().get("wvs_wave7")
    assert wvs_profile is not None

    expected_endpoint = "https://api.worldvaluessurvey.org/v1"
    expected_documentation_url = "https://www.worldvaluessurvey.org/WVSDocumentationWVL.jsp"
    assert wvs_source.endpoint == expected_endpoint
    assert wvs_source.documentation_url == expected_documentation_url
    assert wvs_profile.base_url == WVSConnector._BASE_URL == expected_endpoint
    assert resolve_connection_config(wvs_profile).url == expected_endpoint
    assert wvs_profile.source_url == "https://www.worldvaluessurvey.org"

    compatibility_path = source_registry_path.parent / "batch" / "source_registry.yaml"
    compatibility_registry = fabric_source_contracts.load_catalog_source_registry(
        compatibility_path
    )
    compatibility_wvs = next(
        source for source in compatibility_registry.sources if source.source_id == "wvs"
    )
    assert compatibility_wvs.endpoint == expected_endpoint
    assert compatibility_wvs.documentation_url == expected_documentation_url

    batch_registry = load_source_registry(compatibility_path)
    batch_wvs_source = next(source for source in batch_registry.sources if source.name == "wvs")
    assert batch_wvs_source.endpoint == expected_endpoint
    assert not hasattr(batch_wvs_source, "documentation_url")


def test_full_catalog_census_rejects_real_contract_and_profile_removals() -> None:
    full_report = fabric_source_contracts.build_catalog_source_contract_reconciliation()
    contracts = fabric_source_contracts.build_source_contracts()
    profiles = SourceProfileRegistry.get_instance().snapshot_all()

    assert full_report["inputs"][0]["record_count"] == 35
    assert full_report["inputs"][1]["record_count"] == len(contracts) == 20
    assert full_report["inputs"][2]["record_count"] == len(profiles) == 38
    full_rows = {row["source_id"]: row for row in full_report["sources"]}
    assert full_rows["worldbank"]["contract"] is not None
    contract_id = full_rows["worldbank"]["contract"]["contract_id"]
    assert full_rows["worldbank"]["binding_status"] == "profile_base_compatible"

    without_contract = tuple(contract for contract in contracts if contract.id != contract_id)
    contract_removed_report = fabric_source_contracts.build_catalog_source_contract_reconciliation(
        contracts=without_contract,
    )
    contract_removed_rows = {row["source_id"]: row for row in contract_removed_report["sources"]}
    worldbank_without_contract = contract_removed_rows["worldbank"]
    assert contract_removed_report["inputs"][0]["record_count"] == 35
    assert contract_removed_report["inputs"][1]["record_count"] == 19
    assert contract_removed_report["inputs"][2]["record_count"] == 38
    assert (
        contract_removed_report["summary"]["exact_connector_profile_contract_match_count"]
        == full_report["summary"]["exact_connector_profile_contract_match_count"] - 1
    )
    assert contract_removed_report["summary"]["error_count"] == (
        full_report["summary"]["error_count"] + 1
    )
    assert worldbank_without_contract["contract"] is None
    assert worldbank_without_contract["binding_status"] == "unmatched"
    assert "source_contract_missing" in {
        issue["code"] for issue in worldbank_without_contract["issues"]
    }
    assert worldbank_without_contract["live_availability"] == "not_checked"
    assert worldbank_without_contract["terms_authority_status"] == "not_established"
    assert contract_removed_report["digest"] != full_report["digest"]
    assert fabric_source_contracts.validate_catalog_source_contract_reconciliation(
        contract_removed_report
    ) == ["catalog-to-SourceContract reconciliation has unresolved bindings"]

    without_profile = tuple(
        profile for profile in profiles if profile.profile_id != "worldbank_wdi"
    )
    profile_removed_report = fabric_source_contracts.build_catalog_source_contract_reconciliation(
        profiles=without_profile,
    )
    profile_removed_rows = {row["source_id"]: row for row in profile_removed_report["sources"]}
    worldbank_without_profile = profile_removed_rows["worldbank"]
    assert profile_removed_report["inputs"][0]["record_count"] == 35
    assert profile_removed_report["inputs"][1]["record_count"] == 20
    assert profile_removed_report["inputs"][2]["record_count"] == 37
    assert (
        profile_removed_report["summary"]["exact_connector_profile_contract_match_count"]
        == (full_report["summary"]["exact_connector_profile_contract_match_count"])
    )
    assert profile_removed_report["summary"]["error_count"] == (
        full_report["summary"]["error_count"] + 1
    )
    assert worldbank_without_profile["contract"]["contract_status"] == "active"
    assert worldbank_without_profile["live_availability"] == "not_checked"
    assert worldbank_without_profile["terms_authority_status"] == "not_established"
    assert worldbank_without_profile["endpoint_binding_status"] == "profile_unavailable"
    assert "source_profile_missing" in {
        issue["code"] for issue in worldbank_without_profile["issues"]
    }
    assert profile_removed_report["digest"] != full_report["digest"]
    assert fabric_source_contracts.validate_catalog_source_contract_reconciliation(
        profile_removed_report
    ) == ["catalog-to-SourceContract reconciliation has unresolved bindings"]


def test_source_platform_report_is_fail_closed_ready() -> None:
    report = fabric_source_contracts.build_report()
    summary = report["summary"]

    assert report["schema_version"] == fabric_source_contracts.REPORT_SCHEMA_VERSION
    assert summary["production_connector_count"] == 20
    assert summary["source_contract_count"] == summary["production_connector_count"]
    assert summary["conformance_passed_count"] == summary["source_contract_count"]
    assert summary["conformance_error_count"] == 0
    assert summary["conformance_warning_count"] == 0
    assert summary["scorecard_count"] == summary["source_contract_count"]
    assert summary["replay_fixture_count"] == summary["source_contract_count"]
    assert summary["replay_fixture_artifact_count"] == summary["source_contract_count"]
    assert summary["non_replayable_reason_count"] == 0
    assert summary["field_access_policy_contract_count"] == summary["source_contract_count"]
    assert summary["schema_field_policy_coverage_count"] == summary["source_contract_count"]
    assert fabric_source_contracts.validate_report(report, fail_closed=True) == []
    assert all(row["profile_present"] for row in report["profile_compatibility_matrix"])


def test_source_contract_snapshot_carries_phase5_evidence() -> None:
    payload = json.loads(fabric_source_contracts.source_contract_snapshot_json())
    contracts = load_source_contracts(payload)

    assert len(contracts) == 20
    assert {contract.schema_version for contract in contracts} == {
        fabric_source_contracts.SOURCE_CONTRACT_SCHEMA_VERSION
    }
    assert all(contract.owner and contract.reviewer for contract in contracts)
    assert all(contract.source.profile_id for contract in contracts)
    assert all(contract.quality.contract_ref for contract in contracts)
    assert all(contract.quality.required_checks for contract in contracts)
    assert all("bounded_reads" in contract.quality.required_checks for contract in contracts)
    assert all(contract.replay.required for contract in contracts)
    assert all(contract.replay.fixture_ref for contract in contracts)
    assert not any(contract.replay.non_replayable_reason for contract in contracts)
    assert all(contract.lineage.seed_node_kind for contract in contracts)
    assert all(contract.security.classification for contract in contracts)
    assert all(contract.security.field_policies for contract in contracts)
    assert all(contract.processing.guarantee_value for contract in contracts)
    assert all(contract.processing.idempotency.key_fields for contract in contracts)
    assert all(contract.processing.idempotency.dedupe_window_seconds > 0 for contract in contracts)
    assert all(
        contract.processing.idempotency.replay_retention_days >= 30 for contract in contracts
    )
    assert all(contract.retention.artifact_retention_days >= 30 for contract in contracts)
    assert all(contract.sla.availability_target > 0.0 for contract in contracts)


def test_scorecard_snapshot_covers_required_dimensions() -> None:
    payload = json.loads(fabric_source_contracts.source_scorecard_snapshot_json())
    scorecards = payload["scorecards"]

    assert len(scorecards) == 20
    for scorecard in scorecards.values():
        assert scorecard["window"] == "rolling_30d"
        assert {metric["name"] for metric in scorecard["metrics"]} == {
            "freshness",
            "reliability",
            "schema_drift",
            "quality",
            "contract_violations",
            "quarantine_rate",
            "replay_success",
            "latency",
            "source_trust",
        }
    markdown = fabric_source_contracts.render_source_platform_markdown()
    assert "| Source contract | Window | Freshness | Reliability |" in markdown
    assert "| Contract | Connector | Profile | Guarantee | Dedupe window |" in (markdown)


def test_checked_in_source_platform_artifacts_are_current() -> None:
    assert (
        fabric_source_contracts.SOURCE_CONTRACT_SNAPSHOT.read_text(encoding="utf-8")
        == fabric_source_contracts.source_contract_snapshot_json()
    )
    assert (
        fabric_source_contracts.SOURCE_SCORECARD_SNAPSHOT.read_text(encoding="utf-8")
        == fabric_source_contracts.source_scorecard_snapshot_json()
    )
    assert (
        fabric_source_contracts.SOURCE_PLATFORM_DOC.read_text(encoding="utf-8")
        == fabric_source_contracts.render_source_platform_markdown()
    )
    for filename, expected in fabric_source_contracts.expected_source_replay_fixtures().items():
        fixture_path = fabric_source_contracts.SOURCE_REPLAY_FIXTURE_DIR / filename
        assert fixture_path.read_text(encoding="utf-8") == expected
    assert fabric_source_contracts.check_artifacts() == []


def test_source_contract_gate_updates_and_checks_temp_artifacts(tmp_path: Path) -> None:
    snapshot_path = tmp_path / "source_contracts_v2.json"
    scorecard_path = tmp_path / "source_scorecards.json"
    docs_path = tmp_path / "source-platform.md"
    fixture_dir = tmp_path / "fixtures"

    fabric_source_contracts.update_artifacts(
        snapshot_path=snapshot_path,
        scorecard_path=scorecard_path,
        docs_path=docs_path,
        fixture_dir=fixture_dir,
    )

    assert (
        fabric_source_contracts.check_artifacts(
            snapshot_path=snapshot_path,
            scorecard_path=scorecard_path,
            docs_path=docs_path,
            fixture_dir=fixture_dir,
        )
        == []
    )
    parsed = json.loads(snapshot_path.read_text(encoding="utf-8"))
    assert (
        len(
            [SourceContract.model_validate(row["contract"]) for row in parsed["contracts"].values()]
        )
        == 20
    )
    assert "## Source Scorecards" in docs_path.read_text(encoding="utf-8")
    assert len(list(fixture_dir.glob("*.replay.json"))) == 20


def test_source_contract_gate_detects_drift(tmp_path: Path) -> None:
    manifest_path = tmp_path / "source_contracts_v2.json"
    scorecard_path = tmp_path / "source_scorecards.json"
    docs_path = tmp_path / "source-platform.md"
    manifest_path.write_text("{}", encoding="utf-8")
    scorecard_path.write_text(
        fabric_source_contracts.source_scorecard_snapshot_json(),
        encoding="utf-8",
    )
    docs_path.write_text(
        fabric_source_contracts.render_source_platform_markdown(),
        encoding="utf-8",
    )

    drift = fabric_source_contracts.check_artifacts(
        snapshot_path=manifest_path,
        scorecard_path=scorecard_path,
        docs_path=docs_path,
    )

    assert drift == [f"source contract snapshot out of date: {manifest_path}"]


def test_fail_closed_main_checks_committed_evidence() -> None:
    assert fabric_source_contracts.main(["--fail-closed"]) == 0


def test_validate_report_rejects_count_and_fail_closed_errors() -> None:
    assert fabric_source_contracts.validate_report(
        {
            "summary": {
                "production_connector_count": 2,
                "source_contract_count": 1,
                "conformance_error_count": 0,
                "replay_fixture_count": 1,
                "non_replayable_reason_count": 0,
                "field_access_policy_contract_count": 1,
                "schema_field_policy_coverage_count": 1,
            }
        }
    ) == [
        "production connector count does not match SourceContract count",
        "Fabric source-selection state machine contract failed",
    ]

    assert fabric_source_contracts.validate_report(
        {
            "summary": {
                "production_connector_count": 1,
                "source_contract_count": 1,
                "conformance_error_count": 1,
                "replay_fixture_count": 1,
                "non_replayable_reason_count": 0,
                "field_access_policy_contract_count": 1,
                "schema_field_policy_coverage_count": 1,
            }
        },
        fail_closed=True,
    ) == [
        "Fabric source-selection state machine contract failed",
        "conformance errors present in fail-closed mode",
    ]
