from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
from copy import deepcopy
from datetime import UTC, datetime
from functools import lru_cache
from itertools import permutations
from pathlib import Path
from typing import Any

import pytest

from polisyos.core.canon import content_hash as core_content_hash
from polisyos.data_requirement import DataRequirementCompiler, DataRequirementSpec
from polisyos.ir.model_layer.canon import CanonSpec, to_canonical_bytes
from polisyos.runtime.quality import production_data_contract_index as contract_index
from polisyos.runtime.quality.production_data_contract_index import (
    PRODUCTION_DATA_CONTRACT_INDEX_SCHEMA_VERSION,
    ProductionDataContractIndex,
    SourceContractScopeContext,
)
from polisyos.runtime.quality.scenario_evidence_contract import (
    DATA_REQUIRED_FACETS,
    ScenarioEvidenceRequirement,
)

REPO_ROOT = Path(__file__).resolve().parents[4]


@pytest.mark.parametrize("order", ["fabric_first", "index_first"])
def test_contract_index_source_contract_validation_is_import_order_independent(
    order: str,
) -> None:
    script = """
import json
import sys
from pathlib import Path

order = sys.argv[1]
if order == "fabric_first":
    import polisyos.fabric
    from polisyos.runtime.quality import production_data_contract_index as index
else:
    from polisyos.runtime.quality import production_data_contract_index as index

payload = json.loads(Path(sys.argv[2]).read_text(encoding="utf-8"))
contract = payload["contracts"]["ckan.catalog.generic"]["contract"]
validated = index._validate_source_contract_model(contract)
assert validated.id == contract["id"]
"""
    env = {**os.environ, "PYTHONDONTWRITEBYTECODE": "1", "PYTHONPATH": str(REPO_ROOT / "src")}
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            script,
            order,
            str(REPO_ROOT / "schemas/snapshots/fabric/source_contracts_v2.json"),
        ],
        cwd=REPO_ROOT,
        env=env,
        capture_output=True,
        check=False,
        text=True,
    )

    assert result.returncode == 0, result.stderr


def test_contract_index_maps_curated_source_binding_to_scenario_family(
    tmp_path: Path,
) -> None:
    root = _production_root(
        tmp_path,
        contracts=[
            _complete_contract(
                contract_id="contract.credit_registry",
                source_family="credit_program_registry",
            )
        ],
        bindings=[
            {
                "binding_id": "binding.credit_registry",
                "contract_id": "contract.credit_registry",
                "scenario_source_family": "credit_program_registry",
                "connector_id": "ministry.credit_registry",
                "dataset_id": "wartime_credit_programs",
            }
        ],
    )

    report = ProductionDataContractIndex.load(root).build_scenario_binding_report(
        _scenario_contract(_requirement("credit_program_registry"))
    )

    assert report["schema_version"] == PRODUCTION_DATA_CONTRACT_INDEX_SCHEMA_VERSION
    assert report["capability_reality_status"] == "implemented"
    assert report["requirement_source"] == "compiled_data_requirement_spec"
    assert report["compiled_data_requirement_specs"][0]["required_data_families"] == [
        "credit_program_registry"
    ]
    assert "source_contract_binding" in report["runtime_authority_envelope"]["authoritative_for"]
    assert (
        "scenario_source_family_admissibility"
        not in report["runtime_authority_envelope"]["authoritative_for"]
    )
    assert (
        "scenario_family_authority_lookup"
        in report["runtime_authority_envelope"]["may_not_use_for"]
    )
    assert "legal_authority" in report["runtime_authority_envelope"]["may_not_use_for"]
    assert report["compatibility_projection"]["scenario_family_authority_status"] == (
        "sunset_projection_only"
    )
    finding = report["scenario_binding_findings"][0]
    binding = report["source_contract_bindings"][0]
    assert finding["requirement_id"] == (
        "scenario:ukraine_msme_wartime_credit_support:data:credit_program_registry"
    )
    assert finding["status"] == "satisfied"
    assert finding["binding_status"] == "selected"
    assert binding["binding_status"] == "selected"
    assert binding["data_requirement_id"] == finding["requirement_id"]
    assert finding["candidate_ref"] == (
        "production_data:curated:credit_program_registry:contract.credit_registry"
    )
    assert finding["missing_facets"] == []
    assert finding["claim_bindability_status"] == "claim_bound"


def test_contract_index_rejects_external_manifest_and_nearby_root_fallback(
    tmp_path: Path,
) -> None:
    sibling = _production_root(
        tmp_path / "valid-sibling",
        contracts=[
            _complete_contract(
                contract_id="contract.credit_registry",
                source_family="credit_program_registry",
            )
        ],
        bindings=[
            {
                "binding_id": "binding.credit_registry",
                "contract_id": "contract.credit_registry",
                "scenario_source_family": "credit_program_registry",
            }
        ],
    )
    sibling_curated = sibling / "canonical/local_data_20260501/policy_engine_data/curated"
    sibling_manifest = sibling / "manifest.json"
    sibling_payload = json.loads(sibling_manifest.read_text(encoding="utf-8"))
    sibling_payload["bundles"]["curated"]["path"] = str(sibling_curated)
    sibling_manifest.write_text(json.dumps(sibling_payload), encoding="utf-8")
    sibling_files = [
        sibling_manifest,
        sibling_curated / "data_contracts.json",
        sibling_curated / "source_bindings.json",
        sibling_curated / "source_contracts_v2.json",
    ]
    before = {file: file.read_bytes() for file in sibling_files}

    selected = tmp_path / "selected-root"
    selected.mkdir()
    (selected / "manifest.json").symlink_to(sibling_manifest)

    index = ProductionDataContractIndex.load(selected)

    assert index.manifest == {}
    assert index.candidates == ()
    assert index.data_contracts_path is None
    assert index.source_bindings_path is None
    assert index.source_contracts_path is None
    assert {file: file.read_bytes() for file in sibling_files} == before

    missing_root = tmp_path / "missing-root"
    missing = ProductionDataContractIndex.load(missing_root)
    assert missing.manifest == {}
    assert missing.candidates == ()
    assert missing.data_contracts_path is None
    assert missing.source_contracts_path is None
    assert not missing_root.exists()


def _assert_curated_input_unavailable(index: ProductionDataContractIndex) -> None:
    assert {row.bundle_role for row in index.candidates} == {"datasets"}
    finding = index.build_scenario_binding_report(
        _scenario_contract(_requirement("credit_program_registry"))
    )["scenario_binding_findings"][0]
    assert finding["binding_status"] == "blocked"
    assert finding["claim_bindability_status"] == "blocked"


def test_contract_index_rejects_escaping_bundle_selector(tmp_path: Path) -> None:
    contract = _complete_contract(
        contract_id="contract.credit_registry",
        source_family="credit_program_registry",
    )
    binding = {
        "binding_id": "binding.credit_registry",
        "contract_id": "contract.credit_registry",
        "scenario_source_family": "credit_program_registry",
    }
    selected = _production_root(
        tmp_path / "selected",
        contracts=[contract],
        bindings=[binding],
    )
    sibling = _production_root(
        tmp_path / "valid-sibling",
        contracts=[contract],
        bindings=[binding],
    )
    sibling_curated = sibling / "canonical/local_data_20260501/policy_engine_data/curated"
    sibling_files = [
        sibling_curated / "data_contracts.json",
        sibling_curated / "source_bindings.json",
        sibling_curated / "source_contracts_v2.json",
    ]
    before = {file: file.read_bytes() for file in sibling_files}

    manifest_path = selected / "manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["bundles"]["curated"]["path"] = "curated-link"
    manifest["bundles"]["curated"]["source_contracts_v2_path"] = str(
        sibling_curated / "source_contracts_v2.json"
    )
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    (selected / "curated-link").symlink_to(sibling_curated, target_is_directory=True)

    index = ProductionDataContractIndex.load(selected)

    assert index.data_contracts_path is None
    assert index.source_bindings_path is None
    assert index.source_contracts_path is None
    _assert_curated_input_unavailable(index)
    assert {file: file.read_bytes() for file in sibling_files} == before


def test_contract_index_rejects_escaped_individual_files(tmp_path: Path) -> None:
    contract = _complete_contract(
        contract_id="contract.credit_registry",
        source_family="credit_program_registry",
    )
    binding = {
        "binding_id": "binding.credit_registry",
        "contract_id": "contract.credit_registry",
        "scenario_source_family": "credit_program_registry",
    }
    curated_relative = "canonical/local_data_20260501/policy_engine_data/curated"

    for filename in ("data_contracts.json", "source_bindings.json", "source_contracts_v2.json"):
        case = tmp_path / f"case-{filename}"
        selected = _production_root(
            case / "selected",
            contracts=[contract],
            bindings=[binding],
        )
        sibling = _production_root(
            case / "sibling",
            contracts=[contract],
            bindings=[binding],
        )
        selected_file = selected / curated_relative / filename
        sibling_file = sibling / curated_relative / filename
        sibling_bytes = sibling_file.read_bytes()
        selected_file.unlink()
        selected_file.symlink_to(sibling_file)

        index = ProductionDataContractIndex.load(selected)

        assert sibling_file.read_bytes() == sibling_bytes
        if filename == "data_contracts.json":
            assert index.data_contracts_path is None
        elif filename == "source_bindings.json":
            assert index.source_bindings_path is None
        else:
            assert index.source_contracts_path is None
        _assert_curated_input_unavailable(index)


def test_contract_index_requires_expected_manifest_and_selector_kinds(
    tmp_path: Path,
) -> None:
    directory_manifest_root = tmp_path / "directory-manifest"
    (directory_manifest_root / "manifest.json").mkdir(parents=True)
    missing_manifest = ProductionDataContractIndex.load(directory_manifest_root)
    assert missing_manifest.manifest == {}
    assert missing_manifest.candidates == ()

    contract = _complete_contract(
        contract_id="contract.credit_registry",
        source_family="credit_program_registry",
    )
    binding = {
        "binding_id": "binding.credit_registry",
        "contract_id": "contract.credit_registry",
        "scenario_source_family": "credit_program_registry",
    }
    file_selector_root = _production_root(
        tmp_path / "file-selector",
        contracts=[contract],
        bindings=[binding],
    )
    selector_file = file_selector_root / "curated-selector.json"
    selector_file.write_text("{}", encoding="utf-8")
    manifest_path = file_selector_root / "manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["bundles"]["curated"]["path"] = "curated-selector.json"
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")

    file_selector = ProductionDataContractIndex.load(file_selector_root)

    assert file_selector.data_contracts_path is None
    assert file_selector.source_bindings_path is None
    assert file_selector.source_contracts_path is None
    _assert_curated_input_unavailable(file_selector)

    directory_source_selector_root = _production_root(
        tmp_path / "directory-source-selector",
        contracts=[contract],
        bindings=[binding],
    )
    source_curated = (
        directory_source_selector_root / "canonical/local_data_20260501/policy_engine_data/curated"
    )
    assert (source_curated / "source_contracts_v2.json").is_file()
    (directory_source_selector_root / "source-contracts-directory").mkdir()
    manifest_path = directory_source_selector_root / "manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["bundles"]["curated"]["source_contracts_v2_path"] = "source-contracts-directory"
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")

    directory_selector = ProductionDataContractIndex.load(directory_source_selector_root)

    assert directory_selector.source_contracts_path is None
    assert {row.bundle_role for row in directory_selector.candidates} == {"curated", "datasets"}
    finding = directory_selector.build_scenario_binding_report(
        _scenario_contract(_requirement("credit_program_registry"))
    )["scenario_binding_findings"][0]
    assert finding["binding_status"] == "rejected"
    assert finding["source_contract_validation"]["status"] == "missing"


