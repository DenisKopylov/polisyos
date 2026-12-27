"""Tests for optional GonkaGate response-healing in JSON-only agent paths."""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

import jax
import pytest

import polisyos.scientist.agent.formalizer as formalizer_module
from polisyos.core.llm.settlement import LLMManagedProducerOutcomeError
from polisyos.foundry.agent_sim.agents import AdaptiveAgentMechanism
from polisyos.foundry.agent_sim.state import GlobalState
from polisyos.ir.kernel import (
    DEFAULT_CONSTRAINT_REGISTRY,
    DEFAULT_MECHANISM_REGISTRY,
    DEFAULT_MERGE_RULE_REGISTRY,
    DEFAULT_METRIC_REGISTRY,
    DEFAULT_SELECTOR_FIELD_REGISTRY,
    DEFAULT_SLOT_REGISTRY,
    DEFAULT_UNITS_REGISTRY,
)
from polisyos.ir.linker import LinkSeverity, link_trinity
from polisyos.ir.registry.registry_fragments import RegistryBundle
from polisyos.scientist.agent.formalizer import (
    FormalizerSchemaValidationError,
    LLMFormalizerAgent,
    MockFormalizerAgent,
    build_final_policy_claims_report,
    create_mock_draft,
)
from polisyos.scientist.agent.pi import LLMPIAgent
from polisyos.scientist.orchestration.llm.gateway_client import GatewayLLMResponse, GatewayUsage


def _default_registries() -> RegistryBundle:
    return RegistryBundle(
        mechanisms=DEFAULT_MECHANISM_REGISTRY,
        slots=DEFAULT_SLOT_REGISTRY,
        merge_rules=DEFAULT_MERGE_RULE_REGISTRY,
        selector_fields=DEFAULT_SELECTOR_FIELD_REGISTRY,
        units=DEFAULT_UNITS_REGISTRY,
        metrics=DEFAULT_METRIC_REGISTRY,
        constraints=DEFAULT_CONSTRAINT_REGISTRY,
    )


class _FakeJSONLLMClient:
    def __init__(self, payload: dict[str, object] | str) -> None:
        self.payload = payload
        self.calls: list[dict[str, object]] = []

    async def generate(self, **kwargs):
        self.calls.append(dict(kwargs))
        return GatewayLLMResponse(
            content=(self.payload if isinstance(self.payload, str) else json.dumps(self.payload)),
            usage=GatewayUsage(),
            raw={},
        )


class _FailingLLMClient:
    def __init__(self) -> None:
        self.calls: list[dict[str, object]] = []

    async def generate(self, **kwargs):
        self.calls.append(dict(kwargs))
        raise RuntimeError("provider unavailable")


class _BareMarkerJSONLLMClient(_FakeJSONLLMClient):
    def __init__(
        self,
        payload: dict[str, object] | str,
        *,
        delay_s: float = 0.0,
        error: Exception | None = None,
    ) -> None:
        super().__init__(payload)
        self.delay_s = delay_s
        self.error = error
        self.capability_requests: list[dict[str, object]] = []

    def _has_owned_prepared_transport(self, request_args: dict[str, object]) -> bool:
        self.capability_requests.append(dict(request_args))
        return True

    async def generate(self, **kwargs):
        self.calls.append(dict(kwargs))
        if self.delay_s:
            await asyncio.sleep(self.delay_s)
        if self.error is not None:
            raise self.error
        return GatewayLLMResponse(
            content=(self.payload if isinstance(self.payload, str) else json.dumps(self.payload)),
            usage=GatewayUsage(),
            raw={},
        )


@pytest.mark.asyncio
async def test_pi_agent_can_attach_response_healing_plugin():
    client = _FakeJSONLLMClient(
        {
            "problem_frame": {
                "frame_id": "pf_test",
                "domain": "economic",
                "problem_statement": "Reduce poverty",
                "actors": ["government"],
                "goals": ["Improve welfare"],
                "constraints": ["Budget cap"],
                "success_criteria": {"metric": "income"},
                "assumptions": ["Stable macro conditions"],
            }
        }
    )

    agent = LLMPIAgent(client, enable_response_healing=True)
    frame = await agent.create_problem_frame("Reduce poverty")

    assert frame.frame_id == "pf_test"
    assert client.calls[0]["plugins"] == [{"id": "response-healing"}]
    assert client.calls[0]["response_format"] == {"type": "json_object"}
    assert "tools" not in client.calls[0]


@pytest.mark.asyncio
async def test_pi_agent_parses_think_prefixed_problem_frame() -> None:
    payload = {
        "problem_frame": {
            "frame_id": "pf_think_prefixed",
            "domain": "education",
            "problem_statement": "Improve school completion.",
            "actors": ["students"],
            "goals": ["Increase completion"],
        }
    }
    client = _FakeJSONLLMClient("<think>frame reasoning</think>" + json.dumps(payload))

    frame = await LLMPIAgent(client).create_problem_frame("Improve school completion")

    assert frame.frame_id == "pf_think_prefixed"
    assert frame.domain == "education"


@pytest.mark.asyncio
async def test_pi_agent_parses_think_prefixed_subtasks() -> None:
    payload = {
        "sub_tasks": [
            {
                "task_id": "task_real",
                "description": "Draft a candidate intervention.",
                "target_agent": "DRAFTER",
                "priority": "high",
            }
        ]
    }
    client = _FakeJSONLLMClient("<think>task reasoning</think>" + json.dumps(payload))

    tasks = await LLMPIAgent(client).decompose_task("Improve school completion")

    assert [task.task_id for task in tasks] == ["task_real"]


@pytest.mark.asyncio
async def test_formalizer_agent_can_attach_response_healing_plugin():
    draft = create_mock_draft(draft_id="draft_test")
    bundle = await MockFormalizerAgent().formalize(draft)
    client = _FakeJSONLLMClient(bundle.model_dump(mode="json"))

    agent = LLMFormalizerAgent(client, enable_response_healing=True)
    formalized = await agent.formalize(draft)

    assert formalized.schema_version == bundle.schema_version
    assert client.calls[0]["plugins"] == [{"id": "response-healing"}]
    assert client.calls[0]["response_format"] == {"type": "json_object"}
    assert "tools" not in client.calls[0]


