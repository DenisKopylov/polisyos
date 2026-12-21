"""Check stored worker observations, graded outcomes, and their replay evidence."""

from __future__ import annotations

import hashlib
from collections.abc import Mapping
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from pydantic import BaseModel


def _validate_graded_outcome_report(
    report: dict[str, Any],
    issues: list[dict[str, str]],
) -> None:
    if report.get("schema_version") != (
        "policyos.policy_design_case.layer3_gy.graded_outcome_routing_report.v2"
    ):
        issues.append({"code": "layer3_gy_graded_outcome_schema_version_invalid"})
    outcomes = report.get("graded_outcomes")
    if not isinstance(outcomes, list):
        issues.append({"code": "layer3_gy_graded_outcomes_missing"})
        return
    for index, outcome in enumerate(outcomes):
        if not isinstance(outcome, dict):
            issues.append({"code": "layer3_gy_graded_outcome_not_object", "index": str(index)})
            continue
        if outcome.get("terminal_state") != "grounded_partial_admissible":
            issues.append(
                {
                    "code": "layer3_gy_graded_outcome_terminal_invalid",
                    "index": str(index),
                }
            )
        if outcome.get("conversion_outcome") != "publish-with-limitation":
            issues.append(
                {
                    "code": "layer3_gy_graded_outcome_conversion_invalid",
                    "index": str(index),
                }
            )
        if outcome.get("decision_grade") not in {
            "descriptive_only",
            "advisory_admissible",
        }:
            issues.append(
                {
                    "code": "layer3_gy_graded_outcome_decision_grade_uncapped",
                    "index": str(index),
                }
            )
        if not outcome.get("limitation_refs"):
            issues.append(
                {
                    "code": "layer3_gy_graded_outcome_limitation_missing",
                    "index": str(index),
                }
            )
        may_not_use_for = set(outcome.get("may_not_use_for") or [])
        if not may_not_use_for or "production_decision" not in may_not_use_for:
            issues.append(
                {
                    "code": "layer3_gy_graded_outcome_deny_list_missing",
                    "index": str(index),
                }
            )
        if outcome.get("floor_relaxation_used") is not False:
            issues.append(
                {
                    "code": "layer3_gy_graded_outcome_floor_relaxation_used",
                    "index": str(index),
                }
            )
        ref = str(outcome.get("output_search_exit_contract_ref") or "")
        if not _looks_like_sha256_ref(ref):
            issues.append(
                {
                    "code": "layer3_gy_graded_outcome_contract_ref_invalid",
                    "index": str(index),
                }
            )
    non_value = report.get("honest_non_value_outcomes")
    if not isinstance(non_value, list):
        issues.append({"code": "layer3_gy_honest_non_value_outcomes_missing"})
        return
    for index, outcome in enumerate(non_value):
        if not isinstance(outcome, dict):
            issues.append(
                {"code": "layer3_gy_honest_non_value_outcome_not_object", "index": str(index)}
            )
            continue
        if outcome.get("terminal_state") not in {
            "grounded_abstention",
            "search_ceiling_repair_required",
            "acquisition_required",
            "a_spec_gap",
            "tool_failure",
            "composition_invalid",
            "recursive_blocked",
            "budget_exhausted",
            "human_decision_required",
        }:
            issues.append(
                {"code": "layer3_gy_honest_non_value_terminal_invalid", "index": str(index)}
            )
        if outcome.get("useful_design_credit") is not False:
            issues.append({"code": "layer3_gy_honest_non_value_forced_useful", "index": str(index)})
        if outcome.get("incompleteness_recorded") is not True:
            issues.append(
                {"code": "layer3_gy_honest_non_value_incompleteness_missing", "index": str(index)}
            )
    summary = report.get("summary")
    if isinstance(summary, dict):
        population = report.get("population")
        unreadable = report.get("unmeasurable_outcomes")
        if not isinstance(population, dict) or not isinstance(unreadable, list):
            issues.append({"code": "layer3_gy_graded_population_unaccounted"})
            return
        count = population.get("member_count")
        members = population.get("members")
        if type(count) is not int or count < 0 or not isinstance(members, list):
            issues.append({"code": "layer3_gy_graded_population_invalid"})
            return
        groups = (("graded", outcomes), ("non_value", non_value), ("unmeasurable", unreadable))
        expected_members = []
        for classification, rows in groups:
            for row in rows:
                if not isinstance(row, dict) or type(row.get("population_position")) is not int:
                    issues.append({"code": "layer3_gy_graded_population_member_invalid"})
                    return
                member = {
                    "population_position": row["population_position"],
                    "classification": classification,
                }
                for key in ("run_id", "job_id"):
                    if key in row:
                        member[key] = row[key]
                expected_members.append(member)
        positions = [row["population_position"] for row in expected_members]
        if (
            len(positions) != count
            or set(positions) != set(range(count))
            or sorted(expected_members, key=lambda row: row["population_position"]) != members
        ):
            issues.append({"code": "layer3_gy_graded_population_identity_drift"})
        if any(not isinstance(row.get("reason"), str) or not row["reason"] for row in unreadable):
            issues.append({"code": "layer3_gy_graded_unmeasurable_reason_missing"})
        expected_rate = None if unreadable or count == 0 else round(len(outcomes) / count, 4)
        if summary.get("useful_design_rate") != expected_rate:
            issues.append({"code": "layer3_gy_useful_design_rate_drift"})


