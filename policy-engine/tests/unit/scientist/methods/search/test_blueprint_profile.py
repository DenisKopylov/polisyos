"""Check the configured pre-dispatch profile's independent selectors."""

from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from pydantic import ValidationError

from polisyos.core.artifacts.manifest import ArtifactRef
from polisyos.core.contracts.control import ObservationalRunInput
from polisyos.scientist.methods.search.blueprint_profile import (
    BlueprintHTEProfile,
    _matches_registered_method_params,
    match_blueprint_hte_profile,
    scope_blueprint_hte_configuration,
)
from polisyos.scientist.methods.search.uncertainty import (
    SearchInputDependency,
    SearchRuntimeStageConfiguration,
    SearchUncertaintyOwnerTaskContext,
    SearchUncertaintySemanticScope,
    _canonical_sha256,
    resolve_search_uncertainty_store,
)

_OWNER = (
    "polisyos.scientist.nodes.builtins.decide.policy_blueprint_runtime_engine.run_runtime_funnel"
)
_STAGES = "polisyos.scientist.methods.search.funnel."
_METHOD = "causal.hte.causal_forest@2.0.0"


def _ref(digit: str, kind: str = "test.blueprint_scope") -> ArtifactRef:
    return ArtifactRef(
        artifact_id="sha256:" + digit * 64,
        kind=kind,
        media_type="application/json",
        manifest_profile_sha256="sha256:" + digit * 64,
    )


def _configuration(
    *,
    frac: float = 0.35,
    callback: str = "first-effect",
    stage_class: str = _STAGES + "level3_medium.Level3MediumFidelity",
    extra_unresolved: tuple[str, ...] = (),
) -> SearchRuntimeStageConfiguration:
    payload = {
        "owner_fqn": _OWNER,
        "stages": (
            {
                "stage_name": "funnel_L3_medium",
                "fidelity_level": 3,
                "implementation_fqn": stage_class,
                "subsample_fraction": frac,
            },
            {
                "stage_name": "funnel_L6_promotion",
                "fidelity_level": 6,
                "implementation_fqn": _STAGES + "level6_promotion.Level6PromotionStage",
                "promotion_owner_recheck": callback,
            },
        ),
        "unresolved_bindings": (
            "unserialized_stage_config:funnel_L3_medium.engine._backend",
            "dynamic_stage_binding:funnel_L6_promotion._promotion_owner_recheck",
            *extra_unresolved,
        ),
    }
    return SearchRuntimeStageConfiguration.model_validate(
        {**payload, "configuration_sha256": _canonical_sha256(payload)}
    )


def test_profile_config_fingerprints_exact_stage_scalars_and_rejects_unknown_ports():
    """Stage changes are visible and a matching field name cannot qualify a custom port."""
    original = scope_blueprint_hte_configuration(_configuration())
    changed = scope_blueprint_hte_configuration(_configuration(frac=0.50))
    effect_only = scope_blueprint_hte_configuration(_configuration(callback="another-effect"))
    assert original is not None and changed is not None and effect_only is not None
    assert original.configuration_sha256 != changed.configuration_sha256
    assert original.configuration_sha256 == effect_only.configuration_sha256
    assert original.stages[1]["promotion_owner_recheck"] == "outside_selected_hte_procedure"
    assert scope_blueprint_hte_configuration(_configuration(stage_class="custom.Level3")) is None
    assert (
        scope_blueprint_hte_configuration(
            _configuration(extra_unresolved=("dynamic_stage_binding:funnel_L3_medium._source",))
        )
        is None
    )
    mismatched_digest = _configuration().model_copy(update={"configuration_sha256": "f" * 64})
    assert scope_blueprint_hte_configuration(mismatched_digest) is None