def test_contract_index_requires_confined_regular_path_facets_and_preserves_refs(
    tmp_path: Path,
) -> None:
    contract = _complete_contract(
        contract_id="contract.credit_registry",
        source_family="credit_program_registry",
    )
    contract.pop("schema_ref")
    dictionary_uri = "https://catalog.example.invalid/dictionary/credit-registry/v1"
    contract["dictionary_ref"] = dictionary_uri
    binding = {
        "binding_id": "binding.credit_registry",
        "contract_id": "contract.credit_registry",
        "scenario_source_family": "credit_program_registry",
    }
    root = _production_root(tmp_path / "facet-root", contracts=[contract], bindings=[binding])
    curated = root / "canonical/local_data_20260501/policy_engine_data/curated"
    nearby = root.parent / "nearby"
    nearby.mkdir()
    nearby_schema = nearby / "schema.json"
    nearby_schema.write_text(json.dumps({"schema": "nearby"}), encoding="utf-8")
    outside_bytes = nearby_schema.read_bytes()

    def report_for_current_path() -> tuple[dict[str, Any], Any]:
        _declare_curated_digests(root)
        index = ProductionDataContractIndex.load(root)
        report = index.build_scenario_binding_report(
            _scenario_contract(_requirement("credit_program_registry"))
        )
        return report["scenario_binding_findings"][0], index.candidates[0]

    contract["schema_path"] = "../nearby/schema.json"
    (curated / "data_contracts.json").write_text(
        json.dumps({"schema_version": "1.0", "contracts": [contract]}),
        encoding="utf-8",
    )
    finding, candidate = report_for_current_path()
    assert "schema_ref" in finding["missing_facets"]
    assert "dictionary_ref" in candidate.present_facets
    assert candidate.facet_refs["dictionary_ref"] == dictionary_uri
    assert nearby_schema.read_bytes() == outside_bytes

    (root / "schema-directory").mkdir()
    contract["schema_path"] = "schema-directory"
    (curated / "data_contracts.json").write_text(
        json.dumps({"schema_version": "1.0", "contracts": [contract]}),
        encoding="utf-8",
    )
    finding, _ = report_for_current_path()
    assert "schema_ref" in finding["missing_facets"]

    (root / "schema.json").write_text(json.dumps({"schema": "selected"}), encoding="utf-8")
    contract["schema_path"] = "schema.json"
    (curated / "data_contracts.json").write_text(
        json.dumps({"schema_version": "1.0", "contracts": [contract]}),
        encoding="utf-8",
    )
    finding, _ = report_for_current_path()
    assert "schema_ref" not in finding["missing_facets"]


def test_contract_index_requires_every_declared_bundle_directory_with_empty_requirements(
    tmp_path: Path,
) -> None:
    root = _production_root(
        tmp_path,
        contracts=[
            _complete_contract(
                contract_id="contract.credit_registry",
                source_family="credit_program_registry",
            )
        ],
        bindings=[
            {
                "binding_id": "binding.credit_registry",
                "contract_id": "contract.credit_registry",
                "scenario_source_family": "credit_program_registry",
            }
        ],
    )
    outside = tmp_path / "outside"
    outside.mkdir()
    manifest_path = root / "manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["bundles"]["datasets"]["path"] = "../outside"
    manifest["bundles"]["datasets"]["required_files"] = []
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")

    index = ProductionDataContractIndex.load(root)

    assert {candidate.bundle_role for candidate in index.candidates} == {"curated"}
    assert index.bundle_artifact_integrity["datasets"]["status"] == "not_applicable"


def test_contract_index_verifies_parsed_json_bytes_before_candidate_selection(
    tmp_path: Path,
) -> None:
    root = _production_root(
        tmp_path,
        contracts=[
            _complete_contract(
                contract_id="contract.credit_registry",
                source_family="credit_program_registry",
            )
        ],
        bindings=[
            {
                "binding_id": "binding.credit_registry",
                "contract_id": "contract.credit_registry",
                "scenario_source_family": "credit_program_registry",
            }
        ],
    )
    manifest_path = root / "manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    curated = root / manifest["bundles"]["curated"]["path"]
    contracts_path = curated / "data_contracts.json"
    bindings_path = curated / "source_bindings.json"
    source_contracts_path = curated / "source_contracts_v2.json"

    def digest(path: Path) -> str:
        return "sha256:" + hashlib.sha256(path.read_bytes()).hexdigest()

    manifest["bundles"]["curated"]["artifact_checksums"] = {
        "data_contracts.json": digest(contracts_path),
        "source_bindings.json": digest(bindings_path),
        "source_contracts_v2.json": digest(source_contracts_path),
    }
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")

    changed = json.loads(contracts_path.read_text(encoding="utf-8"))
    changed["contracts"][0]["dictionary_ref"] = "sha256:" + "e" * 64
    contracts_path.write_text(json.dumps(changed), encoding="utf-8")
    assert changed["schema_version"] == "1.0"
    assert manifest["bundles"]["curated"]["version_id"] == "local_data_20260501"

    stale = ProductionDataContractIndex.load(root)
    assert {candidate.bundle_role for candidate in stale.candidates} == {"datasets"}
    assert stale.bundle_artifact_integrity["curated"]["status"] == "failed"
    assert stale.bundle_artifact_integrity["curated"]["failures"][0]["code"] == (
        "artifact_checksum_mismatch"
    )

    manifest["bundles"]["curated"]["artifact_checksums"]["data_contracts.json"] = digest(
        contracts_path
    )
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    current = ProductionDataContractIndex.load(root)
    assert {candidate.bundle_role for candidate in current.candidates} == {
        "curated",
        "datasets",
    }
    assert current.bundle_artifact_integrity["curated"]["status"] == "verified"


def test_contract_index_reports_missing_artifact_digests_as_unverified(
    tmp_path: Path,
) -> None:
    root = _production_root(
        tmp_path,
        declare_digests=False,
        contracts=[
            _complete_contract(
                contract_id="contract.credit_registry",
                source_family="credit_program_registry",
            )
        ],
        bindings=[
            {
                "binding_id": "binding.credit_registry",
                "contract_id": "contract.credit_registry",
                "scenario_source_family": "credit_program_registry",
            }
        ],
    )

    report = ProductionDataContractIndex.load(root).build_scenario_binding_report(
        _scenario_contract(_requirement("credit_program_registry"))
    )

    assert report["authority_eligible"] is False
    assert report["bundle_artifact_integrity"]["curated"]["status"] == "not_declared"
    assert len(report["bundle_artifact_integrity"]["curated"]["unverified_artifacts"]) == 3
    assert report["scenario_binding_findings"][0]["artifact_integrity"]["status"] == (
        "not_declared"
    )

    from polisyos.runtime.http.services.control.production_data import (
        build_production_data_fabric_trace,
    )

    for integrity in ("not_declared", "partial"):
        if integrity == "partial":
            _declare_curated_digests(root)
            manifest_path = root / "manifest.json"
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            del manifest["bundles"]["curated"]["artifact_checksums"]["source_bindings.json"]
            manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
            report = ProductionDataContractIndex.load(root).build_scenario_binding_report(
                _scenario_contract(_requirement("credit_program_registry"))
            )
        finding = report["scenario_binding_findings"][0]
        assert finding["artifact_integrity"]["status"] == integrity
        assert finding["status"] == "failed"
        assert finding["binding_status"] == "rejected"
        assert finding["blocker_code"] == "source_contract_artifact_unverified"
        assert report["source_contract_bindings"][0]["binding_status"] == "rejected"
        trace = build_production_data_fabric_trace(
            query_intent={},
            evidence_context={"bundles": {"curated": {"source_family": "credit_program_registry"}}},
            data_needs=[],
            fetch_plans=[],
            retrieval_telemetry={},
            materialization_refs={},
            expected_source_families=["credit_program_registry"],
            production_data_contract_binding_report=report,
        )
        assert trace["candidate_sources"]
        assert trace["selected_sources"] == []


def test_pathless_bundle_and_invalid_curated_json_cannot_supply_bindings(tmp_path: Path) -> None:
    root = _production_root(tmp_path, contracts=[], bindings=[])
    manifest_path = root / "manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    bundle = manifest["bundles"]["datasets"]
    del bundle["path"]
    bundle.update(_complete_contract(contract_id="inline", source_family="credit_program_registry"))
    bundle["source_contract"] = _default_source_contracts()[0]
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    curated = root / manifest["bundles"]["curated"]["path"]
    (curated / "data_contracts.json").write_bytes(b"{")
    _declare_curated_digests(root)
    index = ProductionDataContractIndex.load(root)
    assert not index.candidates
    assert index.bundle_artifact_integrity["curated"]["failures"] == [
        {
            "code": "artifact_read_failed",
            "artifact": "data_contracts.json",
            "reason": "invalid_json",
        }
    ]


def test_contract_index_checks_selected_alias_without_cross_role_selector_poisoning(
    tmp_path: Path,
) -> None:
    root = _production_root(
        tmp_path,
        contracts=[
            _complete_contract(
                contract_id="contract.credit_registry",
                source_family="credit_program_registry",
            )
        ],
        bindings=[
            {
                "binding_id": "binding.credit_registry",
                "contract_id": "contract.credit_registry",
                "scenario_source_family": "credit_program_registry",
            }
        ],
    )
    manifest_path = root / "manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    curated = root / manifest["bundles"]["curated"]["path"]
    source_contracts_path = curated / "source_contracts_v2.json"
    alias = curated / "source-contracts-selected.json"
    alias.write_bytes(source_contracts_path.read_bytes())
    alias_key = alias.relative_to(root).as_posix()
    manifest["bundles"]["curated"]["source_contracts_v2_path"] = alias_key
    manifest["bundles"]["curated"]["artifact_checksums"] = {alias_key: "sha256:" + "0" * 64}
    manifest["bundles"]["datasets"]["source_contracts_v2_path"] = (
        "missing-unrelated-source-contracts.json"
    )
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")

    stale = ProductionDataContractIndex.load(root)
    assert stale.source_contracts_path == alias
    assert {candidate.bundle_role for candidate in stale.candidates} == {"datasets"}

    manifest["bundles"]["curated"]["artifact_checksums"][alias_key] = (
        "sha256:" + hashlib.sha256(alias.read_bytes()).hexdigest()
    )
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    current = ProductionDataContractIndex.load(root)
    assert current.source_contracts_path == alias
    assert any(candidate.bundle_role == "curated" for candidate in current.candidates)
    assert current.bundle_artifact_integrity["curated"]["status"] == "partial"


def test_contract_index_hashes_small_required_metadata_but_not_database_files(
    tmp_path: Path,
    monkeypatch: Any,
) -> None:
    root = _production_root(
        tmp_path,
        declare_digests=False,
        contracts=[
            _complete_contract(
                contract_id="contract.credit_registry",
                source_family="credit_program_registry",
            )
        ],
        bindings=[
            {
                "binding_id": "binding.credit_registry",
                "contract_id": "contract.credit_registry",
                "scenario_source_family": "credit_program_registry",
            }
        ],
    )
    manifest_path = root / "manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    dataset_dir = root / "datasets_v1"
    metadata_path = dataset_dir / "catalog-metadata.json"
    database_path = dataset_dir / "catalog.sqlite"
    metadata_path.write_text(json.dumps({"revision": "v1"}), encoding="utf-8")
    database_path.write_bytes(b"database bytes are deliberately not inspected")
    manifest["bundles"]["datasets"]["required_files"] = [
        metadata_path.name,
        database_path.name,
    ]
    manifest["bundles"]["datasets"]["artifact_checksums"] = {
        metadata_path.name: "sha256:" + "0" * 64
    }
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")

    observed: list[Path] = []
    original = contract_index.hash_regular_file

    def tracked_hash(path: Path) -> tuple[int, str]:
        observed.append(path)
        return original(path)

    monkeypatch.setattr(contract_index, "hash_regular_file", tracked_hash)
    index = ProductionDataContractIndex.load(root)

    assert metadata_path in observed
    assert database_path not in observed
    assert {candidate.bundle_role for candidate in index.candidates} == {"curated"}
    assert index.bundle_artifact_integrity["datasets"]["status"] == "failed"
    assert index.bundle_artifact_integrity["curated"]["status"] == "not_declared"


