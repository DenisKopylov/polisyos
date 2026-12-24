from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import pytest

from polisyos.core.artifacts import FileSystemCAS
from polisyos.runtime.quality.proving_ground import bounded_request_agent as g6
from tools.lib.fs import external_output_directory
from tools.quality.validation import check_policy_design_case_layer3_g6_readiness as validator

REPO_ROOT = Path(__file__).resolve().parents[3]
G6_SCHEMA_VERSION = "policyos.policy_design_case.layer3_g6_bounded_agent.v1"
G6_RULE_VERSION = "policyos.layer3.g6.bounded_agent.v1"

EXPECTED_ARTIFACT_PATHS = {
    "architecture/policy_design_case/layer3_g6_dependency_readiness_snapshot.json",
    "architecture/policy_design_case/layer3_g6_request_envelope.json",
    "architecture/policy_design_case/layer3_g6_request_classification.json",
    "architecture/policy_design_case/layer3_g6_policy_grammar_projection.json",
    "architecture/policy_design_case/layer3_g6_grammar_expansion_candidates.json",
    "architecture/policy_design_case/layer3_g6_grounding_demand_record.json",
    "architecture/policy_design_case/layer3_g6_tool_contract_summary.json",
    "architecture/policy_design_case/layer3_g6_prompt_tool_ledger_projection.json",
    "architecture/policy_design_case/layer3_g6_hypothesis_ledger_projection.json",
    "architecture/policy_design_case/layer3_g6_search_ledger.json",
    "architecture/policy_design_case/layer3_g6_orchestration_choice_audit.json",
    "architecture/policy_design_case/layer3_g6_counterexample_refinement_record.json",
    "architecture/policy_design_case/layer3_g6_design_record_candidate_handoff.json",
    "architecture/policy_design_case/layer3_g6_candidate_authority_firewall_report.json",
    "architecture/policy_design_case/layer3_g6_g5_invocation_plan.json",
    "architecture/policy_design_case/layer3_g6_g5_consumer_gate.json",
    "architecture/policy_design_case/layer3_g6_orchestration_continuity.json",
    "architecture/policy_design_case/layer3_g6_replay_manifest.json",
    "architecture/policy_design_case/layer3_g6_agent_run_records.json",
    "architecture/policy_design_case/layer3_g6_grounded_result_or_abstention.json",
    "architecture/policy_design_case/layer3_g6_demand_pull_vs_abstention_delta.json",
    "architecture/policy_design_case/layer3_g6_agent_audit_surface.json",
    "architecture/policy_design_case/layer3_g6_public_export_projection_refs.json",
    "architecture/policy_design_case/layer3_g6_conformance_report.json",
    "architecture/policy_design_case/layer3_g6_health_metric_delta.toml",
    "architecture/policy_design_case/layer3_g6_agent_route_contract_registry.toml",
    "architecture/policy_design_case/layer3_g6_registry_ratchet_delta.json",
    "architecture/policy_design_case/layer3_g6_readiness_manifest.json",
}
EXPECTED_MANIFEST_DRIFT_KEYS = {
    "g6_engineering_readiness_status",
    "g6_grounded_value_closure_status",
    "g6_policy_grammar_status",
    "g6_agent_loop_trace_status",
    "g6_llm_client_status",
    "g6_search_ledger_status",
    "g6_search_ledger_authority_boundary_status",
    "g6_design_record_candidate_handoff_status",
    "g6_g4_source_design_record_boundary_status",
    "g6_g5_bridge_status",
    "g6_g5_may_not_use_for_boundary_status",
    "g6_orchestration_choice_audit_status",
    "g6_compression_loss_receipt_status",
    "g6_authority_delta_completeness_status",
    "g6_summary_authority_preservation_status",
    "g6_authority_preserving_public_export_status",
    "g6_orchestration_continuity_status",
    "g6_replay_manifest_status",
    "g6_replay_drift_status",
    "g6_runtime_import_boundary_status",
    "g6_public_projection_contract_status",
    "g6_outside_envelope_abstention_quality_status",
    "g6_demand_pull_vs_abstention_status",
}

