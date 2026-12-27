"""Live WDI port with actual native owners and explicitly fixture institutional acts."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable, Mapping, Sequence
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from polisyos.core import canon, contracts
from polisyos.core.artifacts.store import FileSystemCAS
from polisyos.data_forge import read_api
from polisyos.runtime.http.services.acquisition_surface_execution import (
    WorldBankWDIAcquisitionExecutionPort,
)
from polisyos.runtime.quality import semantic_epoch
from polisyos.runtime.quality.acquisition_planner import OrdinaryAcquisitionOffer
from polisyos.runtime.quality.acquisition_route_loop import VerifiedAcquisitionRouteClosure
from polisyos.runtime.quality.acquisition_world_growth import (
    AcquisitionWorldGrowthBridge,
    AcquisitionWorldGrowthConfig,
    AcquisitionWorldGrowthRoute,
)
from polisyos.runtime.quality.semantic_epoch_qualification import (
    build_semantic_epoch_native_deployment,
)
from polisyos.runtime.quality.semantic_epoch_store import (
    FileSemanticEpochHistoryRepository,
)
from tests._helpers.acquisition_epoch_production import production_admission_inputs
from tests._helpers.acquisition_production import (
    _ATTEMPT_ID,
    _entry,
    _family_receipt,
    _resolver,
    _write_family_receipt,
    intercepted_wdi_transport,
)
from tests._helpers.controlled_candidate_profile import _CgfGenerationPort
from tests._helpers.semantic_epoch_native import (
    NativeEpochFixtureCustodian,
    sign_native_epoch_scenario,
)

_SERVED_WDI_N4_RECORDING_ID = "gy_n4_cgf_decisive_capture_1_20260704_092222_049411"
_SERVED_WDI_STAGE_PARENTS = {
    "draft": ("draft", "sha256:9911e5fdbaa75b9bc23bd4ef978b66c55b95b233058ff06cc97393e2083a9293"),
    "drafter_multipass": (
        "drafter_multipass",
        "sha256:89a34fcd666092f58acbcd12c2b96322f80d50f59321e71aca203b0c0e4b602c",
    ),
    "formalizer": (
        "formalizer",
        "sha256:d4a1bcdcbcd4ab0a8fd9a0aa78ad8e1d35fa05846f493b3a3b5adbaa0d06456e",
    ),
    "critic": ("critic", "sha256:97f5f0145850de2269c1fd8232a98787a8d748ec887d9e4c12c7188955eb84e2"),
}
_SERVED_WDI_FIRST_FORMALIZER_HASH = (
    "sha256:5290085c97f3bbb3a6c612ce244a0ed21acadf74f8732a099397487068520e37"
)
SERVED_WDI_FISCAL_SCOPE_SOURCE = (
    "For Ukraine (UKR) and a 2024 policy time, use 2024 data as of 2024-12-31. "
    "Assess a fiscal candidate in which a budget-allocation multiplier increases "
    "government.balance. The objective is to maximize the hypothetical global.tax_rate "
    "outcome; measure it for a fiscal review by Ukrainian analysts."
)
SERVED_WDI_CANDIDATE_ONLY_SOURCE = (
    "All proposals remain candidate-only until independent evidence supports any measured effect."
)


def install_served_candidate_global_unemployment_descriptor(
    monkeypatch: Any,
) -> None:
    """Install one candidate-only global-slot descriptor for an isolated served N7 fixture."""
    from polisyos.core.contracts import ScenarioFamilyConstructRow
    from polisyos.data_requirement import compiler as requirement_compiler
    from polisyos.runtime.quality.capability_resolver import RequirementToCapabilityResolver

    original_governed_fixture = RequirementToCapabilityResolver.governed_fixture

    def governed_fixture_with_global_unemployment(cls, repo_root=None):
        del cls
        resolver = original_governed_fixture(repo_root)
        source = next(
            capability
            for capability in resolver.capabilities
            if capability.construct_id == "labor.unemployment_rate"
            and capability.capability_id == "capability:worldbank_wdi_unemployment_source_candidate"
        )
        asset = source.source_assets[0]
        metadata = dict(asset.metadata)
        metadata.update(
            {
                "canonical_unit": "ratio",
                "catalog_fetch_binding": {
                    "metric_id": "labor.unemployment_rate",
                    "connector_id": "worldbank.wdi",
                    "dataset_id": "SL.UEM.TOTL.ZS",
                    "profile_id": "worldbank_wdi",
                },
                "indicator_id": "SL.UEM.TOTL.ZS",
                "observation_provenance": "model_output",
                "population_scope": "total_labor_force",
                "source_release": "not_established",
                "target_world_slot": "global.unemployment_rate",
                "temporal_granularity": "annual",
                "fixture_descriptor_ref": "fixture://served-candidate/global-unemployment-rate/descriptor-1",
            }
        )
        candidate_asset = asset.model_copy(
            update={
                "ref": "fixture://served-candidate/global-unemployment-rate/descriptor-1",
                "path": "fixture://served-candidate/catalog-candidate-descriptor",
                "table": "candidate_source_descriptors",
                "fields": ("country_code", "year", "value"),
                "metadata": metadata,
            }
        )
        candidate_payload = source.model_dump(mode="json", by_alias=False)
        candidate_payload.update(
            {
                "capability_id": "capability:fixture_global_unemployment_source_candidate",
                "construct_id": "global.unemployment_rate",
                "concept_spine_refs": ("concept:global.unemployment_rate",),
                "source_assets": (candidate_asset.model_dump(mode="json"),),
                "lineage_refs": (
                    "fixture://served-candidate/catalog/fixture-global-unemployment-rate",
                ),
                "metadata": {
                    **source.metadata,
                    "fixture_provenance": (
                        "test-owned descriptor for a source family whose L1 observations remain unavailable"
                    ),
                },
            }
        )
        from polisyos.runtime.quality.capability_index import EvidenceCapability

        candidate = EvidenceCapability.model_validate(candidate_payload)
        return RequirementToCapabilityResolver(
            capabilities=(*resolver.capabilities, candidate),
            failure_modes=resolver.failure_modes,
            acquisition_strategies=resolver.acquisition_strategies,
            conflicts=resolver.conflicts,
            capability_index_ref="capability-index:fixture-global-unemployment-source",
        )

    monkeypatch.setattr(
        RequirementToCapabilityResolver,
        "governed_fixture",
        classmethod(governed_fixture_with_global_unemployment),
    )
    original_family_rows = requirement_compiler._load_governed_scenario_family_construct_rows

    def family_rows_with_global_unemployment():
        rows = original_family_rows()
        if any(row.construct == "global.unemployment_rate" for row in rows):
            raise AssertionError("served_candidate_family_row_not_fresh")
        return (
            *rows,
            ScenarioFamilyConstructRow(
                construct="global.unemployment_rate",
                producer_ref="fixture://served-candidate/scenario-family/global-unemployment-rate",
                scenario_family="global.unemployment_rate",
            ),
        )

    monkeypatch.setattr(
        requirement_compiler,
        "_load_governed_scenario_family_construct_rows",
        family_rows_with_global_unemployment,
    )


SERVED_WDI_FISCAL_REQUEST = f"{SERVED_WDI_FISCAL_SCOPE_SOURCE} {SERVED_WDI_CANDIDATE_ONLY_SOURCE}"


def load_served_wdi_generation_recording(
    repo_root: Path | None = None,
) -> dict[str, Any]:
    """Select the captured N4 recording used by the served acquisition witness."""
    from tools.quality.validation import (
        check_layer3_gy_design_generation_contract as n4_contract,
    )

    generation_repo_root = repo_root or Path(__file__).resolve().parents[2]
    return next(
        item
        for item in n4_contract._load_recordings(generation_repo_root)
        if item.get("design_problem_id") == _SERVED_WDI_N4_RECORDING_ID
    )


def served_wdi_candidate_scope_profile(problem: Any) -> Mapping[str, object] | None:
    """Return the explicit WDI scope fixture for the typed problem under test."""
    from polisyos.runtime.quality.design_problem import DesignProblem

    if type(problem) is not DesignProblem:
        raise TypeError("served_wdi_candidate_scope_problem_untyped")
    raw_profile = problem.runtime_hints.get("n7_scope_profile")
    if raw_profile is not None:
        if not isinstance(raw_profile, Mapping):
            raise TypeError("served_wdi_candidate_scope_profile_untyped")
        return dict(raw_profile)

    target = problem.outcome_of_interest.target_variable
    population = {
        "global.tax_rate": "general_government",
        "global.unemployment_rate": "total_labor_force",
    }.get(target)
    if population is None:
        return None
    year = problem.jurisdiction_time.data_time
    if not isinstance(year, str) or len(year) != 4 or not year.isdigit():
        raise ValueError("served_wdi_candidate_scope_year_unresolved")
    return {
        "profile_id": f"served_wdi_{target.replace('.', '_')}_{year}",
        "jurisdiction": problem.jurisdiction_time.region,
        "population": population,
        "entity_scope": "country",
        "time_window": {"start": f"{year}-01-01", "end": f"{year}-12-31"},
        "time_role": "observation_time",
        "granularity": "annual",
        "required_constructs": [target],
    }


def _served_wdi_candidate_intent(problem: Any, *, scope_profile: Mapping[str, object]) -> Any:
    """Build one request-bound candidate intent from the selected WDI fixture scope."""
    from polisyos.runtime.quality.design_problem import (
        CandidateAcquisitionCoordinateV1,
        CandidateAcquisitionIntentEnvelopeV1,
        CandidateAcquisitionIntentV1,
        CandidateAcquisitionTimeRoleV1,
    )

    needs = tuple(
        need for need in problem.evidence_acquisition_needs.needs if need.status == "required"
    )
    if len(needs) != 1:
        raise ValueError("served_wdi_candidate_need_not_unique")
    raw_request = problem.nl_provenance.raw_request
    target = problem.outcome_of_interest.target_variable
    jurisdiction = scope_profile.get("jurisdiction")
    population = scope_profile.get("population")
    time_window = scope_profile.get("time_window")
    time_role = scope_profile.get("time_role")
    granularity = scope_profile.get("granularity")
    entity_scope = scope_profile.get("entity_scope")
    if (
        not isinstance(jurisdiction, str)
        or not jurisdiction.strip()
        or not isinstance(population, str)
        or not population.strip()
        or not isinstance(time_window, Mapping)
        or not isinstance(time_role, str)
        or not isinstance(granularity, str)
    ):
        raise TypeError("served_wdi_candidate_scope_profile_incomplete")
    if time_role != "observation_time":
        raise ValueError("served_wdi_candidate_time_role_not_routable")
    country_excerpt = {"USA": "USA", "US": "USA", "UKR": "Ukraine", "UA": "Ukraine"}.get(
        jurisdiction.upper()
    )
    if country_excerpt is None:
        raise ValueError("served_wdi_candidate_geography_unresolved")
    start = time_window.get("start")
    end = time_window.get("end")
    if not isinstance(start, str) or not isinstance(end, str):
        raise TypeError("served_wdi_candidate_time_window_untyped")
    constructs = scope_profile.get("required_constructs")
    if (
        not isinstance(constructs, (list, tuple))
        or len(constructs) != 1
        or not isinstance(constructs[0], str)
        or not constructs[0].strip()
    ):
        raise ValueError("served_wdi_candidate_construct_not_unique")
    construct = constructs[0]
    if target not in raw_request or construct not in raw_request:
        raise ValueError("served_wdi_candidate_construct_not_request_bound")
    intent = CandidateAcquisitionIntentV1(
        need_id=needs[0].need_id,
        construct_ref=CandidateAcquisitionCoordinateV1(value=construct, source_excerpt=construct),
        geography=CandidateAcquisitionCoordinateV1(
            value=jurisdiction,
            source_excerpt=country_excerpt,
        ),
        population=CandidateAcquisitionCoordinateV1(
            value=population,
            source_excerpt=population.replace("_", " "),
        ),
        time_start=CandidateAcquisitionCoordinateV1(value=start, source_excerpt=start),
        time_end=CandidateAcquisitionCoordinateV1(value=end, source_excerpt=end),
        time_role=CandidateAcquisitionTimeRoleV1(
            value=time_role,
            source_excerpt="observation time",
        ),
        granularity=CandidateAcquisitionCoordinateV1(
            value=granularity,
            source_excerpt=granularity.replace("_", " "),
        ),
        entity_scope=(
            CandidateAcquisitionCoordinateV1(value=entity_scope, source_excerpt=entity_scope)
            if isinstance(entity_scope, str)
            else None
        ),
    )
    intent.validate_request_support(raw_request)
    return CandidateAcquisitionIntentEnvelopeV1(intents=(intent,))


def served_wdi_compiler_reply_problem(
    problem: Any, *, owner_scope_profile: Mapping[str, object] | None = None
) -> Any:
    """Return the expected product with a typed, request-bound candidate-intent sidecar.

    The original problem is retained as owner fixture evidence. Its legacy
    N7 scope is never included in model output; the separate sidecar is checked
    against the request and bound to the verified NL job and required need.
    """
    from polisyos.runtime.quality.design_problem import (
        DESIGN_PROBLEM_CANDIDATE_ACQUISITION_RUNTIME_KEY,
        CandidateAcquisitionIntentEnvelopeV1,
        DesignProblem,
    )

    if type(problem) is not DesignProblem:
        raise TypeError("served_wdi_compiler_reply_problem_untyped")
    payload = problem.model_dump(mode="json")
    runtime_hints = payload.get("runtime_hints")
    if not isinstance(runtime_hints, dict):
        raise TypeError("served_wdi_compiler_reply_runtime_hints_untyped")
    runtime_hints.pop("n7_scope_profile", None)
    raw_envelope = runtime_hints.get(DESIGN_PROBLEM_CANDIDATE_ACQUISITION_RUNTIME_KEY)
    if raw_envelope is None and owner_scope_profile is not None:
        envelope = _served_wdi_candidate_intent(problem, scope_profile=owner_scope_profile)
        runtime_hints[DESIGN_PROBLEM_CANDIDATE_ACQUISITION_RUNTIME_KEY] = envelope.model_dump(
            mode="json"
        )
    elif raw_envelope is not None:
        envelope = CandidateAcquisitionIntentEnvelopeV1.model_validate(raw_envelope)
        for intent in envelope.intents:
            intent.validate_request_support(problem.nl_provenance.raw_request)
    compiler_problem = DesignProblem.model_validate(payload)
    if "n7_scope_profile" in compiler_problem.runtime_hints:
        raise ValueError("served_wdi_compiler_reply_owner_scope_retained")
    return compiler_problem


def served_wdi_compiler_tool_reply(problem: Any) -> dict[str, object]:
    """Move a typed candidate intent into the dedicated compiler reply field."""
    from polisyos.runtime.quality.design_problem import (
        DESIGN_PROBLEM_CANDIDATE_ACQUISITION_RUNTIME_KEY,
        NL_COMPILER_CANDIDATE_ACQUISITION_FIELD,
        CandidateAcquisitionIntentEnvelopeV1,
        DesignProblem,
    )

    if type(problem) is not DesignProblem:
        raise TypeError("served_wdi_compiler_tool_reply_untyped")
    payload = problem.model_dump(mode="json")
    runtime_hints = payload.get("runtime_hints")
    if not isinstance(runtime_hints, dict) or "n7_scope_profile" in runtime_hints:
        raise ValueError("served_wdi_compiler_tool_reply_owner_scope_invalid")
    raw_envelope = runtime_hints.pop(DESIGN_PROBLEM_CANDIDATE_ACQUISITION_RUNTIME_KEY, None)
    if raw_envelope is not None:
        envelope = CandidateAcquisitionIntentEnvelopeV1.model_validate(raw_envelope)
        for intent in envelope.intents:
            intent.validate_request_support(problem.nl_provenance.raw_request)
        payload[NL_COMPILER_CANDIDATE_ACQUISITION_FIELD] = envelope.model_dump(mode="json")
    return payload


def served_wdi_compiler_reply_factory(
    problem: Any,
) -> Callable[[Mapping[str, object]], Mapping[str, object]]:
    """Bind the synthetic tool reply to the one raw request selected by this fixture."""

    def factory(request_body: Mapping[str, object]) -> Mapping[str, object]:
        messages = request_body.get("messages")
        if not isinstance(messages, list):
            raise TypeError("served_wdi_compiler_request_messages_untyped")
        user_messages = [
            row.get("content")
            for row in messages
            if isinstance(row, Mapping) and row.get("role") == "user"
        ]
        if len(user_messages) != 1 or not isinstance(user_messages[0], str):
            raise ValueError("served_wdi_compiler_request_user_message_unresolved")
        compiler_request = json.loads(user_messages[0])
        if (
            not isinstance(compiler_request, Mapping)
            or compiler_request.get("raw_request") != problem.nl_provenance.raw_request
        ):
            raise ValueError("served_wdi_compiler_request_scope_mismatch")
        return served_wdi_compiler_tool_reply(problem)

    return factory


def controlled_served_wdi_generation_recording(
    recording: dict[str, Any],
    *,
    outcome_variable: str,
    problem: Any | None = None,
    labor_problem: Any | None = None,
    single_fiscal_action: bool = False,
    candidate_scenario_single_set_to: bool = False,
    preserve_captured_actions: bool = False,
) -> dict[str, Any]:
    """Build a derived candidate recording, optionally preserving captured action semantics."""
    import copy

    from polisyos.ir.trinity import TrinityBundle
    from polisyos.pdc import gy_content_hash
    from polisyos.scientist.agent.critic import _reviewed_bundle_ref
    from polisyos.scientist.agent.formalizer import (
        _normalize_formalizer_payload_for_validation,
        _normalize_trinity_bundle_for_linker,
        build_production_metric_taxonomy,
    )
    from tools.quality.validation import (
        check_layer3_gy_design_generation_contract as n4_contract,
    )

    controlled = copy.deepcopy(recording)
    if type(single_fiscal_action) is not bool or (
        single_fiscal_action
        and (
            labor_problem is not None
            or preserve_captured_actions
            or outcome_variable != "global.tax_rate"
        )
    ):
        raise ValueError("controlled_candidate_single_fiscal_scope_invalid")
    if type(candidate_scenario_single_set_to) is not bool:
        raise TypeError("controlled_candidate_single_set_to_selector_invalid")
    if candidate_scenario_single_set_to and (
        labor_problem is None
        or preserve_captured_actions
        or outcome_variable != "global.unemployment_rate"
    ):
        raise ValueError("controlled_candidate_single_set_to_scope_invalid")
    if candidate_scenario_single_set_to and single_fiscal_action:
        raise ValueError("controlled_candidate_single_set_to_scope_conflict")
    if type(preserve_captured_actions) is not bool:
        raise TypeError("controlled_candidate_preserve_actions_selector_invalid")
    if preserve_captured_actions and labor_problem is not None:
        raise ValueError("controlled_candidate_preserve_actions_scope_conflict")
    base_recording_id = str(recording.get("recording_id") or "recording")
    base_content_hash = str(recording.get("recording_content_hash") or "")
    responses = controlled.get("responses")
    if not isinstance(responses, list):
        raise ValueError("controlled_candidate_recording_responses_missing")
    selected_parent_hashes = {
        _SERVED_WDI_FIRST_FORMALIZER_HASH,
        _SERVED_WDI_STAGE_PARENTS["formalizer"][1],
    }
    selected = [
        response
        for response in responses
        if isinstance(response, dict)
        and response.get("raw_response_hash") in selected_parent_hashes
    ]
    if (
        len(selected) != len(selected_parent_hashes)
        or {response.get("raw_response_hash") for response in selected} != selected_parent_hashes
    ):
        raise ValueError("controlled_candidate_recording_parent_response_set_mismatch")
    primary = next(
        response
        for response in selected
        if response.get("raw_response_hash") == _SERVED_WDI_STAGE_PARENTS["formalizer"][1]
    )
    if preserve_captured_actions:
        n4_contract._validate_recording_fixture(controlled)
        return controlled
    for response in selected:
        if response.get("status") != "success" or response.get("role") != "formalizer":
            raise ValueError("controlled_candidate_recording_parent_contract_mismatch")
        response["raw_response"] = _controlled_wdi_trinity_response(
            response["raw_response"],
            outcome_variable=outcome_variable,
            problem=problem or labor_problem,
            labor_problem=labor_problem,
            single_fiscal_action=single_fiscal_action,
            candidate_scenario_single_set_to=candidate_scenario_single_set_to,
        )
        _bind_synthetic_served_response(response)

    primary_payload = json.loads(primary["raw_response"])
    problem_frame = primary_payload.get("problem_frame")
    if not isinstance(problem_frame, dict):
        raise ValueError("controlled_candidate_recording_problem_frame_missing")
    problem_frame_ref = problem_frame.get("problem_id")
    if not isinstance(problem_frame_ref, str) or not problem_frame_ref:
        raise ValueError("controlled_candidate_recording_problem_frame_ref_missing")
    # The critic receives the linked, typed view. Preserve original captured
    # aliases in the recording and apply the same audited read as the producer.
    normalized, _ = _normalize_formalizer_payload_for_validation(
        primary_payload,
        taxonomy=build_production_metric_taxonomy(),
        fail_unknown_metrics=False,
        schema_healing_mode="audit",
    )
    reviewed_bundle_ref = _reviewed_bundle_ref(
        _normalize_trinity_bundle_for_linker(TrinityBundle.model_validate(normalized))
    )

    if labor_problem is not None:
        for stage in ("draft", "drafter_multipass", "critic"):
            role, parent_hash = _SERVED_WDI_STAGE_PARENTS[stage]
            matches = [
                row
                for row in responses
                if isinstance(row, dict)
                and row.get("role") == role
                and row.get("raw_response_hash") == parent_hash
            ]
            if len(matches) != 1 or gy_content_hash(matches[0]["raw_response"]) != parent_hash:
                raise ValueError("controlled_labor_stage_parent_identity_unresolved")
            response = matches[0]
            response["raw_response"] = _controlled_labor_stage_response(
                response["raw_response"],
                role=role,
                problem=problem or labor_problem,
                ir_ref=reviewed_bundle_ref,
                single_set_to=candidate_scenario_single_set_to,
            )
            _bind_synthetic_served_response(response)
    else:
        draft_parent_hash = _SERVED_WDI_STAGE_PARENTS["draft"][1]
        draft_matches = [
            row
            for row in responses
            if isinstance(row, dict)
            and row.get("role") == "draft"
            and row.get("raw_response_hash") == draft_parent_hash
        ]
        if len(draft_matches) != 1:
            raise ValueError("controlled_budget_draft_parent_identity_unresolved")
        draft_response = draft_matches[0]
        if gy_content_hash(draft_response["raw_response"]) != draft_parent_hash:
            raise ValueError("controlled_budget_draft_parent_content_mismatch")
        draft_response["raw_response"] = _controlled_budget_draft_response(
            draft_response["raw_response"],
            outcome_variable=outcome_variable,
            single_fiscal_action=single_fiscal_action,
            problem_frame_ref=problem_frame_ref,
        )
        _bind_synthetic_served_response(draft_response)

        fiscal_warning = (
            "The synthetic budget-allocation candidate targeting government.balance for "
            f"{outcome_variable} has no independently established causal or measurement support."
        )
        draft_payload = json.loads(draft_response["raw_response"])
        draft_interventions = draft_payload.get("interventions")
        if not isinstance(draft_interventions, list) or not draft_interventions:
            raise ValueError("controlled_budget_draft_interventions_missing")
        intervention_name = draft_interventions[0].get("name")
        if not isinstance(intervention_name, str) or not intervention_name:
            raise ValueError("controlled_budget_draft_intervention_name_missing")

        if single_fiscal_action:
            for stage in ("drafter_multipass", "critic"):
                role, parent_hash = _SERVED_WDI_STAGE_PARENTS[stage]
                matches = [
                    row
                    for row in responses
                    if isinstance(row, dict)
                    and row.get("role") == role
                    and row.get("raw_response_hash") == parent_hash
                ]
                if len(matches) != 1 or gy_content_hash(matches[0]["raw_response"]) != parent_hash:
                    raise ValueError("controlled_fiscal_stage_parent_identity_unresolved")
                response = matches[0]
                if stage == "drafter_multipass":
                    response["raw_response"] = _controlled_fiscal_multipass_response(
                        response["raw_response"],
                        warning=fiscal_warning,
                        intervention_name=intervention_name,
                    )
                else:
                    response["raw_response"] = _controlled_fiscal_critic_response(
                        response["raw_response"],
                        warning=fiscal_warning,
                        problem_frame_ref=problem_frame_ref,
                        ir_ref=reviewed_bundle_ref,
                    )
                _bind_synthetic_served_response(response)

    identity_seed = gy_content_hash(
        {
            "base_recording_id": base_recording_id,
            "base_content_hash": base_content_hash,
            "response_hashes": [
                item.get("raw_response_hash") for item in responses if isinstance(item, dict)
            ],
            "outcome_variable": outcome_variable,
        }
    ).removeprefix("sha256:")[:20]
    fixture_id = f"synthetic_served_wdi_n4_{identity_seed}"
    controlled["fixture_id"] = fixture_id
    controlled["recording_id"] = fixture_id
    controlled["recording_source"] = "synthetic_controlled_overlay_of_recorded_capture"
    controlled["derived_from_recording_id"] = base_recording_id
    controlled["derived_from_content_hash"] = base_content_hash
    controlled["recording_content_hash"] = gy_content_hash(
        {key: value for key, value in controlled.items() if key != "recording_content_hash"}
    )
    n4_contract._validate_recording_fixture(controlled)
    return controlled


def _bind_synthetic_served_response(response: dict[str, Any]) -> None:
    """Keep every representation of one changed response bound to the same bytes."""
    import copy

    from polisyos.pdc import gy_content_hash

    raw = response.get("raw_response")
    if not isinstance(raw, str):
        raise ValueError("synthetic_served_response_bytes_missing")
    payload = json.loads(raw)
    response["raw_response_hash"] = gy_content_hash(raw)
    response["parsed"] = copy.deepcopy(payload)
    response["raw_llm_response"] = copy.deepcopy(payload)


def _controlled_consolidation_response(raw: str) -> str:
    """Project only the current draft fields accepted by the consolidation parser."""
    from polisyos.common.serialization import extract_llm_json_object

    draft = extract_llm_json_object(raw)
    fields = ("narrative", "interventions", "rationale", "alternatives_considered", "confidence")
    payload = {field: draft[field] for field in fields if field in draft}
    if not payload:
        raise ValueError("controlled_candidate_consolidation_payload_missing")
    return json.dumps(payload, sort_keys=True, separators=(",", ":"))


def _controlled_budget_draft_response(
    raw: str,
    *,
    outcome_variable: str,
    single_fiscal_action: bool,
    problem_frame_ref: str,
) -> str:
    """Write a synthetic budget draft independently of the formalizer output."""
    from polisyos.common.serialization import extract_llm_json_object

    parent = extract_llm_json_object(raw)
    multipliers: tuple[str | int, ...] = (2,) if single_fiscal_action else ("1", "1.5", "2")
    interventions = []
    for index, multiplier in enumerate(multipliers, start=1):
        parameters: dict[str, Any] = {"multiplier": multiplier}
        if not single_fiscal_action:
            parameters.update(
                target_world_slot="government.balance",
                sign="increase",
                outcome_slots=[outcome_variable],
                effect_path=["government.balance", outcome_variable],
                estimand="average_treatment_effect",
            )
        else:
            parameters = {"multiplier": multiplier}
        interventions.append(
            {
                "name": f"Synthetic fiscal budget multiplier {index}",
                "description": "Candidate-only budget adjustment for simulation review.",
                "mechanism_type": "budget_allocation_multiplier",
                "parameters": parameters,
                "rationale": "Synthetic candidate input; grounding is not established.",
            }
        )
    parent.update(
        draft_id="synthetic_fiscal_budget_multiplier_draft",
        problem_frame_ref=problem_frame_ref,
        narrative=(
            "Evaluate candidate government-balance budget multipliers against the declared "
            "fiscal outcome in simulation."
        ),
        rationale="This synthetic draft is a test input; no empirical effect is established.",
        confidence=0.0,
        alternatives_considered=[],
        interventions=interventions,
    )
    return json.dumps(parent, sort_keys=True, separators=(",", ":"))


def _controlled_wdi_trinity_response(
    raw: str,
    *,
    outcome_variable: str,
    problem: Any | None = None,
    labor_problem: Any | None = None,
    single_fiscal_action: bool = False,
    candidate_scenario_single_set_to: bool = False,
) -> str:
    """Rebind the retained actions to the exact candidate-only lever contract."""
    from polisyos.common.serialization import extract_llm_json_object

    trinity = extract_llm_json_object(raw)
    policy_spec = trinity["policy_spec"]
    interventions = policy_spec["interventions"]
    source_parameters = policy_spec["parameters"]
    selected = [item for item in interventions if item.get("kind") == "procurement_shock_intensity"]
    if len(selected) != 1:
        raise ValueError("controlled_candidate_recording_intervention_contract_mismatch")
    source_intervention = selected[0]
    source_parameter_specs = [
        item
        for item in source_parameters
        if item.get("intervention_id") == source_intervention["intervention_id"]
    ]
    if len(source_parameter_specs) != 1:
        raise ValueError("controlled_candidate_recording_parameter_contract_mismatch")
    expected_source_kinds = {
        "tax_relief_rate",
        "procurement_shock_intensity",
        "credit_guarantee",
    }
    if (
        len(interventions) != len(expected_source_kinds)
        or {item.get("kind") for item in interventions} != expected_source_kinds
    ):
        raise ValueError("controlled_candidate_recording_action_roster_mismatch")

    if labor_problem is None and not single_fiscal_action:
        source_actions = interventions
        multiplier_values = ("1", "1.5", "2")
        action_ids = tuple(f"fiscal_budget_multiplier_{index}" for index in range(1, 4))
    else:
        source_actions = [source_intervention]
        multiplier_values = (2,)
        action_ids = ("fiscal_budget_multiplier",)

    controlled_actions: list[dict[str, Any]] = []
    controlled_parameters: list[dict[str, Any]] = []
    for source_action, multiplier, intervention_id in zip(
        source_actions, multiplier_values, action_ids, strict=True
    ):
        parameter_specs = [
            item
            for item in source_parameters
            if item.get("intervention_id") == source_action["intervention_id"]
        ]
        if len(parameter_specs) != 1:
            raise ValueError("controlled_candidate_recording_parameter_contract_mismatch")
        action = source_action
        action["kind"] = "budget_allocation_multiplier"
        action["intervention_id"] = intervention_id
        action["params"] = {
            "multiplier": multiplier,
            "target_world_slot": "government.balance",
            "sign": "increase",
            "outcome_slots": [outcome_variable],
            "effect_path": ["government.balance", outcome_variable],
            "estimand": "average_treatment_effect",
        }
        if single_fiscal_action or candidate_scenario_single_set_to:
            # The single-root set-to contract accepts one integer and no
            # auxiliary keys. The L6 mechanism binding and resulting N4 atom
            # retain the target slot; the design problem retains its outcome.
            action["params"] = {"multiplier": multiplier}
        action["notes"] = [
            "do.target=government.balance sign=increase "
            f"outcome={outcome_variable} "
            f"effect_path=government.balance,{outcome_variable}"
        ]
        parameter_specs[0].update(
            {
                "intervention_id": intervention_id,
                "param_id": f"{intervention_id}_parameter",
                "param_path": "multiplier",
                "default_value": str(multiplier),
                "min_value": "1",
                "max_value": "2",
            }
        )
        controlled_actions.append(action)
        controlled_parameters.append(parameter_specs[0])

    intervention = controlled_actions[0]
    parameter_specs = controlled_parameters
    model_spec = trinity["model_spec"]
    agent_config = model_spec.get("agent_config")
    if isinstance(agent_config, dict) and agent_config.get("interaction_topology") == "none":
        agent_config["interaction_topology"] = None
    policy_spec.update(
        policy_id="synthetic_fiscal_budget_multiplier_candidate",
        description=(
            "Candidate-only government-balance multiplier fixture; effect grounding is not "
            "established."
        ),
        labels=["synthetic", "candidate_only", "fiscal_budget_multiplier"],
        interventions=controlled_actions,
        parameters=controlled_parameters,
    )
    if labor_problem is not None:
        if outcome_variable != "global.unemployment_rate":
            raise ValueError("controlled_labor_recording_outcome_mismatch")
        intervention["intervention_id"] = "labor_budget_multiplier"
        parameter_specs[0]["intervention_id"] = "labor_budget_multiplier"
        parameter_specs[0]["param_id"] = "labor_multiplier"
        trinity["policy_spec"].update(
            policy_id="synthetic_usa_labor_candidate_policy",
            description="Synthetic USA 2024 total_labor_force unemployment candidate multiplier.",
            labels=["synthetic", "candidate_only", "usa_labor", "total_labor_force", "2024"],
            interventions=[intervention],
            parameters=parameter_specs,
        )
        if not candidate_scenario_single_set_to:
            model = trinity["model_spec"]
            model.update(
                model_id="synthetic_usa_labor_candidate_model",
                labels=["synthetic", "candidate_only", "usa_labor", "total_labor_force", "2024"],
                assumptions=[],
                notes=["synthetic_candidate_model_not_empirically_grounded"],
            )
    effective_problem = problem or labor_problem
    if effective_problem is not None and (single_fiscal_action or candidate_scenario_single_set_to):
        frame_owner = getattr(effective_problem, "to_ir_problem_frame", None)
        if not callable(frame_owner):
            raise TypeError("controlled_candidate_problem_frame_projection_missing")
        projected_frame = frame_owner()
        dump = getattr(projected_frame, "model_dump", None)
        if not callable(dump):
            raise TypeError("controlled_candidate_problem_frame_projection_untyped")
        trinity["problem_frame"] = dump(mode="json")
        source_model_spec = trinity.get("model_spec")
        data_snapshot_ref = (
            source_model_spec.get("data_snapshot_ref")
            if isinstance(source_model_spec, dict)
            else None
        )
        if not isinstance(data_snapshot_ref, str) or not data_snapshot_ref:
            raise ValueError("controlled_candidate_model_snapshot_ref_missing")
        model_spec_owner = getattr(effective_problem, "to_model_spec", None)
        if not callable(model_spec_owner):
            raise TypeError("controlled_candidate_model_spec_projection_missing")
        projected_model_spec = model_spec_owner(data_snapshot_ref=data_snapshot_ref)
        model_dump = getattr(projected_model_spec, "model_dump", None)
        if not callable(model_dump):
            raise TypeError("controlled_candidate_model_spec_projection_untyped")
        trinity["model_spec"] = model_dump(mode="json")
    elif labor_problem is not None:
        frame = trinity["problem_frame"]
        frame.update(
            problem_id=labor_problem.design_problem_id,
            domain=labor_problem.domain,
            narrative=labor_problem.nl_provenance.raw_request,
            labels=["synthetic", "candidate_only", "usa_labor", "total_labor_force", "2024"],
        )
        frame["objectives"] = [
            {
                **frame["objectives"][0],
                "objective_id": "unemployment",
                "metric_id": "unemployment_rate",
                "direction": "minimize",
            }
        ]
    return json.dumps(trinity, sort_keys=True, separators=(",", ":"))


def _controlled_fiscal_multipass_response(
    raw: str,
    *,
    warning: str,
    intervention_name: str,
) -> str:
    """Replace captured review claims with one explicit candidate limitation."""
    from polisyos.common.serialization import extract_llm_json_object

    payload = extract_llm_json_object(raw)
    payload["confidence_adjustment"] = 0.0
    payload["findings"] = [
        {
            "category": "side_effect",
            "severity": "medium",
            "description": warning,
            "suggested_fix": "Require independent causal and measurement evidence.",
            "affected_intervention": intervention_name,
            "anchor": "intervention:0",
        }
    ]
    return json.dumps(payload, sort_keys=True, separators=(",", ":"))


def _controlled_fiscal_critic_response(
    raw: str,
    *,
    warning: str,
    problem_frame_ref: str,
    ir_ref: str,
) -> str:
    """Bind a synthetic critique to this fixture's formalized candidate bytes."""
    from polisyos.common.serialization import extract_llm_json_object

    payload = extract_llm_json_object(raw)
    payload.update(
        problem_frame_ref=problem_frame_ref,
        ir_ref=ir_ref,
        verdict="NEEDS_REVISION",
        alignment_score=0.0,
        completeness_score=0.0,
        overall_quality=0.0,
        issues=[
            {
                "issue_id": "SYNTHETIC-GROUNDING-001",
                "category": "ALIGNMENT",
                "severity": "WARNING",
                "message": warning,
                "location": "model_spec.assumptions",
                "suggestion": "Require independent causal and measurement evidence.",
            }
        ],
        reflexion_hint=warning,
    )
    return json.dumps(payload, sort_keys=True, separators=(",", ":"))


