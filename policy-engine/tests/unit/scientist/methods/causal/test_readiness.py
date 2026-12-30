from __future__ import annotations

import hashlib
from unittest.mock import patch

import pytest

from polisyos.core.artifacts import ensure_ir_artifact_store as _ensure_ir_artifact_store
from polisyos.core.artifacts.store import FileSystemCAS
from polisyos.core.governance.passes.base import PassContext
from polisyos.core.governance.profiles import ValidationProfile
from polisyos.foundry.methods.catalog.causal.id_engine import IdentificationStatus
from polisyos.ir.analytics.abstraction import AbstractionCertificate, AbstractionPreservationType
from polisyos.ir.analytics.causal_graph import (
    CausalEdge,
    CausalGraphModel,
    GraphType,
)
from polisyos.ir.analytics.privacy_transportability import (
    DistortionToleranceMap,
    DPGraphSourceKind,
    DPMechanismScope,
    DPUtilityManifest,
    PrivacyObservedMode,
    PrivateFactorBound,
    PrivateFactorMetric,
    ValidityPredicate,
    ValidityPredicateKind,
    load_privacy_aware_transport_certificate,
)
from polisyos.ir.analytics.strategic import (
    FiniteStrategicPayoffTable,
    StrategicFallbackMode,
    StrategicSCM,
    load_strategic_response_bundle,
)
from polisyos.ir.analytics.transportability import (
    SNodeOrigin,
    TransportabilityStatus,
    TransportMode,
    load_transportability_result,
)
from polisyos.ir.observation.bundles import (
    CounterfactualCheckBundle,
    InterferenceLossSpecBundle,
    ProxyIdentificationBundle,
    StrategicResponseSpecsBundle,
    TransportabilityCheckBundle,
)
from polisyos.ir.observation.causal_readiness import (
    CausalReadinessBundle,
    load_causal_readiness_bundle,
    persist_causal_readiness_bundle,
)
from polisyos.ir.registry.refs import (
    ArtifactRefModel,
    CausalReadinessBundleRef,
    FiniteStateAbstractionMapRef,
    PrivacyAwareTransportCertificateRef,
    StrategicResponseBundleRef,
    TransportabilityResultRef,
)
from polisyos.scientist.governance.passes.strategic_response_pass import StrategicResponsePass
from polisyos.scientist.methods.causal.readiness import (
    CounterfactualQueryRunner,
    ProxyIdentificationRunner,
    StrategicResponseRunner,
    TransportabilityChecker,
    build_interference_readiness_entries,
)
from polisyos.scientist.orchestration.kernel.budgets import ComputeBudget


def _artifact_ref(seed: str, *, kind: str) -> ArtifactRefModel:
    return ArtifactRefModel.model_validate(
        {
            "artifact_id": f"sha256:{hashlib.sha256(seed.encode('utf-8')).hexdigest()}",
            "kind": kind,
            "media_type": "application/json",
        }
    )


def _proxy_graph(*, invalid: bool = False) -> CausalGraphModel:
    edges = [
        CausalEdge(src="C", dst="X"),
        CausalEdge(src="C", dst="Y"),
        CausalEdge(src="C", dst="C_star"),
        CausalEdge(src="X", dst="Y"),
    ]
    if invalid:
        edges.append(CausalEdge(src="C_star", dst="Y"))
    return CausalGraphModel(
        graph_type=GraphType.DAG,
        nodes=["X", "Y", "C", "C_star"],
        edges=edges,
    )


def _simple_graph() -> CausalGraphModel:
    return CausalGraphModel(
        graph_type=GraphType.DAG,
        nodes=["X", "Y"],
        edges=[CausalEdge(src="X", dst="Y")],
    )


def _strategic_contract() -> StrategicSCM:
    return StrategicSCM(
        base_graph_ref=_artifact_ref("graph", kind="ir.causal_graph_model"),
        strategic_agents=("leader", "follower"),
        utility_refs={
            "leader": _artifact_ref("leader-payoff", kind="ir.strategic_payoff_table"),
            "follower": _artifact_ref("follower-payoff", kind="ir.strategic_payoff_table"),
        },
        policy_rule_ref=_artifact_ref("policy", kind="ir.policy_recommendation"),
        equilibrium_concept="stackelberg",
        compute_budget=ComputeBudget(max_llm_calls=0.0, max_sim_runs=16.0, max_wall_time_s=30.0),
    )