@pytest.fixture
def selected_draft():
    """Bind declared test refs without granting admission to a result."""
    now = datetime(2026, 11, 24, 12, 0, tzinfo=UTC)
    request = ObservationalRunInput.model_validate(
        {
            "protocol": "method_input_envelope_v1",
            "source_ref": _ref("9", "ir.observation_method_input"),
            "method": {"fqn": _METHOD},
            "hte_request": {
                "schema_version": "polisyos.runtime.observational_hte_request.v2",
                "estimand": "mean_effect_over_selected_x",
                "target_scope": "selected_evaluation_rows",
                "outcome_variable_id": "outcome.effect",
                "treatment_variable_id": "policy.active",
                "control_value": 0.0,
                "treated_value": 1.0,
                "alpha": 0.05,
                "requested_guarantee": "backend_conditional_interval",
            },
        }
    )
    scope = SearchUncertaintySemanticScope(
        quantity_ref=_ref("1"),
        treatment_contrast_ref=_ref("2"),
        population_ref=_ref("3"),
        outcome_ref=_ref("4"),
        unit_scope_ref=_ref("5", "runtime.value_data_profile"),
        unit_binding_status="bound",
        treatment_variable_id="policy.active",
        outcome_variable_id="outcome.effect",
        control_value=0.0,
        treated_value=1.0,
        requested_target_scope="selected_evaluation_rows",
    )
    active = scope_blueprint_hte_configuration(_configuration())
    assert active is not None
    profile = BlueprintHTEProfile(
        run_id="blueprint-run",
        tenant_id="tenant-a",
        cell_id="cell-a",
        subject_ref=_ref("6", "scientist.policy_design.candidate"),
        plan_ref=_ref("7", "scientist.execution_plan"),
        catalog_ref=_ref("8", "foundry.method_catalog_snapshot"),
        rule_ref=_ref("a", "scientist.search.uncertainty_refinement_profile"),
        method_profile_ref=_ref("b", "runtime.observational_input_resource_policy"),
        assignment_ref=_ref("c", "runtime.value_owner_source_variable_assignment"),
        method_abi_digest="a" * 64,
        scoped_configuration_sha256=active.configuration_sha256,
        observational_input=request,
        declared_scope=scope,
        valid_from=now - timedelta(minutes=1),
        valid_until=now + timedelta(minutes=5),
    )
    draft = SearchUncertaintyOwnerTaskContext(
        owner_fqn=_OWNER,
        run_id=profile.run_id,
        tenant_id=profile.tenant_id,
        cell_id=profile.cell_id,
        subject_ref=profile.subject_ref,
        selected_plan_ref=profile.plan_ref,
        selected_selection_ref=_ref("d"),
        selected_method_fqn=_METHOD,
        selected_stage_config_sha256=active.configuration_sha256,
        selected_state_input_refs=(
            SearchInputDependency(role_path="observational_data", ref=request.source_ref),
            SearchInputDependency(role_path="method_catalog_snapshot", ref=profile.catalog_ref),
        ),
        status="not_established",
        missing_slices=(
            "semantic_scope_owner",
            "owned_hte_request_projection",
            "selected_method_seed",
            "selected_method_input_owner",
            "selected_method_input_content_digest",
            "selected_executable_plan_configuration_graph_rule_profile_procedure_selection",
            "selected_method_abi_params_profile",
        ),
    )
    return now, profile, draft


def test_profile_refuses_remote_expired_or_rebound_selection(selected_draft):
    """The configured scope never follows the same data into another prepared task."""
    now, profile, draft = selected_draft
    assert match_blueprint_hte_profile(profile, draft, now=now)
    assert not match_blueprint_hte_profile(profile, draft, now=profile.valid_until)
    for field, altered in (
        ("run_id", "other-run"),
        ("tenant_id", "tenant-b"),
        ("cell_id", "cell-b"),
        ("subject_ref", _ref("a")),
        ("selected_plan_ref", _ref("b")),
        ("selected_method_fqn", "causal.hte.double_ml@2.0.0"),
        ("selected_state_input_refs", draft.selected_state_input_refs[1:]),
    ):
        assert not match_blueprint_hte_profile(
            profile, draft.model_copy(update={field: altered}), now=now
        )
    rebound = draft.subject_ref.model_copy(update={"manifest_profile_sha256": "sha256:" + "e" * 64})
    assert not match_blueprint_hte_profile(
        profile, draft.model_copy(update={"subject_ref": rebound}), now=now
    )


def test_profile_validates_declared_outcome_matches_exact_runtime_request(selected_draft):
    """A different claimed outcome cannot borrow the selected physical source."""
    _, profile, _ = selected_draft
    scope = profile.declared_scope.model_copy(update={"outcome_variable_id": "foreign.effect"})
    with pytest.raises(ValidationError, match="scope disagrees"):
        BlueprintHTEProfile.model_validate(
            {**profile.model_dump(exclude_none=True), "declared_scope": scope}
        )


def test_registered_float_matches_only_the_exact_workflow_decimal():
    """The typed state carrier must not round a changed method parameter."""
    registered = {"alpha": 0.05, "n_jobs": 1}
    assert _matches_registered_method_params({"alpha": Decimal("0.050"), "n_jobs": 1}, registered)
    assert not _matches_registered_method_params(
        {"alpha": Decimal("0.0500000000000000000001"), "n_jobs": 1}, registered
    )
    assert not _matches_registered_method_params(
        {"alpha": Decimal("0.05"), "n_jobs": True}, registered
    )


def test_search_uses_the_runtime_guarded_cas_through_both_blueprint_carriers(tmp_path):
    """The blueprint retains the configured guard after resolving the Search port."""
    from polisyos.core.artifacts.ir_adapter import CoreToIRArtifactStoreAdapter
    from polisyos.core.artifacts.store import FileSystemCAS
    from polisyos.runtime.http.resilience import guard_runtime_cas

    guarded = guard_runtime_cas(FileSystemCAS(tmp_path, ownership_enforced=True))
    try:
        assert resolve_search_uncertainty_store(guarded) is guarded
        assert resolve_search_uncertainty_store(CoreToIRArtifactStoreAdapter(guarded)) is guarded
        assert resolve_search_uncertainty_store(tmp_path) is None
    finally:
        guarded.close()
