"""Prepare the configured candidate HTE profile for Search task admission."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from typing import Any, Literal

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, model_validator

from polisyos.core.artifacts.canonical_profile import CoreJsonReadLimits
from polisyos.core.artifacts.manifest import ArtifactRef, artifact_ref_identity_key
from polisyos.core.contracts.control import ObservationalHTERequestV2, ObservationalRunInput
from polisyos.scientist.methods.search.uncertainty import (
    SearchHTESourceProjectionVerifier,
    SearchInputDependency,
    SearchOwnerSelectedSourceGraph,
    SearchRuntimeStageConfiguration,
    SearchUncertaintyHTERequestProjection,
    SearchUncertaintyOwnerTaskContext,
    SearchUncertaintyRefinementProfile,
    SearchUncertaintySemanticScope,
    SearchUncertaintyStore,
    _canonical_sha256,
    _load_typed_search_artifact,
    _resolve_hte_source_projection_join,
    _selected_ref,
    _validate_search_owner_task_context,
    persist_search_uncertainty_v2,
)

_STAGE_CONFIGURATION_KIND = "scientist.search.runtime_stage_configuration"
_STAGE_PACKAGE = "polisyos.scientist.methods.search.funnel."
_HTE_RUNTIME_METHOD = "causal.hte.causal_forest@2.0.0"

# These stock caches and ports are outside the direct observational method
# request. The stock Blueprint keeps reporting its full configuration.
_OUTSIDE_HTE_STAGE_BINDINGS = {
    "unserialized_stage_config:funnel_L1_heuristic._evaluated_hashes": (
        _STAGE_PACKAGE + "level1_heuristic.Level1CheapHeuristic",
        "evaluated_hashes",
    ),
    "unserialized_stage_config:funnel_L1_heuristic._failure_cache": (
        _STAGE_PACKAGE + "level1_heuristic.Level1CheapHeuristic",
        "failure_cache",
    ),
    "unserialized_stage_config:funnel_L2_causal._last_identification_artifacts": (
        _STAGE_PACKAGE + "level2_causal.Level2CausalPlausibility",
        "last_identification_artifacts",
    ),
    "unserialized_stage_config:funnel_L2_causal._last_identification_audit_refs": (
        _STAGE_PACKAGE + "level2_causal.Level2CausalPlausibility",
        "last_identification_audit_refs",
    ),
    "unserialized_stage_config:funnel_L3_medium.engine._backend": (
        _STAGE_PACKAGE + "level3_medium.Level3MediumFidelity",
        "engine.backend",
    ),
    "unserialized_stage_config:funnel_L4_full.stage.engine._backend": (
        _STAGE_PACKAGE + "level4_full.Level4FullFidelity",
        "stage.engine.backend",
    ),
    "dynamic_stage_binding:funnel_L6_promotion._promotion_runner": (
        _STAGE_PACKAGE + "level6_promotion.Level6PromotionStage",
        "promotion_runner",
    ),
    "dynamic_stage_binding:funnel_L6_promotion._promotion_owner_recheck": (
        _STAGE_PACKAGE + "level6_promotion.Level6PromotionStage",
        "promotion_owner_recheck",
    ),
    "dynamic_stage_binding:funnel_L6_promotion._prepare_protected_promotion": (
        _STAGE_PACKAGE + "level6_promotion.Level6PromotionStage",
        "prepare_protected_promotion",
    ),
    "unserialized_stage_config:funnel_L6_promotion._promotion_port": (
        _STAGE_PACKAGE + "level6_promotion.Level6PromotionStage",
        "promotion_port",
    ),
}


class BlueprintHTEProfile(BaseModel):
    """A configured, candidate-only declaration for an exact Blueprint run."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    profile_id: Literal["blueprint_selected_rows_causal_forest@1.0"] = (
        "blueprint_selected_rows_causal_forest@1.0"
    )
    run_id: str = Field(min_length=1)
    tenant_id: str = Field(min_length=1)
    cell_id: str = Field(min_length=1)
    subject_ref: ArtifactRef
    plan_ref: ArtifactRef
    catalog_ref: ArtifactRef
    rule_ref: ArtifactRef
    method_profile_ref: ArtifactRef
    assignment_ref: ArtifactRef
    method_abi_digest: str = Field(pattern=r"^[a-f0-9]{64}$")
    scoped_configuration_sha256: str = Field(pattern=r"^[a-f0-9]{64}$")
    observational_input: ObservationalRunInput
    declared_scope: SearchUncertaintySemanticScope
    valid_from: AwareDatetime
    valid_until: AwareDatetime

    @model_validator(mode="after")
    def _check_selected_declaration(self) -> BlueprintHTEProfile:
        if self.valid_from >= self.valid_until:
            raise ValueError("blueprint HTE profile must have a nonempty validity window")
        refs = (
            self.subject_ref,
            self.plan_ref,
            self.catalog_ref,
            self.rule_ref,
            self.method_profile_ref,
            self.assignment_ref,
        )
        if any(ref.manifest_profile_sha256 is None for ref in refs):
            raise ValueError("blueprint HTE profile requires exact manifest selections")
        observation = self.observational_input
        request = observation.hte_request
        if (
            observation.protocol != "method_input_envelope_v1"
            or observation.method.fqn != _HTE_RUNTIME_METHOD
            or type(request) is not ObservationalHTERequestV2
            or request.search_uncertainty_task_binding_ref is not None
            or request.estimand != "mean_effect_over_selected_x"
            or request.target_scope != "selected_evaluation_rows"
            or request.requested_guarantee != "backend_conditional_interval"
        ):
            raise ValueError("blueprint HTE profile requires the registered pre-dispatch request")
        scope = self.declared_scope
        if (
            scope.unit_binding_status != "bound"
            or scope.requested_target_scope != request.target_scope
            or scope.outcome_variable_id != request.outcome_variable_id
            or scope.treatment_variable_id != request.treatment_variable_id
            or scope.control_value != request.control_value
            or scope.treated_value != request.treated_value
        ):
            raise ValueError("blueprint HTE scope disagrees with its typed request")
        return self