def test_contract_index_carries_bound_requirement_basis_without_authority_promotion(
    tmp_path: Path,
) -> None:
    root = _production_root(tmp_path, contracts=[], bindings=[])
    scenario = _scenario_contract(_requirement("credit_program_registry"))
    scenario.update(
        {
            "requirement_basis": {
                "state": "established",
                "source": "governed_capability_resolution",
                "basis_grade": "recomputed",
                "reason_codes": ["governed_capability_basis_resolved"],
                "source_refs": ["event://data-requirement/scenario-credit"],
            },
            "producer_report_ref": "event://data-requirement/scenario-credit",
            "subject_refs": ["scenario:scenario-credit"],
            "rule_version_refs": ["policyos.data_requirement.compiler.v2"],
            "input_content_hash": "sha256:" + "a" * 64,
        }
    )

    report = ProductionDataContractIndex.load(root).build_scenario_binding_report(scenario)

    assert report["requirement_basis"]["basis_grade"] == "recomputed"
    assert report["producer_report_ref"] == "event://data-requirement/scenario-credit"
    assert report["subject_refs"] == ["scenario:scenario-credit"]
    assert report["input_content_hash"] == "sha256:" + "a" * 64
    assert report["authority_eligible"] is False


def test_contract_index_requires_source_contract_backing_for_scenario_family(
    tmp_path: Path,
) -> None:
    contract = _complete_contract(
        contract_id="contract.credit_registry",
        source_family="credit_program_registry",
    )
    contract.pop("source_contract_ref")
    root = _production_root(
        tmp_path,
        contracts=[contract],
        bindings=[
            {
                "binding_id": "binding.credit_registry",
                "contract_id": "contract.credit_registry",
                "scenario_source_family": "credit_program_registry",
                "connector_id": "ministry.credit_registry",
                "dataset_id": "wartime_credit_programs",
            }
        ],
    )

    finding = ProductionDataContractIndex.load(root).build_scenario_binding_report(
        _scenario_contract(_requirement("credit_program_registry"))
    )["scenario_binding_findings"][0]

    assert finding["status"] == "failed"
    assert finding["blocker_code"] == "source_contract_missing"
    assert "source_contract_ref" in finding["missing_facets"]
    assert finding["claim_bindability_status"] == "blocked"
    assert finding["source_contract_validation"]["status"] == "missing"


def test_contract_index_validates_source_contract_snapshot_and_exports_lineage_facets(
    tmp_path: Path,
) -> None:
    root = _production_root(
        tmp_path,
        contracts=[
            _complete_contract(
                contract_id="contract.credit_registry",
                source_family="credit_program_registry",
                source_contract_ref="source_contract.credit.registry.v1",
            )
        ],
        bindings=[
            {
                "binding_id": "binding.credit_registry",
                "contract_id": "contract.credit_registry",
                "scenario_source_family": "credit_program_registry",
                "connector_id": "ministry.credit_registry",
                "dataset_id": "wartime_credit_programs",
            }
        ],
        source_contracts=[
            _source_contract_record(
                source_contract_id="source_contract.credit.registry.v1",
                version="1.1.0",
                status="active",
            )
        ],
    )

    finding = ProductionDataContractIndex.load(root).build_scenario_binding_report(
        _scenario_contract(_requirement("credit_program_registry"))
    )["scenario_binding_findings"][0]

    assert finding["status"] == "satisfied"
    assert finding["missing_facets"] == []
    assert finding["source_contract_validation"]["status"] == "pass"
    assert finding["source_contract_validation"]["source_contract_id"] == (
        "source_contract.credit.registry.v1"
    )
    assert finding["source_contract_validation"]["source_contract_ref"] == (
        "source_contract.credit.registry.v1"
    )
    assert finding["source_contract_validation"]["source_contract_version"] == "1.1.0"
    assert finding["source_contract_validation"]["source_contract_status"] == "active"
    assert (
        finding["source_contract_validation"]["content_hash"]
        == (finding["source_contract_validation"]["computed_content_hash"])
    )
    assert finding["source_contract_validation"]["content_hash_status"] == "verified"
    scope_applicability = finding["source_contract_validation"]["scope_applicability"]
    assert scope_applicability["status"] == "pass"
    assert scope_applicability["purpose"] == "policy_analysis"
    assert scope_applicability["decision_time"] == "2026-06-01T00:00:00Z"
    assert scope_applicability["term_status"] == "pass"
    assert finding["selected_refs"] == [
        "production_data:curated:credit_program_registry:contract.credit_registry"
    ]
    assert finding["rejected_refs"] == []
    assert finding["limitation_refs"] == []
    openlineage = finding["openlineage_facets"]
    assert openlineage["dataset"]["namespace"] == "fabric.production_data"
    assert openlineage["dataset"]["name"] == "credit_program_registry"
    assert openlineage["dataset"]["facets"]["sourceContract"]["sourceContractId"] == (
        "source_contract.credit.registry.v1"
    )
    assert openlineage["dataset"]["facets"]["schema"]["schemaRef"].startswith("sha256:")
    assert openlineage["dataset"]["facets"]["dataQuality"]["qualityAssertionRefs"] == [
        "quality-assertion:credit_program_registry:v1"
    ]
    assert openlineage["dataset"]["facets"]["lineage"]["lineageRefs"] == [
        "lineage:ministry-credit-registry:v1"
    ]


@pytest.mark.parametrize(
    ("purpose", "decision_time", "disallowed_uses", "sunset_at", "expected_reason"),
    [
        (None, "2026-06-01T00:00:00Z", None, None, "source_contract_purpose_missing"),
        (
            "decision_support",
            "2026-06-01T00:00:00Z",
            None,
            None,
            "source_contract_purpose_not_allowed",
        ),
        ("policy_analysis", None, None, None, "source_contract_decision_time_missing"),
        (
            "policy_analysis",
            "2026-06-01T00:00:00",
            None,
            None,
            "source_contract_decision_time_not_aware",
        ),
        (
            "policy_analysis",
            "2026-06-01T00:00:00Z",
            ["policy_analysis"],
            None,
            "source_contract_purpose_disallowed",
        ),
        (
            "policy_analysis",
            "2030-01-01T00:00:00Z",
            None,
            "2030-01-01T00:00:00Z",
            "source_contract_sunset",
        ),
        (
            "policy_analysis",
            "2029-01-01T00:00:00Z",
            None,
            "2030-01-01T00:00:00Z",
            "source_contract_deprecation_effective",
        ),
    ],
)
def test_contract_index_blocks_unbound_or_inapplicable_source_contract_scope(
    tmp_path: Path,
    purpose: str | None,
    decision_time: str | None,
    disallowed_uses: list[str] | None,
    sunset_at: str | None,
    expected_reason: str,
) -> None:
    source_contract_ref = "source_contract.credit.registry.v1"
    record = _source_contract_record(
        source_contract_id=source_contract_ref,
        version="1.1.0",
        status="active",
        disallowed_uses=disallowed_uses,
        sunset_at=sunset_at,
    )
    root = _production_root(
        tmp_path,
        contracts=[
            _complete_contract(
                contract_id="contract.credit_registry",
                source_family="credit_program_registry",
                source_contract_ref=source_contract_ref,
            )
        ],
        bindings=[
            {
                "binding_id": "binding.credit_registry",
                "contract_id": "contract.credit_registry",
                "scenario_source_family": "credit_program_registry",
            }
        ],
        source_contracts=[record],
    )

    report = ProductionDataContractIndex.load(root).build_scenario_binding_report(
        _scenario_contract(
            _requirement("credit_program_registry"),
            source_contract_purpose=purpose,
            source_contract_decision_time=decision_time,
        )
    )
    finding = report["scenario_binding_findings"][0]
    validation = finding["source_contract_validation"]
    scope = validation["scope_applicability"]

    assert validation["status"] == "pass"
    assert scope["status"] == "blocked"
    assert expected_reason in scope["reason_codes"]
    assert finding["status"] == "failed"
    assert finding["blocker_code"] == expected_reason
    assert finding["selected_refs"] == []
    assert finding["rejected_refs"]
    contract_binding = next(
        row
        for row in report["source_contract_bindings"]
        if row.get("source_family") == "credit_program_registry"
    )
    assert contract_binding["binding_status"] == "rejected"
    assert contract_binding["reason_code"] == expected_reason


def test_contract_index_requires_scope_for_every_grouped_data_requirement(
    tmp_path: Path,
) -> None:
    source_contract_ref = "source_contract.credit.registry.v1"
    record = _source_contract_record(
        source_contract_id=source_contract_ref,
        version="1.1.0",
        status="active",
    )
    root = _production_root(
        tmp_path,
        contracts=[
            _complete_contract(
                contract_id="contract.credit_registry",
                source_family="credit_program_registry",
                source_contract_ref=source_contract_ref,
            )
        ],
        bindings=[
            {
                "binding_id": "binding.credit_registry",
                "contract_id": "contract.credit_registry",
                "scenario_source_family": "credit_program_registry",
            }
        ],
        source_contracts=[record],
    )
    first = _data_requirement_spec("credit_program_registry")
    second = deepcopy(first)
    second["requirement_id"] = "data-requirement:credit:missing-purpose"
    second["claim_id"] = "claim-credit-missing-purpose"
    second["metadata"].pop("source_contract_purpose")
    second["metadata"]["source_contract_decision_time"] = "2026-06-02T00:00:00Z"

    finding = ProductionDataContractIndex.load(root).build_data_requirement_binding_report(
        [first, second]
    )["scenario_binding_findings"][0]
    scope = finding["source_contract_validation"]["scope_applicability"]

    assert finding["status"] == "failed"
    assert finding["blocker_code"] == "source_contract_purpose_missing"
    assert finding["selected_refs"] == []
    assert scope["status"] == "blocked"
    assert [row["requirement_id"] for row in scope["decision_contexts"]] == [
        first["requirement_id"],
        second["requirement_id"],
    ]
    assert scope["decision_contexts"][0]["status"] == "pass"
    assert scope["decision_contexts"][1]["purpose_status"] == "not_established"
    assert scope["decision_contexts"][1]["source_contract_decision_time"] == "2026-06-02T00:00:00Z"


def test_contract_index_accepts_explicit_scope_before_scheduled_deprecation(
    tmp_path: Path,
) -> None:
    source_contract_ref = "source_contract.credit.registry.v1"
    record = _source_contract_record(
        source_contract_id=source_contract_ref,
        version="1.1.0",
        status="active",
        sunset_at="2030-01-01T00:00:00Z",
    )
    root = _production_root(
        tmp_path,
        contracts=[
            _complete_contract(
                contract_id="contract.credit_registry",
                source_family="credit_program_registry",
                source_contract_ref=source_contract_ref,
            )
        ],
        bindings=[
            {
                "binding_id": "binding.credit_registry",
                "contract_id": "contract.credit_registry",
                "scenario_source_family": "credit_program_registry",
            }
        ],
        source_contracts=[record],
    )

    finding = ProductionDataContractIndex.load(root).build_scenario_binding_report(
        _scenario_contract(
            _requirement("credit_program_registry"),
            source_contract_decision_time="2028-01-01T00:00:00Z",
        )
    )["scenario_binding_findings"][0]
    scope = finding["source_contract_validation"]["scope_applicability"]

    assert finding["status"] == "satisfied"
    assert scope["status"] == "pass"
    assert scope["decision_time"] == "2028-01-01T00:00:00Z"
    assert scope["deprecated_at"] == "2029-01-01T00:00:00Z"
    assert scope["sunset_at"] == "2030-01-01T00:00:00Z"


