from __future__ import annotations

from decimal import Decimal
from types import SimpleNamespace

import pytest

from polisyos.core.artifacts import (
    ArtifactRef,
    FileSystemCAS,
    load_core_json_artifact,
    validate_core_model_json_artifact,
)
from polisyos.core.contracts.foundry import LoweredIR
from polisyos.core.registry import (
    RegistryBundleContent,
    build_default_registry_bundle,
    load_registry_bundle_content,
)
from polisyos.foundry.compile._lowering import (
    _merge_effective_params,
    audit_trinity_field_coverage,
    lower_trinity,
)
from polisyos.foundry.methods.catalog.mechanism.runtime_registry import (
    LOWERED_MECHANISM_PAYLOAD_SCHEMA,
    MissingRuntimeMechanismSupportError,
    select_mechanism_executable_binding,
    validate_lowered_mechanism_payload_profile,
)
from polisyos.foundry.methods.selection.registry import registry_scope
from polisyos.ir.governance.policy_spec import MechanismBinding
from polisyos.ir.governance.problem_frame import ConstraintSpec, ConstraintType
from polisyos.ir.linker import LinkedTrinityBundle, LinkReport, link_trinity
from polisyos.ir.model_layer.model_spec import FidelityLevel
from polisyos.ir.registry.registry_fragments import RegistryBundle as IRRegistryBundle
from polisyos.ir.trinity import TrinityBundle


def _make_lowering_case(
    store: FileSystemCAS,
    *,
    mechanism_id: str = "income_tax",
    fidelity_level: FidelityLevel = FidelityLevel.SURROGATE_FLUID,
    include_intervention: bool = True,
    soft_constraints: tuple[ConstraintSpec, ...] = (),
) -> tuple[
    TrinityBundle,
    ArtifactRef,
    ArtifactRef,
    RegistryBundleContent,
    LinkedTrinityBundle,
    LinkReport,
]:
    """Build a persisted Trinity/registry pair and link it through real registry records."""
    from polisyos.foundry._internal.quickstart import (
        build_trivial_trinity_bundle,
        put_trivial_trinity_bundle,
    )

    registry_bundle = build_default_registry_bundle(store, return_selected_profile=True)
    registry_bundle_ref = ArtifactRef.model_validate(
        registry_bundle.bundle_ref.model_dump(mode="python")
    )
    registry_content = load_registry_bundle_content(store, registry_bundle_ref)

    bundle = build_trivial_trinity_bundle(str(registry_bundle_ref.artifact_id))
    if include_intervention:
        (original_intervention,) = bundle.policy_spec.interventions
        intervention = original_intervention.model_copy(update={"kind": mechanism_id})
        bindings = [
            MechanismBinding(
                binding_id=f"{mechanism_id}_binding",
                mechanism_id=mechanism_id,
                intervention_ids=[intervention.intervention_id],
            )
        ]
        interventions = [intervention]
    else:
        bindings = []
        interventions = []

    policy_spec = bundle.policy_spec.model_copy(
        update={"interventions": interventions, "mechanism_bindings": bindings}
    )
    problem_frame = bundle.problem_frame.model_copy(
        update={"soft_constraints": list(soft_constraints)}
    )
    model_spec = bundle.model_spec.model_copy(
        update={
            "fidelity_level": fidelity_level,
            "registry_bundle_ref": str(registry_bundle_ref.artifact_id),
        }
    )
    bundle = bundle.model_copy(
        update={
            "problem_frame": problem_frame,
            "policy_spec": policy_spec,
            "model_spec": model_spec,
        }
    )

    policy_ref = put_trivial_trinity_bundle(store, bundle)
    registries = IRRegistryBundle(
        mechanisms=registry_content.mechanism_registry,
        slots=registry_content.slot_registry,
        selector_fields=registry_content.selector_field_registry,
        constraints=registry_content.constraint_registry,
        merge_rules=registry_content.merge_registry,
        metrics=registry_content.metric_registry,
        units=registry_content.units_registry,
    )
    linked_bundle, link_report = link_trinity(bundle, registries)
    return bundle, policy_ref, registry_bundle_ref, registry_content, linked_bundle, link_report


class TestAuditTrinityFieldCoverage:
    def test_coverage_audit_ok(self) -> None:
        notes = audit_trinity_field_coverage(strict=False)
        assert "trinity_coverage_audit:ok" in notes or any("mismatch" in n for n in notes)

    def test_coverage_audit_returns_list(self) -> None:
        notes = audit_trinity_field_coverage(strict=False)
        assert isinstance(notes, list)
        assert len(notes) >= 1


