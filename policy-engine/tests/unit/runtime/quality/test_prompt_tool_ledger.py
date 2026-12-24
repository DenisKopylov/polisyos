from __future__ import annotations

from datetime import UTC, datetime

import pytest

from polisyos.core.artifacts.manifest import ArtifactRef
from polisyos.core.artifacts.store import FileSystemCAS
from polisyos.core.canon import from_canonical_bytes
from polisyos.runtime.quality.prompt_tool_ledger import (
    SCHEMA_VERSION,
    PromptToolLedgerError,
    PromptToolParserAuthorityLedger,
    build_prompt_tool_ledger_from_model_variant,
    persist_prompt_tool_ledger,
    tool_call_record_from_result,
    validate_prompt_tool_parser_authority,
)
from polisyos.runtime.quality.report_registry import runtime_quality_report_owner_contract
from polisyos.runtime.quality.scorecard import _provider_model_quality_gate
from polisyos.scientist.agent.tools.registry import ToolCallResult
from polisyos.scientist.orchestration.llm.provider_quality import (
    DefaultProductionModelChoice,
    ProviderModelQualityObservation,
    build_provider_model_quality_ledger,
)
from tests._helpers.hds_quality import (
    authority_envelope_for,
    blocking_codes,
    complete_job_payload,
    complete_quality_evidence,
    scorecard_for,
    sha,
)


def test_tool_call_ledger_record_requires_and_preserves_persisted_refs() -> None:
    ref = ArtifactRef(
        artifact_id="sha256:" + "a" * 64,
        kind="scientist.tool_execution",
        media_type="application/json",
        manifest_profile_sha256="sha256:" + "b" * 64,
    )
    completed = ToolCallResult(
        tool_name="scholar_web_search",
        arguments={"query": "public evidence"},
        result={"count": 1},
        call_ref=ref,
        output_ref=ref,
        result_status="available",
        persistence_status="persisted",
    )

    record = tool_call_record_from_result(completed)

    assert record.status == "pass"
    assert record.call_ref == ref.model_dump_json(exclude_none=True)
    assert record.output_ref == ref.model_dump_json(exclude_none=True)


def test_tool_call_ledger_refusal_uses_its_event_and_blocks_missing_refs() -> None:
    ref = ArtifactRef(
        artifact_id="sha256:" + "c" * 64,
        kind="scientist.tool_execution",
        media_type="application/json",
    )
    refused = ToolCallResult(
        tool_name="unknown_tool",
        arguments={},
        error="unknown tool",
        error_type="unknown_tool",
        call_ref=ref,
        persistence_status="persisted",
    )

    record = tool_call_record_from_result(refused)
    assert record.status == "blocked"
    assert record.rejection_ref == ref.model_dump_json(exclude_none=True)
    with pytest.raises(PromptToolLedgerError, match="tool_execution_record_missing"):
        tool_call_record_from_result(
            ToolCallResult(
                tool_name="echo",
                arguments={},
                result="unpersisted",
            )
        )


def test_tool_call_ledger_keeps_empty_output_limited() -> None:
    ref = ArtifactRef(
        artifact_id="sha256:" + "d" * 64,
        kind="scientist.tool_execution",
        media_type="application/json",
    )
    empty = ToolCallResult(
        tool_name="scholar_web_search",
        arguments={"query": "absent evidence"},
        result=[],
        call_ref=ref,
        output_ref=ref,
        result_status="empty",
        persistence_status="persisted",
    )

    record = tool_call_record_from_result(empty)

    assert record.status == "fail"
    assert record.output_ref is not None
    assert record.rejection_ref == ref.model_dump_json(exclude_none=True)