def _controlled_labor_stage_response(
    raw: str, *, role: str, problem: Any, ir_ref: str, single_set_to: bool
) -> str:
    """Create explicit synthetic labor stages without inheriting foreign claims."""
    from polisyos.common.serialization import extract_llm_json_object

    payload = extract_llm_json_object(raw)
    warning = (
        "For USA 2024 total_labor_force unemployment minimization, the scenario coupling "
        "is synthetic and empirical grounding is not established."
    )
    if role == "draft":
        payload.update(
            draft_id="synthetic_usa_labor_candidate_draft",
            problem_frame_ref=problem.design_problem_id,
            narrative=(
                "Candidate USA 2024 total_labor_force unemployment minimization with a "
                "government-balance budget multiplier."
            ),
            rationale=warning,
            confidence=0.0,
            alternatives_considered=[],
            interventions=[
                {
                    "name": "Candidate labor budget multiplier",
                    "description": "Synthetic candidate for the declared USA labor outcome.",
                    "mechanism_type": "budget_allocation_multiplier",
                    "parameters": {"multiplier": 2}
                    if single_set_to
                    else {
                        "multiplier": 2,
                        "target_world_slot": "government.balance",
                        "outcome_slots": ["global.unemployment_rate"],
                        "effect_path": ["government.balance", "global.unemployment_rate"],
                        "sign": "increase",
                        "estimand": "average_treatment_effect",
                    },
                    "rationale": warning,
                }
            ],
        )
    elif role == "drafter_multipass":
        payload["confidence_adjustment"] = 0.0
        payload["findings"] = [
            {
                "category": "side_effect",
                "severity": "medium",
                "description": warning,
                "suggested_fix": "Establish independent causal and measurement evidence.",
                "affected_intervention": "Candidate labor budget multiplier",
                "anchor": "intervention:0",
            }
        ]
    elif role == "critic":
        payload.update(
            problem_frame_ref=problem.design_problem_id,
            ir_ref=ir_ref,
            verdict="NEEDS_REVISION",
            alignment_score=0.0,
            completeness_score=0.0,
            overall_quality=0.0,
            issues=[
                {
                    "issue_id": "SYNTHETIC-GROUNDING-001",
                    "category": "ALIGNMENT",
                    "severity": "WARNING",
                    "message": warning,
                    "location": "model_spec.assumptions",
                    "suggestion": "Establish independent causal and measurement evidence.",
                }
            ],
            reflexion_hint=warning,
        )
    else:
        raise ValueError("controlled_labor_recording_role_invalid")
    return json.dumps(payload, sort_keys=True, separators=(",", ":"))


