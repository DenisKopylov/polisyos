"""Controlled provider inputs traverse the real N4 owners, validation and HTTP."""

from __future__ import annotations

import asyncio
import copy
import gzip
import hashlib
import json
from pathlib import Path

import pytest

from polisyos.pdc import gy_content_hash
from polisyos.runtime.quality import design_generation
from polisyos.runtime.quality._n4_usage_capture import capture_call_usage
from polisyos.runtime.quality.design_generation import (
    DesignGenerationOrganRun,
    N4CandidateScenarioProposalRun,
    generate_design_candidate_scenario_proposal_under_a,
)
from polisyos.scientist.orchestration.llm.gateway_client import GatewayLLMClient
from tests._helpers.acquisition_chain import (
    controlled_served_wdi_generation_recording,
    load_served_wdi_generation_recording,
    synthetic_served_wdi_provider_profile,
)
from tests._helpers.controlled_candidate_profile import (
    ControlledCandidateGateway,
    SyntheticCandidateProviderProfile,
    _current_compiler_problem,
    synthetic_controlled_candidate_provider_profile,
)
from tests._helpers.generic_n4_served_replay import (
    _declared_fiscal_tax_problem,
    _n7_project_source_action_recording,
)


def test_controlled_gateway_environment_is_admitted_without_external_fallbacks(monkeypatch):
    from urllib.parse import urlparse

    from polisyos.scientist.orchestration.llm.factory import GatewayLLMConfig

    # The consumer uses from_env(), while the earlier factory tests supplied
    # an explicit config and therefore missed syntactically invalid fixture keys.
    monkeypatch.setenv("POLISYOS_LLM_FALLBACK_URLS", "http://unreachable.invalid/v1")
    with ControlledCandidateGateway() as gateway:
        for name, value in gateway.environment().items():
            monkeypatch.setenv(name, value)
        config = GatewayLLMConfig.from_env()
        assert config is not None
        assert config.base_url == gateway.base_url
        assert urlparse(config.base_url).hostname == "127.0.0.1"
        assert config.max_retries == 0
        assert not config.fallback_urls
        assert config.api_key == "sk-synthetic-local-fixture-key"
        monkeypatch.setenv("POLISYOS_LLM_GATEWAY_API_KEY", "synthetic-local-key")
        assert GatewayLLMConfig.from_env() is None


def _inputs(tmp_path):
    recording = load_served_wdi_generation_recording()
    problem = _declared_fiscal_tax_problem(_current_compiler_problem(recording))
    profile = synthetic_served_wdi_provider_profile(
        recording,
        problem=problem,
        evidence_root=tmp_path / "exchanges",
        preserve_captured_actions=True,
    )
    return recording, problem, profile


async def _run(gateway, problem, model):
    client = GatewayLLMClient(base_url=gateway.base_url, api_key="", model=model, max_retries=0)
    try:
        return await generate_design_candidate_scenario_proposal_under_a(
            problem,
            model_id=model,
            llm_client=client,
            repo_root=Path(__file__).resolve().parents[4],
        )
    finally:
        await client.aclose()


def test_explicit_profile_uses_real_n4_call_owners_and_preserves_deciding_exchange_bytes(tmp_path):
    from tests._helpers.controlled_candidate_profile import (
        _controlled_procurement_recording,
        synthetic_controlled_candidate_provider_profile,
    )

    recording = load_served_wdi_generation_recording()
    problem = _declared_fiscal_tax_problem(_current_compiler_problem(recording))
    controlled = _controlled_procurement_recording(
        recording,
        outcome_variable=problem.outcome_of_interest.target_variable,
        new_scope_review=True,
    )
    profile = synthetic_controlled_candidate_provider_profile(
        recording,
        controlled,
        problem=problem,
        evidence_root=tmp_path / "exchanges",
    )
    original = copy.deepcopy(recording)
    with ControlledCandidateGateway() as gateway:
        gateway.set_fixture(controlled, problem=problem, provider_profile=profile)
        gateway.admit_compiled_problem(problem)
        with capture_call_usage() as captured:
            result = asyncio.run(_run(gateway, problem, profile.model_id))
    assert isinstance(result, N4CandidateScenarioProposalRun), (
        (
            result.result.status,
            [(item.organ, item.reason) for item in result.result.degraded_artifacts],
        )
        if hasattr(result, "result")
        else ("unexpected N4 result type", type(result).__name__)
    )
    proposal = result.proposal
    assert {"draft", "formalizer", "critic"} <= {call.role_hint for call in proposal.llm_calls}
    assert all(call.status == "success" for call in proposal.llm_calls)
    assert tuple(call.call_index for call in proposal.llm_calls) == tuple(
        range(len(proposal.llm_calls))
    )
    assert len(captured.evidence) == len(proposal.llm_calls)
    assert all(row.observation.provider_usage_status == "known" for row in captured.evidence)
    assert proposal.formalizer_path == "model_generated"
    assert problem.outcome_of_interest.target_variable == "government.balance"
    declared_levers = problem.candidate_lever_space.candidate_levers
    interventions = proposal.trinity_bundle.policy_spec.interventions
    assert len(declared_levers) == 1
    declared = declared_levers[0]
    assert declared.operator_kind == "tax_relief_rate"
    assert declared.target_slot == "global.tax_rate"
    assert len(interventions) == 3
    by_kind = {action.kind: action for action in interventions}
    assert set(by_kind) == {
        "tax_relief_rate",
        "procurement_shock_intensity",
        "credit_guarantee",
    }
    tax = by_kind["tax_relief_rate"]
    assert tax.params["target_world_slot"] == declared.target_slot
    assert tax.params["outcome_slots"] == [problem.outcome_of_interest.target_variable]
    assert tax.params["effect_path"][:2] == ["global.tax_rate", "government.balance"]
    assert tax.params["effect_path"][-1] == "tax_relief_rate"
    assert tax.params["sign"] == "decrease"
    parameters = proposal.trinity_bundle.policy_spec.parameters
    assert {parameter.intervention_id for parameter in parameters} == {
        action.intervention_id for action in interventions
    }
    tax_parameter = next(
        parameter for parameter in parameters if parameter.intervention_id == tax.intervention_id
    )
    assert tax_parameter.param_path == "rate"
    assert tax_parameter.param_id == "tax_credit_rate"
    assert profile.source_recording_id == recording["recording_id"]
    assert profile.source_recording_content_hash == recording["recording_content_hash"]
    assert controlled["derived_from_recording_id"] == recording["recording_id"]
    assert controlled["derived_from_content_hash"] == recording["recording_content_hash"]
    assert profile.controlled_recording_content_hash == controlled["recording_content_hash"]
    assert profile.controlled_recording_content_hash != recording["recording_content_hash"]
    assert recording == original
    receipts = sorted(profile.evidence_root.glob("*/receipt.json"))
    assert len(receipts) == len(proposal.llm_calls)
    bound_reviews = []
    for path in receipts:
        receipt = json.loads(path.read_text())
        request = gzip.decompress(path.with_name("request.json.gz").read_bytes())
        response = gzip.decompress(path.with_name("response.json.gz").read_bytes())
        assert hashlib.sha256(request).hexdigest() == receipt["request_bytes_sha256"]
        assert hashlib.sha256(response).hexdigest() == receipt["serialized_response_bytes_sha256"]
        assert receipt["producer_context"]["subject_ref"] == gy_content_hash(
            problem.model_dump(mode="json")
        )
        assert (
            receipt["profile"]["cost_scope"]
            == "current_configured_model_estimate_not_historical_billing"
        )
        if receipt["producer_context"]["stage"] == "critic":
            request_payload = json.loads(request)
            completion = json.loads(response)
            critic_user = next(
                message["content"]
                for message in request_payload["messages"]
                if message["role"] == "user"
            )
            frame_text, separator, bundle_text = critic_user.partition(
                "\nTRINITY BUNDLE TO REVIEW (copy ir_ref exactly: "
            )
            declared_ref, bundle_start, bundle_text = bundle_text.partition("):\n")
            bundle_text, bundle_end, _details = bundle_text.partition("\n\nREVIEW DEPTH: ")
            assert separator and bundle_start and bundle_end
            assert declared_ref == proposal.critique.ir_ref
            frame_payload = json.loads(frame_text.removeprefix("\nPROBLEM FRAME:\n"))
            critic_report = json.loads(completion["choices"][0]["message"]["content"])
            assert critic_report["report_id"] == "synthetic_population_scope_review"
            assert critic_report["ir_ref"] == declared_ref
            assert critic_report["problem_frame_ref"] == frame_payload["frame_id"]
            assert critic_report["problem_frame_ref"] == proposal.critique.problem_frame_ref
            bound_reviews.append(critic_report)
    assert bound_reviews

    proposal_payload = proposal.model_dump(mode="json")
    revalidated = design_generation.N4CandidateProposalSource.model_validate(proposal_payload)
    assert tuple(call.call_index for call in revalidated.llm_calls) == tuple(
        range(len(revalidated.llm_calls))
    )
    impossible_succession = copy.deepcopy(proposal_payload)
    impossible_succession["llm_calls"][0]["role_hint"] = "critic"
    with pytest.raises(ValueError, match="n4_candidate_proposal_role_manifest_incomplete"):
        design_generation.N4CandidateProposalSource.model_validate(impossible_succession)
    duplicate_call_index = copy.deepcopy(proposal_payload)
    duplicate_call_index["llm_calls"][1]["call_index"] = duplicate_call_index["llm_calls"][0][
        "call_index"
    ]
    with pytest.raises(ValueError, match="n4_candidate_proposal_role_manifest_incomplete"):
        design_generation.N4CandidateProposalSource.model_validate(duplicate_call_index)