def _dp_manifest(
    *,
    error_bound: float = 0.02,
    max_factor_error: float = 0.03,
    privacy_mismatch_variables: tuple[str, ...] = (),
    fallback_queries: tuple[dict[str, object], ...] = (),
) -> DPUtilityManifest:
    return DPUtilityManifest(
        manifest_id="transport_dp_manifest",
        query_id="transport_readiness",
        source_domains=("source_a",),
        target_domain="target_t",
        dp_scope=(
            DPMechanismScope(
                domain_id="source_a",
                mechanism_id="laplace_source",
                mechanism_family="laplace",
                privacy_model="central",
                epsilon=2.0,
                released_statistics=("P_s(Y|do(X))",),
                public_channel_spec={"query_class": "laplace_histogram_v1"},
            ),
            DPMechanismScope(
                domain_id="target_t",
                mechanism_id="gaussian_target",
                mechanism_family="gaussian",
                privacy_model="central",
                epsilon=3.0,
                delta=1e-6,
                released_statistics=("P_t(Z)",),
                public_channel_spec={"query_class": "gaussian_histogram_v1"},
            ),
        ),
        private_factor_bounds=(
            PrivateFactorBound(
                factor_id="source_kernel",
                factor_expression="P_s(Y|do(X))",
                domain_id="source_a",
                metric=PrivateFactorMetric.LINF,
                error_bound=error_bound,
                confidence_level=0.95,
                estimator_kind="debias_laplace_histogram",
            ),
        ),
        validity_predicates=(
            ValidityPredicate(
                predicate_id="formula_error",
                predicate_kind=ValidityPredicateKind.FORMULA_ERROR,
                expression="eta_source <= 0.03",
                margin=0.03,
                sensitivity_by_factor={"source_kernel": 1.0},
            ),
        ),
        distortion_tolerance_map=DistortionToleranceMap(
            query_id="transport_readiness",
            factor_ids=("source_kernel",),
            factor_metrics={"source_kernel": PrivateFactorMetric.LINF},
            factor_error_bounds={"source_kernel": max_factor_error},
            predicate_margins={"formula_error": 0.03},
            sensitivity_matrix={"formula_error": {"source_kernel": 1.0}},
            utility_maps={
                "source_a": {"mechanism_to_error_contract": "laplace_histogram_v1"},
                "target_t": {"mechanism_to_error_contract": "gaussian_histogram_v1"},
            },
        ),
        privacy_mismatch_variables=privacy_mismatch_variables,
        graph_source_kind=DPGraphSourceKind.FIXED_EX_ANTE,
        graph_uncertainty_accounted=True,
        fallback_queries=fallback_queries,
    )


def _payoff_tables() -> dict[str, FiniteStrategicPayoffTable]:
    action_spaces = {
        "leader": ("low", "high"),
        "follower": ("stay", "switch"),
    }
    return {
        "leader": FiniteStrategicPayoffTable(
            agent="leader",
            strategic_agents=("leader", "follower"),
            action_spaces=action_spaces,
            payoffs={
                "leader=low|follower=stay": 1.0,
                "leader=low|follower=switch": 0.0,
                "leader=high|follower=stay": 2.0,
                "leader=high|follower=switch": 3.0,
            },
        ),
        "follower": FiniteStrategicPayoffTable(
            agent="follower",
            strategic_agents=("leader", "follower"),
            action_spaces=action_spaces,
            payoffs={
                "leader=low|follower=stay": 2.0,
                "leader=low|follower=switch": 1.0,
                "leader=high|follower=stay": 0.0,
                "leader=high|follower=switch": 3.0,
            },
        ),
    }


def _payoff_tables_for_action_spaces(
    leader_actions: tuple[str, ...], follower_actions: tuple[str, ...]
) -> dict[str, FiniteStrategicPayoffTable]:
    action_spaces = {"leader": leader_actions, "follower": follower_actions}
    leader_payoffs = {
        f"leader={leader_action}|follower={follower_action}": float(i + j)
        for i, leader_action in enumerate(leader_actions)
        for j, follower_action in enumerate(follower_actions)
    }
    follower_payoffs = {
        f"leader={leader_action}|follower={follower_action}": float((2 * i) - j)
        for i, leader_action in enumerate(leader_actions)
        for j, follower_action in enumerate(follower_actions)
    }
    return {
        "leader": FiniteStrategicPayoffTable(
            agent="leader",
            strategic_agents=("leader", "follower"),
            action_spaces=action_spaces,
            payoffs=leader_payoffs,
        ),
        "follower": FiniteStrategicPayoffTable(
            agent="follower",
            strategic_agents=("leader", "follower"),
            action_spaces=action_spaces,
            payoffs=follower_payoffs,
        ),
    }