@pytest.mark.asyncio
async def test_llm_formalizer_parses_think_prefixed_bundle_without_fallback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    draft = create_mock_draft(draft_id="draft_think_prefixed_formalizer")
    expected = await MockFormalizerAgent().formalize(draft)
    raw = "<think>formalizer reasoning</think>" + json.dumps(expected.model_dump(mode="json"))

    async def _unexpected_fallback(*args: object, **kwargs: object) -> object:
        del args, kwargs
        raise AssertionError("think-prefixed formalizer output entered mock fallback")

    monkeypatch.setattr(MockFormalizerAgent, "formalize", _unexpected_fallback)

    formalized = await LLMFormalizerAgent(_FakeJSONLLMClient(raw)).formalize(draft)

    assert formalized == expected


def test_intervention_claims_keep_only_their_own_identity_and_support() -> None:
    draft = create_mock_draft(draft_id="scoped_interventions")
    draft.claim_supports = []
    draft.interventions = [
        {"intervention_id": "subsidy", "description": "Grant", "norm_refs": ["rule_a"]},
        {"name": "subsidy_alias", "description": "Review"},
        {"description": "Grant", "grounding": {"norm_refs": ["rule_b"]}},
        {"intervention_id": "subsidy", "description": "Grant", "norm_refs": ["rule_a"]},
    ]
    first, second, third = build_final_policy_claims_report(draft=draft)["major_claims"]
    assert first["intervention_id"] == "subsidy"
    assert first["norm_refs"] == ["rule_a"]
    assert "intervention_id" not in second and "intervention_id" not in third
    assert second["grounding"]["norm_refs"] == [] and "norm_refs" not in second
    assert third["norm_refs"] == ["rule_b"]


@pytest.mark.asyncio
async def test_formalizer_emits_structured_final_policy_claims_from_draft_supports():
    draft = create_mock_draft(draft_id="draft_structured_claims")
    draft.claim_supports = [
        {
            "claim_id": "major_rec",
            "claim_family": "policy_recommendation",
            "major": True,
            "claim": "Target wartime credit support to eligible MSMEs.",
            "data_refs": ["production-msme-panel"],
            "method_refs": ["causal.difference_in_differences"],
            "norm_refs": ["norm.ua.credit_eligibility"],
        },
        {
            "claim_id": "minor_note",
            "claim_family": "implementation",
            "major": "minor",
            "text": "Publish monitoring updates during rollout.",
            "no_grounding_rationale": "Implementation note; no new empirical claim.",
        },
    ]

    bundle = await MockFormalizerAgent().formalize(draft)
    report = build_final_policy_claims_report(draft=draft, trinity_bundle=bundle)

    assert report["schema_version"] == "policyos.scientist.final_policy_claims.v1"
    assert report["extraction_status"] == "pass"
    assert report["summary"]["major_claim_count"] == 1
    assert report["major_claims"][0]["claim_id"] == "major_rec"
    assert report["claims"][0]["claim_family"] == "recommendation"
    assert report["claims"][0]["major"] is True
    assert report["claims"][1]["claim_family"] == "implementation"
    assert report["claims"][1]["major"] is False
    assert (
        report["claims"][1]["grounding"]["no_grounding_rationale"]
        == "Implementation note; no new empirical claim."
    )


@pytest.mark.asyncio
async def test_llm_formalizer_heals_common_model_spec_enum_aliases():
    draft = create_mock_draft(draft_id="draft_model_spec_aliases")
    bundle = await MockFormalizerAgent().formalize(draft)
    payload = bundle.model_dump(mode="json")
    payload["model_spec"]["agent_config"]["interaction_topology"] = "well_mixed"
    payload["model_spec"]["fidelity_level"] = "medium"

    formalized = await LLMFormalizerAgent(_FakeJSONLLMClient(payload)).formalize(draft)

    assert formalized.model_spec.agent_config.interaction_topology == "random"
    assert formalized.model_spec.fidelity_level.value == "hybrid"
    assert (
        "schema_healed:model_spec.agent_config.interaction_topology:well_mixed->random"
        in formalized.model_spec.notes
    )
    assert "schema_healed:model_spec.fidelity_level:medium->hybrid" in formalized.model_spec.notes


@pytest.mark.asyncio
async def test_llm_formalizer_strict_mode_fails_on_schema_healing_aliases() -> None:
    draft = create_mock_draft(draft_id="draft_model_spec_aliases_strict")
    bundle = await MockFormalizerAgent().formalize(draft)
    payload = bundle.model_dump(mode="json")
    payload["model_spec"]["agent_config"]["interaction_topology"] = "well_mixed"
    payload["model_spec"]["fidelity_level"] = "medium"
    client = _FakeJSONLLMClient(payload)

    with pytest.raises(FormalizerSchemaValidationError) as exc_info:
        await LLMFormalizerAgent(
            client,
            schema_healing_mode="strict",
        ).formalize(draft)

    error = exc_info.value
    assert len(client.calls) == 1
    assert error.failure["code"] == "llm_formalizer_schema_validation_failed"
    assert error.failure["layer"] == "llm_formalizer"
    assert error.failure["phase"] == "schema_healing"
    assert error.failure["retryable"] is False
    assert "Fix the formalizer prompt/output schema" in error.failure["next_action"]
    assert error.field_errors == [
        {
            "path": "model_spec.agent_config.interaction_topology",
            "raw": "well_mixed",
            "normalized": "random",
            "note": "schema_healed:model_spec.agent_config.interaction_topology:well_mixed->random",
        },
        {
            "path": "model_spec.fidelity_level",
            "raw": "medium",
            "normalized": "hybrid",
            "note": "schema_healed:model_spec.fidelity_level:medium->hybrid",
        },
    ]