def _same_ref(active: ArtifactRef | None, configured: ArtifactRef) -> bool:
    return active is not None and artifact_ref_identity_key(active) == artifact_ref_identity_key(
        configured
    )


def match_blueprint_hte_profile(
    profile: BlueprintHTEProfile,
    draft: SearchUncertaintyOwnerTaskContext,
    *,
    now: datetime,
) -> bool:
    """Require the exact active workflow, candidate, plan, source and time.

    Args:
        profile: The declaration supplied by the configured Runtime owner.
        draft: The actual current Blueprint inputs.
        now: The prepared selection time.

    Returns:
        Whether the declaration selects this exact task.
    """
    inputs = {item.role_path: item.ref for item in draft.selected_state_input_refs}
    return (
        profile.valid_from <= now < profile.valid_until
        and (draft.run_id, draft.tenant_id, draft.cell_id)
        == (profile.run_id, profile.tenant_id, profile.cell_id)
        and draft.selected_method_fqn == profile.observational_input.method.fqn
        and draft.selected_selection_ref is not None
        and _same_ref(draft.subject_ref, profile.subject_ref)
        and _same_ref(draft.selected_plan_ref, profile.plan_ref)
        and _same_ref(inputs.get("method_catalog_snapshot"), profile.catalog_ref)
        and _same_ref(inputs.get("observational_data"), profile.observational_input.source_ref)
    )


