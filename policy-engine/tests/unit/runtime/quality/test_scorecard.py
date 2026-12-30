from __future__ import annotations

import copy
import hashlib
import inspect
import json
from pathlib import Path
from typing import Any

import pytest

from polisyos.runtime.quality import scorecard as scorecard_module
from polisyos.runtime.quality.approval import build_production_approval_packet
from polisyos.runtime.quality.assurance_case import (
    build_policy_design_case_profile,
    build_policy_design_jurisdiction_spine,
)
from polisyos.runtime.quality.attestation import build_required_production_attestations
from polisyos.runtime.quality.authority import AuthorityRole, EvidenceClass
from polisyos.runtime.quality.calibration_ledger import (
    CalibrationBehaviorPolicy,
    CalibrationHistoryPolicy,
    build_calibration_ledger,
)
from polisyos.runtime.quality.diagnostic_slos import (
    build_diagnostic_slo_report,
    pass_observations_for_all_diagnostic_slos,
)
from polisyos.runtime.quality.human_review import build_human_review_calibration_report
from polisyos.runtime.quality.phase_barriers import PhaseBarrierId, PhaseBarrierRecord
from polisyos.runtime.quality.public_export import build_public_export_bundle
from polisyos.runtime.quality.refs import RuntimeQualityAuthorityRefs
from polisyos.runtime.quality.report_registry import (
    QUALITY_REPORT_FILES,
    quality_report_ref_intake_registry,
)
from polisyos.runtime.quality.scorecard import (
    POLICY_DESIGN_CASE_RUNTIME_REF_KEYS,
    QUALITY_REPORT_RUNTIME_REFS,
    _phase_barrier_gates,
    build_quality_scorecard,
    normalize_quality_evidence,
)
from polisyos.runtime.quality.semantic_binding import close_semantic_binding_ledger
from polisyos.runtime.quality.tenant_cas_approval_governance import (
    PASS1B_PDD_REQUIRED_SURFACES,
    PASS1B_REQUIRED_CASE_BINDING_FIELDS,
    build_pass1b_tenant_cas_approval_governance_record,
)
from tests._helpers.hds_quality import (
    attestation_material_refs,
    attestation_product_refs,
    authority_envelope_for,
    complete_job_payload,
    complete_policy_design_concept_spine,
    complete_quality_evidence,
    complete_scholar_academic_evidence,
    complete_semantic_binding_ledger,
    policy_design_capability_ledger,
    policy_design_intent_envelope,
    policy_design_phase27_records,
    policy_design_phase28_2_records,
    policy_design_phase28_3_records,
    policy_design_phase29_2_records,
    policy_design_phase29_3_records,
    policy_design_phase30_records,
    policy_design_record_family_rows,
    policy_design_runtime_record_family_records,
    semantic_ledger_missing_claim_axes,
)


def _sha(char: str) -> str:
    return "sha256:" + char * 64


def _calibration_scope() -> dict[str, str]:
    return {
        "domain": "msme_credit",
        "method_family": "causal_effect",
        "jurisdiction": "UA",
        "data_class": "admin_panel",
        "evidence_mode": "claim_bound_runtime",
        "authority_level": "publication",
        "provider": "provider.alpha",
        "claim_family": "recommendation",
    }


def _calibration_entry(index: int, *, false_pass: bool) -> dict[str, object]:
    return {
        "ledger_entry_id": f"cal-score-{index}",
        "source_case_id": f"case-score-{index}",
        "run_id": f"run-score-{index}",
        "claim_id": f"claim-score-{index}",
        "event_kind": "claim_refuted" if false_pass else "claim_confirmed",
        **_calibration_scope(),
        "group_keys": ["population:msme", "geography:kyiv-oblast"],
        "predicted_object": {"claim_status": "publishable", "probability": 0.86},
        "realized_object": {
            "claim_status": "refuted" if false_pass else "confirmed",
            "resolved_at": "2026-05-20T00:00:00+00:00",
        },
        "calibration_metrics": {
            "nominal_coverage": 0.9,
            "empirical_coverage": 0.76 if false_pass else 0.91,
            "false_pass": false_pass,
        },
        "decision_metrics": {
            "passed_gate": True,
            "material_failure": false_pass,
            "false_pass": false_pass,
            "error_opportunity": True,
        },
        "evidence_portfolio_signature": "legal_anchor+admin_data+foundry_causal",
        "exchangeability_signature": "scope:msme-credit/UA/admin-panel/causal/v1",
        "status": "active",
        "provenance_refs": [f"event://lifecycle/case-score-{index}"],
    }


def _blocking_codes(scorecard: dict[str, object]) -> set[str]:
    failures = scorecard.get("blocking_quality_failures")
    assert isinstance(failures, list)
    return {
        str(failure.get("code") or failure.get("gate"))
        for failure in failures
        if isinstance(failure, dict)
    }


def _failure_by_code(scorecard: dict[str, object], code: str) -> dict[str, object]:
    failures = scorecard.get("blocking_quality_failures")
    assert isinstance(failures, list)
    for failure in failures:
        if isinstance(failure, dict) and failure.get("code") == code:
            return failure
    raise AssertionError(f"missing blocking failure {code}: {failures!r}")


def _runtime_worker_attestation() -> dict[str, object]:
    return {
        "schema_version": "polisyos.runtime.attestation.v1",
        "attestation_id": "att-runtime-worker-scorecard",
        "trust_boundary_id": "runtime_worker",
        "generated_at": "2026-05-15T08:30:00+00:00",
        "expected_materials": [
            {
                "key": "run_request",
                "ref": "cas://sha256/" + "1" * 64,
                "sha256": "1" * 64,
            }
        ],
        "observed_materials": [
            {
                "key": "run_request",
                "ref": "cas://sha256/" + "1" * 64,
                "sha256": "1" * 64,
            }
        ],
        "expected_products": [
            {
                "key": "runtime_quality_refs",
                "ref": "cas://sha256/" + "2" * 64,
                "sha256": "2" * 64,
            }
        ],
        "observed_products": [
            {
                "key": "runtime_quality_refs",
                "ref": "cas://sha256/" + "2" * 64,
                "sha256": "2" * 64,
            }
        ],
        "functionary": {
            "functionary_id": "runtime-worker@prod-cell-a",
            "role": "runtime_worker",
            "service_account": "runtime-worker",
        },
        "producer_identity": {
            "component": "polisyos.runtime.worker",
            "version": "2026.05.15+hds-phase19",
            "owner": "team-runtime",
        },
        "environment_identity": {
            "environment_id": "prod-cell-a",
            "execution_profile": "production",
            "tenant_id": "tenant-1",
            "cell_id": "cell-a",
            "runner_id": "worker-1",
        },
        "isolation_status": "isolated",
        "service_generated": True,
        "consumer_verification": "verified",
        "tamper_check_status": "pass",
        "signature_ref": "signature://runtime-worker-scorecard",
        "evidence_ref": "cas://sha256/" + "3" * 64,
    }


def _trust_boundary_attestations() -> list[dict[str, object]]:
    return [
        record.model_dump(mode="json", exclude_none=True)
        for record in build_required_production_attestations(
            material_refs=attestation_material_refs(),
            product_refs=attestation_product_refs(),
        )
    ]


def _complete_job_payload() -> dict[str, object]:
    return {
        "job_id": "job-quality",
        "run_id": "R_quality",
        "state": "completed",
        "progress": {
            "details": {
                "data_snapshot_ref": _sha("1"),
                "input_bindings_ref": _sha("2"),
                "registry_bundle_ref": _sha("3"),
                "quality_report_ref": _sha("4"),
                "production_data_quality_report_ref": _sha("5"),
                "normative_applicability_report_ref": _sha("6"),
                "fabric_retrieval_trace_ref": _sha("7"),
                "foundry_method_report_ref": _sha("8"),
                "policy_grounding_matrix_ref": _sha("9"),
                "conflict_check_ref": _sha("a"),
                "causal_statistical_validity_report_ref": _sha("c"),
                "replay_manifest_ref": _sha("d"),
                "drift_explanation_ref": _sha("e"),
                "resilience_report_ref": _sha("f"),
                "human_review_calibration_report_ref": _sha("0"),
                "decision_artifact_quality_report_ref": _sha("2"),
                "privacy_compliance_report_ref": _sha("3"),
                "continuous_governance_stale_report_ref": _sha("4"),
                "continuous_governance_reissue_report_ref": _sha("5"),
                "continuous_governance_supersede_report_ref": _sha("6"),
                "continuous_governance_withdraw_report_ref": _sha("7"),
                "runtime_quality_refs": _complete_runtime_refs(),
                "llm_model_variants": [
                    {
                        "model_variant_id": "qwen_1",
                        "model": "Qwen/Qwen3-235B-A22B-Instruct-2507-FP8",
                        "provider": "gateway",
                        "status": "completed",
                        "schema_healing_count": 0,
                        "prompt_tokens": 120,
                        "completion_tokens": 32,
                        "total_tokens": 152,
                        "cost_usd": 0.0001,
                    }
                ],
                "run_performance_summary": {"status": "pass"},
                "diagnostic_event_log_ref": _sha("e"),
                "diagnostic_events": [
                    {
                        "event_name": f"{report_key}.persisted",
                        "severity": "serious",
                        "sampling": {"decision": "always_record", "rate": 1.0},
                        "artifact_ref": _complete_runtime_refs()[ref_key],
                        "runtime_cas_ref": _complete_runtime_refs()[ref_key],
                    }
                    for report_key, ref_key in QUALITY_REPORT_RUNTIME_REFS.items()
                    if ref_key in _complete_runtime_refs()
                ]
                + [
                    {
                        "event_name": f"{ref_key}.persisted",
                        "severity": "serious",
                        "sampling": {"decision": "always_record", "rate": 1.0},
                        "artifact_ref": _complete_runtime_refs()[ref_key],
                        "runtime_cas_ref": _complete_runtime_refs()[ref_key],
                    }
                    for ref_key in POLICY_DESIGN_CASE_RUNTIME_REF_KEYS
                    if ref_key in _complete_runtime_refs()
                ],
                "trust_boundary_attestations": _trust_boundary_attestations(),
            }
        },
    }


def _complete_runtime_refs() -> dict[str, str]:
    refs = {
        "production_data_quality_report_ref": _sha("5"),
        "normative_applicability_report_ref": _sha("6"),
        "fabric_retrieval_trace_ref": _sha("7"),
        "foundry_method_report_ref": _sha("8"),
        "policy_grounding_matrix_ref": _sha("9"),
        "conflict_check_ref": _sha("a"),
        "causal_statistical_validity_report_ref": _sha("c"),
        "replay_manifest_ref": _sha("d"),
        "drift_explanation_ref": _sha("e"),
        "resilience_report_ref": _sha("f"),
        "human_review_calibration_report_ref": _sha("0"),
        "decision_artifact_quality_report_ref": _sha("2"),
        "privacy_compliance_report_ref": _sha("3"),
        "security_assurance_report_ref": _sha("9"),
        "continuous_governance_stale_report_ref": _sha("4"),
        "continuous_governance_reissue_report_ref": _sha("5"),
        "continuous_governance_supersede_report_ref": _sha("6"),
        "continuous_governance_withdraw_report_ref": _sha("7"),
    }
    refs.update(
        {
            "policy_intent_envelope_ref": _sha("0"),
            "policy_design_capability_ledger_ref": _sha("5"),
            "policy_design_case_ref": _sha("c"),
        }
    )
    return refs


def _phase_barrier_records() -> list[dict[str, object]]:
    return [
        PhaseBarrierRecord.pass_record(
            barrier_id=barrier_id,
            run_id="R_quality",
            tenant_id="tenant-1",
            profile="production",
            evidence_refs=[_sha("a"), _sha("b")],
            runtime_event_ref=_sha("e"),
            cas_ref=_sha("f"),
        ).model_dump(mode="json")
        for barrier_id in PhaseBarrierId.scorecard_required()
    ]


def _complete_pass1b_hardening_record() -> dict[str, object]:
    case_bindings = {
        surface: _pass1b_surface_binding(surface, required_fields)
        for surface, required_fields in PASS1B_REQUIRED_CASE_BINDING_FIELDS.items()
    }
    pdd_bindings = [
        {
            "pdd_id": pdd_id,
            "surface": surface,
            "surfaces": list(surfaces),
            "record_ref": f"policy_design_case.pass1b.{pdd_id.lower()}.{surface}",
            "evidence_ref": _sha("f"),
            "runtime_event_ref": f"event://policy-design-case/pass1b/{pdd_id}/{surface}",
            "owner": "team-quality-closeout",
            "status": "implemented",
        }
        for pdd_id, surfaces in PASS1B_PDD_REQUIRED_SURFACES.items()
        for surface in surfaces
    ]
    return build_pass1b_tenant_cas_approval_governance_record(
        record_id="pass1b-hardening-R_quality",
        case_id="pdc-R_quality",
        run_id="R_quality",
        job_id="job-quality",
        tenant_id="tenant-1",
        cell_id="cell-a",
        case_bindings=case_bindings,
        pdd_bindings=pdd_bindings,
        evidence_ref=_sha("1"),
        runtime_event_ref="event://policy-design-case/pass1b-hardening/1",
    )


def _pass1b_surface_binding(
    surface: str,
    required_fields: tuple[str, ...],
) -> dict[str, object]:
    binding: dict[str, object] = {"status": "pass"}
    for field in required_fields:
        if field == "runtime_event_ref":
            binding[field] = f"event://policy-design-case/pass1b/{surface}"
        elif field in {
            "read_scope_enforced",
            "non_overridable_blockers_enforced",
            "effective_oversight",
        }:
            binding[field] = True
        elif field in {
            "runtime_enforcement_log_refs",
            "reviewer_identity_refs",
            "before_after_hash_refs",
            "key_lifecycle_refs",
        }:
            binding[field] = [_sha("a")]
        elif field == "tenant_id":
            binding[field] = "tenant-1"
        elif field == "cell_id":
            binding[field] = "cell-a"
        elif field == "signature_ref":
            binding[field] = "signature://reviewer-alpha"
        elif field == "signature_class":
            binding[field] = "internal_reviewer_attestation"
        elif field == "rubber_stamp_risk":
            binding[field] = "low"
        elif field == "trust_status":
            binding[field] = "valid"
        elif field == "public_packet_signature_ref":
            binding[field] = "signature://public-packet"
        elif field == "projection_policy":
            binding[field] = "immutable_packet_projection"
        elif field == "retention_class":
            binding[field] = "governed"
        else:
            binding[field] = _sha("b")
    return binding


def _complete_data_forge_snapshot_binding_report() -> dict[str, object]:
    def binding(role: str, surface: str, char: str) -> dict[str, object]:
        snapshot_ref = _sha(char)
        return {
            "role": role,
            "snapshot_id": f"{role}-snapshot-R_quality",
            "snapshot_ref": snapshot_ref,
            "release_id": f"release-{role}-R_quality",
            "release_manifest_ref": "cas://sha256/" + char * 64,
            "manifest_ref": "cas://sha256/" + char * 64,
            "manifest_artifact_id": snapshot_ref,
            "artifact_ids": [snapshot_ref, _sha("f")],
            "merkle_root": char * 64,
            "data_hash": snapshot_ref,
            "read_api_surface": surface,
            "read_api_module": f"polisyos.data_forge.read_api.{surface}",
            "read_api_identity": f"{surface}@{role}-snapshot-R_quality",
            "runtime_event_ref": f"event://data-forge/{role}/R_quality",
            "published_at": "2026-05-15T00:00:00+00:00",
            "freshness_ttl_seconds": 60 * 60 * 24 * 3650,
            "corpus_id": f"corpus-{role}",
            "provenance_manifest_ref": "cas://sha256/" + "e" * 64,
            "creation_time": "2026-05-15T00:00:00+00:00",
            "lineage_refs": [
                "cas://sha256/" + char * 64,
                f"event://data-forge/{role}/ingest",
            ],
            "builder_revision": "git:policyos-w9c-fixture",
            "transform_lineage": [
                {
                    "step_id": f"{role}.normalize",
                    "operation": "normalize",
                    "input_refs": ["cas://sha256/" + char * 64],
                    "output_refs": [snapshot_ref],
                    "code_ref": "git:policyos-w9c-fixture",
                    "config_ref": "cas://sha256/" + "e" * 64,
                }
            ],
            "quality_gates": [
                {
                    "name": f"{role}_publish_quality",
                    "status": "pass",
                    "artifact_id": _sha(char),
                }
            ],
            "prov": {
                "entity": f"data-forge:{role}:snapshot",
                "activity": f"data-forge:{role}:publish",
                "agent": "team-data-forge",
            },
            "openlineage": {
                "namespace": "polisyos.data_forge",
                "job": {"name": f"{role}.publish"},
                "run": {"runId": f"run-{role}-R_quality"},
                "outputs": [
                    {
                        "name": f"{role}-snapshot-R_quality",
                        "facets": {
                            "dataHash": {"sha256": char * 64},
                            "merkleRoot": {"sha256": char * 64},
                        },
                    }
                ],
            },
            "claim_requirement_bindings": [
                {
                    "claim_id": f"claim-{role}",
                    "requirement_id": f"req-{role}-data",
                    "requirement_kind": "data_source",
                    "authority_level": "closeout",
                    "time_role": "publication_time",
                    "supported_by": [snapshot_ref],
                    "lifecycle_dependency_refs": [f"event://data-forge/{role}/R_quality"],
                }
            ],
        }

    return {
        "schema_version": "policyos.runtime.data_forge_snapshot_binding.v1",
        "run_id": "R_quality",
        "job_id": "job-quality",
        "bindings": [
            binding("legal", "legal", "1"),
            binding("catalog", "catalog", "2"),
            binding("academic", "academic", "3"),
            binding("domain", "ukraine", "4"),
        ],
    }