@pytest.mark.parametrize("incomplete", ["missing_draft_role", "missing_formalizer_role"])
def test_n4_freezes_complete_required_roles_before_critic(tmp_path, monkeypatch, incomplete):
    from types import SimpleNamespace

    original_factory = design_generation.create_drafter_agent
    original_formalizer_factory = design_generation.LLMFormalizerAgent

    def create_incomplete_drafter(*args, **kwargs):
        recording_client = args[0]
        drafter = original_factory(*args, **kwargs)
        draft_policy = drafter.draft_policy

        async def draft_with_incomplete_state(*draft_args, **draft_kwargs):
            draft = await draft_policy(*draft_args, **draft_kwargs)
            if incomplete == "missing_draft_role":
                recording_client.calls[:] = [
                    call.model_copy(update={"role_hint": "unclassified_draft"})
                    if call.role_hint == "draft"
                    else call
                    for call in recording_client.calls
                ]
            return draft

        return SimpleNamespace(draft_policy=draft_with_incomplete_state)

    if incomplete == "missing_draft_role":
        monkeypatch.setattr(design_generation, "create_drafter_agent", create_incomplete_drafter)
    else:

        def create_incomplete_formalizer(client, *args, **kwargs):
            formalizer = original_formalizer_factory(client, *args, **kwargs)
            formalize = formalizer.formalize

            async def formalize_without_manifest_role(*formalizer_args, **formalizer_kwargs):
                bundle = await formalize(*formalizer_args, **formalizer_kwargs)
                client.calls[:] = [
                    call.model_copy(update={"role_hint": "unclassified_formalizer"})
                    if call.role_hint == "formalizer"
                    else call
                    for call in client.calls
                ]
                return bundle

            formalizer.formalize = formalize_without_manifest_role
            return formalizer

        monkeypatch.setattr(design_generation, "LLMFormalizerAgent", create_incomplete_formalizer)
    recording, problem, profile = _inputs(tmp_path)
    with ControlledCandidateGateway() as gateway:
        gateway.set_fixture(recording, problem=problem, provider_profile=profile)
        gateway.admit_compiled_problem(problem)
        result = asyncio.run(_run(gateway, problem, profile.model_id))

    assert isinstance(result, DesignGenerationOrganRun)
    assert result.result.status == "generation_unavailable"
    assert result.result.degraded_artifacts[0].reason == "precritic_role_manifest_incomplete"
    assert (
        result.result.degraded_artifacts[0].details["missing_roles"]
        == {
            "missing_draft_role": ["draft"],
            "missing_formalizer_role": ["formalizer"],
        }[incomplete]
    )
    assert all(call.role_hint != "critic" for call in result.result.llm_calls)
    assert any(call.role_hint == "formalizer" for call in result.result.llm_calls) is (
        incomplete == "missing_draft_role"
    )


@pytest.mark.parametrize(
    ("roles", "critic_started", "expected_key", "expected_value"),
    [
        (
            ("draft", "formalizer", "critic"),
            False,
            "critic_calls_before_precritic_gate",
            [2],
        ),
        (
            ("draft", "formalizer", "critic", "drafter_multipass"),
            True,
            "roles_after_critic_started",
            ["critic", "drafter_multipass"],
        ),
    ],
)
def test_n4_role_manifest_rejects_early_critic_and_noncritic_suffix(
    roles, critic_started, expected_key, expected_value
):
    calls = tuple(
        design_generation.LLMGenerationCall(
            call_index=index,
            role_hint=role,
            status="success",
            model_id="unit-model",
            prompt_hash=f"sha256:{index:064x}",
        )
        for index, role in enumerate(roles)
    )

    failure = design_generation._n4_role_manifest_failure(
        calls,
        critic_started=critic_started,
    )

    assert failure is not None
    assert failure[expected_key] == expected_value


@pytest.mark.parametrize("retries", [0, 2])
def test_current_profile_can_lower_formalizer_retries_below_the_import_default(
    tmp_path, monkeypatch, retries
):
    from tools.quality.validation import check_layer3_gy_design_generation_contract as contract

    recording, problem, _ = _inputs(tmp_path)
    replay = contract.RecordedGenerationReplayClient(recording)
    with contract._recorded_runtime_environment(recording), monkeypatch.context() as settings:
        settings.setenv("POLISYOS_FORMALIZER_LLM_RETRIES", str(retries))
        settings.setenv("POLISYOS_N4_TERMINAL_SALVAGE_RETRIES", "0")
        run = asyncio.run(
            generate_design_candidate_scenario_proposal_under_a(
                problem,
                model_id=str(recording["model_id"]),
                llm_client=replay,
                repo_root=Path(__file__).resolve().parents[4],
            )
        )

    assert not isinstance(run, N4CandidateScenarioProposalRun)
    result = run.result
    assert result.effective_runtime_config.formalizer_retry_count == retries
    assert sum(call.role_hint == "formalizer" for call in result.llm_calls) == retries + 1
    assert all(call.role_hint != "critic" for call in result.llm_calls)
    assert result.status == "generation_unavailable" and result.candidates == ()
    assert result.degraded_artifacts[0].details["field_errors"] == [
        {
            "path": "interventions[0].params.target_population",
            "error": "unresolved_target_population",
        }
    ]


