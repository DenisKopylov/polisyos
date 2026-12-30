"""Deterministic OpenAI-compatible LLM simulator for fast integration runs."""

from __future__ import annotations

import json
import re
from hashlib import sha256
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .prepared_request import PreparedLLMRequest

from polisyos.scientist.orchestration.llm.gateway_client import (
    GatewayLLMResponse,
    GatewayToolCall,
    GatewayUsage,
)

ZERO_ARTIFACT_REF = f"sha256:{'0' * 64}"
_SIMULATED_DATA_NEED_METRIC_PHRASES: tuple[tuple[str, str], ...] = (
    ("nominal gross domestic product", "us.macro.gdp_nominal"),
    ("gross domestic product at current prices", "us.macro.gdp_nominal"),
    ("nominal gdp", "us.macro.gdp_nominal"),
    ("gdp at current prices", "us.macro.gdp_nominal"),
    ("номінальний ввп", "us.macro.gdp_nominal"),
    ("номинальный ввп", "us.macro.gdp_nominal"),
    ("ввп за поточними цінами", "us.macro.gdp_nominal"),
    ("unemployment rate", "us.macro.unemployment_rate"),
    ("rate of unemployment", "us.macro.unemployment_rate"),
    ("рівень безробіття", "us.macro.unemployment_rate"),
    ("уровень безработицы", "us.macro.unemployment_rate"),
    ("salary", "agent.income.salary"),
    ("wage", "agent.income.salary"),
    ("зарплата", "agent.income.salary"),
)

DEFAULT_SIMULATED_MODEL_IDS = (
    "Qwen/Qwen3-235B-A22B-Instruct-2507-FP8",
    "MiniMaxAI/MiniMax-M2.7",
    "moonshotai/Kimi-K2.6",
)