def _complete_job_payload_missing_runtime_refs(*ref_keys: str) -> dict[str, object]:
    payload = copy.deepcopy(_complete_job_payload())
    details = payload["progress"]["details"]  # type: ignore[index]
    assert isinstance(details, dict)
    runtime_refs = details.get("runtime_quality_refs")
    for ref_key in ref_keys:
        details.pop(ref_key, None)
        if isinstance(runtime_refs, dict):
            runtime_refs.pop(ref_key, None)
    return payload


def _scorecard_inputs_with_persisted_report(
    tmp_path: Path,
    *,
    report_key: str,
    run_suffix: str,
    report_payload: dict[str, Any],
    authority_role: AuthorityRole = "runtime_blocker",
    evidence_class: EvidenceClass = "authority_bearing",
) -> tuple[Any, Any, dict[str, object], dict[str, object]]:
    """Use the registered writer and selected CAS ref for one scored report."""
    from tests.unit.runtime.quality.test_runtime_quality_report_owner_contract import (
        _persist_report,
    )

    persisted_source = copy.deepcopy(report_payload)
    persisted_source.pop("authority_envelope", None)
    store, result, report, _envelope = _persist_report(
        tmp_path,
        report_key=report_key,
        run_suffix=run_suffix,
        payload=persisted_source,
        derive_closure=True,
        authority_role=authority_role,
        evidence_class=evidence_class,
    )
    quality_evidence = normalize_quality_evidence(
        _complete_quality_evidence(),
        canary_kind="production",
    )
    quality_evidence[report_key] = report
    job_payload = _complete_job_payload()
    progress = job_payload["progress"]
    assert isinstance(progress, dict)
    details = progress["details"]
    assert isinstance(details, dict)
    ref_key = f"{report_key}_ref"
    selected_ref = result.cas_ref
    selected_id = str(selected_ref.artifact_id)
    details[ref_key] = selected_id
    runtime_refs = details["runtime_quality_refs"]
    assert isinstance(runtime_refs, dict)
    runtime_refs[ref_key] = selected_id
    artifact_refs = details.setdefault("runtime_quality_artifact_refs", {})
    assert isinstance(artifact_refs, dict)
    artifact_refs[ref_key] = selected_ref.model_dump(mode="json")
    diagnostic_events = details["diagnostic_events"]
    assert isinstance(diagnostic_events, list)
    for event in diagnostic_events:
        if isinstance(event, dict) and event.get("event_name") == f"{report_key}.persisted":
            event["artifact_ref"] = selected_id
            event["runtime_cas_ref"] = selected_id
    job_payload["job_id"] = result.identity_context.job_id
    job_payload["run_id"] = result.identity_context.run_id
    return store, result, quality_evidence, job_payload


def _complete_quality_evidence() -> dict[str, object]:
    source_truth_payload = {
        "status": "pass",
        "provenance": {"producer": "scientist.claim_compiler"},
        "owner": "team-policy-semantics",
        "schema": {"name": "policyos.claims", "version": "1"},
        "lineage": {"output_ref": _sha("c")},
        "tenant": {"tenant_id": "tenant-1", "cell_id": "cell-a"},
        "time_context": {"as_of": "2026-05-15"},
        "jurisdiction": {"code": "UA"},
        "source_family": {"families": ["production_msme_panel"]},
        "method_expectation": {"families": ["causal_effect_estimation"]},
        "claim_sets": {"claim_ids": ["rec_1"], "claim_refs": [_sha("d")]},
    }
    evidence: dict[str, object] = {
        "golden_scenario_contract": {
            "expected_evidence_contract": {
                "admissible_data_source_families": ["production_msme_panel"],
                "foundry_method_expectations": ["causal_effect_estimation"],
            }
        },
        "production_data_quality": {
            "schema_version": "policyos.runtime.production_data_quality.v1",
            "status": "pass",
            "manifest_checksum": _sha("b"),
            "data_snapshot_ref": _sha("1"),
            "input_bindings_ref": _sha("2"),
            "registry_bundle_ref": _sha("3"),
            "source_bundle_versions": {"datasets": "production_msme_panel_v1"},
            "row_counts": {"datasets": 240},
            "entity_counts": {"datasets": 120},
            "diagnostics": {
                "schema_drift": {"status": "pass", "findings": []},
                "missingness": {"status": "pass", "findings": []},
                "outliers": {"status": "pass", "findings": []},
                "duplicate_entity_collisions": {"status": "pass", "findings": []},
                "unit_drift": {"status": "pass", "findings": []},
                "temporal_leakage": {"status": "pass", "findings": []},
                "cohort_leakage": {"status": "pass", "findings": []},
                "label_quality": {"status": "pass", "findings": []},
                "construct_validity": {"status": "pass", "findings": []},
                "coverage": {"status": "pass", "findings": []},
                "recency_ttl": {"status": "pass", "findings": []},
                "data_dictionary": {"status": "pass", "findings": []},
            },
            "issues": [],
        },
        "normative_evidence": {
            "schema_version": "policyos.lex.normative_applicability_report.v1",
            "target_context": {
                "jurisdiction": "UA",
                "policy_domain": "wartime_msme_support",
                "as_of": "2026-05-12",
            },
            "retrieval_status": "completed",
            "legal_corpus_snapshot": {
                "snapshot_id": "legal-snapshot-R_quality",
                "snapshot_ref": _sha("6"),
                "manifest_ref": "cas://sha256/" + "6" * 64,
            },
            "query_terms": ["wartime MSME credit eligibility"],
            "candidate_norms": [
                {
                    "norm_id": "norm.ua.credit_eligibility",
                    "jurisdiction": "UA",
                    "policy_domain": "wartime_msme_support",
                    "effective_from": "2024-01-01",
                    "source_authority": "Verkhovna Rada",
                    "authority_level": "statute",
                    "trust_tier": "search_candidate",
                    "legal_relation_refusal": {
                        "code": "legal_source_relation_verification_not_established",
                        "status": "verification_missing",
                    },
                }
            ],
            "recommendation_claims": [],
        },
        "fabric_retrieval_trace": {
            "schema_version": "policyos.fabric.source_selection_trace.v1",
            "query_intent": {
                "policy_domain": "wartime_msme_support",
                "query_outcome": "msme_survival_rate",
                "query_treatment": "wartime_credit_support",
            },
            "candidate_sources": [
                {
                    "source_id": "production-msme-panel",
                    "source_family": "production_msme_panel",
                    "source_kind": "production_data",
                    "source_rights": "government_open_data",
                    "dataset_ref": "dataset:production-msme-panel",
                    "dictionary_ref": "dictionary:production-msme-panel:v1",
                    "schema_ref": "schema:production-msme-panel:v1",
                    "field_refs": [
                        "field:production-msme-panel.firm_id",
                        "field:production-msme-panel.survival",
                        "field:production-msme-panel.credit_amount",
                    ],
                    "unit_refs": ["unit:percent", "unit:UAH"],
                    "geography_refs": ["UA"],
                    "time_coverage_refs": ["2024-2026"],
                    "quality_refs": ["quality:production-msme-panel:v1"],
                    "missingness_refs": ["missingness:production-msme-panel:v1"],
                    "freshness_refs": ["freshness:production-msme-panel:2026-05-15"],
                    "lineage_refs": ["lineage:production-msme-panel:v1"],
                    "transformation_refs": ["transform:survival-rate:v1"],
                    "data_forge_snapshot_refs": [_sha("4")],
                    "derived_features": [
                        {
                            "feature_ref": "feature:msme_survival_rate",
                            "source_ref": "production-msme-panel",
                            "source_facet_refs": ["field:production-msme-panel.survival"],
                            "claim_ids": ["rec_1"],
                            "claim_support_feature_refs": [
                                "claim-feature:rec_1:msme_survival_rate"
                            ],
                            "lineage_refs": ["lineage:production-msme-panel:v1"],
                            "transformation_refs": ["transform:survival-rate:v1"],
                        }
                    ],
                    "freshness": {"status": "pass"},
                    "coverage": {"status": "pass"},
                    "schema_compatibility": {"status": "pass"},
                    "relevance_rationale": "Matches requested outcome and treatment.",
                }
            ],
            "selected_source_ids": ["production-msme-panel"],
            "rejected_sources": [{"source_id": "fixture-source", "reason_code": "fixture"}],
        },
        "foundry_method_report": {
            "schema_version": "policyos.foundry.method_quality_report.v1",
            "selected_methods": [
                {
                    "method_id": "causal.difference_in_differences",
                    "method_family": "causal_effect_estimation",
                    "input_refs": {
                        "data_snapshot_ref": _sha("1"),
                        "input_bindings_ref": _sha("2"),
                    },
                    "assumptions": ["parallel_trends"],
                    "runtime_assumption_gates": [
                        {
                            "assumption": "parallel_trends",
                            "gate_ref": _sha("d"),
                            "status": "pass",
                        },
                    ],
                    "identification_requirements": {
                        "estimand": "ATT",
                        "requirements": ["parallel_trends", "overlap"],
                    },
                    "transportability_limits": {
                        "target_population": "wartime_msmes",
                        "limits": ["No extrapolation outside observed support."],
                    },
                    "specification_space": {
                        "primary": "two_way_fixed_effects",
                        "alternatives": ["event_study", "matched_did"],
                    },
                    "method_result_refs": {"method_result_ref": _sha("c")},
                    "validity_surfaces": {
                        "identification": {"status": "present", "ref": _sha("1")},
                        "transportability": {"status": "present", "ref": _sha("2")},
                        "partial_identification": {
                            "status": "present",
                            "ref": _sha("3"),
                        },
                        "recoverability": {"status": "present", "ref": _sha("4")},
                        "causal_ensemble": {"status": "present", "ref": _sha("5")},
                        "falsification": {"status": "present", "ref": _sha("6")},
                        "certificate_proof": {"status": "present", "ref": _sha("7")},
                    },
                    "uncertainty": {"status": "pass", "interval": [0.01, 0.07]},
                    "missingness": {"status": "pass", "missing_rate": 0.02},
                    "sensitivity": {"status": "pass", "robustness": "moderate"},
                    "input_diagnostics": {
                        "sample_size": 240,
                        "min_required_sample_size": 30,
                    },
                    "result_summary": {"effect_estimate": 0.04},
                }
            ],
        },
        "scholar_evidence": complete_scholar_academic_evidence(),
        "policy_grounding_matrix": {
            "schema_version": "policyos.scientist.policy_grounding_matrix.v1",
            "claims": [
                {
                    "claim_id": "rec_1",
                    "claim_type": "recommendation",
                    "major": True,
                    "text": "Target wartime credit support to eligible MSMEs.",
                    "data_refs": ["production-msme-panel"],
                    "method_refs": ["causal.difference_in_differences"],
                    "norm_refs": [],
                    "portfolio_refs": ["portfolio-rec-1"],
                    "independence_refs": ["independence-rec-1"],
                    "synthesis_refs": ["synthesis-rec-1"],
                    "argument_refs": ["arg-rec-1"],
                    "warrant_refs": ["warrant-rec-1"],
                    "rebuttal_refs": ["rebuttal-rec-1"],
                    "counter_evidence_refs": ["counter-evidence-rec-1"],
                    "limitation_refs": ["deficit-assessment-rec-1"],
                    "accepted_deficit_refs": ["deficit-assessment-rec-1"],
                }
            ],
        },
        "semantic_binding_ledger": complete_semantic_binding_ledger(),
        "conflict_check": {
            "schema_version": "policyos.lex.policy_conflict_check.v1",
            "claims": [],
            "corpus_constraints": [],
        },
        "causal_statistical_validity": {
            "schema_version": "policyos.foundry.causal_statistical_validity.v1",
            "status": "pass",
            "issues": [],
            "summary": {"case_count": 4},
        },
        "replay_manifest": {
            "schema_version": "policyos.replay_manifest.v1",
            "status": "pass",
            "deterministic_fingerprint": _sha("c"),
        },
        "drift_explanation": {
            "schema_version": "policyos.drift_explanation.v1",
            "status": "match",
            "production_readiness": "pass",
            "differences": [],
        },
        "resilience_matrix": {
            "schema_version": "policyos.runtime.resilience_matrix.v1",
            "status": "pass",
            "summary": {"status": "pass"},
            "operator_findings": [],
        },
        "human_review_calibration": {
            "schema_version": "policyos.human_review_calibration_report.v1",
            "status": "pass",
            "quality_signals": [],
            "summary": {"review_count": 0},
        },
        "decision_artifact_quality": {
            "schema_version": "policyos.scientist.decision_artifact_quality.v1",
            "status": "pass",
            "issues": [],
            "decision_artifact_quality_report_ref": _sha("2"),
        },
        "privacy_compliance_report": {
            "schema_version": "policyos.privacy_compliance_report.v1",
            "status": "pass",
            "issues": [],
            "summary": {
                "production_data_source_count": 1,
                "public_artifact_family_count": 1,
            },
        },
        "data_forge_snapshot_binding": _complete_data_forge_snapshot_binding_report(),
    }
    refs = _complete_runtime_refs()
    from polisyos.core.security import build_security_assurance_report

    evidence["security_assurance_report"] = build_security_assurance_report(
        payloads={
            "llm": {"fixture": "ordinary candidate answer"},
            "tool": {"fixture": "typed tool request"},
            "data": {"fixture": "controlled test input"},
            "artifact": {"fixture": "candidate artifact ref"},
            "runtime_api": {"fixture": "bounded test route"},
            "dashboard": {"fixture": "text-only test projection"},
        },
        report_ref=refs["security_assurance_report_ref"],
    )
    lifecycle_reports = {
        "continuous_governance_stale": (
            "stale",
            "stale",
            "continuous_governance_stale_report_ref",
        ),
        "continuous_governance_reissue": (
            "reissue",
            "reissued",
            "continuous_governance_reissue_report_ref",
        ),
        "continuous_governance_supersede": (
            "supersede",
            "superseded",
            "continuous_governance_supersede_report_ref",
        ),
        "continuous_governance_withdraw": (
            "withdraw",
            "withdrawn",
            "continuous_governance_withdraw_report_ref",
        ),
    }
    for report_key, (decision, decision_status, ref_key) in lifecycle_reports.items():
        evidence[report_key] = {
            "schema_version": "policyos.runtime.governance_lifecycle_report.v1",
            "status": "pass",
            "lifecycle_decision": decision,
            "decision_status": decision_status,
            ref_key: refs[ref_key],
            "diagnostic_event": {
                "event_type": "polisyos.runtime.diagnostic.reconciliation_result.v1",
                "artifact_refs": [refs[ref_key]],
                "sampling_decision": "always_record",
                "sampling_rate": 1.0,
            },
            "cas_artifact_refs": {"governance_lifecycle_report_ref": refs[ref_key]},
            "schema_compatibility": {"decision": "compatible"},
            "effective_mode_ref": _sha("e"),
            "fallback_degradation_ref": _sha("d"),
            "degradation_ledger_ref": _sha("d"),
        }
    for report_key, ref_key in QUALITY_REPORT_RUNTIME_REFS.items():
        report = evidence.get(report_key)
        if isinstance(report, dict) and ref_key in refs:
            report["authority_envelope"] = authority_envelope_for(
                report_key=report_key,
                ref_key=ref_key,
                ref_value=refs[ref_key],
            )
    evidence["source_truth_adapter_surfaces"] = {
        "runtime.canary_bundle": {"final_claims": source_truth_payload},
        "runtime.scorecard": {"final_claims": copy.deepcopy(source_truth_payload)},
    }
    evidence["source_truth_adapter_paths"] = ["bundle_to_scorecard"]
    evidence["phase_barrier_records"] = _phase_barrier_records()
    evidence["assurance_case"] = {
        "schema_version": "policyos.runtime.assurance_case.v1",
        "claim": {
            "text": "Serious PolicyOS closeout is supported by runtime authority.",
            "status": "supported",
            "run_id": "R_quality",
            "job_id": "job-quality",
            "canary_kind": "production",
            "quality_status": "pass",
            "approval_state": "approval_ready",
        },
        "subclaims": [],
        "argument": "Runtime-owned diagnostic evidence supports closeout.",
        "argument_strategy": "runtime_authority_graph",
        "evidence": [{"key": "quality_scorecard", "ref": _sha("a")}],
        "assumptions": ["Fixture assurance case."],
        "contexts": {"quality_scorecard_ref": _sha("a")},
        "defeaters": [],
        "blockers": [],
        "unresolved_uncertainty": [],
        "confidence_limits": {"lower_bound": 0.8, "upper_bound": 0.99},
        "non_overridable_blockers": [],
        "reviewer_attribution": {"reviewer_id": "fixture", "review_status": "pending"},
        "owner": "team-assurance",
        "next_diagnostic_command": (
            "uv run python tools/quality/validation/check_honest_diagnostics_proof_harness.py "
            "--repo-root . --require-passing"
        ),
    }
    evidence["policy_design_case"] = build_policy_design_case_profile(
        case_id="pdc-R_quality",
        run_id="R_quality",
        job_id="job-quality",
        tenant_id="tenant-1",
        effective_execution_profile="production",
        intent_envelope=policy_design_intent_envelope(run_id="R_quality", job_id="job-quality"),
        capability_ledger=policy_design_capability_ledger(),
        runtime_authority={
            "authority_role": "producer_authority",
            "provenance_kind": "runtime_emitted",
            "cas_ref": _sha("1"),
            "runtime_event_ref": _sha("e"),
            "same_input_closure_ref": _sha("3"),
            "effective_mode_ref": _sha("e"),
            "schema_compatibility_ref": _sha("c"),
        },
        nodes=[
            complete_policy_design_concept_spine(
                run_id="R_quality",
                job_id="job-quality",
                policy_intent_ref=refs["policy_intent_envelope_ref"],
            )
        ],
    )
    evidence["policy_design_case"]["jurisdiction_spine"] = build_policy_design_jurisdiction_spine(
        spine_id="jurisdiction-spine-R_quality",
        jurisdiction_spine_ref=_sha("6"),
        run_id="R_quality",
        job_id="job-quality",
        tenant_id="tenant-1",
        policy_intent_ref=refs["policy_intent_envelope_ref"],
        lex_normative_report=evidence["normative_evidence"],
        runtime_authority={
            "authority_role": "producer_authority",
            "provenance_kind": "runtime_emitted",
            "cas_ref": _sha("6"),
            "runtime_event_ref": _sha("e"),
            "same_input_closure_ref": _sha("3"),
            "effective_mode_ref": _sha("e"),
            "schema_compatibility_ref": _sha("c"),
        },
    )
    evidence["policy_design_case"].update(policy_design_phase27_records())
    evidence["policy_design_case"].update(policy_design_phase28_2_records())
    evidence["policy_design_case"].update(policy_design_phase29_2_records())
    evidence["policy_design_case"].update(policy_design_phase29_3_records())
    evidence["policy_design_case"].update(policy_design_phase28_3_records())
    evidence["policy_design_case"].update(policy_design_phase30_records())
    evidence["policy_design_case"]["record_families"] = policy_design_record_family_rows()
    evidence["policy_design_case"]["records"] = policy_design_runtime_record_family_records()
    evidence["policy_design_case"]["pass1b_tenant_cas_approval_governance"] = (
        _complete_pass1b_hardening_record()
    )
    evidence["policy_design_case"]["policy_design_case_ref"] = _complete_runtime_refs()[
        "policy_design_case_ref"
    ]
    evidence["diagnostic_slo_report"] = build_diagnostic_slo_report(
        observations=pass_observations_for_all_diagnostic_slos(
            observed_at=None,
            evidence_ref=_sha("a"),
        ),
        run_id="R_quality",
        canary_kind="production",
        owner="team-assurance",
    )
    return evidence