def test_original_capture_pair_is_refused_and_positive_profile_declares_a_new_draft(tmp_path):
    from tools.quality.validation import (
        check_layer3_gy_design_generation_contract as n4_contract,
    )

    recording, problem, profile = _inputs(tmp_path)
    original = copy.deepcopy(recording)
    negative_profile = synthetic_served_wdi_provider_profile(
        recording,
        problem=problem,
        evidence_root=tmp_path / "original-pair-exchanges",
        preserve_captured_actions=True,
        preserve_source_draft=True,
    )
    negative_draft_row = json.loads(dict(negative_profile.response_rows)["draft"])
    source_draft = next(
        row
        for row in recording["responses"]
        if row.get("role") == "draft"
        and row.get("raw_response_hash") == negative_draft_row["parent_response_hash"]
    )
    assert negative_draft_row["raw_response"] == source_draft["raw_response"]
    assert negative_profile.controlled_recording_content_hash == recording["recording_content_hash"]

    replay = n4_contract.RecordedGenerationReplayClient(recording)
    with n4_contract._recorded_runtime_environment(recording):
        result = asyncio.run(
            generate_design_candidate_scenario_proposal_under_a(
                problem,
                model_id=str(recording["model_id"]),
                llm_client=replay,
                repo_root=Path(__file__).resolve().parents[4],
            )
        )
    assert not isinstance(result, N4CandidateScenarioProposalRun)
    assert hasattr(result, "result")
    assert len(result.result.llm_calls) == 9
    assert any(
        artifact.reason == "formalizer_call_failed:FormalizerSchemaValidationError"
        and artifact.organ == "formalizer"
        and artifact.details["failure_phase"] == "draft_interventions"
        and artifact.details["field_errors"]
        == [
            {
                "path": "policy_spec.interventions[0].params.duration_months",
                "error": "draft_conflict",
            }
        ]
        for artifact in result.result.degraded_artifacts
    )
    assert any(
        call.role_hint == "formalizer" and call.status == "success"
        for call in result.result.llm_calls
    )
    assert recording == original

    draft_row = json.loads(dict(profile.response_rows)["draft"])
    draft = json.loads(draft_row["raw_response"])
    assert draft["draft_id"] == "synthetic_controlled_draft"
    assert draft_row["raw_response_hash"] == gy_content_hash(draft_row["raw_response"])
    assert draft_row["parent_response_hash"] == source_draft["raw_response_hash"]
    assert all("target_population" not in action for action in draft["interventions"])
    tax = next(
        action for action in draft["interventions"] if action["mechanism_type"] == "tax_relief_rate"
    )
    assert "duration_months" not in tax["parameters"]
    positive_formalizer = json.loads(dict(profile.response_rows)["formalizer"])
    source_formalizer = next(
        row
        for row in recording["responses"]
        if row.get("role") == "formalizer"
        and row.get("raw_response_hash") == positive_formalizer["parent_response_hash"]
    )
    assert positive_formalizer["raw_response"] == source_formalizer["raw_response"]
    assert positive_formalizer["raw_response_hash"] == source_formalizer["raw_response_hash"]
    assert profile.source_recording_content_hash == recording["recording_content_hash"]
    assert profile.controlled_recording_content_hash != recording["recording_content_hash"]


def test_synthetic_budget_and_labor_drafts_match_their_formalizer_inputs(tmp_path):
    from tests._helpers import acquisition_chain
    from tests._helpers.lane01_candidate_problem import (
        LABOR_SCOPE_SOURCE,
        served_labor_candidate_problem,
    )

    recording = load_served_wdi_generation_recording()
    fiscal_problem = acquisition_chain.controlled_served_wdi_problem(
        _current_compiler_problem(recording),
        raw_request=acquisition_chain.SERVED_WDI_FISCAL_REQUEST,
    )
    labor_problem = served_labor_candidate_problem(
        fiscal_problem,
        raw_request=(f"{LABOR_SCOPE_SOURCE} {acquisition_chain.SERVED_WDI_CANDIDATE_ONLY_SOURCE}"),
    )
    scenarios = (
        ("budget", fiscal_problem, False),
        ("labor", labor_problem, True),
    )
    for label, problem, labor_scope in scenarios:
        profile = synthetic_served_wdi_provider_profile(
            recording,
            problem=problem,
            evidence_root=tmp_path / f"{label}-exchanges",
            labor_scope=labor_scope,
        )
        controlled = acquisition_chain.controlled_served_wdi_generation_recording(
            recording,
            outcome_variable=problem.outcome_of_interest.target_variable,
            labor_problem=problem if labor_scope else None,
        )
        assert profile.controlled_recording_content_hash == controlled["recording_content_hash"]
        rows = {stage: json.loads(raw) for stage, raw in profile.response_rows}
        draft = json.loads(rows["draft"]["raw_response"])
        trinity = json.loads(rows["formalizer"]["raw_response"])
        draft_actions = draft["interventions"]
        formalized_actions = trinity["policy_spec"]["interventions"]
        assert len(draft_actions) == len(formalized_actions)
        for draft_action, formalized_action in zip(draft_actions, formalized_actions, strict=True):
            assert draft_action["mechanism_type"] == formalized_action["kind"]
            assert draft_action["parameters"] == formalized_action["params"]
            assert "target_population" not in draft_action


def test_n7_source_action_projection_is_declared_and_keeps_capture_lineage(tmp_path):
    from tools.quality.validation import (
        check_layer3_gy_design_generation_contract as n4_contract,
    )

    recording = load_served_wdi_generation_recording()
    original_bytes = json.dumps(recording, sort_keys=True).encode()
    problem = _declared_fiscal_tax_problem(_current_compiler_problem(recording))

    with pytest.raises(ValueError, match="n7_source_action_projection_undeclared_lever"):
        _n7_project_source_action_recording(
            recording,
            problem=problem,
            operator_kind="procurement_shock_intensity",
            target_world_slot="cells.distress_score",
        )

    projected = _n7_project_source_action_recording(
        recording,
        problem=problem,
        operator_kind="tax_relief_rate",
        target_world_slot="global.tax_rate",
    )
    assert json.dumps(recording, sort_keys=True).encode() == original_bytes
    assert projected["recording_source"] == (
        "synthetic_source_action_projection_of_recorded_capture"
    )
    assert projected["derived_from_recording_id"] == recording["recording_id"]
    assert projected["derived_from_content_hash"] == recording["recording_content_hash"]
    assert projected["recording_id"] != recording["recording_id"]
    projected_formalizers = [
        row
        for row in projected["responses"]
        if row.get("role") == "formalizer"
        and row.get("status") == "success"
        and row.get("source_action_intervention_id")
    ]
    assert len(projected_formalizers) >= 2
    for projected_response in projected_formalizers:
        projected_payload = json.loads(projected_response["raw_response"])
        projected_actions = projected_payload["policy_spec"]["interventions"]
        assert len(projected_actions) == 1
        assert projected_actions[0]["kind"] == "tax_relief_rate"
        assert projected_actions[0]["params"]["target_world_slot"] == "global.tax_rate"
        assert len(projected_payload["policy_spec"]["parameters"]) == 1
        assert projected_response["derived_from_response_hash"]

    result = asyncio.run(
        generate_design_candidate_scenario_proposal_under_a(
            problem,
            model_id=str(recording["model_id"]),
            llm_client=n4_contract.RecordedGenerationReplayClient(projected),
            repo_root=Path(__file__).resolve().parents[4],
        )
    )
    assert isinstance(result, N4CandidateScenarioProposalRun)
    actions = result.proposal.trinity_bundle.policy_spec.interventions
    assert len(actions) == 1
    assert actions[0].kind == "tax_relief_rate"
    assert actions[0].params["target_world_slot"] == "global.tax_rate"