class SimulatedGatewayLLMClient:
    """Contract-faithful LLM stand-in that exercises JSON parsing without network calls."""

    provider = "simulated_gateway"

    def __init__(
        self,
        *,
        model: str,
        provider_hint: str | None = None,
        supported_model_ids: tuple[str, ...] | list[str] | None = None,
    ) -> None:
        self.model = model
        self.provider_name = provider_hint or self.provider
        self.supported_model_ids = tuple(supported_model_ids or DEFAULT_SIMULATED_MODEL_IDS)
        self.calls: list[dict[str, object]] = []

    def prepare_cache_request(self, *args: object, **kwargs: object) -> PreparedLLMRequest:
        """Freeze this simulator's complete call and response-producing configuration."""
        from .prepared_request import (
            PreparedLLMRequest,
            PreparedLLMResult,
            freeze_wire_object,
            prepare_immutable_call,
            thaw_wire_object,
        )

        configuration = freeze_wire_object(
            {
                "model": self.model,
                "provider_name": self.provider_name,
                "supported_model_ids": self.supported_model_ids,
            }
        )
        values = thaw_wire_object(configuration)
        detached = SimulatedGatewayLLMClient(
            model=values["model"],
            provider_hint=values["provider_name"],
            supported_model_ids=values["supported_model_ids"],
        )
        call = prepare_immutable_call(detached.generate, args, kwargs, reusable=True)
        identity = freeze_wire_object(
            {
                "configuration": values,
                "call": thaw_wire_object(call.identity),
            }
        )

        async def execute() -> PreparedLLMResult:
            before = len(detached.calls)
            try:
                result = await call.execute()
                return PreparedLLMResult(result.response, identity)
            finally:
                self.calls.extend(detached.calls[before:])

        return PreparedLLMRequest(identity, execute, call.reusable)

    async def list_model_ids(self, *, timeout: float | None = None) -> list[str]:
        """Return the deterministic model catalog for offline gateway preflight."""

        del timeout
        return list(self.supported_model_ids)

    async def generate(
        self,
        *,
        system: str | None = None,
        user: str | None = None,
        messages: list[dict[str, object]] | None = None,
        response_format: dict[str, object] | None = None,
        tools: list[dict[str, object]] | None = None,
        tool_choice: str | dict[str, object] | None = None,
        **kwargs: object,
    ) -> GatewayLLMResponse:
        prompt = _prompt_text(system=system, user=user, messages=messages)
        tool_name = _selected_tool_name(tools=tools, tool_choice=tool_choice)
        if tool_name == "emit_design_problem":
            arguments = _design_problem_payload(
                prompt,
                schema_version=_design_problem_schema_version(tools),
            )
            self.calls.append(
                {
                    "response_kind": "design_problem_tool",
                    "input_sha256": "sha256:"
                    + sha256(
                        json.dumps(
                            [
                                self.model,
                                system,
                                user,
                                messages,
                                tools,
                                tool_choice,
                                response_format,
                                kwargs,
                            ],
                            sort_keys=True,
                            separators=(",", ":"),
                            ensure_ascii=False,
                        ).encode()
                    ).hexdigest(),
                    "response_format": response_format,
                    "kwargs": {
                        key: value for key, value in kwargs.items() if not key.startswith("_")
                    },
                    "tool_name": tool_name,
                }
            )
            return GatewayLLMResponse(
                content="",
                usage=GatewayUsage(
                    prompt_tokens=max(1, len(prompt) // 4),
                    completion_tokens=max(1, len(json.dumps(arguments)) // 4),
                    total_tokens=max(2, (len(prompt) + len(json.dumps(arguments))) // 4),
                    cost_usd=0.0,
                ),
                model=self.model,
                provider=self.provider_name,
                raw={"simulated": True, "response_kind": "design_problem_tool"},
                tool_calls=[
                    GatewayToolCall(
                        id="call-simulated-design-problem",
                        name="emit_design_problem",
                        arguments=arguments,
                    )
                ],
            )

        # The task belongs to the current caller. Nested data and earlier turns
        # can contain complete prompts for a different agent.
        system_prompt = system or ""
        task_prompt = user or ""
        if messages:
            latest = {str(item.get("role")): str(item.get("content") or "") for item in messages}
            system_prompt = latest.get("system", system_prompt)
            task_prompt = latest.get("user", task_prompt)
        payload = _payload_for_prompt(task_prompt or prompt, system_prompt=system_prompt)
        content = json.dumps(payload, ensure_ascii=False, sort_keys=True)
        prompt_tokens = max(1, len(prompt) // 4)
        completion_tokens = max(1, len(content) // 4)
        self.calls.append(
            {
                "response_kind": payload.get("_simulated_response_kind", "generic"),
                "response_format": response_format,
                "tool_choice": tool_choice,
                "kwargs": {key: value for key, value in kwargs.items() if not key.startswith("_")},
            }
        )
        payload.pop("_simulated_response_kind", None)
        return GatewayLLMResponse(
            content=json.dumps(payload, ensure_ascii=False, sort_keys=True),
            usage=GatewayUsage(
                prompt_tokens=prompt_tokens,
                completion_tokens=completion_tokens,
                total_tokens=prompt_tokens + completion_tokens,
                cost_usd=0.0,
            ),
            model=self.model,
            provider=self.provider_name,
            raw={"simulated": True, "response_kind": self.calls[-1]["response_kind"]},
        )

    async def aclose(self) -> None:
        return None


def _selected_tool_name(
    *,
    tools: list[dict[str, object]] | None,
    tool_choice: str | dict[str, object] | None,
) -> str | None:
    if isinstance(tool_choice, dict):
        raw_function = tool_choice.get("function")
        if isinstance(raw_function, dict):
            raw_name = raw_function.get("name")
            if isinstance(raw_name, str) and raw_name.strip():
                return raw_name.strip()
    if tools:
        for tool in tools:
            raw_function = tool.get("function")
            if isinstance(raw_function, dict):
                raw_name = raw_function.get("name")
                if isinstance(raw_name, str) and raw_name.strip():
                    return raw_name.strip()
    return None


def _design_problem_schema_version(
    tools: list[dict[str, object]] | None,
) -> str | None:
    """Read the required DesignProblem version from its selected tool contract."""

    matching_functions: list[dict[str, object]] = []
    for tool in tools or []:
        raw_function = tool.get("function")
        if (
            tool.get("type") == "function"
            and isinstance(raw_function, dict)
            and raw_function.get("name") == "emit_design_problem"
        ):
            matching_functions.append(raw_function)
    if len(matching_functions) != 1:
        return None

    parameters = matching_functions[0].get("parameters")
    if not isinstance(parameters, dict):
        return None
    required = parameters.get("required")
    properties = parameters.get("properties")
    if not isinstance(required, list) or "schema_version" not in required:
        return None
    if not isinstance(properties, dict):
        return None
    version_schema = properties.get("schema_version")
    if not isinstance(version_schema, dict) or version_schema.get("type") != "string":
        return None
    schema_version = version_schema.get("const")
    if not isinstance(schema_version, str) or not schema_version.strip():
        return None
    return schema_version


def _prompt_text(
    *,
    system: str | None,
    user: str | None,
    messages: list[dict[str, object]] | None,
) -> str:
    if messages:
        return "\n\n".join(str(item.get("content") or "") for item in messages)
    return "\n\n".join(part for part in (system or "", user or "") if part)


def _design_problem_payload(
    prompt: str,
    *,
    schema_version: str | None = None,
) -> dict[str, object]:
    request, context = _extract_design_problem_request(prompt)
    jurisdiction = str(context.get("jurisdiction") or "UA")
    policy_time = str(context.get("policy_time") or context.get("as_of") or "2026-05-15")
    data_time = str(context.get("data_time") or "2024-2026")
    requested_outcome = str(context.get("desired_outcome") or "msme survival")
    payload: dict[str, object] = {
        "design_problem_id": "simulated_design_problem",
        "problem_statement": request,
        "domain": "social",
        "nl_provenance": {
            "raw_request": request,
            "source_surface": "runtime.control.nl_request",
            "source_context": {
                key: value
                for key, value in context.items()
                if key in {"run_id", "job_id", "tenant_id", "cell_id", "as_of"}
            },
        },
        "authority_profile": {
            "requester_authority": "research",
            "requested_authority_level": "research",
            "mandate": str(context.get("mandate") or "runtime captured requester intent"),
            "authority_refs": [],
        },
        "jurisdiction_time": {
            "region": jurisdiction,
            "valid_time": policy_time,
            "as_of": str(context.get("as_of") or policy_time),
            "policy_time": policy_time,
            "data_time": data_time,
            "time_semantics": {
                "frequency": "M",
                "start_date": policy_time,
                "step_count": 18,
                "end_date": None,
                "notes": ["simulated gateway deterministic design problem"],
            },
        },
        "objectives": [
            {
                "objective_id": "improve_policy_outcome",
                "description": f"Improve {requested_outcome}.",
                "metric_id": "policy_outcome_metric",
                "direction": "maximize",
            }
        ],
        "constraints": [],
        "stakeholders": [
            {
                "stakeholder_id": "target_population",
                "name": str(context.get("target_population") or "Target population"),
                "role": "beneficiary",
            },
            {
                "stakeholder_id": "policy_authority",
                "name": "Policy authority",
                "role": "requester",
            },
        ],
        "outcome_of_interest": {
            "target_variable": "policy_outcome",
            "metric_id": "policy_outcome_metric",
            "estimand": "Average treatment effect on the requested policy outcome.",
            "direction": "maximize",
        },
        "candidate_lever_space": {
            "allowed_operator_kinds": ["targeted_support"],
            "candidate_levers": [
                {
                    "lever_id": "targeted_support_lever",
                    "operator_kind": "targeted_support",
                    "instrument": str(
                        context.get("proposed_intervention") or "targeted policy support"
                    ),
                    "target_slot": "target_population",
                }
            ],
        },
        "evidence_acquisition_needs": {
            "needs": [
                {
                    "need_id": "outcome_measurement",
                    "question": "What evidence measures the requested outcome for the target population?",
                    "required_for": "outcome_of_interest",
                    "status": "required",
                    "source_hint": "runtime_context",
                    "artifact_ref": None,
                }
            ]
        },
    }
    if context.get("framing_preview") is True:
        # An unscoped rehearsal cannot inherit the simulator's example calendar.
        payload["jurisdiction_time"] = dict.fromkeys(
            ("region", "valid_time", "as_of", "policy_time", "data_time"), "unspecified"
        )
        clauses = re.split(r"(?<=[.!?;])\s+|[\r\n]+", request)
        payload["constraints"] = [
            {
                "constraint_id": f"literal_constraint_{index}",
                "description": clause.strip(),
                "source_text": clause.strip(),
                "admissibility_basis": "request_text",
                "hard": True,
            }
            for index, clause in enumerate(clauses)
            if re.match(r"(?i)^\s*(?:do not|must not|нельзя|заборонено|запрещено)\b", clause)
        ]
    if schema_version is not None:
        payload["schema_version"] = schema_version
    return payload


def _extract_design_problem_request(prompt: str) -> tuple[str, dict[str, object]]:
    json_start = prompt.find("{")
    if json_start < 0:
        return _extract_request(prompt), {}
    try:
        payload = json.loads(prompt[json_start:])
    except json.JSONDecodeError:
        return _extract_request(prompt), {}
    if not isinstance(payload, dict):
        return _extract_request(prompt), {}
    raw_request = payload.get("raw_request")
    context = payload.get("context")
    return (
        str(raw_request or _extract_request(prompt)),
        dict(context) if isinstance(context, dict) else {},
    )


def _payload_for_prompt(prompt: str, *, system_prompt: str = "") -> dict[str, object]:
    """Prefer the declared agent to any example, earlier prompt or data context."""
    multipass_review = re.findall(
        r"^You are a \*\*(Policy Side-Effects Reviewer|Policy Constraint Auditor)\*\*\.$",
        system_prompt,
        flags=re.MULTILINE,
    )
    if (
        len(multipass_review) == 1
        and prompt.strip()
        == "Review the draft and return strict JSON with findings. Do not include markdown."
    ):
        return {
            "_simulated_response_kind": "drafter_multipass_review",
            "findings": [],
            "confidence_adjustment": 0.0,
        }

    role = re.search(r"^You are the \*\*([^*\n]+)\*\*", system_prompt, flags=re.MULTILINE)
    agent = role[1] if role else None
    if agent == "Drafter Agent":
        return _draft_payload(prompt)
    if agent == "DataNeedExtractor":
        return _data_needs_payload(prompt)
    if agent == "Formalizer Agent":
        return _trinity_payload(prompt)
    if agent == "Principal Investigator (PI)":
        return _pi_payload(prompt)
    review = re.search(
        r"^TRINITY BUNDLE TO REVIEW(?: \(copy ir_ref exactly: ([^()\r\n]+)\))?:",
        prompt,
        flags=re.MULTILINE,
    )
    if review or agent == "Critic Agent":
        payload = _critic_payload()
        if review:
            if review[1] is not None:
                payload["ir_ref"] = review[1]
            problem_frame_ref = _problem_frame_ref_before_review(prompt, review.start())
            if problem_frame_ref is not None:
                payload["problem_frame_ref"] = problem_frame_ref
        return payload
    if "DRAFT TO FORMALIZE:" in prompt:
        return _trinity_payload(prompt)
    if "Generate a draft JSON object" in prompt or prompt.lstrip().startswith("PROBLEM FRAME:"):
        return _draft_payload(prompt)
    if "DataNeedExtractor" in system_prompt or '"data_needs"' in system_prompt:
        return _data_needs_payload(prompt)
    if "PROBLEM FRAME:" in prompt:
        return _draft_payload(prompt)
    if "USER REQUEST:" in prompt:
        return _pi_payload(prompt)
    return {
        "_simulated_response_kind": "generic",
        "status": "simulated",
        "message": "Deterministic simulated LLM response.",
    }


def _extract_request(prompt: str) -> str:
    match = re.search(r"USER REQUEST:\s*(.+?)(?:\n[A-Z_ ]+:|\Z)", prompt, flags=re.S)
    if not match:
        return "Design a resilient Ukrainian MSME support policy."
    return re.sub(r"\s+", " ", match.group(1)).strip()[:1200]


def _pi_payload(prompt: str) -> dict[str, object]:
    request = _extract_request(prompt)
    return {
        "_simulated_response_kind": "pi",
        "problem_frame": {
            "frame_id": "pf_wartime_msme_support",
            "domain": "economic",
            "problem_statement": request,
            "actors": [
                "cabinet_of_ministers",
                "ministry_of_economy",
                "tax_authority",
                "msmes",
                "banks",
                "local_governments",
            ],
            "goals": [
                "Increase survival and recovery capacity of Ukrainian MSMEs.",
                "Preserve employment under wartime and reconstruction uncertainty.",
                "Target support to high-need firms without open-ended fiscal exposure.",
            ],
            "constraints": [
                "Tight wartime fiscal space.",
                "Legal feasibility under Ukrainian normative acts must be checked.",
                "Eligibility and monitoring must be auditable and contestable.",
            ],
            "success_criteria": {
                "primary_metric": "msme_survival_24m",
                "secondary_metric": "employment_retention",
                "timeframe_months": 18,
            },
            "assumptions": [
                "Applicant-level microdata may be incomplete.",
                "Regional conflict and infrastructure shocks remain heterogeneous.",
            ],
        },
        "sub_tasks": [
            {
                "task_id": "task_msme_draft",
                "description": "Draft a wartime Ukrainian MSME support policy.",
                "target_agent": "drafter",
                "priority": "high",
                "dependencies": [],
                "expected_output": "DraftResult",
            },
            {
                "task_id": "task_msme_formalize",
                "description": "Formalize the draft into a TrinityBundle.",
                "target_agent": "formalizer",
                "priority": "high",
                "dependencies": ["task_msme_draft"],
                "expected_output": "TrinityBundle",
            },
            {
                "task_id": "task_msme_critique",
                "description": "Critique legal, fiscal, fairness and implementation readiness.",
                "target_agent": "critic",
                "priority": "medium",
                "dependencies": ["task_msme_formalize"],
                "expected_output": "CritiqueReport",
            },
        ],
    }


# The synthetic scenario explicitly assumes constant relative risk aversion.
# The policy's social objective cannot determine an individual agent's utility.
_SIMULATED_AGENT_UTILITY = "crra"


def _draft_payload(prompt: str) -> dict[str, object]:
    problem_frame_ref = _extract_json_field(prompt, "frame_id") or "pf_wartime_msme_support"
    return {
        "_simulated_response_kind": "draft",
        "draft_id": "draft_wartime_msme_integrated_support",
        "problem_frame_ref": problem_frame_ref,
        "narrative": (
            "A targeted wartime MSME resilience package combining bounded tax relief, "
            "recovery grant referrals, auditable eligibility scoring, and adaptive case "
            "management for displaced, veteran-owned, women-owned, export-oriented and "
            "energy-vulnerable firms."
        ),
        "interventions": [
            {
                "intervention_id": "targeted_tax_relief",
                "kind": "tax_subsidy",
                "description": "Temporary targeted tax relief for verified high-need MSMEs.",
                "target": {
                    "kind": "predicate",
                    "field": "id",
                    "operator": "==",
                    "value": "all",
                },
                "schedule": {"start_step": 0, "duration_steps": 18},
                "params": {"rate": "0.12"},
            },
            {
                "intervention_id": "adaptive_case_management",
                "kind": "adaptive_agent",
                "description": "Adaptive routing of firms into monitoring and support lanes.",
                "target": {
                    "kind": "predicate",
                    "field": "id",
                    "operator": "==",
                    "value": "all",
                },
                "schedule": {"start_step": 0, "duration_steps": 18},
                "params": {
                    "observation_space": [
                        "agents.income",
                        "agents.risk_aversion",
                        "agents.skill_level",
                    ],
                    "action_space": {
                        "type": "discrete",
                        "actions": ["monitor", "tax_relief", "grant_referral"],
                        "affects": ["agents.income"],
                        "n_categories": 3,
                    },
                    "utility": _SIMULATED_AGENT_UTILITY,
                    "learning_rate": "0.01",
                    "seed": 20260509,
                    "stochastic": True,
                },
            },
        ],
        "rationale": (
            "The simulated LLM proposes a fiscally bounded, auditable package that keeps "
            "the executable mechanism surface compatible with the Trinity linker."
        ),
        "domain_references": [
            "Ukraine MSME support law and wartime recovery programs",
            "Final Lex bundle where available",
        ],
        "alternatives_considered": [
            "untargeted tax holiday",
            "large universal grants",
            "credit-only support",
        ],
        "confidence": 0.82,
    }


def _data_needs_payload(prompt: str) -> dict[str, object]:
    """Emit only metric candidates named by an exact phrase in the user frame."""

    user_payload = _last_json_object(prompt)
    source_texts = _data_need_source_texts(user_payload)
    data_needs: list[dict[str, object]] = []
    seen_metrics: set[str] = set()
    for phrase, metric_id in _SIMULATED_DATA_NEED_METRIC_PHRASES:
        if metric_id in seen_metrics:
            continue
        occurrences = [
            match.group(0)
            for source_text in source_texts
            for match in re.finditer(re.escape(phrase), source_text, flags=re.IGNORECASE)
        ]
        if len(occurrences) != 1:
            continue
        seen_metrics.add(metric_id)
        data_needs.append(
            {
                "metric": metric_id,
                "source_excerpt": occurrences[0],
                "quality_min": 0.6,
                "purpose": "simulated_candidate_from_explicit_source_phrase",
            }
        )
    return {"_simulated_response_kind": "data_needs", "data_needs": data_needs}


def _last_json_object(prompt: str) -> dict[str, object]:
    """Read the trailing user JSON object after the system prompt."""

    decoder = json.JSONDecoder()
    starts = tuple(match.start() for match in re.finditer(r"\{", prompt))
    for start in reversed(starts):
        try:
            payload, end = decoder.raw_decode(prompt, start)
        except json.JSONDecodeError:
            continue
        if isinstance(payload, dict) and not prompt[end:].strip():
            return payload
    return {}


def _data_need_source_texts(payload: dict[str, object]) -> tuple[str, ...]:
    """Mirror the extractor's source precedence without inferring a default metric."""

    context = payload.get("context")
    if isinstance(context, dict):
        provenance = context.get("nl_provenance")
        if isinstance(provenance, dict):
            raw_request = provenance.get("raw_request")
            if isinstance(raw_request, str) and raw_request.strip():
                return (raw_request,)

    sources: list[str] = []
    problem_statement = payload.get("problem_statement")
    if isinstance(problem_statement, str) and problem_statement.strip():
        sources.append(problem_statement)
    for field_name in ("goals", "constraints", "assumptions"):
        values = payload.get(field_name)
        if isinstance(values, list):
            sources.extend(value for value in values if isinstance(value, str) and value.strip())
    return tuple(sources)


def _trinity_payload(prompt: str) -> dict[str, object]:
    del prompt
    return {
        "_simulated_response_kind": "formalizer",
        "schema_version": "1.0",
        "problem_frame": {
            "schema_version": "1.0",
            "problem_id": "problem_wartime_msme_support",
            "domain": "fiscal",
            "objectives": [
                {
                    "objective_id": "objective_msme_survival",
                    "metric_id": "avg_income",
                    "direction": "maximize",
                    "weight": "1",
                },
                {
                    "objective_id": "objective_employment_retention",
                    "metric_id": "unemployment_rate",
                    "direction": "minimize",
                    "weight": "0.7",
                },
            ],
            "hard_constraints": [],
            "soft_constraints": [],
            "narrative": (
                "Optimize wartime support for Ukrainian MSMEs under fiscal and legal constraints."
            ),
            "labels": ["scientist", "trinity", "simulated_llm"],
        },
        "policy_spec": {
            "schema_version": "1.0",
            "policy_id": "policy_wartime_msme_resilience",
            "interventions": [
                {
                    "intervention_id": "targeted_tax_relief",
                    "kind": "tax_subsidy",
                    "target": {
                        "kind": "predicate",
                        "field": "id",
                        "operator": "==",
                        "value": "all",
                    },
                    "schedule": {"start_step": 0, "duration_steps": 18},
                    "params": {"rate": "0.12"},
                    "notes": ["bounded temporary tax relief"],
                },
                {
                    "intervention_id": "adaptive_case_management",
                    "kind": "adaptive_agent",
                    "target": {
                        "kind": "predicate",
                        "field": "id",
                        "operator": "==",
                        "value": "all",
                    },
                    "schedule": {"start_step": 0, "duration_steps": 18},
                    "params": {
                        "observation_space": [
                            "agents.income",
                            "agents.risk_aversion",
                            "agents.skill_level",
                        ],
                        "action_space": {
                            "type": "discrete",
                            "actions": ["monitor", "tax_relief", "grant_referral"],
                            "affects": ["agents.income"],
                            "n_categories": 3,
                        },
                        "utility": _SIMULATED_AGENT_UTILITY,
                        "learning_rate": "0.01",
                        "seed": 20260509,
                        "stochastic": True,
                    },
                    "notes": ["adaptive routing and monitoring"],
                },
            ],
            "parameters": [
                {
                    "param_id": "targeted_tax_relief_rate",
                    "intervention_id": "targeted_tax_relief",
                    "param_path": "rate",
                    "default_value": "0.12",
                    "min_value": "0",
                    "max_value": "0.3",
                },
                {
                    "param_id": "adaptive_case_management_learning_rate",
                    "intervention_id": "adaptive_case_management",
                    "param_path": "learning_rate",
                    "default_value": "0.01",
                    "min_value": "0",
                    "max_value": "0.1",
                },
            ],
            "labels": ["scientist", "trinity", "simulated_llm"],
            "description": "Simulated LLM Trinity bundle for fast end-to-end integration checks.",
        },
        "model_spec": {
            "schema_version": "1.0",
            "model_id": "model_wartime_msme_hybrid",
            "data_snapshot_ref": ZERO_ARTIFACT_REF,
            "agent_config": {
                "total_agents": 1000,
                "max_agents": 1000,
                "interaction_topology": "network",
            },
            "assumptions": [
                {
                    "assumption_id": "assumption_microdata_incomplete",
                    "assumption_type": "structural",
                    "description": (
                        "Applicant-level MSME treatment and outcome microdata may be incomplete."
                    ),
                    "confidence": "0.7",
                    "sensitivity_flag": True,
                }
            ],
            "environment_config": {
                "random_seed": 20260509,
                "stochastic": True,
                "parallel_worlds": 1,
            },
            "fidelity_level": "hybrid",
            "labels": ["scientist", "trinity", "simulated_llm"],
        },
    }


def _critic_payload() -> dict[str, object]:
    return {
        "_simulated_response_kind": "critic",
        "report_id": "critique_simulated_wartime_msme",
        "verdict": "APPROVE",
        "issues": [
            {
                "issue_id": "simulated_lex_uncertainty",
                "category": "compliance",
                "severity": "info",
                "message": "Legal citations should be checked against the final Lex bundle.",
                "location": "policy_spec.interventions",
                "suggestion": "Keep direct NPA references in the decision packet when available.",
            }
        ],
        "alignment_score": 0.86,
        "completeness_score": 0.84,
        "overall_quality": 0.85,
        "reflexion_hint": "No blocking revision required in simulated LLM mode.",
    }


def _extract_json_field(text: str, field_name: str) -> str | None:
    match = re.search(rf'"{re.escape(field_name)}"\s*:\s*"([^"]+)"', text)
    return match.group(1) if match else None


def _problem_frame_ref_before_review(prompt: str, review_start: int) -> str | None:
    """Return a frame id only from the exact JSON block paired with this review."""
    prefix = prompt[:review_start]
    headers = tuple(re.finditer(r"^PROBLEM FRAME:[ \t]*$", prefix, flags=re.MULTILINE))
    if len(headers) != 1:
        return None

    start = headers[0].end()
    while start < review_start and prompt[start].isspace():
        start += 1
    try:
        frame_payload, end = json.JSONDecoder().raw_decode(prompt, start)
    except (json.JSONDecodeError, ValueError):
        return None
    if end > review_start or prompt[end:review_start].strip():
        return None
    if not isinstance(frame_payload, dict):
        return None
    frame_id = frame_payload.get("frame_id")
    return frame_id if isinstance(frame_id, str) and frame_id.strip() else None


__all__ = ["SimulatedGatewayLLMClient"]
