from __future__ import annotations

import importlib.util
import logging
from datetime import date

import pytest

from polisyos.core.artifacts import (
    ensure_ir_artifact_store as _ensure_ir_artifact_store,
)
from polisyos.core.artifacts import (
    input_ref_from_artifact_ref,
    profile_bound_ref,
)
from polisyos.core.artifacts.manifest import ArtifactRef as CoreArtifactRef
from polisyos.core.artifacts.store import FileSystemCAS
from polisyos.core.registry import build_default_registry_bundle
from polisyos.core.run.context import RunContext
from polisyos.data_forge.domains.catalog.knowledge.proxy_resolver import ProxyCandidate, ProxyChain
from polisyos.data_forge.domains.catalog.knowledge.types import PStarZResult
from polisyos.data_forge.read_api.legal import (
    LegalCitationTarget,
    LegalSourceScope,
    read_legal_source_relation,
)
from polisyos.fabric.docs import SourceHolder, SourceRecipient
from polisyos.foundry.methods.catalog.causal.capabilities import build_causal_capability_contract
from polisyos.foundry.methods.catalog.causal.transport_check import CheckTransportability
from polisyos.ir.analytics.causal import (
    CausalEffectReport,
    CausalMethod,
    EstimationStatus,
    load_causal_effect_report,
    persist_causal_effect_report,
)
from polisyos.ir.analytics.causal_capabilities import CausalBackendId, CausalCapabilityContract
from polisyos.ir.analytics.causal_ensemble import (
    CausalModelEnsemble,
    EnsembleMember,
    persist_causal_model_ensemble,
)
from polisyos.ir.analytics.causal_graph import (
    CausalEdge,
    CausalGraphModel,
    GraphType,
    load_causal_graph_model,
    persist_causal_graph_model,
)
from polisyos.ir.analytics.context import ContextProfile, IncomeLevel
from polisyos.ir.analytics.privacy_transportability import (
    PrivacyAwareTransportCertificate,
    PrivacyObservedMode,
    load_privacy_aware_transport_certificate,
)
from polisyos.ir.analytics.transportability import (
    StratificationVariable,
    TransportabilityResult,
    TransportabilityStatus,
    TransportFormula,
    TransportMode,
    build_selection_diagram,
    load_transportability_result,
)
from polisyos.ir.registry.refs import PrivacyAwareTransportCertificateRef
from polisyos.lex.legal_evaluation.transport_constraints import (
    ConstraintSeverity,
    LegalConstraint,
    LegalConstraintSet,
)
from polisyos.scientist.nodes.builtins.causal.resolve_transport import (
    RunTransportabilityNode,
    TransportabilityResolutionLoop,
    _run_transport_solver,
)
from polisyos.scientist.nodes.builtins.causal.transport_resolution_inputs import (
    InvalidTransportInput,
    _resolve_allow_degraded_transport,
    _resolve_causal_graph,
    _resolve_transport_solver_mode,
)
from polisyos.scientist.nodes.builtins.state_keys import (
    ARTIFACT_CAUSAL_ENSEMBLE_REF,
    ARTIFACT_CAUSAL_REPORT_REF,
    ARTIFACT_RECONCILED_CAUSAL_GRAPH_REF,
    ARTIFACT_TRANSPORTABILITY_RESULT_REF,
)
from polisyos.scientist.orchestration.engine.context import ExecutionContext
from polisyos.scientist.orchestration.engine.state import ExperimentState
from tests._helpers.causal_graph_sources import persist_identity_reconciliation
from tests._helpers.legal_corpus_review import LegalCorpusSourceFixture

_Y0_INSTALLED = importlib.util.find_spec("y0") is not None


def _build_ctx(tmp_path, *, run_id: str) -> ExecutionContext:
    store = FileSystemCAS(tmp_path)
    registry_bundle = build_default_registry_bundle(store).bundle_ref
    run = RunContext.start(store=store, registry_bundle=registry_bundle, run_id=run_id)
    return ExecutionContext(store=store, run=run, logger=logging.getLogger(f"test.{run_id}"))


def _blocked_privacy_transport_certificate() -> PrivacyAwareTransportCertificate:
    return PrivacyAwareTransportCertificate(
        certificate_id="transport_node_privacy_blocked",
        query="P*(gdp_growth|do(tax_rate))",
        selection_diagram_ref="selection_diagram:test",
        latent_transport_status=TransportabilityStatus.IDENTIFIED,
        privacy_observed_mode=PrivacyObservedMode.BLOCKED,
        source_domains=("DE",),
        target_domain="DE",
        blocking_reasons=("privacy_transport_blocked",),
        assumptions=("test_privacy_gate",),
    )


def _base_report() -> CausalEffectReport:
    return CausalEffectReport(
        method=CausalMethod.DOWHY_BACKDOOR,
        status=EstimationStatus.SUCCESS,
        estimand="ATE",
        point_estimate=1.0,
        confidence_interval=(0.8, 1.2),
        inference_method="backdoor.linear_regression",
        sample_size=100,
        n_treated=50,
        n_control=50,
        pre_periods=0,
        post_periods=0,
        method_params={"treatment": "tax_rate", "outcome": "gdp_growth"},
    )


def _mediator_graph() -> CausalGraphModel:
    return CausalGraphModel(
        graph_type=GraphType.DAG,
        nodes=["tax_rate", "tax_compliance", "gdp_growth"],
        edges=[
            CausalEdge(src="tax_rate", dst="tax_compliance"),
            CausalEdge(src="tax_compliance", dst="gdp_growth"),
        ],
    )


class _MissingDatasetRegistry:
    def find_datasets_for_variable(
        self,
        canonical_var: str,
        country_code: str,
        year_range: tuple[int, int] | None = None,
    ) -> list[object]:
        del canonical_var, country_code, year_range
        return []

    def compute_p_star_z(
        self,
        canonical_var: str,
        country_code: str,
        year: int,
        *,
        condition_on: dict[str, float] | None = None,
    ) -> PStarZResult:
        del country_code, year
        return PStarZResult(
            canonical_variable=canonical_var,
            value=None,
            dataset_id=None,
            raw_variable=None,
            is_proxy=False,
            confidence=0.0,
            penalty_breakdown={"missing": 1.0},
            is_conditional=bool(condition_on),
            condition_on=condition_on or {},
        )