@pytest.mark.asyncio
async def test_llm_formalizer_canonicalizes_common_production_metric_aliases():
    draft = create_mock_draft(draft_id="draft_metric_aliases")
    bundle = await MockFormalizerAgent().formalize(draft)
    payload = bundle.model_dump(mode="json")
    payload["problem_frame"]["objectives"] = [
        {"objective_id": "finance", "metric_id": "msme_credit_volume", "direction": "maximize"}
    ]

    formalized = await LLMFormalizerAgent(_FakeJSONLLMClient(payload)).formalize(draft)

    assert formalized.problem_frame.objectives[0].metric_id == "msme_loan_volume"
    assert (
        "schema_healed:problem_frame.objectives[0].metric_id:msme_credit_volume->msme_loan_volume"
    ) in formalized.problem_frame.notes


@pytest.mark.asyncio
async def test_empty_draft_cannot_gain_a_subsidy_through_fallback_or_repair(tmp_path):
    """Keep an empty proposal unresolved through deterministic fallback, repair and CAS."""
    from polisyos.core.artifacts import FileSystemCAS
    from polisyos.scientist.policy_design.schema import (
        PolicyCandidateSchema,
        load_policy_candidate_schema,
        persist_policy_candidate_schema,
    )

    draft = create_mock_draft(
        draft_id="empty_policy", narrative="Снизить расходы без субсидий", interventions=[]
    )
    client = _FailingLLMClient()
    agent = LLMFormalizerAgent(client)
    result = await agent.formalize(draft)
    assert not result.policy_spec.interventions
    assert "formalizer_no_interventions_proposed" in result.policy_spec.notes
    valid, errors = await agent.validate_structure(result)
    assert not valid and "No interventions defined" in errors
    repaired = await agent.repair_ir(result, errors)
    assert not repaired.policy_spec.interventions
    assert not repaired.policy_spec.parameters
    store = FileSystemCAS(tmp_path / "cas")
    ref = persist_policy_candidate_schema(
        store, PolicyCandidateSchema.from_trinity_bundle(repaired), return_selected_profile=True
    )
    reopened = load_policy_candidate_schema(FileSystemCAS(tmp_path / "cas"), ref)
    assert reopened.trinity_bundle.problem_frame.narrative == draft.narrative
    assert not reopened.trinity_bundle.policy_spec.interventions
    assert not reopened.rollout_plan
    assert await agent.validate_structure(reopened.trinity_bundle) == (False, errors)


@pytest.mark.asyncio
async def test_draft_with_no_mechanism_cannot_default_to_a_subsidy():
    draft = create_mock_draft(
        draft_id="missing_kind", interventions=[{"description": "Review options"}]
    )
    with pytest.raises(FormalizerSchemaValidationError, match="no declared mechanism") as error:
        await MockFormalizerAgent().formalize(draft)
    assert error.value.field_errors == [{"path": "interventions[0].kind", "error": "missing_kind"}]


@pytest.mark.asyncio
async def test_model_cannot_restore_a_removed_measure_to_an_empty_draft():
    prior = create_mock_draft(draft_id="prior_proposal")
    model_proposal = await MockFormalizerAgent().formalize(prior)
    assert model_proposal.policy_spec.interventions
    revised = create_mock_draft(
        draft_id="removed_proposal", narrative="Proceed without subsidies", interventions=[]
    )
    client = _FakeJSONLLMClient(model_proposal.model_dump(mode="json"))
    agent = LLMFormalizerAgent(client)
    result = await agent.formalize(revised)
    assert not result.policy_spec.interventions
    assert not client.calls
    assert result.problem_frame.narrative == revised.narrative


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("params", "reason"),
    [
        ({}, "missing_rate"),
        ({"rate": "NaN"}, "invalid_rate"),
        ({"rate": False}, "invalid_rate"),
        ({"rate": "120%"}, "invalid_rate"),
        ({"rate": "0.2", "subsidy_rate": "30%"}, "conflicting_rates"),
    ],
)
async def test_rate_bound_actions_refuse_unestablished_or_conflicting_values(params, reason):
    draft = create_mock_draft(interventions=[{"kind": "tax_subsidy", "params": params}])
    with pytest.raises(FormalizerSchemaValidationError, match=reason):
        await MockFormalizerAgent().formalize(draft)
    original = create_mock_draft()
    response = (await MockFormalizerAgent().formalize(original)).model_dump(mode="json")
    action = response["policy_spec"]["interventions"][0]
    action["params"] = params
    response["policy_spec"]["parameters"] = []
    with pytest.raises(FormalizerSchemaValidationError, match=reason):
        await LLMFormalizerAgent(_FakeJSONLLMClient(response)).formalize(original)


@pytest.mark.asyncio
async def test_explicit_zero_rate_survives_repair_and_has_no_estimated_rate_assumption():
    draft = create_mock_draft(
        interventions=[{"kind": "income_tax", "params": {"rate": "0", "coverage_rate": "0%"}}]
    )
    agent = MockFormalizerAgent()
    bundle = await agent.repair_ir(await agent.formalize(draft), ["Review rate"])
    assert bundle.policy_spec.interventions[0].params["rate"] == "0"
    assert not any(a.assumption_type.value == "parametric" for a in bundle.model_spec.assumptions)