def test_contract_index_blocks_inactive_source_contract_snapshot(
    tmp_path: Path,
) -> None:
    root = _production_root(
        tmp_path,
        contracts=[
            _complete_contract(
                contract_id="contract.credit_registry",
                source_family="credit_program_registry",
                source_contract_ref="source_contract.credit.registry.v1",
            )
        ],
        bindings=[
            {
                "binding_id": "binding.credit_registry",
                "contract_id": "contract.credit_registry",
                "scenario_source_family": "credit_program_registry",
            }
        ],
        source_contracts=[
            _source_contract_record(
                source_contract_id="source_contract.credit.registry.v1",
                version="1.1.0",
                status="sunset",
            )
        ],
    )

    finding = ProductionDataContractIndex.load(root).build_scenario_binding_report(
        _scenario_contract(_requirement("credit_program_registry"))
    )["scenario_binding_findings"][0]

    assert finding["status"] == "failed"
    assert finding["blocker_code"] == "source_contract_not_active"
    assert finding["source_contract_validation"]["status"] == "blocked"
    assert finding["rejected_refs"] == [
        "production_data:curated:credit_program_registry:contract.credit_registry"
    ]


@pytest.mark.parametrize("case", ["declared", "hashless", "malformed", "purpose_term"])
def test_contract_index_source_contract_conflicts_are_order_independent(
    tmp_path: Path,
    case: str,
) -> None:
    source_contract_ref = "source_contract.credit.registry.v1"
    records = (
        _source_contract_record(
            source_contract_id=source_contract_ref,
            version="1.1.0",
            status="active",
        ),
        _source_contract_record(
            source_contract_id=source_contract_ref,
            version="1.2.0",
            status="active",
        ),
        _source_contract_record(
            source_contract_id=source_contract_ref,
            version="1.1.0",
            status="sunset",
        ),
    )
    if case == "purpose_term":
        # Reuse one ID and version with active contracts that declare different uses and terms.
        records = tuple(
            _source_contract_record(
                source_contract_id=source_contract_ref,
                version="1.1.0",
                status="active",
                allowed_uses=uses,
                sunset_at=sunset_at,
            )
            for uses, sunset_at in (
                (["policy_analysis"], "2030-01-01T00:00:00Z"),
                (["reporting"], "2031-01-01T00:00:00Z"),
                (["policy_analysis", "reporting"], "2032-01-01T00:00:00Z"),
            )
        )
    elif case == "malformed":
        # Same outer identity and schema error. Distinct inputs remain visible.
        records = tuple(
            {
                "id": source_contract_ref,
                "version": "1.1.0",
                "status": "active",
                "contract": {"id": source_contract_ref, "invalid": value},
            }
            for value in ("first", "second", "third")
        )
    elif case == "hashless":
        for record in records:
            record.pop("content_hash")
    outcomes = []
    for index, ordered_records in enumerate(permutations(records)):
        root = _production_root(
            tmp_path / f"order-{index}",
            contracts=[
                _complete_contract(
                    contract_id="contract.credit_registry",
                    source_family="credit_program_registry",
                    source_contract_ref=source_contract_ref,
                )
            ],
            bindings=[
                {
                    "binding_id": "binding.credit_registry",
                    "contract_id": "contract.credit_registry",
                    "scenario_source_family": "credit_program_registry",
                }
            ],
            source_contracts=[ordered_records[0]],
        )
        _write_source_contract_records(root, list(ordered_records))
        finding = ProductionDataContractIndex.load(root).build_scenario_binding_report(
            _scenario_contract(_requirement("credit_program_registry"))
        )["scenario_binding_findings"][0]
        validation = finding["source_contract_validation"]
        assert finding["status"] == "failed"
        assert finding["blocker_code"] == "source_contract_conflict"
        assert finding["selected_refs"] == []
        assert finding["rejected_refs"] == [
            "production_data:curated:credit_program_registry:contract.credit_registry"
        ]
        assert validation["status"] == "blocked"
        assert validation["reason_code"] == "source_contract_conflict"
        evidence = validation["source_contract_evidence"]
        assert len(evidence) == 3
        if case in {"hashless", "malformed"}:
            assert all(row["content_hash"] is None for row in evidence)
        if case == "purpose_term":
            assert {tuple(row["terms"]["allowed_uses"]) for row in evidence} == {
                ("policy_analysis",),
                ("reporting",),
                ("policy_analysis", "reporting"),
            }
            assert {row["deprecation"]["sunset_at"] for row in evidence} == {
                "2030-01-01T00:00:00Z",
                "2031-01-01T00:00:00Z",
                "2032-01-01T00:00:00Z",
            }
        assert "scope_applicability" not in validation
        if case == "malformed":
            assert len({row["invalid_record_sha256"] for row in evidence}) == 3
            assert all(row["computed_content_hash"] is None for row in evidence)
        outcomes.append(
            (
                finding["status"],
                finding["blocker_code"],
                validation,
                finding["selected_refs"],
                finding["rejected_refs"],
            )
        )

    assert all(outcome == outcomes[0] for outcome in outcomes[1:])


def test_contract_index_collapses_content_equivalent_source_contract_records(
    tmp_path: Path,
) -> None:
    source_contract_ref = "source_contract.credit.registry.v1"
    record = _source_contract_record(
        source_contract_id=source_contract_ref,
        version="1.1.0",
        status="active",
    )
    outcomes = []
    for index, ordered_records in enumerate(permutations((record, dict(record), dict(record)))):
        root = _production_root(
            tmp_path / f"order-{index}",
            contracts=[
                _complete_contract(
                    contract_id="contract.credit_registry",
                    source_family="credit_program_registry",
                    source_contract_ref=source_contract_ref,
                )
            ],
            bindings=[
                {
                    "binding_id": "binding.credit_registry",
                    "contract_id": "contract.credit_registry",
                    "scenario_source_family": "credit_program_registry",
                    "source_contract": record,
                }
            ],
            source_contracts=[ordered_records[0]],
        )
        _write_source_contract_records(root, list(ordered_records))

        finding = ProductionDataContractIndex.load(root).build_scenario_binding_report(
            _scenario_contract(_requirement("credit_program_registry"))
        )["scenario_binding_findings"][0]
        validation = finding["source_contract_validation"]
        evidence = validation["source_contract_evidence"]

        assert finding["status"] == "satisfied"
        assert validation["status"] == "pass"
        assert validation["scope_applicability"]["status"] == "pass"
        assert validation["scope_applicability"]["purpose"] == "policy_analysis"
        assert validation["scope_applicability"]["decision_time"] == "2026-06-01T00:00:00Z"
        assert validation["scope_applicability"]["purpose_status"] == "pass"
        assert validation["scope_applicability"]["term_status"] == "pass"
        assert len(evidence) == 1
        assert evidence[0]["provenance"] == ["bundle", "embedded"]
        assert evidence[0]["terms"]["allowed_uses"] == ["policy_analysis", "reporting"]
        assert evidence[0]["deprecation"]["sunset_at"] is None
        assert "contract_payload" not in evidence[0]
        assert "_verified_source_contract_model" not in validation
        outcomes.append((finding["status"], validation, finding["selected_refs"]))

    assert all(outcome == outcomes[0] for outcome in outcomes[1:])


def test_contract_index_collapses_identical_data_candidates_in_all_permutations(
    tmp_path: Path,
) -> None:
    contract = _complete_contract(
        contract_id="contract.credit_registry",
        source_family="credit_program_registry",
    )
    contracts = (contract, deepcopy(contract), deepcopy(contract))
    binding = {
        "binding_id": "binding.credit_registry",
        "contract_id": "contract.credit_registry",
        "scenario_source_family": "credit_program_registry",
    }
    outcomes = []

    for index, ordered_contracts in enumerate(permutations(contracts)):
        root = _production_root(
            tmp_path / f"duplicate-order-{index}",
            contracts=list(ordered_contracts),
            bindings=[binding],
        )
        contract_index = ProductionDataContractIndex.load(root)
        report = contract_index.build_scenario_binding_report(
            _scenario_contract(_requirement("credit_program_registry"))
        )
        finding = report["scenario_binding_findings"][0]

        assert (
            sum(
                candidate.source_family == "credit_program_registry"
                for candidate in contract_index.candidates
            )
            == 1
        )
        assert finding["status"] == "satisfied"
        assert finding["binding_status"] == "selected"
        assert finding["selected_refs"] == [
            "production_data:curated:credit_program_registry:contract.credit_registry"
        ]
        assert finding["rejected_refs"] == []
        assert finding["candidate_identity_conflicts"] == []
        assert finding["artifact_integrity"]["status"] == "verified"
        outcomes.append(
            json.dumps(
                {
                    "finding": {
                        key: finding[key]
                        for key in (
                            "requirement_id",
                            "candidate_ref",
                            "status",
                            "binding_status",
                            "blocker_code",
                            "missing_facets",
                            "present_facets",
                            "facet_refs",
                            "source_contract_validation",
                            "selected_refs",
                            "rejected_refs",
                            "candidate_identity_conflicts",
                        )
                    },
                    "source_contract_bindings": [
                        {
                            key: row.get(key)
                            for key in (
                                "requirement_id",
                                "source_family",
                                "candidate_ref",
                                "binding_status",
                                "reason_code",
                                "present_facets",
                                "missing_facets",
                                "source_contract_validation",
                            )
                        }
                        for row in report["source_contract_bindings"]
                    ],
                },
                sort_keys=True,
            )
        )

    for outcome in outcomes[1:]:
        assert outcome == outcomes[0]


def test_contract_index_keeps_same_identity_data_contract_conflict_across_permutations(
    tmp_path: Path,
) -> None:
    source_contract_refs = (
        "source_contract.credit.registry.v1",
        "source_contract.credit.registry.v2",
        "source_contract.credit.registry.v3",
    )
    source_contracts = [
        _source_contract_record(
            source_contract_id=source_contract_refs[0],
            version="1.1.0",
            status="active",
            allowed_uses=["policy_analysis"],
        ),
        _source_contract_record(
            source_contract_id=source_contract_refs[1],
            version="1.2.0",
            status="active",
            allowed_uses=["reporting"],
        ),
        _source_contract_record(
            source_contract_id=source_contract_refs[2],
            version="1.1.0",
            status="sunset",
            allowed_uses=["policy_analysis", "reporting"],
        ),
    ]
    contracts = []
    for index, source_contract_ref in enumerate(source_contract_refs):
        contract = _complete_contract(
            contract_id="contract.credit_registry",
            source_family="credit_program_registry",
            source_contract_ref=source_contract_ref,
        )
        contract["schema_ref"] = "sha256:" + chr(ord("a") + index) * 64
        contracts.append(contract)
    binding = {
        "binding_id": "binding.credit_registry",
        "contract_id": "contract.credit_registry",
        "scenario_source_family": "credit_program_registry",
    }
    outcomes = []

    for index, ordered_contracts in enumerate(permutations(contracts)):
        root = _production_root(
            tmp_path / f"conflict-order-{index}",
            contracts=list(ordered_contracts),
            bindings=[binding],
            source_contracts=source_contracts,
        )
        contract_index = ProductionDataContractIndex.load(root)
        report = contract_index.build_scenario_binding_report(
            _scenario_contract(_requirement("credit_program_registry"))
        )
        finding = report["scenario_binding_findings"][0]
        conflict = finding["candidate_identity_conflicts"][0]

        assert (
            sum(
                candidate.source_family == "credit_program_registry"
                for candidate in contract_index.candidates
            )
            == 1
        )
        assert finding["status"] == "failed"
        assert finding["binding_status"] == "rejected"
        assert finding["blocker_code"] == "source_contract_conflict"
        assert finding["selected_refs"] == []
        assert finding["rejected_refs"] == [
            "production_data:curated:credit_program_registry:contract.credit_registry"
        ]
        assert conflict["status"] == "contested"
        assert conflict["review_action"] == "review_required"
        assert set(conflict["reason_codes"]) >= {
            "source_contract_identity_conflict",
            "source_contract_version_conflict",
            "source_contract_status_conflict",
            "source_contract_scope_conflict",
            "source_contract_purpose_conflict",
            "source_contract_content_hash_conflict",
            "data_contract_facets_conflict",
        }
        assert len(conflict["records"]) == 3
        assert len({row["candidate_content_sha256"] for row in conflict["records"]}) == 3
        validation = finding["source_contract_validation"]
        assert validation["status"] == "blocked"
        assert validation["reason_code"] == "source_contract_conflict"
        assert "scope_applicability" not in validation
        assert finding["artifact_integrity"]["status"] == "verified"
        source_bindings = [
            row
            for row in report["source_contract_bindings"]
            if row.get("source_family") == "credit_program_registry"
        ]
        assert source_bindings
        assert all(row["binding_status"] == "rejected" for row in source_bindings)
        outcomes.append(
            json.dumps(
                {
                    "finding": {
                        key: finding[key]
                        for key in (
                            "requirement_id",
                            "candidate_ref",
                            "status",
                            "binding_status",
                            "blocker_code",
                            "missing_facets",
                            "present_facets",
                            "facet_refs",
                            "source_contract_validation",
                            "selected_refs",
                            "rejected_refs",
                            "candidate_identity_conflicts",
                        )
                    },
                    "source_contract_bindings": [
                        {
                            key: row.get(key)
                            for key in (
                                "requirement_id",
                                "source_family",
                                "candidate_ref",
                                "binding_status",
                                "reason_code",
                                "present_facets",
                                "missing_facets",
                                "source_contract_validation",
                            )
                        }
                        for row in source_bindings
                    ],
                },
                sort_keys=True,
            )
        )

    for outcome in outcomes[1:]:
        assert outcome == outcomes[0]