TASK1_REQUIRED_ISSUE_CODES = {
    "layer3_g6_g5_readiness_missing",
    "layer3_g6_request_envelope_missing",
    "layer3_g6_policy_grammar_projection_missing",
    "layer3_g6_llm_client_unavailable",
    "layer3_g6_agent_candidate_used_as_authority",
    "layer3_g6_g5_bypass_attempt",
    "layer3_g6_public_raw_prompt_leak",
    "layer3_g6_persisted_artifact_missing",
}


def _validator() -> Any:
    return validator


def _artifact_hashes(root: Path, paths: Any) -> dict[str, str]:
    return {
        Path(path).as_posix(): hashlib.sha256((root / path).read_bytes()).hexdigest()
        for path in paths
    }


def test_layer3_g6_readiness_module_declares_red_baseline_contract() -> None:
    validator = _validator()
    expected_paths = {path.as_posix() for path in validator.EXPECTED_ARTIFACT_PATHS}

    assert validator.G6_SCHEMA_VERSION == g6.G6_SCHEMA_VERSION == G6_SCHEMA_VERSION
    assert validator.G6_RULE_VERSION == g6.G6_RULE_VERSION == G6_RULE_VERSION
    assert expected_paths == EXPECTED_ARTIFACT_PATHS
    assert set(validator.EXPECTED_MANIFEST_DRIFT_KEYS) >= EXPECTED_MANIFEST_DRIFT_KEYS
    assert set(validator.ALL_ISSUE_CODES) >= TASK1_REQUIRED_ISSUE_CODES


def test_layer3_g6_readiness_passes_for_persisted_runtime_bundle(tmp_path: Path) -> None:
    validator = _validator()
    output_dir = tmp_path / "g6-output"
    output_dir.mkdir()
    source_hashes = _artifact_hashes(REPO_ROOT, validator.EXPECTED_ARTIFACT_PATHS)

    write_report = validator.validate_layer3_g6_readiness(
        REPO_ROOT,
        write=True,
        output_dir=output_dir,
    )
    validation = validator.validate_layer3_g6_readiness(REPO_ROOT)

    assert write_report["status"] == "pass"
    assert write_report["artifacts"]["tool_result_store_directory"] == "g6-tool-results"
    assert validation["artifacts"]["tool_result_store_directory"] is None
    assert write_report["artifacts"]["written_artifact_paths"] == [
        path.as_posix() for path in validator.EXPECTED_ARTIFACT_PATHS
    ]
    assert all((output_dir / path).is_file() for path in validator.EXPECTED_ARTIFACT_PATHS)
    assert _artifact_hashes(REPO_ROOT, validator.EXPECTED_ARTIFACT_PATHS) == source_hashes
    dependency_snapshot = json.loads(
        (output_dir / validator.DEPENDENCY_READINESS_SNAPSHOT_PATH).read_text(encoding="utf-8")
    )
    from polisyos.core.artifacts import ArtifactRef, load_core_json_artifact
    from polisyos.scientist.agent.tools.registry import (
        ToolExecutionArtifact,
        load_tool_execution_artifact,
    )

    tool_result_store = FileSystemCAS(output_dir / "g6-tool-results")
    readback_evidence = dependency_snapshot["dependency_evidence"][
        "tool_execution_artifact_readback"
    ]
    persisted_call_refs = readback_evidence["verified_call_refs"]
    persisted_output_refs = readback_evidence["verified_output_refs"]
    assert persisted_call_refs
    assert len(persisted_call_refs) == len(persisted_output_refs)
    for call_ref, output_ref in zip(persisted_call_refs, persisted_output_refs, strict=True):
        call_artifact = load_tool_execution_artifact(
            tool_result_store,
            ArtifactRef.model_validate_json(call_ref),
        )
        output_payload = load_core_json_artifact(
            tool_result_store,
            ArtifactRef.model_validate_json(output_ref),
        )
        assert call_artifact.status == "completed"
        assert ToolExecutionArtifact.model_validate(output_payload) == call_artifact

    assert validation["status"] == "pass"
    assert validation["artifacts"]["missing_persisted_artifact_paths"] == []
    assert validation["summary"]["g6_g5_bridge_status"] == "pass"
    assert dependency_snapshot["readiness_scope"] == "bounded_g6_producer_consumer_wiring"
    assert dependency_snapshot["dependency_statuses"]["layer3_g5_bridge"] == "pass"
    assert dependency_snapshot["dependency_statuses"]["tool_execution_artifact_readback"] == "pass"
    assert (
        dependency_snapshot["dependency_evidence"]["tool_execution_artifact_readback"]["store_ref"]
        == "g6-tool-results"
    )
    assert dependency_snapshot["dependency_evidence"]["tool_execution_artifact_readback"][
        "verified_artifact_count"
    ] == len(persisted_call_refs)
    assert (
        dependency_snapshot["dependency_evidence"]["layer3_g5_bridge"]["upstream_evidence_status"]
        == "blocked_unchanged_blocker"
    )
    assert (
        dependency_snapshot["dependency_evidence"]["policy_grammar_projection"]["source_status"]
        == "not_established_fixture"
    )
    assert (
        dependency_snapshot["dependency_evidence"]["replay_orchestration"][
            "independent_replay_status"
        ]
        == "not_established"
    )
    assert validation["summary"]["g6_policy_grammar_status"] == "pass"
    assert validation["summary"]["g6_agent_loop_trace_status"] == "pass"
    assert validation["summary"]["g6_llm_client_status"] in {
        "pass",
        "blocked_with_typed_issue",
    }
    assert validation["summary"]["g6_search_ledger_status"] == "pass"
    assert validation["summary"]["g6_search_ledger_authority_boundary_status"] == "pass"
    assert validation["summary"]["g6_orchestration_choice_audit_status"] == "pass"
    assert validation["summary"]["g6_compression_loss_receipt_status"] == "pass"
    assert validation["summary"]["g6_authority_delta_completeness_status"] == "pass"
    assert validation["summary"]["g6_summary_authority_preservation_status"] == "pass"
    assert validation["summary"]["g6_authority_preserving_public_export_status"] == ("pass")
    assert validation["summary"]["g6_orchestration_continuity_status"] == "pass"
    assert validation["summary"]["g6_replay_manifest_status"] == "pass"
    assert validation["summary"]["g6_runtime_import_boundary_status"] == "pass"
    assert validation["summary"]["g6_public_projection_contract_status"] == "pass"
    assert validation["summary"]["g6_engineering_readiness_status"] == "pass"
    assert validation["summary"]["g6_grounded_value_closure_status"] in {
        "pass",
        "blocked_by_current_g5_unchanged_blocker",
    }