@pytest.mark.asyncio
async def test_saved_candidate_keeps_distinct_instruments_and_amounts(tmp_path):
    from polisyos.core.artifacts import FileSystemCAS
    from polisyos.scientist.policy_design.schema import (
        PolicyCandidateSchema,
        load_policy_candidate_schema,
        persist_policy_candidate_schema,
    )

    store = FileSystemCAS(tmp_path / "cas")
    cases = [
        ("direct_grant", {"grant_amount": "5"}),
        ("direct_grant", {"grant_amount": "500"}),
        ("direct-grant", {"grant_rate": "10%"}),
        ("credit_guarantee", {"aggregate_exposure_cap": {"amount": "500", "currency": "EUR"}}),
        ("tax_subsidy", {"rate": "0.1"}),
    ]
    refs = set()
    for kind, params in cases:
        draft = create_mock_draft(
            draft_id="grant",
            interventions=[{"intervention_id": "support", "kind": kind, "params": params}],
        )
        bundle = await MockFormalizerAgent().formalize(draft)
        ref = persist_policy_candidate_schema(
            store, PolicyCandidateSchema.from_trinity_bundle(bundle), return_selected_profile=True
        )
        refs.add(str(ref.artifact_id))
        saved = load_policy_candidate_schema(FileSystemCAS(tmp_path / "cas"), ref)
        (action,) = saved.trinity_bundle.policy_spec.interventions
        if kind == "direct-grant":
            assert action.kind.startswith("unbound_")
            assert action.params == {**params, "candidate_lever_id": kind}
            response = bundle.model_dump(mode="json")
            response["policy_spec"]["interventions"][0].update(kind=kind, params=params)
            agent = LLMFormalizerAgent(_FakeJSONLLMClient(response), schema_healing_mode="audit")
            candidate = await agent.formalize(draft)
            assert candidate.policy_spec.interventions == [action]
            calls = (
                SimpleNamespace(role_hint="formalizer", status="success", parsed_json=response),
            )
            assert (
                formalizer_module.trinity_bundle_formalizer_generator_path(
                    candidate, recorded_calls=calls
                )
                == "model_generated"
            )
            strict = LLMFormalizerAgent(_FakeJSONLLMClient(response), schema_healing_mode="strict")
            with pytest.raises(FormalizerSchemaValidationError, match="strict mode"):
                await strict.formalize(draft)
        else:
            assert (action.kind, action.params) == (kind, params)
        assert not any(
            a.source == "formalizer.scenario_rate"
            for a in saved.trinity_bundle.model_spec.assumptions
        )
        _, report = link_trinity(saved.trinity_bundle, _default_registries())
        assert report.ok is (kind == "tax_subsidy")
        if not report.ok:
            assert any(i.code == "unknown_mechanism" for i in report.issues)
    assert len(refs) == len(cases)


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["kind", "rate", "cap", "expiry", "extra", "remove"])
async def test_model_cannot_replace_a_structured_action_or_drop_a_term(change):
    draft = create_mock_draft(
        interventions=[
            {
                "intervention_id": "households",
                "kind": "income_tax",
                "params": {"rate": "20%", "cap": "50", "valid_until": "2028-01-01"},
            }
        ]
    )
    response = (await MockFormalizerAgent().formalize(draft)).model_dump(mode="json")
    item = response["policy_spec"]["interventions"][0]
    assert item["params"] == {"rate": "0.2", "cap": "50", "valid_until": "2028-01-01"}
    response["policy_spec"]["parameters"] = []
    if change == "kind":
        item["kind"] = "tax_subsidy"
    elif change == "rate":
        item["params"]["rate"] = "0.3"
    elif change == "cap":
        item["params"].pop("cap")
    elif change == "expiry":
        item["params"]["valid_until"] = "2027-01-01"
    elif change == "extra":
        item["unresolved_condition"] = "term outside the schema"
    else:
        response["policy_spec"]["interventions"] = []
    with pytest.raises(FormalizerSchemaValidationError) as failure:
        await LLMFormalizerAgent(_FakeJSONLLMClient(response)).formalize(draft)
    assert failure.value.field_errors[0]["path"].startswith("policy_spec.interventions")


@pytest.mark.asyncio
@pytest.mark.parametrize("label", ["migrant_households", "grant_window", "mobile_households"])
async def test_structured_draft_preserves_the_declared_tax_and_prose(label):
    draft = create_mock_draft(
        interventions=[
            {
                "intervention_id": label,
                "kind": "income_tax",
                "params": {"rate": "20%"},
                "notes": ["No grant is being proposed."],
                "description": "Income tax",
            }
        ]
    )
    (action,) = (await MockFormalizerAgent().formalize(draft)).policy_spec.interventions
    assert action.kind == "income_tax"
    assert action.params == {"rate": "0.2"}
    assert "No grant is being proposed." in action.notes


@pytest.mark.asyncio
@pytest.mark.parametrize("retries", [0, 1, 2])
async def test_formalizer_falls_back_when_gateway_fails(monkeypatch, retries):
    monkeypatch.setenv("POLISYOS_FORMALIZER_LLM_RETRIES", str(retries))
    monkeypatch.setenv("POLISYOS_FORMALIZER_LLM_TIMEOUT_S", "1")
    draft = create_mock_draft(draft_id="draft_gateway_down")
    client = _FailingLLMClient()

    bundle = await LLMFormalizerAgent(client).formalize(draft)

    assert len(client.calls) == retries + 1
    assert client.calls[0]["timeout"] == 1.0
    assert bundle.schema_version
    assert bundle.policy_spec.interventions