def test_run_transportability_node_graceful_skip_without_source_context(tmp_path) -> None:
    ctx = _build_ctx(tmp_path, run_id="R_transport_skip")
    report_ref = persist_causal_effect_report(_ensure_ir_artifact_store(ctx.store), _base_report())
    graph_ref = persist_causal_graph_model(_ensure_ir_artifact_store(ctx.store), _mediator_graph())

    state = ExperimentState(
        run_id="R_transport_skip",
        artifacts_index={
            ARTIFACT_CAUSAL_REPORT_REF: report_ref,
            ARTIFACT_RECONCILED_CAUSAL_GRAPH_REF: graph_ref,
        },
        params={"target_context": {"context_id": "UA", "income_level": "lower_middle"}},
    )

    outcome = RunTransportabilityNode().execute(ctx, state)

    assert outcome.status == "skip"
    assert "transportability_warning" in outcome.state.params


def test_run_transportability_research_profile_persists_blocking_result_without_report(
    tmp_path,
) -> None:
    ctx = _build_ctx(tmp_path, run_id="R_transport_missing_report")
    state = ExperimentState(
        run_id="R_transport_missing_report",
        params={
            "source_context": {"context_id": "EU"},
            "target_context": {"context_id": "UA"},
            "query_treatment": "credit_guarantee",
            "query_outcome": "msme_survival_rate",
        },
        execution_profile="research",
    )

    outcome = RunTransportabilityNode().execute(ctx, state)

    assert outcome.status == "ok"
    transport_ref = outcome.state.artifacts_index[ARTIFACT_TRANSPORTABILITY_RESULT_REF]
    transport_result = load_transportability_result(
        _ensure_ir_artifact_store(ctx.store), transport_ref
    )
    assert transport_result.status is TransportabilityStatus.UNSUPPORTED
    assert transport_result.transport_mode is TransportMode.NONE
    assert transport_result.unsupported_reason == "missing_causal_report"
    assert transport_result.final_confidence == 0.0
    assert transport_result.requires_expert_review is True
    assert outcome.state.params["transport_required"] is True
    assert "missing_causal_report" in outcome.state.params["transportability_warning"]


def test_run_transportability_research_profile_persists_blocking_result_without_graph(
    tmp_path,
) -> None:
    ctx = _build_ctx(tmp_path, run_id="R_transport_missing_graph")
    report_ref = persist_causal_effect_report(_ensure_ir_artifact_store(ctx.store), _base_report())
    state = ExperimentState(
        run_id="R_transport_missing_graph",
        artifacts_index={ARTIFACT_CAUSAL_REPORT_REF: report_ref},
        params={
            "source_context": {"context_id": "EU"},
            "target_context": {"context_id": "UA"},
            "query_treatment": "credit_guarantee",
            "query_outcome": "msme_survival_rate",
        },
        execution_profile="research",
    )

    outcome = RunTransportabilityNode().execute(ctx, state)

    assert outcome.status == "ok"
    transport_ref = outcome.state.artifacts_index[ARTIFACT_TRANSPORTABILITY_RESULT_REF]
    transport_result = load_transportability_result(
        _ensure_ir_artifact_store(ctx.store), transport_ref
    )
    assert transport_result.status is TransportabilityStatus.UNSUPPORTED
    assert transport_result.unsupported_reason == "missing_causal_graph"
    assert outcome.state.artifacts_index[ARTIFACT_CAUSAL_REPORT_REF] != report_ref
    updated_report = load_causal_effect_report(
        _ensure_ir_artifact_store(ctx.store),
        outcome.state.artifacts_index[ARTIFACT_CAUSAL_REPORT_REF],
    )
    assert updated_report.transport_result == transport_result


@pytest.mark.parametrize("execution_profile", ["research", "governed", "production"])
def test_run_transportability_rejects_degraded_transport_outside_dev(
    tmp_path,
    execution_profile: str,
) -> None:
    ctx = _build_ctx(tmp_path, run_id=f"R_transport_strict_{execution_profile}")
    report_ref = persist_causal_effect_report(_ensure_ir_artifact_store(ctx.store), _base_report())
    graph_ref = persist_identity_reconciliation(
        _ensure_ir_artifact_store(ctx.store), _mediator_graph()
    )
    profile = {"context_id": "DE", "income_level": "high", "institutional_quality": 0.8}
    state = ExperimentState(
        run_id=f"R_transport_strict_{execution_profile}",
        artifacts_index={
            ARTIFACT_CAUSAL_REPORT_REF: report_ref,
            ARTIFACT_RECONCILED_CAUSAL_GRAPH_REF: graph_ref,
        },
        params={
            "source_context": profile,
            "target_context": profile,
            "query_treatment": "tax_rate",
            "query_outcome": "gdp_growth",
            "allow_degraded_transport": True,
        },
        execution_profile=execution_profile,
    )

    outcome = RunTransportabilityNode().execute(ctx, state)

    assert outcome.status == "fail"
    assert outcome.error is not None
    assert outcome.error.code == "node.invalid_state"
    assert "forbidden outside the dev execution profile" in outcome.error.message


