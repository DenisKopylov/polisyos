"""Annual WDI candidate inputs for the existing served X03 scenario."""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass, replace
from decimal import Decimal
from pathlib import Path
from typing import TYPE_CHECKING, Any

from polisyos.core.artifacts import ArtifactStore
from polisyos.runtime.quality.design_problem import DesignProblem

if TYPE_CHECKING:
    from polisyos.runtime.quality.candidate_simulation import (
        CandidateSimulationScenarioProfile,
        CandidateSimulationSyntheticModelDeclarationV1,
    )
    from tests._helpers.controlled_candidate_profile import SyntheticCandidateProviderProfile
    from tests._helpers.lane01_wdi_profiles import CandidateWDIProfile

CPI_OUTCOME_SLOT = "global.consumer_price_index"
CPI_STATE_PATH = "market.avg_price"
CPI_UNIT_ID = "index"
CPI_BASE_YEAR = 2010
CPI_PRE_ACQUISITION_BASELINE = 0.0
CPI_SCENARIO_PROFILE_ID = "e02.lane01.x03.cpi.fp-cpi-totl.level.base-2010-100.candidate-only"
CPI_SCENARIO_SCOPE_SOURCE = (
    "For Ukraine in calendar year 2024, use the annual World Bank FP.CPI.TOTL consumer "
    "price index level with base year 2010=100. This candidate-only fixture exercises "
    "a direct tax_relief_rate set-to on global.tax_rate from a declared 1.0 ratio baseline "
    "to 0.0, with a declared synthetic CPI response; it does not establish authority or a law."
)


@dataclass(frozen=True, slots=True)
class AnnualWDICandidateCase:
    """Declare the manually supplied physical and semantic mappings for one case."""

    source: CandidateWDIProfile
    key: str
    domain: str
    subject: str
    objective_id: str
    unit_description: str
    state_path: str
    target_baseline: float
    profile_id: str
    scope_source: str

    @property
    def metric_id(self) -> str:
        """Return the metric label of the declared model output slot."""
        return self.source.target_slot.rsplit(".", 1)[-1]

    @property
    def action_id(self) -> str:
        """Return the unique action ID used by the draft and formalizer."""
        return f"lane01_x03_{self.key}_tax_relief_rate"

    @property
    def scope_profile_id(self) -> str:
        """Return the scope identity for the selected annual country row."""
        return f"scope:lane01-{self.key}-{self.source.country_code.lower()}-{self.source.year}:v1"


def x03_cpi_case() -> AnnualWDICandidateCase:
    """Return the unchanged CPI source, model slot and intervention baseline."""
    from tests._helpers.lane01_wdi_profiles import CPI_PROFILE

    return AnnualWDICandidateCase(
        source=CPI_PROFILE,
        key="cpi",
        domain="economic",
        subject="consumer price index level",
        objective_id="consumer_price_index_level",
        unit_description="index level on the World Bank 2010=100 base",
        state_path=CPI_STATE_PATH,
        target_baseline=1.0,
        profile_id=CPI_SCENARIO_PROFILE_ID,
        scope_source=CPI_SCENARIO_SCOPE_SOURCE,
    )