@pytest.mark.asyncio
async def test_formalizer_ignores_untrusted_client_managed_marker(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    draft = create_mock_draft(draft_id="draft_untrusted_managed_marker")
    expected = await MockFormalizerAgent().formalize(draft)
    client = _BareMarkerJSONLLMClient(
        expected.model_dump(mode="json"),
        delay_s=0.02,
    )
    agent = LLMFormalizerAgent(client)
    agent._timeout_s = 0.001
    observed_outer_timeouts: list[float] = []

    async def _record_outer_wait(awaitable: object, *, timeout: float) -> object:
        observed_outer_timeouts.append(timeout)
        return await awaitable  # type: ignore[misc]

    monkeypatch.setattr(
        formalizer_module,
        "asyncio",
        SimpleNamespace(wait_for=_record_outer_wait),
    )

    result = await agent.formalize(draft)

    assert result == expected
    assert len(client.calls) == 1
    assert client.capability_requests == []
    assert client.calls[0]["timeout"] == 0.001
    assert observed_outer_timeouts == [5.001]


@pytest.mark.asyncio
async def test_formalizer_propagates_managed_settlement_failure_without_fallback() -> None:
    expected_error = LLMManagedProducerOutcomeError("managed_settlement_not_committed")
    client = _BareMarkerJSONLLMClient("{}", error=expected_error)

    with pytest.raises(LLMManagedProducerOutcomeError) as exc_info:
        await LLMFormalizerAgent(client).formalize(
            create_mock_draft(draft_id="draft_managed_settlement_failure")
        )

    assert exc_info.value is expected_error
    assert len(client.calls) == 1


@pytest.mark.asyncio
async def test_mock_formalizer_canonicalizes_float_params_for_trinity_contract():
    draft = create_mock_draft(
        draft_id="draft_float_params",
        interventions=[
            {
                "kind": "adaptive_agent",
                "params": {
                    "adjustment_trigger": "security_risk > 0.6",
                    "learning_rate": 0.01,
                    "policy_model": {"temperature": 0.25},
                    "action_space": {
                        "type": "discrete",
                        "actions": ["monitor", "support"],
                        "affects": ["agents.income"],
                        "bands": [0.1, 1],
                    },
                },
            }
        ],
    )

    bundle = await MockFormalizerAgent().formalize(draft)
    params = bundle.policy_spec.interventions[0].params

    assert params["adjustment_trigger"] == "security_risk > 0.6"
    assert params["learning_rate"] == "0.01"
    assert params["policy_model"]["temperature"] == "0.25"
    assert params["action_space"]["bands"] == ["0.1", 1]


@pytest.mark.asyncio
async def test_mock_formalizer_deduplicates_normalized_intervention_ids():
    draft = create_mock_draft(
        draft_id="draft_duplicate_interventions",
        interventions=[
            {
                "intervention_id": "intervention",
                "kind": "grant",
                "params": {"amount": 100},
            },
            {
                "intervention_id": "Intervention",
                "kind": "credit",
                "params": {"guarantee_rate": "0.7"},
            },
        ],
    )

    bundle = await MockFormalizerAgent().formalize(draft)
    intervention_ids = [
        intervention.intervention_id for intervention in bundle.policy_spec.interventions
    ]
    parameter_intervention_ids = {
        parameter.intervention_id for parameter in bundle.policy_spec.parameters
    }

    assert len(intervention_ids) == len(set(intervention_ids))
    assert intervention_ids[0] == "intervention"
    assert intervention_ids[1].startswith("intervention_2_")
    assert parameter_intervention_ids == set(intervention_ids)


@pytest.mark.asyncio
async def test_formalizer_normalizes_generated_mechanism_params_for_trinity_linker():
    draft = create_mock_draft(
        draft_id="draft_generated_param_aliases",
        interventions=[
            {
                "intervention_id": "tax_relief",
                "kind": "tax_subsidy",
                "params": {
                    "rate": 0.2,
                    "duration_years": 3,
                },
            },
            {
                "intervention_id": "wage_support",
                "kind": "tax_subsidy",
                "params": {
                    "subsidy_rate": "25%",
                    "monthly_cap_usd": 500,
                },
            },
            {
                "intervention_id": "risk_scoring",
                "kind": "adaptive_agent",
                "params": {
                    "risk_weight_energy": 0.4,
                    "min_score_for_support": 0.65,
                },
            },
        ],
    )

    bundle = await MockFormalizerAgent().formalize(draft)
    _, report = link_trinity(bundle, _default_registries())
    errors = [issue for issue in report.issues if issue.severity == LinkSeverity.ERROR]

    assert {i.path[-1] for i in errors if i.code == "missing_param"} == {
        "observation_space",
        "action_space",
        "utility",
    }
    assert bundle.policy_spec.interventions[0].params["rate"] == "0.2"
    assert bundle.policy_spec.interventions[0].params["duration_years"] == 3
    assert bundle.policy_spec.interventions[1].params["rate"] == "0.25"
    assert bundle.policy_spec.interventions[1].params == {"rate": "0.25", "monthly_cap_usd": 500}
    assert bundle.policy_spec.interventions[2].params == {
        "risk_weight_energy": "0.4",
        "min_score_for_support": "0.65",
    }


@pytest.mark.asyncio
async def test_formalizer_normalizes_adaptive_agent_params_for_runtime_execution():
    draft = create_mock_draft(
        draft_id="draft_adaptive_runtime_targets",
        interventions=[
            {
                "intervention_id": "adaptive_wartime_router",
                "kind": "adaptive_agent",
                "params": {
                    "observation_space": [
                        "agents.income",
                        "cells.distress_score",
                        "government.balance",
                    ],
                    "action_space": {
                        "type": "discrete",
                        "actions": ["no_support", "basic_support", "intensive_support"],
                        "affects": [
                            "agents.income",
                            "government.balance",
                            "policy.tax_rate",
                        ],
                    },
                    "utility": "maximize(msme_resilience) - fiscal_cost",
                },
            }
        ],
    )

    with pytest.raises(FormalizerSchemaValidationError, match="Unresolved agent utility"):
        await MockFormalizerAgent().formalize(draft)
    proposal = draft.interventions[0]["params"]
    proposal["utility"] = "crra"
    limited = await MockFormalizerAgent().formalize(draft)
    incomplete = limited.policy_spec.interventions[0].params
    assert incomplete["observation_space"] == proposal["observation_space"]
    assert incomplete["action_space"]["affects"] == proposal["action_space"]["affects"]
    _, report = link_trinity(limited, _default_registries())
    assert not report.ok
    proposal["observation_space"] = ["agents.income"]
    proposal["action_space"]["affects"] = ["agents.income"]
    bundle = await MockFormalizerAgent().formalize(draft)
    params = bundle.policy_spec.interventions[0].params

    assert params["observation_space"] == ["agents.income"]
    assert params["action_space"]["affects"] == ["agents.income"]
    assert params["action_space"]["n_categories"] == 3
    assert params["utility"] == "crra"

    mechanism = AdaptiveAgentMechanism(**params, init_opt=False)
    state = GlobalState.empty(4, seed=20260509)
    patches, _ = mechanism.emit_patches(state, jax.random.PRNGKey(20260509))

    assert set(patches) == {"agents.income"}


@pytest.mark.asyncio
@pytest.mark.parametrize("goal", ["maximize_aid_efficiency", "maximize_survival_and_fairness"])
async def test_policy_goal_cannot_become_agent_utility(goal):
    draft = create_mock_draft(
        interventions=[{"kind": "adaptive_agent", "params": {"utility": goal}}]
    )
    with pytest.raises(FormalizerSchemaValidationError) as failure:
        await MockFormalizerAgent().formalize(draft)
    assert failure.value.field_errors == [
        {"path": "params.utility", "error": "unsupported_agent_utility", "raw": goal}
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["learning_rate", "lost_note", "false_seed"])
async def test_model_cannot_add_registered_behavior_or_drop_source_notes(change):
    draft = create_mock_draft(
        interventions=[
            {
                "kind": "adaptive_agent",
                "notes": ["Check group membership before execution."],
                "params": {
                    "observation_space": ["agents.income"],
                    "action_space": {"type": "continuous", "dim": 1, "affects": ["agents.income"]},
                    "utility": "crra",
                },
            }
        ]
    )
    response = (await MockFormalizerAgent().formalize(draft)).model_dump(mode="json")
    action = response["policy_spec"]["interventions"][0]
    if change == "lost_note":
        action["notes"] = []
    elif change == "false_seed":
        action["params"]["seed"] = 4
    else:
        action["params"]["learning_rate"] = "0.9"
    # These optional settings are legal in the mechanism registry. Only the
    # contract with the original proposal can distinguish the introduced change.
    with pytest.raises(FormalizerSchemaValidationError, match="declared intervention"):
        await LLMFormalizerAgent(_FakeJSONLLMClient(response)).formalize(draft)


@pytest.mark.asyncio
async def test_target_population_and_untyped_limit_cannot_fall_back_to_unrestricted_tax():
    draft = create_mock_draft(
        interventions=[
            {
                "mechanism_type": "income_tax",
                "target_population": "workers in district A",
                "annual_cap": {"amount": "30", "currency": "EUR"},
                "parameters": {"rate": "20%"},
            }
        ]
    )
    with pytest.raises(FormalizerSchemaValidationError) as missing:
        await MockFormalizerAgent().formalize(draft)
    assert missing.value.field_errors == [
        {
            "path": "interventions[0].params.target_population",
            "error": "unresolved_target_population",
        }
    ]
    assert draft.interventions[0]["target_population"] == "workers in district A"

    # An independently declared, scoped version is a separate input. It still
    # has to preserve the annual cap, even before the executor supports it.
    scoped = dict(draft.interventions[0])
    population = scoped.pop("target_population")
    scoped["target"] = {"kind": "predicate", "field": "id", "operator": "==", "value": 7}
    revised = create_mock_draft(interventions=[scoped])
    bundle = await MockFormalizerAgent().formalize(revised)
    assert bundle.policy_spec.interventions[0].params["annual_cap"] == {
        "amount": "30",
        "currency": "EUR",
    }
    response = bundle.model_dump(mode="json")
    resolved = await LLMFormalizerAgent(_FakeJSONLLMClient(response)).formalize(revised)
    assert (
        resolved.policy_spec.interventions[0].target == bundle.policy_spec.interventions[0].target
    )
    action = response["policy_spec"]["interventions"][0]
    action["target"]["value"] = "all"
    with pytest.raises(FormalizerSchemaValidationError) as dropped:
        await LLMFormalizerAgent(_FakeJSONLLMClient(response)).formalize(draft)
    assert dropped.value.field_errors[0]["path"].endswith(".target_population")
    action["params"]["target_population"] = population
    for guessed in ("all", 7):
        action["target"]["value"] = guessed
        with pytest.raises(FormalizerSchemaValidationError) as echoed:
            await LLMFormalizerAgent(_FakeJSONLLMClient(response)).formalize(draft)
        assert echoed.value.field_errors == missing.value.field_errors


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["income_tax", "new_candidate_mechanism"])
async def test_nested_population_cannot_authorize_an_all_selector(kind):
    draft = create_mock_draft(
        interventions=[{"kind": kind, "params": {"rate": "0.2", "target_population": "group"}}]
    )
    with pytest.raises(FormalizerSchemaValidationError) as error:
        await MockFormalizerAgent().formalize(draft)
    assert error.value.field_errors[0]["error"] == "unresolved_target_population"