RUNTIME_QUALITY_REF_CASES = (
    (
        "normative_applicability_report_ref",
        "normative_evidence_present",
        "normative_applicability_report_ref_missing",
        "Persist normative_applicability_report_ref",
    ),
    (
        "fabric_retrieval_trace_ref",
        "fabric_retrieval_trace_present",
        "fabric_retrieval_trace_ref_missing",
        "Persist fabric_retrieval_trace_ref",
    ),
    (
        "foundry_method_report_ref",
        "foundry_method_evidence_present",
        "foundry_method_report_ref_missing",
        "Persist foundry_method_report_ref",
    ),
    (
        "policy_grounding_matrix_ref",
        "policy_grounding_matrix_present",
        "policy_grounding_matrix_ref_missing",
        "Persist policy_grounding_matrix_ref",
    ),
    (
        "conflict_check_ref",
        "conflict_check_present",
        "conflict_check_ref_missing",
        "Persist conflict_check_ref",
    ),
    (
        "causal_statistical_validity_report_ref",
        "causal_statistical_validity_present",
        "causal_statistical_validity_report_ref_missing",
        "Persist causal_statistical_validity_report_ref",
    ),
    (
        "replay_manifest_ref",
        "replay_manifest_present",
        "replay_manifest_ref_missing",
        "Persist replay_manifest_ref",
    ),
    (
        "drift_explanation_ref",
        "drift_explanation_present",
        "drift_explanation_ref_missing",
        "Persist drift_explanation_ref",
    ),
    (
        "resilience_report_ref",
        "resilience_matrix_present",
        "resilience_report_ref_missing",
        "Persist resilience_report_ref",
    ),
    (
        "human_review_calibration_report_ref",
        "human_review_calibration_present",
        "human_review_calibration_report_ref_missing",
        "Persist human_review_calibration_report_ref",
    ),
    (
        "decision_artifact_quality_report_ref",
        "decision_artifact_quality_present",
        "decision_artifact_quality_report_ref_missing",
        "Persist decision_artifact_quality_report_ref",
    ),
    (
        "continuous_governance_stale_report_ref",
        "continuous_governance_stale_report_present",
        "continuous_governance_stale_report_ref_missing",
        "Persist continuous_governance_stale_report_ref",
    ),
    (
        "continuous_governance_reissue_report_ref",
        "continuous_governance_reissue_report_present",
        "continuous_governance_reissue_report_ref_missing",
        "Persist continuous_governance_reissue_report_ref",
    ),
    (
        "continuous_governance_supersede_report_ref",
        "continuous_governance_supersede_report_present",
        "continuous_governance_supersede_report_ref_missing",
        "Persist continuous_governance_supersede_report_ref",
    ),
    (
        "continuous_governance_withdraw_report_ref",
        "continuous_governance_withdraw_report_present",
        "continuous_governance_withdraw_report_ref_missing",
        "Persist continuous_governance_withdraw_report_ref",
    ),
)


def test_runtime_quality_scorecard_builds_stage_scores_and_evidence_refs() -> None:
    quality_evidence = normalize_quality_evidence(
        _complete_quality_evidence(),
        canary_kind="production",
    )

    scorecard = build_quality_scorecard(
        canary_kind="production",
        job_id="job-quality",
        run_id="R_quality",
        execution_status="completed",
        job_payload=_complete_job_payload(),
        run_payload=None,
        provider_preflight={"status": "passed"},
        quality_evidence=quality_evidence,
    )

    assert scorecard["schema_version"] == "policyos.quality_scorecard.v1"
    assert scorecard["quality_status"] == "fail"
    assert "phase_barrier_owner_scope_not_established" in _blocking_codes(scorecard)
    assert scorecard["overall_score"] == round(
        sum(scorecard["stage_scores"].values()) / len(scorecard["stage_scores"]),
        6,
    )
    assert scorecard["overall_score"] < 1.0
    privacy_gate = scorecard_module._compliance_gates(
        quality_evidence=quality_evidence,
        canary_kind="production",
        job_payload=_complete_job_payload(),
        run_payload=None,
    )[0]
    assert privacy_gate["status"] == "pass"
    assert set(scorecard["stage_scores"]) == {
        "llm",
        "fabric",
        "materialization",
        "foundry",
        "scientist",
        "lex",
        "policy_output",
        "ops",
    }
    assert scorecard["stage_scores"]["llm"] == 1.0
    assert scorecard["evidence_refs"]["provider_preflight"] == "provider_preflight.json"
    assert (
        scorecard["evidence_refs"]["policy_grounding_matrix"]
        == "quality_evidence/policy_grounding_matrix.json"
    )
    assert scorecard["approval_state"] == "quality_failed"
    assert scorecard["approval_eligibility"]["eligible"] is False
    assert scorecard["approval_eligibility"]["quality_status"] == "fail"
    assert scorecard["approval_eligibility"]["blocking_gate_count"] > 0
    assert scorecard["performance_status"] == "pass"


def test_scorecard_rejects_malformed_aliases_for_the_complete_report_registry() -> None:
    _ref_keys, body_ref_keys = quality_report_ref_intake_registry()
    quality_evidence = _complete_quality_evidence()
    for index, body_alias in enumerate(sorted(body_ref_keys)):
        quality_evidence[f"malformed_report_alias_{index}"] = {
            "name": body_alias,
            "ref": f"bad\nregistered-report-{index}",
        }

    scorecard = build_quality_scorecard(
        canary_kind="production",
        job_id="job-malformed-report-registry",
        run_id="R_malformed_report_registry",
        execution_status="completed",
        job_payload=_complete_job_payload(),
        run_payload=None,
        provider_preflight={"status": "passed"},
        quality_evidence=normalize_quality_evidence(
            quality_evidence,
            canary_kind="production",
        ),
    )

    privacy_gate = next(
        gate
        for gate in scorecard["quality_gates"]
        if gate["name"] == "privacy_compliance_report_present"
    )
    assert privacy_gate["status"] == "fail"
    assert privacy_gate["code"] == "privacy_compliance_report_missing"
    assert scorecard["quality_status"] == "fail"
    eligibility = scorecard["approval_eligibility"]
    assert eligibility["state"] == "quality_failed"
    assert eligibility["eligible"] is False
    assert eligibility["requires_override"] is True
    assert eligibility["override_accepted"] is False
    assert eligibility["missing_override"] is True
    assert eligibility["execution_status"] == "completed"
    assert eligibility["quality_status"] == "fail"
    assert eligibility["performance_status"] == "pass"
    assert eligibility["blocking_gate_count"] > 0
    assert eligibility["warning_count"] == 0
    assert "privacy_compliance_report_missing" in eligibility["reasons"]


def test_quality_report_registry_composes_runtime_refs_with_typed_consumers() -> None:
    assert scorecard_module._quality_report_registry_issues() == ()
    assert "can_i_closeout" in scorecard_module._DEDICATED_QUALITY_REPORT_CONSUMER_KEYS
    assert "can_i_closeout" not in scorecard_module.QUALITY_REPORT_GATE_METADATA


def test_quality_report_registry_rejects_missing_metadata_file_and_ref(
    monkeypatch,
) -> None:
    metadata = dict(scorecard_module.QUALITY_REPORT_GATE_METADATA)
    metadata.pop("normative_evidence")
    runtime_refs = dict(scorecard_module.QUALITY_REPORT_RUNTIME_REFS)
    runtime_refs.pop("production_data_quality")
    files = dict(scorecard_module.QUALITY_REPORT_FILES)
    files.pop("can_i_closeout")
    monkeypatch.setattr(scorecard_module, "QUALITY_REPORT_GATE_METADATA", metadata)
    monkeypatch.setattr(scorecard_module, "QUALITY_REPORT_RUNTIME_REFS", runtime_refs)
    monkeypatch.setattr(scorecard_module, "QUALITY_REPORT_FILES", files)

    issues = scorecard_module._quality_report_registry_issues()
    issue_text = " ".join(issues)

    assert "normative_evidence" in issue_text
    assert "production_data_quality" in issue_text
    assert "can_i_closeout" in issue_text


def test_authority_contract_gate_rejects_unclassified_runtime_ref(monkeypatch) -> None:
    report_key = "future_quality_report"
    runtime_refs = {
        **scorecard_module.QUALITY_REPORT_RUNTIME_REFS,
        report_key: "future_quality_report_ref",
    }
    files = {
        **scorecard_module.QUALITY_REPORT_FILES,
        report_key: "future_quality_report.json",
    }
    monkeypatch.setattr(scorecard_module, "QUALITY_REPORT_RUNTIME_REFS", runtime_refs)
    monkeypatch.setattr(scorecard_module, "QUALITY_REPORT_FILES", files)
    assert scorecard_module.QUALITY_REPORT_RUNTIME_REFS[report_key] == "future_quality_report_ref"
    assert scorecard_module.QUALITY_REPORT_FILES[report_key] == "future_quality_report.json"
    assert report_key not in scorecard_module.QUALITY_REPORT_GATE_METADATA
    monkeypatch.setattr(
        scorecard_module,
        "_scorecard_invariant_ref_keys",
        lambda: frozenset(),
    )

    gates = scorecard_module._authority_contract_gates(
        {},
        canary_kind="production",
        job_payload=None,
        run_payload=None,
        quality_evidence_bundle_path=None,
    )

    registry_gate = next(
        gate for gate in gates if gate["code"] == "quality_report_registry_incomplete"
    )
    assert registry_gate["status"] == "fail"
    assert registry_gate["blocking"] is True
    assert report_key in registry_gate["message"]


def test_scorecard_ingests_can_i_closeout_blockers_without_minting_closeout() -> None:
    closeout_ref = f"sha256:{hashlib.sha256(b'can-i-closeout-scorecard-test').hexdigest()}"
    job_payload = _complete_job_payload()
    details = job_payload["progress"]["details"]
    details["runtime_quality_refs"]["can_i_closeout_ref"] = closeout_ref
    details["diagnostic_events"].append(
        {
            "event_name": "can_i_closeout.persisted",
            "severity": "serious",
            "sampling": {"decision": "always_record", "rate": 1.0},
            "artifact_ref": closeout_ref,
            "runtime_cas_ref": closeout_ref,
        }
    )
    closeout_envelope = authority_envelope_for(
        report_key="can_i_closeout",
        ref_key="can_i_closeout_ref",
        ref_value=closeout_ref,
        run_id="R_quality",
        job_id="job-quality",
    )
    closeout_envelope.update(
        {
            "authoritative_for": ["closeout_verdict"],
            "may_not_use_for": ["scorecard_authority"],
        }
    )
    quality_evidence = normalize_quality_evidence(
        {
            **_complete_quality_evidence(),
            "can_i_closeout": {
                "schema_version": "policyos.runtime.can_i_closeout.integration.v1",
                "status": "blocked",
                "can_closeout": False,
                "verdict": "cannot_closeout",
                "can_i_closeout_ref": closeout_ref,
                "authority_envelope": closeout_envelope,
                "blockers": [
                    {
                        "upstream_issue_code": "semantic_binding_claim_missing",
                        "message": "Major claim lacks semantic closure.",
                        "source_module_id": "semantic_binding",
                        "source_reader_contract": "polisyos.runtime.quality.semantic_binding",
                        "source_producer": "polisyos.runtime.quality.semantic_binding",
                        "claim_id": "rec_1",
                    }
                ],
            },
        },
        canary_kind="production",
    )

    scorecard = build_quality_scorecard(
        canary_kind="production",
        job_id="job-quality",
        run_id="R_quality",
        execution_status="completed",
        job_payload=job_payload,
        run_payload=None,
        provider_preflight={"status": "passed"},
        quality_evidence=quality_evidence,
    )

    gate = _failure_by_code(scorecard, "can_i_closeout_blocked")
    assert scorecard["quality_status"] == "fail"
    assert gate["gate"] == "can_i_closeout_verdict"
    assert gate["layer"] == "closeout_reader"
    assert gate["source_module_id"] == "semantic_binding"
    assert gate["source_reader_contract"] == "polisyos.runtime.quality.semantic_binding"
    assert not any(item["code"] == "can_i_closeout_passed" for item in scorecard["quality_gates"])
    assert scorecard["warnings"] == []