def test_resolution_loop_hard_legal_constraint_sets_infeasible(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def _fake_constraints(**kwargs):
        del kwargs
        hard = LegalConstraint(
            constraint_id="ua_tax_retroactive_ban",
            description="Retroactive policy application is prohibited.",
            jurisdiction="UA",
            legal_source="UA:legal_kg",
            severity=ConstraintSeverity.HARD,
            affects_mechanism=True,
        )
        return LegalConstraintSet(
            jurisdiction="UA",
            policy_domain="tax_policy",
            hard_constraints=[hard],
            soft_constraints=[],
            data_license_constraints=[],
            legal_dag_mappings=[],
        )

    monkeypatch.setattr(
        "polisyos.scientist.nodes.builtins.causal.resolve_transport.evaluate_transport_constraints",
        _fake_constraints,
    )

    loop = TransportabilityResolutionLoop(
        dataset_registry=_MissingDatasetRegistry(),
        legal_kg_db_path=None,
        skg_query=object(),
    )
    source = ContextProfile(context_id="DE", income_level=IncomeLevel.HIGH)
    target = ContextProfile(context_id="UA", income_level=IncomeLevel.LOWER_MIDDLE)

    result = loop.resolve(
        source_context=source,
        target_context=target,
        causal_graph=_mediator_graph(),
        query_treatment="tax_rate",
        query_outcome="gdp_growth",
        policy_spec={"domain": "tax_policy", "retroactive": True},
    )

    assert result.feasible is False
    assert result.final_confidence == 0.0
    assert result.hard_legal_constraints


@pytest.mark.skipif(
    _Y0_INSTALLED,
    reason=(
        "y0 is installed — symbolic identification succeeds; "
        "test verifies bounds fallback when unavailable"
    ),
)
def test_resolution_loop_data_gap_and_convergence(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def _no_constraints(**kwargs):
        del kwargs
        return LegalConstraintSet(
            jurisdiction="UA",
            policy_domain="tax_policy",
            hard_constraints=[],
            soft_constraints=[],
            data_license_constraints=[],
            legal_dag_mappings=[],
        )

    def _low_proxy(*args, **kwargs):
        del args, kwargs
        return ProxyChain(
            target_variable="tax_compliance",
            proxies=[
                ProxyCandidate(
                    proxy_variable="cpi_score",
                    proxy_dataset_id="TI_CPI",
                    proxy_raw_name="cpi_score",
                    base_correlation=0.4,
                    context_adjustment=0.5,
                    effective_confidence=0.2,
                    source="seed_table",
                )
            ],
            best_single_confidence=0.2,
        )

    monkeypatch.setattr(
        "polisyos.scientist.nodes.builtins.causal.resolve_transport.evaluate_transport_constraints",
        _no_constraints,
    )
    monkeypatch.setattr(
        "polisyos.scientist.nodes.builtins.causal.resolve_transport.resolve_proxy",
        _low_proxy,
    )

    loop = TransportabilityResolutionLoop(
        dataset_registry=_MissingDatasetRegistry(),
        legal_kg_db_path=None,
        skg_query=object(),
    )
    source = ContextProfile(
        context_id="DE",
        income_level=IncomeLevel.HIGH,
        institutional_quality=0.85,
    )
    target = ContextProfile(
        context_id="UA",
        income_level=IncomeLevel.LOWER_MIDDLE,
        institutional_quality=0.35,
        time_period="2020-2024",
    )

    result = loop.resolve(
        source_context=source,
        target_context=target,
        causal_graph=_mediator_graph(),
        query_treatment="tax_rate",
        query_outcome="gdp_growth",
    )

    assert result.feasible is True
    assert result.resolution_rounds <= 3
    assert result.status is TransportabilityStatus.BOUNDED_NON_IDENTIFIED
    assert result.partial_identification_result is not None
    assert (
        "Exact transport identification unavailable; emitted transport-aware bounds fallback."
        in result.warnings
    )


def test_resolution_loop_without_privacy_context_preserves_legal_source_refusal() -> None:
    loop = TransportabilityResolutionLoop(
        dataset_registry=_MissingDatasetRegistry(),
        legal_kg_db_path=None,
        skg_query=object(),
    )
    profile = ContextProfile(
        context_id="DE",
        income_level=IncomeLevel.HIGH,
        institutional_quality=0.8,
    )

    result = loop.resolve(
        source_context=profile,
        target_context=profile,
        causal_graph=_mediator_graph(),
        query_treatment="tax_rate",
        query_outcome="gdp_growth",
    )

    assert result.status is TransportabilityStatus.UNSUPPORTED
    assert result.unsupported_reason == "legal_source_relation_verification_not_established"
    assert result.metadata.get("privacy_observed_mode") is None


def test_verified_source_text_receipt_stays_narrow_and_does_not_clear_relation_gate(
    tmp_path,
) -> None:
    ctx = _build_ctx(tmp_path, run_id="R_transport_source_text_receipt_only")
    source = LegalCorpusSourceFixture(
        store=ctx.store,
        path=tmp_path / "legal-source",
        scope=LegalSourceScope(
            domain="tax_policy",
            jurisdiction="DE",
            territory="national",
            population="residents",
            purpose="transportability-analysis",
            audience="internal-review",
        ),
        holder=SourceHolder(
            issuer_id="fixture-archive", tenant_id="fixture-publisher", cell_id="archive"
        ),
        recipient=SourceRecipient(tenant_id="local-research", cell_id="review", subject="analyst"),
    )
    version = source.version(
        "tax-source",
        target=LegalCitationTarget(
            act_id="tax-act", version_id="2026", provision_id="section-1", language="en"
        ),
        level="statute",
        quote="The published tax schedule applies to recorded residents.",
        starts=date(2026, 1, 1),
        known=date(2026, 1, 1),
    )
    receipt = read_legal_source_relation(
        source.store, version.relation_ref, trust=source.trust.source_trust
    )
    assert receipt.relation_ref == version.relation_ref
    assert receipt.source_class == "controlled_fixture"
    assert receipt.source_grant_sha256.startswith("sha256:")
    assert len(receipt.source_grant_sha256.removeprefix("sha256:")) == 64
    assert receipt.authoritative_for == "selected_source_text"
    assert {"complete_legal_claim", "legal_effect", "current_law"}.issubset(receipt.may_not_use_for)

    profile = ContextProfile(
        context_id="DE", income_level=IncomeLevel.HIGH, institutional_quality=0.8
    )
    result = TransportabilityResolutionLoop(
        dataset_registry=_MissingDatasetRegistry(), legal_kg_db_path=None, skg_query=object()
    ).resolve(
        source_context=profile,
        target_context=profile,
        causal_graph=_mediator_graph(),
        query_treatment="tax_rate",
        query_outcome="gdp_growth",
        policy_spec={
            "domain": "tax_policy",
            "source_relation_receipt": receipt.model_dump(mode="json"),
        },
    )

    assert result.status is TransportabilityStatus.UNSUPPORTED
    assert result.unsupported_reason == "legal_source_relation_verification_not_established"


def test_run_transportability_node_updates_causal_report(tmp_path) -> None:
    ctx = _build_ctx(tmp_path, run_id="R_transport_ok")
    report_ref = persist_causal_effect_report(_ensure_ir_artifact_store(ctx.store), _base_report())
    graph_ref = persist_causal_graph_model(_ensure_ir_artifact_store(ctx.store), _mediator_graph())

    profile = {"context_id": "DE", "income_level": "high", "institutional_quality": 0.8}
    state = ExperimentState(
        run_id="R_transport_ok",
        artifacts_index={
            ARTIFACT_CAUSAL_REPORT_REF: report_ref,
            ARTIFACT_RECONCILED_CAUSAL_GRAPH_REF: graph_ref,
        },
        params={
            "source_context": profile,
            "target_context": profile,
            "query_treatment": "tax_rate",
            "query_outcome": "gdp_growth",
        },
    )

    outcome = RunTransportabilityNode().execute(ctx, state)

    assert outcome.status == "ok"
    assert ARTIFACT_TRANSPORTABILITY_RESULT_REF in outcome.state.artifacts_index
    transport_ref = outcome.state.artifacts_index[ARTIFACT_TRANSPORTABILITY_RESULT_REF]
    persisted_transport = load_transportability_result(
        _ensure_ir_artifact_store(ctx.store), transport_ref
    )
    assert persisted_transport.query == "P*(gdp_growth|do(tax_rate))"
    assert persisted_transport.source_context_id == "DE"
    assert persisted_transport.target_context_id == "DE"
    assert persisted_transport.metadata["legal_source_relation_refusal"] == {
        "code": "legal_source_relation_verification_not_established",
        "status": "verification_missing",
    }
    assert persisted_transport.metadata["graph_source_provenance_refusal"]["code"] == (
        "selected_causal_graph_source_comparison_failed"
    )
    assert persisted_transport.unsupported_cases == [
        "legal_source_relation_verification_not_established",
        "selected_causal_graph_source_comparison_failed",
    ]
    assert persisted_transport.id_confidence_under_pag is None
    assert persisted_transport.final_confidence == 0.0
    assert persisted_transport.feasible is False
    updated_ref = outcome.state.artifacts_index[ARTIFACT_CAUSAL_REPORT_REF]
    updated = load_causal_effect_report(_ensure_ir_artifact_store(ctx.store), updated_ref)
    assert updated.transport_result is not None
    assert updated.transport_result.status is TransportabilityStatus.UNSUPPORTED
    assert (
        updated.transport_result.unsupported_reason
        == "legal_source_relation_verification_not_established"
    )


def test_run_transportability_node_applies_store_backed_blocked_privacy_gate(tmp_path) -> None:
    ctx = _build_ctx(tmp_path, run_id="R_transport_privacy_blocked")
    report_ref = persist_causal_effect_report(_ensure_ir_artifact_store(ctx.store), _base_report())
    graph_ref = persist_identity_reconciliation(
        _ensure_ir_artifact_store(ctx.store), _mediator_graph()
    )

    profile = {"context_id": "DE", "income_level": "high", "institutional_quality": 0.8}
    state = ExperimentState(
        run_id="R_transport_privacy_blocked",
        artifacts_index={
            ARTIFACT_CAUSAL_REPORT_REF: report_ref,
            ARTIFACT_RECONCILED_CAUSAL_GRAPH_REF: graph_ref,
        },
        params={
            "source_context": profile,
            "target_context": profile,
            "query_treatment": "tax_rate",
            "query_outcome": "gdp_growth",
            "privacy_transport_certificate": _blocked_privacy_transport_certificate().model_dump(
                mode="json"
            ),
        },
    )

    outcome = RunTransportabilityNode().execute(ctx, state)

    assert outcome.status == "ok"
    transport_ref = outcome.state.artifacts_index[ARTIFACT_TRANSPORTABILITY_RESULT_REF]
    transport_result = load_transportability_result(
        _ensure_ir_artifact_store(ctx.store), transport_ref
    )
    assert transport_result.status is TransportabilityStatus.UNSUPPORTED
    assert transport_result.transport_mode is TransportMode.NONE
    assert transport_result.transport_formula is None
    assert transport_result.unsupported_reason == "privacy_transport_blocked"
    assert transport_result.metadata["privacy_observed_mode"] == "blocked"
    privacy_ref_payload = transport_result.metadata["privacy_certificate_ref"]
    assert privacy_ref_payload is not None
    privacy_ref = PrivacyAwareTransportCertificateRef.model_validate(privacy_ref_payload)
    loaded_privacy_certificate = load_privacy_aware_transport_certificate(
        _ensure_ir_artifact_store(ctx.store), privacy_ref
    )
    assert loaded_privacy_certificate.privacy_observed_mode is PrivacyObservedMode.BLOCKED
    assert loaded_privacy_certificate.blocking_reasons == ("privacy_transport_blocked",)


def test_resolved_ensemble_graph_reaches_real_solver_behind_legal_boundary(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ctx = _build_ctx(tmp_path, run_id="R_transport_ensemble_graph")
    report_ref = persist_causal_effect_report(_ensure_ir_artifact_store(ctx.store), _base_report())

    reconciled_graph_ref = persist_causal_graph_model(
        _ensure_ir_artifact_store(ctx.store),
        CausalGraphModel(
            graph_type=GraphType.DAG,
            nodes=["reconciled_X", "reconciled_Y"],
            edges=[CausalEdge(src="reconciled_X", dst="reconciled_Y")],
        ),
    )
    consensus_graph_ref = profile_bound_ref(
        _ensure_ir_artifact_store(ctx.store),
        persist_causal_graph_model(
            _ensure_ir_artifact_store(ctx.store),
            CausalGraphModel(
                graph_type=GraphType.DAG,
                nodes=["consensus_X", "consensus_Y"],
                edges=[CausalEdge(src="consensus_X", dst="consensus_Y")],
            ),
        ),
    )
    ensemble_ref = persist_causal_model_ensemble(
        _ensure_ir_artifact_store(ctx.store),
        CausalModelEnsemble(
            members=[
                EnsembleMember(
                    graph_ref=str(consensus_graph_ref.artifact_id),
                    discovery_method="pc",
                    weight=1.0,
                    bootstrap_stability=0.9,
                )
            ],
            consensus_graph_ref=str(consensus_graph_ref.artifact_id),
            edge_inclusion_frequency={"consensus_X→consensus_Y": 1.0},
        ),
        inputs=[
            input_ref_from_artifact_ref(
                CoreArtifactRef.model_validate(consensus_graph_ref.model_dump(mode="json")),
                role="consensus_graph_ref",
            )
        ],
    )

    loaded_graph_profiles: list[str | None] = []
    real_load_graph = load_causal_graph_model

    def _capture_selected_graph(store, ref):
        loaded_graph_profiles.append(ref.manifest_profile_sha256)
        return real_load_graph(store, ref)

    monkeypatch.setattr(
        "polisyos.scientist.nodes.builtins.causal.transport_resolution_inputs.load_causal_graph_model",
        _capture_selected_graph,
    )

    profile = {"context_id": "DE", "income_level": "high", "institutional_quality": 0.8}
    state = ExperimentState(
        run_id="R_transport_ensemble_graph",
        artifacts_index={
            ARTIFACT_CAUSAL_REPORT_REF: report_ref,
            ARTIFACT_RECONCILED_CAUSAL_GRAPH_REF: reconciled_graph_ref,
            ARTIFACT_CAUSAL_ENSEMBLE_REF: ensemble_ref,
        },
        params={
            "source_context": profile,
            "target_context": profile,
            "query_treatment": "tax_rate",
            "query_outcome": "gdp_growth",
        },
    )

    resolved_graph = _resolve_causal_graph(ctx, state)

    assert resolved_graph is not None
    assert resolved_graph.nodes == ["consensus_X", "consensus_Y"]
    assert loaded_graph_profiles == [consensus_graph_ref.manifest_profile_sha256]

    context = ContextProfile(context_id="DE", income_level=IncomeLevel.HIGH)
    diagram = build_selection_diagram(context, context.model_copy(deep=True), resolved_graph)
    assert not diagram.s_nodes
    # This isolated pure step checks graph-to-solver math only. The node-level
    # legal refusal is covered separately and is not overridden by this probe.
    payload = CheckTransportability.pure_step(
        {
            "selection_diagram": diagram.model_dump(mode="json"),
            "query_treatment": "consensus_X",
            "query_outcome": "consensus_Y",
        },
        {"transport_solver_mode": "auto"},
    )
    mathematical_result = TransportabilityResult.model_validate(payload["transport_result"])
    assert mathematical_result.status is TransportabilityStatus.IDENTIFIED
    assert mathematical_result.identification_engine == "simplified_legacy"


@pytest.mark.parametrize(
    "corruption", ["missing", "wrong-role", "duplicate", "id-mismatch", "fake-profile"]
)
def test_explicit_ensemble_consensus_refuses_bad_lineage_without_fallback(
    tmp_path,
    corruption: str,
) -> None:
    ctx = _build_ctx(tmp_path, run_id=f"R_transport_bad_consensus_{corruption}")
    store = _ensure_ir_artifact_store(ctx.store)
    selected_consensus = profile_bound_ref(
        store,
        persist_causal_graph_model(
            store,
            CausalGraphModel(
                graph_type=GraphType.DAG,
                nodes=["consensus_X", "consensus_Y"],
                edges=[CausalEdge(src="consensus_X", dst="consensus_Y")],
            ),
        ),
    )
    other_graph = profile_bound_ref(
        store,
        persist_causal_graph_model(
            store,
            CausalGraphModel(
                graph_type=GraphType.DAG,
                nodes=["other_X", "other_Y"],
                edges=[CausalEdge(src="other_X", dst="other_Y")],
            ),
        ),
    )
    selected_core_ref = CoreArtifactRef.model_validate(selected_consensus.model_dump(mode="json"))
    other_core_ref = CoreArtifactRef.model_validate(other_graph.model_dump(mode="json"))
    good_edge = input_ref_from_artifact_ref(selected_core_ref, role="consensus_graph_ref")
    if corruption == "missing":
        inputs = []
    elif corruption == "wrong-role":
        inputs = [input_ref_from_artifact_ref(selected_core_ref, role="member_0.graph")]
    elif corruption == "duplicate":
        inputs = [good_edge, good_edge]
    elif corruption == "id-mismatch":
        inputs = [input_ref_from_artifact_ref(other_core_ref, role="consensus_graph_ref")]
    else:
        inputs = [
            type(good_edge)(
                artifact_id=selected_core_ref.artifact_id,
                role="consensus_graph_ref",
                manifest_profile_sha256="sha256:" + "f" * 64,
            )
        ]
    ensemble_ref = persist_causal_model_ensemble(
        store,
        CausalModelEnsemble(
            members=[
                EnsembleMember(
                    graph_ref=str(selected_consensus.artifact_id),
                    discovery_method="pc",
                    weight=1.0,
                    bootstrap_stability=0.9,
                )
            ],
            consensus_graph_ref=str(selected_consensus.artifact_id),
            edge_inclusion_frequency={},
        ),
        inputs=inputs,
    )
    fallback_graph = persist_causal_graph_model(
        store,
        CausalGraphModel(
            graph_type=GraphType.DAG,
            nodes=["fallback_X", "fallback_Y"],
            edges=[CausalEdge(src="fallback_X", dst="fallback_Y")],
        ),
    )
    state = ExperimentState(
        run_id=f"R_transport_bad_consensus_{corruption}",
        artifacts_index={
            ARTIFACT_CAUSAL_ENSEMBLE_REF: ensemble_ref,
            ARTIFACT_RECONCILED_CAUSAL_GRAPH_REF: fallback_graph,
        },
    )

    with pytest.raises(InvalidTransportInput):
        _resolve_causal_graph(ctx, state)


def test_run_transportability_fails_on_explicit_consensus_without_lineage(tmp_path) -> None:
    ctx = _build_ctx(tmp_path, run_id="R_transport_missing_consensus_lineage")
    store = _ensure_ir_artifact_store(ctx.store)
    report_ref = persist_causal_effect_report(store, _base_report())
    graph_ref = profile_bound_ref(
        store,
        persist_causal_graph_model(
            store,
            CausalGraphModel(
                graph_type=GraphType.DAG,
                nodes=["consensus_X", "consensus_Y"],
                edges=[CausalEdge(src="consensus_X", dst="consensus_Y")],
            ),
        ),
    )
    ensemble_ref = persist_causal_model_ensemble(
        store,
        CausalModelEnsemble(
            members=[
                EnsembleMember(
                    graph_ref=str(graph_ref.artifact_id),
                    discovery_method="pc",
                    weight=1.0,
                    bootstrap_stability=0.9,
                )
            ],
            consensus_graph_ref=str(graph_ref.artifact_id),
            edge_inclusion_frequency={},
        ),
    )
    fallback_ref = persist_causal_graph_model(store, _mediator_graph())
    profile = {"context_id": "DE", "income_level": "high", "institutional_quality": 0.8}
    state = ExperimentState(
        run_id="R_transport_missing_consensus_lineage",
        artifacts_index={
            ARTIFACT_CAUSAL_REPORT_REF: report_ref,
            ARTIFACT_CAUSAL_ENSEMBLE_REF: ensemble_ref,
            ARTIFACT_RECONCILED_CAUSAL_GRAPH_REF: fallback_ref,
        },
        params={
            "source_context": profile,
            "target_context": profile,
            "query_treatment": "tax_rate",
            "query_outcome": "gdp_growth",
        },
    )

    outcome = RunTransportabilityNode().execute(ctx, state)

    assert outcome.status == "fail"
    assert outcome.error is not None
    assert "exactly one selected lineage edge" in outcome.error.message


def test_ensemble_without_consensus_keeps_legacy_fallback_boundary(tmp_path) -> None:
    ctx = _build_ctx(tmp_path, run_id="R_transport_legacy_no_consensus")
    store = _ensure_ir_artifact_store(ctx.store)
    fallback = persist_causal_graph_model(store, _mediator_graph())
    ensemble_ref = persist_causal_model_ensemble(
        store,
        CausalModelEnsemble(
            members=[
                EnsembleMember(
                    graph_ref=str(fallback.artifact_id),
                    discovery_method="pc",
                    weight=1.0,
                    bootstrap_stability=0.9,
                )
            ],
            consensus_graph_ref=None,
            edge_inclusion_frequency={},
        ),
    )
    state = ExperimentState(
        run_id="R_transport_legacy_no_consensus",
        artifacts_index={
            ARTIFACT_CAUSAL_ENSEMBLE_REF: ensemble_ref,
            ARTIFACT_RECONCILED_CAUSAL_GRAPH_REF: fallback,
        },
    )

    resolved = _resolve_causal_graph(ctx, state)
    assert resolved is not None
    assert resolved.nodes == _mediator_graph().nodes


def test_invalid_supplied_ensemble_ref_does_not_fall_back(tmp_path) -> None:
    ctx = _build_ctx(tmp_path, run_id="R_transport_bad_ensemble_ref")
    store = _ensure_ir_artifact_store(ctx.store)
    fallback = persist_causal_graph_model(store, _mediator_graph())
    ensemble_ref = profile_bound_ref(
        store,
        persist_causal_model_ensemble(
            store,
            CausalModelEnsemble(
                members=[
                    EnsembleMember(
                        graph_ref=str(fallback.artifact_id),
                        discovery_method="pc",
                        weight=1.0,
                        bootstrap_stability=0.9,
                    )
                ],
                consensus_graph_ref=None,
                edge_inclusion_frequency={},
            ),
        ),
    )
    invalid_ref = ensemble_ref.model_copy(update={"manifest_profile_sha256": "sha256:" + "f" * 64})
    state = ExperimentState(
        run_id="R_transport_bad_ensemble_ref",
        artifacts_index={
            ARTIFACT_CAUSAL_ENSEMBLE_REF: invalid_ref,
            ARTIFACT_RECONCILED_CAUSAL_GRAPH_REF: fallback,
        },
    )

    with pytest.raises(InvalidTransportInput):
        _resolve_causal_graph(ctx, state)


def test_run_transportability_symbolic_mode_preserves_legal_source_refusal(tmp_path) -> None:
    ctx = _build_ctx(tmp_path, run_id="R_transport_symbolic_unavailable")
    report_ref = persist_causal_effect_report(_ensure_ir_artifact_store(ctx.store), _base_report())
    graph_ref = persist_causal_graph_model(_ensure_ir_artifact_store(ctx.store), _mediator_graph())

    profile = {"context_id": "DE", "income_level": "high", "institutional_quality": 0.8}
    state = ExperimentState(
        run_id="R_transport_symbolic_unavailable",
        artifacts_index={
            ARTIFACT_CAUSAL_REPORT_REF: report_ref,
            ARTIFACT_RECONCILED_CAUSAL_GRAPH_REF: graph_ref,
        },
        params={
            "source_context": profile,
            "target_context": profile,
            "query_treatment": "tax_rate",
            "query_outcome": "gdp_growth",
            "transport_solver_mode": "symbolic",
        },
    )

    outcome = RunTransportabilityNode().execute(ctx, state)

    assert outcome.status == "ok"
    updated_ref = outcome.state.artifacts_index[ARTIFACT_CAUSAL_REPORT_REF]
    updated = load_causal_effect_report(_ensure_ir_artifact_store(ctx.store), updated_ref)
    assert updated.transport_result is not None
    assert updated.transport_result.identification_engine == "legal_source_relation_gate"
    assert (
        updated.transport_result.unsupported_reason
        == "legal_source_relation_verification_not_established"
    )
    assert outcome.state.params["transportability_identification_engine"] == (
        "legal_source_relation_gate"
    )


@pytest.mark.parametrize(
    "solver_mode",
    [
        "symbolic_r",
        "full_auto",
        "auto",
    ],
)
def test_node_forwards_solver_inputs_after_explicit_test_only_legal_boundary(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
    solver_mode: str,
) -> None:
    def _test_only_no_constraints(**kwargs):
        del kwargs
        return LegalConstraintSet(
            jurisdiction="DE",
            policy_domain="tax_policy",
            hard_constraints=[],
            soft_constraints=[],
            data_license_constraints=[],
            legal_dag_mappings=[],
        )

    # This local premise isolates node-to-solver wiring past the admission boundary;
    # the adjacent refusal tests continue to exercise the real fail-closed path.
    monkeypatch.setattr(
        "polisyos.scientist.nodes.builtins.causal.resolve_transport.evaluate_transport_constraints",
        _test_only_no_constraints,
    )
    captured: dict[str, object] = {}
    real_solver = _run_transport_solver

    def _recording_solver(**kwargs):
        captured.update(kwargs)
        return real_solver(**kwargs)

    monkeypatch.setattr(
        "polisyos.scientist.nodes.builtins.causal.resolve_transport._run_transport_solver",
        _recording_solver,
    )
    ctx = _build_ctx(tmp_path, run_id=f"R_transport_solver_mode_{solver_mode}")
    report_ref = persist_causal_effect_report(_ensure_ir_artifact_store(ctx.store), _base_report())
    graph_ref = persist_identity_reconciliation(
        _ensure_ir_artifact_store(ctx.store), _mediator_graph()
    )

    profile = {"context_id": "DE", "income_level": "high", "institutional_quality": 0.8}
    state = ExperimentState(
        run_id=f"R_transport_solver_mode_{solver_mode}",
        artifacts_index={
            ARTIFACT_CAUSAL_REPORT_REF: report_ref,
            ARTIFACT_RECONCILED_CAUSAL_GRAPH_REF: graph_ref,
        },
        params={
            "source_context": profile,
            "target_context": profile,
            "query_treatment": "tax_rate",
            "query_outcome": "gdp_growth",
            "transport_solver_mode": solver_mode,
            "allow_degraded_transport": False,
        },
    )

    assert _resolve_transport_solver_mode(state) == solver_mode
    assert _resolve_allow_degraded_transport(state) is False
    outcome = RunTransportabilityNode().execute(ctx, state)
    assert outcome.status == "ok"
    assert captured["solver_mode"] == solver_mode
    assert captured["allow_degraded_transport"] is False
    capability_contract = captured["capability_contract"]
    assert isinstance(capability_contract, CausalCapabilityContract)
    assert outcome.state.params["transportability_capability_hash"] == (
        capability_contract.dependency_fingerprint
    )
    updated_ref = outcome.state.artifacts_index[ARTIFACT_CAUSAL_REPORT_REF]
    updated = load_causal_effect_report(_ensure_ir_artifact_store(ctx.store), updated_ref)
    assert updated.transport_result is not None
    assert f"solver_mode:{solver_mode}" in updated.transport_result.identification_trace
    assert (
        f"capability_fingerprint:{capability_contract.dependency_fingerprint}"
        in updated.transport_result.identification_trace
    )
    assert "allow_degraded_transport:false" in updated.transport_result.identification_trace


@pytest.mark.parametrize("solver_mode", ["symbolic_r", "full_auto", "auto"])
def test_transport_solver_records_requested_mode_and_capability_inputs(solver_mode: str) -> None:
    context = ContextProfile(context_id="DE", income_level=IncomeLevel.HIGH)
    diagram = build_selection_diagram(context, context.model_copy(deep=True), _mediator_graph())
    capability_contract = build_causal_capability_contract()

    payload = _run_transport_solver(
        diagram=diagram,
        query_treatment="tax_rate",
        query_outcome="gdp_growth",
        solver_mode=solver_mode,
        allow_degraded_transport=False,
        capability_contract=capability_contract,
        pag_identification_policy=None,
        pag_max_dag_samples=100,
        pag_threshold=0.5,
        pag_seed=0,
        surrogate_data_profile=None,
        privacy_context=None,
    )
    result = TransportabilityResult.model_validate(payload["transport_result"])

    assert f"solver_mode:{solver_mode}" in result.identification_trace
    assert (
        f"capability_fingerprint:{capability_contract.dependency_fingerprint}"
        in result.identification_trace
    )
    assert "allow_degraded_transport:false" in result.identification_trace


def test_transport_solver_records_y0_unavailable_without_fabricating_result() -> None:
    context = ContextProfile(context_id="DE", income_level=IncomeLevel.HIGH)
    diagram = build_selection_diagram(context, context.model_copy(deep=True), _mediator_graph())
    actual_contract = build_causal_capability_contract()
    y0 = actual_contract.backend(CausalBackendId.Y0)
    assert y0 is not None
    unavailable_y0 = y0.model_copy(
        update={
            "available": False,
            "disabled_reason": "y0_unavailable",
            "supported_families": [],
        }
    )
    unavailable_contract = actual_contract.model_copy(
        update={
            "dependency_fingerprint": "controlled-y0-unavailable-test-contract",
            "backends": [
                unavailable_y0 if backend.backend_id is CausalBackendId.Y0 else backend
                for backend in actual_contract.backends
            ],
            "supported_families": [
                family for family in actual_contract.supported_families if family.value != "trso"
            ],
            "disabled_families": {
                **actual_contract.disabled_families,
                "trso": "y0_unavailable",
            },
        }
    )

    payload = _run_transport_solver(
        diagram=diagram,
        query_treatment="tax_rate",
        query_outcome="gdp_growth",
        solver_mode="symbolic_y0",
        allow_degraded_transport=False,
        capability_contract=unavailable_contract,
        pag_identification_policy=None,
        pag_max_dag_samples=100,
        pag_threshold=0.5,
        pag_seed=0,
        surrogate_data_profile=None,
        privacy_context=None,
    )
    result = TransportabilityResult.model_validate(payload["transport_result"])

    assert result.status is TransportabilityStatus.BOUNDED_NON_IDENTIFIED
    assert result.identification_engine == "bounds_only"
    assert "backend_unavailable:y0:y0_unavailable" in result.identification_trace
    assert result.partial_identification_result is not None
    assert result.partial_identification_result.method.value == "transport_bounds"
    assert "p3:manski" in result.partial_identification_result.discretization_method


def test_resolution_loop_emits_outer_search_budget_events_when_truncated(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def _no_constraints(**kwargs):
        del kwargs
        return LegalConstraintSet(
            jurisdiction="UA",
            policy_domain="tax_policy",
            hard_constraints=[],
            soft_constraints=[],
            data_license_constraints=[],
            legal_dag_mappings=[],
        )

    def _fake_solver(**kwargs):
        diagram = kwargs["diagram"]
        result = TransportabilityResult(
            query="P*(gdp_growth|do(tax_rate))",
            status=TransportabilityStatus.IDENTIFIED,
            transport_formula=TransportFormula(
                formula_str="synthetic",
                stratification_variables=["z1", "z2", "z3"],
                stratification_details=[
                    StratificationVariable(
                        name="z1",
                        role="mediator",
                        requires_conditional=False,
                    ),
                    StratificationVariable(
                        name="z2",
                        role="mediator",
                        requires_conditional=False,
                    ),
                    StratificationVariable(
                        name="z3",
                        role="mediator",
                        requires_conditional=False,
                    ),
                ],
                source_quantities=["P(Y|do(X),z1)", "P(Y|do(X),z2)", "P(Y|do(X),z3)"],
                target_quantities=["P*(z1)", "P*(z2)", "P*(z3)"],
                adjustment_type="stratification",
            ),
            final_confidence=0.8,
            source_context_id=diagram.source_context.context_id,
            target_context_id=diagram.target_context.context_id,
        )
        return {"transport_result": result.model_dump(mode="json")}

    monkeypatch.setattr(
        "polisyos.scientist.nodes.builtins.causal.resolve_transport.evaluate_transport_constraints",
        _no_constraints,
    )
    monkeypatch.setattr(
        "polisyos.scientist.nodes.builtins.causal.resolve_transport._run_transport_solver",
        _fake_solver,
    )

    loop = TransportabilityResolutionLoop(
        dataset_registry=_MissingDatasetRegistry(),
        legal_kg_db_path=None,
        skg_query=object(),
    )
    source = ContextProfile(
        context_id="DE",
        income_level=IncomeLevel.HIGH,
        institutional_quality=0.9,
    )
    target = ContextProfile(
        context_id="UA",
        income_level=IncomeLevel.LOWER_MIDDLE,
        institutional_quality=0.2,
    )
    graph = CausalGraphModel(
        graph_type=GraphType.DAG,
        nodes=["tax_rate", "gdp_growth", "z1", "z2", "z3"],
        edges=[
            CausalEdge(src="tax_rate", dst="z1"),
            CausalEdge(src="tax_rate", dst="z2"),
            CausalEdge(src="tax_rate", dst="z3"),
            CausalEdge(src="z1", dst="gdp_growth"),
            CausalEdge(src="z2", dst="gdp_growth"),
            CausalEdge(src="z3", dst="gdp_growth"),
        ],
    )

    result = loop.resolve(
        source_context=source,
        target_context=target,
        causal_graph=graph,
        query_treatment="tax_rate",
        query_outcome="gdp_growth",
    )

    assert result.outer_search_truncated is True
    assert result.search_budget_exhausted is True
    assert "outer_search_truncated" in result.search_events
    assert "search_budget_exhausted" in result.search_events


def test_resolution_loop_proxy_exclusion_violation_requires_expert_review(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def _no_constraints(**kwargs):
        del kwargs
        return LegalConstraintSet(
            jurisdiction="UA",
            policy_domain="tax_policy",
            hard_constraints=[],
            soft_constraints=[],
            data_license_constraints=[],
            legal_dag_mappings=[],
        )

    def _fake_proxy(*args, **kwargs):
        del args, kwargs
        return ProxyChain(
            target_variable="tax_compliance",
            proxies=[
                ProxyCandidate(
                    proxy_variable="proxy_direct",
                    proxy_dataset_id="PX1",
                    proxy_raw_name="proxy_direct_raw",
                    base_correlation=0.85,
                    context_adjustment=0.8,
                    effective_confidence=0.82,
                    source="seed_table",
                )
            ],
            best_single_confidence=0.82,
        )

    def _fake_solver(**kwargs):
        diagram = kwargs["diagram"]
        result = TransportabilityResult(
            query="P*(gdp_growth|do(tax_rate))",
            status=TransportabilityStatus.IDENTIFIED,
            transport_formula=TransportFormula(
                formula_str="synthetic_proxy",
                stratification_variables=["tax_compliance"],
                stratification_details=[
                    StratificationVariable(
                        name="tax_compliance",
                        role="mediator",
                        requires_conditional=False,
                    )
                ],
                source_quantities=["P(Y|do(X),tax_compliance)"],
                target_quantities=["P*(tax_compliance)"],
                adjustment_type="stratification",
            ),
            final_confidence=0.75,
            source_context_id=diagram.source_context.context_id,
            target_context_id=diagram.target_context.context_id,
        )
        return {"transport_result": result.model_dump(mode="json")}

    monkeypatch.setattr(
        "polisyos.scientist.nodes.builtins.causal.resolve_transport.evaluate_transport_constraints",
        _no_constraints,
    )
    monkeypatch.setattr(
        "polisyos.scientist.nodes.builtins.causal.resolve_transport.resolve_proxy",
        _fake_proxy,
    )
    monkeypatch.setattr(
        "polisyos.scientist.nodes.builtins.causal.resolve_transport._run_transport_solver",
        _fake_solver,
    )

    loop = TransportabilityResolutionLoop(
        dataset_registry=_MissingDatasetRegistry(),
        legal_kg_db_path=None,
        skg_query=object(),
    )
    source = ContextProfile(context_id="DE", income_level=IncomeLevel.HIGH)
    target = ContextProfile(context_id="UA", income_level=IncomeLevel.LOWER_MIDDLE)
    graph = CausalGraphModel(
        graph_type=GraphType.DAG,
        nodes=["tax_rate", "gdp_growth", "tax_compliance", "proxy_direct"],
        edges=[
            CausalEdge(src="tax_rate", dst="tax_compliance"),
            CausalEdge(src="tax_compliance", dst="gdp_growth"),
            CausalEdge(src="proxy_direct", dst="tax_compliance"),
            CausalEdge(src="proxy_direct", dst="gdp_growth"),
        ],
    )

    result = loop.resolve(
        source_context=source,
        target_context=target,
        causal_graph=graph,
        query_treatment="tax_rate",
        query_outcome="gdp_growth",
    )

    assert result.requires_expert_review is True
    assert result.expert_review_reasons
    assert "tax_compliance" in result.proxy_validity
    assert result.proxy_validity["tax_compliance"]["exclusion_check"] is False


def test_resolution_loop_without_relation_verification_refuses_before_solver() -> None:
    loop = TransportabilityResolutionLoop(
        dataset_registry=_MissingDatasetRegistry(),
        legal_kg_db_path=None,
        skg_query=object(),
    )
    source = ContextProfile(context_id="DE", income_level=IncomeLevel.HIGH)
    target = ContextProfile(context_id="UA", income_level=IncomeLevel.LOWER_MIDDLE)

    result = loop.resolve(
        source_context=source,
        target_context=target,
        causal_graph=_mediator_graph(),
        query_treatment="tax_rate",
        query_outcome="gdp_growth",
    )

    assert result.status is TransportabilityStatus.UNSUPPORTED
    assert result.identification_engine == "legal_source_relation_gate"
    assert result.unsupported_reason == "legal_source_relation_verification_not_established"
    assert result.partial_identification_result is None