@pytest.mark.asyncio
async def test_equivalent_schedule_preserves_action_but_shorter_one_conflicts():
    draft = create_mock_draft(
        interventions=[
            {
                "kind": "income_tax",
                "schedule": {"start_step": 3, "duration_steps": 2},
                "params": {"rate": "20%"},
            }
        ]
    )
    response = (await MockFormalizerAgent().formalize(draft)).model_dump(mode="json")
    action = response["policy_spec"]["interventions"][0]
    action["schedule"] = {"start_step": 3, "end_step": 4}
    same = await LLMFormalizerAgent(_FakeJSONLLMClient(response)).formalize(draft)
    assert same.policy_spec.interventions[0].schedule.end_step == 4
    action["schedule"]["end_step"] = 3
    with pytest.raises(FormalizerSchemaValidationError) as failure:
        await LLMFormalizerAgent(_FakeJSONLLMClient(response)).formalize(draft)
    assert failure.value.field_errors[0]["path"].endswith(".schedule")


@pytest.mark.asyncio
async def test_explicit_relief_and_a_conflicting_collection_are_distinct():
    draft = create_mock_draft(
        draft_id="draft_tax_relief_semantics",
        interventions=[
            {
                "intervention_id": "adaptive_tax_relief",
                "kind": "income_tax",
                "description": "Reduce effective tax rate for qualifying MSMEs.",
                "params": {
                    "tax_relief_rate": "30%",
                },
            }
        ],
    )

    with pytest.raises(FormalizerSchemaValidationError, match="conflicting_operator"):
        await MockFormalizerAgent().formalize(draft)
    draft.interventions[0]["kind"] = "tax_relief"
    bundle = await MockFormalizerAgent().formalize(draft)
    (action,) = bundle.policy_spec.interventions
    assert (action.kind, action.params) == ("tax_relief", {"tax_relief_rate": "30%"})
    _, report = link_trinity(bundle, _default_registries())
    assert any(i.code == "unknown_mechanism" for i in report.issues)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "actions",
    [
        [("wartime_msme_grant", "tax_subsidy", "0.7")],
        [("ordinary", "tax_subsidy", "0.5")],
        [("first", "income_tax", "0.12"), ("second", "income_tax", "0.18")],
        [("charge", "income_tax", "0.12"), ("support", "tax_subsidy", "0.05")],
    ],
)
async def test_budget_review_cannot_invent_a_wartime_constraint(actions):
    draft = create_mock_draft(
        draft_id="draft_budget_constraint",
        narrative="Reduce waiting times for routine municipal services.",
        interventions=[
            {"intervention_id": key, "kind": kind, "params": {"rate": rate}}
            for key, kind, rate in actions
        ],
    )
    formalizer = MockFormalizerAgent()
    generated = await formalizer.formalize(draft)
    payload = generated.model_dump(mode="json")
    # A model can propose a concrete objective without a wartime rule.
    payload["problem_frame"]["objectives"] = [
        {"objective_id": "queue", "metric_id": "service_wait", "direction": "minimize"}
    ]
    payload["problem_frame"]["soft_constraints"] = []
    result = await LLMFormalizerAgent(_FakeJSONLLMClient(payload)).formalize(draft)
    repaired = await formalizer.repair_ir(result, [])
    for bundle in (generated, result, repaired):
        assert not bundle.problem_frame.soft_constraints
        assert not bundle.problem_frame.hard_constraints
        assert [op.kind for op in bundle.policy_spec.interventions] == [
            kind for _, kind, _ in actions
        ]
    assert result.problem_frame.objectives[0].metric_id == "service_wait"
    assert repaired.problem_frame.objectives == result.problem_frame.objectives

    # A historical, explicitly supplied condition is still readable. It cannot
    # be silently replaced, removed, duplicated or granted executable semantics.
    payload["problem_frame"]["soft_constraints"] = [
        {
            "constraint_id": "wartime_budget_feasibility",
            "constraint_type": "soft",
            "value": "review_required",
            "penalty_weight": "2",
        }
    ]
    historical = await LLMFormalizerAgent(_FakeJSONLLMClient(payload)).formalize(draft)
    restored = await formalizer.repair_ir(historical, [])
    (rule,) = restored.problem_frame.soft_constraints
    assert rule.constraint_id == "wartime_budget_feasibility"
    assert rule.value == "review_required"
    assert rule.penalty_weight == 2
    assert restored.problem_frame.soft_constraints == historical.problem_frame.soft_constraints


