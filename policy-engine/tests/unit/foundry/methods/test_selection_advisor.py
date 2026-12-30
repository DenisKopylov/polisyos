from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import sys
import sysconfig
import time
from dataclasses import replace
from pathlib import Path

import numpy as np
import pytest
from pydantic import ValidationError

import polisyos.foundry.methods.components.value_evidence as value_evidence
import polisyos.foundry.methods.selection as method_selection
import polisyos.foundry.methods.selection.advisor as advisor_module
from polisyos.core.contracts.execution_plan import MethodCatalogEntry, MethodCatalogSnapshot
from polisyos.foundry.methods.base import (
    ComplexityClass,
    FidelityLevel,
    MethodSignature,
    SlotSpec,
    SlotType,
    Unit,
)
from polisyos.foundry.methods.catalog import ensure_all_methods_registered
from polisyos.foundry.methods.catalog.snapshot import build_method_catalog_snapshot
from polisyos.foundry.methods.components.consensus import (
    ConsensusTarget,
    EstimandSpec,
    run_cross_method_consensus,
)
from polisyos.foundry.methods.exceptions import FoundryMethodError
from polisyos.foundry.methods.selection import (
    AdvisorValuePolicy,
    DataCharacteristics,
    MethodAdvisorQuery,
    MethodSelectionCriteria,
    MethodSelectionReceipt,
    advise_methods,
    advise_methods_for_analyst,
    build_advisor_execution_context,
    pareto_advise_methods,
    select_value_method_for_problem,
)
from polisyos.foundry.methods.selection.registry import MethodRegistry
from polisyos.foundry.methods.selection_history import MethodExecutionRecord, SelectionHistoryStore
from polisyos.ir.analytics.uncertainty import (
    NativeValueEstimandBinding,
    ValueUncertaintyProjectionKind,
    value_uncertainty_output_contract,
)


def test_reachable_value_denominator_fails_closed_on_catalog_error(monkeypatch) -> None:
    ensure_all_methods_registered()

    def _catalog_failure(*args, **kwargs):
        del args, kwargs
        raise RuntimeError("catalog unavailable")

    monkeypatch.setattr(advisor_module, "build_method_catalog_snapshot", _catalog_failure)

    with pytest.raises(FoundryMethodError) as exc_info:
        advisor_module.reachable_value_method_fqns()

    assert exc_info.value.code == "value_method_catalog_unavailable"


class _WaterQualityNativeInterval:
    """Third-domain native interval contract used to prove owner-driven discovery."""

    contract_id = "test.water_quality.native_interval.v1"
    output_contract_declaration = value_uncertainty_output_contract(
        contract_id,
        projection_kind=ValueUncertaintyProjectionKind.POSTERIOR,
    )

    def to_value_uncertainty(
        self,
        *,
        estimand: object,
        projection_binding: NativeValueEstimandBinding,
    ) -> None:
        del estimand, projection_binding
        return None


class _WaterQualityValueMethod:
    """Pack-shaped U2 witness with no engine family or FQN registration."""

    signature = MethodSignature(
        name="water_quality_interval",
        namespace="environment.water_quality",
        version="1.0.0",
        input_slots=frozenset(),
        output_slots=frozenset(
            {
                SlotSpec.for_output_contract(
                    "result",
                    SlotType.SCALAR,
                    Unit("water_quality_interval", "json"),
                    output_contract=_WaterQualityNativeInterval,
                )
            }
        ),
        parameters=(),
        fidelity=FidelityLevel.HIGH,
        complexity=ComplexityClass.O_N,
    )


def _entry(
    fqn: str,
    *,
    family: str,
    variant: str,
    execution_backend: str = "numpy",
    runnable: bool = True,
    truthfulness_tier: str = "exact",
    implementation_depth_tier: str = "production_method",
    declared_truthfulness_tier: str | None = None,
    data_modalities: list[str] | None = None,
    advisor_cost: dict[str, object] | None = None,
    advisor_accuracy: dict[str, object] | None = None,
) -> MethodCatalogEntry:
    namespace_name, version = fqn.split("@", 1)
    namespace, name = namespace_name.rsplit(".", 1)
    data_modalities = data_modalities or ["cross-section"]
    capability_matrix = {
        "kind": "pure",
        "execution_backend": execution_backend,
        "runtime_stack": [execution_backend],
        "truthfulness_tier": truthfulness_tier,
        "implementation_depth_tier": implementation_depth_tier,
        "declared_truthfulness_tier": declared_truthfulness_tier,
        "effective_truthfulness_tier": truthfulness_tier,
        "backend_available": runnable,
        "runnable": runnable,
    }
    if advisor_cost is not None:
        capability_matrix["advisor_cost"] = advisor_cost
    if advisor_accuracy is not None:
        capability_matrix["advisor_accuracy"] = advisor_accuracy
    return MethodCatalogEntry(
        fqn=fqn,
        namespace=namespace,
        name=name,
        version=version,
        backend=execution_backend,
        execution_backend=execution_backend,
        kind="pure",
        family=family,
        variant=variant,
        fidelity_tier="high",
        data_modalities=data_modalities,
        runtime_stack=[execution_backend],
        runnable=runnable,
        capability_matrix=capability_matrix,
        truthfulness_tier=truthfulness_tier,
        implementation_depth_tier=implementation_depth_tier,
        implementation_depth_notes=f"{implementation_depth_tier} note",
        declared_truthfulness_tier=declared_truthfulness_tier,
        effective_truthfulness_tier=truthfulness_tier,
        truthfulness_status="catalog_only" if declared_truthfulness_tier else "runtime_only",
        truthfulness_notes=f"{truthfulness_tier} note",
        effect_semantics={"method_kind": "pure"},
        shape_semantics={"input_arity": 1},
        dependency_semantics={"hard_requires": []},
        typical_min_obs=500,
    )


def _catalog_with_real_entries(
    registry: MethodRegistry,
    *fqns: str,
) -> MethodCatalogSnapshot:
    """Build a controlled snapshot from registered owner-backed entries."""

    ensure_all_methods_registered(registry)
    catalog = build_method_catalog_snapshot(registry=registry)
    entries_by_fqn = {entry.fqn: entry for entry in catalog.entries}
    assert set(fqns) <= entries_by_fqn.keys()
    return catalog.model_copy(update={"entries": [entries_by_fqn[fqn] for fqn in fqns]})


def _consensus_estimand(*, time_horizon: str | None = None) -> EstimandSpec:
    return EstimandSpec(
        query_id="q-cross-method",
        estimand_id="ate",
        outcome="outcome",
        treatment_or_exposure="treatment",
        covariates_or_conditioning=("x1", "x2"),
        adjustment_set=("x1", "x2"),
        population="analysis_population",
        time_horizon=time_horizon,
        unit="points",
        target_role="causal",
    )


def _consensus_target(
    result_id: str,
    *,
    family: str,
    point: float,
    se: float = 0.1,
    estimand: EstimandSpec | None = None,
) -> ConsensusTarget:
    return ConsensusTarget(
        result_id=result_id,
        method_family=family,
        method_name=result_id,
        estimand=estimand or _consensus_estimand(),
        target_kind="causal_effect",
        point=np.asarray([point], dtype=float),
        covariance=np.asarray([[se * se]], dtype=float),
    )


def test_method_advisor_returns_ranked_payload_and_capability_matrix() -> None:
    snapshot = MethodCatalogSnapshot(
        snapshot_id="snapshot",
        entries=[
            _entry(
                "causal.treatment_effects.tmle@1.0.0",
                family="causal.treatment_effects",
                variant="tmle",
                truthfulness_tier="exact",
                implementation_depth_tier="production_method",
            ),
            _entry(
                "causal.treatment_effects.proxy_score@1.0.0",
                family="causal.treatment_effects",
                variant="proxy_score",
                truthfulness_tier="unverified",
                implementation_depth_tier="heuristic_baseline",
            ),
            _entry(
                "survey.weighting.horvitz_thompson@1.0.0",
                family="survey.weighting",
                variant="horvitz_thompson",
                data_modalities=["survey"],
            ),
        ],
    )

    query = MethodAdvisorQuery(
        criteria=MethodSelectionCriteria(
            preferred_family="causal.treatment_effects",
            preferred_variant="tmle",
            minimum_fidelity_tier="high",
            required_data_modalities=("cross-section",),
        ),
        data=DataCharacteristics(n_obs=2_000),
        limit=2,
    )

    result = advise_methods(snapshot, query)

    assert [entry.fqn for entry in result.recommended] == [
        "causal.treatment_effects.tmle@1.0.0",
        "causal.treatment_effects.proxy_score@1.0.0",
    ]
    assert [row["fqn"] for row in result.payload] == [entry.fqn for entry in result.recommended]
    assert [row["fqn"] for row in result.capability_matrix] == [
        entry.fqn for entry in result.recommended
    ]
    assert result.capability_matrix[0]["truthfulness_tier"] == "exact"
    assert result.payload[0]["truthfulness_tier"] == "exact"
    assert result.payload[0]["implementation_depth_tier"] == "production_method"
    assert result.payload[0]["advisor_score"] > result.payload[1]["advisor_score"]
    assert [row["truthfulness_depth_score"] for row in result.payload] == [3, 0]
    assert [item.fqn for item in result.score_trace] == [
        "causal.treatment_effects.tmle@1.0.0",
        "causal.treatment_effects.proxy_score@1.0.0",
    ]

    assert result.calibrated_regret_certificate is not None
    assert result.calibrated_regret_certificate.loss_profile_id == "balanced"
    assert result.calibrated_regret_certificate.tier_source == "static_catalog"
    assert result.calibrated_regret_certificate.status == "INSUFFICIENT_LOGGING"
    assert result.family_summary == (
        {
            "family": "causal.treatment_effects",
            "count": 2,
            "truthfulness_tiers": ["exact", "unverified"],
            "deepest_truthfulness_tier": "exact",
            "truthfulness_depth_score": 3,
            "implementation_depth_tiers": ["heuristic_baseline", "production_method"],
            "deepest_implementation_depth_tier": "production_method",
            "catalog_depth_score": 3,
            "frontier_method_count": 0,
        },
    )


def test_value_advisor_trace_is_filtered_to_the_value_denominator() -> None:
    result = select_value_method_for_problem(
        candidate={
            "candidate_id": "candidate_value_denominator",
            "diversity_key": ("posterior", "tabular", "effect"),
        },
        problem={
            "design_problem_id": "problem_value_denominator",
            "problem_statement": "Estimate an uncertainty-bounded causal effect.",
            "domain": "generic_policy",
            "runtime_hints": {
                "value_data_characteristics": {
                    "n_obs": 64,
                    "n_units": 16,
                    "n_periods": 4,
                    "is_panel": False,
                    "treatment_is_binary": True,
                    "outcome_is_continuous": True,
                }
            },
        },
    )

    assert result["status"] == "selected"
    denominator = set(result["denominator"])
    assert denominator
    assert set(result["score_trace"]) <= denominator
    assert result["ranked_alternatives"]
    assert all(row["method_fqn"] in denominator for row in result["ranked_alternatives"])
    assert (
        sum(
            row["method_fqn"] == result["selected_method_fqn"]
            for row in result["ranked_alternatives"]
        )
        == 1
    )