def test_n7_sensitivity_replay_varies_only_the_captured_declared_rate() -> None:
    from tools.quality.validation import check_layer3_gy_design_generation_contract as n4_contract

    recording = load_served_wdi_generation_recording()
    original = json.dumps(recording, sort_keys=True)
    problem = _declared_fiscal_tax_problem(_current_compiler_problem(recording))
    replay = _n7_project_source_action_recording(
        recording,
        problem=problem,
        operator_kind="tax_relief_rate",
        target_world_slot="global.tax_rate",
        include_declared_bounds=True,
    )
    assert replay["derived_from_content_hash"] == recording["recording_content_hash"]
    assert replay["source_action_projection"]["rate_fields"] == [
        "default_value",
        "min_value",
        "max_value",
    ]
    result = asyncio.run(
        generate_design_candidate_scenario_proposal_under_a(
            problem,
            model_id=str(recording["model_id"]),
            llm_client=n4_contract.RecordedGenerationReplayClient(replay),
            repo_root=Path(__file__).resolve().parents[4],
        )
    )
    assert isinstance(result, N4CandidateScenarioProposalRun)
    original_hashes = {
        gy_content_hash(row["raw_response"])
        for row in recording["responses"]
        if row.get("role") == "formalizer" and row.get("status") == "success"
    }
    derived = {
        gy_content_hash(row["raw_response"]): row["derived_from_response_hash"]
        for row in replay["responses"]
        if row.get("role") == "formalizer" and row.get("derived_from_response_hash")
    }
    used = {
        gy_content_hash(call.raw_llm_response)
        for call in result.proposal.llm_calls
        if call.role_hint == "formalizer" and call.status == "success"
    }
    # Intermediate problem frames also use the formalizer role. Only
    # complete policy bundles may be transformed by this fixture.
    from polisyos.common.serialization import extract_llm_json_object

    unchanged_frames = set()
    for row in recording["responses"]:
        if row.get("role") != "formalizer" or row.get("status") != "success":
            continue
        body = extract_llm_json_object(row["raw_response"])
        if "policy_spec" not in body:
            assert body.get("problem_id") and body.get("domain")
            unchanged_frames.add(gy_content_hash(row["raw_response"]))
    assert used <= derived.keys() | unchanged_frames
    used_bundles = used - unchanged_frames
    assert used_bundles and used_bundles.isdisjoint(original_hashes)
    assert set(derived.values()) == original_hashes - unchanged_frames
    policy = result.proposal.trinity_bundle.policy_spec
    actions = {item.intervention_id: item for item in policy.interventions}
    assert len(actions) == len(policy.parameters) == 3
    assert {str(a.params["rate"]) for a in actions.values()} == {"0.1", "0.25", "0.3"}
    for parameter in policy.parameters:
        action = actions[parameter.intervention_id]
        assert action.kind == "tax_relief_rate"
        assert action.params["target_world_slot"] == "global.tax_rate"
        assert parameter.param_path == "rate"
        assert str(parameter.default_value) == str(action.params["rate"])
    from tests._helpers.generic_n4_served_replay import _common_component_domain

    ids = tuple(actions)
    domain = _common_component_domain(policy, ids)
    assert domain == _common_component_domain(policy, ids[::-1])
    assert domain["parameter_id"] == "rate"
    assert str(domain["minimum"]) == "0.1" and str(domain["maximum"]) == "0.3"
    different = policy.model_copy(deep=True)
    parameter = next(p for p in different.parameters if str(p.default_value) == "0.25")
    changed = parameter.model_copy(update={"max_value": parameter.default_value})
    different = different.model_copy(
        update={"parameters": [changed if p is parameter else p for p in different.parameters]}
    )
    with pytest.raises(ValueError, match="controlled_component_parameter_domain_not_unique"):
        _common_component_domain(different, ids)
    with pytest.raises(ValueError, match="controlled_component_parameter_domain_not_unique"):
        _common_component_domain(policy, (*ids, "not_a_declared_source"))
    assert original == json.dumps(recording, sort_keys=True)


def test_n7_sensitivity_gateway_retains_synthetic_lineage_in_served_receipts(tmp_path):
    recording = load_served_wdi_generation_recording()
    problem = _declared_fiscal_tax_problem(_current_compiler_problem(recording))
    projected = _n7_project_source_action_recording(
        recording,
        problem=problem,
        operator_kind="tax_relief_rate",
        target_world_slot="global.tax_rate",
        include_declared_bounds=True,
    )
    profile = synthetic_controlled_candidate_provider_profile(
        recording, projected, problem=problem, evidence_root=tmp_path / "exchanges"
    )
    with ControlledCandidateGateway() as gateway:
        gateway.set_fixture(recording, problem=problem, provider_profile=profile)
        gateway.admit_compiled_problem(problem)
        result = asyncio.run(_run(gateway, problem, profile.model_id))
    assert isinstance(result, N4CandidateScenarioProposalRun)
    assert len(result.proposal.trinity_bundle.policy_spec.interventions) == 3
    receipts = sorted(profile.evidence_root.glob("*/receipt.json"))
    assert len(receipts) == len(result.proposal.llm_calls) > 0
    pairs = {
        (row["derived_from_response_hash"], row["raw_response_hash"])
        for row in projected["responses"]
        if row.get("derived_from_response_hash")
    }
    observed = set()
    for path in receipts:
        receipt = json.loads(path.read_text())
        identity = receipt["profile"]
        assert identity["authority"] == "candidate_only_not_external_evidence"
        assert identity["source_recording_content_hash"] == recording["recording_content_hash"]
        assert identity["controlled_recording_content_hash"] == projected["recording_content_hash"]
        source = receipt["source_response"]
        before, after = source["parent_response_hash"], source["controlled_response_hash"]
        if before != after:
            observed.add((before, after))
    assert observed and observed <= pairs
    basis = projected["source_action_projection"]
    assert (basis["source_draft_response_hash"], basis["projected_draft_response_hash"]) in observed
    assert len(observed) >= 2