def _authority_step() -> dict[str, object]:
    return {
        "step_id": "formalizer:variant-qwen:1",
        "step_kind": "formalizer",
        "authority_scopes": ["evidence", "claims", "scorecard", "approval"],
        "prompt": {
            "template_id": "scientist.formalizer",
            "template_version": "2026.05.15",
            "template_ref": sha("a"),
            "rendered_prompt_ref": sha("b"),
            "rendered_input_refs": [sha("c"), sha("d")],
            "template_variables_fingerprint": "sha256:" + "1" * 64,
        },
        "model_provider": {
            "provider": "gateway",
            "model": "Qwen/Qwen3-235B-A22B-Instruct-2507-FP8",
            "model_fingerprint": "qwen3-2026-05-15",
            "provider_config_ref": sha("e"),
            "temperature": 0.0,
            "max_tokens": 4096,
            "response_format": {"type": "json_object"},
        },
        "tool_allowlist": ["scholar_search"],
        "tool_schemas": [
            {
                "tool_name": "scholar_search",
                "schema_ref": sha("f"),
                "schema_fingerprint": "sha256:" + "2" * 64,
            }
        ],
        "tool_call_refs": [
            {
                "tool_name": "scholar_search",
                "call_ref": sha("3"),
                "output_ref": sha("4"),
                "status": "pass",
            }
        ],
        "output_refs": [sha("5")],
        "parser_contract": {
            "parser_id": "trinity_bundle_parser",
            "parser_version": "1.0",
            "contract_ref": sha("6"),
            "input_schema_ref": sha("7"),
            "output_schema_ref": sha("8"),
        },
        "validation_refs": [
            {
                "validator_id": "trinity_schema_validator",
                "status": "pass",
                "validation_ref": sha("9"),
            }
        ],
        "repair_decisions": [
            {
                "decision": "schema_healing_not_required",
                "status": "not_applicable",
                "reason": "Strict parser validation passed.",
                "fmea_annotation": {
                    "failure_mode": "parser_contract_repair",
                    "severity": 1,
                    "cause": "strict_parser_validation_passed",
                    "recommended_mitigation": (
                        "Keep strict parser validation and retain the no-repair "
                        "decision for audit replay."
                    ),
                    "residual_risk": "No residual repair risk observed for this step.",
                    "occurrence": 1,
                    "detectability": 1,
                    "owner": "team-runtime-ops",
                    "controls": ["strict parser validation"],
                    "evidence_ref": sha("9"),
                    "authority_effect": "advisory",
                },
            }
        ],
        "authority_handoff_refs": [
            {
                "scope": "claims",
                "handoff_ref": sha("0"),
                "consumer": "scientist.claim_ledger",
                "status": "pass",
            }
        ],
    }


def test_prompt_tool_ledger_persists_prompt_tool_parser_authority(tmp_path) -> None:
    ledger = PromptToolParserAuthorityLedger.model_validate(
        {
            "run_id": "R_prompt_tool",
            "job_id": "job-prompt-tool",
            "model_variant_id": "qwen_1",
            "steps": [_authority_step()],
        }
    )

    validation = validate_prompt_tool_parser_authority(ledger)
    assert validation.satisfied is True
    assert validation.missing_codes == ()
    assert ledger.steps[0].prompt.prompt_fingerprint.startswith("sha256:")

    store = FileSystemCAS(tmp_path / "cas")
    ref = persist_prompt_tool_ledger(ledger, store=store)
    payload = from_canonical_bytes(store.get_bytes(ref.artifact_id))

    assert payload["schema_version"] == SCHEMA_VERSION
    assert payload["steps"][0]["prompt"]["template_id"] == "scientist.formalizer"
    assert payload["steps"][0]["prompt"]["rendered_input_refs"] == [sha("c"), sha("d")]
    assert payload["steps"][0]["tool_allowlist"] == ["scholar_search"]
    assert payload["steps"][0]["tool_schemas"][0]["schema_fingerprint"] == ("sha256:" + "2" * 64)
    assert payload["steps"][0]["parser_contract"]["contract_ref"] == sha("6")
    assert payload["steps"][0]["validation_refs"][0]["validation_ref"] == sha("9")
    assert payload["steps"][0]["authority_handoff_refs"][0]["handoff_ref"] == sha("0")


def test_prompt_tool_ledger_records_system_confounded_findings() -> None:
    ledger = PromptToolParserAuthorityLedger.model_validate(
        {
            "run_id": "R_prompt_tool",
            "job_id": "job-prompt-tool",
            "model_variant_id": "qwen_1",
            "steps": [_authority_step()],
            "findings": [
                {
                    "code": "prompt_tool_failure_system_confounded",
                    "severity": "warn",
                    "failure_reason": (
                        "Prompt/tool validation failed while upstream evidence-spine "
                        "closure was already blocked."
                    ),
                    "step_id": "formalizer:variant-qwen:1",
                    "validator_ref": sha("9"),
                    "upstream_spine_blocker_refs": [
                        "quality_evidence/semantic_binding_ledger.json#/issues/0"
                    ],
                }
            ],
        }
    )

    assert ledger.summary["finding_count"] == 1
    assert ledger.findings[0].step_id == "formalizer:variant-qwen:1"
    assert ledger.findings[0].validator_ref == sha("9")
    assert ledger.summary["upstream_spine_blocker_refs"] == [
        "quality_evidence/semantic_binding_ledger.json#/issues/0"
    ]


def test_prompt_tool_ledger_annotations_repair_decisions_with_fmea() -> None:
    ledger = build_prompt_tool_ledger_from_model_variant(
        run_id="R_prompt_tool",
        job_id="job-prompt-tool",
        variant={
            "model_variant_id": "qwen_1",
            "provider": "gateway",
            "model": "qwen",
            "schema_healing_count": 1,
        },
        rendered_input_refs=[sha("a")],
        output_refs=[sha("b")],
        authority_handoff_refs=[sha("c")],
    )

    decision = ledger.steps[0].repair_decisions[0]
    assert decision.status == "applied"
    assert decision.fmea_annotation is not None
    assert decision.fmea_annotation.failure_mode == "parser_contract_repair"
    assert decision.fmea_annotation.risk_priority_number == 36
    assert decision.fmea_annotation.authority_effect == "accepted_mitigation"
    assert ledger.summary["repair_fmea_annotation_count"] == 1
    assert ledger.summary["repair_fmea_unannotated_count"] == 0