def test_contract_index_reports_every_contested_candidate_across_permutations(
    tmp_path: Path,
) -> None:
    family = "credit_program_registry"
    contracts = []
    source_contracts = []
    bindings = []
    expected_refs = []
    for candidate_suffix, schema_chars in (("alpha", ("a", "b")), ("beta", ("c", "d"))):
        contract_id = f"contract.credit_registry.{candidate_suffix}"
        expected_refs.append(f"production_data:curated:{family}:{contract_id}")
        bindings.append(
            {
                "binding_id": f"binding.credit_registry.{candidate_suffix}",
                "contract_id": contract_id,
                "scenario_source_family": family,
            }
        )
        for variant, schema_char in enumerate(schema_chars, start=1):
            source_contract_ref = f"source_contract.credit.registry.{candidate_suffix}.v{variant}"
            contract = _complete_contract(
                contract_id=contract_id,
                source_family=family,
                source_contract_ref=source_contract_ref,
            )
            contract["schema_ref"] = "sha256:" + schema_char * 64
            contracts.append(contract)
            source_contracts.append(
                _source_contract_record(
                    source_contract_id=source_contract_ref,
                    version=f"1.{variant}.0",
                    status="active" if variant == 1 else "sunset",
                )
            )
    expected_refs.sort()
    outcomes = []

    for index, ordered_contracts in enumerate(permutations(contracts)):
        root = _production_root(
            tmp_path / f"multi-conflict-order-{index}",
            contracts=list(ordered_contracts),
            bindings=bindings,
            source_contracts=source_contracts,
        )
        contract_index = ProductionDataContractIndex.load(root)
        report = contract_index.build_scenario_binding_report(
            _scenario_contract(_requirement(family))
        )
        finding = report["scenario_binding_findings"][0]

        assert (
            sum(candidate.source_family == family for candidate in contract_index.candidates) == 2
        )
        assert finding["status"] == "failed"
        assert finding["binding_status"] == "rejected"
        assert finding["blocker_code"] == "source_contract_conflict"
        assert finding["candidate_ref"] is None
        assert finding["candidate_refs"] == expected_refs
        assert finding["selected_refs"] == []
        assert finding["rejected_refs"] == expected_refs
        assert len(finding["candidate_identity_conflicts"]) == 2
        assert all(
            conflict["status"] == "contested" and conflict["review_action"] == "review_required"
            for conflict in finding["candidate_identity_conflicts"]
        )
        assert (
            sum(len(conflict["records"]) for conflict in finding["candidate_identity_conflicts"])
            == 4
        )
        candidate_digests = {
            record["candidate_content_sha256"]
            for conflict in finding["candidate_identity_conflicts"]
            for record in conflict["records"]
        }
        assert len(candidate_digests) == 4
        assert finding["source_contract_validation"]["status"] == "blocked"
        assert finding["source_contract_validation"]["reason_code"] == "source_contract_conflict"
        outcomes.append(
            json.dumps(
                {
                    key: finding[key]
                    for key in (
                        "candidate_ref",
                        "candidate_refs",
                        "status",
                        "binding_status",
                        "blocker_code",
                        "missing_facets",
                        "present_facets",
                        "facet_refs",
                        "source_contract_validation",
                        "selected_refs",
                        "rejected_refs",
                        "candidate_identity_conflicts",
                    )
                },
                sort_keys=True,
            )
        )

    for outcome in outcomes[1:]:
        assert outcome == outcomes[0]


def test_contract_index_requires_explicit_data_contract_and_source_binding_ids(
    tmp_path: Path,
) -> None:
    source_contract_ref = "source_contract.credit.registry.v1"
    contract = _complete_contract(
        contract_id="contract.credit_registry",
        source_family="credit_program_registry",
        source_contract_ref=source_contract_ref,
    )
    root = _production_root(
        tmp_path,
        contracts=[contract],
        bindings=[],
        source_contracts=[
            _source_contract_record(
                source_contract_id=source_contract_ref,
                version="1.1.0",
                status="active",
            )
        ],
    )

    report = ProductionDataContractIndex.load(root).build_scenario_binding_report(
        _scenario_contract(_requirement("credit_program_registry"))
    )
    finding = report["scenario_binding_findings"][0]

    assert finding["status"] == "failed"
    assert finding["binding_status"] == "rejected"
    assert finding["blocker_code"] == "source_binding_identity_missing"
    assert finding["selected_refs"] == []
    assert finding["source_contract_validation"]["status"] == "blocked"
    assert finding["source_contract_validation"]["candidate_binding_identity_status"] == (
        "not_established"
    )
    family_bindings = [
        row
        for row in report["source_contract_bindings"]
        if row.get("source_family") == "credit_program_registry"
    ]
    assert family_bindings
    assert all(row["binding_status"] == "rejected" for row in family_bindings)


def test_contract_index_prefers_eligible_partial_candidate_over_blocked_full_candidate(
    tmp_path: Path,
) -> None:
    family = "credit_program_registry"
    blocked_contract = _complete_contract(
        contract_id="contract.credit_registry.blocked",
        source_family=family,
        source_contract_ref="source_contract.credit.registry.sunset",
    )
    partial_contract = _complete_contract(
        contract_id="contract.credit_registry.partial",
        source_family=family,
        source_contract_ref="source_contract.credit.registry.active",
    )
    partial_contract.pop("claim_bindability_refs")
    source_contracts = [
        _source_contract_record(
            source_contract_id="source_contract.credit.registry.sunset",
            version="1.1.0",
            status="sunset",
        ),
        _source_contract_record(
            source_contract_id="source_contract.credit.registry.active",
            version="1.1.0",
            status="active",
        ),
    ]
    bindings = [
        {
            "binding_id": "binding.credit_registry.blocked",
            "contract_id": "contract.credit_registry.blocked",
            "scenario_source_family": family,
        },
        {
            "binding_id": "binding.credit_registry.partial",
            "contract_id": "contract.credit_registry.partial",
            "scenario_source_family": family,
        },
    ]
    root = _production_root(
        tmp_path,
        contracts=[blocked_contract, partial_contract],
        bindings=bindings,
        source_contracts=source_contracts,
    )

    finding = ProductionDataContractIndex.load(root).build_scenario_binding_report(
        _scenario_contract(_requirement(family))
    )["scenario_binding_findings"][0]

    assert finding["status"] == "failed"
    assert finding["blocker_code"] == "scenario_data_contract_incomplete"
    assert finding["candidate_ref"] == (
        "production_data:curated:credit_program_registry:contract.credit_registry.partial"
    )
    assert finding["source_contract_validation"]["status"] == "pass"
    assert finding["missing_facets"] == ["claim_bindability_refs"]


def test_contract_index_blocks_same_source_scope_records_with_different_ids(
    tmp_path: Path,
) -> None:
    selected_id = "source_contract.credit.registry.v1"
    conflicting_id = "source_contract.credit.registry.alias"
    selected = _scoped_source_contract_record(
        source_contract_id=selected_id,
        version="1.1.0",
        status="active",
    )
    conflicting = _scoped_source_contract_record(
        source_contract_id=conflicting_id,
        version="1.1.0",
        status="active",
    )
    root = _production_root(
        tmp_path,
        contracts=[
            _complete_contract(
                contract_id="contract.credit_registry",
                source_family="credit_program_registry",
                source_contract_ref=selected_id,
            )
        ],
        bindings=[
            {
                "binding_id": "binding.credit_registry",
                "contract_id": "contract.credit_registry",
                "scenario_source_family": "credit_program_registry",
            }
        ],
        source_contracts=[selected, conflicting],
    )
    finding = ProductionDataContractIndex.load(root).build_scenario_binding_report(
        _scenario_contract(_requirement("credit_program_registry"))
    )["scenario_binding_findings"][0]

    assert finding["status"] == "failed"
    assert finding["blocker_code"] == "source_contract_conflict"
    evidence = finding["source_contract_validation"]["source_contract_evidence"]
    assert {item["source_contract_id"] for item in evidence} == {selected_id, conflicting_id}


def test_contract_index_keeps_distinct_source_contract_targets_and_expiries_separate(
    tmp_path: Path,
) -> None:
    source_contract_ref = "source_contract.credit.registry.v1"
    selected = _scoped_source_contract_record(
        source_contract_id=source_contract_ref,
        version="1.1.0",
        status="active",
    )
    different_target = _scoped_source_contract_record(
        source_contract_id="source_contract.credit.registry.reporting",
        version="1.1.0",
        status="active",
        allowed_uses=["reporting"],
    )
    different_expiry = _scoped_source_contract_record(
        source_contract_id="source_contract.credit.registry.retired",
        version="1.1.0",
        status="deprecated",
        sunset_at="2030-01-01T00:00:00Z",
    )
    root = _production_root(
        tmp_path,
        contracts=[
            _complete_contract(
                contract_id="contract.credit_registry",
                source_family="credit_program_registry",
                source_contract_ref=source_contract_ref,
            )
        ],
        bindings=[
            {
                "binding_id": "binding.credit_registry",
                "contract_id": "contract.credit_registry",
                "scenario_source_family": "credit_program_registry",
            }
        ],
        source_contracts=[selected, different_target, different_expiry],
    )
    finding = ProductionDataContractIndex.load(root).build_scenario_binding_report(
        _scenario_contract(_requirement("credit_program_registry"))
    )["scenario_binding_findings"][0]

    assert finding["status"] == "satisfied"
    assert finding["source_contract_validation"]["status"] == "pass"
    assert finding["source_contract_ref"] == source_contract_ref