def test_same_stage_marker_with_wrong_semantic_body_cannot_become_formalizer_provenance(tmp_path):
    recording, problem, profile = _inputs(tmp_path)
    critic = json.loads(dict(profile.response_rows)["critic"])
    rows = []
    for stage, encoded in profile.response_rows:
        if stage == "formalizer":
            row = json.loads(encoded)
            row["raw_response"] = critic["raw_response"]
            row["raw_response_hash"] = gy_content_hash(row["raw_response"])
            encoded = json.dumps(row, sort_keys=True, separators=(",", ":"))
        rows.append((stage, encoded))
    wrong = SyntheticCandidateProviderProfile(
        model_id=profile.model_id,
        profile_selection_ref=profile.profile_selection_ref,
        source_recording_id=profile.source_recording_id,
        source_recording_content_hash=profile.source_recording_content_hash,
        controlled_recording_content_hash=profile.controlled_recording_content_hash,
        response_rows=tuple(rows),
        evidence_root=tmp_path / "wrong-exchanges",
    )
    with ControlledCandidateGateway() as gateway:
        gateway.set_fixture(recording, problem=problem, provider_profile=wrong)
        gateway.admit_compiled_problem(problem)
        result = asyncio.run(_run(gateway, problem, profile.model_id))
    assert not isinstance(result, N4CandidateScenarioProposalRun)


def test_default_capture_keeps_original_errors_and_overlay_is_identity_stable(tmp_path):
    recording, problem, profile = _inputs(tmp_path)
    original_bytes = json.dumps(recording, sort_keys=True).encode()
    controlled = controlled_served_wdi_generation_recording(
        recording, outcome_variable=problem.outcome_of_interest.target_variable
    )
    assert json.dumps(recording, sort_keys=True).encode() == original_bytes
    original_errors = [row for row in recording["responses"] if row.get("status") == "error"]
    assert original_errors
    assert [
        row for row in controlled["responses"] if row.get("status") == "error"
    ] == original_errors
    assert (
        profile.descriptor()["source_recording_content_hash"] == recording["recording_content_hash"]
    )
    assert {stage for stage, _row in profile.response_rows} == {
        "draft",
        "drafter_multipass",
        "drafter_consolidation",
        "formalizer",
        "critic",
    }


def test_profile_rejects_genuinely_sealed_unknown_stage_before_exchange_persistence(tmp_path):
    from types import SimpleNamespace

    from polisyos.common._producer_request import (
        _binding_scope,
        _call_context,
        _ProducerBinding,
        _request_args,
    )

    _recording, problem, profile = _inputs(tmp_path)
    subject = gy_content_hash(problem.model_dump(mode="json"))
    holder = SimpleNamespace(
        _producer_request_binding=_ProducerBinding(subject, profile.model_id, "scientist.n4")
    )
    gateway = GatewayLLMClient(base_url="http://127.0.0.1:1/v1", api_key="", model=profile.model_id)

    def payload(stage):
        values = _request_args(holder, stage=stage, user="complete fixture protocol probe")
        context = _call_context(values, holder._producer_request_binding)
        with _binding_scope(holder._producer_request_binding, context, values):
            return gateway.completion_request_payload(**values)

    positive = payload("draft")
    completion = profile.completion(
        positive, raw_request=json.dumps(positive).encode(), compiled_problem_ref=subject
    )
    assert completion["choices"][0]["message"]["content"]
    before = {
        str(path.relative_to(profile.evidence_root)): path.read_bytes()
        for path in profile.evidence_root.rglob("*")
        if path.is_file()
    }
    wrong = payload("unsupported_stage")
    with pytest.raises(ValueError, match="n4_producer_context_incompatible"):
        profile.completion(
            wrong, raw_request=json.dumps(wrong).encode(), compiled_problem_ref=subject
        )
    after = {
        str(path.relative_to(profile.evidence_root)): path.read_bytes()
        for path in profile.evidence_root.rglob("*")
        if path.is_file()
    }
    assert after == before


def test_missing_profile_context_is_a_separate_refusal(tmp_path):
    _recording, _problem, profile = _inputs(tmp_path)
    with pytest.raises(ValueError, match="producer_request_context_fields_invalid"):
        profile.completion(
            {"model": profile.model_id}, raw_request=b"{}", compiled_problem_ref=None
        )


@pytest.mark.parametrize("owner_name", ["drafter_clients", "formalizer", "critic"])
def test_actual_n4_owner_cannot_lose_context_while_retaining_its_prompt_markers(
    tmp_path, monkeypatch, owner_name
):
    import importlib

    owner = importlib.import_module("polisyos.scientist.agent." + owner_name)
    invoked = []

    def remove_owned_context(_client, *, stage, attempt=0, instance=None, **request):
        invoked.append((stage, attempt, instance))
        return request

    monkeypatch.setattr(owner, "_request_args", remove_owned_context)
    recording, problem, profile = _inputs(tmp_path)
    with ControlledCandidateGateway() as gateway:
        gateway.set_fixture(recording, problem=problem, provider_profile=profile)
        gateway.admit_compiled_problem(problem)
        try:
            result = asyncio.run(_run(gateway, problem, profile.model_id))
        except ValueError as error:
            if "producer_request_context_" not in str(error):
                raise
            result = None
    assert invoked, "selected real owner was not exercised"
    assert not isinstance(result, N4CandidateScenarioProposalRun)