def test_review_effectiveness_telemetry_cannot_block_without_mature_policy() -> None:
    quality_evidence = copy.deepcopy(_complete_quality_evidence())
    quality_evidence["human_review_calibration"] = build_human_review_calibration_report(
        review_events=[
            {
                "review_id": "review-fast-override",
                "flow": "override",
                "outcome": "override",
                "expected_outcome": "reject",
                "reviewer_identity": "producer@example.test",
                "producer_identity": "producer@example.test",
                "reviewer_independent": False,
                "separation_of_duty_attested": False,
                "time_spent_seconds": 20,
                "dissent": False,
                "change_requests": [],
                "approved_without_change": True,
                "decision_ref": _sha("6"),
                "completed_at": "2026-05-13T10:00:00+00:00",
                "override_correct": False,
            }
        ],
        run_id="R_quality",
        job_id="job-quality",
        report_ref=_sha("0"),
    )
    quality_evidence["human_review_calibration"]["authority_envelope"] = authority_envelope_for(
        report_key="human_review_calibration",
        ref_key="human_review_calibration_report_ref",
        ref_value=_sha("0"),
    )

    scorecard = build_quality_scorecard(
        canary_kind="production",
        job_id="job-quality",
        run_id="R_quality",
        execution_status="completed",
        job_payload=_complete_job_payload(),
        run_payload=None,
        provider_preflight={"status": "passed"},
        quality_evidence=normalize_quality_evidence(
            quality_evidence,
            canary_kind="production",
        ),
    )

    assert scorecard["quality_status"] == "fail"
    assert "phase_barrier_owner_scope_not_established" in _blocking_codes(scorecard)
    assert "human_review_calibration_present" not in _blocking_codes(scorecard)
    assert "serious_warn_scorecard_blocks_closeout" not in _blocking_codes(scorecard)
    assert scorecard["approval_eligibility"]["eligible"] is False


def test_scorecard_consumes_calibration_behavior_as_future_readiness_cap() -> None:
    quality_evidence = _complete_quality_evidence()
    quality_evidence["calibration_ledger"] = build_calibration_ledger(
        entries=[_calibration_entry(index, false_pass=index <= 30) for index in range(1, 211)],
        target_scope=_calibration_scope(),
        target_run_id="R_quality",
        target_claim_id="rec_1",
        policy=CalibrationHistoryPolicy(
            maturity="mature_governed",
            blocking_enabled=True,
            policy_ref=_sha("p"),
            longitudinal_evidence_ref=_sha("l"),
        ),
        ledger_ref=_sha("c"),
    )
    quality_evidence["calibration_behavior_policy"] = CalibrationBehaviorPolicy(
        mature_gate_enabled=True,
        governed_config_ref=_sha("g"),
    )

    scorecard = build_quality_scorecard(
        canary_kind="production",
        job_id="job-quality",
        run_id="R_quality",
        execution_status="completed",
        job_payload=_complete_job_payload(),
        run_payload=None,
        provider_preflight={"status": "passed"},
        quality_evidence=normalize_quality_evidence(
            quality_evidence,
            canary_kind="production",
        ),
    )

    failure = _failure_by_code(scorecard, "calibration_mature_history_scoped_block")
    assert scorecard["quality_status"] == "fail"
    assert failure["readiness_cap"] == "below_publication"
    assert (
        failure["attempted_authority_upgrade"]
        == "input_payload_to_scorecard_or_readiness_authority"
    )
    assert scorecard["approval_eligibility"]["eligible"] is False
    assert "calibration_mature_history_scoped_block" in scorecard["approval_eligibility"]["reasons"]

    cap_rows = [
        row
        for row in scorecard["deficit_crosswalk"]
        if row["deficit_family"] == "longitudinal_calibration"
    ]
    assert cap_rows == [
        {
            "schema_version": "policyos.runtime.deficit_crosswalk.v1",
            "deficit_id": "calibration:historical-prior:R-quality:rec-1",
            "status_entry_id": "deficit:0:calibration:historical-prior:R-quality:rec-1",
            "deficit_family": "longitudinal_calibration",
            "deficit_code": "scoped_block",
            "claim_ids": ["rec_1"],
            "authority_level": "publication",
            "audience_scope": "public",
            "disposition": "hard_block",
            "severity": "critical",
            "blockingness": "hard_blocking",
            "publication_effect": "publication_blocked",
            "review_action": "hard_block",
            "closeout_effect": "closeout_blocked",
            "readiness_cap": "below_publication",
            "max_audience": "below_publication",
            "owner": "team-runtime-quality",
            "ttl_expires_at": cap_rows[0]["ttl_expires_at"],
            "runtime_event_ref": "event://runtime/calibration-behavior/historical-prior-r-quality-rec-1",
            "evidence_ref": _sha("c"),
            "public_limitation_note": (
                "Longitudinal calibration history may cap future readiness, but "
                "cannot satisfy or refute current-run claim evidence."
            ),
            "review_refs": ["cal-score-1"],
        }
    ]


def test_scorecard_emits_first_failing_producer_owner_map(tmp_path: Path) -> None:
    fabric_trace = copy.deepcopy(_complete_quality_evidence()["fabric_retrieval_trace"])
    assert isinstance(fabric_trace, dict)
    fabric_trace["status"] = "fail"
    fabric_trace["issues"] = [
        {
            "code": "source_family_mismatch",
            "phase": "fabric_source_selection",
            "next_action": "Bind Fabric to an admissible scenario source contract.",
        }
    ]
    store, result, quality_evidence, job_payload = _scorecard_inputs_with_persisted_report(
        tmp_path,
        report_key="fabric_retrieval_trace",
        run_suffix="scorecard-owner-map",
        report_payload=fabric_trace,
    )
    selected_id = str(result.cas_ref.artifact_id)

    scorecard = build_quality_scorecard(
        canary_kind="production",
        job_id=result.identity_context.job_id,
        run_id=result.identity_context.run_id,
        execution_status="completed",
        job_payload=job_payload,
        run_payload=None,
        provider_preflight={"status": "passed"},
        quality_evidence=quality_evidence,
        artifact_store=store,
    )

    failure = _failure_by_code(scorecard, "source_family_mismatch")
    assert failure["owner"] == "team-fabric"
    assert failure["root_cause_class"] == "runtime_owned_domain_failure"
    assert failure["first_failing_artifact_ref"] == selected_id
    assert failure["next_action"] == "Bind Fabric to an admissible scenario source contract."
    domain_only_triage = scorecard_module._operator_triage_ledger([failure])
    domain_only_root = domain_only_triage["root_causes"][0]
    assert domain_only_root["root_cause_class"] == "runtime_owned_domain_failure"
    assert "source_family_mismatch" in domain_only_root["failure_codes"]

    for item in scorecard["blocking_quality_failures"]:
        assert item["owner"]
        assert item["root_cause_class"]
        assert item["first_failing_artifact_ref"]
        assert item["next_action"]

    triage = scorecard["operator_triage_ledger"]
    assert triage["schema_version"] == "policyos.operator_triage_ledger.v1"
    assert triage["root_cause_count"] >= 1
    fabric_root = next(
        item for item in triage["root_causes"] if item["first_failing_artifact_ref"] == selected_id
    )
    assert fabric_root["owner"] == "team-fabric"
    assert scorecard["approval_eligibility"]["operator_triage_ledger"] == triage


def test_continuous_governance_noop_rejects_borrowed_production_data_authority() -> None:
    quality_evidence = _complete_quality_evidence()
    refs = _complete_runtime_refs()
    borrowed = copy.deepcopy(quality_evidence["production_data_quality"]["authority_envelope"])
    assert isinstance(borrowed, dict)

    for report_key, ref_key in (
        ("continuous_governance_stale", "continuous_governance_stale_report_ref"),
        ("continuous_governance_reissue", "continuous_governance_reissue_report_ref"),
        (
            "continuous_governance_supersede",
            "continuous_governance_supersede_report_ref",
        ),
        ("continuous_governance_withdraw", "continuous_governance_withdraw_report_ref"),
    ):
        report = quality_evidence[report_key]
        assert isinstance(report, dict)
        envelope = copy.deepcopy(borrowed)
        envelope["artifact_ref"] = refs[ref_key]
        envelope["cas_ref"] = refs[ref_key]
        envelope["payload_sha256"] = refs[ref_key]
        envelope["output_refs"] = [refs[ref_key]]
        report["authority_envelope"] = envelope

    scorecard = build_quality_scorecard(
        canary_kind="production",
        job_id="job-quality",
        run_id="R_quality",
        execution_status="completed",
        job_payload=_complete_job_payload(),
        run_payload=None,
        provider_preflight={"status": "passed"},
        quality_evidence=quality_evidence,
    )

    failure = _failure_by_code(scorecard, "hds_borrowed_authority_envelope")
    assert failure["root_cause_class"] == "borrowed_authority_envelope"
    assert failure["producer_authority"]["artifact_kind"] == "production_data_quality"
    assert failure["first_failing_artifact_ref"] in {
        refs["continuous_governance_stale_report_ref"],
        refs["continuous_governance_reissue_report_ref"],
        refs["continuous_governance_supersede_report_ref"],
        refs["continuous_governance_withdraw_report_ref"],
    }


def test_scorecard_semantic_failures_match_closed_producer_ledger_status() -> None:
    closed_ledger = close_semantic_binding_ledger(semantic_ledger_missing_claim_axes())
    quality_evidence = _complete_quality_evidence()
    ledger_ref = f"sha256:{hashlib.sha256(b'semantic-ledger-scorecard-test').hexdigest()}"
    job_payload = _complete_job_payload()
    details = job_payload["progress"]["details"]
    details["runtime_quality_refs"]["semantic_binding_ledger_ref"] = ledger_ref
    details["diagnostic_events"].append(
        {
            "event_name": "semantic_binding_ledger.persisted",
            "severity": "serious",
            "sampling": {"decision": "always_record", "rate": 1.0},
            "artifact_ref": ledger_ref,
            "runtime_cas_ref": ledger_ref,
        }
    )
    closed_ledger["semantic_binding_ledger_ref"] = ledger_ref
    closed_ledger["authority_envelope"] = authority_envelope_for(
        report_key="semantic_binding_ledger",
        ref_key="semantic_binding_ledger_ref",
        ref_value=ledger_ref,
        run_id="R_quality",
        job_id="job-quality",
    )
    quality_evidence["semantic_binding_ledger"] = closed_ledger

    scorecard = build_quality_scorecard(
        canary_kind="production",
        job_id="job-quality",
        run_id="R_quality",
        execution_status="completed",
        job_payload=job_payload,
        run_payload=None,
        provider_preflight={"status": "passed"},
        quality_evidence=quality_evidence,
    )

    assert closed_ledger["status"] == "fail"
    assert closed_ledger["runtime_report_status"] == "fail"
    assert scorecard["quality_status"] == "fail"
    assert {issue["code"] for issue in closed_ledger["issues"]} <= _blocking_codes(scorecard)


def test_scorecard_blocks_unverified_hypothesis_candidate_for_dashboard_surfaces() -> None:
    quality_evidence = _complete_quality_evidence()
    quality_evidence["hypothesis_ledger"] = {
        "schema_version": "policyos.runtime.hypothesis_ledger.v1",
        "run_id": "R_quality",
        "job_id": "job-quality",
        "entries": [
            {
                "candidate_id": "hypothesis-candidate:public-claim-1",
                "candidate_ref": "hypothesis-candidate:public-claim-1",
                "source_class": "llm_drafter",
                "candidate_kind": "dashboard_summary_claim",
                "target_authority_slots": ["projection_authority"],
                "target_claim_ids": ["rec_1"],
                "prompt_fingerprint": "sha256:" + "1" * 64,
                "tool_refs": ["tool-output:dashboard-projection"],
                "repair_decision_lineage": ["repair:none"],
                "authority_envelope": {
                    "authoritative_for": ["candidate_hypothesis"],
                    "may_not_use_for": ["projection_authority", "claim_authority"],
                },
                "admission_state": "candidate_unverified",
            }
        ],
    }
    quality_evidence["dashboard_projection"] = {
        "claim_refs": ["hypothesis-candidate:public-claim-1"],
    }

    scorecard = build_quality_scorecard(
        canary_kind="production",
        job_id="job-quality",
        run_id="R_quality",
        execution_status="completed",
        job_payload=_complete_job_payload(),
        run_payload=None,
        provider_preflight={"status": "passed"},
        quality_evidence=quality_evidence,
    )

    assert "candidate_firewall_candidate_unverified" in _blocking_codes(scorecard)


def test_public_projection_in_quality_evidence_cannot_fill_refs_or_change_api() -> None:
    assert tuple(inspect.signature(build_quality_scorecard).parameters) == (
        "canary_kind",
        "job_id",
        "run_id",
        "execution_status",
        "job_payload",
        "run_payload",
        "provider_preflight",
        "quality_evidence",
        "quality_scorecard_ref",
        "quality_evidence_bundle_path",
        "artifact_store",
    )
    assert (
        "candidate_projection_surfaces" not in inspect.signature(build_quality_scorecard).parameters
    )

    quality_evidence = _complete_quality_evidence()
    quality_evidence.pop("replay_manifest", None)
    quality_evidence["hypothesis_ledger"] = {
        "schema_version": "policyos.runtime.hypothesis_ledger.v1",
        "run_id": "R_quality",
        "job_id": "job-quality",
        "entries": [
            {
                "candidate_id": "hypothesis-candidate:projection-channel",
                "candidate_ref": "hypothesis-candidate:projection-channel",
                "source_class": "llm_drafter",
                "candidate_kind": "dashboard_summary_claim",
                "target_authority_slots": ["projection_authority"],
                "target_claim_ids": ["rec_projection"],
                "prompt_fingerprint": "sha256:" + "1" * 64,
                "tool_refs": ["tool-output:projection-channel"],
                "repair_decision_lineage": ["repair:none"],
                "admission_state": "candidate_unverified",
            }
        ],
    }
    job_payload = _complete_job_payload()
    details = job_payload["progress"]["details"]
    details["runtime_quality_refs"].pop("replay_manifest_ref", None)
    details.pop("replay_manifest_ref", None)
    projection_ref = _complete_runtime_refs()["replay_manifest_ref"]
    projection = {
        "authority_role": "projection_only",
        "replay_manifest_ref": projection_ref,
        "authority_envelope": authority_envelope_for(
            report_key="replay_manifest",
            ref_key="replay_manifest_ref",
            ref_value=projection_ref,
            run_id="R_quality",
            job_id="job-quality",
        ),
        "claim_refs": ["hypothesis-candidate:projection-channel"],
    }
    projected_quality_evidence = {
        **quality_evidence,
        "public_export_bundle": projection,
    }

    without_projection = build_quality_scorecard(
        canary_kind="production",
        job_id="job-quality",
        run_id="R_quality",
        execution_status="completed",
        job_payload=job_payload,
        run_payload=None,
        provider_preflight={"status": "passed"},
        quality_evidence=quality_evidence,
    )
    with_projection = build_quality_scorecard(
        canary_kind="production",
        job_id="job-quality",
        run_id="R_quality",
        execution_status="completed",
        job_payload=job_payload,
        run_payload=None,
        provider_preflight={"status": "passed"},
        quality_evidence=projected_quality_evidence,
    )

    assert "replay_manifest_ref" not in without_projection["evidence_refs"]
    assert with_projection["evidence_refs"] == without_projection["evidence_refs"]
    assert with_projection["quality_status"] == "fail"
    assert "candidate_firewall_candidate_unverified" in _blocking_codes(with_projection)
    assert "candidate_firewall_candidate_unverified" not in _blocking_codes(without_projection)


def test_self_labeled_raw_public_projection_still_fails_ref_admission() -> None:
    job_payload = _complete_job_payload()
    details = job_payload["progress"]["details"]
    assert isinstance(details, dict)
    details.pop("replay_manifest_ref", None)
    runtime_refs = details.get("runtime_quality_refs")
    if isinstance(runtime_refs, dict):
        runtime_refs.pop("replay_manifest_ref", None)

    runtime_refs = _complete_runtime_refs()
    replay_ref = runtime_refs["replay_manifest_ref"]
    baseline_quality_evidence = _complete_quality_evidence()
    baseline_quality_evidence.pop("replay_manifest", None)
    quality_evidence = copy.deepcopy(baseline_quality_evidence)
    replay_report = copy.deepcopy(_complete_quality_evidence()["replay_manifest"])
    assert isinstance(replay_report, dict)
    replay_report["replay_manifest_ref"] = replay_ref
    replay_report["authority_envelope"] = authority_envelope_for(
        report_key="replay_manifest",
        ref_key="replay_manifest_ref",
        ref_value=replay_ref,
        run_id="R_quality",
        job_id="job-quality",
    )
    projection = build_public_export_bundle(
        run_id="R_quality",
        title="Untrusted caller-supplied projection fixture",
        artifacts={"replay_manifest": replay_report},
        authority_envelopes=(replay_report["authority_envelope"],),
    )
    assert projection["authority_role"] == "projection_only"
    quality_evidence["public_export_bundle"] = projection

    intake = RuntimeQualityAuthorityRefs.from_runtime_payloads(
        job_payload=job_payload,
        run_payload=None,
        quality_evidence=quality_evidence,
    )
    assert "replay_manifest_ref" not in intake.refs

    without_projection = build_quality_scorecard(
        canary_kind="production",
        job_id="job-quality",
        run_id="R_quality",
        execution_status="completed",
        job_payload=job_payload,
        run_payload=None,
        provider_preflight={"status": "passed"},
        quality_evidence=baseline_quality_evidence,
    )
    with_projection = build_quality_scorecard(
        canary_kind="production",
        job_id="job-quality",
        run_id="R_quality",
        execution_status="completed",
        job_payload=job_payload,
        run_payload=None,
        provider_preflight={"status": "passed"},
        quality_evidence=quality_evidence,
    )

    assert "replay_manifest_ref" not in with_projection["evidence_refs"]
    assert with_projection["evidence_refs"] == without_projection["evidence_refs"]
    assert with_projection["quality_status"] == "fail"
    gates = {gate["name"]: gate for gate in with_projection["quality_gates"]}
    assert gates["replay_manifest_present"]["status"] == "fail"