def _exact_abstraction_certificate() -> AbstractionCertificate:
    return AbstractionCertificate(
        micro_graph_ref=_artifact_ref("micro-graph", kind="ir.causal_graph_model"),
        macro_graph_ref=_artifact_ref("macro-graph", kind="ir.causal_graph_model"),
        abstraction_map_ref=FiniteStateAbstractionMapRef.model_validate(
            {
                "artifact_id": _artifact_ref(
                    "abstraction-map", kind="ir.finite_state_abstraction_map"
                ).artifact_id,
                "kind": "ir.finite_state_abstraction_map",
                "media_type": "application/json",
            }
        ),
        preservation_type=AbstractionPreservationType.EXACT,
        preserved_queries=("observational", "interventional"),
    )


def test_proxy_identification_runner_returns_identified_and_oracle_needed() -> None:
    bundle = ProxyIdentificationBundle(
        contract_target={
            "contract_id": "foundry.causal.proxy_measurement_data.v1",
            "contract_fqn": "polisyos.foundry.methods.catalog.causal.protocols.ProxyMeasurementData",
        },
        proxy_channels=[
            {
                "family": "labor_market",
                "proxy_variable": "C_star",
                "latent_variable": "C",
                "treatment_variable": "X",
                "outcome_variable": "Y",
                "target_contract": {
                    "contract_id": "foundry.causal.proxy_measurement_data.v1",
                    "contract_fqn": "polisyos.foundry.methods.catalog.causal.protocols.ProxyMeasurementData",
                },
            }
        ],
    )
    valid = ProxyIdentificationRunner(graph=_proxy_graph()).run(
        bundle,
        measurement_models={"labor_market": "known"},
    )
    invalid = ProxyIdentificationRunner(graph=_proxy_graph(invalid=True)).run(
        bundle,
        measurement_models={"labor_market": "known"},
    )

    assert valid[0].status == "identified"
    assert valid[0].estimand_ast is not None
    assert invalid[0].status == "oracle_needed"
    assert invalid[0].normalized_reason is not None


def test_transportability_checker_short_circuits_same_regime_and_persists_cross_regime(
    tmp_path,
) -> None:
    store = FileSystemCAS(tmp_path)
    checker = TransportabilityChecker(graph=_simple_graph(), store=store)
    bundle = TransportabilityCheckBundle(
        checks=[
            {
                "check_id": "same_regime",
                "family": "budget_flows",
                "treatment": "X",
                "outcome": "Y",
                "source_regime_id": "r1",
                "target_regime_id": "r1",
                "source_context": {"context_id": "UA"},
                "target_context": {"context_id": "UA"},
            },
            {
                "check_id": "cross_regime",
                "family": "procurement_flows",
                "treatment": "X",
                "outcome": "Y",
                "source_regime_id": "r1",
                "target_regime_id": "r2",
                "explicit_s_nodes": [
                    {
                        "target_variable": "Y",
                        "context_dimension": "procurement_regime",
                        "source_value": 0.0,
                        "target_value": 1.0,
                        "delta": 1.0,
                        "severity": "high",
                    }
                ],
            },
        ]
    )

    entries = checker.run(bundle)

    assert entries[0].status == "identified"
    assert entries[0].cross_regime is False
    assert entries[0].result_ref is not None
    assert entries[1].cross_regime is True
    assert entries[1].status in {"identified", "blocked"}
    assert entries[1].result_ref is not None