def load_x03_labor_holdout(
    selection_path: Path,
) -> tuple[AnnualWDICandidateCase, bytes, Decimal]:
    """Bind an independently chosen official row without deriving its model contrast.

    The manifest selects only the country, year and captured response. Source
    semantics and the numerical model envelope are fixed before case selection.
    The SHA-256 verifies the selected bytes and does not attest their authority.
    """
    from tests._helpers.lane01_wdi_profiles import UNEMPLOYMENT_PROFILE

    selection = json.loads(selection_path.read_bytes())
    if not isinstance(selection, dict) or selection.keys() != {
        "country_code",
        "country_id",
        "year",
        "response_path",
        "response_sha256",
    }:
        raise ValueError("x03_holdout_selection_shape_invalid")
    country = selection["country_code"]
    country_id = selection["country_id"]
    year = selection["year"]
    path = selection["response_path"]
    expected_digest = selection["response_sha256"]
    if (
        not isinstance(country, str)
        or not re.fullmatch("[A-Z]{3}", country)
        or not isinstance(country_id, str)
        or not re.fullmatch("[A-Z]{2}", country_id)
        or type(year) is not int
        or not 1900 <= year <= 9999
        or not isinstance(path, str)
        or not path
        or not isinstance(expected_digest, str)
        or not re.fullmatch("[a-f0-9]{64}", expected_digest)
    ):
        raise ValueError("x03_holdout_selection_coordinates_invalid")
    with (selection_path.parent / path).open("rb") as stream:
        body = stream.read(65_537)
    if len(body) > 65_536 or hashlib.sha256(body).hexdigest() != expected_digest:
        raise ValueError("x03_holdout_response_bytes_mismatch")
    rows = json.loads(body, parse_float=Decimal, parse_int=Decimal)
    if (
        not isinstance(rows, list)
        or len(rows) != 2
        or not isinstance(rows[1], list)
        or len(rows[1]) != 1
        or not isinstance(rows[1][0], dict)
    ):
        raise ValueError("x03_holdout_response_denominator_invalid")
    row = rows[1][0]
    profile = UNEMPLOYMENT_PROFILE
    indicator = row.get("indicator")
    geography = row.get("country")
    if (
        not isinstance(indicator, dict)
        or indicator.get("id") != profile.indicator_id
        or not isinstance(geography, dict)
        or geography.get("id") != country_id
        or row.get("countryiso3code") != country
        or row.get("date") != str(year)
    ):
        raise ValueError("x03_holdout_response_scope_mismatch")
    if row.get("unit") not in ("", profile.raw_unit):
        raise ValueError("x03_holdout_response_unit_mismatch")
    raw = row.get("value")
    if not isinstance(raw, Decimal) or not raw.is_finite() or not 1 <= raw <= 50:
        raise ValueError("x03_holdout_response_outside_candidate_envelope")
    profile = replace(
        profile, country_code=country, country_id=country_id, year=year, fixture_value=float(raw)
    )
    return (
        AnnualWDICandidateCase(
            source=profile,
            key="labor",
            domain="social",
            subject="modeled annual unemployment share of the total labor force",
            objective_id="unemployment_rate",
            unit_description="percent of the total labor force converted to a ratio",
            state_path="market.unemployment_rate",
            target_baseline=0.01,
            profile_id="e02.lane01.x03.labor.sl-uem-totl-zs.percent-to-ratio.candidate-only",
            scope_source=(
                f"For {country} in calendar year {year}, use World Bank {profile.indicator_id} "
                "modeled unemployment as a share of the total labor force. Compare the "
                "registered tax-rate set-to from a declared 0.01 ratio baseline to 0.0 "
                "in a synthetic scenario with no empirical causal or publication authority."
            ),
        ),
        body,
        raw,
    )


def build_x03_cpi_design_problem() -> DesignProblem:
    """Preserve the existing CPI entry point."""
    return build_x03_annual_design_problem(x03_cpi_case())


def build_x03_annual_design_problem(case: AnnualWDICandidateCase) -> DesignProblem:
    """Bind the declared case to the existing served DesignProblem input."""
    from tests._helpers import acquisition_chain, controlled_candidate_profile

    recording = acquisition_chain.load_served_wdi_generation_recording()
    parent = controlled_candidate_profile._current_compiler_problem(recording)
    base = acquisition_chain.controlled_served_wdi_problem(
        parent,
        raw_request=acquisition_chain.SERVED_WDI_FISCAL_REQUEST,
    )
    payload = base.model_dump(mode="json")
    candidate_only_source = acquisition_chain.SERVED_WDI_CANDIDATE_ONLY_SOURCE
    country = case.source.country_code
    year = str(case.source.year)
    start_date, end_date = f"{year}-01-01", f"{year}-12-31"
    raw_request = (
        f"{case.scope_source} The requested observation uses construct "
        f"{case.source.construct} for target world slot {case.source.target_slot}. "
        f"It covers the {case.source.population.replace('_', ' ')} at country scope "
        f"during annual observation time from {start_date} through {end_date}. "
        f"{candidate_only_source}"
    )
    payload["schema_version"] = "policyos.runtime.design_problem.v3"
    payload["domain"] = case.domain
    payload["problem_statement"] = case.scope_source
    payload["nl_provenance"].update(
        {"raw_request": raw_request, "source_surface": "runtime.control.nl_request"}
    )
    payload["jurisdiction_time"].update(
        {
            "region": country,
            "valid_time": year,
            "as_of": end_date,
            "policy_time": year,
            "data_time": year,
            "time_semantics": {"frequency": "Y", "start_date": start_date, "step_count": 1},
        }
    )
    payload["objectives"] = [
        {
            "objective_id": case.objective_id,
            "description": (
                f"Assess {case.subject} for {country} in {year} in the declared candidate scenario."
            ),
            "metric_id": case.metric_id,
            "direction": "minimize",
        }
    ]
    payload["outcome_of_interest"].update(
        {
            "target_variable": case.source.target_slot,
            "metric_id": case.metric_id,
            "estimand": (
                f"Candidate-only annual {case.source.indicator_id} ({case.unit_description}); "
                "the synthetic NCM response is not an empirical effect."
            ),
            "direction": "minimize",
        }
    )
    payload["candidate_lever_space"] = {
        "allowed_operator_kinds": ["tax_relief_rate"],
        "candidate_levers": [
            {
                "lever_id": case.action_id,
                "operator_kind": "tax_relief_rate",
                "instrument": "Registered candidate tax relief rate",
                "target_slot": "global.tax_rate",
            },
        ],
    }
    payload["evidence_acquisition_needs"] = {
        "needs": [
            {
                "need_id": f"{country.lower()}_{case.objective_id}_{year}",
                "question": f"Which source supplies {case.subject} for {country} in {year}?",
                "required_for": "Candidate-only input availability.",
            }
        ]
    }
    payload["runtime_hints"]["n7_scope_profile"] = {
        "profile_id": case.scope_profile_id,
        "jurisdiction": country,
        "population": case.source.population,
        "entity_scope": "country",
        "time_window": {"start": start_date, "end": end_date},
        "time_role": "observation_time",
        "granularity": "annual",
        "required_constructs": [case.source.construct],
    }
    for constraint in payload["constraints"]:
        if constraint.get("constraint_id") == "fiscal_request_scope":
            constraint.update(
                {
                    "description": (case.scope_source),
                    "source_text": case.scope_source,
                }
            )
        elif constraint.get("constraint_id") == "no_authority_without_a":
            constraint["source_text"] = candidate_only_source
    return DesignProblem.model_validate(payload)