def test_contract_index_blocks_missing_source_contract_status_version_and_hash(
    tmp_path: Path,
) -> None:
    source_contract_ref = "source_contract.credit.registry.v1"
    expected_reasons = {
        "status": "source_contract_status_missing",
        "version": "source_contract_version_missing",
        "content_hash": "source_contract_content_hash_missing",
    }
    for missing_field, expected_reason in expected_reasons.items():
        record = _source_contract_record(
            source_contract_id=source_contract_ref,
            version="1.1.0",
            status="active",
        )
        if missing_field == "content_hash":
            record.pop("content_hash")
        else:
            record.pop(missing_field)
            record["contract"].pop(missing_field)
            if missing_field == "status":
                from polisyos.fabric.connectors.contracts import SourceContract

                record["content_hash"] = SourceContract.model_validate(
                    record["contract"]
                ).content_hash
        root = _production_root(
            tmp_path / missing_field,
            contracts=[
                _complete_contract(
                    contract_id="contract.credit_registry",
                    source_family="credit_program_registry",
                    source_contract_ref=source_contract_ref,
                )
            ],
            bindings=[
                {
                    "binding_id": "binding.credit_registry",
                    "contract_id": "contract.credit_registry",
                    "scenario_source_family": "credit_program_registry",
                }
            ],
            source_contracts=[record],
        )
        finding = ProductionDataContractIndex.load(root).build_scenario_binding_report(
            _scenario_contract(_requirement("credit_program_registry"))
        )["scenario_binding_findings"][0]

        assert finding["status"] == "failed"
        assert finding["blocker_code"] == expected_reason
        validation = finding["source_contract_validation"]
        assert validation["reason_code"] == expected_reason
        assert "scope_applicability" not in validation
        assert finding["selected_refs"] == []


def test_contract_index_blocks_source_contract_missing_terms(
    tmp_path: Path,
) -> None:
    source_contract_ref = "source_contract.credit.registry.v1"
    record = _source_contract_record(
        source_contract_id=source_contract_ref,
        version="1.1.0",
        status="active",
    )
    record["contract"].pop("terms")
    root = _production_root(
        tmp_path,
        contracts=[
            _complete_contract(
                contract_id="contract.credit_registry",
                source_family="credit_program_registry",
                source_contract_ref=source_contract_ref,
            )
        ],
        bindings=[
            {
                "binding_id": "binding.credit_registry",
                "contract_id": "contract.credit_registry",
                "scenario_source_family": "credit_program_registry",
            }
        ],
        source_contracts=[record],
    )

    finding = ProductionDataContractIndex.load(root).build_scenario_binding_report(
        _scenario_contract(_requirement("credit_program_registry"))
    )["scenario_binding_findings"][0]
    validation = finding["source_contract_validation"]

    assert finding["status"] == "failed"
    assert finding["blocker_code"] == "source_contract_schema_invalid"
    assert validation["reason_code"] == "source_contract_schema_invalid"
    assert validation["source_contract_evidence"][0]["terms"]["allowed_uses"] is None
    assert "scope_applicability" not in validation
    assert finding["selected_refs"] == []


def test_contract_index_blocks_source_contract_content_hash_mismatch(
    tmp_path: Path,
) -> None:
    source_contract_ref = "source_contract.credit.registry.v1"
    record = _source_contract_record(
        source_contract_id=source_contract_ref,
        version="1.1.0",
        status="active",
    )
    record["contract"]["terms"] = {"allowed_uses": ["reporting"]}
    root = _production_root(
        tmp_path,
        contracts=[
            _complete_contract(
                contract_id="contract.credit_registry",
                source_family="credit_program_registry",
                source_contract_ref=source_contract_ref,
            )
        ],
        bindings=[
            {
                "binding_id": "binding.credit_registry",
                "contract_id": "contract.credit_registry",
                "scenario_source_family": "credit_program_registry",
            }
        ],
        source_contracts=[record],
    )
    finding = ProductionDataContractIndex.load(root).build_scenario_binding_report(
        _scenario_contract(_requirement("credit_program_registry"))
    )["scenario_binding_findings"][0]

    assert finding["status"] == "failed"
    assert finding["blocker_code"] == "source_contract_content_hash_mismatch"
    validation = finding["source_contract_validation"]
    assert validation["content_hash_status"] == "mismatch"
    assert validation["content_hash"] != validation["computed_content_hash"]
    assert finding["selected_refs"] == []


def test_contract_index_blocks_self_hashed_invalid_source_contract_body(
    tmp_path: Path,
) -> None:
    from polisyos.fabric.connectors.contracts import SourceContract

    source_contract_ref = "source_contract.invalid_source.v1"
    contract = {
        "id": source_contract_ref,
        "version": "1.1.0",
        "status": "active",
    }
    record = {
        "id": source_contract_ref,
        "version": "1.1.0",
        "status": "active",
        "content_hash": "sha256:"
        + core_content_hash(to_canonical_bytes(contract, spec=CanonSpec(forbid_floats=False))),
        "contract": contract,
    }
    try:
        SourceContract.model_validate(contract)
    except ValueError:
        pass
    else:
        raise AssertionError("The minimal source contract body must be invalid.")

    root = _production_root(
        tmp_path,
        contracts=[
            _complete_contract(
                contract_id="contract.credit_registry",
                source_family="credit_program_registry",
                source_contract_ref=source_contract_ref,
            )
        ],
        bindings=[
            {
                "binding_id": "binding.credit_registry",
                "contract_id": "contract.credit_registry",
                "scenario_source_family": "credit_program_registry",
            }
        ],
        source_contracts=[record],
    )
    finding = ProductionDataContractIndex.load(root).build_scenario_binding_report(
        _scenario_contract(_requirement("credit_program_registry"))
    )["scenario_binding_findings"][0]

    assert finding["status"] == "failed"
    assert finding["blocker_code"] == "source_contract_schema_invalid"
    validation = finding["source_contract_validation"]
    assert validation["source_contract_evidence"][0]["schema_status"] == "invalid"
    assert validation["source_contract_evidence"][0]["content_hash_status"] == "unavailable"
    assert finding["selected_refs"] == []


def test_contract_index_blocks_conflicting_embedded_and_bundle_source_contracts(
    tmp_path: Path,
) -> None:
    source_contract_ref = "source_contract.credit.registry.v1"
    embedded = _source_contract_record(
        source_contract_id=source_contract_ref,
        version="1.1.0",
        status="active",
    )
    external = _source_contract_record(
        source_contract_id=source_contract_ref,
        version="1.1.0",
        status="sunset",
    )
    root = _production_root(
        tmp_path,
        contracts=[
            _complete_contract(
                contract_id="contract.credit_registry",
                source_family="credit_program_registry",
                source_contract_ref=source_contract_ref,
            )
        ],
        bindings=[
            {
                "binding_id": "binding.credit_registry",
                "contract_id": "contract.credit_registry",
                "scenario_source_family": "credit_program_registry",
                "source_contract": embedded,
            }
        ],
        source_contracts=[external],
    )
    finding = ProductionDataContractIndex.load(root).build_scenario_binding_report(
        _scenario_contract(_requirement("credit_program_registry"))
    )["scenario_binding_findings"][0]

    assert finding["status"] == "failed"
    assert finding["blocker_code"] == "source_contract_conflict"
    assert finding["selected_refs"] == []
    evidence = finding["source_contract_validation"]["source_contract_evidence"]
    assert {tuple(item["provenance"]) for item in evidence} == {("bundle",), ("embedded",)}
    assert {item["status"] for item in evidence} == {"active", "sunset"}


def test_contract_index_reports_missing_dictionary_schema_and_lineage(
    tmp_path: Path,
) -> None:
    contract = _complete_contract(
        contract_id="contract.credit_registry",
        source_family="credit_program_registry",
    )
    for key in ("dictionary_ref", "schema_ref", "lineage_refs"):
        contract.pop(key)
    root = _production_root(
        tmp_path,
        contracts=[contract],
        bindings=[
            {
                "binding_id": "binding.credit_registry",
                "contract_id": "contract.credit_registry",
                "source_family": "credit_program_registry",
            }
        ],
    )

    finding = ProductionDataContractIndex.load(root).build_scenario_binding_report(
        _scenario_contract(_requirement("credit_program_registry"))
    )["scenario_binding_findings"][0]

    assert finding["status"] == "failed"
    assert set(finding["missing_facets"]) >= {
        "dictionary_ref",
        "schema_ref",
        "lineage_refs",
    }
    assert finding["claim_bindability_status"] == "blocked"


def test_contract_index_reports_recency_construct_validity_missingness_and_outliers(
    tmp_path: Path,
) -> None:
    contract = _complete_contract(
        contract_id="contract.credit_registry",
        source_family="credit_program_registry",
    )
    for key in ("freshness_ref", "construct_validity_refs", "outlier_refs"):
        contract.pop(key)
    contract["missingness"] = {"status": "fail", "max_missing_rate": 0.34}
    contract["outlier_profile"] = {"status": "fail", "max_outlier_ratio": 0.22}
    root = _production_root(
        tmp_path,
        contracts=[contract],
        bindings=[
            {
                "binding_id": "binding.credit_registry",
                "contract_id": "contract.credit_registry",
                "scenario_source_family": "credit_program_registry",
                "connector_id": "ministry.credit_registry",
                "dataset_id": "wartime_credit_programs",
            }
        ],
    )

    finding = ProductionDataContractIndex.load(root).build_scenario_binding_report(
        _scenario_contract(_requirement("credit_program_registry"))
    )["scenario_binding_findings"][0]

    limitation_codes = {item["code"] for item in finding["claim_bound_limitations"]}
    assert finding["status"] == "failed"
    assert set(finding["missing_facets"]) >= {
        "freshness_ref",
        "construct_validity_refs",
        "outlier_refs",
    }
    assert limitation_codes >= {
        "freshness_evidence_missing",
        "construct_validity_metric_missing",
        "production_data_missingness_high",
        "production_data_outlier_ratio_high",
    }
    assert all(
        item["claim_scope"] == ["major_recommendations"]
        for item in finding["claim_bound_limitations"]
    )
    assert all(item["degrade_reason"] for item in finding["claim_bound_limitations"])


def test_contract_index_satisfies_all_public_golden_scenario_source_families(
    tmp_path: Path,
) -> None:
    families = [
        "production_msme_panel",
        "credit_program_registry",
        "regional_displacement_indicators",
    ]
    root = _production_root(
        tmp_path,
        contracts=[
            _complete_contract(
                contract_id=f"contract.{family}",
                source_family=family,
            )
            for family in families
        ],
        bindings=[
            {
                "binding_id": f"binding.{family}",
                "contract_id": f"contract.{family}",
                "scenario_source_family": family,
                "connector_id": f"ua.{family}",
                "dataset_id": f"{family}.202605",
                "claim_bindability_refs": [f"claim-bindability:{family}:v1"],
            }
            for family in families
        ],
    )

    report = ProductionDataContractIndex.load(root).build_scenario_binding_report(
        _scenario_contract(*[_requirement(family) for family in families])
    )

    findings = {
        finding["expected_family"]: finding for finding in report["scenario_binding_findings"]
    }
    assert report["summary"] == {
        "requirements": 3,
        "satisfied": 3,
        "failed": 0,
        "blocked": 0,
    }
    assert set(findings) == set(families)
    for family in families:
        assert findings[family]["status"] == "satisfied"
        assert findings[family]["missing_facets"] == []
        assert findings[family]["claim_bindability_status"] == "claim_bound"
        assert {
            "dataset_identity",
            "source_family",
            "dictionary_ref",
            "schema_ref",
            "field_refs",
            "unit_refs",
            "geography_refs",
            "time_coverage_refs",
            "freshness_ref",
            "lineage_refs",
            "transformation_refs",
            "quality_assertion_refs",
            "missingness_refs",
            "outlier_refs",
            "construct_validity_refs",
            "claim_bindability_refs",
        } <= set(findings[family]["present_facets"])