def test_source_truth_adapter_conflict_blocks_scorecard_input() -> None:
    raw_evidence = _complete_quality_evidence()
    semantic_payload = {
        "status": "pass",
        "provenance": {"producer": "scientist.claim_compiler"},
        "owner": "team-policy-semantics",
        "schema": {"name": "policyos.claims", "version": "1"},
        "lineage": {"output_ref": _sha("c")},
        "tenant": {"tenant_id": "tenant-1", "cell_id": "cell-a"},
        "time_context": {"as_of": "2026-05-15"},
        "jurisdiction": {"code": "UA"},
        "source_family": {"families": ["production_msme_panel"]},
        "method_expectation": {"families": ["causal_effect_estimation"]},
        "claim_sets": {"claim_ids": ["rec_1"], "claim_refs": [_sha("d")]},
    }
    mutated_payload = copy.deepcopy(semantic_payload)
    mutated_payload["claim_sets"] = {"claim_ids": ["rec_2"], "claim_refs": [_sha("d")]}
    raw_evidence["source_truth_adapter_surfaces"] = {
        "runtime.canary_bundle": {"final_claims": semantic_payload},
        "runtime.scorecard": {"final_claims": mutated_payload},
    }
    raw_evidence["source_truth_adapter_paths"] = ["bundle_to_scorecard"]
    quality_evidence = normalize_quality_evidence(raw_evidence, canary_kind="production")

    scorecard = build_quality_scorecard(
        canary_kind="production",
        job_id="job-quality",
        run_id="R_quality",
        execution_status="completed",
        job_payload=_complete_job_payload(),
        run_payload=None,
        provider_preflight={"status": "passed"},
        quality_evidence=quality_evidence,
    )

    assert scorecard["quality_status"] == "fail"
    assert {
        failure["code"]
        for failure in scorecard["blocking_quality_failures"]
        if isinstance(failure, dict)
    } >= {"hds_adapter_semantic_loss"}
    assert scorecard["source_truth_conflicts"][0]["field_family"] == "final_claims"
    assert scorecard["source_truth_conflicts"][0]["lost_fields"] == ["claim_sets"]


def test_source_truth_reader_conflict_blocks_job_progress_state_mismatch() -> None:
    quality_evidence = normalize_quality_evidence(
        _complete_quality_evidence(),
        canary_kind="production",
    )
    job_payload = _complete_job_payload()
    progress = job_payload["progress"]  # type: ignore[index]
    assert isinstance(progress, dict)
    progress["state"] = "failed"

    scorecard = build_quality_scorecard(
        canary_kind="production",
        job_id="job-quality",
        run_id="R_quality",
        execution_status="completed",
        job_payload=job_payload,
        run_payload=None,
        provider_preflight={"status": "passed"},
        quality_evidence=quality_evidence,
    )

    assert scorecard["quality_status"] == "fail"
    conflict = scorecard["source_truth_conflicts"][0]
    assert conflict["field_family"] == "approval_readiness_public_status"
    assert conflict["authoritative_source"] == "runtime.job_state"
    assert conflict["conflicting_source"] == "runtime.progress"
    assert conflict["failure_code"] == "hds_approval_readiness_authority_conflict"
    assert "approval" in conflict["downstream_impact"]


def test_source_truth_reader_conflict_blocks_runtime_ref_embedded_report_mismatch() -> None:
    raw_evidence = _complete_quality_evidence()
    raw_evidence["production_data_quality"]["production_data_quality_report_ref"] = _sha("b")  # type: ignore[index]
    quality_evidence = normalize_quality_evidence(raw_evidence, canary_kind="production")

    scorecard = build_quality_scorecard(
        canary_kind="production",
        job_id="job-quality",
        run_id="R_quality",
        execution_status="completed",
        job_payload=_complete_job_payload(),
        run_payload=None,
        provider_preflight={"status": "passed"},
        quality_evidence=quality_evidence,
    )

    assert scorecard["quality_status"] == "fail"
    conflicts = scorecard["source_truth_conflicts"]
    assert any(
        conflict["field_family"] == "runtime_refs"
        and conflict["failure_code"] == "hds_runtime_ref_authority_conflict"
        and "production_data_quality_report_ref" in conflict["lost_fields"]
        and conflict["runtime_event_refs"]
        and conflict["cas_refs"]
        for conflict in conflicts
    )


def test_source_truth_reader_conflict_blocks_selected_variant_scorecard_mismatch() -> None:
    raw_evidence = _complete_quality_evidence()
    raw_evidence["policy_grounding_matrix"]["selected_variant_id"] = "qwen_1"  # type: ignore[index]
    raw_evidence["scorecard_projection"] = {
        "selected_variant_id": "kimi_2",
        "final_policy_claims_ref": _sha("8"),
    }
    quality_evidence = normalize_quality_evidence(raw_evidence, canary_kind="production")

    scorecard = build_quality_scorecard(
        canary_kind="production",
        job_id="job-quality",
        run_id="R_quality",
        execution_status="completed",
        job_payload=_complete_job_payload(),
        run_payload=None,
        provider_preflight={"status": "passed"},
        quality_evidence=quality_evidence,
    )

    assert scorecard["quality_status"] == "fail"
    assert any(
        conflict["field_family"] == "final_claims"
        and conflict["authoritative_source"] == "runtime.selected_variant"
        and conflict["conflicting_source"] == "runtime.scorecard"
        and "selected_variant_id" in conflict["lost_fields"]
        for conflict in scorecard["source_truth_conflicts"]
    )


def test_serious_scorecard_requires_typed_source_truth_adapter_surfaces() -> None:
    raw_evidence = _complete_quality_evidence()
    raw_evidence.pop("source_truth_adapter_surfaces", None)
    raw_evidence.pop("source_truth_adapter_paths", None)
    quality_evidence = normalize_quality_evidence(raw_evidence, canary_kind="production")

    scorecard = build_quality_scorecard(
        canary_kind="production",
        job_id="job-quality",
        run_id="R_quality",
        execution_status="completed",
        job_payload=_complete_job_payload(),
        run_payload=None,
        provider_preflight={"status": "passed"},
        quality_evidence=quality_evidence,
    )

    assert scorecard["quality_status"] == "fail"
    assert {
        failure["code"]
        for failure in scorecard["blocking_quality_failures"]
        if isinstance(failure, dict)
    } >= {"hds_adapter_surface_missing"}


def test_scorecard_keeps_matching_owner_mapping_candidate() -> None:
    job_payload = {
        "job_id": "job-a",
        "run_id": "run-a",
        "state": "completed",
        "requested_execution_profile": "production",
        "effective_execution_profile": "production",
        "progress": {
            "execution_owner_binding": {
                "job_id": "job-a",
                "run_id": "run-a",
                "tenant_id": "tenant-a",
                "cell_id": "cell-a",
                "requested_execution_profile": "production",
                "effective_execution_profile": "production",
                "attempt": 2,
                "lease_owner": "worker-a",
            },
            "run_intent_binding": {
                "run_id": "run-a",
                "tenant_id": "tenant-a",
                "requested_profile": "production",
                "policy_intent_ref": _sha("a"),
                "time_context_ref": None,
                "same_input_closure_ref": None,
            },
        },
    }

    gates = _phase_barrier_gates(
        canary_kind="production",
        run_id="run-a",
        quality_evidence={},
        job_payload=job_payload,
        run_payload=None,
    )
    owner_gate = next(gate for gate in gates if gate["name"] == "serious_phase_barrier_owner_scope")
    intent_gate = next(
        gate for gate in gates if gate["name"] == "serious_phase_barrier_intent_binding"
    )

    assert owner_gate["status"] == "fail"
    assert owner_gate["code"] == "phase_barrier_owner_scope_not_established"
    assert intent_gate["status"] == "fail"
    assert intent_gate["code"] == "run_intent_binding_incomplete"
    assert "phase_barrier_missing" in {gate["code"] for gate in gates}


def test_scorecard_blocks_complete_self_consistent_owner_mappings() -> None:
    owner = {
        "job_id": "job-complete",
        "run_id": "run-complete",
        "tenant_id": "tenant-complete",
        "cell_id": "cell-complete",
        "requested_execution_profile": "production",
        "effective_execution_profile": "production",
        "attempt": 3,
        "lease_owner": "worker-complete",
    }
    job_payload = {
        "job_id": "job-complete",
        "run_id": "run-complete",
        "state": "completed",
        "requested_execution_profile": "production",
        "effective_execution_profile": "production",
        "progress": {
            "execution_owner_binding": owner,
            "run_intent_binding": {
                "run_id": "run-complete",
                "tenant_id": "tenant-complete",
                "requested_profile": "production",
                "policy_intent_ref": _sha("policy-intent"),
                "time_context_ref": _sha("policy-time"),
                "same_input_closure_ref": _sha("same-input-closure"),
            },
        },
    }
    gates = _phase_barrier_gates(
        canary_kind="production",
        run_id="run-complete",
        quality_evidence={},
        job_payload=job_payload,
        run_payload=None,
    )
    owner_gate = next(gate for gate in gates if gate["name"] == "serious_phase_barrier_owner_scope")
    intent_gate = next(
        gate for gate in gates if gate["name"] == "serious_phase_barrier_intent_binding"
    )

    assert owner_gate["status"] == "fail"
    assert owner_gate["code"] == "phase_barrier_owner_scope_not_established"
    assert intent_gate["status"] == "fail"
    assert intent_gate["code"] == "phase_barrier_owner_scope_not_established"
    assert "phase_barrier_owner_scope_reconciled" not in {gate["code"] for gate in gates}
    assert "run_intent_binding_complete" not in {gate["code"] for gate in gates}


def test_scorecard_rejects_barrier_profile_foreign_to_terminal_owner_binding() -> None:
    owner = {
        "job_id": "job-a",
        "run_id": "run-a",
        "tenant_id": "tenant-a",
        "cell_id": "cell-a",
        "requested_execution_profile": "production",
        "effective_execution_profile": "production",
        "attempt": 2,
        "lease_owner": "worker-a",
    }
    foreign_records = [
        PhaseBarrierRecord.pass_record(
            barrier_id=barrier_id,
            run_id="run-a",
            tenant_id="tenant-a",
            profile="governed",
            evidence_refs=(_sha("a"),),
        ).model_dump(mode="json")
        for barrier_id in PhaseBarrierId.scorecard_required()
    ]
    gates = _phase_barrier_gates(
        canary_kind="production",
        run_id="run-a",
        quality_evidence={"phase_barrier_records": foreign_records},
        job_payload={
            "job_id": "job-a",
            "run_id": "run-a",
            "requested_execution_profile": "production",
            "effective_execution_profile": "production",
            "progress": {"execution_owner_binding": owner},
        },
        run_payload=None,
    )

    assert "phase_barrier_scope_mismatch" in {gate["code"] for gate in gates}
    owner_gate = next(gate for gate in gates if gate["name"] == "serious_phase_barrier_owner_scope")
    assert owner_gate["status"] == "fail"
    assert owner_gate["code"] == "phase_barrier_owner_scope_not_established"


def test_serious_scorecard_requires_closed_phase_barriers() -> None:
    raw_evidence = _complete_quality_evidence()
    raw_evidence.pop("phase_barrier_records", None)
    quality_evidence = normalize_quality_evidence(raw_evidence, canary_kind="production")

    scorecard = build_quality_scorecard(
        canary_kind="production",
        job_id="job-quality",
        run_id="R_quality",
        execution_status="completed",
        job_payload=_complete_job_payload(),
        run_payload=None,
        provider_preflight={"status": "passed"},
        quality_evidence=quality_evidence,
    )

    assert scorecard["quality_status"] == "fail"
    assert {
        failure["code"]
        for failure in scorecard["blocking_quality_failures"]
        if isinstance(failure, dict)
    } >= {"phase_barrier_missing"}


def test_serious_scorecard_requires_policy_design_case_runtime_identity_refs() -> None:
    raw_evidence = _complete_quality_evidence()
    quality_evidence = normalize_quality_evidence(raw_evidence, canary_kind="production")
    job_payload = _complete_job_payload()
    details = job_payload["progress"]["details"]  # type: ignore[index]
    assert isinstance(details, dict)
    runtime_refs = details["runtime_quality_refs"]
    assert isinstance(runtime_refs, dict)
    for ref_key in (
        "policy_intent_envelope_ref",
        "policy_design_capability_ledger_ref",
        "policy_design_case_ref",
    ):
        runtime_refs.pop(ref_key, None)
        details.pop(ref_key, None)

    scorecard = build_quality_scorecard(
        canary_kind="production",
        job_id="job-quality",
        run_id="R_quality",
        execution_status="completed",
        job_payload=job_payload,
        run_payload=None,
        provider_preflight={"status": "passed"},
        quality_evidence=quality_evidence,
    )

    assert scorecard["quality_status"] == "fail"
    assert _blocking_codes(scorecard) >= {
        "policy_intent_envelope_ref_missing",
        "policy_design_capability_ledger_ref_missing",
        "policy_design_case_ref_missing",
    }


def test_serious_scorecard_reports_missing_intent_and_capability_independently() -> None:
    raw_evidence = _complete_quality_evidence()
    case = copy.deepcopy(raw_evidence["policy_design_case"])
    assert isinstance(case, dict)
    case.pop("intent_envelope", None)
    case.pop("capability_ledger", None)
    raw_evidence["policy_design_case"] = case
    quality_evidence = normalize_quality_evidence(raw_evidence, canary_kind="production")

    scorecard = build_quality_scorecard(
        canary_kind="production",
        job_id="job-quality",
        run_id="R_quality",
        execution_status="completed",
        job_payload=_complete_job_payload(),
        run_payload=None,
        provider_preflight={"status": "passed"},
        quality_evidence=quality_evidence,
    )

    assert scorecard["quality_status"] == "fail"
    assert _blocking_codes(scorecard) >= {
        "policy_design_intent_envelope_missing",
        "policy_design_capability_ledger_missing",
    }


def test_serious_scorecard_requires_policy_design_case_registry_entry() -> None:
    raw_evidence = _complete_quality_evidence()
    case = copy.deepcopy(raw_evidence["policy_design_case"])
    assert isinstance(case, dict)
    case.pop("case_registry_entry", None)
    raw_evidence["policy_design_case"] = case
    quality_evidence = normalize_quality_evidence(raw_evidence, canary_kind="production")

    scorecard = build_quality_scorecard(
        canary_kind="production",
        job_id="job-quality",
        run_id="R_quality",
        execution_status="completed",
        job_payload=_complete_job_payload(),
        run_payload=None,
        provider_preflight={"status": "passed"},
        quality_evidence=quality_evidence,
    )

    assert scorecard["quality_status"] == "fail"
    assert "policy_design_case_registry_entry_missing" in _blocking_codes(scorecard)


def test_serious_scorecard_blocks_parallel_policy_design_case_authority() -> None:
    raw_evidence = _complete_quality_evidence()
    raw_evidence["parallel_policy_design_case_authority"] = {
        "schema_version": "policyos.policy_design_case.parallel_authority.v1",
        "owner": "team-scientist",
        "source_surface": "scientist.policy_authority_profiles",
    }
    quality_evidence = normalize_quality_evidence(raw_evidence, canary_kind="production")

    scorecard = build_quality_scorecard(
        canary_kind="production",
        job_id="job-quality",
        run_id="R_quality",
        execution_status="completed",
        job_payload=_complete_job_payload(),
        run_payload=None,
        provider_preflight={"status": "passed"},
        quality_evidence=quality_evidence,
    )

    assert scorecard["quality_status"] == "fail"
    assert "policy_design_parallel_case_authority" in _blocking_codes(scorecard)


def test_production_scorecard_blocks_required_trust_boundary_without_attestation() -> None:
    quality_evidence = normalize_quality_evidence(
        _complete_quality_evidence(),
        canary_kind="production",
    )
    job_payload = _complete_job_payload()
    details = job_payload["progress"]["details"]  # type: ignore[index]
    assert isinstance(details, dict)
    details.pop("trust_boundary_attestations")

    scorecard = build_quality_scorecard(
        canary_kind="production",
        job_id="job-quality",
        run_id="R_quality",
        execution_status="completed",
        job_payload=job_payload,
        run_payload=None,
        provider_preflight={"status": "passed"},
        quality_evidence=quality_evidence,
    )

    gates = {gate["name"]: gate for gate in scorecard["quality_gates"]}
    assert scorecard["quality_status"] == "fail"
    assert (
        scorecard["evidence_refs"]["policy_grounding_matrix"]
        == "quality_evidence/policy_grounding_matrix.json"
    )
    assert gates["runtime_worker_attestation_verified"]["status"] == "fail"
    assert gates["runtime_worker_attestation_verified"]["code"] == "attestation_missing"
    assert gates["runtime_worker_attestation_verified"]["blocking"] is True
    assert any(
        failure["gate"] == "runtime_worker_attestation_verified"
        and failure["code"] == "attestation_missing"
        for failure in scorecard["blocking_quality_failures"]
    )