def build_x03_cpi_candidate_profile(
    **kwargs: Any,
) -> tuple[CandidateSimulationScenarioProfile, CandidateSimulationSyntheticModelDeclarationV1]:
    """Preserve the existing CPI candidate-profile entry point."""
    return build_x03_annual_candidate_profile(case=x03_cpi_case(), **kwargs)


def build_x03_annual_candidate_profile(
    *,
    case: AnnualWDICandidateCase,
    tmp_path: Path,
    store: ArtifactStore,
    problem: DesignProblem,
    source_owner_root: Path | None = None,
    prepared_substrate_registry: Any | None = None,
    invocation_quota_policy: Any | None = None,
    tenant_id: str | None = None,
    cell_id: str | None = None,
) -> tuple[CandidateSimulationScenarioProfile, CandidateSimulationSyntheticModelDeclarationV1]:
    """Bind the declared annual observation slot to the actual candidate WMR/N5 model.

    The initial zero means the observation has not been acquired. One registered
    ratio-valued intervention uses the declared baseline and sets the tax rate to zero.
    """
    import numpy as np

    from polisyos.core.artifacts import load_core_json_artifact
    from polisyos.data_requirement import DataRequirementScope
    from polisyos.foundry.execute.executor import get_state_path, load_state_snapshot
    from polisyos.ir.kernel.time_semantics import TimeSemantics
    from polisyos.ir.model_layer.model_spec import ModelSpec
    from polisyos.ir.model_layer.types import TimeFrequency
    from polisyos.pdc import gy_content_hash
    from polisyos.runtime.quality.candidate_simulation import (
        CandidateSimulationScenarioProfile,
        CandidateSimulationSyntheticModelDeclarationV1,
        candidate_simulation_profile_ref,
    )
    from polisyos.runtime.quality.substrate_registry import (
        current_catalog_serving_source,
        require_catalog_source_registry_binding,
    )
    from polisyos.runtime.quality.world_model_record import world_model_artifact_views
    from tests._helpers import acquisition_served_history, controlled_candidate_profile

    tenant_id = tenant_id or acquisition_served_history.TENANT
    cell_id = cell_id or acquisition_served_history.CELL

    source = case.source
    year = str(source.year)
    start_date = f"{year}-01-01"
    candidate_intents = problem.candidate_acquisition_intents
    required_need_ids = {
        need.need_id
        for need in problem.evidence_acquisition_needs.needs
        if need.status == "required"
    }
    if (
        candidate_intents is None
        or len(candidate_intents.intents) != 1
        or candidate_intents.intents[0].need_id not in required_need_ids
    ):
        raise ValueError("x03_annual_candidate_intent_missing_or_unbound")
    candidate_intent = candidate_intents.intents[0]
    raw_scope_profile = candidate_intent.to_scope_profile(
        design_problem_id=problem.design_problem_id
    )
    if not isinstance(raw_scope_profile, dict):
        raise ValueError("x03_annual_candidate_intent_scope_incomplete")
    raw_time_window = raw_scope_profile.get("time_window")
    if not isinstance(raw_time_window, dict):
        raise ValueError("x03_annual_n7_time_window_missing")
    declared_scope = DataRequirementScope.model_validate(
        {
            "population": raw_scope_profile.get("population"),
            "geography": raw_scope_profile.get("entity_scope"),
            "time": f"{raw_time_window.get('start')}/{raw_time_window.get('end')}",
            "time_role": raw_scope_profile.get("time_role"),
            "jurisdiction": raw_scope_profile.get("jurisdiction"),
        }
    )
    if (
        declared_scope.population != source.population
        or declared_scope.geography != "country"
        or declared_scope.jurisdiction != problem.jurisdiction_time.region
        or declared_scope.jurisdiction != source.country_code
        or declared_scope.time != f"{start_date}/{year}-12-31"
        or declared_scope.time_role != "observation_time"
        or raw_scope_profile.get("granularity") != "annual"
    ):
        raise ValueError("x03_annual_candidate_intent_scope_mismatch")
    candidate_resolution = "country_year"

    if (
        problem.outcome_of_interest.target_variable != source.target_slot
        or problem.jurisdiction_time.region != source.country_code
        or problem.jurisdiction_time.data_time != year
        or problem.problem_statement != case.scope_source
        or raw_scope_profile.get("profile_id")
        != f"candidate_acquisition_intent_{problem.design_problem_id}_{candidate_intent.need_id}"
        or raw_scope_profile.get("required_constructs") != [source.construct]
    ):
        raise ValueError("x03_annual_problem_scope_mismatch")
    if prepared_substrate_registry is None or source_owner_root is None:
        raise ValueError("x03_annual_selected_catalog_source_missing")
    selected_catalog_source = current_catalog_serving_source()
    source_root = Path(source_owner_root).resolve(strict=True)
    if (
        selected_catalog_source is None
        or selected_catalog_source.repo_root != source_root
        or selected_catalog_source.source_owner_root != source_root
    ):
        raise ValueError("x03_annual_selected_catalog_source_owner_mismatch")
    require_catalog_source_registry_binding(
        source_root,
        prepared_substrate_registry,
        selected_catalog_source,
    )
    prepared_entry_hashes = {
        entry.entry_content_hash for entry in prepared_substrate_registry.entries
    }

    profile, declaration, _world_build = (
        controlled_candidate_profile._build_configured_procurement_profile(
            recorded_problem=problem,
            artifact_store=store,
            tenant_id=tenant_id,
            cell_id=cell_id,
            tmp_path=tmp_path,
            source_root=source_root / "controlled-candidate-source",
            repo_root=controlled_candidate_profile.REPO_ROOT,
            basis_repo_root=controlled_candidate_profile.REPO_ROOT,
            l6_source_owner_root=source_owner_root,
            invocation_quota_policy=invocation_quota_policy,
            prepared_substrate_registry=prepared_substrate_registry,
            use_prepared_substrate_registry_as_is=True,
            candidate_model_time_semantics=TimeSemantics(
                frequency=TimeFrequency.YEAR,
                start_date=start_date,
                step_count=1,
            ),
            candidate_population_scope=declared_scope.population,
            candidate_resolution=candidate_resolution,
            rule_operator_kind="tax_relief_rate",
            rule_parameter_id="rate",
            rule_target_world_slot="global.tax_rate",
            rule_unit_id="ratio",
            rule_minimum=0,
            rule_maximum=0,
            target_baseline=case.target_baseline,
            outcome_baseline=CPI_PRE_ACQUISITION_BASELINE,
            candidate_outcome_state_path=case.state_path,
            candidate_outcome_unit_id=source.canonical_unit,
            candidate_outcome_noise_stddev=0.0,
        )
    )
    if profile.context_inputs.substrate_registry != prepared_substrate_registry:
        raise ValueError("x03_annual_prepared_catalog_registry_not_reused")
    if any(
        reference.startswith("lane0://")
        for reference in profile.context_inputs.substrate_registry.source_catalog_refs
    ):
        raise ValueError("x03_annual_context_registry_has_unbound_lane0_source")

    profile_payload = profile.model_dump(mode="json", exclude={"content_hash"})
    profile_payload["profile_id"] = case.profile_id
    profile = CandidateSimulationScenarioProfile.model_validate(
        {
            **profile_payload,
            "content_hash": gy_content_hash(profile_payload),
        }
    )
    declaration_payload = declaration.model_dump(mode="json", exclude={"content_hash"})
    declaration_payload.update(
        {
            "profile_config_ref": candidate_simulation_profile_ref(profile),
            "profile_content_hash": profile.content_hash,
        }
    )
    declaration = CandidateSimulationSyntheticModelDeclarationV1.model_validate(
        {
            **declaration_payload,
            "content_hash": gy_content_hash(declaration_payload),
        }
    )
    world = profile.context_inputs.world_model_record
    binding = world.slot_binding(source.target_slot)
    target_binding = world.slot_binding("global.tax_rate")
    views = world_model_artifact_views(world)
    model_spec = ModelSpec.model_validate(load_core_json_artifact(store, views.model_spec_ref))
    resolved_entry_hashes = {
        entry.entry_content_hash for entry in world.substrate_registry_ref.resolved_entries
    }
    if views.bound_state_snapshot_ref is None:
        raise ValueError("x03_annual_candidate_profile_bound_state_missing")
    if target_binding is None or not target_binding.state_path:
        raise ValueError("x03_annual_candidate_profile_tax_rate_binding_missing")
    bound_state = load_state_snapshot(store, snapshot_ref=views.bound_state_snapshot_ref)
    physical_outcome = np.asarray(get_state_path(bound_state, case.state_path))
    physical_tax_rate = np.asarray(get_state_path(bound_state, target_binding.state_path))
    if (
        binding is None
        or world.region_or_jurisdiction != declared_scope.jurisdiction
        or world.population_scope != declared_scope.population
        or world.resolution != candidate_resolution
        or world.policy_domain != problem.domain
        or world.valid_time_scope != problem.jurisdiction_time.valid_time
        or binding.state_path != case.state_path
        or binding.unit != source.canonical_unit
        or target_binding is None
        or target_binding.unit != "ratio"
        or profile.rule.operator_kind != "tax_relief_rate"
        or profile.rule.parameter_id != "rate"
        or profile.rule.target_world_slot != "global.tax_rate"
        or profile.rule.unit_id != "ratio"
        or profile.n5.baseline_state.get(source.target_slot) != CPI_PRE_ACQUISITION_BASELINE
        or profile.n5.baseline_state.get("global.tax_rate") != case.target_baseline
        or physical_outcome.size != 1
        or float(physical_outcome.item()) != CPI_PRE_ACQUISITION_BASELINE
        or physical_tax_rate.size != 1
        or float(physical_tax_rate.item())
        != float(np.asarray(case.target_baseline, dtype=physical_tax_rate.dtype))
        or declaration.outcome_variable != source.target_slot
        or declaration.outcome_unit_id != source.canonical_unit
        or declaration.outcome_per_target_unit != 0.5
        or declaration.outcome_noise_stddev != 0.0
        or not prepared_entry_hashes.issubset(resolved_entry_hashes)
        or model_spec.time_semantics is None
        or model_spec.time_semantics.frequency is not TimeFrequency.YEAR
        or model_spec.time_semantics.start_date != start_date
        or model_spec.time_semantics.step_count != 1
    ):
        raise ValueError("x03_annual_candidate_profile_binding_mismatch")
    return profile, declaration