def synthetic_served_wdi_provider_profile(
    recording: dict[str, Any],
    *,
    problem: Any,
    evidence_root: Path,
    labor_scope: bool = False,
    single_fiscal_action: bool = False,
    candidate_scenario_single_set_to: bool = False,
    preserve_captured_actions: bool = False,
    preserve_source_draft: bool = False,
):
    """Declare an error-free synthetic software-property profile from retained inputs.

    This is a new provider fixture. Any changed draft is a declared synthetic
    input linked to the captured source; no historical timing, request order or
    billing is replayed.
    """
    from polisyos.core.llm.response import _usage_quantity
    from polisyos.pdc import gy_content_hash
    from polisyos.runtime.quality.cycle_substrate import cycle_job_profile_selection_ref
    from tests._helpers.controlled_candidate_profile import (
        SyntheticCandidateProviderProfile,
        _declare_controlled_draft,
    )

    if type(preserve_source_draft) is not bool or (
        preserve_source_draft and (not preserve_captured_actions or labor_scope)
    ):
        raise ValueError("synthetic_provider_source_draft_scope_invalid")

    controlled = controlled_served_wdi_generation_recording(
        recording,
        outcome_variable=problem.outcome_of_interest.target_variable,
        problem=problem,
        labor_problem=problem if labor_scope else None,
        preserve_captured_actions=preserve_captured_actions,
        single_fiscal_action=single_fiscal_action,
        candidate_scenario_single_set_to=candidate_scenario_single_set_to,
    )
    if preserve_captured_actions and not preserve_source_draft:
        base_recording_id = str(recording.get("recording_id") or "recording")
        base_content_hash = str(recording.get("recording_content_hash") or "")
        _declare_controlled_draft(recording, controlled, overrides={})
        response_hashes = [
            item.get("raw_response_hash")
            for item in controlled["responses"]
            if isinstance(item, dict)
        ]
        identity_seed = gy_content_hash(
            {
                "base_recording_id": base_recording_id,
                "base_content_hash": base_content_hash,
                "response_hashes": response_hashes,
                "overlay": "synthetic_preformalizer_draft_preserving_actions",
            }
        ).removeprefix("sha256:")[:20]
        fixture_id = f"synthetic_served_wdi_n4_draft_{identity_seed}"
        controlled["fixture_id"] = fixture_id
        controlled["recording_id"] = fixture_id
        controlled["recording_source"] = "synthetic_controlled_draft_overlay_of_recorded_capture"
        controlled["derived_from_recording_id"] = base_recording_id
        controlled["derived_from_content_hash"] = base_content_hash
        controlled["recording_content_hash"] = gy_content_hash(
            {key: value for key, value in controlled.items() if key != "recording_content_hash"}
        )
        from tools.quality.validation import (
            check_layer3_gy_design_generation_contract as n4_contract,
        )

        n4_contract._validate_recording_fixture(controlled)
    parent_keys = {
        "draft": _SERVED_WDI_STAGE_PARENTS["draft"],
        "drafter_multipass": _SERVED_WDI_STAGE_PARENTS["drafter_multipass"],
        "drafter_consolidation": _SERVED_WDI_STAGE_PARENTS["draft"],
        "formalizer": _SERVED_WDI_STAGE_PARENTS["formalizer"],
        "critic": _SERVED_WDI_STAGE_PARENTS["critic"],
    }
    rows = []
    for stage, (role, response_hash) in parent_keys.items():
        matches = [
            (index, row)
            for index, row in enumerate(recording["responses"])
            if row.get("raw_response_hash") == response_hash and row.get("role") == role
        ]
        if len(matches) != 1:
            raise ValueError("synthetic_provider_parent_response_identity_unresolved")
        source_index, source = matches[0]
        controlled_source = controlled["responses"][source_index]
        if controlled_source.get("role") != role:
            raise ValueError("synthetic_provider_controlled_response_role_mismatch")
        if gy_content_hash(source["raw_response"]) != response_hash:
            raise ValueError("synthetic_provider_parent_response_content_mismatch")
        body = controlled_source["raw_response"]
        controlled_response_hash = controlled_source.get("raw_response_hash")
        if stage == "drafter_consolidation" and (
            single_fiscal_action or candidate_scenario_single_set_to
        ):
            body = _controlled_consolidation_response(body)
            controlled_response_hash = gy_content_hash(body)
        if gy_content_hash(body) != controlled_response_hash:
            raise ValueError("synthetic_provider_controlled_response_content_mismatch")
        raw_usage = source.get("usage")
        if not isinstance(raw_usage, dict):
            raise ValueError("synthetic_provider_explicit_usage_values_missing")
        # Choose new declared test input values, never infer historical availability.
        selected_values = {
            key: raw_usage[key]
            for key in ("prompt_tokens", "completion_tokens", "total_tokens")
            if key in raw_usage
        }
        quantity = _usage_quantity(selected_values)
        if quantity.status != "known":
            raise ValueError("synthetic_provider_explicit_usage_values_invalid")
        declared_usage = {
            "prompt_tokens": quantity.prompt_tokens,
            "completion_tokens": quantity.completion_tokens,
            "total_tokens": quantity.total_tokens,
            "usage_status": "known",
        }
        row = {
            "status": source["status"],
            "source_model_id": source["model_id"],
            "raw_response": body,
            "raw_response_hash": controlled_response_hash,
            "usage": declared_usage,
            "legacy_counter_availability": "not_established",
            "usage_declaration": "new_synthetic_test_input_not_provider_measurement",
            "parent_role": role,
            "parent_response_hash": response_hash,
        }
        rows.append((stage, json.dumps(row, sort_keys=True, separators=(",", ":"))))
    return SyntheticCandidateProviderProfile(
        model_id=str(recording["model_id"]),
        profile_selection_ref=cycle_job_profile_selection_ref(problem),
        source_recording_id=str(recording["recording_id"]),
        source_recording_content_hash=str(recording["recording_content_hash"]),
        controlled_recording_content_hash=str(controlled["recording_content_hash"]),
        response_rows=tuple(rows),
        evidence_root=evidence_root,
    )