def test_production_scorecard_blocks_any_required_trust_boundary_without_attestation() -> None:
    quality_evidence = normalize_quality_evidence(
        _complete_quality_evidence(),
        canary_kind="production",
    )
    job_payload = _complete_job_payload()
    details = job_payload["progress"]["details"]  # type: ignore[index]
    assert isinstance(details, dict)
    attestations = list(details["trust_boundary_attestations"])
    details["trust_boundary_attestations"] = [
        attestation
        for attestation in attestations
        if attestation.get("trust_boundary_id") != "external_data_connector"
    ]

    scorecard = build_quality_scorecard(
        canary_kind="production",
        job_id="job-quality",
        run_id="R_quality",
        execution_status="completed",
        job_payload=job_payload,
        run_payload=None,
        provider_preflight={"status": "passed"},
        quality_evidence=quality_evidence,
    )

    gates = {gate["name"]: gate for gate in scorecard["quality_gates"]}
    assert scorecard["quality_status"] == "fail"
    assert gates["external_data_connector_attestation_verified"]["status"] == "fail"
    assert gates["external_data_connector_attestation_verified"]["code"] == (
        "external_data_connector_attestation_missing"
    )
    assert gates["external_data_connector_attestation_verified"]["blocking"] is True
    assert any(
        failure["gate"] == "external_data_connector_attestation_verified"
        and failure["code"] == "external_data_connector_attestation_missing"
        for failure in scorecard["blocking_quality_failures"]
    )


def test_runtime_quality_scorecard_fails_completed_job_without_fabric_trace() -> None:
    quality_evidence = normalize_quality_evidence(
        {
            key: value
            for key, value in _complete_quality_evidence().items()
            if key != "fabric_retrieval_trace"
        },
        canary_kind="production",
    )

    scorecard = build_quality_scorecard(
        canary_kind="production",
        job_id="job-quality",
        run_id="R_quality",
        execution_status="completed",
        job_payload=_complete_job_payload(),
        run_payload=None,
        provider_preflight={"status": "passed"},
        quality_evidence=quality_evidence,
    )

    gates = {gate["name"]: gate for gate in scorecard["quality_gates"]}
    assert scorecard["quality_status"] == "fail"
    assert scorecard["stage_scores"]["fabric"] == 0.0
    assert gates["fabric_retrieval_trace_present"]["status"] == "fail"
    assert any(
        failure["gate"] == "fabric_retrieval_trace_present"
        for failure in scorecard["blocking_quality_failures"]
    )
    assert scorecard["approval_state"] == "quality_failed"
    assert scorecard["approval_eligibility"]["eligible"] is False
    assert "fabric_retrieval_trace_present" in scorecard["approval_eligibility"]["reasons"]


def test_unknown_schema_only_report_cannot_pass_serious_scorecard_gate() -> None:
    raw_evidence = _complete_quality_evidence()
    raw_evidence["causal_statistical_validity"] = {
        "schema_version": "policyos.unregistered_quality_report.v99",
        "status": "pass",
    }
    quality_evidence = normalize_quality_evidence(raw_evidence, canary_kind="production")

    scorecard = build_quality_scorecard(
        canary_kind="production",
        job_id="job-quality",
        run_id="R_quality",
        execution_status="completed",
        job_payload=_complete_job_payload(),
        run_payload=None,
        provider_preflight={"status": "passed"},
        quality_evidence=quality_evidence,
    )

    gates = {gate["name"]: gate for gate in scorecard["quality_gates"]}
    assert scorecard["quality_status"] == "fail"
    assert gates["causal_statistical_validity_present"]["status"] == "fail"
    assert gates["causal_statistical_validity_present"]["code"] == "hds_schema_incompatible"
    assert any(
        failure["gate"] == "causal_statistical_validity_present"
        and failure["code"] == "hds_schema_incompatible"
        for failure in scorecard["blocking_quality_failures"]
    )


@pytest.mark.parametrize("status", ["present", "completed"])
def test_serious_scorecard_rejects_pass_shaped_report_status_without_authority_status(
    status: str,
) -> None:
    raw_evidence = _complete_quality_evidence()
    raw_evidence["replay_manifest"]["status"] = status
    quality_evidence = normalize_quality_evidence(raw_evidence, canary_kind="production")

    scorecard = build_quality_scorecard(
        canary_kind="production",
        job_id="job-quality",
        run_id="R_quality",
        execution_status="completed",
        job_payload=_complete_job_payload(),
        run_payload=None,
        provider_preflight={"status": "passed"},
        quality_evidence=quality_evidence,
    )

    gates = {gate["name"]: gate for gate in scorecard["quality_gates"]}
    assert scorecard["quality_status"] == "fail"
    assert gates["replay_manifest_present"]["status"] == "fail"
    assert gates["replay_manifest_present"]["code"] == "hds_unknown_provenance"
    assert "hds_unknown_provenance" in _blocking_codes(scorecard)


def test_serious_scorecard_rejects_bundle_generated_runtime_looking_refs(tmp_path: Path) -> None:
    report_payload = copy.deepcopy(_complete_quality_evidence()["policy_grounding_matrix"])
    assert isinstance(report_payload, dict)
    store, result, raw_evidence, job_payload = _scorecard_inputs_with_persisted_report(
        tmp_path,
        report_key="policy_grounding_matrix",
        run_suffix="scorecard-packaging-role",
        report_payload=report_payload,
        authority_role="packaging_only",
    )
    quality_evidence = raw_evidence

    scorecard = build_quality_scorecard(
        canary_kind="production",
        job_id=result.identity_context.job_id,
        run_id=result.identity_context.run_id,
        execution_status="completed",
        job_payload=job_payload,
        run_payload=None,
        provider_preflight={"status": "passed"},
        quality_evidence=quality_evidence,
        artifact_store=store,
    )

    assert scorecard["quality_status"] == "fail"
    assert "hds_projection_used_as_authority" in _blocking_codes(scorecard)
    assert store.verify(result.cas_ref).ok
    assert str(result.cas_ref.artifact_id) in {
        str(failure.get("first_failing_artifact_ref"))
        for failure in scorecard["blocking_quality_failures"]
        if isinstance(failure, dict)
    }


def test_serious_scorecard_rejects_redacted_derived_authority_envelope(tmp_path: Path) -> None:
    report_payload = copy.deepcopy(_complete_quality_evidence()["policy_grounding_matrix"])
    assert isinstance(report_payload, dict)
    store, result, raw_evidence, job_payload = _scorecard_inputs_with_persisted_report(
        tmp_path,
        report_key="policy_grounding_matrix",
        run_suffix="scorecard-redacted-role",
        report_payload=report_payload,
        authority_role="runtime_blocker",
        evidence_class="redacted_derived",
    )
    quality_evidence = raw_evidence

    scorecard = build_quality_scorecard(
        canary_kind="production",
        job_id=result.identity_context.job_id,
        run_id=result.identity_context.run_id,
        execution_status="completed",
        job_payload=job_payload,
        run_payload=None,
        provider_preflight={"status": "passed"},
        quality_evidence=quality_evidence,
        artifact_store=store,
    )

    assert scorecard["quality_status"] == "fail"
    assert "hds_projection_used_as_authority" in _blocking_codes(scorecard)
    assert store.verify(result.cas_ref).ok
    assert str(result.cas_ref.artifact_id) in {
        str(failure.get("first_failing_artifact_ref"))
        for failure in scorecard["blocking_quality_failures"]
        if isinstance(failure, dict)
    }


def test_serious_scorecard_requires_owner_established_same_input_closure(
    tmp_path: Path,
) -> None:
    report_payload = copy.deepcopy(_complete_quality_evidence()["policy_grounding_matrix"])
    assert isinstance(report_payload, dict)
    store, result, raw_evidence, job_payload = _scorecard_inputs_with_persisted_report(
        tmp_path,
        report_key="policy_grounding_matrix",
        run_suffix="scorecard-closure-owner",
        report_payload=report_payload,
        authority_role="producer_authority",
    )
    quality_evidence = raw_evidence

    scorecard = build_quality_scorecard(
        canary_kind="production",
        job_id=result.identity_context.job_id,
        run_id=result.identity_context.run_id,
        execution_status="completed",
        job_payload=job_payload,
        run_payload=None,
        provider_preflight={"status": "passed"},
        quality_evidence=quality_evidence,
        artifact_store=store,
    )

    assert scorecard["quality_status"] == "fail"
    assert "same_input_closure_owner_not_established" in _blocking_codes(scorecard)


def test_serious_scorecard_verifies_effective_mode_ledger_before_gate_scoring() -> None:
    quality_evidence = normalize_quality_evidence(
        _complete_quality_evidence(),
        canary_kind="production",
    )
    job_payload = _complete_job_payload()
    details = job_payload["progress"]["details"]  # type: ignore[index]
    assert isinstance(details, dict)
    details["effective_mode_ledger"] = {
        "requested_execution_profile": "production",
        "effective_execution_profile": "production",
        "requested_canary_kind": "production",
        "effective_canary_kind": "production",
        "requested_matrix_lane_id": "production-live",
        "effective_matrix_lane_id": "production-live",
        "requested_provider_mode": "live",
        "effective_provider_mode": "simulated",
        "requested_llm_simulation_mode": "disabled",
        "effective_llm_simulation_mode": "enabled",
        "requested_fixture_identity": None,
        "effective_fixture_identity": None,
        "requested_mock_fallback_allowed": False,
        "effective_mock_fallback_allowed": False,
        "requested_mock_fallback_used": False,
        "effective_mock_fallback_used": False,
        "requested_data_mode": "production",
        "effective_data_mode": "production",
        "requested_state_store_backend": "runtime_control_plane_postgres",
        "effective_state_store_backend": "runtime_control_plane_postgres",
        "requested_local_control_waiver": None,
        "effective_local_control_waiver": None,
        "requested_scorecard_warn_policy": "fail_serious",
        "effective_scorecard_warn_policy": "fail_serious",
        "requested_evidence_overlay_mode": "disabled",
        "effective_evidence_overlay_mode": "disabled",
        "requested_signed_exception_ref": None,
        "effective_signed_exception_ref": None,
        "requested_quarantine_status": "none",
        "effective_quarantine_status": "none",
    }

    scorecard = build_quality_scorecard(
        canary_kind="production",
        job_id="job-quality",
        run_id="R_quality",
        execution_status="completed",
        job_payload=job_payload,
        run_payload=None,
        provider_preflight={"status": "passed"},
        quality_evidence=quality_evidence,
    )

    assert scorecard["quality_status"] == "fail"
    assert "hds_disallowed_mode" in _blocking_codes(scorecard)


def test_serious_scorecard_blocks_declared_source_truth_conflicts() -> None:
    raw_evidence = _complete_quality_evidence()
    raw_evidence["source_truth_conflicts"] = [
        {
            "field_family": "runtime_refs",
            "failure_code": "hds_runtime_ref_authority_conflict",
            "lost_fields": ["runtime_refs"],
            "next_diagnostic_command": (
                "uv run pytest tests/unit/runtime/quality/test_source_truth_lattice.py -q"
            ),
        }
    ]
    quality_evidence = normalize_quality_evidence(raw_evidence, canary_kind="production")

    scorecard = build_quality_scorecard(
        canary_kind="production",
        job_id="job-quality",
        run_id="R_quality",
        execution_status="completed",
        job_payload=_complete_job_payload(),
        run_payload=None,
        provider_preflight={"status": "passed"},
        quality_evidence=quality_evidence,
    )

    assert scorecard["quality_status"] == "fail"
    assert "hds_source_truth_conflict" in _blocking_codes(scorecard)


def test_pql_014_code_presence_cannot_satisfy_published_lifecycle_scope() -> None:
    raw_evidence = _complete_quality_evidence()
    for report_key in (
        "continuous_governance_stale",
        "continuous_governance_reissue",
        "continuous_governance_supersede",
        "continuous_governance_withdraw",
    ):
        raw_evidence.pop(report_key, None)
    raw_evidence["published_decision_lifecycle"] = {
        "in_scope": True,
        "code_presence": {
            "modules": [
                "src/polisyos/scientist/governance/continuous/monitors.py",
                "src/polisyos/scientist/governance/continuous/reissue.py",
            ],
            "tests": [
                "tests/unit/scientist/governance/continuous/test_monitors.py",
                "tests/unit/scientist/governance/continuous/test_reissue.py",
            ],
        },
    }
    quality_evidence = normalize_quality_evidence(raw_evidence, canary_kind="production")
    job_payload = _complete_job_payload_missing_runtime_refs(
        "continuous_governance_stale_report_ref",
        "continuous_governance_reissue_report_ref",
        "continuous_governance_supersede_report_ref",
        "continuous_governance_withdraw_report_ref",
    )
    details = job_payload["progress"]["details"]  # type: ignore[index]
    assert isinstance(details, dict)
    details["diagnostic_events"] = [
        event
        for event in details["diagnostic_events"]
        if isinstance(event, dict)
        and not str(event.get("event_name") or "").startswith("continuous_governance_")
    ]

    scorecard = build_quality_scorecard(
        canary_kind="production",
        job_id="job-quality",
        run_id="R_quality",
        execution_status="completed",
        job_payload=job_payload,
        run_payload=None,
        provider_preflight={"status": "passed"},
        quality_evidence=quality_evidence,
    )

    gates = {gate["name"]: gate for gate in scorecard["quality_gates"]}
    expected = {
        "continuous_governance_stale_report_present": "hds_runtime_ref_missing",
        "continuous_governance_reissue_report_present": "hds_runtime_ref_missing",
        "continuous_governance_supersede_report_present": "hds_runtime_ref_missing",
        "continuous_governance_withdraw_report_present": "hds_runtime_ref_missing",
    }

    assert scorecard["quality_status"] == "fail"
    assert gates["scientist_workflow_report_passed"]["status"] == "pass"
    for gate_name, expected_code in expected.items():
        assert gates[gate_name]["status"] == "fail"
        assert gates[gate_name]["code"] == expected_code
    assert {
        failure["code"]
        for failure in scorecard["blocking_quality_failures"]
        if failure["gate"] in expected
    } == set(expected.values())


def test_runtime_quality_scorecard_distinguishes_failed_execution_from_quality() -> None:
    quality_evidence = normalize_quality_evidence(
        _complete_quality_evidence(),
        canary_kind="production",
    )

    scorecard = build_quality_scorecard(
        canary_kind="production",
        job_id="job-quality",
        run_id="R_quality",
        execution_status="failed",
        job_payload=_complete_job_payload(),
        run_payload=None,
        provider_preflight={"status": "passed"},
        quality_evidence=quality_evidence,
    )

    assert scorecard["quality_status"] == "fail"
    assert scorecard["approval_state"] == "execution_failed"
    assert scorecard["approval_eligibility"]["eligible"] is False
    assert scorecard["approval_eligibility"]["reasons"] == ["execution_not_completed"]


def test_scorecard_refuses_assumption_name_without_validation() -> None:
    evidence = _complete_quality_evidence()
    report = evidence["foundry_method_report"]
    assert isinstance(report, dict)
    method = report["selected_methods"][0]
    assert method["assumptions"] == ["parallel_trends"]
    del method["runtime_assumption_gates"]

    scorecard = build_quality_scorecard(
        canary_kind="staging",
        job_id="job-quality",
        run_id="R_quality",
        execution_status="completed",
        job_payload=_complete_job_payload(),
        run_payload=None,
        provider_preflight={"status": "passed"},
        quality_evidence=normalize_quality_evidence(evidence, canary_kind="staging"),
    )
    failures = {item["gate"]: item["code"] for item in scorecard["blocking_quality_failures"]}
    assert failures["foundry_method_evidence_present"] == "method_assumption_gate_not_established"
    assert scorecard["quality_status"] == "fail"
    assert scorecard["approval_eligibility"]["eligible"] is False