@pytest.mark.parametrize("pre_adapted", [False, True], ids=["raw-core", "already-adapted-ir"])
def test_transportability_checker_applies_privacy_bounds_gate_and_persists_certificate(
    tmp_path, pre_adapted: bool
) -> None:
    core_store = FileSystemCAS(tmp_path)
    store = _ensure_ir_artifact_store(core_store) if pre_adapted else core_store
    checker = TransportabilityChecker(graph=_simple_graph(), store=store)
    assert checker.store is store
    bundle = TransportabilityCheckBundle(
        checks=[
            {
                "check_id": "privacy_bounds",
                "family": "budget_flows",
                "treatment": "X",
                "outcome": "Y",
                "source_regime_id": "r1",
                "target_regime_id": "r1",
                "source_context": {"context_id": "UA"},
                "target_context": {"context_id": "UA"},
                "dp_utility_manifest": _dp_manifest(
                    error_bound=0.08,
                    max_factor_error=0.03,
                    fallback_queries=(
                        {
                            "query": "P_t(Y)",
                            "mode": "descriptive_interval",
                        },
                    ),
                ).model_dump(mode="json"),
            }
        ]
    )

    entries = checker.run(bundle)
    assert checker.store is store
    fresh_reader = _ensure_ir_artifact_store(FileSystemCAS(tmp_path))
    result_ref = TransportabilityResultRef.model_validate(
        entries[0].result_ref.model_dump(mode="json")
    )
    result = load_transportability_result(fresh_reader, result_ref)
    privacy_ref = PrivacyAwareTransportCertificateRef.model_validate(
        result.metadata["privacy_certificate_ref"]
    )
    certificate = load_privacy_aware_transport_certificate(fresh_reader, privacy_ref)

    assert entries[0].status == "partially_identified"
    assert result.status is TransportabilityStatus.PARTIALLY_IDENTIFIED
    assert result.transport_mode is TransportMode.BOUNDS_ONLY
    assert result.metadata["privacy_observed_mode"] == "bounds_only"
    assert "tolerance_exceeded:source_kernel" in result.metadata["privacy_blocking_reasons"]
    assert certificate.privacy_observed_mode is PrivacyObservedMode.BOUNDS_ONLY
    for artifact_ref in (result_ref, privacy_ref):
        manifest = fresh_reader.get_manifest(artifact_ref)
        assert manifest.canon is not None
        assert manifest.canon.forbid_floats is False
        exact_bytes = fresh_reader.get_bytes(artifact_ref)
        assert hashlib.sha256(exact_bytes).hexdigest() == artifact_ref.artifact_id.hex
        assert core_store.get_bytes(artifact_ref.artifact_id) == exact_bytes


def test_transportability_checker_none_bundle_leaves_store_unchanged(tmp_path) -> None:
    core_store = FileSystemCAS(tmp_path)
    checker = TransportabilityChecker(graph=_simple_graph(), store=core_store)

    assert checker.store is core_store
    assert checker.run(None) == []
    assert checker.store is core_store
    assert core_store.iter_artifact_ids() == []


def test_transportability_checker_marks_privacy_mismatch_as_privacy_s_node(tmp_path) -> None:
    store = FileSystemCAS(tmp_path)
    checker = TransportabilityChecker(graph=_simple_graph(), store=store)
    bundle = TransportabilityCheckBundle(
        checks=[
            {
                "check_id": "privacy_mismatch",
                "family": "budget_flows",
                "treatment": "X",
                "outcome": "Y",
                "source_regime_id": "r1",
                "target_regime_id": "r1",
                "source_context": {"context_id": "UA"},
                "target_context": {"context_id": "UA"},
                "dp_utility_manifest": _dp_manifest(
                    privacy_mismatch_variables=("Y",),
                ).model_dump(mode="json"),
            }
        ]
    )
    captured: dict[str, object] = {}

    class _FakeResult:
        status = IdentificationStatus.IDENTIFIED
        algorithm_version = "fake_transport"
        trace = ["privacy_s_node_seen"]
        estimand_ast = None
        hedge_certificate = None

    def _fake_tr_algorithm(*, treatment, outcome, selection_diagram):
        captured["variables"] = [node.target_variable for node in selection_diagram.s_nodes]
        captured["origins"] = [node.origin for node in selection_diagram.s_nodes]
        return _FakeResult()

    with patch(
        "polisyos.scientist.methods.causal.readiness.tr_algorithm",
        side_effect=_fake_tr_algorithm,
    ):
        entries = checker.run(bundle)

    assert entries[0].cross_regime is True
    assert captured["variables"] == ["Y"]
    assert captured["origins"] == [SNodeOrigin.PRIVACY]