def build_x03_cpi_candidate_provider(
    source_recording: dict[str, Any],
    **kwargs: Any,
) -> tuple[dict[str, Any], SyntheticCandidateProviderProfile]:
    """Preserve the existing CPI candidate-provider entry point."""
    return build_x03_annual_candidate_provider(source_recording, case=x03_cpi_case(), **kwargs)


def build_x03_annual_candidate_provider(
    source_recording: dict[str, Any],
    *,
    case: AnnualWDICandidateCase,
    problem: DesignProblem,
    profile: Any,
    store: ArtifactStore,
    evidence_root: Path,
) -> tuple[dict[str, Any], SyntheticCandidateProviderProfile]:
    """Build a source-bound, synthetic one-action N4 overlay.

    Recorded WDI N4 bytes are immutable parents only. The delivered candidate
    stages, their declared usage counters, and the NCM coefficient are new
    software-fixture inputs. They establish neither empirical causality nor
    authority.
    """
    from polisyos.core.artifacts import load_core_json_artifact
    from polisyos.ir.governance.problem_frame import ProblemDomain
    from polisyos.ir.model_layer.model_spec import ModelSpec
    from polisyos.ir.trinity import TrinityBundle
    from polisyos.pdc import gy_content_hash
    from polisyos.runtime.quality.candidate_simulation import CandidateSimulationScenarioProfile
    from polisyos.runtime.quality.cycle_substrate import cycle_job_profile_selection_ref
    from polisyos.runtime.quality.world_model_record import world_model_artifact_views
    from tests._helpers import acquisition_chain
    from tests._helpers.controlled_candidate_profile import (
        FIXED_FIXTURE_USAGE_BASIS,
        SyntheticCandidateProviderProfile,
    )
    from tools.quality.validation import (
        check_layer3_gy_design_generation_contract as n4_contract,
    )

    source = case.source
    country = source.country_code
    year = str(source.year)
    labels = ["synthetic", "candidate_only", country.lower(), case.key, year]
    if (
        type(problem) is not DesignProblem
        or type(profile) is not CandidateSimulationScenarioProfile
        or problem.outcome_of_interest.target_variable != source.target_slot
        or problem.jurisdiction_time.region != country
        or problem.jurisdiction_time.data_time != year
        or profile.context_inputs.world_model_record.policy_domain != problem.domain
        or profile.profile_selection_ref != cycle_job_profile_selection_ref(problem)
        or profile.context_inputs.world_model_record.slot_binding(source.target_slot) is None
    ):
        raise ValueError("x03_annual_provider_scope_mismatch")

    controlled = acquisition_chain.controlled_served_wdi_generation_recording(
        source_recording,
        # Keep the recorded fiscal action as the single parent before deriving
        # the candidate tax-rate set-to and requested annual WDI outcome.
        outcome_variable="global.tax_rate",
        single_fiscal_action=True,
    )
    source_rows = source_recording.get("responses")
    responses = controlled.get("responses")
    if (
        not isinstance(source_rows, list)
        or not isinstance(responses, list)
        or len(source_rows) != len(responses)
    ):
        raise ValueError("x03_annual_provider_recording_parent_denominator_mismatch")

    world = profile.context_inputs.world_model_record
    views = world_model_artifact_views(world)
    base_model = ModelSpec.model_validate(load_core_json_artifact(store, views.model_spec_ref))
    if base_model.time_semantics is None or base_model.calibrated or base_model.calibration_ref:
        raise ValueError("x03_annual_provider_model_scope_or_authority_mismatch")
    model = base_model.model_dump(mode="json")
    model.update(
        {
            "model_id": f"x03_{case.key}_synthetic_candidate_model",
            "data_snapshot_ref": str(views.data_snapshot_ref.artifact_id),
            "registry_bundle_ref": str(views.registry_bundle_ref.artifact_id),
            "labels": labels,
            "assumptions": [
                {
                    "assumption_id": f"x03_{case.key}_outcome_change_per_tax_rate_ratio",
                    "assumption_type": "structural",
                    "description": (
                        "Declared scenario-only NCM coefficient +0.5 "
                        f"{source.canonical_unit} units per unit increase in global.tax_rate. "
                        f"Set-to from {case.target_baseline} to 0.0; "
                        "there is no estimated causal effect."
                    ),
                    "confidence": "0.0",
                    "sensitivity_flag": True,
                }
            ],
        }
    )

    formalizer_parent_hashes = {
        acquisition_chain._SERVED_WDI_FIRST_FORMALIZER_HASH,
        acquisition_chain._SERVED_WDI_STAGE_PARENTS["formalizer"][1],
    }
    formalizer_indexes = [
        index
        for index, row in enumerate(source_rows)
        if row.get("role") == "formalizer"
        and row.get("raw_response_hash") in formalizer_parent_hashes
    ]
    if len(formalizer_indexes) != 2:
        raise ValueError("x03_annual_provider_formalizer_parent_denominator_mismatch")

    def set_response(response: dict[str, Any], payload: dict[str, Any]) -> None:
        response["raw_response"] = json.dumps(payload, sort_keys=True, separators=(",", ":"))
        acquisition_chain._bind_synthetic_served_response(response)

    target = {
        "kind": "predicate",
        "field": "id",
        "operator": "==",
        "value": country,
    }

    final_formalizer: dict[str, Any] | None = None
    final_parent_hash = acquisition_chain._SERVED_WDI_STAGE_PARENTS["formalizer"][1]
    for index in formalizer_indexes:
        source_row = source_rows[index]
        response = responses[index]
        if (
            source_row.get("status") != "success"
            or response.get("status") != "success"
            or source_row.get("role") != "formalizer"
            or gy_content_hash(source_row.get("raw_response"))
            != source_row.get("raw_response_hash")
        ):
            raise ValueError("x03_annual_provider_formalizer_parent_identity_mismatch")
        body = json.loads(response["raw_response"])
        policy = body["policy_spec"]
        actions = [
            item
            for item in policy["interventions"]
            if item.get("kind") == "budget_allocation_multiplier"
        ]
        if len(actions) != 1:
            raise ValueError("x03_annual_provider_budget_action_denominator_mismatch")
        action = actions[0]
        old_id = action["intervention_id"]
        old_parameters = [
            item for item in policy["parameters"] if item.get("intervention_id") == old_id
        ]
        if len(old_parameters) != 1:
            raise ValueError("x03_annual_provider_budget_parameter_denominator_mismatch")
        action_id = case.action_id
        action.update(
            {
                "kind": "tax_relief_rate",
                "intervention_id": action_id,
                "schedule": {"start_step": 0, "duration_steps": 1},
                "target": target,
                "params": {"rate": 0},
                "notes": [
                    "do.target=global.tax_rate sign=decrease "
                    f"outcome={source.target_slot} "
                    f"effect_path=global.tax_rate,{source.target_slot}; "
                    f"direct set-to from ratio baseline {case.target_baseline} to 0.0 under a declared "
                    "candidate-only synthetic NCM, not empirical causality"
                ],
            }
        )
        parameter = old_parameters[0]
        parameter.update(
            {
                "intervention_id": action_id,
                "param_id": "rate",
                "param_path": "rate",
                "default_value": "0",
                "min_value": "0",
                "max_value": "0.5",
            }
        )
        policy.update(
            {
                "policy_id": f"lane01_x03_{case.key}_candidate_policy",
                "description": (
                    f"Candidate-only {country} {year} {case.subject} scenario "
                    f"({case.unit_description}) with a declared synthetic model."
                ),
                "labels": labels,
                "interventions": [action],
                "parameters": [parameter],
            }
        )
        frame = body["problem_frame"]
        frame.update(
            {
                "problem_id": problem.design_problem_id,
                "domain": ProblemDomain.FISCAL.value,
                "narrative": problem.problem_statement,
                "labels": labels,
                "objectives": [
                    {
                        "objective_id": case.objective_id,
                        "metric_id": case.metric_id,
                        "direction": "minimize",
                        "weight": "1.0",
                    }
                ],
            }
        )
        body["model_spec"] = model
        TrinityBundle.model_validate(body)
        set_response(response, body)
        if source_row.get("raw_response_hash") == final_parent_hash:
            final_formalizer = response
    if final_formalizer is None:
        raise ValueError("x03_annual_provider_final_formalizer_missing")

    selected_parents = {
        stage: acquisition_chain._SERVED_WDI_STAGE_PARENTS[stage][1]
        for stage in ("draft", "drafter_multipass", "critic")
    }
    selected_draft_name = f"{country} {year} {case.subject} tax-rate set-to candidate"
    limitation = (
        f"The source-bound {case.subject} has a declared synthetic NCM response "
        "to the direct tax-rate set-to, not an empirical effect."
    )
    for source_row, response in zip(source_rows, responses, strict=True):
        parent_hash = source_row.get("raw_response_hash")
        role = source_row.get("role")
        if role == "draft" and parent_hash == selected_parents["draft"]:
            set_response(
                response,
                {
                    "draft_id": f"lane01-x03-{case.key}-{country.lower()}-{year}",
                    "problem_frame_ref": problem.design_problem_id,
                    "narrative": problem.problem_statement,
                    "rationale": limitation,
                    "confidence": 0.0,
                    "alternatives_considered": [f"Keep the source-bound {case.subject} unchanged."],
                    "interventions": [
                        {
                            "name": selected_draft_name,
                            "description": (
                                "Set the registered global.tax_rate ratio from "
                                f"{case.target_baseline} to 0.0 in the candidate-only scenario."
                            ),
                            "mechanism_type": "tax_relief_rate",
                            "target": target,
                            "parameters": {"rate": 0},
                            "rationale": limitation,
                        }
                    ],
                },
            )
        elif role == "drafter_multipass" and parent_hash == selected_parents["drafter_multipass"]:
            set_response(
                response,
                {
                    "confidence_adjustment": 0.0,
                    "findings": [
                        {
                            "category": "side_effect",
                            "severity": "medium",
                            "description": limitation,
                            "suggested_fix": "Establish independent causal and measurement evidence.",
                            "affected_intervention": selected_draft_name,
                            "anchor": "intervention:0",
                        }
                    ],
                },
            )
        elif role == "critic" and parent_hash == selected_parents["critic"]:
            set_response(
                response,
                {
                    "verdict": "NEEDS_REVISION",
                    "alignment_score": 0.0,
                    "completeness_score": 0.0,
                    "overall_quality": 0.0,
                    "problem_frame_ref": problem.design_problem_id,
                    "report_id": f"lane01_x03_{case.key}_candidate_critic",
                    "reflexion_hint": limitation,
                    "issues": [
                        {
                            "issue_id": f"LANE01-X03-SYNTHETIC-{case.key.upper()}-001",
                            "category": "alignment",
                            "severity": "warning",
                            "message": limitation,
                            "location": "model_spec.assumptions",
                            "suggestion": (
                                "Keep the effect candidate-only until an independently "
                                "grounded causal relationship exists."
                            ),
                        }
                    ],
                },
            )
    critic_matches = [
        response
        for source_row, response in zip(source_rows, responses, strict=True)
        if source_row.get("role") == "critic"
        and source_row.get("raw_response_hash") == selected_parents["critic"]
    ]
    if len(critic_matches) != 1:
        raise ValueError("x03_annual_provider_critic_denominator_mismatch")
    critic_payload = json.loads(critic_matches[0]["raw_response"])
    from tests._helpers.generic_n4_served_replay import _reviewed_formalizer_payload_ref

    critic_payload["ir_ref"] = _reviewed_formalizer_payload_ref(
        json.loads(final_formalizer["raw_response"])
    )
    set_response(critic_matches[0], critic_payload)

    identity = gy_content_hash(
        {
            "parent_recording_id": controlled["derived_from_recording_id"],
            "parent_content_hash": controlled["derived_from_content_hash"],
            "problem_id": problem.design_problem_id,
            "responses": [row.get("raw_response_hash") for row in responses],
            "outcome": source.target_slot,
            "base_year": source.index_base_year,
        }
    ).removeprefix("sha256:")[:20]
    fixture_id = f"synthetic_lane01_x03_{case.key}_n4_{identity}"
    controlled.update(
        {
            "design_problem_id": problem.design_problem_id,
            "fixture_id": fixture_id,
            "recording_id": fixture_id,
            "recording_source": f"synthetic_{country.lower()}_{case.key}_overlay_of_recorded_capture",
        }
    )
    controlled["recording_content_hash"] = gy_content_hash(
        {key: value for key, value in controlled.items() if key != "recording_content_hash"}
    )
    n4_contract._validate_recording_fixture(controlled)

    stage_parents = {
        "draft": ("draft", selected_parents["draft"]),
        "drafter_multipass": ("drafter_multipass", selected_parents["drafter_multipass"]),
        "drafter_consolidation": ("draft", selected_parents["draft"]),
        "formalizer": ("formalizer", final_parent_hash),
        "critic": ("critic", selected_parents["critic"]),
    }
    usage = {"prompt_tokens": 64, "completion_tokens": 32, "total_tokens": 96}
    provider_rows: list[tuple[str, str]] = []
    for stage, (parent_role, parent_hash) in stage_parents.items():
        matches = [
            (source_row, response)
            for source_row, response in zip(source_rows, responses, strict=True)
            if source_row.get("role") == parent_role
            and source_row.get("raw_response_hash") == parent_hash
        ]
        if len(matches) != 1:
            raise ValueError("x03_annual_provider_stage_parent_unresolved")
        source_row, response = matches[0]
        if (
            source_row.get("status") != "success"
            or response.get("status") != "success"
            or source_row.get("model_id") != source_recording.get("model_id")
            or gy_content_hash(source_row.get("raw_response")) != parent_hash
            or gy_content_hash(response.get("raw_response")) != response.get("raw_response_hash")
        ):
            raise ValueError("x03_annual_provider_stage_parent_content_mismatch")
        raw_response = response["raw_response"]
        if stage == "drafter_consolidation":
            raw_response = acquisition_chain._controlled_consolidation_response(raw_response)
        row = {
            "status": "success",
            "source_model_id": source_recording["model_id"],
            "raw_response": raw_response,
            "raw_response_hash": gy_content_hash(raw_response),
            "usage": {**usage, "usage_status": "known"},
            "legacy_counter_availability": "not_established",
            "usage_declaration": "new_synthetic_test_input_not_provider_measurement",
            "parent_role": parent_role,
            "parent_response_hash": parent_hash,
        }
        provider_rows.append((stage, json.dumps(row, sort_keys=True, separators=(",", ":"))))

    provider = SyntheticCandidateProviderProfile(
        model_id=str(source_recording["model_id"]),
        profile_selection_ref=cycle_job_profile_selection_ref(problem),
        source_recording_id=str(source_recording["recording_id"]),
        source_recording_content_hash=str(source_recording["recording_content_hash"]),
        controlled_recording_content_hash=str(controlled["recording_content_hash"]),
        response_rows=tuple(provider_rows),
        evidence_root=evidence_root,
        usage_basis=FIXED_FIXTURE_USAGE_BASIS,
    )
    return controlled, provider