def test_runtime_quality_scorecard_distinguishes_quality_warning_state() -> None:
    quality_evidence = normalize_quality_evidence(
        _complete_quality_evidence(),
        canary_kind="staging",
    )

    scorecard = build_quality_scorecard(
        canary_kind="staging",
        job_id="job-quality",
        run_id="R_quality",
        execution_status="completed",
        job_payload=_complete_job_payload(),
        run_payload=None,
        provider_preflight=None,
        quality_evidence=quality_evidence,
    )

    assert scorecard["quality_status"] == "warn"
    assert scorecard["approval_state"] == "quality_warn"
    assert scorecard["approval_eligibility"]["eligible"] is False
    assert len(scorecard["warnings"]) == 1
    warning = scorecard["warnings"][0]
    assert {
        "gate": warning["gate"],
        "code": warning["code"],
        "layer": warning["layer"],
        "phase": warning["phase"],
        "message": warning["message"],
        "evidence_ref": warning["evidence_ref"],
        "next_action": warning["next_action"],
        "owner": warning["owner"],
        "lifecycle_status": warning["lifecycle_status"],
        "closeout_effect": warning["closeout_effect"],
        "accepted_deficit_policy": warning["accepted_deficit_policy"],
    } == {
        "gate": "provider_preflight_recorded",
        "code": "provider_preflight_missing",
        "layer": "llm_gateway",
        "phase": "provider_preflight",
        "message": "Provider preflight evidence is missing.",
        "evidence_ref": None,
        "next_action": "Record provider preflight evidence before long real LLM runs.",
        "owner": "team-runtime-ops",
        "lifecycle_status": "active",
        "closeout_effect": "advisory_until_ttl_or_serious_closeout",
        "accepted_deficit_policy": "owner_review_required",
    }
    assert warning["ttl_seconds"] > 0
    assert warning["ttl_expires_at"] > warning["first_observed_at"]
    assert scorecard["soft_gate_telemetry"]["warning_lifecycle"][0] == warning
    assert (
        scorecard["soft_gate_telemetry"]["complexity_budget_telemetry"]["input_source"]
        == "runtime_telemetry"
    )


def test_runtime_quality_scorecard_requires_override_for_performance_budget_failure() -> None:
    raw_quality_evidence = complete_quality_evidence()
    normative = raw_quality_evidence["normative_evidence"]
    normative["candidate_norms"] = [
        {
            **normative["candidate_norms"][0],
            "trust_tier": "search_candidate",
            "legal_relation_refusal": {
                "code": "legal_source_relation_verification_not_established",
                "status": "verification_missing",
            },
        }
    ]
    normative.pop("selected_norms", None)
    normative.pop("applied_norms", None)
    normative.pop("competence", None)
    normative["recommendation_claims"] = []
    for claim in raw_quality_evidence["policy_grounding_matrix"]["claims"]:
        claim["norm_refs"] = []
    quality_evidence = normalize_quality_evidence(
        raw_quality_evidence,
        canary_kind="production",
    )
    job_payload = complete_job_payload(
        details={
            "run_performance_summary": {
                "schema_version": "1.0",
                "phase_budgets": [
                    {
                        "phase": "llm.total",
                        "duration_ms": 65000,
                        "budget_ms": 60000,
                        "status": "over_budget",
                    },
                    {
                        "phase": "nl_step.extract_data_needs",
                        "sample_count": 2,
                        "measured_sample_count": 1,
                        "budget_ms": 30000,
                        "status": "unknown",
                    },
                ],
                "budget_summary": {"over_budget_count": 1},
            }
        }
    )
    isolated_state, isolated_eligibility = scorecard_module._approval_readiness(
        canary_kind="production",
        execution_status="completed",
        quality_status="pass",
        performance_status="fail",
        blocking_quality_failures=[],
        warnings=[],
        override_evidence={"accepted": False},
    )
    assert isolated_state == "override_required"
    assert isolated_eligibility["requires_override"] is True
    assert isolated_eligibility["missing_override"] is True
    assert isolated_eligibility["reasons"] == ["performance_budget_failed"]

    scorecard = build_quality_scorecard(
        canary_kind="production",
        job_id="job-hds-red-control",
        run_id="R_hds_red_control",
        execution_status="completed",
        job_payload=job_payload,
        run_payload=None,
        provider_preflight={"status": "passed"},
        quality_evidence=quality_evidence,
    )

    assert scorecard["quality_status"] == "fail"
    assert "phase_barrier_owner_scope_not_established" in _blocking_codes(scorecard)
    assert scorecard["performance_status"] == "fail"
    assert scorecard["approval_state"] == "quality_failed"
    assert scorecard["approval_eligibility"]["eligible"] is False
    assert scorecard["approval_eligibility"]["requires_override"] is True
    assert scorecard["approval_eligibility"]["missing_override"] is True
    assert (
        "phase_barrier_owner_scope_not_established" in scorecard["approval_eligibility"]["reasons"]
    )


def test_runtime_quality_scorecard_marks_incomplete_performance_samples_missing() -> None:
    quality_evidence = normalize_quality_evidence(
        complete_quality_evidence(),
        canary_kind="production",
    )
    incomplete_summary = {
        "schema_version": "1.0",
        "phase_budgets": [
            {
                "phase": "llm.total",
                "sample_count": 2,
                "measured_sample_count": 1,
                "budget_ms": 60000,
                "status": "unknown",
            }
        ],
        "budget_summary": {"over_budget_count": 0},
    }
    job_payload = complete_job_payload(details={"run_performance_summary": incomplete_summary})

    scorecard = build_quality_scorecard(
        canary_kind="production",
        job_id="job-incomplete-performance",
        run_id="R_incomplete_performance",
        execution_status="completed",
        job_payload=job_payload,
        run_payload=None,
        provider_preflight={"status": "passed"},
        quality_evidence=quality_evidence,
    )

    assert scorecard["performance_status"] == "missing"
    assert scorecard["approval_eligibility"]["performance_status"] == "missing"
    missing_state, missing_eligibility = scorecard_module._approval_readiness(
        canary_kind="production",
        execution_status="completed",
        quality_status="pass",
        performance_status=scorecard["performance_status"],
        blocking_quality_failures=[],
        warnings=[],
        override_evidence={"accepted": False},
    )
    assert missing_state == "override_required"
    assert missing_eligibility["reasons"] == ["performance_evidence_missing"]

    job_payload["progress"]["details"]["run_performance_summary"] = {
        "schema_version": "1.0",
        "phase_budgets": [
            {
                "phase": "nl_step.unbudgeted_phase",
                "sample_count": 1,
                "measured_sample_count": 1,
                "budget_ms": None,
                "status": "unknown",
            }
        ],
        "budget_summary": {"over_budget_count": 0},
    }
    complete_scorecard = build_quality_scorecard(
        canary_kind="production",
        job_id="job-complete-unbudgeted-performance",
        run_id="R_complete_unbudgeted_performance",
        execution_status="completed",
        job_payload=job_payload,
        run_payload=None,
        provider_preflight={"status": "passed"},
        quality_evidence=quality_evidence,
    )

    assert complete_scorecard["performance_status"] == "pass"


def test_runtime_quality_scorecard_preserves_selected_canary_performance_precedence() -> None:
    quality_evidence = normalize_quality_evidence(
        complete_quality_evidence(),
        canary_kind="production",
    )
    job_payload = complete_job_payload(
        details={
            # Historical v1 input exercises precedence without granting v2 authority.
            "canary_performance_budget": {
                "schema_version": "policyos.canary_performance_budget.v1",
                "status": "pass",
                "phase_budgets": [
                    {
                        "phase": "cas.round_trip_p95",
                        "sample_count": 4,
                        "status": "pass",
                        "observed_duration_ms": 1,
                    }
                ],
                "budget_summary": {"over_budget_count": 0},
            },
            "run_performance_summary": {
                "schema_version": "1.0",
                "phase_budgets": [
                    {
                        "phase": "llm.total",
                        "sample_count": 2,
                        "measured_sample_count": 1,
                        "budget_ms": 60000,
                        "status": "unknown",
                    }
                ],
                "budget_summary": {"over_budget_count": 0},
            },
        }
    )

    scorecard = build_quality_scorecard(
        canary_kind="production",
        job_id="job-selected-canary-performance",
        run_id="R_selected_canary_performance",
        execution_status="completed",
        job_payload=job_payload,
        run_payload=None,
        provider_preflight={"status": "passed"},
        quality_evidence=quality_evidence,
    )

    assert scorecard["performance_status"] == "pass"


def test_runtime_quality_scorecard_keeps_raw_override_markers_candidate_only() -> None:
    performance_failure = {
        "schema_version": "1.0",
        "phase_budgets": [
            {
                "phase": "llm.total",
                "duration_ms": 65000,
                "budget_ms": 60000,
                "status": "over_budget",
            }
        ],
        "budget_summary": {"over_budget_count": 1},
    }
    raw_markers = {
        "status": "overridden",
        "review_status": "approved",
        "human_review_status": "signed",
        "action": "override",
        "decision_ref": "cas://candidate-only/decision",
        "human_review_decision_ref": "cas://candidate-only/human-decision",
        "reviewer_decision_ref": "cas://candidate-only/reviewer-decision",
        "packet_ref": "cas://candidate-only/packet",
        "human_review_packet_ref": "cas://candidate-only/human-packet",
        "review_packet_ref": "cas://candidate-only/review-packet",
        "signed": True,
        "signature": "unverified-signature-bytes",
        "signature_ref": "signature://candidate-only/signature",
        "reviewer_signatures": [{"signature": "unverified"}],
        "reviewer_id": "reviewer@example.com",
        "rationale": "contains private deliberation",
        "api_key": "sk-secret",
    }

    def build_scorecard(
        *,
        payload_target: str,
        container_key: str | None = None,
        top_level_aliases: bool = False,
    ) -> dict[str, object]:
        job_payload = _complete_job_payload()
        job_payload["progress"]["details"]["run_performance_summary"] = copy.deepcopy(
            performance_failure
        )
        run_payload = None
        target_payload = job_payload
        if payload_target == "run":
            run_payload = {
                "progress": {
                    "details": {"run_performance_summary": copy.deepcopy(performance_failure)}
                }
            }
            target_payload = run_payload
        if top_level_aliases:
            target_payload["progress"]["details"].update(
                {
                    "human_review_status": "overridden",
                    "review_status": "approved",
                    "human_review_decision_ref": "cas://candidate-only/human-decision",
                    "reviewer_decision_ref": "cas://candidate-only/reviewer-decision",
                    "human_review_packet_ref": "cas://candidate-only/human-packet",
                    "review_packet_ref": "cas://candidate-only/review-packet",
                }
            )
        elif container_key is not None:
            target_payload["progress"]["details"][container_key] = copy.deepcopy(raw_markers)

        return build_quality_scorecard(
            canary_kind="production",
            job_id="job-quality",
            run_id="R_quality",
            execution_status="completed",
            job_payload=job_payload,
            run_payload=run_payload,
            provider_preflight={"status": "passed"},
            quality_evidence=normalize_quality_evidence(
                copy.deepcopy(_complete_quality_evidence()),
                canary_kind="production",
            ),
        )

    absent_scorecard = build_scorecard(payload_target="job")
    absent_packet = build_production_approval_packet(scorecard=absent_scorecard)
    raw_cases = [
        (payload_target, container_key, False)
        for payload_target in ("job", "run")
        for container_key in (
            "quality_override",
            "approval_override",
            "governance_override",
            "override_evidence",
            "human_review",
        )
    ]
    raw_cases.extend((payload_target, None, True) for payload_target in ("job", "run"))

    for payload_target, container_key, top_level_aliases in raw_cases:
        scorecard = build_scorecard(
            payload_target=payload_target,
            container_key=container_key,
            top_level_aliases=top_level_aliases,
        )
        packet = build_production_approval_packet(scorecard=scorecard)

        assert scorecard["quality_status"] == absent_scorecard["quality_status"] == "fail"
        assert "phase_barrier_owner_scope_not_established" in _blocking_codes(scorecard)
        assert scorecard["performance_status"] == absent_scorecard["performance_status"] == "fail"
        assert scorecard["approval_state"] == absent_scorecard["approval_state"] == "quality_failed"
        assert scorecard["approval_eligibility"]["override_accepted"] is False
        assert scorecard["approval_eligibility"]["eligible"] is False
        assert scorecard["override_evidence"] == {
            "status": "candidate",
            "accepted": False,
        }
        assert packet.decision == absent_packet.decision == "blocked"
        assert packet.eligibility.eligible is absent_packet.eligibility.eligible is False
        assert packet.eligibility.performance_blocking is True
        assert packet.eligibility.reasons == absent_packet.eligibility.reasons
        rendered = str(scorecard["override_evidence"])
        assert "reviewer@example.com" not in rendered
        assert "private deliberation" not in rendered
        assert "sk-secret" not in rendered


@pytest.mark.parametrize(
    ("ref_key", "gate_name", "expected_code", "next_action_fragment"),
    RUNTIME_QUALITY_REF_CASES,
)
def test_runtime_quality_scorecard_fails_serious_completed_job_missing_runtime_quality_ref(
    ref_key: str,
    gate_name: str,
    expected_code: str,
    next_action_fragment: str,
) -> None:
    expected_code = "hds_runtime_ref_missing"
    quality_evidence = normalize_quality_evidence(
        _complete_quality_evidence(),
        canary_kind="production",
    )

    scorecard = build_quality_scorecard(
        canary_kind="production",
        job_id="job-quality",
        run_id="R_quality",
        execution_status="completed",
        job_payload=_complete_job_payload_missing_runtime_refs(ref_key),
        run_payload=None,
        provider_preflight={"status": "passed"},
        quality_evidence=quality_evidence,
    )

    gates = {gate["name"]: gate for gate in scorecard["quality_gates"]}
    assert scorecard["execution_status"] == "completed"
    assert scorecard["quality_status"] == "fail"
    assert gates[gate_name]["status"] == "fail"
    assert gates[gate_name]["code"] == expected_code
    assert gates[gate_name]["next_action"] is not None
    assert next_action_fragment in gates[gate_name]["next_action"]
    assert any(
        failure["gate"] == gate_name
        and failure["code"] == expected_code
        and next_action_fragment in str(failure["next_action"])
        for failure in scorecard["blocking_quality_failures"]
    )


@pytest.mark.parametrize("canary_kind", ["research", "governed", "production"])
def test_runtime_quality_scorecard_fails_closed_for_serious_profiles_missing_runtime_refs(
    canary_kind: str,
) -> None:
    missing_refs = tuple(ref_key for ref_key, *_ in RUNTIME_QUALITY_REF_CASES)
    quality_evidence = normalize_quality_evidence(
        _complete_quality_evidence(),
        canary_kind=canary_kind,
    )

    scorecard = build_quality_scorecard(
        canary_kind=canary_kind,
        job_id="job-quality",
        run_id="R_quality",
        execution_status="completed",
        job_payload=_complete_job_payload_missing_runtime_refs(*missing_refs),
        run_payload=None,
        provider_preflight={"status": "passed"},
        quality_evidence=quality_evidence,
    )

    gates = {gate["name"]: gate for gate in scorecard["quality_gates"]}
    expected_gate_names = {gate_name for _, gate_name, *_ in RUNTIME_QUALITY_REF_CASES}
    blocking_gate_names = {failure["gate"] for failure in scorecard["blocking_quality_failures"]}

    assert scorecard["execution_status"] == "completed"
    assert scorecard["quality_status"] == "fail"
    assert blocking_gate_names >= expected_gate_names
    for gate_name in expected_gate_names:
        assert gates[gate_name]["status"] == "fail"
        assert gates[gate_name]["blocking"] is True
        assert gates[gate_name]["next_action"]


def test_runtime_quality_scorecard_warns_for_explicitly_optional_dev_runtime_ref() -> None:
    job_payload = _complete_job_payload_missing_runtime_refs("conflict_check_ref")
    details = job_payload["progress"]["details"]  # type: ignore[index]
    assert isinstance(details, dict)
    details["optional_runtime_quality_refs"] = {
        "conflict_check_ref": "No active corpus is loaded for this local dev fixture."
    }
    quality_evidence = normalize_quality_evidence(
        _complete_quality_evidence(),
        canary_kind="dev",
    )

    scorecard = build_quality_scorecard(
        canary_kind="dev",
        job_id="job-quality-dev",
        run_id="R_quality_dev",
        execution_status="completed",
        job_payload=job_payload,
        run_payload=None,
        provider_preflight={"status": "passed"},
        quality_evidence=quality_evidence,
    )

    gates = {gate["name"]: gate for gate in scorecard["quality_gates"]}
    assert scorecard["execution_status"] == "completed"
    assert scorecard["quality_status"] == "warn"
    assert gates["conflict_check_present"]["status"] == "warn"
    assert gates["conflict_check_present"]["code"] == "conflict_check_ref_optional_missing"
    assert gates["conflict_check_present"]["blocking"] is False
    assert gates["conflict_check_present"]["next_action"]
    assert not any(
        failure["gate"] == "conflict_check_present"
        for failure in scorecard["blocking_quality_failures"]
    )