def _has_finalized_control_store_observation(proof: Mapping[str, Any]) -> bool:
    """Check the worker proof's observed store read without treating it as HTTP evidence."""

    checks = proof.get("surface_reads_checked")
    if not isinstance(checks, list) or any(not isinstance(item, str) for item in checks):
        return False
    required_checks = {
        "control_store_current_execution_completed_job_record",
        "served_control_job_status_not_established",
    }
    if not required_checks.issubset(checks) or "runs_readback" in checks:
        return False
    readbacks = proof.get("surface_readbacks")
    if not isinstance(readbacks, list) or len(readbacks) != 1:
        return False
    readback = readbacks[0]
    if not isinstance(readback, Mapping):
        return False
    from polisyos.pdc import SearchTerminalKind

    terminal = readback.get("observed_terminal_kind")
    result = readback.get("observed_authority_result")
    if not isinstance(terminal, str) or terminal not in SearchTerminalKind:
        return False
    if terminal == SearchTerminalKind.ACQUISITION_REQUIRED:
        valid_result = result == "acquisition_required"
    elif terminal in (
        SearchTerminalKind.GROUNDED_ADMISSIBLE,
        SearchTerminalKind.GROUNDED_PARTIAL_ADMISSIBLE,
        SearchTerminalKind.GROUNDED_ABSTENTION,
    ):
        valid_result = result in ("verifier_stamped", "candidate_only", "repair_required")
    else:
        valid_result = result == "repair_required"
    markers = proof.get("artifacts_index_refs")
    if (
        not valid_result
        or readback.get("observed_authority_path") != "workspace_loop"
        or not isinstance(markers, list)
        or not all(isinstance(key, str) for key in markers)
        or "authority_derivation_trace_ref" in markers
        or markers.count("authority_derivation_trace_refs") != int(result == "verifier_stamped")
    ):
        return False
    expected_ref = proof.get("output_search_exit_contract_ref")
    return (
        readback.get("surface") == "control_plane_store"
        and readback.get("read_method")
        == "ControlPlaneStore.current_execution_completed_job_record"
        and readback.get("requested_endpoint") == proof.get("endpoint")
        and readback.get("job_id") == proof.get("job_id")
        and readback.get("run_id") == proof.get("run_id")
        and readback.get("observed_job_state") == "completed"
        and readback.get("observed_search_exit_contract_ref") == expected_ref
        and readback.get("matched_search_exit_contract_ref") is True
    )