@pytest.mark.asyncio
async def test_unbound_objective_survives_fallback_repair_and_candidate_readback(tmp_path):
    from polisyos.core.artifacts import FileSystemCAS
    from polisyos.scientist.agent.critic import MockCriticAgent, create_mock_problem_frame
    from polisyos.scientist.policy_design.schema import (
        PolicyCandidateSchema,
        load_policy_candidate_schema,
        persist_policy_candidate_schema,
    )

    draft = create_mock_draft(
        narrative="Reduce waiting times for residential permits.",
        interventions=[{"kind": "income_tax", "params": {"rate": "0.12"}}],
    )
    agent = LLMFormalizerAgent(_FailingLLMClient())
    result = await agent.formalize(draft)
    assert not result.problem_frame.objectives
    repaired = await agent.repair_ir(result, [])
    ref = persist_policy_candidate_schema(
        FileSystemCAS(tmp_path / "cas"),
        PolicyCandidateSchema.from_trinity_bundle(repaired),
        return_selected_profile=True,
    )
    candidate = load_policy_candidate_schema(FileSystemCAS(tmp_path / "cas"), ref)
    bundle = candidate.trinity_bundle
    assert bundle.problem_frame.narrative == draft.narrative
    assert not bundle.problem_frame.objectives
    assert bundle.policy_spec.interventions[0].kind == "income_tax"
    report = await MockCriticAgent(default_verdict="APPROVE").critique(
        bundle, create_mock_problem_frame()
    )
    assert report.verdict == "NEEDS_REVISION"
    assert any(issue.issue_id == "struct_objectives" for issue in report.issues)