def test_contract_index_blocks_cloud_curated_macro_contracts_for_public_golden(
    tmp_path: Path,
) -> None:
    root = _production_root(
        tmp_path,
        contracts=[
            {
                "contract_id": "us.macro.gdp_nominal",
                "source_family": "datasets",
                "field_refs": ["gdp_nominal"],
                "schema_ref": "schema:us-macro:gdp",
            },
            {
                "contract_id": "us.macro.unemployment_rate",
                "source_family": "datasets",
                "field_refs": ["unemployment_rate"],
                "schema_ref": "schema:us-macro:unemployment",
            },
            {
                "contract_id": "agent.income.salary",
                "source_family": "agent_income",
                "field_refs": ["salary"],
                "schema_ref": "schema:agent-income:salary",
            },
        ],
        bindings=[
            {
                "binding_id": "binding.gdp",
                "contract_id": "us.macro.gdp_nominal",
                "source_family": "datasets",
            },
            {
                "binding_id": "binding.unemployment",
                "contract_id": "us.macro.unemployment_rate",
                "source_family": "datasets",
            },
            {
                "binding_id": "binding.salary",
                "contract_id": "agent.income.salary",
                "source_family": "agent_income",
            },
        ],
    )

    report = ProductionDataContractIndex.load(root).build_scenario_binding_report(
        _scenario_contract(
            _requirement("production_msme_panel"),
            _requirement("credit_program_registry"),
            _requirement("regional_displacement_indicators"),
        )
    )

    assert report["summary"] == {
        "requirements": 3,
        "satisfied": 0,
        "failed": 0,
        "blocked": 3,
    }
    assert report["missing_scenario_source_families"] == [
        "credit_program_registry",
        "production_msme_panel",
        "regional_displacement_indicators",
    ]
    for finding in report["scenario_binding_findings"]:
        assert finding["status"] == "blocked"
        assert finding["binding_status"] == "blocked"
        assert finding["blocker_code"] == "scenario_source_family_absent"
        assert finding["candidate_ref"] is None
        assert {
            "dataset_identity",
            "source_family",
            "dictionary_ref",
            "schema_ref",
            "field_refs",
            "unit_refs",
            "geography_refs",
            "time_coverage_refs",
            "freshness_ref",
            "lineage_refs",
            "transformation_refs",
            "quality_assertion_refs",
            "missingness_refs",
            "outlier_refs",
            "construct_validity_refs",
            "claim_bindability_refs",
        } <= set(finding["missing_facets"])
        assert finding["rejected_candidate_source_families"] == [
            "agent_income",
            "datasets",
        ]
    rejected = [
        binding
        for binding in report["source_contract_bindings"]
        if binding["binding_status"] == "context_only"
    ]
    assert {binding["source_family"] for binding in rejected} == {"agent_income", "datasets"}


def test_contract_index_can_bind_directly_against_compiled_data_requirement_specs(
    tmp_path: Path,
) -> None:
    root = _production_root(
        tmp_path,
        contracts=[
            _complete_contract(
                contract_id="contract.credit_registry",
                source_family="credit_program_registry",
            )
        ],
        bindings=[
            {
                "binding_id": "binding.credit_registry",
                "contract_id": "contract.credit_registry",
                "scenario_source_family": "credit_program_registry",
                "connector_id": "ministry.credit_registry",
                "dataset_id": "wartime_credit_programs",
            }
        ],
    )
    spec = _data_requirement_spec("credit_program_registry")

    report = ProductionDataContractIndex.load(root).build_data_requirement_binding_report([spec])

    assert report["requirement_source"] == "compiled_data_requirement_spec"
    assert report["summary"] == {
        "requirements": 1,
        "satisfied": 1,
        "failed": 0,
        "blocked": 0,
    }
    assert report["scenario_binding_findings"][0]["requirement_id"] == (
        "data-requirement:claim-credit:credit_program_registry"
    )
    assert report["source_contract_bindings"][0]["binding_status"] == "selected"


def test_compiled_requirement_accepts_explicit_source_contract_scope_context(
    tmp_path: Path,
) -> None:
    index = _scope_test_index(tmp_path)
    compiler_report = DataRequirementCompiler().compile_for_scenario(
        {
            "scenario_id": "compiled-source-contract-scope",
            "domain": "fiscal",
            "text": (
                "Create a concessional credit guarantee programme for displaced MSMEs in "
                "northern regions in 2026."
            ),
            "expected_evidence_contract": {
                "admissible_data_source_families": ["credit_program_registry"]
            },
        }
    )
    matching_specs = tuple(
        spec
        for spec in compiler_report.specs
        if spec.required_data_families == ("credit_program_registry",)
    )
    assert len(matching_specs) == 1
    spec = matching_specs[0]
    original_spec = spec.model_dump(mode="json")
    assert "source_contract_purpose" not in spec.metadata
    assert "source_contract_decision_time" not in spec.metadata

    report = index.build_data_requirement_binding_report(
        [spec],
        source_contract_scope_contexts={
            spec.requirement_id: SourceContractScopeContext(
                purpose="policy_analysis",
                decision_time=datetime(2026, 6, 1, tzinfo=UTC),
            )
        },
    )

    finding = report["scenario_binding_findings"][0]
    scope = finding["source_contract_validation"]["scope_applicability"]
    assert finding["status"] == "satisfied"
    assert scope["status"] == "pass"
    assert scope["purpose"] == "policy_analysis"
    assert scope["decision_time"] == "2026-06-01T00:00:00Z"
    assert scope["decision_contexts"][0]["requirement_id"] == spec.requirement_id
    assert report["source_contract_bindings"][0]["binding_status"] == "selected"
    assert report["compiled_data_requirement_specs"] == [original_spec]
    assert spec.model_dump(mode="json") == original_spec


def test_compiled_requirement_without_explicit_or_declared_scope_stays_blocked(
    tmp_path: Path,
) -> None:
    index = _scope_test_index(tmp_path)
    spec = _compiled_credit_requirement()

    report = index.build_data_requirement_binding_report([spec])

    finding = report["scenario_binding_findings"][0]
    scope = finding["source_contract_validation"]["scope_applicability"]
    assert finding["status"] == "failed"
    assert finding["blocker_code"] == "source_contract_purpose_missing"
    assert scope["status"] == "blocked"
    assert set(scope["reason_codes"]) >= {
        "source_contract_purpose_missing",
        "source_contract_decision_time_missing",
    }
    assert finding["selected_refs"] == []


def test_grouped_compiled_requirements_keep_exact_scope_context_ids_and_expiry(
    tmp_path: Path,
) -> None:
    source_contract_ref = "source_contract.credit.registry.v1"
    index = _scope_test_index(tmp_path, sunset_at="2030-01-01T00:00:00Z")
    first = DataRequirementSpec.model_validate(_data_requirement_spec("credit_program_registry"))
    first_payload = first.model_dump(mode="python")
    first_payload["metadata"].pop("source_contract_purpose")
    first_payload["metadata"].pop("source_contract_decision_time")
    first = DataRequirementSpec.model_validate(first_payload)
    second_payload = first.model_dump(mode="python")
    second_payload["requirement_id"] = "data-requirement:credit:second-scope"
    second_payload["claim_id"] = "claim-credit-second-scope"
    second = DataRequirementSpec.model_validate(second_payload)

    report = index.build_data_requirement_binding_report(
        [first, second],
        source_contract_scope_contexts={
            first.requirement_id: SourceContractScopeContext(
                purpose="policy_analysis",
                decision_time=datetime(2028, 1, 1, tzinfo=UTC),
            ),
            second.requirement_id: SourceContractScopeContext(
                purpose="policy_analysis",
                decision_time=datetime(2030, 1, 1, tzinfo=UTC),
            ),
        },
    )

    finding = report["scenario_binding_findings"][0]
    scope = finding["source_contract_validation"]["scope_applicability"]
    assert finding["expected_family"] == "credit_program_registry"
    assert finding["status"] == "failed"
    assert finding["blocker_code"] == "source_contract_sunset"
    assert scope["status"] == "blocked"
    assert [row["requirement_id"] for row in scope["decision_contexts"]] == [
        first.requirement_id,
        second.requirement_id,
    ]
    assert [row["status"] for row in scope["decision_contexts"]] == ["pass", "blocked"]
    assert scope["decision_contexts"][1]["source_contract_decision_time"] == (
        "2030-01-01T00:00:00Z"
    )
    assert report["source_contract_bindings"]
    assert source_contract_ref in json.dumps(report["source_contract_bindings"])


def test_scope_context_rejects_unknown_ids_untyped_values_and_spec_conflicts(
    tmp_path: Path,
) -> None:
    index = _scope_test_index(tmp_path)
    spec = DataRequirementSpec.model_validate(_data_requirement_spec("credit_program_registry"))
    valid_context = SourceContractScopeContext(
        purpose="policy_analysis",
        decision_time=datetime(2026, 6, 1, tzinfo=UTC),
    )

    with pytest.raises(ValueError, match="source_contract_scope_requirement_id_unknown"):
        index.build_data_requirement_binding_report(
            [spec],
            source_contract_scope_contexts={"unknown-requirement": valid_context},
        )
    with pytest.raises(TypeError, match="source_contract_scope_context_must_be_typed"):
        index.build_data_requirement_binding_report(
            [spec],
            source_contract_scope_contexts={
                spec.requirement_id: {
                    "purpose": "policy_analysis",
                    "decision_time": "2026-06-01T00:00:00Z",
                }  # type: ignore[dict-item]
            },
        )
    with pytest.raises(ValueError, match="source_contract_scope_context_conflicts_with_spec"):
        index.build_data_requirement_binding_report(
            [spec],
            source_contract_scope_contexts={
                spec.requirement_id: SourceContractScopeContext(
                    purpose="reporting",
                    decision_time=datetime(2026, 6, 1, tzinfo=UTC),
                )
            },
        )
    with pytest.raises(ValueError, match="source_contract_scope_decision_time_not_aware"):
        SourceContractScopeContext(
            purpose="policy_analysis",
            decision_time=datetime(2026, 6, 1),
        )


def test_legacy_requirement_preserves_raw_purpose_and_invalid_numeric_is_blocked(
    tmp_path: Path,
) -> None:
    source_contract_ref = "source_contract.credit.registry.v1"
    index = _scope_test_index(tmp_path)
    spec = contract_index._data_requirement_spec_from_legacy_requirement(
        {
            "requirement_id": "legacy:credit:raw-purpose",
            "expected_family": "credit_program_registry",
            "source_contract_purpose": 17,
            "source_contract_decision_time": "2026-06-01T00:00:00Z",
        }
    )
    assert spec.metadata["source_contract_purpose"] == 17

    report = index.build_data_requirement_binding_report([spec])

    finding = report["scenario_binding_findings"][0]
    scope = finding["source_contract_validation"]["scope_applicability"]
    assert finding["status"] == "failed"
    assert finding["blocker_code"] == "source_contract_purpose_invalid"
    assert scope["status"] == "blocked"
    assert scope["purpose_status"] == "not_established"
    assert "source_contract_purpose_invalid" in scope["reason_codes"]
    assert report["compiled_data_requirement_specs"][0]["metadata"]["source_contract_purpose"] == 17
    assert source_contract_ref in json.dumps(report["source_contract_bindings"])


def test_contract_index_reports_openlineage_facets_as_missing_facets(
    tmp_path: Path,
) -> None:
    contract = _complete_contract(
        contract_id="contract.production_msme_panel",
        source_family="production_msme_panel",
    )
    for key in (
        "dataset_identity",
        "freshness_ref",
        "quality_assertion_refs",
        "claim_bindability_refs",
    ):
        contract.pop(key)
    root = _production_root(
        tmp_path,
        contracts=[contract],
        bindings=[
            {
                "binding_id": "binding.msme",
                "contract_id": "contract.production_msme_panel",
                "scenario_source_family": "production_msme_panel",
            }
        ],
    )

    finding = ProductionDataContractIndex.load(root).build_scenario_binding_report(
        _scenario_contract(_requirement("production_msme_panel"))
    )["scenario_binding_findings"][0]

    assert finding["status"] == "failed"
    assert set(finding["missing_facets"]) >= {
        "dataset_identity",
        "freshness_ref",
        "quality_assertion_refs",
        "claim_bindability_refs",
    }
    assert "data-quality" not in json.dumps(finding["missing_facets"]).casefold()