def controlled_served_wdi_problem(problem: Any, *, raw_request: str) -> Any:
    """Build the existing served WDI fixture's candidate-only global scalar problem.

    The only declared intervention is the captured budget-allocation multiplier
    targeting ``government.balance``; its selected fixture outcome is
    ``global.tax_rate``. Both are global scalar slots. This adapts the controlled
    test parent and does not assert a grounded or authoritative effect.
    """
    from polisyos.runtime.quality.design_problem import _QualifiedOutcomeOfInterestV3

    if (
        type(raw_request) is not str
        or SERVED_WDI_FISCAL_SCOPE_SOURCE not in raw_request
        or SERVED_WDI_CANDIDATE_ONLY_SOURCE not in raw_request
    ):
        raise ValueError("served_wdi_fiscal_fixture_request_scope_mismatch")
    model_dump = getattr(problem, "model_dump", None)
    if not callable(model_dump):
        raise TypeError("served_wdi_fiscal_fixture_problem_untyped")
    payload = model_dump(mode="json")
    if not isinstance(payload, dict):
        raise TypeError("served_wdi_fiscal_fixture_problem_untyped")
    payload["schema_version"] = "policyos.runtime.design_problem.v3"
    payload["problem_statement"] = (
        "Assess a candidate-only fiscal scenario for Ukraine using 2024 data: "
        "test a government-balance budget multiplier against the global tax-rate outcome."
    )
    payload["domain"] = "fiscal"
    payload["nl_provenance"].update(
        {"raw_request": raw_request, "source_surface": "runtime.control.nl_request"}
    )
    payload["jurisdiction_time"].update(
        {
            "region": "UKR",
            "valid_time": "2024",
            "as_of": "2024-12-31",
            "policy_time": "2024",
            "data_time": "2024",
        }
    )
    payload["objectives"][0].update(
        {
            "objective_id": "tax_rate",
            "description": "Maximize the hypothetical global tax-rate outcome for fiscal review.",
            "metric_id": "tax_rate",
            "direction": "maximize",
        }
    )
    payload["constraints"] = [
        {
            "constraint_id": "fiscal_request_scope",
            "description": SERVED_WDI_FISCAL_SCOPE_SOURCE,
            "hard": True,
            "admissibility_basis": "request_text",
            "source_text": SERVED_WDI_FISCAL_SCOPE_SOURCE,
        },
        {
            "constraint_id": "no_authority_without_a",
            "description": SERVED_WDI_CANDIDATE_ONLY_SOURCE,
            "hard": True,
            "admissibility_basis": "request_text",
            "source_text": SERVED_WDI_CANDIDATE_ONLY_SOURCE,
        },
    ]
    payload["stakeholders"] = [
        {
            "stakeholder_id": "fiscal_analysts",
            "name": "Ukrainian fiscal analysts",
            "role": "reviewer",
        }
    ]
    payload["outcome_of_interest"].update(
        {
            "target_variable": "global.tax_rate",
            "metric_id": "tax_rate",
            "estimand": (
                "Hypothetical effect of the government-balance multiplier on the global tax rate."
            ),
            "direction": "maximize",
        }
    )
    payload["candidate_lever_space"] = {
        "allowed_operator_kinds": ["budget_allocation_multiplier"],
        "candidate_levers": [
            {
                "lever_id": "fiscal_budget_multiplier",
                "operator_kind": "budget_allocation_multiplier",
                "instrument": "Budget allocation multiplier",
                "target_slot": "government.balance",
            }
        ],
    }
    result = type(problem).model_validate(payload)
    if (
        type(result.outcome_of_interest) is not _QualifiedOutcomeOfInterestV3
        or result.nl_provenance.raw_request != raw_request
        or result.nl_provenance.source_surface != "runtime.control.nl_request"
    ):
        raise ValueError("served_wdi_fiscal_fixture_problem_binding_mismatch")
    return result