@pytest.mark.parametrize("sanitizer_profile", ["default", "custom_digits"])
def test_actual_default_factory_sanitizer_and_settlement_survive_source_issuance(
    tmp_path, monkeypatch, sanitizer_profile
):
    from decimal import Decimal

    from polisyos.scientist.orchestration.engine.budget import BudgetLimit, BudgetState
    from polisyos.scientist.orchestration.engine.budget_ledger import FileBudgetLedger
    from polisyos.scientist.orchestration.engine.budget_middleware import BudgetMiddleware
    from polisyos.scientist.orchestration.llm.factory import (
        GatewayLLMConfig,
        create_traced_gateway_client,
    )

    monkeypatch.setenv("POLISYOS_LLM_SIMULATION_MODE", "0")
    if sanitizer_profile == "custom_digits":
        import re

        from polisyos.core.llm import PromptSanitizer, SanitizationRule
        from polisyos.scientist.orchestration.llm import factory

        actual_sanitizer = PromptSanitizer(
            rules=(SanitizationRule("digits", re.compile(r"POLISYOS-TEST-DIGITS-([0-9]+)")),)
        )
        monkeypatch.setattr(factory, "PromptSanitizer", lambda: actual_sanitizer)
    recording = load_served_wdi_generation_recording()
    problem = _declared_fiscal_tax_problem(_current_compiler_problem(recording))
    from tests._helpers.controlled_candidate_profile import _controlled_procurement_recording

    controlled = _controlled_procurement_recording(
        recording,
        outcome_variable=problem.outcome_of_interest.target_variable,
        new_scope_review=True,
    )
    profile = synthetic_controlled_candidate_provider_profile(
        recording,
        controlled,
        problem=problem,
        evidence_root=tmp_path / "exchanges",
    )
    ledger = FileBudgetLedger(tmp_path / "default-factory-ledger.json")
    middleware = BudgetMiddleware(
        BudgetState(limits={"run": BudgetLimit(key="run", max_usd=Decimal("10"))}), ledger=ledger
    )
    with ControlledCandidateGateway() as gateway:
        gateway.set_fixture(controlled, problem=problem, provider_profile=profile)
        gateway.admit_compiled_problem(problem)

        async def run():
            client = create_traced_gateway_client(
                model_name=profile.model_id,
                config=GatewayLLMConfig(
                    base_url=gateway.base_url,
                    api_key="local-fixture-key",
                    timeout_s=10,
                    max_retries=0,
                ),
                producer_settlement_store=middleware,
            )
            assert client is not None
            try:
                with capture_call_usage() as capture:
                    result = await generate_design_candidate_scenario_proposal_under_a(
                        problem,
                        model_id=profile.model_id,
                        llm_client=client,
                        repo_root=Path(__file__).resolve().parents[4],
                        data_context={
                            "contact": "analyst@example.org",
                            "note": "password=fixturepassword123",
                            "custom_digits_probe": "POLISYOS-TEST-DIGITS-123",
                        },
                    )
                return result, capture
            finally:
                await client.aclose()

        result, captured = asyncio.run(run())
    assert isinstance(result, N4CandidateScenarioProposalRun), (
        result.result.status,
        [(item.organ, item.reason) for item in result.result.degraded_artifacts],
    )
    assert any(
        row.producer_context["source_input_sha256"] != row.producer_context["prepared_input_sha256"]
        for row in captured.evidence
        if row.producer_context is not None
    )
    requests = [
        gzip.decompress(path.read_bytes())
        for path in profile.evidence_root.glob("*/request.json.gz")
    ]
    assert requests
    if sanitizer_profile == "default":
        assert all(b"analyst@example.org" not in raw for raw in requests)
        assert any(b"POLISYOS_SECRET_EMAIL" in raw for raw in requests)
        assert all(b"fixturepassword123" not in raw for raw in requests)
        assert any(b"POLISYOS_SECRET_PASSWORD_ASSIGNMENT" in raw for raw in requests)
    else:
        assert any(b"POLISYOS_SECRET_DIGITS" in raw for raw in requests)
        assert all(b"POLISYOS-TEST-DIGITS-123" not in raw for raw in requests)
        # Sanitizing the probe does not rewrite producer-owned subject bindings.
        assert all(
            json.loads(raw)["metadata"]["polisyos_producer_request"]["subject_ref"]
            == gy_content_hash(problem.model_dump(mode="json"))
            for raw in requests
        )
    snapshot = ledger.snapshot()
    source_events = [row.observation.settlement for row in captured.evidence]
    assert source_events and all(
        event is not None and event.ack_status == "committed" for event in source_events
    )
    assert all(
        event.event_id in snapshot.producer_settlements
        for event in source_events
        if event is not None
    )
    from polisyos.core.observability.pricing import estimate_llm_cost_usd

    assert any(
        record.cost_origin == "estimated" for record in snapshot.producer_settlements.values()
    )
    for row in captured.evidence:
        event = row.observation.settlement
        if event is not None and event.cost_origin == "estimated":
            usage = row.observation.provider_usage
            expected = Decimal(
                str(
                    estimate_llm_cost_usd(
                        model=event.model,
                        prompt_tokens=usage["prompt_tokens"],
                        completion_tokens=usage["completion_tokens"],
                    )
                )
            )
            assert Decimal(event.amount) == expected


def test_broad_digit_redaction_refuses_unavailable_critic(tmp_path, monkeypatch):
    import re
    from decimal import Decimal

    from polisyos.core.llm import PromptSanitizer, SanitizationRule
    from polisyos.scientist.orchestration.engine.budget import BudgetLimit, BudgetState
    from polisyos.scientist.orchestration.engine.budget_ledger import FileBudgetLedger
    from polisyos.scientist.orchestration.engine.budget_middleware import BudgetMiddleware
    from polisyos.scientist.orchestration.llm import factory
    from tests._helpers.controlled_candidate_profile import _controlled_procurement_recording

    monkeypatch.setenv("POLISYOS_LLM_SIMULATION_MODE", "0")
    actual_sanitizer = PromptSanitizer(rules=(SanitizationRule("digits", re.compile(r"([0-9]+)")),))
    monkeypatch.setattr(factory, "PromptSanitizer", lambda: actual_sanitizer)
    recording = load_served_wdi_generation_recording()
    problem = _declared_fiscal_tax_problem(_current_compiler_problem(recording))
    controlled = _controlled_procurement_recording(
        recording,
        outcome_variable=problem.outcome_of_interest.target_variable,
        new_scope_review=True,
    )
    profile = synthetic_controlled_candidate_provider_profile(
        recording,
        controlled,
        problem=problem,
        evidence_root=tmp_path / "exchanges",
    )
    ledger = FileBudgetLedger(tmp_path / "broad-sanitizer-ledger.json")
    middleware = BudgetMiddleware(
        BudgetState(limits={"run": BudgetLimit(key="run", max_usd=Decimal("10"))}),
        ledger=ledger,
    )
    with ControlledCandidateGateway() as gateway:
        gateway.set_fixture(controlled, problem=problem, provider_profile=profile)
        gateway.admit_compiled_problem(problem)

        async def run():
            client = factory.create_traced_gateway_client(
                model_name=profile.model_id,
                config=factory.GatewayLLMConfig(
                    base_url=gateway.base_url,
                    api_key="local-fixture-key",
                    timeout_s=10,
                    max_retries=0,
                ),
                producer_settlement_store=middleware,
            )
            assert client is not None
            try:
                with capture_call_usage() as capture:
                    result = await generate_design_candidate_scenario_proposal_under_a(
                        problem,
                        model_id=profile.model_id,
                        llm_client=client,
                        repo_root=Path(__file__).resolve().parents[4],
                        data_context={"custom_digits_probe": "POLISYOS-TEST-DIGITS-123"},
                    )
                return result, capture
            finally:
                await client.aclose()

        result, captured = asyncio.run(run())

    assert isinstance(result, DesignGenerationOrganRun)
    assert result.result.status == "generation_unavailable"
    assert [(item.organ, item.reason) for item in result.result.degraded_artifacts] == [
        ("critic", "critic_degraded_mock_fallback")
    ]
    assert result.critique is not None
    assert result.critique.metadata["degraded_reason"] == "llm_call_failed"
    assert any(issue.issue_id == "critic_unavailable" for issue in result.critique.issues)
    requests = [
        gzip.decompress(path.read_bytes())
        for path in profile.evidence_root.glob("*/request.json.gz")
    ]
    assert requests and any(b"POLISYOS_SECRET_DIGITS" in raw for raw in requests)
    events = [row.observation.settlement for row in captured.evidence]
    assert events and any(event is not None and event.ack_status == "committed" for event in events)


