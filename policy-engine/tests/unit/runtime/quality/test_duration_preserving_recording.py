"""Preserve the historical capture and bind synthetic reviews to their subjects."""

from __future__ import annotations

import copy
import hashlib
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from polisyos.ir.governance.policy_spec import InterventionSpec
from polisyos.pdc import gy_content_hash
from polisyos.scientist.agent.formalizer import (
    FormalizerSchemaValidationError,
    _check_draft_interventions,
    _normalize_mechanism_params,
    create_mock_draft,
)
from tests._helpers.controlled_candidate_profile import _current_compiler_problem
from tests._helpers.generic_n4_served_replay import (
    _ORIGINAL_SECOND_CAPTURE_CONTENT_HASH,
    _ORIGINAL_SECOND_CAPTURE_RECORDING_ID,
    _bind_source_recorded_n4_retry_inputs,
    _duration_preserving_second_capture_recording,
    _replace_recording_response_payload,
    _reviewed_formalizer_payload_ref,
    _scoped_second_capture_recording,
    _synthetic_n5_explicit_scope_recording,
)
from tools.quality.validation import check_layer3_gy_design_generation_contract as n4_contract


def _source() -> dict:
    return next(
        item
        for item in n4_contract._load_recordings(Path(__file__).resolve().parents[4])
        if item.get("recording_id") == _ORIGINAL_SECOND_CAPTURE_RECORDING_ID
    )


def _check_first_intervention(recording: dict) -> None:
    draft_payload = json.loads(recording["responses"][0]["raw_response"])
    formalizer_payload = json.loads(recording["responses"][8]["raw_response"])
    raw_action = formalizer_payload["policy_spec"]["interventions"][0]
    action = InterventionSpec.model_validate(raw_action)
    action = action.model_copy(
        update={"params": _normalize_mechanism_params(action.kind, action.params)}
    )
    draft = create_mock_draft(interventions=[draft_payload["interventions"][0]])
    bundle = SimpleNamespace(policy_spec=SimpleNamespace(interventions=[action]))
    _check_draft_interventions(draft, bundle)


@pytest.mark.asyncio
@pytest.mark.parametrize("review", ["scoped", "historical", "wrong_bundle", "wrong_frame"])
async def test_scoped_capture_review_requires_both_replayed_subject_refs(
    monkeypatch: pytest.MonkeyPatch,
    review: str,
) -> None:
    from polisyos.runtime.quality.design_generation import (
        DesignGenerationOrganRun,
        N4CandidateProposalSource,
        generate_design_candidate_proposal_under_a,
    )
    from polisyos.scientist.agent.critic import _reviewed_bundle_ref

    source = _source()
    original = copy.deepcopy(source)
    recording = _scoped_second_capture_recording(source)
    problem = _current_compiler_problem(source)
    _bind_source_recorded_n4_retry_inputs(source, monkeypatch)
    (critic_index,) = (
        index
        for index, response in enumerate(recording["responses"])
        if response["role"] == "critic"
    )
    historical = source["responses"][critic_index]
    if review == "historical":
        recording["responses"][critic_index] = copy.deepcopy(historical)
    elif review != "scoped":
        field = {"wrong_bundle": "ir_ref", "wrong_frame": "problem_frame_ref"}[review]
        payload = json.loads(recording["responses"][critic_index]["raw_response"])
        stale_ref = json.loads(historical["raw_response"])[field]
        assert payload[field] != stale_ref
        payload[field] = stale_ref
        _replace_recording_response_payload(recording, response_index=critic_index, payload=payload)
    if review != "scoped":
        recording["recording_content_hash"] = gy_content_hash(
            {key: value for key, value in recording.items() if key != "recording_content_hash"}
        )
    n4_contract._validate_recording_fixture(recording)

    result = await generate_design_candidate_proposal_under_a(
        problem,
        model_id=recording["model_id"],
        llm_client=n4_contract.RecordedGenerationReplayClient(recording),
    )
    assert source == original
    if review == "scoped":
        assert isinstance(result, N4CandidateProposalSource), result.critique
        assert result.status == "candidate_limited"
        submitted_review = json.loads(recording["responses"][critic_index]["raw_response"])
        assert submitted_review["ir_ref"] == result.critique.ir_ref
        assert submitted_review["ir_ref"] == _reviewed_bundle_ref(result.trinity_bundle)
        assert submitted_review["problem_frame_ref"] == result.critique.problem_frame_ref
        assert submitted_review["problem_frame_ref"] == problem.design_problem_id
        assert result.critique.verdict == "NEEDS_REVISION"
        assert recording["fixture_authority"] == "candidate_only_not_external_evidence"
        assert recording["critic_provenance"] == "new_synthetic_review_not_historical_critique"
        assert (
            recording["responses"][critic_index]["raw_response_hash"]
            != historical["raw_response_hash"]
        )
        return

    assert isinstance(result, DesignGenerationOrganRun)
    assert result.result.status == "generation_unavailable"
    assert result.critique is not None
    assert result.critique.metadata["error"] == "critique_subject_mismatch"
    assert result.critique.metadata["generator_path"] == "degraded_mock_fallback"
    assert result.credal_reference is None