def test_runtime_quality_scorecard_downgrades_dev_fixture_data_quality_failures() -> None:
    quality_evidence = _complete_quality_evidence()
    quality_evidence["production_data_quality"] = {
        "schema_version": "policyos.runtime.production_data_quality.v1",
        "status": "fail",
        "issues": [
            {
                "code": "production_data_quality_missing",
                "severity": "fail",
                "status": "fail",
                "message": "Bundle datasets readiness is fixture-like: fixture.",
                "next_action": "Use a ready production bundle for serious runs.",
            }
        ],
    }
    normalized_evidence = normalize_quality_evidence(quality_evidence, canary_kind="dev")

    scorecard = build_quality_scorecard(
        canary_kind="dev",
        job_id="job-quality-dev",
        run_id="R_quality_dev",
        execution_status="completed",
        job_payload=_complete_job_payload(),
        run_payload=None,
        provider_preflight=None,
        quality_evidence=normalized_evidence,
    )

    gates = {gate["name"]: gate for gate in scorecard["quality_gates"]}
    assert scorecard["execution_status"] == "completed"
    assert scorecard["quality_status"] == "warn"
    assert gates["production_data_quality_present"]["status"] == "warn"
    assert gates["production_data_quality_present"]["blocking"] is False
    assert gates["production_data_quality_present"]["code"] == "production_data_quality_missing"
    assert not any(
        failure["gate"] == "production_data_quality_present"
        for failure in scorecard["blocking_quality_failures"]
    )


def test_scorecard_rejection_blocks_runtime_overlay_and_inline_report_fallback() -> None:
    quality_evidence = _complete_quality_evidence()
    quality_evidence["runtime_quality_refs"] = {
        "normative_applicability_report_ref": "bad\nnormative-ref",
        "security_assurance_report_ref": "bad\nsecurity-ref",
    }
    quality_evidence["security_assurance_report"] = {"status": "pass", "issues": []}
    job_payload = _complete_job_payload()
    details = job_payload["progress"]["details"]
    assert isinstance(details, dict)
    runtime_refs = details["runtime_quality_refs"]
    assert isinstance(runtime_refs, dict)
    runtime_refs["normative_applicability_report_ref"] = _sha("a")
    runtime_refs["security_assurance_report_ref"] = _sha("b")

    scorecard = build_quality_scorecard(
        canary_kind="dev",
        job_id="job-quality",
        run_id="R_quality",
        execution_status="completed",
        job_payload=job_payload,
        run_payload=None,
        provider_preflight={"status": "passed"},
        quality_evidence=quality_evidence,
    )

    assert "normative_applicability_report_ref" not in scorecard["evidence_refs"]
    assert "normative_evidence" not in scorecard["evidence_refs"]
    assert "security_assurance_report_ref" not in scorecard["evidence_refs"]
    assert "security_assurance_report" not in scorecard["evidence_refs"]
    assert not any(
        gate["code"] == "security_assurance_passed" and gate["status"] == "pass"
        for gate in scorecard["quality_gates"]
    )

    absent_scorecard = build_quality_scorecard(
        canary_kind="dev",
        job_id=None,
        run_id="R_absent_quality_ref",
        execution_status="completed",
        job_payload=None,
        run_payload=None,
        provider_preflight=None,
        quality_evidence={
            "normative_evidence": {"status": "pass"},
            "security_assurance_report": {"status": "pass", "issues": []},
        },
    )
    assert absent_scorecard["evidence_refs"]["normative_evidence"] == (
        "quality_evidence/normative_evidence.json"
    )
    assert absent_scorecard["evidence_refs"]["security_assurance_report_ref"] == (
        "quality_evidence/security_assurance_report.json"
    )


def test_scorecard_rejects_ambiguous_registry_roles_over_clean_sibling_overlay() -> None:
    ref_keys, body_ref_keys = quality_report_ref_intake_registry()
    registry_roles = set(body_ref_keys.values()) & set(ref_keys)
    report_roles = tuple(
        dict.fromkeys(
            role for role in QUALITY_REPORT_RUNTIME_REFS.values() if role in registry_roles
        )
    )
    assert len(report_roles) >= 2
    first_role, second_role = report_roles[:2]
    report_key_by_role = {
        role: next(
            report_key
            for report_key, mapped_role in QUALITY_REPORT_RUNTIME_REFS.items()
            if mapped_role == role
        )
        for role in (first_role, second_role)
    }
    clean_job = _complete_job_payload()
    clean_evidence = _complete_quality_evidence()
    for report_key in report_key_by_role.values():
        report = clean_evidence[report_key]
        assert isinstance(report, dict)
        report["status"] = "pass"
    clean_control = build_quality_scorecard(
        canary_kind="dev",
        job_id="job-ambiguous-role-control",
        run_id="R_ambiguous_role_control",
        execution_status="completed",
        job_payload=copy.deepcopy(clean_job),
        run_payload=None,
        provider_preflight={"status": "passed"},
        quality_evidence=copy.deepcopy(clean_evidence),
    )
    baseline_pass_roles = {
        role
        for role, report_key in report_key_by_role.items()
        if any(
            gate.get("status") == "pass"
            and gate.get("evidence_ref") == f"quality_evidence/{QUALITY_REPORT_FILES[report_key]}"
            for gate in clean_control["quality_gates"]
        )
    }
    assert baseline_pass_roles == {first_role, second_role}

    malformed = "bad\nambiguous-scorecard-role"
    clean_refs = {first_role: _sha("a"), second_role: _sha("b")}
    progress = clean_job.get("progress")
    assert isinstance(progress, dict)
    details = progress.get("details")
    assert isinstance(details, dict)
    runtime_refs = details.get("runtime_quality_refs")
    assert isinstance(runtime_refs, dict)
    runtime_refs.update(clean_refs)
    clean_evidence["runtime_quality_refs"] = clean_refs
    clean_evidence["ambiguous_role_candidate"] = {
        "name": report_key_by_role[first_role],
        "role": second_role,
        "ref": malformed,
    }

    scorecard = build_quality_scorecard(
        canary_kind="dev",
        job_id="job-ambiguous-role-candidate",
        run_id="R_ambiguous_role_candidate",
        execution_status="completed",
        job_payload=clean_job,
        run_payload=None,
        provider_preflight={"status": "passed"},
        quality_evidence=clean_evidence,
    )
    for role, report_key in report_key_by_role.items():
        filename = QUALITY_REPORT_FILES[report_key]
        assert role not in scorecard["evidence_refs"]
        assert report_key not in scorecard["evidence_refs"]
        assert not any(
            gate.get("status") == "pass"
            and gate.get("evidence_ref") == f"quality_evidence/{filename}"
            for gate in scorecard["quality_gates"]
        )


def test_scorecard_rejects_every_canonical_report_role_before_consumption() -> None:
    ref_keys, body_ref_keys = quality_report_ref_intake_registry()
    job_payload = _complete_job_payload()
    progress = job_payload.get("progress")
    assert isinstance(progress, dict)
    details = progress.get("details")
    assert isinstance(details, dict)
    valid_overlay = {key: _sha(chr(97 + index % 26)) for index, key in enumerate(ref_keys)}
    details["runtime_quality_refs"] = valid_overlay

    quality_evidence = _complete_quality_evidence()
    # This probe supplies malformed roles only; remove the valid report body so
    # no successful fixture can satisfy a rejected reference path.
    quality_evidence.pop("security_assurance_report", None)
    malformed_refs = {key: f"bad\nscorecard-role-{index}" for index, key in enumerate(ref_keys)}
    quality_evidence["runtime_quality_refs"] = malformed_refs
    malformed_values = set(malformed_refs.values())
    for index, (alias, _ref_key) in enumerate(sorted(body_ref_keys.items())):
        quality_evidence.setdefault(
            alias,
            {
                "status": "pass",
                "issues": [],
                "marker": f"scorecard-body-must-not-be-retained-{index}",
            },
        )
        name_ref = f"bad\nscorecard-name-{index}"
        role_ref = f"bad\nscorecard-hint-{index}"
        malformed_values.update((name_ref, role_ref))
        quality_evidence[f"named_report_{index}"] = {"name": alias, "ref": name_ref}
        quality_evidence[f"hinted_report_{index}"] = {
            "role": alias,
            "artifact_ref": role_ref,
        }

    scorecard = build_quality_scorecard(
        canary_kind="dev",
        job_id="job-canonical-report-registry",
        run_id="R_canonical_report_registry",
        execution_status="completed",
        job_payload=job_payload,
        run_payload=None,
        provider_preflight={"status": "passed"},
        quality_evidence=quality_evidence,
    )

    evidence_refs = scorecard["evidence_refs"]
    assert set(ref_keys).isdisjoint(evidence_refs)
    assert set(body_ref_keys).isdisjoint(evidence_refs)
    # Resolve the registry's aliases through its canonical runtime-ref map.
    # Data Forge snapshot binding has a separate typed gate and is not part of
    # the canonical report-body intake registry tested here.
    canonical_body_ref_keys = set(body_ref_keys.values())
    canonical_body_refs = {
        f"quality_evidence/{QUALITY_REPORT_FILES[report_key]}"
        for report_key, ref_key in QUALITY_REPORT_RUNTIME_REFS.items()
        if ref_key in canonical_body_ref_keys
    }
    assert not any(
        gate.get("status") == "pass" and gate.get("evidence_ref") in canonical_body_refs
        for gate in scorecard["quality_gates"]
    )
    assert not any(
        gate.get("code") == "security_assurance_passed" and gate.get("status") == "pass"
        for gate in scorecard["quality_gates"]
    )
    assert not any(
        gate.get("name") == "privacy_compliance_report_present" and gate.get("status") == "pass"
        for gate in scorecard["quality_gates"]
    )
    serialized = json.dumps(scorecard, sort_keys=True)
    assert all(value not in serialized for value in malformed_values)
    assert "scorecard-body-must-not-be-retained" not in serialized


def test_serious_scorecard_reports_candidate_scope_mismatch_before_latest_selection() -> None:
    raw_evidence = _complete_quality_evidence()
    quality_evidence = normalize_quality_evidence(raw_evidence, canary_kind="production")
    job_payload = _complete_job_payload()
    details = job_payload["progress"]["details"]  # type: ignore[index]
    assert isinstance(details, dict)
    details["phase_barrier_records"] = [
        PhaseBarrierRecord.pass_record(
            barrier_id=PhaseBarrierId.POLICY_INTENT_CANONICALIZATION,
            run_id="R_quality",
            tenant_id="tenant-foreign",
            profile="production",
            evidence_refs=(_sha("b"),),
        ).model_dump(mode="json")
    ]

    scorecard = build_quality_scorecard(
        canary_kind="production",
        job_id="job-quality",
        run_id="R_quality",
        execution_status="completed",
        job_payload=job_payload,
        run_payload=None,
        provider_preflight={"status": "passed"},
        quality_evidence=quality_evidence,
    )

    assert "phase_barrier_scope_mismatch" in _blocking_codes(scorecard)
    assert "phase_barrier_owner_scope_not_established" in _blocking_codes(scorecard)


def _fabric_trace_with_report_expectation(expected: list[str]) -> dict[str, object]:
    trace = copy.deepcopy(_complete_quality_evidence()["fabric_retrieval_trace"])
    assert isinstance(trace, dict)
    trace["expected_source_families"] = expected
    return trace


def test_scorecard_recomputes_selected_legal_version_limits_without_promotion() -> None:
    normalized = normalize_quality_evidence(
        {
            "normative_evidence": {
                "schema_version": "policyos.lex.normative_applicability_report.v1",
                "target_context": {
                    "jurisdiction": "UA",
                    "policy_domain": "wartime_msme_support",
                    "as_of": "2026-05-12",
                },
                "retrieval_status": "completed",
                "legal_corpus_snapshot": {"snapshot_ref": _sha("6")},
                "query_terms": ["credit eligibility"],
                "candidate_norms": [
                    {
                        "norm_id": "norm.ua.credit_eligibility",
                        "jurisdiction": "UA",
                        "policy_domain": "wartime_msme_support",
                        "effective_from": "2024-01-01",
                        "source_authority": "Verkhovna Rada",
                        "authority_level": "statute",
                    }
                ],
                "applied_norms": [
                    {
                        "norm_id": "norm.ua.credit_eligibility",
                        "jurisdiction": "UA",
                        "policy_domain": "wartime_msme_support",
                        "effective_from": "2024-01-01",
                        "source_authority": "Verkhovna Rada",
                        "authority_level": "statute",
                    }
                ],
                "recommendation_coverage": [
                    {
                        "claim_id": "rec-credit-eligibility",
                        "major": True,
                        "norm_refs": ["norm.ua.credit_eligibility"],
                    }
                ],
                "selected_doc_version_assessment": {
                    "status": "candidate_only",
                    "selection_denominator_status": "complete",
                    "selected_doc_versions": [
                        {
                            "norm_pack_id": "normpack-1",
                            "doc_source_id": "doc-source-1",
                            "doc_version_id": "doc-version-unknown",
                            "doc_meta_artifact_id": _sha("7"),
                            "selection_policy_id": "effective_range_v1",
                            "effective_from": "2024-01-01",
                            "effective_to": None,
                            "effective_to_status": "unknown",
                            "row_status": "candidate_only",
                            "limitation_codes": [],
                        }
                    ],
                },
            }
        },
        canary_kind="production",
    )["normative_evidence"]

    assessment = normalized["selected_doc_version_assessment"]
    assert assessment["status"] == "limited"
    assert assessment["selection_denominator_status"] == "not_established"
    assert assessment["selected_doc_versions"][0]["row_status"] == "limited"
    assert normalized["applied_norms"] == []
    assert normalized["selected_norm_refs"] == []
    assert normalized["status"] == "fail"


def test_scorecard_refuses_malformed_present_top_level_fabric_trace() -> None:
    """A malformed supplied trace is refused, while absent/null remains optional."""
    assert normalize_quality_evidence({}, canary_kind="production") == {}
    assert (
        normalize_quality_evidence({"fabric_retrieval_trace": None}, canary_kind="production")[
            "fabric_retrieval_trace"
        ]
        is None
    )
    with pytest.raises(ValueError, match="fabric_source_selection_report_must_be_mapping"):
        normalize_quality_evidence(
            {"fabric_retrieval_trace": "present-but-malformed"},
            canary_kind="production",
        )


def test_scorecard_preserves_report_expectation_when_outer_contract_is_absent_null_or_empty() -> (
    None
):
    """Missing or valid-empty external input cannot erase the report candidate expectation."""
    report_expectation = ["candidate-required-but-unmatched"]
    trace = _fabric_trace_with_report_expectation(report_expectation)

    for quality_evidence in (
        {"fabric_retrieval_trace": trace},
        {"fabric_retrieval_trace": trace, "golden_scenario_contract": None},
        {
            "fabric_retrieval_trace": trace,
            "golden_scenario_contract": {
                "expected_evidence_contract": {"admissible_data_source_families": []}
            },
        },
    ):
        normalized = normalize_quality_evidence(
            quality_evidence,
            canary_kind="production",
        )["fabric_retrieval_trace"]
        assert normalized["expected_source_families"] == report_expectation
        assert normalized["status"] == "fail"
        assert "selected_source_family_not_admissible" in {
            issue["code"] for issue in normalized["issues"]
        }


@pytest.mark.parametrize(
    "scenario_contract",
    [
        "not-a-map",
        {"expected_evidence_contract": "not-a-map"},
        {"expected_evidence_contract": {"admissible_data_source_families": "not-a-list"}},
        {
            "expected_evidence_contract": {
                "admissible_data_source_families": ["production_msme_panel", 17]
            }
        },
    ],
)
def test_scorecard_blocks_malformed_present_outer_family_expectation(
    scenario_contract: object,
) -> None:
    """Malformed external intent cannot fall back to matching report self-expectation."""
    normalized = normalize_quality_evidence(
        {
            "fabric_retrieval_trace": _fabric_trace_with_report_expectation(
                ["production_msme_panel"]
            ),
            "golden_scenario_contract": scenario_contract,
        },
        canary_kind="production",
    )["fabric_retrieval_trace"]

    assert normalized["expected_source_families"] == ["production_msme_panel"]
    assert normalized["status"] == "fail"
    assert "scenario_source_family_expectation_invalid" in {
        issue["code"] for issue in normalized["issues"]
    }


def test_scorecard_uses_nonempty_outer_scenario_expectation() -> None:
    """A supplied outer scenario contract remains the independent expectation."""
    trace = _fabric_trace_with_report_expectation(["candidate-other-family"])
    normalized = normalize_quality_evidence(
        {
            "fabric_retrieval_trace": trace,
            "golden_scenario_contract": {
                "expected_evidence_contract": {
                    "admissible_data_source_families": ["production_msme_panel"]
                }
            },
        },
        canary_kind="production",
    )["fabric_retrieval_trace"]

    assert normalized["expected_source_families"] == ["production_msme_panel"]
    assert "selected_source_family_not_admissible" not in {
        issue["code"] for issue in normalized["issues"]
    }