def test_custom_sanitizer_keeps_wrong_bundle_critique_inadmissible(tmp_path, monkeypatch):
    import re
    from dataclasses import replace
    from decimal import Decimal

    from polisyos.core.llm import PromptSanitizer, SanitizationRule
    from polisyos.scientist.agent.critic import _reviewed_bundle_ref
    from polisyos.scientist.orchestration.engine.budget import BudgetLimit, BudgetState
    from polisyos.scientist.orchestration.engine.budget_ledger import FileBudgetLedger
    from polisyos.scientist.orchestration.engine.budget_middleware import BudgetMiddleware
    from polisyos.scientist.orchestration.llm import factory
    from tests._helpers.controlled_candidate_profile import _controlled_procurement_recording
    from tests._helpers.generic_n4_served_replay import _reviewed_formalizer_payload_ref

    monkeypatch.setenv("POLISYOS_LLM_SIMULATION_MODE", "0")
    recording = load_served_wdi_generation_recording()
    problem = _declared_fiscal_tax_problem(_current_compiler_problem(recording))
    controlled = _controlled_procurement_recording(
        recording,
        outcome_variable=problem.outcome_of_interest.target_variable,
        new_scope_review=True,
    )
    profile = synthetic_controlled_candidate_provider_profile(
        recording,
        controlled,
        problem=problem,
        evidence_root=tmp_path / "exchanges",
    )
    formalizer_row = json.loads(dict(profile.response_rows)["formalizer"])
    formalizer_payload = json.loads(formalizer_row["raw_response"])
    reviewed_ref = _reviewed_formalizer_payload_ref(formalizer_payload)
    wrong_ref = "sha256:" + "a" * 64
    assert wrong_ref != reviewed_ref
    changed_rows = []
    for stage, encoded in profile.response_rows:
        row = json.loads(encoded)
        if stage == "critic":
            critic_payload = json.loads(row["raw_response"])
            critic_payload["ir_ref"] = wrong_ref
            row["raw_response"] = json.dumps(critic_payload, sort_keys=True, separators=(",", ":"))
            row["raw_response_hash"] = gy_content_hash(row["raw_response"])
        changed_rows.append((stage, json.dumps(row, sort_keys=True, separators=(",", ":"))))
    profile = replace(profile, response_rows=tuple(changed_rows))
    actual_sanitizer = PromptSanitizer(
        rules=(SanitizationRule("critic_context", re.compile(r"(POLISYOS-TEST-CRITIC-CONTEXT)")),)
    )
    monkeypatch.setattr(factory, "PromptSanitizer", lambda: actual_sanitizer)
    ledger = FileBudgetLedger(tmp_path / "review-ref-sanitizer-ledger.json")
    middleware = BudgetMiddleware(
        BudgetState(limits={"run": BudgetLimit(key="run", max_usd=Decimal("10"))}),
        ledger=ledger,
    )
    with ControlledCandidateGateway() as gateway:
        gateway.set_fixture(controlled, problem=problem, provider_profile=profile)
        gateway.admit_compiled_problem(problem)

        async def run():
            client = factory.create_traced_gateway_client(
                model_name=profile.model_id,
                config=factory.GatewayLLMConfig(
                    base_url=gateway.base_url,
                    api_key="local-fixture-key",
                    timeout_s=10,
                    max_retries=0,
                ),
                producer_settlement_store=middleware,
            )
            assert client is not None
            try:
                with capture_call_usage() as capture:
                    result = await generate_design_candidate_scenario_proposal_under_a(
                        problem,
                        model_id=profile.model_id,
                        llm_client=client,
                        repo_root=Path(__file__).resolve().parents[4],
                        data_context={"review_ref_probe": "POLISYOS-TEST-CRITIC-CONTEXT"},
                    )
                return result, capture
            finally:
                await client.aclose()

        result, captured = asyncio.run(run())

    assert isinstance(result, DesignGenerationOrganRun)
    assert result.result.status == "generation_unavailable"
    assert [(item.organ, item.reason) for item in result.result.degraded_artifacts] == [
        ("critic", "critic_degraded_mock_fallback")
    ]
    assert result.critique is not None
    assert result.critique.metadata["degraded_reason"] == "llm_parse_failed"
    assert result.critique.metadata["error"] == "critique_subject_mismatch"
    assert result.critique.issues[0].issue_id == "parse_error"
    assert result.critique.ir_ref == _reviewed_bundle_ref(result.trinity_bundle)
    raw_review = json.loads(result.critique.metadata["raw_llm_response"])
    assert raw_review["ir_ref"] == wrong_ref
    assert raw_review["ir_ref"] != result.critique.ir_ref
    requests = [
        gzip.decompress(path.read_bytes())
        for path in profile.evidence_root.glob("*/request.json.gz")
    ]
    assert requests and any(b"POLISYOS_SECRET_CRITIC_CONTEXT" in raw for raw in requests)
    assert all(b"POLISYOS-TEST-CRITIC-CONTEXT" not in raw for raw in requests)
    events = [row.observation.settlement for row in captured.evidence]
    assert events and all(event is not None and event.ack_status == "committed" for event in events)


def test_actual_factory_new_raw_issued_marker_keeps_normal_privacy_scan(tmp_path, monkeypatch):
    from polisyos.core.llm import PromptSanitizer, scan_secret_and_pii
    from polisyos.runtime.quality.design_generation import RecordingLLMClient
    from polisyos.scientist.orchestration.llm import factory
    from polisyos.scientist.orchestration.llm._n4_request import _request_args

    sanitizer = PromptSanitizer()
    marker = sanitizer.sanitize_payload({"secret": "alpha"})["secret"]
    scanned = scan_secret_and_pii(
        {"secret": marker},
        scope="connector request/response payloads",
        artifact_ref_or_route="fixture://new-raw-issued-marker",
        sanitizer=sanitizer,
        redact=True,
    )
    assert scanned.has_findings and scanned.redacted_payload["secret"] != marker
    assert any(report.redaction_applied for report in scanned.reports)
    monkeypatch.setattr(factory, "PromptSanitizer", lambda: sanitizer)
    monkeypatch.setenv("POLISYOS_LLM_SIMULATION_MODE", "0")
    recording, problem, profile = _inputs(tmp_path)
    with ControlledCandidateGateway() as gateway:
        gateway.set_fixture(recording, problem=problem, provider_profile=profile)
        gateway.admit_compiled_problem(problem)

        async def run():
            client = factory.create_traced_gateway_client(
                model_name=profile.model_id,
                config=factory.GatewayLLMConfig(
                    base_url=gateway.base_url,
                    api_key="local-fixture-key",
                    timeout_s=10,
                    max_retries=0,
                ),
            )
            assert client is not None
            recorder = RecordingLLMClient(
                client,
                model_id=profile.model_id,
                producer_problem_ref=gy_content_hash(problem.model_dump(mode="json")),
            )
            request = _request_args(
                recorder,
                stage="draft",
                user="new sensitive raw literal",
                metadata={"secret": marker},
            )
            try:
                await recorder.generate(**request)
                return request
            finally:
                await client.aclose()

        request = asyncio.run(run())
    assert request["metadata"]["secret"] != marker
    requests = [
        json.loads(gzip.decompress(path.read_bytes()))
        for path in profile.evidence_root.glob("*/request.json.gz")
    ]
    assert len(requests) == 1
    assert requests[0]["metadata"]["secret"] == request["metadata"]["secret"]