def _production_root(
    tmp_path: Path,
    *,
    contracts: list[dict[str, Any]],
    bindings: list[dict[str, Any]],
    source_contracts: list[dict[str, Any]] | None = None,
    declare_digests: bool = True,
) -> Path:
    root = tmp_path / "production_data"
    curated = root / "canonical/local_data_20260501/policy_engine_data/curated"
    curated.mkdir(parents=True)
    (root / "datasets_v1").mkdir(parents=True)
    manifest = {
        "schema_version": "1.0",
        "generated_at": "2026-05-01T00:00:00Z",
        "bundles": {
            "curated": {
                "role": "fabric_curated_catalog",
                "version_id": "local_data_20260501",
                "readiness": "ready",
                "path": "canonical/local_data_20260501/policy_engine_data/curated",
                "required_files": [
                    "data_contracts.json",
                    "source_bindings.json",
                    "source_contracts_v2.json",
                ],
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
    (root / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    (curated / "data_contracts.json").write_text(
        json.dumps({"schema_version": "1.0", "contracts": contracts}),
        encoding="utf-8",
    )
    (curated / "source_bindings.json").write_text(
        json.dumps({"schema_version": "1.0", "bindings": bindings}),
        encoding="utf-8",
    )
    (curated / "source_contracts_v2.json").write_text(
        json.dumps(
            {
                "schema_version": "fabric.source_contract.v2",
                "contracts": {
                    row["id"]: row for row in source_contracts or _default_source_contracts()
                },
            }
        ),
        encoding="utf-8",
    )
    if declare_digests:
        _declare_curated_digests(root)
    return root


def _write_source_contract_records(
    root: Path,
    records: list[dict[str, Any]],
) -> None:
    manifest_path = root / "manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    curated = root / manifest["bundles"]["curated"]["path"]
    source_contracts_path = curated / "source_contracts_v2.json"
    payload = json.loads(source_contracts_path.read_text(encoding="utf-8"))
    payload["contracts"] = records
    source_contracts_path.write_text(json.dumps(payload), encoding="utf-8")
    _declare_curated_digests(root)


def _declare_curated_digests(root: Path) -> None:
    manifest_path = root / "manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    curated = manifest["bundles"]["curated"]
    curated["artifact_checksums"] = {
        name: hashlib.sha256((root / curated["path"] / name).read_bytes()).hexdigest()
        for name in curated["required_files"]
    }
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")


def _complete_contract(
    *,
    contract_id: str,
    source_family: str,
    source_contract_ref: str | None = None,
) -> dict[str, Any]:
    return {
        "contract_id": contract_id,
        "dataset_identity": f"dataset:{source_family}:202605",
        "source_family": source_family,
        "source_contract_ref": source_contract_ref or f"source_contract.{source_family}.v1",
        "source_rights": "public_sector_reuse",
        "dictionary_ref": "sha256:" + "d" * 64,
        "schema_ref": "sha256:" + "s" * 64,
        "field_refs": ["program_id", "firm_id", "region", "credit_amount"],
        "unit_refs": ["uah", "firm"],
        "geography_refs": ["UA", "oblast"],
        "time_coverage_refs": ["2024-01-01/2026-05-01"],
        "quality_refs": ["quality:credit-program-registry:v1"],
        "missingness_refs": ["missingness:credit-program-registry:v1"],
        "lineage_refs": ["lineage:ministry-credit-registry:v1"],
        "transformation_refs": ["transform:normalize-credit-program-registry:v1"],
        "derived_feature_bindings": ["feature:wartime_credit_intensity:v1"],
        "freshness_ref": "freshness:2026-05-01",
        "recency_ref": "as_of:2026-05-01",
        "quality_assertion_refs": [f"quality-assertion:{source_family}:v1"],
        "construct_validity_refs": ["construct:credit-program-eligibility:v1"],
        "outlier_refs": ["outliers:credit-program-registry:v1"],
        "claim_bindability_refs": [f"claim-bindability:{source_family}:v1"],
    }


def _default_source_contracts() -> list[dict[str, Any]]:
    return [
        _source_contract_record(
            source_contract_id="source_contract.credit_program_registry.v1",
            version="1.1.0",
            status="active",
        ),
        _source_contract_record(
            source_contract_id="source_contract.production_msme_panel.v1",
            version="1.1.0",
            status="active",
        ),
        _source_contract_record(
            source_contract_id="source_contract.regional_displacement_indicators.v1",
            version="1.1.0",
            status="active",
        ),
    ]


@lru_cache(maxsize=1)
def _source_contract_template() -> dict[str, Any]:
    payload = json.loads(
        (REPO_ROOT / "schemas/snapshots/fabric/source_contracts_v2.json").read_text(
            encoding="utf-8"
        )
    )
    return payload["contracts"]["ckan.catalog.generic"]["contract"]


def _scoped_source_contract_record(
    *,
    source_contract_id: str,
    version: str,
    status: str,
    allowed_uses: list[str] | None = None,
    sunset_at: str | None = None,
) -> dict[str, Any]:
    return _source_contract_record(
        source_contract_id=source_contract_id,
        version=version,
        status=status,
        source_scope=(
            "ministry.credit_registry",
            "wartime_credit_programs",
            "credit_registry",
        ),
        allowed_uses=allowed_uses,
        sunset_at=sunset_at,
    )


def _source_contract_record(
    *,
    source_contract_id: str,
    version: str,
    status: str,
    source_scope: tuple[str, str, str] | None = None,
    allowed_uses: list[str] | None = None,
    disallowed_uses: list[str] | None = None,
    sunset_at: str | None = None,
) -> dict[str, Any]:
    from polisyos.fabric.connectors.contracts import SourceContract

    contract = deepcopy(_source_contract_template())
    contract["id"] = source_contract_id
    contract["version"] = version
    contract["status"] = status
    source = dict(contract["source"])
    if source_scope is None:
        source_scope = (
            f"test.{source_contract_id}",
            f"dataset.{source_contract_id}",
            f"test_{source_contract_id.replace('.', '_')}",
        )
    (
        source["connector_id"],
        source["dataset_pattern"],
        source["profile_id"],
    ) = source_scope
    contract["source"] = source
    if allowed_uses is not None or disallowed_uses is not None:
        terms = dict(contract["terms"])
        if allowed_uses is not None:
            terms["allowed_uses"] = allowed_uses
        if disallowed_uses is not None:
            terms["disallowed_uses"] = disallowed_uses
        contract["terms"] = terms
    if status in {"deprecated", "sunset"} or sunset_at is not None:
        contract["deprecation"] = {
            "deprecated_at": "2029-01-01T00:00:00Z",
            "sunset_at": sunset_at or "2030-01-01T00:00:00Z",
            "reason": "The source contract is being retired for this test.",
            "migration_note": "Keep historical reads bound to the prior version.",
        }
    else:
        contract["deprecation"] = None
    return SourceContract.model_validate(contract).to_snapshot_record()


def _requirement(source_family: str) -> ScenarioEvidenceRequirement:
    return ScenarioEvidenceRequirement(
        requirement_id=(f"scenario:ukraine_msme_wartime_credit_support:data:{source_family}"),
        domain="data",
        expected_family=source_family,
        required_facets=DATA_REQUIRED_FACETS,
        claim_scope=("major_recommendations",),
        jurisdiction="UA",
        temporal_scope="2026",
        authority_scope=("UA", "wartime_msme_support"),
        instrument_type="wartime_credit_support",
        beneficiary_class="msme",
        rights_scope="public_policy_research",
        producer_owner="team-fabric",
        reader_owner="team-runtime-quality",
    )


def _compiled_credit_requirement() -> DataRequirementSpec:
    report = DataRequirementCompiler().compile_for_scenario(
        {
            "scenario_id": "compiled-credit-scope-fixture",
            "domain": "fiscal",
            "text": "Assess a credit programme for displaced small businesses.",
            "expected_evidence_contract": {
                "admissible_data_source_families": ["credit_program_registry"]
            },
        }
    )
    matches = tuple(
        spec for spec in report.specs if spec.required_data_families == ("credit_program_registry",)
    )
    assert len(matches) == 1
    return matches[0]


def _scope_test_index(
    tmp_path: Path, *, sunset_at: str | None = None
) -> ProductionDataContractIndex:
    source_contract_ref = "source_contract.credit.registry.v1"
    root = _production_root(
        tmp_path,
        contracts=[
            _complete_contract(
                contract_id="contract.credit_registry",
                source_family="credit_program_registry",
                source_contract_ref=source_contract_ref,
            )
        ],
        bindings=[
            {
                "binding_id": "binding.credit_registry",
                "contract_id": "contract.credit_registry",
                "scenario_source_family": "credit_program_registry",
            }
        ],
        source_contracts=[
            _source_contract_record(
                source_contract_id=source_contract_ref,
                version="1.1.0",
                status="active",
                sunset_at=sunset_at,
            )
        ],
    )
    return ProductionDataContractIndex.load(root)


def _data_requirement_spec(source_family: str) -> dict[str, Any]:
    return {
        "schema_version": "policyos.data_requirement_spec.v1",
        "requirement_id": f"data-requirement:claim-credit:{source_family}",
        "claim_id": "claim-credit",
        "claim_family": "causal",
        "claim_type": "causal",
        "claim_use": "decision_support",
        "required_data_families": [source_family],
        "scope": {
            "population": "msmes",
            "geography": "state_or_region",
            "time": "annual",
            "time_role": "observation_time",
        },
        "recency_horizon": "P90D",
        "lineage_strictness": "strict",
        "quality_minima": {
            "min_quality_score": 0.8,
            "min_completeness": 0.95,
        },
        "missingness_tolerance": 0.05,
        "transformation_tolerance": "traceable",
        "admissibility_predicates": [
            "source_family_matches_compiled_requirement",
            "source_contract_active",
        ],
        "mandatory_facets": [
            "source_contract_ref",
            *DATA_REQUIRED_FACETS,
            "freshness_ref",
            "quality_assertion_refs",
            "construct_validity_refs",
            "outlier_refs",
            "claim_bindability_refs",
        ],
        "facet_refs": ["facet:instrument"],
        "obligation_refs": ["obl:data"],
        "concept_spine_refs": ["concept:msme"],
        "authority_profile_refs": ["authority:production"],
        "metadata": {
            "source_contract_purpose": "policy_analysis",
            "source_contract_decision_time": "2026-06-01T00:00:00Z",
        },
    }


def _scenario_contract(
    *requirements: ScenarioEvidenceRequirement,
    source_contract_purpose: str | None = "policy_analysis",
    source_contract_decision_time: object | None = "2026-06-01T00:00:00Z",
) -> dict[str, Any]:
    requirement_rows = []
    for requirement in requirements:
        row = requirement.to_dict()
        if source_contract_purpose is not None:
            row["source_contract_purpose"] = source_contract_purpose
        if source_contract_decision_time is not None:
            row["source_contract_decision_time"] = source_contract_decision_time
        requirement_rows.append(row)
    return {
        "schema_version": "policyos.scenario_evidence_contract.v1",
        "contract_id": "scenario-evidence-contract:ukraine_msme_wartime_credit_support:v1",
        "scenario_id": "ukraine_msme_wartime_credit_support",
        "requirements": requirement_rows,
    }