def _retained_native_epoch_custodian(
    appointments: Sequence[object], *, store: FileSystemCAS
) -> NativeEpochFixtureCustodian | None:
    """Return the latest appointment's custodian only for this exact CAS context."""
    store_root = store.root.resolve()
    for appointment in reversed(appointments):
        custodian = getattr(appointment, "custodian", None)
        if (
            isinstance(custodian, NativeEpochFixtureCustodian)
            and custodian.store is store
            and custodian.store.root.resolve() == store_root
        ):
            return custodian
    return None


def make_wdi_port_case(
    tmp_path,
    monkeypatch,
    *,
    control,
    closure,
    previous_case=None,
    candidate_world_refreshes=(),
    candidate_scenario_generation=False,
    candidate_generation_recording: dict[str, Any] | None = None,
    candidate_provider_gateway=None,
    epoch_scope_payload: Mapping[str, object] | None = None,
    authority_purpose: str = "publication",
    reentry_budget_usd: Decimal = Decimal("0.10"),
    fixture_epoch_id: int | None = None,
    fixture_attempt_ids: tuple[str, ...] = (_ATTEMPT_ID,),
    select_ordinary_offer: Callable[
        [read_api.catalog.CanonicalAcquisitionAuthority, VerifiedAcquisitionRouteClosure],
        tuple[VerifiedAcquisitionRouteClosure, OrdinaryAcquisitionOffer],
    ]
    | None = None,
):
    """Create the real port; external policy appointment follows a terminal refusal.

    No native producer is patched. The caller executes once, observes quarantine,
    appoints the exact persisted prepared basis, then starts a distinct action.
    A restarted fixture reuses external inputs and opens a fresh owner bridge.
    """
    store = control._artifact_store
    runtime_root = Path(control._cas_root)
    ordinary_offers: tuple[OrdinaryAcquisitionOffer, ...] = ()
    if previous_case is None:
        repo = tmp_path / "repo"
        entry = _entry()
        if not fixture_attempt_ids or len(set(fixture_attempt_ids)) != len(fixture_attempt_ids):
            raise ValueError("fixture attempts must be distinct and nonempty")
        provisions = tuple(
            _write_family_receipt(
                repo,
                entry_id=entry.entry_id,
                attempt_id=attempt_id,
                receipt=_family_receipt(attempt_id=attempt_id),
                receipt_path=(
                    "evidence/worldbank-wdi-live-harness.json"
                    if index == 0
                    else f"evidence/worldbank-wdi-live-harness-{index}.json"
                ),
            )
            for index, attempt_id in enumerate(fixture_attempt_ids)
        )
        authority, _ = _resolver(repo, authority_entry=entry, live_harness_receipts=provisions)
        if select_ordinary_offer is not None:
            legacy_route_id = closure.route_id
            closure, offer = select_ordinary_offer(authority, closure)
            assert closure.ordinary_offer == offer and closure.route_id != legacy_route_id
            ordinary_offers = (offer,)
            candidate_world_refreshes = tuple(
                refresh.model_copy(update={"route_id": closure.route_id})
                if refresh.route_id == legacy_route_id
                else refresh
                for refresh in candidate_world_refreshes
            )
        registry = read_api.catalog.AcquisitionAuthorityRegistry.model_validate_json(
            authority.registry_path.read_bytes()
        )
        scope = hashlib.sha256(
            canon.to_canonical_bytes([closure.tenant_id, closure.cell_id])
        ).hexdigest()
        owner_root = runtime_root / "runtime/acquisition/world-growth" / scope
        args = production_admission_inputs(
            tmp_path / "owners",
            store=store,
            authority=authority,
            overlay_path=owner_root / "overlay.duckdb",
            epoch_history_root=owner_root / "epochs",
            scope_payload=epoch_scope_payload,
            authority_purpose=authority_purpose,
        )
        if fixture_epoch_id is not None:
            args["epoch_id"] = fixture_epoch_id
        selected = AcquisitionWorldGrowthRoute(
            **{
                name: args[name]
                for name in (
                    "epoch_id",
                    "epoch_scope_identity",
                    "authority_purpose",
                    "valid_effect_coordinate_evidence_ref",
                    "visibility_knowledge_cutoff_evidence_ref",
                    "purpose_admission_cutoff_evidence_ref",
                    "facet_source_refs",
                )
            },
            tenant_id=closure.tenant_id,
            cell_id=closure.cell_id,
            run_id=closure.run_id,
            route_id=closure.route_id,
            design_problem_ref=closure.design_problem_ref,
            reentry_budget_usd=reentry_budget_usd,
        )
        appointments = []
        deployment = None
    else:
        authority = previous_case.authority
        ordinary_offers = previous_case.bridge.config.ordinary_offers
        repo = authority.repo_root
        registry = read_api.catalog.AcquisitionAuthorityRegistry.model_validate_json(
            authority.registry_path.read_bytes()
        )
        args = {**previous_case.call_args, "artifact_store": store}
        selected = previous_case.selected
        if fixture_epoch_id is not None:
            args["epoch_id"] = fixture_epoch_id
            selected = AcquisitionWorldGrowthRoute.model_validate(
                {**selected.model_dump(mode="python"), "epoch_id": fixture_epoch_id}
            )
        appointments = previous_case.appointments
        deployment = (
            build_semantic_epoch_native_deployment(appointments[-1].config)
            if appointments
            else None
        )
    bridge_repo_root = repo
    generation_repo_root = (
        Path(__file__).resolve().parents[2] if candidate_scenario_generation else repo
    )

    bridge = AcquisitionWorldGrowthBridge(
        config=AcquisitionWorldGrowthConfig(
            routes=(selected,),
            candidate_world_refreshes=tuple(candidate_world_refreshes),
            ordinary_offers=ordinary_offers,
        ),
        repo_root=bridge_repo_root,
        runtime_root=runtime_root,
        authority=authority,
        artifact_store=store,
        event_log=control._diagnostic_event_log,
        epoch_deployment=deployment,
        promotion_runtime=control._promotion_runtime,
        cycle_substrate_context_admission_owner=(control._cycle_substrate_context_admission_owner),
        control_store=control._control_store,
        action_head_sink=control.acquisition_route_sink,
        source_control_service=control,
    )
    transport_calls = intercepted_wdi_transport(monkeypatch)
    # Only candidate generation is a fixture; every re-entry owner still runs.
    from polisyos.runtime.quality.generation_cycle import N4GenerationPort

    if candidate_scenario_generation and candidate_provider_gateway is not None:
        original_generation_port = N4GenerationPort.__call__

        async def fixture_candidates(port, problem, *, cycle_index):
            candidate_provider_gateway.admit_compiled_problem(problem)
            return await original_generation_port(port, problem, cycle_index=cycle_index)

    elif candidate_scenario_generation:
        from polisyos.runtime.quality.design_generation import (
            generate_design_candidate_scenario_proposal_under_a,
        )
        from tools.quality.validation import (
            check_layer3_gy_design_generation_contract as n4_contract,
        )

        recording = (
            candidate_generation_recording
            if candidate_generation_recording is not None
            else load_served_wdi_generation_recording(generation_repo_root)
        )
        recording_model_id = str(recording["model_id"])
        controlled = controlled_served_wdi_generation_recording(
            recording,
            outcome_variable=closure.design_problem.outcome_of_interest.target_variable,
        )
        recorded_client = n4_contract.RecordedGenerationReplayClient(controlled)

        async def fixture_candidates(port, problem, *, cycle_index):
            del cycle_index
            assert port._model_id == recording_model_id
            return await generate_design_candidate_scenario_proposal_under_a(
                problem,
                model_id=port._model_id,
                llm_client=recorded_client,
                repo_root=generation_repo_root,
                cycle_substrate_context=port._cycle_substrate_context,
            )
    else:
        candidates = _CgfGenerationPort(target_world_slots=("government.balance",))

        async def fixture_candidates(_port, problem, *, cycle_index):
            return await candidates(problem, cycle_index=cycle_index)

    monkeypatch.setattr(N4GenerationPort, "__call__", fixture_candidates)

    def appoint_native_policy():
        """Sign the already persisted negative's exact prepared basis, without activation."""
        _ref, deferral, _attempt = bridge._load_deferral(closure)
        negative = deferral.negative_receipt
        assert negative.failure_codes == ("policy_admission_missing",)
        ref = negative.prepared_epoch_ref
        statement = contracts.epoch.load_verified_epoch_statement(
            store=store, ref=ref, expected_kind="epoch.prepared"
        )
        prepared = semantic_epoch.PreparedSemanticEpoch(
            **statement,
            prepared_epoch_ref=ref,
            prepared_content_hash=semantic_epoch._model_hash(
                b"polisyos.epoch.prepared.v1\0", statement
            ),
        )
        history = FileSemanticEpochHistoryRepository(
            root=args["epoch_history_root"], artifacts=store
        )
        custodian = _retained_native_epoch_custodian(appointments, store=store)
        native = sign_native_epoch_scenario(
            SimpleNamespace(
                store=store,
                prepared=prepared,
                query=prepared.query,
                history=history,
                service=None,
            ),
            tmp_path / "institution",
            custodian=custodian,
            prior_config=appointments[-1].config if appointments else None,
        )
        bridge.epoch_deployment = native.deployment
        appointments.append(native)
        return native

    port = WorldBankWDIAcquisitionExecutionPort(
        authority=authority,
        registry=registry,
        provision=authority.provision,
        provision_content_sha256=authority.provision_content_sha256,
        runtime_state_root=runtime_root,
        artifact_store=store,
        world_growth_bridge=bridge,
    )
    return SimpleNamespace(
        port=port,
        bridge=bridge,
        transport_calls=transport_calls,
        appointments=appointments,
        appoint_native_policy=appoint_native_policy,
        authority=authority,
        selected=selected,
        call_args=args,
        closure=closure,
    )