def test_registered_singleton_value_denominator_is_accepted_but_fictional_request_is_blocked(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A real one-member registry projection is not a fixed default."""

    registry = MethodRegistry.get_instance()
    singleton = _catalog_with_real_entries(
        registry,
        "econometrics.panel.difference_gmm@1.0.0",
    )
    monkeypatch.setattr(
        advisor_module,
        "build_method_catalog_snapshot",
        lambda **_kwargs: singleton,
    )

    selected = select_value_method_for_problem(
        registry=registry,
        candidate={
            "candidate_id": "registered-singleton",
            "diversity_key": ("panel", "effect"),
        },
        problem={
            "design_problem_id": "registered-singleton",
            "problem_statement": "Estimate a panel effect.",
            "domain": "generic_policy",
            "runtime_hints": {
                "value_data_characteristics": {
                    "n_obs": 64,
                    "n_units": 16,
                    "n_periods": 4,
                    "is_panel": True,
                    "treatment_is_binary": True,
                    "outcome_is_continuous": True,
                },
                "value_required_data_modalities": ("panel",),
            },
        },
    )

    assert selected["status"] == "selected"
    assert selected["selected_method_fqn"] == singleton.entries[0].fqn
    assert selected["denominator"] == (singleton.entries[0].fqn,)
    assert advisor_module._catalog_entry_is_value_method(singleton.entries[0], registry=registry)

    fictional = select_value_method_for_problem(
        registry=registry,
        candidate={"candidate_id": "unregistered-request"},
        problem={
            "design_problem_id": "unregistered-request",
            "problem_statement": "Choose a registered value method.",
            "domain": "generic_policy",
        },
        requested_method_fqn="econometrics.panel.does_not_exist@1.0.0",
    )

    assert fictional["status"] == "blocked"
    assert fictional["blockers"] == ("unsupported_method_unavailable",)


def test_leading_non_value_entries_cannot_hide_an_eligible_value_method_before_top_k(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Eligibility is applied before ranking truncates the candidate set."""

    registry = MethodRegistry.get_instance()
    catalog = _catalog_with_real_entries(
        registry,
        "causal.diagnostics.parallel_trends_check@1.0.0",
        "causal.inference.did.staggered@1.0.0",
        "econometrics.panel.difference_gmm@1.0.0",
    )
    monkeypatch.setattr(
        advisor_module,
        "build_method_catalog_snapshot",
        lambda **_kwargs: catalog,
    )

    result = select_value_method_for_problem(
        registry=registry,
        candidate={
            "candidate_id": "value-after-non-value-clutter",
            "diversity_key": ("panel", "effect"),
        },
        problem={
            "design_problem_id": "value-after-non-value-clutter",
            "problem_statement": "Estimate a panel effect.",
            "domain": "generic_policy",
            "runtime_hints": {
                "value_data_characteristics": {
                    "n_obs": 64,
                    "n_units": 16,
                    "n_periods": 4,
                    "is_panel": True,
                    "treatment_is_binary": True,
                    "outcome_is_continuous": True,
                },
                "value_required_data_modalities": ("panel",),
            },
        },
    )

    assert result["status"] == "selected"
    panel_value_entries = tuple(
        entry
        for entry in catalog.entries
        if "panel" in entry.data_modalities
        and entry.runnable
        and advisor_module._catalog_entry_is_value_method(entry, registry=registry)
    )
    assert len(panel_value_entries) == 2
    for entry in panel_value_entries:
        method = registry.get(entry.fqn)
        assert isinstance(method.signature, MethodSignature)
        assert value_evidence.resolve_method_value_projection_capabilities(
            method_cls=method,
            method_signature=method.signature,
        )

    selected_fqn = result["selected_method_fqn"]
    assert isinstance(selected_fqn, str)
    selected_entry = next(entry for entry in catalog.entries if entry.fqn == selected_fqn)
    assert selected_entry in panel_value_entries
    assert "panel" in selected_entry.data_modalities
    assert selected_entry.runnable
    selected_method = registry.get(selected_fqn)
    assert isinstance(selected_method.signature, MethodSignature)
    assert value_evidence.resolve_method_value_projection_capabilities(
        method_cls=selected_method,
        method_signature=selected_method.signature,
    )
    panel_value_fqns = {entry.fqn for entry in panel_value_entries}
    assert set(result["score_trace"]) == panel_value_fqns
    ranked_fqns = {row["method_fqn"] for row in result["ranked_alternatives"]}
    assert ranked_fqns == panel_value_fqns
    assert all("panel" in row["data_modalities"] for row in result["ranked_alternatives"])


def test_required_panel_modality_is_preserved_and_only_real_runnable_value_owner_is_selected(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Unsupported panel stays a hard requirement; supported output is owner-backed."""

    registry = MethodRegistry.get_instance()
    tabular_only = _catalog_with_real_entries(
        registry,
        "bayesian.gp.gp_regression@1.0.0",
    )
    monkeypatch.setattr(
        advisor_module,
        "build_method_catalog_snapshot",
        lambda **_kwargs: tabular_only,
    )

    unsupported = select_value_method_for_problem(
        registry=registry,
        candidate={
            "candidate_id": "unsupported-panel",
            "diversity_key": ("panel", "effect"),
        },
        problem={
            "design_problem_id": "unsupported-panel",
            "problem_statement": "Estimate a panel effect.",
            "domain": "generic_policy",
            "runtime_hints": {
                "value_required_data_modalities": ("panel",),
            },
        },
    )

    assert unsupported["status"] == "blocked"
    assert unsupported["blockers"] == ("value_method_required_data_modality_unavailable",)
    assert unsupported["required_data_modalities"] == ("panel",)
    assert "panel" in unsupported["reason"]

    panel_catalog = _catalog_with_real_entries(
        registry,
        "econometrics.panel.event_study@1.0.0",
    )
    monkeypatch.setattr(
        advisor_module,
        "build_method_catalog_snapshot",
        lambda **_kwargs: panel_catalog,
    )
    supported = select_value_method_for_problem(
        registry=registry,
        candidate={
            "candidate_id": "supported-panel",
            "diversity_key": ("panel", "effect"),
        },
        problem={
            "design_problem_id": "supported-panel",
            "problem_statement": "Estimate a panel effect.",
            "domain": "generic_policy",
            "runtime_hints": {
                "value_required_data_modalities": ("panel",),
            },
        },
    )

    assert supported["status"] == "selected"
    selected_fqn = supported["selected_method_fqn"]
    assert isinstance(selected_fqn, str)
    selected_entry = next(entry for entry in panel_catalog.entries if entry.fqn == selected_fqn)
    assert "panel" in selected_entry.data_modalities
    selected_method = registry.get(selected_entry.fqn)
    assert selected_method.signature.fqn == selected_entry.fqn
    assert value_evidence.resolve_method_value_projection_capabilities(
        method_cls=selected_method,
        method_signature=selected_method.signature,
    )
    selected_rows = tuple(
        row for row in supported["ranked_alternatives"] if row["method_fqn"] == selected_fqn
    )
    assert selected_rows
    assert all("panel" in row["data_modalities"] for row in selected_rows)
    value_slots = tuple(
        slot
        for slot in selected_entry.output_slots
        if "value_uncertainty_projection" in tuple(slot.get("contract_capabilities", ()))
    )
    assert value_slots
    assert all(slot.get("contract_id") and slot.get("contract_owner") for slot in value_slots)
    auxiliary_slot = next(
        slot for slot in selected_entry.output_slots if slot.get("name") == "uncertainty_envelope"
    )
    assert "value_uncertainty_projection" not in tuple(
        auxiliary_slot.get("contract_capabilities", ())
    )


def test_value_denominator_excludes_diagnostics_without_native_projection() -> None:
    """A diagnostic name/tag cannot substitute for an owner-native value contract."""

    result = select_value_method_for_problem(
        candidate={
            "candidate_id": "education_candidate_unbound",
            "diversity_key": ("tabular", "cross-section", "education"),
        },
        problem={
            "design_problem_id": "education_value_denominator",
            "problem_statement": "Estimate tertiary enrollment effects.",
            "domain": "education",
            "runtime_hints": {
                "value_data_characteristics": {
                    "n_obs": 3,
                    "n_units": 3,
                    "n_periods": 1,
                    "is_panel": False,
                    "treatment_is_binary": None,
                    "outcome_is_continuous": True,
                },
                "value_required_data_modalities": ("tabular",),
            },
        },
    )

    assert result["status"] == "selected"
    assert "econometrics.diagnostics.hausman_test@1.0.0" not in result["denominator"]
    assert all("diagnostic" not in fqn for fqn in result["denominator"])


def test_value_denominator_rejects_catalog_capability_without_method_owner(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A shaped catalog row cannot make a diagnostic method value-capable."""

    registry = MethodRegistry.get_instance()
    ensure_all_methods_registered(registry)
    live_catalog = build_method_catalog_snapshot(registry=registry)
    hausman = next(
        entry
        for entry in live_catalog.entries
        if entry.fqn == "econometrics.diagnostics.hausman_test@1.0.0"
    )
    slot_name = str(hausman.output_slots[0]["name"])
    owner_ref = (
        f"{_WaterQualityNativeInterval.__module__}:{_WaterQualityNativeInterval.__qualname__}"
    )
    forged_capability = value_evidence.NativeValueProjectionCapability(
        output_slot=slot_name,
        contract_id=_WaterQualityNativeInterval.contract_id,
        owner_module=_WaterQualityNativeInterval.__module__,
        owner_qualname=_WaterQualityNativeInterval.__qualname__,
        projection_kind=ValueUncertaintyProjectionKind.POSTERIOR,
    )
    forged = hausman.model_copy(
        update={
            "capability_matrix": {
                **hausman.capability_matrix,
                "value_projection_contracts": [forged_capability.model_dump(mode="json")],
            },
            "output_slots": [
                {
                    **hausman.output_slots[0],
                    "contract_id": _WaterQualityNativeInterval.contract_id,
                    "contract_capabilities": ["value_uncertainty_projection"],
                    "contract_owner": owner_ref,
                }
            ],
        }
    )
    forged_catalog = live_catalog.model_copy(update={"entries": [forged]})
    monkeypatch.setattr(
        advisor_module,
        "build_method_catalog_snapshot",
        lambda *, registry=None: forged_catalog,
    )

    result = select_value_method_for_problem(
        registry=registry,
        candidate={"candidate_id": "catalog-shape-attack"},
        problem={
            "design_problem_id": "catalog-shape-attack",
            "problem_statement": "Estimate an outcome.",
            "domain": "generic",
        },
    )

    assert result["status"] == "blocked"
    assert result["blockers"] == ("value_method_registry_empty",)


def test_value_projection_capability_is_discovered_from_third_contract_owner() -> None:
    """A new native contract flows without a method-family/FQN branch in the advisor."""

    resolver = value_evidence.resolve_method_value_projection_capabilities

    capabilities = resolver(
        method_cls=_WaterQualityValueMethod,
        method_signature=_WaterQualityValueMethod.signature,
    )

    assert len(capabilities) == 1
    assert capabilities[0].output_slot == "result"
    assert capabilities[0].contract_id == _WaterQualityNativeInterval.contract_id
    assert capabilities[0].projector == "to_value_uncertainty"
    assert capabilities[0].owner_qualname.endswith("_WaterQualityNativeInterval")


def test_value_advisor_builds_content_bound_selection_receipt_from_real_trace() -> None:
    result = select_value_method_for_problem(
        candidate={
            "candidate_id": "candidate_selection_receipt",
            "diversity_key": ("posterior", "tabular", "effect"),
        },
        problem={
            "design_problem_id": "problem_selection_receipt",
            "problem_statement": "Estimate an uncertainty-bounded causal effect.",
            "domain": "generic_policy",
            "runtime_hints": {
                "value_data_characteristics": {
                    "n_obs": 64,
                    "n_units": 16,
                    "n_periods": 4,
                    "is_panel": False,
                    "treatment_is_binary": True,
                    "outcome_is_continuous": True,
                }
            },
        },
    )

    receipt = MethodSelectionReceipt.model_validate(result["selection_receipt"])

    assert receipt.selection_authority == "foundry_registry_advisor"
    assert receipt.denominator == tuple(sorted(set(receipt.denominator)))
    assert len(receipt.denominator) > 1
    assert receipt.selected_method_fqn == result["selected_method_fqn"]
    assert tuple(row.method_fqn for row in receipt.ranked_alternatives) == tuple(
        result["score_trace"]
    )
    assert sum(row.selected for row in receipt.ranked_alternatives) == 1


def test_selection_receipt_binds_unresolved_method_preconditions_and_fails_closed() -> None:
    ensure_all_methods_registered()
    registry = MethodRegistry.get_instance()
    requested = "causal.treatment_effects.aipw@1.0.0"
    method = registry.get(requested)
    catalog = build_method_catalog_snapshot(registry=registry)
    candidate = {"candidate_id": "causal-precondition-candidate"}
    problem = {
        "problem_statement": "Estimate a causal effect with observed covariates.",
        "domain": "generic_policy",
    }

    selection = select_value_method_for_problem(
        candidate=candidate,
        problem=problem,
        registry=registry,
        requested_method_fqn=requested,
    )
    receipt = MethodSelectionReceipt.model_validate(selection["selection_receipt"])

    assert selection["status"] == "selected_candidate"
    assert selection["preconditions_ready"] is False
    assert selection["blockers"] == ("method_preconditions_unknown",)
    assert receipt.method_catalog_hash is not None
    assert receipt.selected_method_signature_digest == method.signature.abi_digest()
    assert receipt.selected_method_preconditions == method.signature.preconditions
    assert len(receipt.selected_precondition_outcomes) == len(method.signature.preconditions) == 1
    outcome = receipt.selected_precondition_outcomes[0]
    assert outcome.status == "unknown"
    assert outcome.reason_code == "preflight_evidence_not_resolved"
    assert outcome.method_fqn == requested
    assert outcome.method_signature_digest == method.signature.abi_digest()
    assert receipt.method_preconditions_ready is False
    selected_entry = next(entry for entry in catalog.entries if entry.fqn == requested)
    expected_catalog_hash, _, _, _ = advisor_module._selection_precondition_bindings(
        catalog=catalog,
        registry=registry,
        entry=selected_entry,
    )
    assert receipt.method_catalog_hash == expected_catalog_hash

    forged = receipt.model_dump(mode="json")
    forged["selected_precondition_outcomes"][0]["status"] = "satisfied"
    forged.pop("content_hash")
    forged["content_hash"] = advisor_module._method_selection_receipt_content_hash(forged)
    with pytest.raises(
        ValidationError, match="method_precondition_resolved_outcome_evidence_missing"
    ):
        MethodSelectionReceipt.model_validate(forged)


def test_phase5_unprojected_nested_manifest_does_not_become_empty_hints() -> None:
    """Raw owner vocabulary requires its owner projection before selection."""
    result = select_value_method_for_problem(
        candidate={"candidate_id": "phase5_manifest"},
        problem={},
        observation_to_contract_manifest={
            "routes": [
                {
                    "family": "novel",
                    "target_contract": {
                        "contract_id": "phase5.nonexistent.contract",
                    },
                }
            ],
        },
    )
    assert result["status"] == "blocked"
    assert result["blockers"] == ("value_method_manifest_projection_required",)


def test_phase5_only_explicit_flat_advisory_shape_can_supply_manifest_hints() -> None:
    from polisyos.foundry.methods.selection.advisor import method_selection_context_hash

    for malformed in (
        {"artifact_name": "source", "artifacts": {}},
        {},
        [],
        "",
        0,
        {"contracts": []},
        {"contracts": [{"unknown_target": "panel"}]},
    ):
        assert (
            select_value_method_for_problem(
                candidate={},
                problem={},
                observation_to_contract_manifest=malformed,
            )["status"]
            == "blocked"
        ), malformed
        with pytest.raises(ValueError):
            method_selection_context_hash(
                candidate={},
                problem={},
                observation_to_contract_manifest=malformed,
            )
    assert (
        select_value_method_for_problem(
            candidate={},
            problem={},
            observation_to_contract_manifest={"contracts": [{"data_modality": "panel"}]},
        )["status"]
        == "selected"
    )


def test_method_selection_context_hash_uses_exact_canonical_selector_payload() -> None:
    profile_hash = "sha256:" + "a" * 64
    candidate = {
        "candidate_id": "candidate_selection_context",
        "diversity_key": ("posterior", "tabular", "effect"),
    }
    problem = {
        "design_problem_id": "problem_selection_context",
        "problem_statement": "Estimate a bounded effect.",
        "domain": "generic_policy",
        "runtime_hints": {
            "value_data_characteristics": {
                "n_obs": 64,
                "n_units": 16,
                "n_periods": 4,
                "is_panel": True,
                "treatment_is_binary": True,
                "outcome_is_continuous": True,
            },
            "value_data_profile_content_hash": profile_hash,
            "value_required_data_modalities": ("tabular", "panel"),
        },
    }
    manifest = (
        {"contract_target": "tabular"},
        {"data_modality": "panel"},
        {"contract_target": "tabular"},
    )
    ensure_all_methods_registered()
    registry = MethodRegistry.get_instance()
    catalog = build_method_catalog_snapshot(registry=registry)
    value_catalog_projection_hash = advisor_module._value_catalog_projection_hash(
        tuple(
            entry
            for entry in catalog.entries
            if advisor_module._owner_declares_value_method(entry, registry=registry)
        )
    )
    expected_payload = {
        "schema_version": "policyos.foundry.method_selection_context.v5",
        "route_constraint": None,
        "value_catalog_projection_hash": value_catalog_projection_hash,
        "candidate_signal": "candidate_selection_context posterior tabular effect",
        "problem_signal": ("problem_selection_context Estimate a bounded effect. generic_policy"),
        "value_data_profile_content_hash": profile_hash,
        "effective_query": {
            "criteria": {
                "preferred_kind": None,
                "preferred_family": None,
                "preferred_variant": None,
                "family_prefixes": ("bayesian",),
                "preferred_execution_backends": (),
                "required_data_modalities": ("tabular", "panel"),
                "preferred_data_modalities": (),
                "preferred_determinism_tier": None,
                "minimum_fidelity_tier": None,
                "runnable_only": True,
                "exclude_fqns": (),
            },
            "data": {
                "n_obs": 64,
                "n_units": 16,
                "n_periods": 4,
                "has_instrument": False,
                "has_running_variable": False,
                "is_panel": True,
                "treatment_is_binary": True,
                "outcome_is_continuous": True,
            },
            "runtime_budget_ms": 25.0,
            "limit": 8,
            "runnable_only": True,
            "loss_profile_id": "balanced",
            "coverage_floor": None,
            "confidence_level": 0.95,
            "cost_policy": "ignore",
            "cost_budget": None,
            "risk_delta": 0.05,
            "return_certificate": False,
            "dominance_mode": "point",
            "allow_heuristic_cost_estimate": True,
            "require_declared_accuracy_estimate": False,
            "require_cross_method_consensus": False,
            "minimum_consensus_methods": 2,
            "cost_calibration_scope": None,
        },
        "requested_method_fqn": None,
        "manifest_targets": ("panel", "tabular"),
        "runtime_budget_ms": 25.0,
    }
    expected_hash = (
        "sha256:"
        + hashlib.sha256(
            json.dumps(
                expected_payload,
                sort_keys=True,
                separators=(",", ":"),
                ensure_ascii=True,
            ).encode("utf-8")
        ).hexdigest()
    )

    actual_hash = method_selection.method_selection_context_hash(
        candidate=candidate,
        problem=problem,
        observation_to_contract_manifest=manifest,
        runtime_budget_ms=25.0,
    )

    assert actual_hash == expected_hash
    assert actual_hash == method_selection.method_selection_context_hash(
        candidate=candidate,
        problem=problem,
        observation_to_contract_manifest=manifest,
        runtime_budget_ms=25.0,
    )


def test_advisor_receipt_rejects_replay_across_owner_profile_contexts() -> None:
    candidate = {
        "candidate_id": "candidate_advisor_context_replay",
        "diversity_key": ("posterior", "tabular", "effect"),
    }

    def _problem(profile_digest: str) -> dict[str, object]:
        return {
            "design_problem_id": "problem_advisor_context_replay",
            "problem_statement": "Estimate a bounded effect.",
            "domain": "generic_policy",
            "runtime_hints": {
                "value_data_characteristics": {
                    "n_obs": 64,
                    "n_units": 16,
                    "n_periods": 4,
                    "is_panel": True,
                    "treatment_is_binary": True,
                    "outcome_is_continuous": True,
                },
                "value_data_profile_content_hash": profile_digest,
                "value_required_data_modalities": ("tabular",),
            },
        }

    first_problem = _problem("sha256:" + "d" * 64)
    second_problem = _problem("sha256:" + "e" * 64)
    first_selection = select_value_method_for_problem(candidate=candidate, problem=first_problem)
    second_selection = select_value_method_for_problem(candidate=candidate, problem=second_problem)
    first_receipt = MethodSelectionReceipt.model_validate(first_selection["selection_receipt"])
    second_receipt = MethodSelectionReceipt.model_validate(second_selection["selection_receipt"])

    assert first_selection["selected_method_fqn"] == second_selection["selected_method_fqn"]
    assert first_selection["denominator"] == second_selection["denominator"]
    assert first_selection["score_trace"] == second_selection["score_trace"]
    assert first_receipt.selection_context_hash != second_receipt.selection_context_hash
    assert first_receipt.content_hash != second_receipt.content_hash
    assert (
        first_receipt.verify_selection_context(
            method_selection.method_selection_context_hash(
                candidate=candidate,
                problem=first_problem,
            )
        )
        is first_receipt
    )
    with pytest.raises(ValueError, match="value_method_selection_context_hash_mismatch"):
        first_receipt.verify_selection_context(second_receipt.selection_context_hash)


@pytest.mark.parametrize("requested", [False, True])
def test_value_selection_receipt_rejects_replay_across_catalog_snapshots(
    monkeypatch: pytest.MonkeyPatch,
    requested: bool,
) -> None:
    base_catalog = build_method_catalog_snapshot()
    active_catalog = {"snapshot": base_catalog}
    monkeypatch.setattr(
        "polisyos.foundry.methods.selection.advisor.build_method_catalog_snapshot",
        lambda **_kwargs: active_catalog["snapshot"],
    )
    candidate = {"candidate_id": "candidate_catalog_context"}
    problem = {
        "design_problem_id": "problem_catalog_context",
        "problem_statement": "Choose a registered value method.",
        "domain": "generic_policy",
        "runtime_hints": {
            "value_data_profile_content_hash": "sha256:" + "c" * 64,
        },
    }
    preliminary = select_value_method_for_problem(candidate=candidate, problem=problem)
    requested_fqn = str(preliminary["selected_method_fqn"]) if requested else None
    first = select_value_method_for_problem(
        candidate=candidate,
        problem=problem,
        requested_method_fqn=requested_fqn,
    )
    first_receipt = MethodSelectionReceipt.model_validate(first["selection_receipt"])
    removed_fqn = next(
        fqn
        for fqn in reversed(first_receipt.denominator)
        if fqn != first_receipt.selected_method_fqn
    )
    active_catalog["snapshot"] = base_catalog.model_copy(
        update={
            "snapshot_id": f"{base_catalog.snapshot_id}-changed",
            "entries": [entry for entry in base_catalog.entries if entry.fqn != removed_fqn],
        }
    )
    second = select_value_method_for_problem(
        candidate=candidate,
        problem=problem,
        requested_method_fqn=requested_fqn,
    )
    second_receipt = MethodSelectionReceipt.model_validate(second["selection_receipt"])

    assert first_receipt.selected_method_fqn == second_receipt.selected_method_fqn
    assert first_receipt.selection_context_hash != second_receipt.selection_context_hash
    with pytest.raises(ValueError, match="value_method_selection_context_hash_mismatch"):
        first_receipt.verify_selection_context(
            method_selection.method_selection_context_hash(
                candidate=candidate,
                problem=problem,
                requested_method_fqn=requested_fqn,
            )
        )


def test_value_selection_context_ignores_unrelated_catalog_drift(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Bind selection replay to the value denominator, not import-order noise."""

    base_catalog = build_method_catalog_snapshot()
    candidate = {"candidate_id": "candidate_value_catalog_projection"}
    problem = {
        "design_problem_id": "problem_value_catalog_projection",
        "problem_statement": "Choose a registered value method.",
        "domain": "generic_policy",
        "runtime_hints": {
            "value_data_profile_content_hash": "sha256:" + "9" * 64,
        },
    }
    active_catalog = {"snapshot": base_catalog}
    monkeypatch.setattr(
        "polisyos.foundry.methods.selection.advisor.build_method_catalog_snapshot",
        lambda **_kwargs: active_catalog["snapshot"],
    )

    first = select_value_method_for_problem(candidate=candidate, problem=problem)
    first_receipt = MethodSelectionReceipt.model_validate(first["selection_receipt"])
    unrelated = next(
        entry for entry in base_catalog.entries if entry.fqn not in first_receipt.denominator
    )
    changed_unrelated = unrelated.model_copy(
        update={"description": f"{unrelated.description} unrelated_import_order_probe"}
    )
    active_catalog["snapshot"] = base_catalog.model_copy(
        update={
            "snapshot_id": f"{base_catalog.snapshot_id}-unrelated-drift",
            "entries": [
                changed_unrelated if entry.fqn == unrelated.fqn else entry
                for entry in base_catalog.entries
            ],
        }
    )

    second = select_value_method_for_problem(candidate=candidate, problem=problem)
    second_receipt = MethodSelectionReceipt.model_validate(second["selection_receipt"])

    assert first_receipt.denominator == second_receipt.denominator
    assert first_receipt.ranked_alternatives == second_receipt.ranked_alternatives
    assert first_receipt.selection_context_hash == second_receipt.selection_context_hash


def test_requested_value_method_builds_receipt_from_verified_registry_entry() -> None:
    advisor_selection = select_value_method_for_problem(
        candidate={
            "candidate_id": "candidate_registry_request_source",
            "diversity_key": ("posterior", "tabular", "effect"),
        },
        problem={
            "design_problem_id": "problem_registry_request_source",
            "problem_statement": "Estimate an uncertainty-bounded causal effect.",
            "domain": "generic_policy",
        },
    )
    requested_fqn = advisor_selection["selected_method_fqn"]

    requested_selection = select_value_method_for_problem(
        candidate={"candidate_id": "candidate_registry_request"},
        problem={
            "design_problem_id": "problem_registry_request",
            "problem_statement": "Use the explicitly requested registered method.",
            "domain": "generic_policy",
        },
        requested_method_fqn=requested_fqn,
    )
    receipt = MethodSelectionReceipt.model_validate(requested_selection["selection_receipt"])

    assert receipt.selection_authority == "requested_registry_method"
    assert receipt.selected_method_fqn == requested_fqn
    assert receipt.denominator == tuple(sorted(set(receipt.denominator)))
    assert len(receipt.ranked_alternatives) == 1
    assert receipt.ranked_alternatives[0].method_fqn == requested_fqn
    assert receipt.ranked_alternatives[0].selected is True
    assert receipt.ranked_alternatives[0].advisor_score is None
    assert receipt.ranked_alternatives[0].loss_reasons == ("explicit_registry_request",)


def test_requested_registry_receipt_is_bound_to_its_owner_profile_context() -> None:
    candidate = {"candidate_id": "candidate_requested_context_replay"}
    first_problem = {
        "design_problem_id": "problem_requested_context_replay",
        "problem_statement": "Use the requested registered method.",
        "domain": "generic_policy",
        "runtime_hints": {
            "value_data_profile_content_hash": "sha256:" + "f" * 64,
        },
    }
    advisor_selection = select_value_method_for_problem(candidate=candidate, problem=first_problem)
    advisor_receipt = MethodSelectionReceipt.model_validate(advisor_selection["selection_receipt"])
    requested_fqn = str(advisor_selection["selected_method_fqn"])
    second_problem = {
        **first_problem,
        "runtime_hints": {
            "value_data_profile_content_hash": "sha256:" + "0" * 64,
        },
    }

    first_selection = select_value_method_for_problem(
        candidate=candidate,
        problem=first_problem,
        requested_method_fqn=requested_fqn,
    )
    second_selection = select_value_method_for_problem(
        candidate=candidate,
        problem=second_problem,
        requested_method_fqn=requested_fqn,
    )
    first_receipt = MethodSelectionReceipt.model_validate(first_selection["selection_receipt"])
    second_receipt = MethodSelectionReceipt.model_validate(second_selection["selection_receipt"])

    assert first_receipt.selection_authority == "requested_registry_method"
    assert first_receipt.selected_method_fqn == second_receipt.selected_method_fqn
    assert first_receipt.denominator == second_receipt.denominator
    assert first_receipt.selection_context_hash != advisor_receipt.selection_context_hash
    assert first_receipt.selection_context_hash != second_receipt.selection_context_hash
    assert first_receipt.content_hash != second_receipt.content_hash
    assert (
        first_receipt.verify_selection_context(
            method_selection.method_selection_context_hash(
                candidate=candidate,
                problem=first_problem,
                requested_method_fqn=requested_fqn,
            )
        )
        is first_receipt
    )
    with pytest.raises(ValueError, match="value_method_selection_context_hash_mismatch"):
        first_receipt.verify_selection_context(second_receipt.selection_context_hash)


@pytest.mark.parametrize(
    ("mutation", "reason"),
    [
        (
            lambda payload: payload.update(selection_authority="caller_asserted_advisor"),
            "selection_authority",
        ),
        (
            lambda payload: payload.update(denominator=tuple(reversed(payload["denominator"]))),
            "value_method_selection_denominator_not_canonical",
        ),
        (
            lambda payload: payload["ranked_alternatives"][0].update(
                method_fqn="out.of.denominator@1.0.0"
            ),
            "value_method_selection_trace_outside_denominator",
        ),
        (
            lambda payload: payload.update(
                ranked_alternatives=[
                    {**row, "selected": False} for row in payload["ranked_alternatives"]
                ]
            ),
            "value_method_selection_receipt_incoherent",
        ),
        (
            lambda payload: payload.update(denominator=(payload["selected_method_fqn"],)),
            "value_method_selection_fixed_default",
        ),
        (
            lambda payload: payload.update(content_hash="sha256:" + "0" * 64),
            "value_method_selection_receipt_content_hash_mismatch",
        ),
        (
            lambda payload: payload.update(selection_context_hash="sha256:" + "0" * 64),
            "value_method_selection_receipt_content_hash_mismatch",
        ),
        (
            lambda payload: payload.update(unexpected_authority_hint="trusted"),
            "extra_forbidden",
        ),
    ],
)
def test_value_method_selection_receipt_rejects_self_attested_or_incoherent_payloads(
    mutation: object,
    reason: str,
) -> None:
    selection = select_value_method_for_problem(
        candidate={
            "candidate_id": "candidate_selection_receipt_negative",
            "diversity_key": ("posterior", "tabular", "effect"),
        },
        problem={
            "design_problem_id": "problem_selection_receipt_negative",
            "problem_statement": "Estimate an uncertainty-bounded causal effect.",
            "domain": "generic_policy",
            "runtime_hints": {
                "value_data_characteristics": {
                    "n_obs": 64,
                    "n_units": 16,
                    "n_periods": 4,
                    "is_panel": False,
                    "treatment_is_binary": True,
                    "outcome_is_continuous": True,
                }
            },
        },
    )
    payload = selection["selection_receipt"]
    mutation(payload)  # type: ignore[operator]

    with pytest.raises(ValidationError, match=reason):
        MethodSelectionReceipt.model_validate(payload)


def test_method_advisor_strict_phase5_blocks_missing_consensus() -> None:
    snapshot = MethodCatalogSnapshot(
        snapshot_id="snapshot",
        entries=[
            _entry(
                "causal.treatment_effects.tmle@1.0.0",
                family="causal.treatment_effects",
                variant="tmle",
            )
        ],
    )
    query = MethodAdvisorQuery(
        criteria=MethodSelectionCriteria(preferred_family="causal.treatment_effects"),
        require_cross_method_consensus=True,
    )

    result = advise_methods(snapshot, query)

    assert result.recommended == ()
    assert result.cross_method_consensus is not None
    assert result.cross_method_consensus.status == "not_enough_methods"
    assert result.cross_method_consensus.recommendation_allowed is False


def test_method_advisor_prefers_production_depth_over_heuristic_baseline() -> None:
    snapshot = MethodCatalogSnapshot(
        snapshot_id="snapshot",
        entries=[
            _entry(
                "policy.evaluation.rigorous@1.0.0",
                family="policy.evaluation",
                variant="rigorous",
                truthfulness_tier="exact",
                implementation_depth_tier="production_method",
            ),
            _entry(
                "policy.evaluation.quick_proxy@1.0.0",
                family="policy.evaluation",
                variant="quick_proxy",
                truthfulness_tier="approximate_calibrated",
                implementation_depth_tier="heuristic_baseline",
            ),
        ],
    )

    result = advise_methods(
        snapshot,
        MethodAdvisorQuery(
            criteria=MethodSelectionCriteria(
                preferred_family="policy.evaluation",
                minimum_fidelity_tier="high",
                required_data_modalities=("cross-section",),
            ),
            data=DataCharacteristics(n_obs=2_000),
            limit=2,
        ),
    )

    assert [entry.fqn for entry in result.recommended] == [
        "policy.evaluation.rigorous@1.0.0",
        "policy.evaluation.quick_proxy@1.0.0",
    ]
    assert result.family_summary == (
        {
            "family": "policy.evaluation",
            "count": 2,
            "truthfulness_tiers": ["approximate_calibrated", "exact"],
            "deepest_truthfulness_tier": "exact",
            "truthfulness_depth_score": 3,
            "implementation_depth_tiers": ["heuristic_baseline", "production_method"],
            "deepest_implementation_depth_tier": "production_method",
            "catalog_depth_score": 3,
            "frontier_method_count": 0,
        },
    )


def test_method_advisor_certificate_marks_ambiguous_rank_when_gap_crosses_zero() -> None:
    snapshot = MethodCatalogSnapshot(
        snapshot_id="snapshot",
        entries=[
            _entry(
                "policy.choice.primary@1.0.0",
                family="policy.choice",
                variant="primary",
                truthfulness_tier="exact",
            ),
            _entry(
                "policy.choice.runner_up@1.0.0",
                family="policy.choice",
                variant="runner_up",
                truthfulness_tier="exact",
            ),
        ],
    )
    history = SelectionHistoryStore()
    now = time.time()
    for idx in range(4):
        history.record(
            MethodExecutionRecord(
                method_fqn="policy.choice.primary@1.0.0",
                timestamp=now + idx,
                latency_ms=40.0,
                success=True,
                candidate_fqns=(
                    "policy.choice.primary@1.0.0",
                    "policy.choice.runner_up@1.0.0",
                ),
                selected_rank=1,
                selection_propensity=0.5,
                realized_loss_components={"coverage_shortfall": 0.40, "failure_penalty": 0.0},
                shadow_loss_estimates={"policy.choice.runner_up@1.0.0": 0.15},
            )
        )
        history.record(
            MethodExecutionRecord(
                method_fqn="policy.choice.runner_up@1.0.0",
                timestamp=now + 100 + idx,
                latency_ms=45.0,
                success=True,
                candidate_fqns=(
                    "policy.choice.primary@1.0.0",
                    "policy.choice.runner_up@1.0.0",
                ),
                selected_rank=2,
                selection_propensity=0.5,
                realized_loss_components={"coverage_shortfall": 0.41, "failure_penalty": 0.0},
                shadow_loss_estimates={"policy.choice.primary@1.0.0": 0.14},
            )
        )

    result = advise_methods(
        snapshot,
        MethodAdvisorQuery(
            criteria=MethodSelectionCriteria(preferred_family="policy.choice"),
            limit=2,
        ),
        history=history,
    )

    cert = result.calibrated_regret_certificate
    assert cert is not None
    assert cert.status == "AMBIGUOUS_RANK"
    assert cert.ope_estimator == "shadow_replay"
    assert cert.top1_vs_top2_gap_cs is not None
    assert cert.top1_vs_top2_gap_cs.lower <= 0.0 <= cert.top1_vs_top2_gap_cs.upper


def test_method_advisor_applies_runtime_truthfulness_downgrade_from_history() -> None:
    snapshot = MethodCatalogSnapshot(
        snapshot_id="snapshot",
        entries=[
            _entry(
                "policy.runtime.posterior@1.0.0",
                family="policy.runtime",
                variant="posterior",
                truthfulness_tier="asymptotic",
                declared_truthfulness_tier="asymptotic",
            ),
            _entry(
                "policy.runtime.calibrated@1.0.0",
                family="policy.runtime",
                variant="calibrated",
                truthfulness_tier="approximate_calibrated",
                declared_truthfulness_tier="approximate_calibrated",
            ),
        ],
    )
    history = SelectionHistoryStore()
    now = time.time()
    history.record(
        MethodExecutionRecord(
            method_fqn="policy.runtime.posterior@1.0.0",
            timestamp=now,
            latency_ms=50.0,
            success=True,
            runtime_truthfulness_tier="unverified",
            effective_truthfulness_tier="unverified",
            truthfulness_status="runtime_downgraded",
            truthfulness_scope="posterior",
            truthfulness_evidence_ref="cas://truthfulness/posterior",
        )
    )

    result = advise_methods(
        snapshot,
        MethodAdvisorQuery(
            criteria=MethodSelectionCriteria(preferred_family="policy.runtime"),
            limit=2,
        ),
        history=history,
    )

    assert [entry.fqn for entry in result.recommended] == [
        "policy.runtime.calibrated@1.0.0",
        "policy.runtime.posterior@1.0.0",
    ]
    assert result.payload[1]["truthfulness_tier"] == "unverified"
    assert result.payload[1]["runtime_truthfulness_tier"] == "unverified"
    assert result.payload[1]["truthfulness_status"] == "runtime_downgraded"
    assert result.capability_matrix[1]["truthfulness_tier"] == "unverified"
    assert result.calibrated_regret_certificate is not None
    assert result.calibrated_regret_certificate.tier_source == "runtime_reported"


def test_unresolved_runtime_reference_cannot_raise_catalog_truthfulness_depth() -> None:
    snapshot = MethodCatalogSnapshot(
        snapshot_id="snapshot",
        entries=[
            _entry(
                "policy.runtime.unverified@1.0.0",
                family="policy.runtime",
                variant="unverified",
                truthfulness_tier="unverified",
                declared_truthfulness_tier=None,
            )
        ],
    )
    history = SelectionHistoryStore()
    history.record(
        MethodExecutionRecord(
            method_fqn="policy.runtime.unverified@1.0.0",
            timestamp=time.time(),
            latency_ms=25.0,
            success=True,
            runtime_truthfulness_tier="exact",
            truthfulness_scope="posterior",
            truthfulness_status="runtime_only",
            truthfulness_evidence_ref="cas://unopened/claimed-exactness",
        )
    )

    result = advise_methods(
        snapshot,
        MethodAdvisorQuery(
            criteria=MethodSelectionCriteria(preferred_family="policy.runtime"),
            limit=1,
        ),
        history=history,
    )

    assert [entry.fqn for entry in result.recommended] == ["policy.runtime.unverified@1.0.0"]
    assert result.payload[0]["runtime_truthfulness_tier"] == "exact"
    assert result.payload[0]["truthfulness_evidence_ref"] == "cas://unopened/claimed-exactness"
    assert result.payload[0]["truthfulness_status"] == "runtime_only"
    assert result.payload[0]["truthfulness_tier"] == "unverified"
    assert result.payload[0]["truthfulness_depth_score"] == 0
    assert "does not reopen" in result.payload[0]["truthfulness_notes"]


def test_runtime_report_without_evidence_ref_is_distinguished_from_unopened_ref() -> None:
    method_fqn = "policy.runtime.unverified@1.0.0"
    snapshot = MethodCatalogSnapshot(
        snapshot_id="snapshot",
        entries=[
            _entry(
                method_fqn,
                family="policy.runtime",
                variant="unverified",
                truthfulness_tier="unverified",
                declared_truthfulness_tier=None,
            )
        ],
    )
    history = SelectionHistoryStore()
    history.record(
        MethodExecutionRecord(
            method_fqn=method_fqn,
            timestamp=time.time(),
            latency_ms=25.0,
            success=True,
            runtime_truthfulness_tier="exact",
            truthfulness_scope="posterior",
            truthfulness_status="runtime_only",
        )
    )

    result = advise_methods(
        snapshot,
        MethodAdvisorQuery(
            criteria=MethodSelectionCriteria(preferred_family="policy.runtime"),
            limit=1,
        ),
        history=history,
    )

    assert result.payload[0]["runtime_truthfulness_tier"] == "exact"
    assert result.payload[0]["truthfulness_evidence_ref"] is None
    assert result.payload[0]["truthfulness_tier"] == "unverified"
    assert "without an evidence reference" in result.payload[0]["truthfulness_notes"]


def test_runtime_history_from_another_method_version_is_not_applied() -> None:
    method_fqn = "policy.runtime.unverified@1.0.0"
    snapshot = MethodCatalogSnapshot(
        snapshot_id="snapshot",
        entries=[
            _entry(
                method_fqn,
                family="policy.runtime",
                variant="unverified",
                truthfulness_tier="unverified",
                declared_truthfulness_tier=None,
            )
        ],
    )
    history = SelectionHistoryStore()
    history.record(
        MethodExecutionRecord(
            method_fqn="policy.runtime.unverified@1.0.1",
            timestamp=time.time(),
            latency_ms=25.0,
            success=True,
            runtime_truthfulness_tier="exact",
            truthfulness_scope="posterior",
            truthfulness_status="runtime_only",
            truthfulness_evidence_ref="cas://unopened/claimed-exactness",
        )
    )

    result = advise_methods(
        snapshot,
        MethodAdvisorQuery(
            criteria=MethodSelectionCriteria(preferred_family="policy.runtime"),
            limit=1,
        ),
        history=history,
    )

    assert result.payload[0]["fqn"] == method_fqn
    assert result.payload[0]["runtime_truthfulness_tier"] is None
    assert result.payload[0]["truthfulness_evidence_ref"] is None
    assert result.payload[0]["truthfulness_tier"] == "unverified"
    assert result.payload[0]["truthfulness_depth_score"] == 0


def test_method_advisor_keeps_declared_hmc_and_nuts_tiers_as_candidate_signals() -> None:
    ensure_all_methods_registered()
    full_snapshot = build_method_catalog_snapshot(run_id="R_phase0_truthfulness")
    snapshot = MethodCatalogSnapshot(
        snapshot_id="phase0-truthfulness",
        entries=tuple(
            entry
            for entry in full_snapshot.entries
            if entry.fqn
            in {
                "bayesian.sampling.hmc@1.0.0",
                "bayesian.sampling.nuts@1.0.0",
            }
        ),
    )

    result = advise_methods(
        snapshot,
        MethodAdvisorQuery(
            criteria=MethodSelectionCriteria(runnable_only=False),
            data=DataCharacteristics(n_obs=1_000),
            limit=2,
            runnable_only=False,
        ),
    )

    assert {entry.fqn for entry in result.recommended} == {
        "bayesian.sampling.hmc@1.0.0",
        "bayesian.sampling.nuts@1.0.0",
    }
    for row in result.payload:
        assert row["truthfulness_tier"] == "asymptotic"
        assert row["declared_truthfulness_tier"] == "asymptotic"
        assert row["truthfulness_status"] == "catalog_only"
        assert row["truthfulness_depth_score"] > 0


def test_method_advisor_builds_execution_context_with_full_candidate_slate() -> None:
    snapshot = MethodCatalogSnapshot(
        snapshot_id="snapshot",
        entries=[
            _entry(
                "policy.telemetry.primary@1.0.0",
                family="policy.telemetry",
                variant="primary",
                truthfulness_tier="exact",
            ),
            _entry(
                "policy.telemetry.alt@1.0.0",
                family="policy.telemetry",
                variant="alt",
                truthfulness_tier="approximate_calibrated",
            ),
            _entry(
                "policy.telemetry.fallback@1.0.0",
                family="policy.telemetry",
                variant="fallback",
                truthfulness_tier="unverified",
            ),
        ],
    )

    result = advise_methods(
        snapshot,
        MethodAdvisorQuery(
            criteria=MethodSelectionCriteria(preferred_family="policy.telemetry"),
            limit=2,
        ),
    )

    context = build_advisor_execution_context(
        result,
        selection_propensity=0.25,
        shadow_loss_estimates={"policy.telemetry.alt@1.0.0": 0.2},
    )

    assert context is not None
    assert context.loss_profile_id == "balanced"
    assert context.candidate_fqns == (
        "policy.telemetry.primary@1.0.0",
        "policy.telemetry.alt@1.0.0",
        "policy.telemetry.fallback@1.0.0",
    )
    assert context.selected_rank == 1
    assert context.selection_propensity == pytest.approx(0.25)
    assert set(context.advisor_score_vector) == set(context.candidate_fqns)
    assert context.shadow_loss_estimates["policy.telemetry.alt@1.0.0"] == pytest.approx(0.2)


def test_method_advisor_certificate_validates_separated_top1_rank() -> None:
    snapshot = MethodCatalogSnapshot(
        snapshot_id="snapshot",
        entries=[
            _entry(
                "policy.rank.safe@1.0.0",
                family="policy.rank",
                variant="safe",
                truthfulness_tier="exact",
            ),
            _entry(
                "policy.rank.risky@1.0.0",
                family="policy.rank",
                variant="risky",
                truthfulness_tier="exact",
            ),
        ],
    )
    history = SelectionHistoryStore()
    now = time.time()
    for idx in range(32):
        history.record(
            MethodExecutionRecord(
                method_fqn="policy.rank.safe@1.0.0",
                timestamp=now + idx,
                latency_ms=30.0,
                success=True,
                candidate_fqns=(
                    "policy.rank.safe@1.0.0",
                    "policy.rank.risky@1.0.0",
                ),
                selected_rank=1,
                selection_propensity=0.5,
                realized_loss_components={"coverage_shortfall": 0.05, "failure_penalty": 0.0},
                shadow_loss_estimates={"policy.rank.risky@1.0.0": 0.65},
            )
        )
        history.record(
            MethodExecutionRecord(
                method_fqn="policy.rank.risky@1.0.0",
                timestamp=now + 100 + idx,
                latency_ms=90.0,
                success=False,
                candidate_fqns=(
                    "policy.rank.safe@1.0.0",
                    "policy.rank.risky@1.0.0",
                ),
                selected_rank=2,
                selection_propensity=0.5,
                realized_loss_components={"coverage_shortfall": 0.80, "failure_penalty": 1.0},
                shadow_loss_estimates={"policy.rank.safe@1.0.0": 0.05},
            )
        )

    result = advise_methods(
        snapshot,
        MethodAdvisorQuery(
            criteria=MethodSelectionCriteria(preferred_family="policy.rank"),
            limit=2,
            loss_profile_id="coverage_strict",
        ),
        history=history,
    )

    cert = result.calibrated_regret_certificate
    assert cert is not None
    assert cert.loss_profile_id == "coverage_strict"
    assert cert.status == "VALID"
    assert cert.observed_regret_cs is not None
    assert cert.certified_regret_upper is not None
    assert cert.observed_regret_cs.upper <= cert.certified_regret_upper
    assert cert.top1_vs_top2_gap_cs is not None
    assert cert.top1_vs_top2_gap_cs.lower > 0.0


def test_method_advisor_cost_filter_excludes_over_budget_high_value_method() -> None:
    snapshot = MethodCatalogSnapshot(
        snapshot_id="cost-filter",
        entries=[
            _entry(
                "policy.cost.expensive@1.0.0",
                family="policy.cost",
                variant="expensive",
                advisor_cost={
                    "estimated_total_ms": 160.0,
                    "upper_ms": 160.0,
                    "bound_type": "EXACT_BOUND",
                },
            ),
            _entry(
                "policy.cost.feasible@1.0.0",
                family="policy.cost",
                variant="feasible",
                advisor_cost={
                    "estimated_total_ms": 40.0,
                    "upper_ms": 40.0,
                    "bound_type": "EXACT_BOUND",
                },
            ),
        ],
    )

    result = advise_methods(
        snapshot,
        MethodAdvisorQuery(
            criteria=MethodSelectionCriteria(
                preferred_family="policy.cost",
                preferred_variant="expensive",
            ),
            cost_policy="filter",
            cost_budget={"max_total_ms": 100.0},
            limit=2,
        ),
    )

    assert [entry.fqn for entry in result.recommended] == ["policy.cost.feasible@1.0.0"]
    assert result.advisor_optimization is not None
    assert result.advisor_optimization.status == "FILTERED"
    assert result.advisor_optimization.certificate is not None
    assert result.advisor_optimization.certificate.infeasible_method_ids == (
        "policy.cost.expensive@1.0.0",
    )
    assert result.payload[0]["cost_estimate"]["feasible"] is True


def test_pareto_advisor_returns_nondominated_budget_feasible_frontier() -> None:
    snapshot = MethodCatalogSnapshot(
        snapshot_id="pareto",
        entries=[
            _entry(
                "policy.pareto.accurate@1.0.0",
                family="policy.pareto",
                variant="accurate",
                advisor_cost={
                    "estimated_total_ms": 50.0,
                    "upper_ms": 50.0,
                    "bound_type": "EXACT_BOUND",
                },
            ),
            _entry(
                "policy.pareto.dominated@1.0.0",
                family="policy.pareto",
                variant="dominated",
                advisor_cost={
                    "estimated_total_ms": 80.0,
                    "upper_ms": 80.0,
                    "bound_type": "EXACT_BOUND",
                },
            ),
            _entry(
                "policy.pareto.cheap@1.0.0",
                family="policy.pareto",
                variant="cheap",
                advisor_cost={
                    "estimated_total_ms": 10.0,
                    "upper_ms": 10.0,
                    "bound_type": "EXACT_BOUND",
                },
            ),
        ],
    )

    optimization = pareto_advise_methods(
        snapshot,
        MethodAdvisorQuery(
            criteria=MethodSelectionCriteria(
                preferred_family="policy.pareto",
                preferred_variant="accurate",
            ),
            cost_budget={"max_total_ms": 100.0},
            limit=3,
        ),
        value_policy=AdvisorValuePolicy(accuracy_weight=1.0),
    )

    assert optimization.success is True
    assert optimization.status == "PARETO_OPTIMAL"
    assert optimization.x == "policy.pareto.accurate@1.0.0"
    assert {score.method_id for score in optimization.pareto_front} == {
        "policy.pareto.accurate@1.0.0",
        "policy.pareto.cheap@1.0.0",
    }
    assert "policy.pareto.dominated@1.0.0" not in {
        score.method_id for score in optimization.pareto_front
    }
    assert all(score.spend_upper <= 100.0 for score in optimization.pareto_front)


def test_pareto_advisor_budget_certificate_records_exact_feasibility() -> None:
    snapshot = MethodCatalogSnapshot(
        snapshot_id="certificate",
        entries=[
            _entry(
                "policy.cert.safe@1.0.0",
                family="policy.cert",
                variant="safe",
                advisor_cost={
                    "estimated_total_ms": 25.0,
                    "upper_ms": 30.0,
                    "bound_type": "EXACT_BOUND",
                    "estimator_version": "test-cost.v1",
                },
            ),
            _entry(
                "policy.cert.over@1.0.0",
                family="policy.cert",
                variant="over",
                advisor_cost={
                    "estimated_total_ms": 95.0,
                    "upper_ms": 120.0,
                    "bound_type": "EXACT_BOUND",
                },
            ),
        ],
    )

    optimization = pareto_advise_methods(
        snapshot,
        MethodAdvisorQuery(
            criteria=MethodSelectionCriteria(
                preferred_family="policy.cert",
                preferred_variant="safe",
            ),
            cost_budget={"max_total_ms": 100.0},
        ),
    )

    certificate = optimization.certificate
    assert certificate is not None
    assert certificate.feasible is True
    assert certificate.selected_method_id == "policy.cert.safe@1.0.0"
    assert certificate.estimated_cost_upper == pytest.approx(30.0)
    assert certificate.slack_lower_bound == pytest.approx(70.0)
    assert certificate.bound_type == "EXACT_BOUND"
    assert certificate.confidence == pytest.approx(1.0)
    assert certificate.cost_model_version == "test-cost.v1"
    assert certificate.authority_status == "limited"
    assert any("independent verifier" in obligation for obligation in certificate.proof_obligations)


def test_pareto_advisor_heuristic_cost_estimate_downgrades_certificate() -> None:
    snapshot = MethodCatalogSnapshot(
        snapshot_id="heuristic",
        entries=[
            _entry(
                "causal.dml.heuristic@1.0.0",
                family="causal.dml",
                variant="heuristic",
            ),
        ],
    )

    optimization = pareto_advise_methods(
        snapshot,
        MethodAdvisorQuery(
            criteria=MethodSelectionCriteria(preferred_family="causal.dml"),
            data=DataCharacteristics(n_obs=100),
            cost_budget={"max_total_ms": 1_000_000.0},
        ),
    )

    certificate = optimization.certificate
    assert certificate is not None
    assert certificate.bound_type == "HEURISTIC_POINT_ESTIMATE"
    assert certificate.confidence is None
    assert certificate.authority_status == "unknown"
    assert certificate.feasible is False
    assert any("heuristic" in obligation for obligation in certificate.proof_obligations)


def test_probabilistic_cost_bound_without_request_scope_is_not_budget_authority() -> None:
    snapshot = MethodCatalogSnapshot(
        snapshot_id="probabilistic-scope",
        entries=[
            _entry(
                "policy.cost.scoped@1.0.0",
                family="policy.cost",
                variant="scoped",
                advisor_cost={
                    "estimated_total_ms": 20.0,
                    "upper_ms": 40.0,
                    "bound_type": "CALIBRATED_PROBABILISTIC_BOUND",
                    "coverage_confidence": 0.99,
                    "delta": 0.01,
                    "calibration_scope": "dataset-profile:training-only",
                },
            )
        ],
    )

    optimization = pareto_advise_methods(
        snapshot,
        MethodAdvisorQuery(
            criteria=MethodSelectionCriteria(preferred_family="policy.cost"),
            cost_budget={"max_total_ms": 100.0},
            risk_delta=0.05,
        ),
    )

    assert optimization.success is False
    assert optimization.status == "ALL_COSTS_UNKNOWN"
    assert optimization.certificate is not None
    assert optimization.certificate.authority_status == "unknown"
    assert optimization.certificate.confidence is None
    assert any(
        "request-side calibration-scope" in item
        for item in optimization.certificate.proof_obligations
    )


def test_cost_policy_ignore_preserves_legacy_advisor_ordering() -> None:
    snapshot = MethodCatalogSnapshot(
        snapshot_id="ignore-compat",
        entries=[
            _entry("policy.compat.a@1.0.0", family="policy.compat", variant="a"),
            _entry("policy.compat.b@1.0.0", family="policy.compat", variant="b"),
        ],
    )
    query = MethodAdvisorQuery(
        criteria=MethodSelectionCriteria(
            preferred_family="policy.compat",
            preferred_variant="b",
        ),
        limit=2,
    )

    legacy = advise_methods(snapshot, query)
    explicit_ignore = advise_methods(snapshot, replace(query, cost_policy="ignore"))

    assert [entry.fqn for entry in legacy.recommended] == [
        entry.fqn for entry in explicit_ignore.recommended
    ]
    assert legacy.advisor_optimization is None
    assert explicit_ignore.advisor_optimization is None


def test_pareto_advisor_infeasible_budget_reports_relaxations() -> None:
    snapshot = MethodCatalogSnapshot(
        snapshot_id="infeasible",
        entries=[
            _entry(
                "policy.infeasible.cheaper@1.0.0",
                family="policy.infeasible",
                variant="cheaper",
                advisor_cost={
                    "estimated_total_ms": 80.0,
                    "upper_ms": 90.0,
                    "bound_type": "EXACT_BOUND",
                },
            ),
            _entry(
                "policy.infeasible.accurate@1.0.0",
                family="policy.infeasible",
                variant="accurate",
                advisor_cost={
                    "estimated_total_ms": 120.0,
                    "upper_ms": 140.0,
                    "bound_type": "EXACT_BOUND",
                },
            ),
        ],
    )

    result = advise_methods(
        snapshot,
        MethodAdvisorQuery(
            criteria=MethodSelectionCriteria(
                preferred_family="policy.infeasible",
                preferred_variant="accurate",
            ),
            cost_policy="pareto",
            cost_budget={"max_total_ms": 50.0},
        ),
    )

    optimization = result.advisor_optimization
    assert optimization is not None
    assert optimization.success is False
    assert optimization.status == "INFEASIBLE_BUDGET"
    assert result.recommended == ()
    assert optimization.diagnostics["min_required_budget_point"] == pytest.approx(80.0)
    assert optimization.diagnostics["min_required_budget_upper"] == pytest.approx(90.0)
    assert optimization.diagnostics["cheapest_candidate"] == "policy.infeasible.cheaper@1.0.0"
    assert optimization.diagnostics["highest_accuracy_over_budget_candidate"] == (
        "policy.infeasible.accurate@1.0.0"
    )
    relaxations = optimization.diagnostics["closest_feasible_relaxations"]
    assert relaxations[0]["method_id"] == "policy.infeasible.cheaper@1.0.0"
    assert relaxations[0]["required_budget"]["ms_limit"] == pytest.approx(90.0)


def test_pareto_advisor_multi_resource_budget_blocks_memory_overrun() -> None:
    snapshot = MethodCatalogSnapshot(
        snapshot_id="multi-resource",
        entries=[
            _entry(
                "policy.resource.memory_hungry@1.0.0",
                family="policy.resource",
                variant="memory_hungry",
                advisor_cost={
                    "estimated_total_ms": 20.0,
                    "upper_ms": 20.0,
                    "estimated_memory_mb": 512.0,
                    "bound_type": "EXACT_BOUND",
                },
            ),
            _entry(
                "policy.resource.small@1.0.0",
                family="policy.resource",
                variant="small",
                advisor_cost={
                    "estimated_total_ms": 30.0,
                    "upper_ms": 30.0,
                    "estimated_memory_mb": 64.0,
                    "bound_type": "EXACT_BOUND",
                },
            ),
        ],
    )

    result = advise_methods(
        snapshot,
        MethodAdvisorQuery(
            criteria=MethodSelectionCriteria(
                preferred_family="policy.resource",
                preferred_variant="memory_hungry",
            ),
            cost_policy="filter",
            cost_budget={"max_total_ms": 100.0, "max_memory_mb": 128.0},
            limit=2,
        ),
    )

    optimization = result.advisor_optimization
    assert optimization is not None
    assert [entry.fqn for entry in result.recommended] == ["policy.resource.small@1.0.0"]
    hungry = next(
        score
        for score in optimization.candidates
        if score.method_id == "policy.resource.memory_hungry@1.0.0"
    )
    assert hungry.feasible is False
    assert "memory_limit" in hungry.violations


def test_pareto_advisor_calibrated_probabilistic_certificate_confidence() -> None:
    snapshot = MethodCatalogSnapshot(
        snapshot_id="calibrated-cost",
        entries=[
            _entry(
                "policy.calibrated.safe@1.0.0",
                family="policy.calibrated",
                variant="safe",
                advisor_cost={
                    "estimated_total_ms": 70.0,
                    "upper_ms": 85.0,
                    "bound_type": "CALIBRATED_PROBABILISTIC_BOUND",
                    "coverage_confidence": 0.95,
                    "calibration_scope": "unit-test",
                    "delta": 0.05,
                },
            )
        ],
    )

    optimization = pareto_advise_methods(
        snapshot,
        MethodAdvisorQuery(
            criteria=MethodSelectionCriteria(preferred_family="policy.calibrated"),
            cost_calibration_scope="unit-test",
            cost_budget={"max_total_ms": 100.0},
            risk_delta=0.05,
        ),
    )

    certificate = optimization.certificate
    assert certificate is not None
    assert certificate.bound_type == "CALIBRATED_PROBABILISTIC_BOUND"
    assert certificate.confidence == pytest.approx(0.95)
    assert certificate.delta == pytest.approx(0.05)
    assert certificate.calibration_scope == "unit-test"
    assert certificate.estimated_cost_upper == pytest.approx(85.0)
    for scope, budget, risk in (
        ("other", 100.0, 0.05),
        ("unit-test", 80.0, 0.05),
        ("unit-test", 100.0, 0.01),
    ):
        refused = pareto_advise_methods(
            snapshot,
            MethodAdvisorQuery(
                criteria=MethodSelectionCriteria(preferred_family="policy.calibrated"),
                cost_calibration_scope=scope,
                cost_budget={"max_total_ms": budget},
                risk_delta=risk,
            ),
        )
        assert not refused.success
        assert not refused.pareto_front


def test_robust_pareto_keeps_candidate_when_uncertainty_overlaps() -> None:
    snapshot = MethodCatalogSnapshot(
        snapshot_id="robust-frontier",
        entries=[
            _entry(
                "policy.robust.nominal_winner@1.0.0",
                family="policy.robust",
                variant="nominal_winner",
                advisor_cost={
                    "estimated_total_ms": 40.0,
                    "lower_ms": 35.0,
                    "upper_ms": 45.0,
                    "bound_type": "CALIBRATED_PROBABILISTIC_BOUND",
                    "coverage_confidence": 0.95,
                    "delta": 0.05,
                    "calibration_scope": "overlap",
                },
                advisor_accuracy={
                    "accuracy": 0.80,
                    "accuracy_lower": 0.70,
                    "accuracy_upper": 0.90,
                },
            ),
            _entry(
                "policy.robust.uncertain_alt@1.0.0",
                family="policy.robust",
                variant="uncertain_alt",
                advisor_cost={
                    "estimated_total_ms": 42.0,
                    "lower_ms": 39.0,
                    "upper_ms": 50.0,
                    "bound_type": "CALIBRATED_PROBABILISTIC_BOUND",
                    "coverage_confidence": 0.95,
                    "delta": 0.05,
                    "calibration_scope": "overlap",
                },
                advisor_accuracy={
                    "accuracy": 0.78,
                    "accuracy_lower": 0.72,
                    "accuracy_upper": 0.88,
                },
            ),
        ],
    )

    point = pareto_advise_methods(
        snapshot,
        MethodAdvisorQuery(
            criteria=MethodSelectionCriteria(preferred_family="policy.robust"),
            cost_budget={"max_total_ms": 100.0},
            cost_calibration_scope="overlap",
            dominance_mode="point",
        ),
    )
    robust = pareto_advise_methods(
        snapshot,
        MethodAdvisorQuery(
            criteria=MethodSelectionCriteria(preferred_family="policy.robust"),
            cost_budget={"max_total_ms": 100.0},
            cost_calibration_scope="overlap",
            dominance_mode="robust",
        ),
    )

    assert {score.method_id for score in point.pareto_front} == {
        "policy.robust.nominal_winner@1.0.0"
    }
    assert {score.method_id for score in robust.pareto_front} == {
        "policy.robust.nominal_winner@1.0.0",
        "policy.robust.uncertain_alt@1.0.0",
    }


def test_pareto_advisor_no_cost_model_when_heuristics_disabled() -> None:
    snapshot = MethodCatalogSnapshot(
        snapshot_id="no-cost-model",
        entries=[
            _entry("policy.no_cost.a@1.0.0", family="policy.no_cost", variant="a"),
        ],
    )

    optimization = pareto_advise_methods(
        snapshot,
        MethodAdvisorQuery(
            criteria=MethodSelectionCriteria(preferred_family="policy.no_cost"),
            cost_budget={"max_total_ms": 100.0},
            allow_heuristic_cost_estimate=False,
        ),
    )

    assert optimization.success is False
    assert optimization.status == "NO_COST_MODEL"


def test_pareto_advisor_requires_declared_accuracy_when_requested() -> None:
    snapshot = MethodCatalogSnapshot(
        snapshot_id="no-accuracy",
        entries=[
            _entry(
                "policy.no_accuracy.a@1.0.0",
                family="policy.no_accuracy",
                variant="a",
                advisor_cost={
                    "estimated_total_ms": 10.0,
                    "upper_ms": 10.0,
                    "bound_type": "EXACT_BOUND",
                },
            ),
        ],
    )

    optimization = pareto_advise_methods(
        snapshot,
        MethodAdvisorQuery(
            criteria=MethodSelectionCriteria(preferred_family="policy.no_accuracy"),
            cost_budget={"max_total_ms": 100.0},
            require_declared_accuracy_estimate=True,
        ),
    )

    assert optimization.success is False
    assert optimization.status == "NO_ACCURACY_ESTIMATE"


def test_cross_method_consensus_passes_when_methods_agree() -> None:
    consensus = run_cross_method_consensus(
        {"query_id": "q-cross-method"},
        (
            _consensus_target("regression_adjusted", family="regression", point=0.20),
            _consensus_target("dml", family="double_ml", point=0.22),
        ),
    )

    assert consensus.status == "pass"
    assert consensus.recommendation_allowed is True
    assert consensus.global_cmd_score < 1.0
    assert consensus.worst_pair is not None
    assert consensus.worst_pair.metric == "z_score"


def test_cross_method_consensus_refuses_and_classifies_isolated_family() -> None:
    consensus = run_cross_method_consensus(
        {"query_id": "q-cross-method"},
        (
            _consensus_target("regression_adjusted", family="regression", point=0.00),
            _consensus_target("dml", family="double_ml", point=0.02),
            _consensus_target("iv_2sls", family="iv", point=0.46),
        ),
    )

    assert consensus.status in {"refuse", "hard_refuse"}
    assert consensus.recommendation_allowed is False
    assert consensus.user_message == "Methods disagree, no recommendation."
    assert consensus.global_cmd_score > 1.0
    assert consensus.worst_pair is not None
    assert consensus.worst_pair.adjusted_q_value is not None
    assert consensus.worst_pair.adjusted_q_value <= 0.01
    assert consensus.likely_misspecification.status == "likely_misspecified_family"
    assert consensus.likely_misspecification.likely_family == "iv"
    assert consensus.consensus_set == ("dml", "regression_adjusted")


def test_cross_method_consensus_marks_estimand_mismatch_not_disagreement() -> None:
    consensus = run_cross_method_consensus(
        {"query_id": "q-cross-method"},
        (
            _consensus_target(
                "one_week",
                family="prediction",
                point=0.10,
                estimand=_consensus_estimand(time_horizon="one_week"),
            ),
            _consensus_target(
                "one_month",
                family="prediction",
                point=0.40,
                estimand=_consensus_estimand(time_horizon="one_month"),
            ),
        ),
    )

    assert consensus.status == "not_comparable"
    assert consensus.recommendation_allowed is False
    assert consensus.likely_misspecification.status == "estimand_mismatch"
    assert consensus.global_cmd_score == 0.0


def test_cross_method_consensus_transforms_log_scale_before_comparing() -> None:
    identity_estimand = _consensus_estimand()
    log_estimand = replace(identity_estimand, scale="log")

    consensus = run_cross_method_consensus(
        {"query_id": "q-cross-method", "scale": "identity"},
        (
            _consensus_target(
                "identity_scale",
                family="regression",
                point=2.0,
                se=0.2,
                estimand=identity_estimand,
            ),
            ConsensusTarget(
                result_id="log_scale",
                method_family="bayesian",
                method_name="log_scale",
                estimand=log_estimand,
                target_kind="causal_effect",
                point=np.asarray([np.log(2.0)], dtype=float),
                covariance=np.asarray([[0.1 * 0.1]], dtype=float),
            ),
        ),
    )

    assert consensus.status == "pass"
    assert consensus.noncomparable_method_ids == ()
    assert all(
        check.estimand is not None and check.estimand.scale == "identity"
        for check in consensus.pairwise
        if check.comparable
    )
    assert consensus.worst_pair is not None
    assert consensus.worst_pair.point_j == pytest.approx((2.0,))


def test_cross_method_consensus_warns_when_disagreement_is_not_decision_relevant() -> None:
    consensus = run_cross_method_consensus(
        {"query_id": "q-cross-method"},
        (
            _consensus_target("positive_a", family="regression", point=0.20, se=0.01),
            _consensus_target("positive_b", family="double_ml", point=0.50, se=0.01),
        ),
    )

    assert consensus.status == "warn"
    assert consensus.recommendation_allowed is True
    assert consensus.worst_pair is not None
    assert consensus.worst_pair.adjusted_q_value is not None
    assert consensus.worst_pair.adjusted_q_value <= 0.01
    assert consensus.worst_pair.decision_relevant is False


def test_cross_method_consensus_refuses_statistical_conflict_in_strict_mode() -> None:
    consensus = run_cross_method_consensus(
        {"query_id": "q-cross-method", "strict_consensus_validation": True},
        (
            _consensus_target("positive_a", family="regression", point=0.20, se=0.01),
            _consensus_target("positive_b", family="double_ml", point=0.50, se=0.01),
        ),
    )

    assert consensus.status in {"refuse", "hard_refuse"}
    assert consensus.recommendation_allowed is False
    assert consensus.user_message == "Methods disagree, no recommendation."
    assert consensus.worst_pair is not None
    assert consensus.worst_pair.decision_relevant is True


def test_cross_method_consensus_runs_distributional_diagnostics() -> None:
    central = np.linspace(-1.0, 1.0, 80, dtype=float).reshape(-1, 1)
    split_tail = np.concatenate(
        [
            np.linspace(-4.0, -3.0, 40, dtype=float),
            np.linspace(3.0, 4.0, 40, dtype=float),
        ]
    ).reshape(-1, 1)

    consensus = run_cross_method_consensus(
        {"query_id": "q-cross-method", "strict_consensus_validation": True},
        (
            ConsensusTarget(
                result_id="central_predictive",
                method_family="prediction",
                method_name="central_predictive",
                estimand=_consensus_estimand(),
                target_kind="causal_effect",
                point=np.asarray([0.0], dtype=float),
                covariance=np.asarray([[1.0]], dtype=float),
                samples=central,
            ),
            ConsensusTarget(
                result_id="tail_predictive",
                method_family="prediction",
                method_name="tail_predictive",
                estimand=_consensus_estimand(),
                target_kind="causal_effect",
                point=np.asarray([0.0], dtype=float),
                covariance=np.asarray([[1.0]], dtype=float),
                samples=split_tail,
            ),
        ),
        distribution_permutations=399,
    )

    distribution_checks = [
        check for check in consensus.pairwise if check.projection == "distribution"
    ]
    assert distribution_checks
    assert distribution_checks[0].metric == "energy_distance"
    assert distribution_checks[0].adjusted_q_value is not None
    assert distribution_checks[0].adjusted_q_value <= 0.01
    assert consensus.status == "refuse"
    assert consensus.recommendation_allowed is False


def test_method_advisor_suppresses_recommendations_when_consensus_refuses() -> None:
    snapshot = MethodCatalogSnapshot(
        snapshot_id="snapshot",
        entries=[
            _entry(
                "policy.consensus.primary@1.0.0",
                family="policy.consensus",
                variant="primary",
                truthfulness_tier="exact",
            ),
            _entry(
                "policy.consensus.alt@1.0.0",
                family="policy.consensus",
                variant="alt",
                truthfulness_tier="exact",
            ),
        ],
    )

    result = advise_methods(
        snapshot,
        MethodAdvisorQuery(
            criteria=MethodSelectionCriteria(preferred_family="policy.consensus"),
            limit=2,
        ),
        consensus_results=(
            _consensus_target("primary_output", family="regression", point=0.0),
            _consensus_target("alt_output", family="iv", point=0.40),
        ),
    )

    assert result.cross_method_consensus is not None
    assert result.cross_method_consensus.status == "refuse"
    assert result.recommended == ()
    assert result.payload == ()
    assert [item.fqn for item in result.score_trace] == [
        "policy.consensus.alt@1.0.0",
        "policy.consensus.primary@1.0.0",
    ]


def test_analyst_advisor_requires_strict_cross_method_consensus() -> None:
    snapshot = MethodCatalogSnapshot(
        snapshot_id="snapshot",
        entries=[
            _entry("policy.strict.primary@1.0.0", family="policy.strict", variant="primary"),
            _entry("policy.strict.alt@1.0.0", family="policy.strict", variant="alt"),
        ],
    )

    result = advise_methods_for_analyst(
        snapshot,
        MethodAdvisorQuery(
            criteria=MethodSelectionCriteria(preferred_family="policy.strict"),
            limit=2,
        ),
        consensus_results=(_consensus_target("primary_output", family="regression", point=0.0),),
    )

    assert result.query.require_cross_method_consensus is True
    assert result.query.cost_policy == "annotate"
    assert result.cross_method_consensus is not None
    assert result.cross_method_consensus.status == "not_enough_methods"
    assert result.cross_method_consensus.recommendation_allowed is False
    assert result.recommended == ()


@pytest.fixture
def contract_search_registry(monkeypatch):
    """Actual isolated registry/catalog; only builtin bootstrap is out of scope."""
    from polisyos.foundry.methods.base import ComputeBackend, MethodMetadata
    from polisyos.foundry.methods.selection.registry import registry_scope

    def add_method(registry, name, *, report=True, contract="test.c1.panel.v1"):
        signature = MethodSignature(
            name=name,
            namespace="test.c1",
            version="1.0.0",
            input_slots=frozenset(
                {
                    SlotSpec(
                        "data",
                        SlotType.SCALAR,
                        Unit("data", "json"),
                        contract_id=contract,
                    )
                }
            ),
            output_slots=frozenset(
                {
                    SlotSpec(
                        "report" if report else "diagnostic",
                        SlotType.SCALAR,
                        Unit("report", "json"),
                    )
                }
            ),
            parameters=(),
            fidelity=FidelityLevel.HIGH,
            complexity=ComplexityClass.O_N,
            backend=ComputeBackend.NUMPY,
            supports_jit=False,
            supports_vmap=False,
            supports_grad=False,
        )

        def step(state: dict[str, object], params: dict[str, object]) -> dict[str, object]:
            return {"report": state, "parameters": params}

        method = type(
            name,
            (),
            {
                "signature": signature,
                "metadata": MethodMetadata(description=name),
                "pure_step": staticmethod(step),
            },
        )
        registry.register(method)
        return method

    from polisyos.core.components import ComponentRegistry
    from polisyos.foundry.extensions.registry import bootstrap_foundry_method_registry

    def bootstrap(registry):
        # This isolated fixture has an explicitly empty extension input. The
        # actual intake owner still binds all existing test registry members.
        return bootstrap_foundry_method_registry(registry, components_index=ComponentRegistry())

    monkeypatch.setattr("polisyos.foundry.methods.ensure_all_methods_registered", bootstrap)
    monkeypatch.setattr(
        "polisyos.foundry.methods.catalog.snapshot.ensure_all_methods_registered", bootstrap
    )
    with registry_scope() as registry:
        estimate = add_method(registry, "estimate")
        diagnostic = add_method(registry, "diagnostic", report=False)
        incompatible = add_method(registry, "incompatible", contract="test.c1.other.v1")
        yield registry, add_method, (estimate, diagnostic, incompatible)


def test_input_contract_selector_walks_whole_registry_and_excludes_diagnostics(
    contract_search_registry,
):
    registry, _, methods = contract_search_registry
    selected = advisor_module.select_method_for_input_contract(
        contract_id="test.c1.panel.v1",
        required_output_slots=("report",),
        selection_context={"purpose": "candidate-only test"},
        registry=registry,
    )
    assert selected.status == "selected"
    assert selected.selected_method_fqn == methods[0].signature.fqn
    assert selected.denominator == tuple(registry.snapshot())
    assert selected.denominator == tuple(signature.fqn for signature in registry.list_all())
    assert tuple(row.method_fqn for row in selected.candidates) == selected.denominator
    reasons = {row.method_fqn: row.reasons for row in selected.candidates}
    assert "required_output_slot_missing:report" in reasons[methods[1].signature.fqn]
    assert "input_contract_incompatible" in reasons[methods[2].signature.fqn]
    assert selected.output_semantics == "not_established_until_real_execution"


@pytest.mark.parametrize(
    "requested", ["test.c1.diagnostic@1.0.0", "test.c1.incompatible@1.0.0", "test.c1.novel@1.0.0"]
)
def test_input_contract_selector_refuses_requested_incompatible_or_novel(
    contract_search_registry, requested
):
    registry, _, _ = contract_search_registry
    selected = advisor_module.select_method_for_input_contract(
        contract_id="test.c1.panel.v1",
        required_output_slots=("report",),
        selection_context={},
        requested_method_fqn=requested,
        registry=registry,
    )
    assert selected.status == "blocked"
    assert selected.selected_method_fqn is None
    assert selected.denominator == tuple(registry.snapshot())
    assert tuple(row.method_fqn for row in selected.candidates) == selected.denominator
    assert selected.ranked_method_fqns == ("test.c1.estimate@1.0.0",)


def test_input_contract_selector_keeps_unreadable_member_and_refuses(
    contract_search_registry, monkeypatch
):
    registry, _, methods = contract_search_registry
    monkeypatch.setattr(methods[1], "pure_step", None)
    selected = advisor_module.select_method_for_input_contract(
        contract_id="test.c1.panel.v1",
        required_output_slots=("report",),
        selection_context={},
        registry=registry,
    )
    assert selected.status == "blocked"
    assert selected.blockers == ("input_contract_method_member_unreadable",)
    assert selected.denominator == tuple(registry.snapshot())
    rows = {row.method_fqn: row for row in selected.candidates}
    assert rows[methods[1].signature.fqn].disposition == "unreadable"
    assert rows[methods[2].signature.fqn].disposition == "ineligible"


def test_input_contract_selector_new_registered_entry_grows_full_population(
    contract_search_registry,
):
    registry, add_method, _ = contract_search_registry
    arguments = dict(
        contract_id="test.c1.panel.v1",
        required_output_slots=("report",),
        selection_context={},
        registry=registry,
    )
    before = advisor_module.select_method_for_input_contract(**arguments)
    new_method = add_method(registry, "new_recorded_route")
    after = advisor_module.select_method_for_input_contract(**arguments)
    assert set(after.denominator) - set(before.denominator) == {new_method.signature.fqn}
    assert set(before.denominator) - set(after.denominator) == set()
    assert after.denominator == tuple(signature.fqn for signature in registry.list_all())
    assert new_method.signature.fqn in after.ranked_method_fqns


@pytest.mark.parametrize("phase", ["component_bridge", "discovery", "both", "exception"])
def test_input_contract_selector_retains_failed_intake_and_complete_registered_population(
    contract_search_registry, monkeypatch, phase
):
    from polisyos.core.components import ComponentRegistry
    from polisyos.foundry.extensions.registry import bootstrap_foundry_method_registry
    from polisyos.foundry.methods.components.bridge import ComponentsBridgeError

    registry, _, _ = contract_search_registry
    arguments = dict(
        contract_id="test.c1.panel.v1",
        required_output_slots=("report",),
        selection_context={},
        registry=registry,
    )
    baseline = advisor_module.select_method_for_input_contract(**arguments)
    assert baseline.status == "selected"
    before = {signature.fqn: signature.stable_digest() for signature in registry.list_all()}
    report = bootstrap_foundry_method_registry(registry, components_index=ComponentRegistry())
    if phase in {"component_bridge", "both"}:
        report.errors.extend(
            [
                ComponentsBridgeError(
                    "test.unreadable.extension@1.0.0", "component.create() failed: original failure"
                ),
                ComponentsBridgeError("test.second.extension@1.0.0", "component metadata invalid"),
            ]
        )
    if phase in {"discovery", "both"}:
        report.discovery_errors.extend(
            [
                "entry_points:test.unreadable: original discovery failure",
                "dev_scan:test.second: original discovery failure",
            ]
        )

    def failed_intake(registry):
        if phase == "exception":
            raise OSError("discovery input unreadable")
        return report

    monkeypatch.setattr("polisyos.foundry.methods.ensure_all_methods_registered", failed_intake)
    selected = advisor_module.select_method_for_input_contract(**arguments)
    assert selected.status == "blocked"
    assert selected.selected_method_fqn is None
    assert selected.denominator_established is False
    assert selected.denominator == baseline.denominator == tuple(registry.snapshot())
    assert tuple(row.method_fqn for row in selected.candidates) == selected.denominator
    assert {signature.fqn: signature.stable_digest() for signature in registry.list_all()} == before
    assert selected.registry_bridge_errors == tuple(
        (error.component_id, error.message) for error in report.errors
    )
    assert selected.registry_discovery_errors == tuple(report.discovery_errors)
    assert selected.registry_bootstrap_error is not None
    assert selected.registry_bootstrap_error in selected.blockers


def _run_source_free_receipt_probe(
    tmp_path: Path,
    *,
    remove_receipt_route: bool,
    probe_source: str,
) -> subprocess.CompletedProcess[str]:
    """Run the receipt facade in a minimal install layout without advisor.py."""

    product_root = Path(__file__).resolve().parents[4]
    source_root = product_root / "src" / "polisyos"
    package_root = tmp_path / "site" / "polisyos"
    package_files = (
        "__init__.py",
        "common/__init__.py",
        "common/logger/__init__.py",
        "common/serialization/__init__.py",
        "common/serialization/_strict_json.py",
        "foundry/__init__.py",
        "foundry/methods/__init__.py",
        "foundry/methods/api.py",
        "foundry/methods/selection/__init__.py",
        "foundry/methods/selection/receipt.py",
    )
    for relative in package_files:
        source = source_root / relative
        destination = package_root / relative
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source, destination)
    assert not (package_root / "foundry/methods/selection/advisor.py").exists()

    selection_init = package_root / "foundry/methods/selection/__init__.py"
    source_text = selection_init.read_text(encoding="utf-8")
    assert '"MethodSelectionReceipt"' in source_text
    assert "_EXPORT_MODULES" in source_text
    assert (selection_init.parent / "receipt.py").is_file()
    if remove_receipt_route:
        route = '    "MethodSelectionReceipt": "polisyos.foundry.methods.selection.receipt",\n'
        assert source_text.count(route) == 1
        selection_init.write_text(
            source_text.replace(
                route,
                '    "MethodSelectionReceipt": "polisyos.foundry.methods.selection.advisor",\n',
                1,
            ),
            encoding="utf-8",
        )

    python_paths = [
        Path(value)
        for value in (sysconfig.get_paths()["purelib"], sysconfig.get_paths()["platlib"])
        if Path(value).is_dir()
    ]
    environment = {
        **os.environ,
        "PYTHONPATH": os.pathsep.join(
            [str(package_root.parent), *(str(value) for value in python_paths)]
        ),
        "PYTHONNOUSERSITE": "1",
    }
    # Security rationale: use the current Python interpreter with a literal test
    # probe; no user-controlled executable, arguments, or source reach this call.
    return subprocess.run(  # noqa: S603
        [sys.executable, "-S", "-c", probe_source],
        cwd=tmp_path,
        env=environment,
        capture_output=True,
        check=False,
        text=True,
        timeout=30,
    )


def test_history_receipt_leaf_validates_without_advisor_and_route_removal_turns_red(
    tmp_path: Path,
) -> None:
    """Keep markers while proving the leaf route is required for source-free reads."""

    valid_probe = r"""
import hashlib
import json
import sys
from polisyos.foundry.methods.selection import MethodSelectionAlternative, MethodSelectionReceipt
assert MethodSelectionAlternative.__module__ == "polisyos.foundry.methods.selection.advisor"
assert MethodSelectionReceipt.__module__ == "polisyos.foundry.methods.selection.advisor"
assert "polisyos.foundry.methods.selection.advisor" not in sys.modules
alternative = MethodSelectionAlternative(
    rank=1, method_fqn="method.example", method_family="family", selected=True
)
payload = {
    "schema_version": "policyos.foundry.method_selection_receipt.v2",
    "selection_authority": "requested_registry_method",
    "selected_method_fqn": "method.example",
    "ranked_alternatives": [alternative.model_dump(mode="json")],
    "denominator": ["method.example"],
    "selection_context_hash": "sha256:" + "0" * 64,
}
encoded = json.dumps(
    payload,
    sort_keys=True,
    separators=(",", ":"),
    ensure_ascii=True,
).encode("utf-8")
payload["content_hash"] = "sha256:" + hashlib.sha256(encoded).hexdigest()
receipt = MethodSelectionReceipt.model_validate(payload)
assert receipt.model_dump(mode="json") == payload
v4 = {
    **payload,
    "schema_version": "policyos.foundry.method_selection_receipt.v4",
    "discovery_scope": "registry_snapshot",
    "member_dispositions": [],
    "method_catalog_hash": "sha256:" + "1" * 64,
    "selected_method_signature_digest": "2" * 64,
    "selected_method_preconditions": [],
    "selected_precondition_outcomes": [],
}
v4.pop("content_hash")
v4["content_hash"] = "sha256:" + hashlib.sha256(
    json.dumps(v4, sort_keys=True, separators=(",", ":")).encode("utf-8")
).hexdigest()
try:
    MethodSelectionReceipt.model_validate(v4)
except ValueError as error:
    assert "precondition_contracts_unavailable" in str(error), str(error)
else:
    raise AssertionError("A history-only reader admitted an unsupported v4 record")
assert "polisyos.foundry.methods.selection.advisor" not in sys.modules
print("receipt_leaf_validated")
"""
    valid = _run_source_free_receipt_probe(
        tmp_path / "valid", remove_receipt_route=False, probe_source=valid_probe
    )
    assert valid.returncode == 0, valid.stderr
    assert valid.stdout.strip() == "receipt_leaf_validated"

    route_removed_probe = r"""
from pathlib import Path
import polisyos.foundry.methods.selection as selection
assert "MethodSelectionReceipt" in selection.__all__
assert (Path(selection.__file__).parent / "receipt.py").is_file()
from polisyos.foundry.methods.selection import MethodSelectionReceipt
"""
    removed = _run_source_free_receipt_probe(
        tmp_path / "route-removed",
        remove_receipt_route=True,
        probe_source=route_removed_probe,
    )
    assert removed.returncode != 0
    assert "polisyos.foundry.methods.selection.advisor" in removed.stderr
    assert "ModuleNotFoundError" in removed.stderr


def test_history_receipt_leaf_preserves_frozen_advisor_model_identity() -> None:
    from importlib import import_module

    public = import_module("polisyos.foundry.methods.selection")
    advisor = import_module("polisyos.foundry.methods.selection.advisor")
    receipt = import_module("polisyos.foundry.methods.selection.receipt")

    assert public.MethodSelectionAlternative is receipt.MethodSelectionAlternative
    assert public.MethodSelectionReceipt is receipt.MethodSelectionReceipt
    assert receipt.MethodSelectionAlternative is advisor.MethodSelectionAlternative
    assert receipt.MethodSelectionReceipt is advisor.MethodSelectionReceipt
    assert receipt.MethodSelectionAlternative.__module__ == (
        "polisyos.foundry.methods.selection.advisor"
    )
    assert receipt.MethodSelectionReceipt.__module__ == (
        "polisyos.foundry.methods.selection.advisor"
    )


@pytest.mark.parametrize(
    ("catalog_fqns", "requested_method_fqn", "expected_status"),
    [
        (
            ("bayesian.gp.gp_regression@1.0.0",),
            "bayesian.gp.gp_regression@1.0.0",
            "blocked",
        ),
        (
            (
                "bayesian.gp.gp_regression@1.0.0",
                "econometrics.panel.event_study@1.0.0",
            ),
            "bayesian.gp.gp_regression@1.0.0",
            "blocked",
        ),
        (
            (
                "bayesian.gp.gp_regression@1.0.0",
                "econometrics.panel.event_study@1.0.0",
            ),
            "econometrics.panel.event_study@1.0.0",
            "selected",
        ),
    ],
)
def test_explicit_value_method_respects_hard_panel_modality(
    monkeypatch: pytest.MonkeyPatch,
    catalog_fqns: tuple[str, ...],
    requested_method_fqn: str,
    expected_status: str,
) -> None:
    """Explicit registry selection is still constrained by the caller's hard modality."""

    registry = MethodRegistry.get_instance()
    catalog = _catalog_with_real_entries(registry, *catalog_fqns)
    monkeypatch.setattr(
        advisor_module,
        "build_method_catalog_snapshot",
        lambda **_kwargs: catalog,
    )
    candidate = {"candidate_id": "explicit-hard-panel-modality"}
    problem = {
        "design_problem_id": "explicit-hard-panel-modality",
        "problem_statement": "Estimate a panel effect.",
        "domain": "generic_policy",
        "runtime_hints": {"value_required_data_modalities": ("panel",)},
    }

    result = select_value_method_for_problem(
        registry=registry,
        candidate=candidate,
        problem=problem,
        requested_method_fqn=requested_method_fqn,
    )

    assert result["status"] == expected_status
    if expected_status == "blocked":
        assert result["blockers"] == ("value_method_required_data_modality_unavailable",)
        assert result["required_data_modalities"] == ("panel",)
        assert "panel" in result["reason"]
        assert result["selected_method_fqn"] == requested_method_fqn
    else:
        assert result["selected_method_fqn"] == requested_method_fqn
        assert result["selection_source"] == "requested_registry_method"
        receipt = MethodSelectionReceipt.model_validate(result["selection_receipt"])
        assert receipt.selected_method_fqn == requested_method_fqn
        assert receipt.selection_authority == "requested_registry_method"


def test_explicit_value_method_keeps_all_required_modality_inputs_hard(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Declared hints and manifest targets constrain explicit selection."""

    registry = MethodRegistry.get_instance()
    catalog = _catalog_with_real_entries(
        registry,
        "bayesian.gp.gp_regression@1.0.0",
    )
    monkeypatch.setattr(
        advisor_module,
        "build_method_catalog_snapshot",
        lambda **_kwargs: catalog,
    )
    cases = (
        (
            "runtime hint",
            {"candidate_id": "explicit-request"},
            {
                "design_problem_id": "runtime-hint-panel",
                "problem_statement": "Estimate an effect.",
                "domain": "generic_policy",
                "runtime_hints": {"value_required_data_modalities": ("panel",)},
            },
            None,
            ("panel",),
        ),
        (
            "manifest target",
            {"candidate_id": "explicit-request"},
            {
                "design_problem_id": "manifest-panel-target",
                "problem_statement": "Estimate an effect.",
                "domain": "generic_policy",
            },
            {"contracts": [{"data_modality": "panel"}]},
            ("panel",),
        ),
        (
            "hint and manifest union",
            {"candidate_id": "explicit-request"},
            {
                "design_problem_id": "hint-manifest-union",
                "problem_statement": "Estimate an effect.",
                "domain": "generic_policy",
                "runtime_hints": {"value_required_data_modalities": ("tabular",)},
            },
            {"contracts": [{"data_modality": "panel"}]},
            ("tabular", "panel"),
        ),
        (
            "hint candidate and manifest union with duplicates",
            {"candidate_id": "panel-candidate"},
            {
                "design_problem_id": "all-modality-sources",
                "problem_statement": "Estimate an effect.",
                "domain": "generic_policy",
                "runtime_hints": {
                    "value_required_data_modalities": ("tabular", "panel", "tabular")
                },
            },
            {
                "contracts": [
                    {"data_modality": "panel"},
                    {"contract_target": "tabular"},
                ]
            },
            ("tabular", "panel"),
        ),
    )

    observed = []
    expected = []
    for label, candidate, problem, manifest, required in cases:
        result = select_value_method_for_problem(
            registry=registry,
            candidate=candidate,
            problem=problem,
            requested_method_fqn="bayesian.gp.gp_regression@1.0.0",
            observation_to_contract_manifest=manifest,
        )
        observed.append(
            (
                label,
                result.get("status"),
                result.get("blockers"),
                result.get("required_data_modalities"),
                result.get("selected_method_fqn"),
            )
        )
        expected.append(
            (
                label,
                "blocked",
                ("value_method_required_data_modality_unavailable",),
                required,
                "bayesian.gp.gp_regression@1.0.0",
            )
        )

    assert observed == expected, f"unexpected selection outcomes: {observed!r}"


@pytest.mark.parametrize(
    "malformed",
    [
        {"required": "tabular"},
        {"data_modality": "tabular"},
        ["tabular", None],
        ["   "],
        "   ",
    ],
)
def test_present_malformed_runtime_modality_input_blocks_without_candidate_fallback(
    monkeypatch: pytest.MonkeyPatch,
    malformed: object,
) -> None:
    """A supplied malformed source is not treated as absent or replaced by candidate text."""

    registry = MethodRegistry.get_instance()
    catalog = _catalog_with_real_entries(registry, "bayesian.gp.gp_regression@1.0.0")
    monkeypatch.setattr(
        advisor_module,
        "build_method_catalog_snapshot",
        lambda **_kwargs: catalog,
    )
    candidate = {"candidate_id": "panel-candidate"}
    problem = {
        "design_problem_id": "malformed-required-modalities",
        "runtime_hints": {"value_required_data_modalities": malformed},
    }

    result = select_value_method_for_problem(
        registry=registry,
        candidate=candidate,
        problem=problem,
        requested_method_fqn="bayesian.gp.gp_regression@1.0.0",
    )

    assert result["status"] == "blocked"
    assert result["selected_method_fqn"] is None
    assert result["blockers"] == ("value_method_required_data_modalities_invalid",)
    assert result["required_data_modalities"] == ()


def test_present_malformed_runtime_hints_container_does_not_become_absent() -> None:
    result = select_value_method_for_problem(
        candidate={"candidate_id": "panel-candidate"},
        problem={"runtime_hints": [{"value_required_data_modalities": ("tabular",)}]},
        requested_method_fqn="bayesian.gp.gp_regression@1.0.0",
    )

    assert result["status"] == "blocked"
    assert result["blockers"] == ("value_method_runtime_hints_projection_required",)


def test_required_modalities_require_one_method_with_the_full_source_union() -> None:
    candidate = {"candidate_id": "panel-candidate"}
    problem = {
        "runtime_hints": {"value_required_data_modalities": ("tabular", "panel")},
    }
    criteria = advisor_module._value_selection_criteria(
        candidate=candidate,
        problem=problem,
        value_entries=(),
        catalog_entries=(),
        observation_to_contract_manifest={"contracts": [{"data_modality": "tabular"}]},
    )

    assert criteria.required_data_modalities == ("tabular", "panel")
    compatible = _entry(
        "test.b36.compatible@1.0.0",
        family="test.b36",
        variant="compatible",
        data_modalities=["tabular", "panel"],
    )
    tabular_only = _entry(
        "test.b36.tabular_only@1.0.0",
        family="test.b36",
        variant="tabular_only",
        data_modalities=["tabular"],
    )
    panel_only = _entry(
        "test.b36.panel_only@1.0.0",
        family="test.b36",
        variant="panel_only",
        data_modalities=["panel"],
    )

    assert advisor_module._method_entry_meets_hard_selection_criteria(
        compatible, criteria, query_runnable_only=True
    )
    assert not advisor_module._method_entry_meets_hard_selection_criteria(
        tabular_only, criteria, query_runnable_only=True
    )
    assert not advisor_module._method_entry_meets_hard_selection_criteria(
        panel_only, criteria, query_runnable_only=True
    )


def test_opaque_selection_identifiers_do_not_create_a_hard_panel_requirement(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Technical renaming cannot exclude a real requested tabular method."""
    from polisyos.core.components import DeclaredBuiltinLoader
    from polisyos.foundry.extensions import discovery
    from polisyos.foundry.extensions.registry import bootstrap_foundry_method_registry
    from polisyos.foundry.methods.selection.registry import registry_scope

    candidates = [
        {"candidate_id": "case-alpha", "atom": {"intervention_id": "atom-alpha"}},
        {"candidate_id": "case-panel-alpha", "atom": {"intervention_id": "panel-id"}},
        {"candidate_id": "no_panel_data", "diversity_key": ("panel", "effect")},
    ]
    monkeypatch.setattr(
        discovery,
        "BUILTIN_LOADER",
        DeclaredBuiltinLoader(
            target="tests._helpers.value_selection_fixture:singleton_value_components",
            group=discovery.ENTRY_POINT_GROUP,
        ),
    )
    requested = "bayesian.gp.gp_regression@1.0.0"
    problem = {
        "design_problem_id": "selection-domain",
        "problem_statement": "Estimate an outcome.",
        "runtime_hints": {"value_required_data_modalities": ("tabular",)},
    }
    contexts = set()
    with registry_scope() as registry:
        report = bootstrap_foundry_method_registry(
            registry,
            include_builtins=True,
            include_entry_points=False,
            include_dev_scan=False,
            require_bound_discovery_manifest=True,
        )
        assert report.success
        for candidate in candidates:
            result = select_value_method_for_problem(
                candidate=candidate,
                problem=problem,
                registry=registry,
                registry_report=report,
                require_bound_discovery=True,
                requested_method_fqn=requested,
            )
            assert result["status"] == "selected", result
            assert result["selected_method_fqn"] == requested
            assert advisor_module._required_modalities(candidate=candidate, problem=problem) == (
                "tabular",
            )
            receipt = MethodSelectionReceipt.model_validate(result["selection_receipt"])
            contexts.add(receipt.selection_context_hash)
            assert (
                advisor_module.verify_value_method_selection_receipt(
                    receipt,
                    candidate=candidate,
                    problem=problem,
                    registry=registry,
                    registry_report=report,
                    requested_method_fqn=requested,
                )
                == receipt
            )
            tampered = receipt.model_dump(mode="json")
            tampered["method_catalog_hash"] = "sha256:" + "0" * 64
            tampered["content_hash"] = advisor_module._method_selection_receipt_content_hash(
                {key: value for key, value in tampered.items() if key != "content_hash"}
            )
            with pytest.raises(
                ValueError,
                match="value_method_selection_catalog_binding_mismatch",
            ):
                advisor_module.verify_value_method_selection_receipt(
                    MethodSelectionReceipt.model_validate(tampered),
                    candidate=candidate,
                    problem=problem,
                    registry=registry,
                    registry_report=report,
                    requested_method_fqn=requested,
                    replay_ranking=False,
                )
    assert len(contexts) == len(candidates)


def test_value_receipt_explains_the_first_differing_lexicographic_key() -> None:
    """Higher truthfulness must not be explained by a lower scalar score."""
    registry = MethodRegistry.get_instance()
    catalog = _catalog_with_real_entries(
        registry,
        "bayesian.gp.gp_regression@1.0.0",
        "econometrics.panel.event_study@1.0.0",
    )
    entries = [
        catalog.entries[0].model_copy(update={"truthfulness_tier": "exact", "family": "other"}),
        catalog.entries[1].model_copy(
            update={"truthfulness_tier": "unverified", "family": "preferred"}
        ),
    ]
    catalog = catalog.model_copy(update={"entries": entries})
    result = advise_methods(
        catalog,
        MethodAdvisorQuery(criteria=MethodSelectionCriteria(preferred_family="preferred")),
    )
    assert result.score_trace[0].advisor_score < result.score_trace[1].advisor_score
    assert (
        result.score_trace[0].truthfulness_depth_score
        > result.score_trace[1].truthfulness_depth_score
    )
    receipt = advisor_module._build_value_method_selection_receipt(
        catalog=catalog,
        registry=registry,
        advisor_result=result,
        selection_context_hash="sha256:" + "0" * 64,
    )
    loser = receipt.ranked_alternatives[1]
    assert loser.loss_reasons == ("advisor_truthfulness_depth_below_selected",)
    assert loser.truthfulness_depth == result.score_trace[1].truthfulness_depth_score


def test_declared_and_owner_required_modalities_are_merged_and_validated() -> None:
    problem = {
        "runtime_hints": {
            "value_required_data_modalities": ("tabular",),
            "value_owner_required_data_modalities": ("panel", "tabular"),
        }
    }
    assert advisor_module._required_modalities(candidate={"id": "other"}, problem=problem) == (
        "tabular",
        "panel",
    )
    problem["runtime_hints"]["value_owner_required_data_modalities"] = ["panel", None]
    with pytest.raises(ValueError, match="value_method_required_data_modalities_invalid"):
        advisor_module._required_modalities(candidate={}, problem=problem)


def test_receipt_distinguishes_scalar_score_from_fqn_tie() -> None:
    """Same truthfulness: the actual next differing rank key explains the loser."""
    registry = MethodRegistry.get_instance()
    catalog = _catalog_with_real_entries(
        registry,
        "bayesian.gp.gp_regression@1.0.0",
        "econometrics.panel.event_study@1.0.0",
    )
    entries = [
        entry.model_copy(
            update={
                "truthfulness_tier": "exact",
                "family": "preferred" if index == 0 else "other",
                "runnable": True,
                "disabled_reasons": [],
            }
        )
        for index, entry in enumerate(catalog.entries)
    ]
    catalog = catalog.model_copy(update={"entries": entries})
    for preferred, expected in (
        ("preferred", "advisor_score_below_selected_on_owner_data_shape"),
        (None, "advisor_fqn_tiebreak_below_selected"),
    ):
        result = advise_methods(
            catalog,
            MethodAdvisorQuery(criteria=MethodSelectionCriteria(preferred_family=preferred)),
        )
        receipt = advisor_module._build_value_method_selection_receipt(
            catalog=catalog,
            registry=registry,
            advisor_result=result,
            selection_context_hash="sha256:" + "0" * 64,
        )
        consumer = MethodSelectionReceipt.model_validate(receipt.model_dump(mode="json"))
        assert consumer.selected_method_fqn == result.score_trace[0].fqn
        assert consumer.ranked_alternatives[1].advisor_score == result.score_trace[1].advisor_score
        assert consumer.ranked_alternatives[1].loss_reasons == (expected,)
        if expected == "advisor_fqn_tiebreak_below_selected":
            assert result.score_trace[0].advisor_score == result.score_trace[1].advisor_score
            assert (
                result.score_trace[0].truthfulness_depth_score
                == result.score_trace[1].truthfulness_depth_score
            )

    limited = advise_methods(
        catalog,
        MethodAdvisorQuery(criteria=MethodSelectionCriteria(), limit=1),
    )
    limited_receipt = advisor_module._build_value_method_selection_receipt(
        catalog=catalog,
        registry=registry,
        advisor_result=limited,
        selection_context_hash="sha256:" + "0" * 64,
    )
    assert len(limited_receipt.ranked_alternatives) == 1
    assert [row.rank for row in limited_receipt.ranked_alternatives] == [1]
    assert limited_receipt.selected_method_fqn == limited.score_trace[0].fqn
    assert limited_receipt.ranked_alternatives[0].method_fqn == limited.score_trace[0].fqn
    assert limited.score_trace[1].fqn not in {
        row.method_fqn for row in limited_receipt.ranked_alternatives
    }
    assert len(limited_receipt.denominator) == 2
    assert len(limited_receipt.member_dispositions) == 2


def test_selection_receipt_keeps_top_k_omissions_eligible_and_explains_no_runnable_members(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    registry = MethodRegistry.get_instance()
    catalog = _catalog_with_real_entries(
        registry,
        "bayesian.gp.gp_regression@1.0.0",
        "econometrics.panel.event_study@1.0.0",
    )
    value_fqns = {entry.fqn for entry in catalog.entries}
    entries = [
        entry.model_copy(update={"runnable": True, "disabled_reasons": []})
        for entry in catalog.entries
    ]
    catalog = catalog.model_copy(update={"entries": entries})
    monkeypatch.setattr(advisor_module, "build_method_catalog_snapshot", lambda **_kwargs: catalog)
    build_query = advisor_module._value_method_advisor_query
    monkeypatch.setattr(
        advisor_module,
        "_value_method_advisor_query",
        lambda **kwargs: replace(build_query(**kwargs), limit=1),
    )
    result = select_value_method_for_problem(candidate={}, problem={}, registry=registry)
    receipt = MethodSelectionReceipt.model_validate(result["selection_receipt"])
    ranked_fqns = {row.method_fqn for row in receipt.ranked_alternatives}
    dispositions = {row.method_fqn: row for row in receipt.member_dispositions}
    top_k_omissions = value_fqns - ranked_fqns

    assert top_k_omissions
    assert all(dispositions[fqn].disposition == "eligible" for fqn in top_k_omissions)
    assert set(receipt.denominator) == value_fqns

    unavailable_catalog = catalog.model_copy(
        update={
            "entries": [
                entry.model_copy(
                    update={"runnable": False, "disabled_reasons": ["runtime_unavailable"]}
                )
                for entry in catalog.entries
            ]
        }
    )
    monkeypatch.setattr(
        advisor_module,
        "build_method_catalog_snapshot",
        lambda **_kwargs: unavailable_catalog,
    )
    blocked = select_value_method_for_problem(candidate={}, problem={}, registry=registry)

    assert blocked["status"] == "blocked"
    assert blocked["blockers"] == ("value_method_selection_no_runnable_method",)
    assert blocked.get("ranked_alternatives", ()) == ()
    assert "selection_receipt" not in blocked
    blocked_dispositions = {
        row["method_fqn"]: row for row in blocked["member_dispositions"]
    }
    assert set(blocked_dispositions) == value_fqns
    assert all(
        row["disposition"] == "excluded" and "method_not_runnable" in row["reasons"]
        for row in blocked_dispositions.values()
    )


def test_source_bound_singleton_and_rehashed_hidden_member_fail_closed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An actual declared intake qualifies one owner, not a truncated two-owner receipt."""
    from polisyos.core.components import DeclaredBuiltinLoader
    from polisyos.foundry.extensions import discovery
    from polisyos.foundry.extensions.registry import bootstrap_foundry_method_registry
    from polisyos.foundry.methods.selection.registry import registry_scope

    candidate = {"candidate_id": "finite-scope"}
    problem = {"problem_statement": "Estimate an outcome."}
    requested = "bayesian.gp.gp_regression@1.0.0"
    for loader, count in (("singleton_value_components", 1), ("two_value_components", 2)):
        monkeypatch.setattr(
            discovery,
            "BUILTIN_LOADER",
            DeclaredBuiltinLoader(
                target=f"tests._helpers.value_selection_fixture:{loader}",
                group=discovery.ENTRY_POINT_GROUP,
            ),
        )
        with registry_scope() as registry:
            report = bootstrap_foundry_method_registry(
                registry,
                include_builtins=True,
                include_entry_points=False,
                include_dev_scan=False,
                require_bound_discovery_manifest=True,
            )
            assert report.success
            assert report.discovery_manifest is not None and report.discovery_manifest.is_bound
            result = select_value_method_for_problem(
                candidate=candidate,
                problem=problem,
                registry=registry,
                registry_report=report,
                require_bound_discovery=True,
                requested_method_fqn=requested,
            )
            assert result["status"] == "selected", result
            receipt = MethodSelectionReceipt.model_validate(result["selection_receipt"])
            assert len(receipt.denominator) == count
            assert receipt.discovery_scope == "bound_discovery"
            assert (
                advisor_module.verify_value_method_selection_receipt(
                    receipt,
                    candidate=candidate,
                    problem=problem,
                    registry=registry,
                    registry_report=report,
                    requested_method_fqn=requested,
                )
                == receipt
            )
            if count == 1:
                automatic = select_value_method_for_problem(
                    candidate=candidate,
                    problem=problem,
                    registry=registry,
                    registry_report=report,
                    require_bound_discovery=True,
                )
                assert automatic["status"] == "selected", automatic
                assert automatic["selected_method_fqn"] == requested
                automatic_receipt = MethodSelectionReceipt.model_validate(
                    automatic["selection_receipt"]
                )
                catalog = advisor_module.build_method_catalog_snapshot(
                    registry=registry,
                    registry_report=report,
                    require_bound_discovery=True,
                )
                depth_by_fqn = {
                    entry.fqn: advisor_module._truthfulness_depth_score(entry.truthfulness_tier)
                    for entry in catalog.entries
                }
                assert all(
                    row.truthfulness_depth == depth_by_fqn[row.method_fqn]
                    for row in automatic_receipt.ranked_alternatives
                )
                advisor_module.verify_value_method_selection_receipt(
                    automatic_receipt,
                    candidate=candidate,
                    problem=problem,
                    registry=registry,
                    registry_report=report,
                )
                forged_depth = automatic_receipt.model_dump(mode="json")
                forged_depth["ranked_alternatives"][0]["truthfulness_depth"] += 1
                forged_depth.pop("content_hash")
                forged_depth["content_hash"] = (
                    advisor_module._method_selection_receipt_content_hash(forged_depth)
                )
                with pytest.raises(
                    ValueError,
                    match="value_method_selection_truthfulness_depth_mismatch",
                ):
                    advisor_module.verify_value_method_selection_receipt(
                        MethodSelectionReceipt.model_validate(forged_depth),
                        candidate=candidate,
                        problem=problem,
                        registry=registry,
                        registry_report=report,
                        replay_ranking=False,
                    )
                fictional = select_value_method_for_problem(
                    candidate=candidate,
                    problem=problem,
                    registry=registry,
                    registry_report=report,
                    require_bound_discovery=True,
                    requested_method_fqn="fictional.method@1.0.0",
                )
                assert fictional["status"] == "blocked"
                assert fictional["blockers"] == ("unsupported_method_unavailable",)
            if count == 2:
                wrong_depth = receipt.model_dump(mode="json")
                wrong_depth["ranked_alternatives"][0]["truthfulness_depth"] += 1
                wrong_depth.pop("content_hash")
                wrong_depth["content_hash"] = advisor_module._method_selection_receipt_content_hash(
                    wrong_depth
                )
                with pytest.raises(
                    ValueError, match="value_method_selection_requested_trace_mismatch"
                ):
                    advisor_module.verify_value_method_selection_receipt(
                        MethodSelectionReceipt.model_validate(wrong_depth),
                        candidate=candidate,
                        problem=problem,
                        registry=registry,
                        registry_report=report,
                        requested_method_fqn=requested,
                        replay_ranking=False,
                    )
                other_fqn = next(fqn for fqn in receipt.denominator if fqn != requested)
                bypass = receipt.model_copy(update={"selected_method_fqn": other_fqn})
                with pytest.raises(ValueError, match="value_method_selection_receipt_incoherent"):
                    advisor_module.verify_value_method_selection_receipt(
                        bypass,
                        candidate=candidate,
                        problem=problem,
                        registry=registry,
                        registry_report=report,
                        requested_method_fqn=requested,
                    )
                changed = receipt.model_dump(mode="json")
                other = next(
                    row for row in changed["member_dispositions"] if row["method_fqn"] != requested
                )
                assert other["disposition"] == "eligible"
                other.update(disposition="excluded", reasons=["invented_reason"])
                changed.pop("content_hash")
                changed["content_hash"] = advisor_module._method_selection_receipt_content_hash(
                    changed
                )
                with pytest.raises(ValueError, match="value_method_selection_disposition_mismatch"):
                    advisor_module.verify_value_method_selection_receipt(
                        MethodSelectionReceipt.model_validate(changed),
                        candidate=candidate,
                        problem=problem,
                        registry=registry,
                        registry_report=report,
                        requested_method_fqn=requested,
                    )
                payload = receipt.model_dump(mode="json")
                payload["denominator"] = [requested]
                payload["member_dispositions"] = [
                    row for row in payload["member_dispositions"] if row["method_fqn"] == requested
                ]
                payload.pop("content_hash")
                payload["content_hash"] = advisor_module._method_selection_receipt_content_hash(
                    payload
                )
                truncated = MethodSelectionReceipt.model_validate(payload)
                with pytest.raises(ValueError, match="value_method_selection_denominator_mismatch"):
                    advisor_module.verify_value_method_selection_receipt(
                        truncated,
                        candidate=candidate,
                        problem=problem,
                        registry=registry,
                        registry_report=report,
                        requested_method_fqn=requested,
                    )


def test_historical_v2_receipt_remains_byte_compatible() -> None:
    alternative = {
        "rank": 1,
        "method_fqn": "method.example",
        "method_family": "family",
        "data_modalities": [],
        "advisor_score": None,
        "selected": True,
        "loss_reasons": ["explicit_registry_request"],
    }
    payload = {
        "schema_version": "policyos.foundry.method_selection_receipt.v2",
        "selection_authority": "requested_registry_method",
        "selected_method_fqn": "method.example",
        "ranked_alternatives": [alternative],
        "denominator": ["method.example"],
        "selection_context_hash": "sha256:" + "0" * 64,
    }
    payload["content_hash"] = advisor_module._method_selection_receipt_content_hash(payload)
    assert MethodSelectionReceipt.model_validate(payload).model_dump(mode="json") == payload


def test_persisted_selection_read_does_not_replay_mutated_live_history(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """History changes cannot rewrite prior candidate basis, while current scope is rechecked."""
    from polisyos.core.components import DeclaredBuiltinLoader
    from polisyos.foundry.extensions import discovery
    from polisyos.foundry.extensions.registry import bootstrap_foundry_method_registry
    from polisyos.foundry.methods.selection.registry import registry_scope

    history = SelectionHistoryStore()
    monkeypatch.setattr(advisor_module, "get_global_selection_history", lambda: history)
    monkeypatch.setattr(
        discovery,
        "BUILTIN_LOADER",
        DeclaredBuiltinLoader(
            target="tests._helpers.value_selection_fixture:two_value_components",
            group=discovery.ENTRY_POINT_GROUP,
        ),
    )
    candidate, problem = {"candidate_id": "history-basis"}, {}
    with registry_scope() as registry:
        report = bootstrap_foundry_method_registry(
            registry,
            include_builtins=True,
            include_entry_points=False,
            include_dev_scan=False,
            require_bound_discovery_manifest=True,
        )
        selection = select_value_method_for_problem(
            candidate=candidate,
            problem=problem,
            registry=registry,
            registry_report=report,
            require_bound_discovery=True,
        )
        assert selection["status"] == "selected", selection
        receipt = MethodSelectionReceipt.model_validate(selection["selection_receipt"])
        assert len(receipt.ranked_alternatives) == 2
        advisor_module.verify_value_method_selection_receipt(
            receipt,
            candidate=candidate,
            problem=problem,
            registry=registry,
            registry_report=report,
        )
        history.record(
            MethodExecutionRecord(
                method_fqn=receipt.selected_method_fqn,
                timestamp=time.time(),
                latency_ms=1.0,
                success=False,
            )
        )
        with pytest.raises(ValueError, match="value_method_selection_recomputed_receipt_mismatch"):
            advisor_module.verify_value_method_selection_receipt(
                receipt,
                candidate=candidate,
                problem=problem,
                registry=registry,
                registry_report=report,
            )
        assert (
            advisor_module.verify_value_method_selection_receipt(
                receipt,
                candidate=candidate,
                problem=problem,
                registry=registry,
                registry_report=report,
                replay_ranking=False,
            )
            == receipt
        )

        tampered = receipt.model_dump(mode="json")
        tampered["ranked_alternatives"][1]["loss_reasons"] = ["fabricated_reason"]
        tampered.pop("content_hash")
        tampered["content_hash"] = advisor_module._method_selection_receipt_content_hash(tampered)
        with pytest.raises(ValueError, match="value_method_selection_rank_reason_mismatch"):
            advisor_module.verify_value_method_selection_receipt(
                MethodSelectionReceipt.model_validate(tampered),
                candidate=candidate,
                problem=problem,
                registry=registry,
                registry_report=report,
                replay_ranking=False,
            )

        panel_problem = {"runtime_hints": {"value_required_data_modalities": ("panel",)}}
        panel_result = select_value_method_for_problem(
            candidate=candidate,
            problem=panel_problem,
            registry=registry,
            registry_report=report,
            require_bound_discovery=True,
        )
        panel_receipt = MethodSelectionReceipt.model_validate(panel_result["selection_receipt"])
        tampered = panel_receipt.model_dump(mode="json")
        gp = next(
            row for row in tampered["member_dispositions"] if row["disposition"] == "excluded"
        )
        gp.update(disposition="eligible", reasons=[])
        tampered.pop("content_hash")
        tampered["content_hash"] = advisor_module._method_selection_receipt_content_hash(tampered)
        with pytest.raises(ValueError, match="value_method_selection_disposition_mismatch"):
            advisor_module.verify_value_method_selection_receipt(
                MethodSelectionReceipt.model_validate(tampered),
                candidate=candidate,
                problem=panel_problem,
                registry=registry,
                registry_report=report,
                replay_ranking=False,
            )


def test_bound_builtin_population_filters_before_limit_and_explains_every_exclusion(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Real owner inventory, non-value clutter and a removed hard-filter control."""
    from polisyos.foundry.extensions.registry import (
        controlled_builtin_foundry_method_registry_scope,
    )

    candidate = {"candidate_id": "case-alpha"}
    problem = {"runtime_hints": {"value_required_data_modalities": ("panel",)}}
    gp = "bayesian.gp.gp_regression@1.0.0"
    with controlled_builtin_foundry_method_registry_scope() as (registry, report):
        catalog = build_method_catalog_snapshot(
            registry=registry, registry_report=report, require_bound_discovery=True
        )
        value = {
            entry.fqn
            for entry in catalog.entries
            if advisor_module._owner_declares_value_method(entry, registry=registry)
        }
        # Keep catalog coverage independent from the receipt-derived disposition set.
        # The original >=12 overlap assertion had no catalog-derived basis: this committed
        # inventory has 60 value owners and 8 panel-eligible owners. The control below
        # separately proves that removing the hard modality filter oversubscribes top-k.
        minimum_value_owner_count = 60
        minimum_panel_eligible_count = 8
        advisor_top_k_limit = 8
        assert len(catalog.entries) - len(value) >= 20
        assert len(value) >= minimum_value_owner_count
        result = select_value_method_for_problem(
            candidate=candidate,
            problem=problem,
            registry=registry,
            registry_report=report,
            require_bound_discovery=True,
        )
        assert result["status"] == "selected", result
        receipt = MethodSelectionReceipt.model_validate(result["selection_receipt"])
        assert set(receipt.denominator) == value
        dispositions = {row.method_fqn: row for row in receipt.member_dispositions}
        assert len(dispositions) == len(value)
        eligible = {fqn for fqn, row in dispositions.items() if row.disposition == "eligible"}
        expected_eligible = {
            entry.fqn
            for entry in catalog.entries
            if entry.fqn in value and entry.runnable and "panel" in entry.data_modalities
        }
        assert len(expected_eligible) >= minimum_panel_eligible_count
        assert eligible == expected_eligible
        assert len(receipt.ranked_alternatives) == min(advisor_top_k_limit, len(eligible))
        assert receipt.selected_method_fqn in eligible
        assert dispositions[gp].disposition == "excluded"
        assert "required_data_modality_missing:panel" in dispositions[gp].reasons
        assert gp not in {row.method_fqn for row in receipt.ranked_alternatives}
        assert all(row.method_fqn in eligible for row in receipt.ranked_alternatives)
        excluded = {fqn: row for fqn, row in dispositions.items() if row.disposition == "excluded"}
        assert excluded
        assert all(row.reasons for row in excluded.values())
        assert not (set(excluded) & {row.method_fqn for row in receipt.ranked_alternatives})
        assert any("method_not_runnable" in row.reasons for row in excluded.values())

        original = advisor_module._hard_selection_rejection_reasons

        def omit_modality(entry, criteria, *, query_runnable_only=False):
            return tuple(
                reason
                for reason in original(entry, criteria, query_runnable_only=query_runnable_only)
                if not reason.startswith("required_data_modality_missing:")
            )

        monkeypatch.setattr(advisor_module, "_hard_selection_rejection_reasons", omit_modality)
        advisor_limits: list[int] = []
        original_advise = advisor_module.advise_methods

        def record_advisor_limit(catalog, query):
            advisor_limits.append(query.limit)
            return original_advise(catalog, query)

        monkeypatch.setattr(advisor_module, "advise_methods", record_advisor_limit)
        removed = select_value_method_for_problem(
            candidate=candidate,
            problem=problem,
            registry=registry,
            registry_report=report,
            require_bound_discovery=True,
        )
        assert removed["status"] == "selected", removed
        removed_rows = {row["method_fqn"]: row for row in removed["member_dispositions"]}
        removed_eligible = {
            fqn for fqn, row in removed_rows.items() if row["disposition"] == "eligible"
        }
        assert removed_rows[gp]["disposition"] == "eligible"
        assert len(removed_eligible) > advisor_top_k_limit
        assert advisor_limits == [advisor_top_k_limit]
        assert removed["selected_method_fqn"] == gp
        assert gp in {row["method_fqn"] for row in removed["ranked_alternatives"]}
        removed_receipt = MethodSelectionReceipt.model_validate(removed["selection_receipt"])
        assert len(removed_receipt.ranked_alternatives) == advisor_top_k_limit
        assert [row.rank for row in removed_receipt.ranked_alternatives] == list(
            range(1, advisor_top_k_limit + 1)
        )
        receipt_order = tuple(row.method_fqn for row in removed_receipt.ranked_alternatives)
        assert tuple(row["method_fqn"] for row in removed["ranked_alternatives"]) == receipt_order
        assert tuple(removed["score_trace"][:advisor_top_k_limit]) == receipt_order
        assert removed["selected_method_fqn"] == receipt_order[0]
        assert set(removed_receipt.denominator) == value
        assert len(removed_receipt.member_dispositions) == len(value)
        assert all(
            row.method_fqn in removed_eligible for row in removed_receipt.ranked_alternatives
        )
        top_k_omissions = removed_eligible - {
            row.method_fqn for row in removed_receipt.ranked_alternatives
        }
        assert top_k_omissions
        assert top_k_omissions <= set(removed["score_trace"])
        assert all(
            removed_rows[fqn]["disposition"] == "eligible"
            and removed_rows[fqn]["reasons"] == ()
            for fqn in top_k_omissions
        )
        verified_receipt = advisor_module.verify_value_method_selection_receipt(
            removed_receipt,
            candidate=candidate,
            problem=problem,
            registry=registry,
            registry_report=report,
        )
        assert tuple(row.method_fqn for row in verified_receipt.ranked_alternatives) == receipt_order


def test_owner_contract_gap_remains_visible_in_success_and_blocked_results(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A native value declaration with a broken catalog contract is not erased."""
    registry = MethodRegistry.get_instance()
    gp = "bayesian.gp.gp_regression@1.0.0"
    panel = "econometrics.panel.event_study@1.0.0"
    catalog = _catalog_with_real_entries(registry, gp, panel)
    broken_rows = [
        entry.model_copy(update={"capability_matrix": {}}) if entry.fqn == gp else entry
        for entry in catalog.entries
    ]
    monkeypatch.setattr(
        advisor_module,
        "build_method_catalog_snapshot",
        lambda **_kwargs: catalog.model_copy(update={"entries": broken_rows}),
    )
    result = select_value_method_for_problem(candidate={}, problem={}, registry=registry)
    assert result["status"] == "selected", result
    assert result["selected_method_fqn"] == panel
    assert set(result["denominator"]) == {gp, panel}
    gp_row = next(row for row in result["member_dispositions"] if row["method_fqn"] == gp)
    assert gp_row["disposition"] == "excluded"
    assert "value_owner_contract_unresolved" in gp_row["reasons"]
    assert gp not in {row["method_fqn"] for row in result["ranked_alternatives"]}
    blocked = select_value_method_for_problem(
        candidate={},
        problem={},
        registry=registry,
        requested_method_fqn=gp,
    )
    assert blocked["blockers"] == ("value_method_owner_contract_unresolved",)
    assert any(row["method_fqn"] == gp for row in blocked["member_dispositions"])


def test_bound_native_owner_contract_gap_is_not_erased(monkeypatch: pytest.MonkeyPatch) -> None:
    """A real declared method with an unresolved output owner is still accounted for."""
    from polisyos.core.components import DeclaredBuiltinLoader
    from polisyos.foundry.extensions import discovery
    from polisyos.foundry.extensions.registry import bootstrap_foundry_method_registry
    from polisyos.foundry.methods.selection.registry import registry_scope

    fixture_module = "tests._helpers.value_selection_fixture"
    before_discovery = sys.modules.get(fixture_module)
    loader = DeclaredBuiltinLoader(
        target=f"{fixture_module}:one_valid_one_broken_value_components",
        group=discovery.ENTRY_POINT_GROUP,
    )
    monkeypatch.setattr(discovery, "BUILTIN_LOADER", loader)
    assert sys.modules.get(fixture_module) is before_discovery

    with monkeypatch.context() as unavailable:
        unavailable.setitem(sys.modules, fixture_module, None)
        failed_discovery = discovery.discover_foundry_method_components(
            include_entry_points=False,
            include_dev_scan=False,
        )
        assert not failed_discovery.components
        assert [(error.item, error.error_type) for error in failed_discovery.errors] == [
            (loader.target, "ModuleNotFoundError")
        ]

    broken = "test.value_selection.broken_owner@1.0.0"
    with registry_scope() as registry:
        assert registry.get_entry(broken) is None
        report = bootstrap_foundry_method_registry(
            registry,
            include_builtins=True,
            include_entry_points=False,
            include_dev_scan=False,
            require_bound_discovery_manifest=True,
        )
        assert report.success and report.discovery_manifest is not None
        assert report.discovery_manifest.is_bound
        assert sys.modules.get(fixture_module) is not None
        from tests._helpers.value_selection_fixture import BrokenValueOwner

        assert registry.get(broken) is BrokenValueOwner
        selected = select_value_method_for_problem(
            candidate={},
            problem={},
            registry=registry,
            registry_report=report,
            require_bound_discovery=True,
        )
        assert selected["status"] == "selected", selected
        assert broken in selected["denominator"]
        row = next(row for row in selected["member_dispositions"] if row["method_fqn"] == broken)
        assert row["disposition"] == "excluded"
        assert "value_owner_contract_unresolved" in row["reasons"]
        blocked = select_value_method_for_problem(
            candidate={},
            problem={},
            registry=registry,
            registry_report=report,
            require_bound_discovery=True,
            requested_method_fqn=broken,
        )
        assert blocked["blockers"] == ("value_method_owner_contract_unresolved",)


def test_actual_bound_intake_unrelated_and_relevant_drift_have_distinct_effects(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Changing only non-value members preserves the decision; losing a value owner does not."""
    from polisyos.core.components import DeclaredBuiltinLoader
    from polisyos.foundry.extensions import discovery
    from polisyos.foundry.extensions.registry import (
        bootstrap_foundry_method_registry,
        controlled_builtin_foundry_method_registry_scope,
    )
    from polisyos.foundry.methods.selection.registry import registry_scope

    candidate = {"candidate_id": "same-input"}
    problem = {"runtime_hints": {"value_required_data_modalities": ("panel",)}}
    routed_method = "causal.inference.did.standard@1.0.0"
    route = advisor_module.MethodRouteConstraint(
        family="budget_flows",
        target_contract_id="foundry.causal.panel_observational_data.v1",
        allowed_method_fqns=(routed_method,),
        manifest_content_hash="sha256:" + "1" * 64,
        route_content_hashes=("sha256:" + "2" * 64,),
    )
    cases = (("econometrics.panel.event_study@1.0.0", None), (routed_method, route))
    with controlled_builtin_foundry_method_registry_scope() as (registry, report):
        originals = {}
        for requested, route_constraint in cases:
            selected = select_value_method_for_problem(
                candidate=candidate,
                problem=problem,
                registry=registry,
                registry_report=report,
                require_bound_discovery=True,
                requested_method_fqn=requested,
                route_constraint=route_constraint,
            )
            assert selected["status"] == "selected", selected
            originals[requested] = MethodSelectionReceipt.model_validate(
                selected["selection_receipt"]
            )

    for loader, expect_same in (
        ("builtins_without_unrelated_twenty", True),
        ("builtins_without_gp", False),
    ):
        monkeypatch.setattr(
            discovery,
            "BUILTIN_LOADER",
            DeclaredBuiltinLoader(
                target=f"tests._helpers.value_selection_fixture:{loader}",
                group=discovery.ENTRY_POINT_GROUP,
            ),
        )
        with registry_scope() as registry:
            report = bootstrap_foundry_method_registry(
                registry,
                include_builtins=True,
                include_entry_points=False,
                include_dev_scan=False,
                require_bound_discovery_manifest=True,
            )
            assert report.success and report.discovery_manifest is not None
            assert report.discovery_manifest.is_bound
            for requested, route_constraint in cases:
                original = originals[requested]
                result = select_value_method_for_problem(
                    candidate=candidate,
                    problem=problem,
                    registry=registry,
                    registry_report=report,
                    require_bound_discovery=True,
                    requested_method_fqn=requested,
                    route_constraint=route_constraint,
                )
                assert result["status"] == "selected", result
                current = MethodSelectionReceipt.model_validate(result["selection_receipt"])
                if expect_same:
                    assert current.content_hash == original.content_hash
                    assert (
                        advisor_module.verify_value_method_selection_receipt(
                            original,
                            candidate=candidate,
                            problem=problem,
                            registry=registry,
                            registry_report=report,
                            requested_method_fqn=requested,
                            route_constraint=route_constraint,
                        )
                        == original
                    )
                else:
                    assert current.selection_context_hash != original.selection_context_hash
                    with pytest.raises(
                        ValueError, match="value_method_selection_context_hash_mismatch"
                    ):
                        advisor_module.verify_value_method_selection_receipt(
                            original,
                            candidate=candidate,
                            problem=problem,
                            registry=registry,
                            registry_report=report,
                            requested_method_fqn=requested,
                            route_constraint=route_constraint,
                        )