def _authority_trace_chain_matches(
    contract: Mapping[str, Any],
    proof: Mapping[str, Any],
    index: object,
    *,
    progress: Mapping[str, Any] | None = None,
) -> bool:
    """Bind the completed store observation to the exact ordered trace payloads."""
    from polisyos.core.canon import CanonSpec, to_canonical_bytes

    traces = contract.get("authority_derivation_traces")
    terminal = contract.get("terminal_state")
    if not (
        isinstance(index, Mapping)
        and isinstance(terminal, Mapping)
        and isinstance(traces, list)
        and all(isinstance(trace, dict) for trace in traces)
        and _has_finalized_control_store_observation(proof)
    ):
        return False
    expected = [
        "sha256:"
        + hashlib.sha256(to_canonical_bytes(trace, CanonSpec(forbid_floats=False))).hexdigest()
        for trace in traces
    ]
    readback = proof["surface_readbacks"][0]
    result = readback["observed_authority_result"]
    key = "authority_derivation_trace_refs"
    outputs = proof.get("output_cas_refs")
    return (
        readback["observed_terminal_kind"] == terminal.get("kind")
        and (result == "verifier_stamped") == (contract.get("authority_boundary") is not None)
        and (result == "verifier_stamped") == bool(expected)
        and index.get(key) == expected
        and isinstance(outputs, list)
        and all(ref in outputs for ref in expected)
        and (
            progress is None
            or (progress.get(key) == expected and progress.get("authority_result") == result)
        )
    )


def _selected_output_profile_chain_issues(
    contract: Mapping[str, Any],
    proof: Mapping[str, Any],
    replay: Mapping[str, Any],
    readback: Mapping[str, Any] | None,
    artifacts_index: Mapping[str, Any] | None = None,
    *,
    artifact_store: object | None = None,
) -> list[dict[str, str]]:
    """Require the producer-selected output view to survive proof and fresh GET."""

    from pydantic import ValidationError

    from polisyos.runtime.quality.authority import (
        OutputCASManifestProfileRefusalError,
        output_cas_manifest_profiles_from_contract,
    )

    try:
        selected = output_cas_manifest_profiles_from_contract(
            contract,
            artifact_store=artifact_store,
            require_resolution=True,
            expected_run_id=(proof.get("run_id") if isinstance(proof.get("run_id"), str) else None),
            expected_job_id=(proof.get("job_id") if isinstance(proof.get("job_id"), str) else None),
        )
        expected = [item.model_dump(mode="json") for item in selected]
    except OutputCASManifestProfileRefusalError as exc:
        if exc.code == "measurement_root_selected_profile_missing":
            return [{"code": "layer3_gy_measurement_root_selected_profile_missing"}]
        return [{"code": "layer3_gy_selected_output_profile_contract_invalid"}]
    except (TypeError, ValueError, ValidationError):
        return [{"code": "layer3_gy_selected_output_profile_contract_invalid"}]

    issues: list[dict[str, str]] = []
    if not isinstance(contract.get("artifact_envelopes"), list):
        return [{"code": "layer3_gy_selected_output_profile_contract_invalid"}]
    proof_version = proof.get("schema_version")
    replay_version = replay.get("schema_version")
    proof_profiles = proof.get("output_cas_manifest_profiles")
    replay_profiles = replay.get("output_cas_manifest_profiles")
    if (proof_version == "policyos.policy_design_case.layer3_gy_loop.v2") != (
        replay_version == "policyos.runtime.outcome_replay_proof.v2"
    ):
        issues.append({"code": "layer3_gy_selected_output_profile_schema_pair_drift"})
    if proof_version == "policyos.policy_design_case.layer3_gy_loop.v2":
        if proof_profiles != expected:
            issues.append({"code": "layer3_gy_selected_output_profile_run_proof_drift"})
    elif expected:
        issues.append({"code": "layer3_gy_selected_output_profile_run_proof_version_missing"})
    if replay_version == "policyos.runtime.outcome_replay_proof.v2":
        if replay_profiles != expected:
            issues.append({"code": "layer3_gy_selected_output_profile_replay_drift"})
    elif expected:
        issues.append({"code": "layer3_gy_selected_output_profile_replay_version_missing"})

    if readback is not None:
        if not (
            proof_version == "policyos.policy_design_case.layer3_gy_loop.v2"
            and replay_version == "policyos.runtime.outcome_replay_proof.v2"
        ):
            issues.append({"code": "layer3_gy_selected_output_profile_current_schema_missing"})
        if readback.get("observed_search_exit_contract_ref") != proof.get(
            "output_search_exit_contract_ref"
        ):
            issues.append({"code": "layer3_gy_selected_output_profile_get_contract_ref_drift"})
        if readback.get("observed_search_exit_contract_hash") != replay.get("output_hash"):
            issues.append({"code": "layer3_gy_selected_output_profile_get_contract_hash_drift"})
        if readback.get("observed_output_cas_manifest_profiles") != expected:
            issues.append({"code": "layer3_gy_selected_output_profile_get_projection_drift"})
    elif expected or proof_version == "policyos.policy_design_case.layer3_gy_loop.v2":
        issues.append({"code": "layer3_gy_selected_output_profile_get_receipt_missing"})
    if artifacts_index is not None:
        if artifacts_index.get("output_cas_manifest_profiles") != expected:
            issues.append({"code": "layer3_gy_selected_output_profile_artifacts_index_drift"})
    elif proof_version == "policyos.policy_design_case.layer3_gy_loop.v2":
        issues.append({"code": "layer3_gy_selected_output_profile_artifacts_index_missing"})
    return issues