def scope_blueprint_hte_configuration(
    raw: SearchRuntimeStageConfiguration,
) -> SearchRuntimeStageConfiguration | None:
    """Project instantiated stage settings for the direct candidate HTE purpose.

    The selected HTE procedure has its own method, input and resource
    bindings. The simulation backend and protected-promotion effect are
    separate from that procedure. Unknown dynamic stages do not qualify.

    Args:
        raw: The persisted configuration of the instantiated stage stack.

    Returns:
        Configuration for the selected observational procedure, if resolvable.
    """
    original_payload = {
        "owner_fqn": raw.owner_fqn,
        "stages": raw.stages,
        "unresolved_bindings": raw.unresolved_bindings,
    }
    if _canonical_sha256(original_payload) != raw.configuration_sha256:
        return None
    stages = {str(stage["stage_name"]): dict(stage) for stage in raw.stages}
    unresolved_bindings = set(raw.unresolved_bindings)
    for binding, (implementation, port) in _OUTSIDE_HTE_STAGE_BINDINGS.items():
        stage_name = binding.split(":", maxsplit=1)[-1].split(".", maxsplit=1)[0]
        stage = stages.get(stage_name)
        if stage is not None and stage.get("implementation_fqn") == implementation:
            stage[port] = "outside_selected_hte_procedure"
            unresolved_bindings.discard(binding)
    if unresolved_bindings:
        return None
    scoped_payload = {
        "owner_fqn": raw.owner_fqn,
        "stages": tuple(
            {**stage, "configuration_purpose": "blueprint_candidate_hte_pre_dispatch"}
            for stage in stages.values()
        ),
        "unresolved_bindings": (),
    }
    return SearchRuntimeStageConfiguration(
        **scoped_payload,
        configuration_sha256=_canonical_sha256(scoped_payload),
    )


def _matches_registered_method_params(
    declared: dict[str, Any] | None,
    registered: dict[str, Any],
) -> bool:
    if declared is None or declared.keys() != registered.keys():
        return False
    comparable = dict(declared)
    for name, value in declared.items():
        if type(value) is Decimal:
            expected = registered[name]
            if type(expected) is not float or not value.is_finite():
                return False
            registered_decimal = Decimal(str(expected))
            if value != registered_decimal or value.is_signed() != registered_decimal.is_signed():
                return False
            # Workflow JSON numbers become Decimal. Only use the registered
            # float after confirming its decimal form is exactly that value.
            comparable[name] = expected
    try:
        return _canonical_sha256(comparable) == _canonical_sha256(registered)
    except (TypeError, ValueError):
        return False