@pytest.mark.asyncio
async def test_generic_support_stays_unbound_across_repair():
    draft = create_mock_draft(
        draft_id="draft_generic_support_mechanisms",
        interventions=[
            {
                "intervention_id": "grant_window",
                "kind": "direct_grant",
                "params": {
                    "grant_amount_min_uah": 50_000,
                    "grant_amount_max_uah": 200_000,
                },
            },
            {
                "intervention_id": "reimbursement_window",
                "kind": "custom_mechanism",
                "params": {
                    "reimbursement_rate": "0.7",
                    "max_reimbursement_uah": 1_000_000,
                },
            },
        ],
    )

    bundle = await MockFormalizerAgent().formalize(draft)
    _, report = link_trinity(bundle, _default_registries())
    errors = [issue for issue in report.issues if issue.severity == LinkSeverity.ERROR]

    assert len([i for i in errors if i.code == "unknown_mechanism"]) == 2
    repaired = await MockFormalizerAgent().repair_ir(bundle, [])
    assert repaired == bundle
    for actual, source in zip(repaired.policy_spec.interventions, draft.interventions, strict=True):
        assert actual.kind == source["kind"]
        assert actual.params == source["params"]
    assert not any(a.source == "formalizer.scenario_rate" for a in repaired.model_spec.assumptions)


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["credit_guarantee", "direct_grant"])
async def test_unbound_candidate_keeps_declared_operator_and_budget(kind: str) -> None:
    draft = create_mock_draft(draft_id="draft_candidate_budget")
    payload = (await MockFormalizerAgent().formalize(draft)).model_dump(mode="json")
    cap = {"amount": "10000000000", "currency": "UAH"}
    payload["policy_spec"]["parameters"] = []
    payload["policy_spec"]["interventions"] = [
        {
            "intervention_id": "candidate_budget",
            "kind": kind,
            "target": {"kind": "predicate", "field": "id", "operator": "==", "value": "all"},
            "schedule": {"start_step": 0, "duration_steps": 1},
            "params": {"aggregate_exposure_cap": cap, "target_world_slot": "credit_access"},
        }
    ]
    draft.interventions = payload["policy_spec"]["interventions"]
    declared = frozenset({kind})
    candidate = await LLMFormalizerAgent(
        _FakeJSONLLMClient(payload), candidate_operator_kinds=declared
    ).formalize(draft)
    ordinary = await LLMFormalizerAgent(_FakeJSONLLMClient(payload)).formalize(draft)

    (selected,) = candidate.policy_spec.interventions
    assert not any(a.source == "formalizer.scenario_rate" for a in candidate.model_spec.assumptions)
    assert ordinary == candidate
    assert selected.kind == kind
    assert selected.params == {"aggregate_exposure_cap": cap, "target_world_slot": "credit_access"}
    assert not candidate.policy_spec.mechanism_bindings
    assert selected.lex_provision_ref is None
    _, link_report = link_trinity(candidate, _default_registries())
    assert any(
        issue.code == "unknown_mechanism" and issue.severity == LinkSeverity.ERROR
        for issue in link_report.issues
    )

    (ordinary_intervention,) = ordinary.policy_spec.interventions
    assert ordinary_intervention == selected
    calls = (SimpleNamespace(role_hint="formalizer", status="success", parsed_json=payload),)
    assert (
        formalizer_module.trinity_bundle_formalizer_generator_path(
            candidate, recorded_calls=calls, candidate_operator_kinds=declared
        )
        == "model_generated"
    )
    payload["policy_spec"]["interventions"][0]["params"]["aggregate_exposure_cap"]["amount"] = "99"
    assert (
        formalizer_module.trinity_bundle_formalizer_generator_path(
            ordinary, recorded_calls=calls, candidate_operator_kinds=declared
        )
        == "degraded_mock_fallback"
    )


@pytest.mark.asyncio
async def test_formalizer_keeps_unresolved_terms_visible_to_runtime_validation():
    draft = create_mock_draft(
        draft_id="draft_runtime_strict_params",
        interventions=[
            {
                "intervention_id": "tax_exemption_window",
                "kind": "tax_subsidy",
                "params": {
                    "exemptions": ["imports", "critical_goods"],
                    "rate": "0.1",
                    "tax_rate": "0.0",
                    "valid_until": "2026-12-31",
                },
            }
        ],
    )

    bundle = await MockFormalizerAgent().formalize(draft)
    intervention = bundle.policy_spec.interventions[0]

    assert intervention.kind == "tax_subsidy"
    assert intervention.params == draft.interventions[0]["params"]
    _, report = link_trinity(bundle, _default_registries())
    assert not report.ok
    assert {i.path[-1] for i in report.issues if i.code == "unknown_param"} == {
        "exemptions",
        "tax_rate",
        "valid_until",
    }


@pytest.mark.asyncio
async def test_llm_formalizer_drops_unresolved_and_non_numeric_tunable_parameters():
    draft = create_mock_draft(draft_id="draft_invalid_llm_parameter")
    bundle = await MockFormalizerAgent().formalize(draft)
    payload = bundle.model_dump(mode="json")
    payload["policy_spec"]["interventions"] = [
        {
            "intervention_id": "state_loan_guarantee",
            "kind": "adaptive_agent",
            "target": {
                "kind": "predicate",
                "field": "id",
                "operator": "==",
                "value": "all",
            },
            "schedule": {"start_step": 0, "duration_steps": 12},
            "params": {
                "observation_space": ["agents.income", "agents.skill_level"],
                "action_space": {
                    "type": "continuous",
                    "dim": 1,
                    "affects": ["agents.income"],
                },
                "utility": "crra",
                "weights_artifact": "ai_model_weights_v3",
            },
        }
    ]
    payload["policy_spec"]["parameters"] = [
        {
            "param_id": "guarantee_coverage_rate",
            "intervention_id": "state_loan_guarantee",
            "param_path": "params.utility",
            "default_value": "0.8",
            "min_value": "0.0",
            "max_value": "1.0",
        },
        {
            "param_id": "missing_rate",
            "intervention_id": "state_loan_guarantee",
            "param_path": "params.coverage_rate",
            "default_value": "0.8",
        },
        {
            "param_id": "learning_rate",
            "intervention_id": "state_loan_guarantee",
            "param_path": "params.learning_rate",
            "default_value": "0.05",
        },
    ]
    payload["policy_spec"]["interventions"][0]["params"]["learning_rate"] = "0.05"

    draft.interventions = payload["policy_spec"]["interventions"]
    with pytest.raises(FormalizerSchemaValidationError, match="Unresolved agent weights"):
        await LLMFormalizerAgent(_FakeJSONLLMClient(payload)).formalize(draft)
    with pytest.raises(FormalizerSchemaValidationError, match="Unresolved agent weights"):
        await MockFormalizerAgent().formalize(draft)
    valid_ref = "sha256:" + "a" * 64
    draft.interventions[0]["params"]["weights_artifact"] = valid_ref
    formalized = await LLMFormalizerAgent(_FakeJSONLLMClient(payload)).formalize(draft)

    assert [param.param_id for param in formalized.policy_spec.parameters] == ["learning_rate"]
    assert formalized.policy_spec.parameters[0].param_path == "learning_rate"
    assert formalized.policy_spec.interventions[0].params["weights_artifact"] == valid_ref
    assert any(
        note == "dropped_non_numeric_parameter_spec:guarantee_coverage_rate:utility"
        for note in formalized.policy_spec.notes
    )
    assert any(
        note == "dropped_unresolved_parameter_spec:missing_rate:params.coverage_rate"
        for note in formalized.policy_spec.notes
    )