def _runtime_proof_shape_matches_history(
    model: BaseModel,
    raw_payload: Mapping[str, Any],
    *,
    by_alias: bool = False,
) -> bool:
    """Preserve exact v1 bytes while accepting the additive v2 proof field."""

    dumped = model.model_dump(mode="json", by_alias=by_alias)
    schema_version = raw_payload.get("schema_version")
    if (
        schema_version
        in {
            "policyos.policy_design_case.layer3_gy_loop.v1",
            "policyos.runtime.outcome_replay_proof.v1",
        }
        and "output_cas_manifest_profiles" not in raw_payload
    ):
        dumped.pop("output_cas_manifest_profiles", None)
    return dumped == dict(raw_payload)


def _validate_outcome_terminal_and_replay(
    outcome: dict[str, Any],
    replay_artifact: dict[str, Any],
    issues: list[dict[str, str]],
) -> None:
    """Recompute the GY-L outcome claims from the production run payloads."""

    from pydantic import ValidationError

    from polisyos.core.canon import CanonSpec, to_canonical_bytes
    from polisyos.runtime.quality.authority import (
        OutcomeReplayProof,
        ProductionLoopRunProof,
    )
    from tools.quality.validation.gy_evidence_canon import canonical_evidence_hash

    if outcome.get("trigger_kind") != "http_control_route":
        issues.append({"code": "layer3_gy_outcome_direct_helper_rejected"})
    if outcome.get("proof_source") != "production_http_route_recomputed":
        issues.append({"code": "layer3_gy_outcome_hand_authored_proof_rejected"})
    proof_payload = outcome.get("production_loop_run_proof")
    contract = outcome.get("search_exit_contract")
    replay_payload = replay_artifact.get("replay_proof")
    if not isinstance(proof_payload, dict):
        issues.append({"code": "layer3_gy_outcome_production_proof_missing"})
        return
    if not isinstance(contract, dict):
        issues.append({"code": "layer3_gy_outcome_search_exit_contract_missing"})
        return
    if not isinstance(replay_payload, dict):
        issues.append({"code": "layer3_gy_outcome_replay_proof_missing"})
        return
    try:
        proof = ProductionLoopRunProof.model_validate(proof_payload)
        replay = OutcomeReplayProof.model_validate(replay_payload)
    except ValidationError:
        issues.append({"code": "layer3_gy_outcome_typed_proof_invalid"})
        return

    receipts = outcome.get("http_receipts")
    launch = receipts.get("launch") if isinstance(receipts, dict) else None
    readback = receipts.get("readback") if isinstance(receipts, dict) else None
    if not isinstance(launch, dict) or (
        launch.get("method") != "POST"
        or launch.get("surface") != "/api/v1/control/runs"
        or launch.get("status_code") != 200
        or launch.get("job_id") != proof.job_id
        or launch.get("run_id") != proof.run_id
    ):
        issues.append({"code": "layer3_gy_outcome_http_launch_receipt_invalid"})
    if not isinstance(readback, dict) or (
        readback.get("method") != "GET"
        or readback.get("status_code") != 200
        or readback.get("observed_state") != "completed"
        or readback.get("surface") != f"/api/v1/control/jobs/{proof.job_id}"
    ):
        issues.append({"code": "layer3_gy_outcome_http_readback_receipt_invalid"})

    terminal = contract.get("terminal_state")
    terminal_kind = terminal.get("kind") if isinstance(terminal, dict) else None
    accepted_terminals = {
        "grounded_partial_admissible",
        "grounded_abstention",
        "search_ceiling_repair_required",
        "acquisition_required",
        "a_spec_gap",
        "tool_failure",
        "composition_invalid",
        "recursive_blocked",
        "budget_exhausted",
        "human_decision_required",
    }
    if terminal_kind not in accepted_terminals:
        issues.append({"code": "layer3_gy_outcome_terminal_invalid"})
    if terminal_kind != outcome.get("terminal_outcome"):
        issues.append({"code": "layer3_gy_outcome_terminal_projection_drift"})
    if terminal_kind in {"grounded_partial_admissible", "grounded_admissible"}:
        issues.append({"code": "layer3_gy_positive_original_construct_admission_owner_missing"})
    elif (
        outcome.get("useful_design_credit") is not False
        and outcome.get("useful_design_credit") is not None
    ):
        issues.append({"code": "layer3_gy_outcome_non_value_credit_rejected"})
    gx_case_outcome = outcome.get("production_case_outcome")
    if not isinstance(gx_case_outcome, dict) or (
        gx_case_outcome.get("case_id") != outcome.get("case_id")
        or gx_case_outcome.get("outcome_kind") != terminal_kind
        or gx_case_outcome.get("useful_design_credit") is not outcome.get("useful_design_credit")
        or not _looks_like_sha256_ref(str(gx_case_outcome.get("final_run_hash") or ""))
        or gx_case_outcome.get("input_artifact_ref") not in replay.input_hashes
    ):
        issues.append({"code": "layer3_gy_outcome_gx_terminal_drift"})
    if not contract.get("incompleteness_record") or not outcome.get("incompleteness"):
        issues.append({"code": "layer3_gy_outcome_incompleteness_missing"})
    boundary = contract.get("authority_boundary")
    expected_evidence_kind = boundary.get("evidence_kind") if isinstance(boundary, dict) else None
    expected_decision_grade = (
        boundary.get("decision_grade") if isinstance(boundary, dict) else "unsupported"
    ) or "unsupported"
    if contract.get("evidence_kind") != expected_evidence_kind:
        issues.append({"code": "layer3_gy_outcome_evidence_kind_drift"})
    if contract.get("decision_grade") != expected_decision_grade:
        issues.append({"code": "layer3_gy_outcome_decision_grade_drift"})
    if contract.get("evidence_ladder_rung") != (expected_evidence_kind or "none"):
        issues.append({"code": "layer3_gy_outcome_ladder_rung_drift"})

    recomputed_output_hash = canonical_evidence_hash(contract)
    if (
        replay.output_hash != recomputed_output_hash
        or outcome.get("output_hash") != recomputed_output_hash
    ):
        issues.append({"code": "layer3_gy_outcome_replay_output_drift"})
    if replay.replay_levels != ["A", "B", "C"] or any(
        level.status != "verified" for level in replay.level_proofs
    ):
        issues.append({"code": "layer3_gy_outcome_replay_levels_invalid"})
    if not replay.input_hashes or replay.input_hashes != outcome.get("input_hashes"):
        issues.append({"code": "layer3_gy_outcome_input_hash_drift"})
    if not replay.producer_roots or replay.producer_roots != outcome.get("producer_roots"):
        issues.append({"code": "layer3_gy_outcome_producer_roots_missing"})

    selected_readback = readback if isinstance(readback, dict) else None
    issues.extend(
        _selected_output_profile_chain_issues(
            contract,
            proof_payload,
            replay_payload,
            selected_readback,
            outcome.get("artifacts_index")
            if isinstance(outcome.get("artifacts_index"), dict)
            else None,
        )
    )

    cas_checks = outcome.get("cas_resolution_checks")
    resolved_refs = {
        str(item.get("artifact_ref"))
        for item in cas_checks or []
        if isinstance(item, dict) and item.get("resolved") is True
    }
    if any(
        item.get("payload_sha256") != item.get("artifact_ref")
        for item in cas_checks or []
        if isinstance(item, dict) and item.get("resolved") is True
    ):
        issues.append({"code": "layer3_gy_outcome_cas_content_hash_drift"})
    if not set(proof.output_cas_refs) <= resolved_refs:
        issues.append({"code": "layer3_gy_outcome_cas_resolution_missing"})
    proof_ref = str(outcome.get("production_loop_run_proof_ref") or "")
    recomputed_proof_ref = (
        "sha256:"
        + hashlib.sha256(
            to_canonical_bytes(proof_payload, CanonSpec(forbid_floats=False))
        ).hexdigest()
    )
    if proof_ref not in resolved_refs or proof_ref != recomputed_proof_ref:
        issues.append({"code": "layer3_gy_outcome_production_proof_content_drift"})
    artifacts_index = outcome.get("artifacts_index")
    if not isinstance(artifacts_index, dict) or any(
        key not in artifacts_index for key in proof.artifacts_index_refs
    ):
        issues.append({"code": "layer3_gy_outcome_artifacts_index_resolution_missing"})
    if not _authority_trace_chain_matches(contract, proof_payload, artifacts_index):
        issues.append({"code": "layer3_gy_outcome_authority_trace_drift"})
    if proof.output_replay_proof_ref != outcome.get("outcome_replay_proof_ref"):
        issues.append({"code": "layer3_gy_outcome_replay_ref_drift"})
    if proof.control_store_state_transitions != ["pending", "running", "completed"]:
        issues.append({"code": "layer3_gy_outcome_store_transitions_invalid"})
    if not _has_finalized_control_store_observation(proof.model_dump(mode="json", by_alias=True)):
        issues.append({"code": "layer3_gy_outcome_control_store_observation_invalid"})