def test_strategic_response_runner_returns_performative_shift(tmp_path) -> None:
    store = FileSystemCAS(tmp_path)
    causal_component_ref = _artifact_ref("causal", kind="ir.causal_effect_report")
    bundle = StrategicResponseSpecsBundle(
        expectations=[
            {
                "intervention_kind": "procurement_threshold_change",
                "channels": ["procurement_channel"],
            }
        ]
    )
    runner = StrategicResponseRunner(
        store=store,
        causal_component_ref=causal_component_ref,
        run_metadata={"run_id": "R_test"},
    )

    entries = runner.run(
        bundle,
        channel_payloads={
            "procurement_channel": {
                "baseline_policy_value": 5.0,
                "strategic_scm": _strategic_contract().model_dump(mode="json"),
                "strategic_payoff_tables": {
                    key: table.model_dump(mode="json") for key, table in _payoff_tables().items()
                },
            }
        },
    )

    assert len(entries) == 1
    assert entries[0].status == "ready"
    assert entries[0].fallback_mode == StrategicFallbackMode.EXACT_EQUILIBRIUM.value
    assert entries[0].performative_shift == 3.0
    assert entries[0].strategic_response_bundle_ref is not None
    assert entries[0].summary["metadata"]["run_id"] == "R_test"


def test_strategic_response_runner_blocks_macro_transfer_and_keeps_diagnostics(tmp_path) -> None:
    store = FileSystemCAS(tmp_path)
    causal_component_ref = _artifact_ref("causal", kind="ir.causal_effect_report")
    bundle = StrategicResponseSpecsBundle(
        expectations=[
            {
                "intervention_kind": "procurement_threshold_change",
                "channels": ["procurement_channel"],
            }
        ]
    )
    runner = StrategicResponseRunner(
        store=store,
        causal_component_ref=causal_component_ref,
        run_metadata={"run_id": "R_macro_transfer"},
    )
    macro_certificate = _exact_abstraction_certificate()
    entries = runner.run(
        bundle,
        channel_payloads={
            "procurement_channel": {
                "baseline_policy_value": 1.0,
                "strategic_scm": _strategic_contract()
                .model_copy(
                    update={
                        "compute_budget": ComputeBudget(
                            max_llm_calls=0.0,
                            max_sim_runs=4.0,
                            max_wall_time_s=30.0,
                        )
                    }
                )
                .model_dump(mode="json"),
                "strategic_payoff_tables": {
                    key: table.model_dump(mode="json")
                    for key, table in _payoff_tables_for_action_spaces(
                        ("micro_low", "micro_mid", "micro_high"),
                        ("micro_stay", "micro_switch", "micro_exit"),
                    ).items()
                },
                "macro_strategic_payoff_tables": {
                    key: table.model_dump(mode="json")
                    for key, table in _payoff_tables_for_action_spaces(
                        ("macro_low", "macro_high"), ("stay", "switch")
                    ).items()
                },
                "abstraction_certificate": macro_certificate.model_dump(mode="json"),
            }
        },
    )

    readiness_ref = persist_causal_readiness_bundle(
        _ensure_ir_artifact_store(store),
        CausalReadinessBundle(
            schema_version=CausalReadinessBundle.SCHEMA_VERSION,
            strategic_results=entries,
            metadata={"run_id": "R_macro_transfer"},
        ),
    )
    persisted_readiness = load_causal_readiness_bundle(
        _ensure_ir_artifact_store(FileSystemCAS(tmp_path)),
        CausalReadinessBundleRef.model_validate(readiness_ref.model_dump(mode="json")),
    )
    assert len(persisted_readiness.strategic_results) == 1
    entry = persisted_readiness.strategic_results[0]
    assert entry.status == "blocked"
    assert entry.fallback_mode == StrategicFallbackMode.MACRO_ABSTRACTED.value
    assert entry.blocked_reason == "macro_game_transfer_proof_not_established"
    assert entry.performative_shift is None
    assert entry.strategic_response_bundle_ref is not None
    assert entry.summary["game_transfer_proof_status"] == "not_established"
    assert entry.summary["readiness_blocked_reason"] == entry.blocked_reason
    assert entry.summary["metadata"] == {}
    macro_diagnostic = entry.summary["macro_game_diagnostic"]
    assert macro_diagnostic["selected_equilibrium"]
    assert macro_diagnostic["post_adaptation_policy_value"] is not None
    assert macro_diagnostic["performative_shift"] is not None

    response_ref = StrategicResponseBundleRef.model_validate(
        entry.strategic_response_bundle_ref.model_dump(mode="json")
    )
    persisted_response = load_strategic_response_bundle(
        _ensure_ir_artifact_store(FileSystemCAS(tmp_path)), response_ref
    )
    assert persisted_response.fallback_mode is StrategicFallbackMode.MACRO_ABSTRACTED
    assert persisted_response.blocked_reason is None
    assert persisted_response.metadata["abstraction_transfer_status"] == "not_established"

    issues = StrategicResponsePass().validate(
        PassContext(
            ir=None,
            state={
                "artifacts_index": {
                    "strategic_response_bundle_ref": response_ref.model_dump(mode="json")
                },
                "_store": store,
            },
            registry_bundle=None,
            profile=ValidationProfile.mvp(),
            run_id="R_macro_transfer",
        )
    )
    assert "STRATEGIC_DECOMPOSITION_BLOCKED" in {issue.code for issue in issues}