def test_supported_provider_receipt_cannot_satisfy_missing_prompt_tool_parser_authority() -> None:
    now = datetime.now(UTC)
    provider = "gateway"
    model_id = "Qwen/Qwen3-235B-A22B-Instruct-2507-FP8"
    model_fingerprint = "qwen-supported-receipt-fixture"
    provider_ledger = build_provider_model_quality_ledger(
        [
            ProviderModelQualityObservation(
                observation_id="prompt-ledger-isolation-observation",
                lane_id="prompt-ledger-isolation-lane",
                provider=provider,
                model_id=model_id,
                model_fingerprint=model_fingerprint,
                scenario_pack_id="prompt-ledger-isolation-pack",
                observed_at=now,
            )
        ],
        default_model_choices=[
            DefaultProductionModelChoice(
                provider=provider,
                model_id=model_id,
                model_fingerprint=model_fingerprint,
                usage="policy_drafting",
            )
        ],
        generated_at=now,
    )
    assert provider_ledger.summary["status"] == "pass"
    assert provider_ledger.default_model_reviews[0].action == "approve"
    provider_ledger_ref = provider_ledger.provider_model_quality_ledger_ref
    assert provider_ledger_ref is not None

    evidence = complete_quality_evidence()
    evidence.pop("prompt_tool_ledger", None)
    provider_report = provider_ledger.model_dump(mode="json")
    provider_owner = runtime_quality_report_owner_contract(
        "provider_model_quality_ledger", "provider_model_quality_ledger_ref"
    )
    assert provider_owner is not None
    provider_envelope = authority_envelope_for(
        report_key="provider_model_quality_ledger",
        ref_key="provider_model_quality_ledger_ref",
        ref_value=provider_ledger_ref,
    )
    provider_envelope.update(
        artifact_kind=provider_owner.artifact_kind,
        schema_name=provider_owner.schema_name,
        schema_version=provider_owner.schema_version,
        phase=provider_owner.phase,
        media_type=provider_owner.media_type,
        producer_component=provider_owner.producer_component,
        producer_version=provider_owner.producer_version,
    )
    provider_report["authority_envelope"] = provider_envelope
    evidence["provider_model_quality_ledger"] = provider_report
    job_payload = complete_job_payload()
    job_payload["progress"]["details"]["runtime_quality_refs"][
        "provider_model_quality_ledger_ref"
    ] = provider_ledger_ref

    provider_consumer_gate = _provider_model_quality_gate(
        canary_kind="production",
        job_payload=job_payload,
        run_payload=None,
        quality_evidence=evidence,
    )
    assert provider_consumer_gate is not None
    assert provider_consumer_gate["status"] == "pass"
    assert provider_consumer_gate["code"] == "provider_model_quality_ledger_passed"

    tampered_report = {
        **provider_report,
        "summary": {**provider_report["summary"], "status": "fail"},
    }
    tampered_evidence = {**evidence, "provider_model_quality_ledger": tampered_report}
    tampered_gate = _provider_model_quality_gate(
        canary_kind="production",
        job_payload=job_payload,
        run_payload=None,
        quality_evidence=tampered_evidence,
    )
    assert tampered_gate is not None
    assert tampered_gate["status"] == "fail"
    assert tampered_gate["code"] == "provider_model_quality_drift_failed"

    # Typed gap: verification_missing. No native provider-quality v2 closure owner
    # can turn this legacy closure into production authority.
    scorecard = scorecard_for(
        job_payload=job_payload,
        quality_evidence=evidence,
    )
    gates = {gate["name"]: gate for gate in scorecard["quality_gates"]}

    provider_gate = gates["provider_model_quality_ledger_passed"]
    assert provider_gate["status"] == "fail"
    assert provider_gate["code"] == "legacy_migration_legacy_used_as_authority"
    assert provider_gate["authority_failure_code"] == "same_input_closure_legacy_not_authoritative"
    assert gates["prompt_tool_parser_authority_ledger_present"]["status"] == "fail"
    assert (
        gates["prompt_tool_parser_authority_ledger_present"]["code"]
        == "prompt_tool_parser_authority_ledger_missing"
    )
    assert "legacy_migration_legacy_used_as_authority" in blocking_codes(scorecard)
    assert "prompt_tool_parser_authority_ledger_missing" in blocking_codes(scorecard)