def _validate_production_loop_proof(
    index: int,
    proof: dict[str, Any],
    issues: list[dict[str, str]],
) -> None:
    required_fields = (
        "run_id",
        "job_id",
        "endpoint",
        "http_request_id",
        "job_kind",
        "worker_lease_id",
        "worker_id",
        "_execute_workflow_invocation_id",
        "workspace_loop_invocation_id",
        "control_store_state_transitions",
        "input_artifacts",
        "output_search_exit_contract_ref",
        "output_replay_proof_ref",
        "output_cas_refs",
        "artifacts_index_refs",
        "surface_reads_checked",
        "legacy_path_disposition",
    )
    for field in required_fields:
        if not proof.get(field):
            issues.append(
                {
                    "code": "layer3_gy_proof_field_missing",
                    "index": str(index),
                    "field": field,
                }
            )
    if proof.get("schema_version") == "policyos.policy_design_case.layer3_gy_loop.v2":
        profiles = proof.get("output_cas_manifest_profiles")
        if not isinstance(profiles, list):
            issues.append(
                {"code": "layer3_gy_proof_selected_profile_projection_missing", "index": str(index)}
            )
        else:
            profile_refs: list[str] = []
            profile_identities: list[tuple[str, str]] = []
            for selected in profiles:
                if not isinstance(selected, dict):
                    issues.append(
                        {
                            "code": "layer3_gy_proof_selected_profile_projection_invalid",
                            "index": str(index),
                        }
                    )
                    continue
                payload_ref = str(selected.get("payload_artifact_id") or "")
                envelope_id = str(selected.get("envelope_artifact_id") or "")
                envelope_type = str(selected.get("envelope_artifact_type") or "")
                profile = str(selected.get("manifest_profile_sha256") or "")
                profile_refs.append(payload_ref)
                profile_identities.append((envelope_id, envelope_type))
                if (
                    not _looks_like_sha256_ref(payload_ref)
                    or not _looks_like_sha256_ref(profile)
                    or not envelope_id
                    or not envelope_type
                    or not selected.get("payload_schema_ref")
                    or payload_ref not in set(proof.get("output_cas_refs") or [])
                ):
                    issues.append(
                        {
                            "code": "layer3_gy_proof_selected_profile_projection_invalid",
                            "index": str(index),
                        }
                    )
            if len(profile_identities) != len(set(profile_identities)) or len(profile_refs) != len(
                set(profile_refs)
            ):
                issues.append(
                    {
                        "code": "layer3_gy_proof_selected_profile_projection_duplicate",
                        "index": str(index),
                    }
                )
    elif proof.get("output_cas_manifest_profiles"):
        issues.append(
            {"code": "layer3_gy_legacy_proof_selected_profile_claim", "index": str(index)}
        )
    if proof.get("endpoint") != "/api/v1/control/runs":
        issues.append({"code": "layer3_gy_proof_endpoint_not_runs", "index": str(index)})
    if proof.get("job_kind") != "workflow_run":
        issues.append({"code": "layer3_gy_proof_job_kind_not_workflow", "index": str(index)})
    if proof.get("legacy_path_disposition") != "routed_to_workspace_loop":
        issues.append(
            {"code": "layer3_gy_proof_not_workspace_loop_authority_path", "index": str(index)}
        )
    if proof.get("control_store_state_transitions") != ["pending", "running", "completed"]:
        issues.append({"code": "layer3_gy_proof_state_sequence_invalid", "index": str(index)})
    raw_read_checks = proof.get("surface_reads_checked")
    read_checks = (
        set(raw_read_checks)
        if isinstance(raw_read_checks, list)
        and all(isinstance(item, str) for item in raw_read_checks)
        else set()
    )
    if not _has_finalized_control_store_observation(proof):
        issues.append(
            {"code": "layer3_gy_proof_control_store_observation_invalid", "index": str(index)}
        )
    if "runs_readback" in read_checks:
        issues.append(
            {"code": "layer3_gy_proof_http_readback_claim_not_established", "index": str(index)}
        )
    readbacks = proof.get("surface_readbacks")
    if not isinstance(readbacks, list) or not readbacks:
        issues.append(
            {"code": "layer3_gy_proof_control_store_observation_missing", "index": str(index)}
        )
        readbacks = []
    markers = proof.get("artifacts_index_refs")
    has_trace = isinstance(markers, list) and "authority_derivation_trace_refs" in markers
    for readback_index, readback in enumerate(readbacks):
        if not isinstance(readback, dict):
            issues.append(
                {
                    "code": "layer3_gy_proof_readback_not_object",
                    "index": str(index),
                    "readback_index": str(readback_index),
                }
            )
            continue
        observed = readback.get("observed_authority_result")
        expected_readback_values = {
            "surface": "control_plane_store",
            "read_method": "ControlPlaneStore.current_execution_completed_job_record",
            "requested_endpoint": "/api/v1/control/runs",
            "job_id": proof.get("job_id"),
            "run_id": proof.get("run_id"),
            "observed_job_state": "completed",
            "observed_search_exit_contract_ref": proof.get("output_search_exit_contract_ref"),
            "matched_search_exit_contract_ref": True,
        }
        for field, expected in expected_readback_values.items():
            if readback.get(field) != expected:
                issues.append(
                    {
                        "code": f"layer3_gy_proof_readback_{field}_invalid",
                        "index": str(index),
                        "readback_index": str(readback_index),
                    }
                )
        if observed == "verifier_stamped" and not has_trace:
            issues.append(
                {"code": "layer3_gy_proof_authority_trace_ref_missing", "index": str(index)}
            )
        if observed == "acquisition_required" and has_trace:
            issues.append(
                {
                    "code": "layer3_gy_proof_acquisition_must_not_claim_authority_trace",
                    "index": str(index),
                }
            )
    if not str(proof.get("worker_lease_id") or "").startswith("control-worker"):
        issues.append({"code": "layer3_gy_proof_worker_lease_missing", "index": str(index)})
    if proof.get("worker_lease_id") != proof.get("worker_id"):
        issues.append({"code": "layer3_gy_proof_worker_lease_mismatch", "index": str(index)})
    refs = [
        str(proof.get("output_search_exit_contract_ref") or ""),
        str(proof.get("output_replay_proof_ref") or ""),
        *[str(ref) for ref in proof.get("output_cas_refs") or []],
    ]
    for ref in refs:
        if not _looks_like_sha256_ref(ref):
            issues.append(
                {
                    "code": "layer3_gy_proof_ref_not_content_addressed",
                    "index": str(index),
                    "ref": ref,
                }
            )
        elif len(set(ref.removeprefix("sha256:"))) == 1:
            issues.append(
                {
                    "code": "layer3_gy_proof_placeholder_ref",
                    "index": str(index),
                    "ref": ref,
                }
            )


def _looks_like_sha256_ref(value: str) -> bool:
    prefix = "sha256:"
    return (
        value.startswith(prefix)
        and len(value) == len(prefix) + 64
        and all(char in "0123456789abcdef" for char in value[len(prefix) :])
    )