def test_duration_overlay_keeps_source_and_schedule_and_binds_its_own_hash() -> None:
    source = _source()
    before = copy.deepcopy(source)
    controlled = _duration_preserving_second_capture_recording(source)
    assert source == before
    assert source["recording_content_hash"] == _ORIGINAL_SECOND_CAPTURE_CONTENT_HASH
    exact_source_bytes = json.dumps(source, sort_keys=True, separators=(",", ":")).encode()
    assert hashlib.sha256(exact_source_bytes).hexdigest() == (
        "0a23b93728c2917c61ee7545f2c668c246bb5cc87de75ad29417f3b6a428cb77"
    )
    assert controlled["recording_source"] == "synthetic_duration_preserving_second_capture"
    assert controlled["derived_from_recording_id"] == source["recording_id"]
    assert controlled["derived_from_content_hash"] == source["recording_content_hash"]
    assert controlled["recording_id"] != source["recording_id"]
    assert controlled["recording_content_hash"] != source["recording_content_hash"]
    assert all(
        old == new
        for index, (old, new) in enumerate(
            zip(source["responses"], controlled["responses"], strict=True)
        )
        if index != 8
    )
    historic = json.loads(source["responses"][8]["raw_response"])
    synthetic = json.loads(controlled["responses"][8]["raw_response"])
    historic_action = historic["policy_spec"]["interventions"][0]
    synthetic_action = synthetic["policy_spec"]["interventions"][0]
    assert "duration_months" not in historic_action["params"]
    assert synthetic_action["params"].pop("duration_months") == 6
    assert historic_action["schedule"] == synthetic_action["schedule"]
    assert historic == synthetic
    n4_contract._validate_recording_fixture(controlled)
    altered = copy.deepcopy(controlled)
    altered["responses"][8]["raw_response"] += " "
    with pytest.raises(RuntimeError, match="raw_response_hash_mismatch"):
        n4_contract._validate_recording_fixture(altered)


def test_source_and_overlay_do_not_hide_unresolved_target_population() -> None:
    source = _source()
    with pytest.raises(FormalizerSchemaValidationError) as original:
        _check_first_intervention(source)
    assert original.value.field_errors == [
        {"path": "policy_spec.interventions[0].params.duration_months", "error": "draft_conflict"}
    ]
    controlled = _duration_preserving_second_capture_recording(source)
    with pytest.raises(FormalizerSchemaValidationError) as synthetic:
        _check_first_intervention(controlled)
    assert synthetic.value.field_errors == [
        {"path": "policy_spec.interventions[0].params.target_population", "error": "draft_conflict"}
    ]