def test_layer3_g6_dependency_snapshot_fails_closed_without_g5_gate_binding(
    tmp_path: Path,
) -> None:
    tool_result_store = FileSystemCAS(tmp_path / "g6-tool-results")
    bundle = validator._build_runtime_bundle(
        REPO_ROOT,
        tool_result_store=tool_result_store,
        tool_result_store_scope="temporary_test",
        tool_result_store_ref=None,
    )
    record = bundle["agent_run_records"][0]
    plan_payload = record.g5_invocation_plan.model_dump(mode="python")
    plan_payload["g5_w12d_consumer_gate_ref"] = None
    unbound_plan = g6.Layer3G6G5InvocationPlan.model_validate(plan_payload)
    record_payload = record.model_dump(mode="python")
    record_payload["g5_invocation_plan"] = unbound_plan
    unbound_record = g6.Layer3G6AgentRunRecord.model_validate(record_payload)

    dependencies = {
        "agent_loop": bundle["agent_loop_result"],
        "continuity": bundle["orchestration_continuity"],
        "replay_manifest": bundle["replay_manifest"],
        "replay_drift": bundle["replay_drift"],
        "tool_result_store": tool_result_store,
        "tool_result_store_scope": "temporary_test",
        "tool_result_store_ref": None,
    }
    valid_snapshot = bundle["dependency_readiness_snapshot"]
    loop = bundle["agent_loop_result"]
    for changed in (
        {"request_id": "different-request"},
        {
            "policy_grammar_projection": loop.policy_grammar_projection.model_copy(
                update={"projection_id": "different-projection"}
            )
        },
        {
            "request_envelope": loop.request_envelope.model_copy(
                update={"raw_request_fingerprint": "sha256:" + "0" * 64}
            )
        },
    ):
        mismatched = validator._dependency_readiness_snapshot(
            record=record, **{**dependencies, "agent_loop": loop.model_copy(update=changed)}
        )
        assert mismatched["status"] == "fail"
        assert mismatched["dependency_statuses"]["policy_grammar_projection"] == "fail"
    first_readback = validator._g6_tool_execution_artifact_readback(
        agent_loop=bundle["agent_loop_result"],
        tool_result_store=tool_result_store,
    )
    repeated_readback = validator._g6_tool_execution_artifact_readback(
        agent_loop=bundle["agent_loop_result"],
        tool_result_store=tool_result_store,
    )
    assert first_readback == repeated_readback
    assert first_readback["status"] == "pass"
    assert (
        first_readback["verified_artifact_count"]
        == valid_snapshot["dependency_evidence"]["tool_execution_artifact_readback"][
            "verified_artifact_count"
        ]
    )

    empty_store = FileSystemCAS(tmp_path / "empty-tool-results")
    missing_readback = validator._g6_tool_execution_artifact_readback(
        agent_loop=bundle["agent_loop_result"],
        tool_result_store=empty_store,
    )
    assert missing_readback["status"] == "fail"

    unbound_snapshot = validator._dependency_readiness_snapshot(
        record=unbound_record,
        **dependencies,
    )

    assert valid_snapshot["dependency_statuses"]["layer3_g5_bridge"] == "pass"
    assert (
        valid_snapshot["dependency_evidence"]["layer3_g5_bridge"]["upstream_evidence_status"]
        == "blocked_unchanged_blocker"
    )
    assert unbound_snapshot["status"] == "fail"
    assert unbound_snapshot["dependency_statuses"]["layer3_g5_bridge"] == "fail"
    assert (
        unbound_snapshot["dependency_evidence"]["layer3_g5_bridge"]["upstream_evidence_status"]
        == "not_established"
    )