def test_counterfactual_query_runner_reports_identified_and_blocked() -> None:
    bundle = CounterfactualCheckBundle(
        queries=[
            {
                "query_id": "identified",
                "family": "budget_flows",
                "query": {
                    "outcome": "Y",
                    "intervention": {"X": 1.0},
                },
            },
            {
                "query_id": "blocked",
                "family": "budget_flows",
                "query": {
                    "outcome": "Y",
                    "intervention": {"X": 1.0},
                    "evidence": {"X": 0.0},
                },
            },
        ]
    )

    entries = CounterfactualQueryRunner(graph=_simple_graph()).run(bundle)

    assert entries[0].status == "identified"
    assert entries[0].estimand_ast is not None
    assert entries[1].status != "identified"
    assert entries[1].normalized_reason is not None


def test_build_interference_readiness_entries_marks_areal_specs_not_ready_without_declarations() -> (
    None
):
    entries = build_interference_readiness_entries(
        InterferenceLossSpecBundle(
            specs=[
                {
                    "spec_id": "spatial_spillover",
                    "family": "procurement_flows",
                    "graph_layer": "procurement",
                    "predicted_metric_path": "metrics.procurement_spillover",
                    "observed_spillover": [0.2, 0.4],
                    "adjacency": [[0.0, 1.0], [1.0, 0.0]],
                    "areal_support": True,
                }
            ]
        )
    )

    assert len(entries) == 1
    assert entries[0].ready is False
    assert entries[0].supports_areal_interference is True
    assert entries[0].maup_scale_declared is False
    assert entries[0].interference_topology_ready is False
    assert entries[0].zoning_sensitivity_ready is False
    assert entries[0].aggregation_rule_consistent is False
    assert entries[0].measurement_error_bounded is False
    assert "maup_scale_undeclared" in entries[0].notes
    assert "candidate_partitions_missing" in entries[0].notes


def test_build_interference_readiness_entries_marks_areal_specs_ready_when_declared() -> None:
    entries = build_interference_readiness_entries(
        InterferenceLossSpecBundle(
            specs=[
                {
                    "spec_id": "spatial_spillover",
                    "family": "procurement_flows",
                    "graph_layer": "procurement",
                    "predicted_metric_path": "metrics.procurement_spillover",
                    "observed_spillover": [0.2, 0.4],
                    "adjacency": [[0.0, 1.0], [1.0, 0.0]],
                    "areal_support": True,
                    "scale_id": "municipality",
                    "zoning_id": "admin_v1",
                    "aggregation_rule": "population_weighted_mean",
                    "weight_spec": "queen_v1",
                    "candidate_partition_ids": ["admin_v1", "hex_3x3"],
                    "measurement_error_bounded": True,
                }
            ]
        )
    )

    assert len(entries) == 1
    assert entries[0].ready is True
    assert entries[0].maup_scale_declared is True
    assert entries[0].interference_topology_ready is True
    assert entries[0].zoning_sensitivity_ready is True
    assert entries[0].aggregation_rule_consistent is True
    assert entries[0].measurement_error_bounded is True
    assert entries[0].metadata["scale_id"] == "municipality"
    assert entries[0].metadata["candidate_partition_ids"] == ["admin_v1", "hex_3x3"]