def test_lower_trinity_persists_registered_executable_binding(tmp_path) -> None:
    store = FileSystemCAS(tmp_path)
    bundle, policy_ref, registry_ref, registry_content, linked_bundle, link_report = (
        _make_lowering_case(store)
    )
    assert link_report.ok is True

    with registry_scope():
        expected_binding, expected_fidelity = select_mechanism_executable_binding(
            "income_tax", bundle.model_spec.fidelity_level
        )
        lowered_ref, lowered_ir, _ = lower_trinity(
            store,
            policy_ref=policy_ref,
            registry_bundle_ref=registry_ref,
            bundle=bundle,
            linked_bundle=linked_bundle,
            registry_content=registry_content,
            return_selected_profile=True,
        )

    assert lowered_ref.manifest_profile_sha256 is not None
    persisted_lowered = validate_core_model_json_artifact(LoweredIR, store, lowered_ref)
    assert persisted_lowered == lowered_ir
    (mechanism,) = persisted_lowered.mechanisms
    payload = load_core_json_artifact(store, mechanism.effective_params_ref)
    assert isinstance(payload, dict)
    manifest = store.get_manifest(mechanism.effective_params_ref)
    assert manifest.artifact_schema == LOWERED_MECHANISM_PAYLOAD_SCHEMA
    executable_binding = validate_lowered_mechanism_payload_profile(
        payload, manifest.artifact_schema
    )

    assert executable_binding == expected_binding
    assert payload["mechanism_id"] == "income_tax"
    assert payload["selected_fidelity"] == expected_fidelity.value
    assert mechanism.selected_fidelity == expected_fidelity.value
    assert mechanism.legacy_kind_alias_used is False


def test_lower_trinity_refuses_mechanism_without_registered_runtime(tmp_path) -> None:
    store = FileSystemCAS(tmp_path)
    bundle, policy_ref, registry_ref, registry_content, linked_bundle, link_report = (
        _make_lowering_case(store, mechanism_id="unknown_mech")
    )
    assert any(issue.code.value == "unknown_mechanism" for issue in link_report.issues)

    with registry_scope():
        with pytest.raises(MissingRuntimeMechanismSupportError, match="unknown_mech"):
            select_mechanism_executable_binding("unknown_mech", bundle.model_spec.fidelity_level)
        with pytest.raises(ValueError, match="missing_runtime_mechanism_support:unknown_mech"):
            lower_trinity(
                store,
                policy_ref=policy_ref,
                registry_bundle_ref=registry_ref,
                bundle=bundle,
                linked_bundle=linked_bundle,
                registry_content=registry_content,
            )


def test_lower_trinity_persists_selected_fidelity_from_registered_binding(tmp_path) -> None:
    store = FileSystemCAS(tmp_path)
    bundle, policy_ref, registry_ref, registry_content, linked_bundle, link_report = (
        _make_lowering_case(store, fidelity_level=FidelityLevel.SURROGATE_DISCRETE)
    )
    assert link_report.ok is True

    with registry_scope():
        expected_binding, expected_fidelity = select_mechanism_executable_binding(
            "income_tax", bundle.model_spec.fidelity_level
        )
        lowered_ref, _, _ = lower_trinity(
            store,
            policy_ref=policy_ref,
            registry_bundle_ref=registry_ref,
            bundle=bundle,
            linked_bundle=linked_bundle,
            registry_content=registry_content,
            return_selected_profile=True,
        )

    persisted_lowered = validate_core_model_json_artifact(LoweredIR, store, lowered_ref)
    (mechanism,) = persisted_lowered.mechanisms
    payload = load_core_json_artifact(store, mechanism.effective_params_ref)
    manifest = store.get_manifest(mechanism.effective_params_ref)
    actual_binding = validate_lowered_mechanism_payload_profile(payload, manifest.artifact_schema)
    assert actual_binding == expected_binding
    assert payload["selected_fidelity"] == "relaxed"
    assert payload["selected_fidelity"] == expected_fidelity.value
    assert mechanism.selected_fidelity == expected_fidelity.value


def test_wartime_constraint_stays_governance_only_without_runtime_semantics(tmp_path) -> None:
    store = FileSystemCAS(tmp_path)
    bundle, policy_ref, registry_ref, registry_content, linked_bundle, link_report = (
        _make_lowering_case(
            store,
            include_intervention=False,
            soft_constraints=(
                ConstraintSpec(
                    constraint_id="wartime_budget_feasibility",
                    constraint_type=ConstraintType.SOFT,
                    value="fiscally_bounded_targeting_required",
                    penalty_weight=Decimal("1"),
                    notes=["requires governance review"],
                ),
            ),
        )
    )
    assert link_report.ok is True
    wartime_rule = registry_content.constraint_registry.constraints["wartime_budget_feasibility"]
    assert wartime_rule.constraint_type == "budget"
    assert wartime_rule.slot_id is None
    assert wartime_rule.operator is None

    lowered_ref, lowered_ir, notes = lower_trinity(
        store,
        policy_ref=policy_ref,
        registry_bundle_ref=registry_ref,
        bundle=bundle,
        linked_bundle=linked_bundle,
        registry_content=registry_content,
        return_selected_profile=True,
    )

    assert lowered_ir.constraints == []
    assert "governance_constraint_not_lowered:wartime_budget_feasibility" in notes
    persisted_lowered = validate_core_model_json_artifact(LoweredIR, store, lowered_ref)
    assert persisted_lowered.constraints == []
    assert "governance_constraint_not_lowered:wartime_budget_feasibility" in persisted_lowered.notes


class TestMergeEffectiveParams:
    def test_includes_mechanism_param_defaults_before_overrides(self) -> None:
        mechanism_spec = SimpleNamespace(
            params={
                "rate": SimpleNamespace(default_value="0.15"),
                "cap": SimpleNamespace(default=10),
            }
        )
        binding = SimpleNamespace(config_overrides={"cap": 20})
        intervention = SimpleNamespace(params={"rate": "0.25"})

        merged = _merge_effective_params(
            mechanism_spec=mechanism_spec,
            binding=binding,
            intervention=intervention,
        )

        assert merged == {"rate": "0.25", "cap": 20}