def test_layer3_g6_readiness_mirrors_exact_artifact_and_drift_scaffold(
    tmp_path: Path,
) -> None:
    validator = _validator()
    output_dir = tmp_path / "g6-output"
    output_dir.mkdir()
    validation = validator.validate_layer3_g6_readiness(
        REPO_ROOT,
        write=True,
        output_dir=output_dir,
    )
    expected_paths = {path.as_posix() for path in validator.EXPECTED_ARTIFACT_PATHS}

    assert expected_paths == EXPECTED_ARTIFACT_PATHS
    assert set(validation["artifacts"]["written_artifact_paths"]) == expected_paths
    assert set(validator.EXPECTED_MANIFEST_DRIFT_KEYS) >= EXPECTED_MANIFEST_DRIFT_KEYS
    assert validation["summary"]["g6_manifest_runtime_drift_key_count"] == 0


def test_layer3_g6_readiness_requires_registered_artifacts_inventory_and_docs(
    tmp_path: Path,
) -> None:
    validator = _validator()
    output_dir = tmp_path / "g6-output"
    output_dir.mkdir()
    validation = validator.validate_layer3_g6_readiness(
        REPO_ROOT,
        write=True,
        output_dir=output_dir,
    )

    assert validation["status"] == "pass"
    assert validation["summary"]["g6_generated_artifacts_registration_status"] == "pass"
    assert validation["summary"]["g6_inventory_surface_status"] == "pass"
    assert validation["summary"]["g6_reference_docs_status"] == "pass"


def test_layer3_g6_registration_and_docs_fail_closed_when_markers_are_missing() -> None:
    validator = _validator()

    issues = validator._validate_registration_and_docs(
        {"generated_artifacts": "fail", "inventory": "fail", "docs": "fail"}
    )

    assert {
        "layer3_g6_generated_artifacts_family_missing",
        "layer3_g6_inventory_surface_missing",
        "layer3_g6_reference_index_missing",
    } <= {issue["code"] for issue in issues}