@pytest.mark.parametrize("provider_mode", ["synthetic", "legacy_unknown"])
def test_controlled_candidate_factory_settles_only_declared_new_provider_quantities(
    tmp_path, monkeypatch, provider_mode
):
    """Exercise the exact HTTP/factory/ledger seam before numerical Runtime work."""
    from decimal import Decimal

    from polisyos.core.observability.pricing import estimate_llm_cost_usd
    from polisyos.runtime.quality.design_generation import RecordingLLMClient
    from polisyos.scientist.orchestration.engine.budget import BudgetLimit, BudgetState
    from polisyos.scientist.orchestration.engine.budget_ledger import (
        BudgetLedgerProducerRunBinding,
        FileBudgetLedger,
    )
    from polisyos.scientist.orchestration.engine.budget_middleware import BudgetMiddleware
    from polisyos.scientist.orchestration.engine.producer_budget import (
        ProducerBudgetObserver,
        ProducerBudgetSourceError,
    )
    from polisyos.scientist.orchestration.llm._n4_request import _request_args
    from polisyos.scientist.orchestration.llm.factory import (
        GatewayLLMConfig,
        create_traced_gateway_client,
    )
    from tests._helpers.controlled_candidate_profile import (
        _controlled_registered_tax_recording,
        synthetic_controlled_candidate_provider_profile,
    )

    recording = load_served_wdi_generation_recording()
    problem = _current_compiler_problem(recording)
    controlled = _controlled_registered_tax_recording(
        recording, outcome_variable=problem.outcome_of_interest.target_variable
    )
    profile = synthetic_controlled_candidate_provider_profile(
        recording, controlled, problem=problem, evidence_root=tmp_path / "exchanges"
    )
    binding = BudgetLedgerProducerRunBinding(
        run_id="controlled-candidate-preflight",
        tenant_id="candidate-test-tenant",
        cell_id="candidate-test-cell",
        profile_id="candidate-test-profile",
        control_job_id="candidate-test-job",
    )
    ledger_path = tmp_path / "producer-ledger.json"
    middleware = BudgetMiddleware(BudgetState(), ledger=FileBudgetLedger(ledger_path))
    state = BudgetState(limits={"run": BudgetLimit(key="run", max_usd=Decimal("10"))})
    monkeypatch.setenv("POLISYOS_LLM_SIMULATION_MODE", "0")
    with ControlledCandidateGateway() as gateway:
        gateway.set_fixture(
            controlled,
            problem=problem,
            provider_profile=profile if provider_mode == "synthetic" else None,
        )
        gateway.admit_compiled_problem(problem)

        async def run():
            client = create_traced_gateway_client(
                model_name=profile.model_id,
                run_id=binding.run_id,
                config=GatewayLLMConfig(
                    base_url=gateway.base_url,
                    api_key="synthetic-local-key",
                    timeout_s=10,
                    max_retries=0,
                    cache_ttl_s=0,
                    cache_maxsize=0,
                ),
                producer_settlement_store=middleware,
                producer_budget_key=f"nl-run:{binding.run_id}",
            )
            assert client is not None
            recorder = RecordingLLMClient(
                client,
                model_id=profile.model_id,
                producer_problem_ref=gy_content_hash(problem.model_dump(mode="json")),
            )
            try:
                request = _request_args(
                    recorder, stage="draft", user="Controlled candidate transport preflight"
                )
                with middleware.producer_run_binding_scope(binding, control_job_attempt=1):
                    return await recorder.generate(**request)
            finally:
                await client.aclose()

        response = asyncio.run(run())
    snapshot = FileBudgetLedger(ledger_path).snapshot()
    assert len(snapshot.producer_settlements) == 1
    record = next(iter(snapshot.producer_settlements.values()))
    assert record.run_binding == binding
    assert record.key == f"nl-run:{binding.run_id}"
    assert record.control_job_attempt == 1
    assert record.payload_digest is not None
    observer = ProducerBudgetObserver(
        settlement_store=middleware, producer_run_binding=binding, budget_state=state
    )
    if provider_mode == "legacy_unknown":
        assert (
            record.status == "unknown" and record.amount is None and record.cost_origin == "unknown"
        )
        with pytest.raises(ProducerBudgetSourceError, match="producer_event_not_settled"):
            observer.observe()
        return
    assert record.status == "committed" and record.cost_origin == "estimated"
    usage = json.loads(dict(profile.response_rows)["draft"])["usage"]
    expected = Decimal(
        str(
            estimate_llm_cost_usd(
                model=profile.model_id,
                prompt_tokens=usage["prompt_tokens"],
                completion_tokens=usage["completion_tokens"],
            )
        )
    )
    assert record.amount == expected
    observed = observer.observe()
    assert observed.producer_spent_usd == expected
    assert observed.producer_events[0][0] == record.event_id
    assert observed.run_binding == binding
    assert response.content == json.loads(dict(profile.response_rows)["draft"])["raw_response"]
    assert "n5_usd_price_not_established" in observed.limitations


def test_provider_descriptor_tracks_declared_usage_basis_without_rewriting_stage_rows(
    tmp_path,
):
    from dataclasses import replace

    from polisyos.scientist.orchestration.llm._n4_request import _STAGES
    from tests._helpers.controlled_candidate_profile import (
        FIXED_FIXTURE_USAGE_BASIS,
        SOURCE_COUNTER_USAGE_BASIS,
        SyntheticCandidateProviderProfile,
    )

    model_id = "synthetic-test-model"
    response_rows = tuple(
        (
            stage,
            json.dumps(
                {
                    "legacy_counter_availability": "not_established",
                    "parent_response_hash": "sha256:" + "a" * 64,
                    "parent_role": stage,
                    "raw_response": json.dumps({"stage": stage}),
                    "raw_response_hash": gy_content_hash(json.dumps({"stage": stage})),
                    "source_model_id": model_id,
                    "status": "success",
                    "usage": {
                        "completion_tokens": 32,
                        "prompt_tokens": 64,
                        "total_tokens": 96,
                        "usage_status": "known",
                    },
                    "usage_declaration": "new_synthetic_test_input_not_provider_measurement",
                },
                sort_keys=True,
            ),
        )
        for stage in sorted(_STAGES)
    )
    profile = SyntheticCandidateProviderProfile(
        model_id=model_id,
        profile_selection_ref="sha256:" + "b" * 64,
        source_recording_id="synthetic-test-source",
        source_recording_content_hash="sha256:" + "c" * 64,
        controlled_recording_content_hash="sha256:" + "d" * 64,
        response_rows=response_rows,
        evidence_root=tmp_path,
    )
    assert profile.descriptor()["usage_basis"] == SOURCE_COUNTER_USAGE_BASIS

    fixed_profile = replace(profile, usage_basis=FIXED_FIXTURE_USAGE_BASIS)
    assert fixed_profile.descriptor()["usage_basis"] == FIXED_FIXTURE_USAGE_BASIS
    assert fixed_profile.response_rows == profile.response_rows == response_rows
    assert fixed_profile.descriptor()["stages"] == profile.descriptor()["stages"]


def test_controlled_candidate_provider_rejects_another_overlay_parent(tmp_path):
    from tests._helpers.controlled_candidate_profile import (
        _controlled_registered_tax_recording,
        synthetic_controlled_candidate_provider_profile,
    )

    recording = load_served_wdi_generation_recording()
    problem = _current_compiler_problem(recording)
    controlled = _controlled_registered_tax_recording(
        recording, outcome_variable=problem.outcome_of_interest.target_variable
    )
    controlled["derived_from_content_hash"] = "sha256:" + "0" * 64
    controlled["recording_content_hash"] = gy_content_hash(
        {key: value for key, value in controlled.items() if key != "recording_content_hash"}
    )
    with pytest.raises(ValueError, match="synthetic_provider_controlled_parent_mismatch"):
        synthetic_controlled_candidate_provider_profile(
            recording, controlled, problem=problem, evidence_root=tmp_path / "exchanges"
        )
    assert not (tmp_path / "exchanges").exists()