def prepare_blueprint_hte_context(
    store: SearchUncertaintyStore,
    profile: BlueprintHTEProfile,
    draft: SearchUncertaintyOwnerTaskContext,
    *,
    now: datetime,
    method_abi_version: str,
    method_abi_digest: str,
    inference_profile_id: str,
    resolved_params: dict[str, Any],
    seed: int,
    limits: CoreJsonReadLimits,
    source_verifier: SearchHTESourceProjectionVerifier,
) -> SearchUncertaintyOwnerTaskContext | None:
    """Bind configured declarations to the selected live Runtime owners.

    The Runtime caller supplies only method facts from its actual registration
    and a verified resource policy. Search independently checks its existing
    content join and records the normal selected graph for task admission.

    Args:
        store: The configured Runtime CAS under its active owner scope.
        profile: The installed declaration for this run.
        draft: The inputs selected by the current Blueprint.
        now: The selection time.
        method_abi_version: The version of the resolved Runtime method.
        method_abi_digest: The digest recomputed from its registered signature.
        inference_profile_id: The Runtime-selected inference profile.
        resolved_params: Method parameters from the same Runtime policy.
        seed: The Runtime method's exact pre-dispatch seed.
        limits: Bounded source-read limits.
        source_verifier: Runtime's existing source-content join.

    Returns:
        The ready candidate task context when all selected inputs resolve.
    """
    if (
        not match_blueprint_hte_profile(profile, draft, now=now)
        or draft.selected_configuration_ref is None
        or method_abi_digest != profile.method_abi_digest
        or not _matches_registered_method_params(draft.selected_method_params, resolved_params)
    ):
        return None
    raw_configuration = _load_typed_search_artifact(
        store,
        draft.selected_configuration_ref,
        SearchRuntimeStageConfiguration,
        kind=_STAGE_CONFIGURATION_KIND,
    )
    configuration = scope_blueprint_hte_configuration(raw_configuration)
    if (
        raw_configuration.configuration_sha256 != draft.selected_stage_config_sha256
        or configuration is None
        or configuration.configuration_sha256 != profile.scoped_configuration_sha256
    ):
        return None
    _load_typed_search_artifact(
        store,
        profile.rule_ref,
        SearchUncertaintyRefinementProfile,
        kind="scientist.search.uncertainty_refinement_profile",
    )

    scope = profile.declared_scope
    selected_input = profile.observational_input
    native_request = selected_input.hte_request
    if (
        type(native_request) is not ObservationalHTERequestV2
        or draft.selected_selection_ref is None
        or scope.unit_scope_ref is None
    ):
        return None
    _, selection_manifest = _selected_ref(
        store, draft.selected_selection_ref, role="policy_selection"
    )
    candidate_edges = tuple(edge for edge in selection_manifest.inputs if edge.role == "candidate")
    if len(candidate_edges) != 1 or (
        candidate_edges[0].artifact_id,
        candidate_edges[0].manifest_profile_sha256,
    ) != (profile.subject_ref.artifact_id, profile.subject_ref.manifest_profile_sha256):
        return None
    request = SearchUncertaintyHTERequestProjection.model_validate(
        {
            **native_request.model_dump(exclude={"schema_version"}),
            "control_value": float(native_request.control_value),
            "treated_value": float(native_request.treated_value),
        }
    )
    selected_inputs = (
        SearchInputDependency(role_path="method_catalog_snapshot", ref=profile.catalog_ref),
        SearchInputDependency(role_path="source_variable_assignment", ref=profile.assignment_ref),
    )
    joined, _ = _resolve_hte_source_projection_join(
        verifier=source_verifier,
        store=store,
        selected_method_input_ref=selected_input.source_ref,
        basis=_ConfiguredSourceBasis(
            selected_method_input_ref=selected_input.source_ref,
            selected_state_input_refs=selected_inputs,
            unit_scope_ref=scope.unit_scope_ref,
        ),
        request_projection=request,
        limits=limits,
    )
    if joined is None:
        return None
    configuration_ref = persist_search_uncertainty_v2(store, configuration)
    # The exact selected plan supplies the declared executable procedure. Its
    # concrete node and parameters are independently joined to the catalog.
    fields = {
        "selected_configuration_ref": configuration_ref,
        "selected_stage_config_sha256": configuration.configuration_sha256,
        "selected_rule_ref": profile.rule_ref,
        "selected_profile_ref": profile.method_profile_ref,
        "selected_procedure_ref": profile.plan_ref,
        "selected_method_abi_version": method_abi_version,
        "selected_method_abi_digest": method_abi_digest,
        "selected_method_input_ref": selected_input.source_ref,
        "selected_method_input_content_sha256": selected_input.source_ref.artifact_id.hex,
        "selected_method_params": resolved_params,
        "selected_method_params_sha256": _canonical_sha256(resolved_params),
        "selected_method_seed": seed,
        "selected_inference_profile_id": inference_profile_id,
        "selected_state_input_refs": selected_inputs,
        "request_projection": request,
        "semantic_scope": scope,
    }
    graph_roots = {
        "candidate": profile.subject_ref,
        "execution_plan": profile.plan_ref,
        "policy_selection": draft.selected_selection_ref,
        "stage_configuration": configuration_ref,
        "selected_rule": profile.rule_ref,
        "selected_profile": profile.method_profile_ref,
        "selected_procedure": profile.plan_ref,
        "selected_method_input": selected_input.source_ref,
        "quantity": scope.quantity_ref,
        "treatment_contrast": scope.treatment_contrast_ref,
        "population": scope.population_ref,
        "outcome": scope.outcome_ref,
        "unit_scope": scope.unit_scope_ref,
        **{item.role_path: item.ref for item in selected_inputs},
    }
    graph_ref = persist_search_uncertainty_v2(
        store,
        SearchOwnerSelectedSourceGraph(
            roots=tuple(
                SearchInputDependency(role_path=role, ref=ref)
                for role, ref in sorted(graph_roots.items())
            ),
        ),
    )
    context = SearchUncertaintyOwnerTaskContext.model_validate(
        {
            **draft.model_dump(),
            **fields,
            "selected_source_graph_ref": graph_ref,
            "status": "ready",
            "missing_slices": (),
        }
    )
    _validate_search_owner_task_context(store, context)
    return context


@dataclass(frozen=True, slots=True)
class _ConfiguredSourceBasis:
    """Match the existing HTE verifier's exact candidate inputs."""

    selected_method_input_ref: ArtifactRef
    selected_state_input_refs: tuple[SearchInputDependency, ...]
    unit_scope_ref: ArtifactRef
    unit_binding_status: Literal["bound"] = "bound"