def test_layer3_g6_registration_rejects_stale_public_export_inventory(
    tmp_path: Path,
) -> None:
    validator = _validator()
    source_path = REPO_ROOT / validator.INVENTORY_PATH
    payload = json.loads(source_path.read_text(encoding="utf-8"))
    row = next(
        item
        for item in payload["artifacts"]
        if item.get("id") == "layer3_g6_public_export_projection_refs"
    )
    row["public_export_hook_status"] = "out_of_scope_reference_only"
    row["public_export_bundle_route_registered"] = False
    target_path = tmp_path / validator.INVENTORY_PATH
    target_path.parent.mkdir(parents=True)
    target_path.write_text(
        json.dumps(payload, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )

    statuses = validator._registration_statuses(tmp_path)

    assert statuses["inventory"] == "fail"


def test_layer3_g6_registration_rejects_stale_public_surface_prose(
    tmp_path: Path,
) -> None:
    validator = _validator()
    copied_paths = (
        validator.GENERATED_ARTIFACTS_TOML_PATH,
        validator.GENERATED_ARTIFACTS_DOC_PATH,
        validator.DOCS_SURFACE_PATH,
        validator.DOCUMENTATION_INVENTORY_PATH,
        validator.REFERENCE_INDEX_PATH,
        validator.PUBLIC_SURFACE_DOC_PATH,
    )
    for path in copied_paths:
        target = tmp_path / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(
            (REPO_ROOT / path).read_text(encoding="utf-8"),
            encoding="utf-8",
        )
    public_surface_path = tmp_path / validator.PUBLIC_SURFACE_DOC_PATH
    public_surface_text = public_surface_path.read_text(encoding="utf-8")
    safe_projection_marker = "owner-recomputed safe summary or governed refusal"
    assert safe_projection_marker in public_surface_text
    public_surface_path.write_text(
        public_surface_text.replace(
            safe_projection_marker,
            "caller-supplied clean summary",
            1,
        ),
        encoding="utf-8",
    )

    statuses = validator._registration_statuses(tmp_path)

    assert statuses["docs"] == "fail"


def test_layer3_g6_write_path_must_include_every_expected_artifact(
    monkeypatch: Any,
    tmp_path: Path,
) -> None:
    validator = _validator()
    output_dir = tmp_path / "g6-output"
    output_dir.mkdir()
    omitted = Path("architecture/policy_design_case/layer3_g6_agent_run_records.json")
    expected_paths = tuple(Path(path) for path in sorted(EXPECTED_ARTIFACT_PATHS))
    monkeypatch.setattr(validator, "EXPECTED_ARTIFACT_PATHS", expected_paths)
    monkeypatch.setattr(
        validator,
        "_write_artifacts",
        lambda _repo_root, _bundle: [path.as_posix() for path in expected_paths if path != omitted],
    )

    validation = validator.validate_layer3_g6_readiness(
        REPO_ROOT,
        write=True,
        output_dir=output_dir,
    )

    assert validation["status"] == "fail"
    assert "layer3_g6_persisted_artifact_missing" in {
        issue["code"] for issue in validation["issues"]
    }


def test_layer3_g6_write_rejects_checkout_and_symlink_alias_before_build(
    monkeypatch: Any,
    tmp_path: Path,
) -> None:
    validator = _validator()

    def unexpected_build(_repo_root: Path) -> dict[str, Any]:
        pytest.fail("output admission must happen before runtime bundle construction")

    monkeypatch.setattr(validator, "_build_runtime_bundle", unexpected_build)
    with pytest.raises(ValueError, match="outside the source root"):
        validator.validate_layer3_g6_readiness(
            REPO_ROOT,
            write=True,
            output_dir=REPO_ROOT / "architecture" / "policy_design_case",
        )

    alias = tmp_path / "policy-case-alias"
    alias.symlink_to(REPO_ROOT / "architecture" / "policy_design_case", target_is_directory=True)
    with pytest.raises(ValueError, match="outside the source root"):
        validator.validate_layer3_g6_readiness(REPO_ROOT, write=True, output_dir=alias)


def test_layer3_g6_cli_rejects_output_alias_into_checkout_before_validation(
    monkeypatch: Any,
    tmp_path: Path,
) -> None:
    validator = _validator()
    output_name = f"g6-forbidden-{tmp_path.name}.json"
    alias = tmp_path / "policy-case-alias"
    alias.symlink_to(REPO_ROOT / "architecture" / "policy_design_case", target_is_directory=True)
    target = REPO_ROOT / "architecture" / "policy_design_case" / output_name

    def unexpected_validation(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
        pytest.fail("CLI output admission must happen before validation")

    monkeypatch.setattr(validator, "validate_layer3_g6_readiness", unexpected_validation)
    with pytest.raises(ValueError, match="outside the source root"):
        validator.main(["--repo-root", str(REPO_ROOT), "--output", str(alias / output_name)])
    assert not target.exists()


def test_layer3_g6_output_guard_rejects_git_override_and_supports_existing_sink(
    monkeypatch: Any,
    tmp_path: Path,
) -> None:
    alternate_source = tmp_path / "alternate-source"
    alternate_source.mkdir()
    git_environment = {
        key: value for key, value in os.environ.items() if not key.startswith("GIT_")
    }
    git_environment["GIT_OPTIONAL_LOCKS"] = "0"
    subprocess.run(
        ["git", "init", "--quiet", str(alternate_source)],
        check=True,
        capture_output=True,
        env=git_environment,
        text=True,
    )
    monkeypatch.setenv("GIT_DIR", str(tmp_path / "redirected-git-dir"))

    with pytest.raises(ValueError, match="outside the active checkout"):
        external_output_directory(
            REPO_ROOT / "architecture" / "policy_design_case",
            source_root=alternate_source,
            require_empty=False,
        )

    persistent_output = tmp_path / "persistent-output"
    persistent_output.mkdir()
    marker = persistent_output / "existing-receipt.json"
    marker.write_text("{}\n", encoding="utf-8")
    assert (
        external_output_directory(
            persistent_output,
            source_root=REPO_ROOT,
            require_empty=False,
        )
        == persistent_output.resolve()
    )


def test_layer3_g6_external_generation_preserves_source_and_is_order_independent(
    monkeypatch: Any,
    tmp_path: Path,
) -> None:
    validator = _validator()
    expected_paths = tuple(validator.EXPECTED_ARTIFACT_PATHS)
    source_manifest = REPO_ROOT / validator.READINESS_MANIFEST_PATH
    source_hashes = _artifact_hashes(REPO_ROOT, expected_paths)
    original_payload = json.loads(source_manifest.read_text(encoding="utf-8"))
    # Freeze one actual bounded invocation including its small CAS receipt. The
    # order check compares writes of identical inputs, not new timed executions.
    seed = FileSystemCAS(tmp_path / "seed")
    bundle = validator._build_runtime_bundle(
        REPO_ROOT,
        tool_result_store=seed,
        tool_result_store_scope="external_output_directory",
        tool_result_store_ref="g6-tool-results",
    )

    def replay_frozen_input(
        root: Path,
        *,
        tool_result_store: FileSystemCAS,
        tool_result_store_scope: str,
        tool_result_store_ref: str | None,
    ) -> dict[str, Any]:
        assert root == REPO_ROOT
        assert tool_result_store_scope == "external_output_directory"
        assert tool_result_store_ref == "g6-tool-results"
        assert tool_result_store.root.is_relative_to(tmp_path.resolve())
        shutil.copytree(
            seed.root / "artifacts", tool_result_store.root / "artifacts", dirs_exist_ok=True
        )
        readback = validator._g6_tool_execution_artifact_readback(
            agent_loop=bundle["agent_loop_result"], tool_result_store=tool_result_store
        )
        assert readback["status"] == "pass" and readback["verified_artifact_count"] > 0
        return bundle

    drift_key = "g6_engineering_readiness_status"
    corrupted_payload = json.loads(json.dumps(original_payload))
    corrupted_payload["summary"][drift_key] = "blocked"
    corrupted_manifest = tmp_path / "corrupted-source-manifest.json"
    corrupted_manifest.write_text(
        json.dumps(corrupted_payload, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    corrupted_bytes = corrupted_manifest.read_bytes()
    original_resolver = validator._resolve_repo_path
    monkeypatch.setattr(validator, "_build_runtime_bundle", replay_frozen_input)

    def resolve_with_corrupted_source(repo_root: Path, path: Path) -> Path:
        if (
            Path(repo_root).resolve() == REPO_ROOT
            and Path(path) == validator.READINESS_MANIFEST_PATH
        ):
            return corrupted_manifest
        return original_resolver(repo_root, path)

    monkeypatch.setattr(validator, "_resolve_repo_path", resolve_with_corrupted_source)
    output_dir = tmp_path / "materialized"
    output_dir.mkdir()
    report = validator.validate_layer3_g6_readiness(
        REPO_ROOT,
        write=True,
        output_dir=output_dir,
    )

    issue_codes = {issue["code"] for issue in report["issues"]}
    assert report["status"] == "fail"
    assert "layer3_g6_replay_drift_unexplained" in issue_codes
    assert corrupted_manifest.read_bytes() == corrupted_bytes
    assert _artifact_hashes(REPO_ROOT, expected_paths) == source_hashes
    assert report["artifacts"]["written_artifact_paths"] == []
    assert not list(output_dir.iterdir())

    monkeypatch.setattr(validator, "_resolve_repo_path", original_resolver)
    # Keep the original positive snapshot but omit the actual tool artifacts.
    # The full producer must refuse output even with an intact source manifest.
    missing = tmp_path / "missing-tool-result"
    missing.mkdir()
    with monkeypatch.context() as omitted:
        omitted.setattr(validator, "_build_runtime_bundle", lambda _root, **_kwargs: bundle)
        rejected = validator.validate_layer3_g6_readiness(REPO_ROOT, write=True, output_dir=missing)
    assert rejected["status"] == rejected["summary"]["status"] == "fail"
    assert "layer3_g6_persisted_artifact_missing" in rejected["summary"]["issue_codes"]
    assert not rejected["artifacts"]["written_artifact_paths"] and not list(missing.iterdir())

    output_dirs = (tmp_path / "first", tmp_path / "second")
    for output_dir in output_dirs:
        output_dir.mkdir()

    with ThreadPoolExecutor(max_workers=2) as executor:
        futures = [
            executor.submit(
                validator.validate_layer3_g6_readiness,
                REPO_ROOT,
                write=True,
                output_dir=output_dir,
            )
            for output_dir in output_dirs
        ]
        reports = [future.result() for future in futures]

    expected_order = [path.as_posix() for path in expected_paths]
    for completed in reports:
        assert completed["status"] == "pass"
        assert completed["artifacts"]["written_artifact_paths"] == expected_order
    first_hashes = _artifact_hashes(output_dirs[0], expected_paths)
    assert _artifact_hashes(output_dirs[1], expected_paths) == first_hashes
    with pytest.raises(ValueError, match="empty and dedicated"):
        validator._write_artifacts(output_dirs[0], bundle)
    assert _artifact_hashes(output_dirs[0], expected_paths) == first_hashes

    reversed_output = tmp_path / "reversed"
    reversed_output.mkdir()
    reverse_order = tuple(reversed(expected_paths))
    monkeypatch.setattr(validator, "EXPECTED_ARTIFACT_PATHS", reverse_order)
    reversed_report = validator.validate_layer3_g6_readiness(
        REPO_ROOT, write=True, output_dir=reversed_output
    )
    assert reversed_report["status"] == "pass"
    assert reversed_report["artifacts"]["written_artifact_paths"] == [
        path.as_posix() for path in reverse_order
    ]
    assert _artifact_hashes(reversed_output, expected_paths) == first_hashes
    assert _artifact_hashes(REPO_ROOT, expected_paths) == source_hashes


def test_layer3_g6_persisted_compression_tamper_fails_closed(
    tmp_path: Path,
) -> None:
    validator = _validator()
    report = validator.validate_layer3_g6_readiness(REPO_ROOT, write=True, output_dir=tmp_path)
    assert report["status"] == "pass"
    run_records_path = tmp_path / validator.AGENT_RUN_RECORDS_PATH
    payload = json.loads(run_records_path.read_text(encoding="utf-8"))
    receipt = payload["agent_run_records"][0]["prompt_tool_ledger_projection"][
        "prompt_tool_ledger"
    ]["compression_loss_receipts"][0]
    receipt["retained_limitations"] = []
    run_records_path.write_text(
        json.dumps(payload, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )

    issues = validator._validate_persisted_artifacts(tmp_path)

    assert "layer3_g6_compression_loss_receipt_blocked" in {issue["code"] for issue in issues}


def test_layer3_g6_persisted_public_export_tamper_fails_closed(
    tmp_path: Path,
) -> None:
    validator = _validator()
    report = validator.validate_layer3_g6_readiness(REPO_ROOT, write=True, output_dir=tmp_path)
    assert report["status"] == "pass"
    public_export_path = tmp_path / validator.PUBLIC_EXPORT_PROJECTION_REFS_PATH
    payload = json.loads(public_export_path.read_text(encoding="utf-8"))
    compression_result = payload["public_export_bundle"]["artifacts"][
        "g6_summary_authority_preservation"
    ]["compression_result"]
    compression_result["summary"]["limitations"] = []
    public_export_path.write_text(
        json.dumps(payload, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )

    issues = validator._validate_persisted_artifacts(tmp_path)

    assert "layer3_g6_public_projection_contract_failed" in {issue["code"] for issue in issues}