def test_explicit_synthetic_scope_remains_distinct_and_reconciles_all_actions() -> None:
    source = _source()
    before = copy.deepcopy(source)
    controlled = _synthetic_n5_explicit_scope_recording(source)
    assert source == before
    assert controlled == _synthetic_n5_explicit_scope_recording(source)
    assert controlled["response"] == controlled["responses"][0]
    assert controlled["fixture_authority"] == "candidate_only_not_external_evidence"
    assert controlled["critic_provenance"] == "new_synthetic_review_not_historical_critique"
    assert len(controlled["synthetic_scope_assumptions"]) == 3
    assert all(
        item["correspondence_to_source"] == "not_established"
        for item in controlled["synthetic_scope_assumptions"]
    )
    assert all(
        item["synthetic_target"]["value"] in controlled["scope_disclosure"]
        for item in controlled["synthetic_scope_assumptions"]
    )
    draft_payload = json.loads(controlled["responses"][0]["raw_response"])
    formalizer_payload = json.loads(controlled["responses"][8]["raw_response"])
    critic_payload = json.loads(controlled["responses"][9]["raw_response"])
    assert critic_payload["ir_ref"] == _reviewed_formalizer_payload_ref(formalizer_payload)
    assert critic_payload["problem_frame_ref"] == draft_payload["problem_frame_ref"]
    assert draft_payload["problem_frame_ref"] == _current_compiler_problem(source).design_problem_id
    assert len(critic_payload["issues"]) == len(draft_payload["interventions"])
    assert controlled["scope_disclosure"] in draft_payload["narrative"]
    draft = create_mock_draft(interventions=draft_payload["interventions"])
    actions = [
        InterventionSpec.model_validate(raw)
        for raw in formalizer_payload["policy_spec"]["interventions"]
    ]
    actions = [
        action.model_copy(
            update={"params": _normalize_mechanism_params(action.kind, action.params)}
        )
        for action in actions
    ]
    bundle = SimpleNamespace(policy_spec=SimpleNamespace(interventions=actions))
    _check_draft_interventions(draft, bundle)
    historic = json.loads(source["responses"][8]["raw_response"])
    for old_action, new_action in zip(
        historic["policy_spec"]["interventions"], actions, strict=True
    ):
        assert old_action["schedule"] == new_action.schedule.model_dump(
            mode="json", exclude_none=True
        )
    assert actions[0].params["duration_months"] == 6
    actions[0] = actions[0].model_copy(
        update={"target": actions[0].target.model_copy(update={"value": "all"})}
    )
    with pytest.raises(FormalizerSchemaValidationError) as substituted:
        _check_draft_interventions(draft, bundle)
    assert substituted.value.field_errors == [
        {"path": "policy_spec.interventions[0].target", "error": "draft_conflict"}
    ]


@pytest.mark.asyncio
async def test_synthetic_critic_review_refuses_historical_or_changed_bundle() -> None:
    from polisyos.ir.kernel.metrics import build_production_metric_taxonomy
    from polisyos.ir.trinity import TrinityBundle
    from polisyos.scientist.agent.critic import LLMCriticAgent
    from polisyos.scientist.agent.formalizer import (
        _normalize_formalizer_payload_for_validation,
        _normalize_trinity_bundle_for_linker,
    )
    from polisyos.scientist.agent.protocols import ProblemFrame
    from polisyos.scientist.orchestration.llm.gateway_client import GatewayLLMResponse, GatewayUsage

    class FixedResponse:
        def __init__(self, payload: dict) -> None:
            self.payload = payload

        async def generate(self, **_kwargs: object) -> GatewayLLMResponse:
            return GatewayLLMResponse(
                content=json.dumps(self.payload), usage=GatewayUsage(), raw={}
            )

    source = _source()
    controlled = _synthetic_n5_explicit_scope_recording(source)
    formalizer_payload = json.loads(controlled["responses"][8]["raw_response"])
    normalized, _ = _normalize_formalizer_payload_for_validation(
        formalizer_payload,
        taxonomy=build_production_metric_taxonomy(),
        fail_unknown_metrics=False,
        schema_healing_mode="audit",
    )
    bundle = _normalize_trinity_bundle_for_linker(TrinityBundle.model_validate(normalized))
    critic_payload = json.loads(controlled["responses"][9]["raw_response"])
    frame = ProblemFrame(
        frame_id=critic_payload["problem_frame_ref"],
        domain="synthetic",
        problem_statement=controlled["scope_disclosure"],
    )
    report = await LLMCriticAgent(FixedResponse(critic_payload)).critique(bundle, frame)
    assert report.metadata["generator_path"] == "model_generated"
    assert report.ir_ref == critic_payload["ir_ref"]
    assert sum(issue.issue_id.startswith("synthetic-scope-") for issue in report.issues) == 3

    historical_critic = json.loads(source["responses"][9]["raw_response"])
    historical = await LLMCriticAgent(FixedResponse(historical_critic)).critique(bundle, frame)
    assert historical.metadata["error"] == "critique_subject_mismatch"
    assert historical.metadata["generator_path"] == "degraded_mock_fallback"

    changed = formalizer_payload["policy_spec"]["interventions"][0]["target"]
    changed["value"] = "different_synthetic_entity"
    tampered, _ = _normalize_formalizer_payload_for_validation(
        formalizer_payload,
        taxonomy=build_production_metric_taxonomy(),
        fail_unknown_metrics=False,
        schema_healing_mode="audit",
    )
    changed_bundle = _normalize_trinity_bundle_for_linker(TrinityBundle.model_validate(tampered))
    refused = await LLMCriticAgent(FixedResponse(critic_payload)).critique(changed_bundle, frame)
    assert refused.metadata["error"] == "critique_subject_mismatch"
    assert refused.metadata["generator_path"] == "degraded_mock_fallback"