def begin_current_wdi_action(control, closure, *, job_id: str):
    """Persist requested and executing heads for a direct-owner witness."""

    from polisyos.runtime.http.services.acquisition_action_service import (
        AcquisitionActionService,
    )

    sink = control.acquisition_route_sink
    action_generation = sink.resolve_action_generation(
        tenant_id=closure.tenant_id,
        cell_id=closure.cell_id,
        run_id=closure.run_id,
        source_job_id=closure.source_job_id,
        route_id=closure.route_id,
        job_id=job_id,
    )
    requested = AcquisitionActionService._phase_receipt(
        action_generation=action_generation,
        closure=closure,
        job_id=job_id,
        decision_ref=closure.route_id,
        receipt_phase="requested",
        predecessor_receipt_ref=None,
        owner_receipt_refs=(),
    )
    requested_head = sink.persist_phase(requested)
    executing = AcquisitionActionService._phase_receipt(
        action_generation=action_generation,
        closure=closure,
        job_id=job_id,
        decision_ref=closure.route_id,
        receipt_phase="executing",
        predecessor_receipt_ref=requested_head.receipt_ref,
        owner_receipt_refs=(),
    )
    executing_head = sink.persist_phase(executing)
    return SimpleNamespace(
        action_generation=action_generation,
        job_id=job_id,
        requested_head=requested_head,
        executing_head=executing_head,
    )


def select_current_wdi_action_outcome(control, action, result):
    """Commit the exact owner CAS as the current ActionHead outcome."""

    return control.acquisition_route_sink.persist_action_outcome_selection(
        action.executing_head.receipt_ref, result.owner_receipt_refs
    )
