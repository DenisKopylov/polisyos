from polisyos.ir.analytics.causal_graph import CausalEdge, CausalGraphModel, GraphType
from polisyos.scientist.methods.discovery.aggregator import EvidenceWeightedAggregator
from polisyos.scientist.methods.discovery.schema import (
    ComputeFootprint,
    DiscoveryAlgorithmFamily,
    DiscoveryMethod,
    GraphHypothesis,
)
from polisyos.scientist.methods.discovery.stability import (
    BootstrapMode,
    BootstrapStabilityConfig,
    BootstrapStabilityReport,
    HypothesisStabilitySummary,
)
from polisyos.scientist.methods.discovery.utility_judge import (
    DownstreamUtilityReport,
    HypothesisUtilityScore,
)


def test_historical_utility_number_does_not_weight_current_evidence_aggregation(tmp_path) -> None:
    """A v1.1 score stays a route hint and cannot weight cross-run evidence."""
    from polisyos.core.artifacts.manifest import SchemaInfo
    from polisyos.core.artifacts.store import FileSystemCAS, PutOptions
    from polisyos.core.canon import CanonSpec
    from polisyos.core.contracts.scientist import DownstreamUtilityReportRef
    from polisyos.scientist.methods.discovery.artifact_refs import profile_bound_written_ref
    from polisyos.scientist.methods.discovery.utility_judge import (
        DOWNSTREAM_UTILITY_REPORT_SCHEMA_NAME,
        load_downstream_utility_report,
    )
    from polisyos.scientist.methods.search.artifact_minimality import ArtifactFunction

    hypotheses = [
        _hypothesis(
            hypothesis_id="historical-high",
            family=DiscoveryAlgorithmFamily.CONSTRAINT_BASED,
            method=DiscoveryMethod.PC,
            edges=[("X", "Y")],
        ),
        _hypothesis(
            hypothesis_id="historical-low",
            family=DiscoveryAlgorithmFamily.CONSTRAINT_BASED,
            method=DiscoveryMethod.FCI,
            edges=[("Y", "X")],
        ),
    ]
    payload_scores = []
    for hypothesis_id, score, rank in (
        ("historical-high", 0.99, 1),
        ("historical-low", 0.01, 2),
    ):
        score_payload = HypothesisUtilityScore(
            hypothesis_id=hypothesis_id,
            identification_status="identified",
            identifiability_score=score,
            stability_score=score,
            composite_score=score,
            rank=rank,
        ).model_dump(mode="json")
        score_payload.pop("graph_derived_assumption_status")
        score_payload.pop("graph_derived_scope_of_falsification")
        payload_scores.append(score_payload)

    store = FileSystemCAS(tmp_path / "historical-utility")
    raw_ref = store.put_json(
        {
            "schema_version": "1.1",
            "artifact_functions": [ArtifactFunction.ROUTING.value],
            "scores": payload_scores,
            "recommended_shortlist": [],
            "metadata": {},
        },
        PutOptions(
            kind="scientist.downstream_utility_report",
            media_type="application/json",
            schema=SchemaInfo(
                name=DOWNSTREAM_UTILITY_REPORT_SCHEMA_NAME,
                version="1.1",
            ),
        ),
        canon_spec=CanonSpec(forbid_floats=False),
    )
    historical_ref = DownstreamUtilityReportRef.model_validate(raw_ref.model_dump(mode="json"))
    historical = load_downstream_utility_report(
        store,
        profile_bound_written_ref(store, historical_ref),
    )

    matrix = EvidenceWeightedAggregator().aggregate(
        hypotheses,
        _stability(),
        historical,
    )

    assert historical.artifact_functions == {ArtifactFunction.ROUTING}
    assert matrix.hypothesis_weights == {"historical-high": 0.5, "historical-low": 0.5}


def _graph(edge_specs: list[tuple[str, str]]) -> CausalGraphModel:
    nodes = sorted({node for src, dst in edge_specs for node in (src, dst)})
    return CausalGraphModel(
        graph_type=GraphType.DAG,
        nodes=nodes,
        edges=[
            CausalEdge(
                src=src, dst=dst, combined_confidence=1.0, evidence_refs=[f"prov:{src}->{dst}"]
            )
            for src, dst in edge_specs
        ],
        discovery_method="unit",
    )


def _hypothesis(
    *,
    hypothesis_id: str,
    family: DiscoveryAlgorithmFamily,
    method: DiscoveryMethod,
    edges: list[tuple[str, str]],
    failure_reasons: list[str] | None = None,
) -> GraphHypothesis:
    graph = (
        _graph(edges)
        if edges
        else CausalGraphModel(
            graph_type=GraphType.DAG,
            nodes=["X", "Y"],
            edges=[],
            discovery_method="unit",
        )
    )
    return GraphHypothesis(
        hypothesis_id=hypothesis_id,
        algorithm_family=family,
        method=method,
        graph=graph,
        edge_confidence={f"{src}->{dst}": 1.0 for src, dst in edges},
        compute_footprint=ComputeFootprint(),
        failure_reasons=failure_reasons or [],
    )


def _stability(*summaries: HypothesisStabilitySummary) -> BootstrapStabilityReport:
    normalized = [
        summary.model_copy(
            update={
                "completed_resamples": 5,
                "requested_resamples": 5,
                "run_resamples": 5,
                "unusable_resamples": 0,
                "unusable_reasons": {},
            }
        )
        if summary.requested_resamples is None
        else summary
        for summary in summaries
    ]
    return BootstrapStabilityReport(
        bootstrap_mode=BootstrapMode.ROW,
        config=BootstrapStabilityConfig(n_resamples=5),
        summaries=normalized,
    )


def _utility(*scores: HypothesisUtilityScore) -> DownstreamUtilityReport:
    return DownstreamUtilityReport(scores=list(scores))


def test_aggregator_balances_families_and_ignores_failed_empty_candidate() -> None:
    hypotheses = [
        _hypothesis(
            hypothesis_id="pc_main",
            family=DiscoveryAlgorithmFamily.CONSTRAINT_BASED,
            method=DiscoveryMethod.PC,
            edges=[("X", "Y")],
        ),
        _hypothesis(
            hypothesis_id="fci_minor",
            family=DiscoveryAlgorithmFamily.CONSTRAINT_BASED,
            method=DiscoveryMethod.FCI,
            edges=[("Y", "X")],
        ),
        _hypothesis(
            hypothesis_id="dagma_main",
            family=DiscoveryAlgorithmFamily.SCORE_BASED,
            method=DiscoveryMethod.DAGMA,
            edges=[("X", "Y")],
        ),
        _hypothesis(
            hypothesis_id="ges_failed",
            family=DiscoveryAlgorithmFamily.SCORE_BASED,
            method=DiscoveryMethod.GES,
            edges=[],
            failure_reasons=["algorithm_failed:TimeoutError"],
        ),
    ]
    stability = _stability(
        HypothesisStabilitySummary(hypothesis_id="pc_main", edge_selection_frequency={"X->Y": 1.0}),
        HypothesisStabilitySummary(
            hypothesis_id="fci_minor", edge_selection_frequency={"Y->X": 1.0}
        ),
        HypothesisStabilitySummary(
            hypothesis_id="dagma_main", edge_selection_frequency={"X->Y": 1.0}
        ),
    )
    utility = _utility(
        HypothesisUtilityScore(
            hypothesis_id="pc_main",
            identification_status="identified",
            identifiability_score=1.0,
            stability_score=1.0,
            composite_score=0.90,
        ),
        HypothesisUtilityScore(
            hypothesis_id="fci_minor",
            identification_status="identified",
            identifiability_score=1.0,
            stability_score=1.0,
            composite_score=0.10,
        ),
        HypothesisUtilityScore(
            hypothesis_id="dagma_main",
            identification_status="identified",
            identifiability_score=1.0,
            stability_score=1.0,
            composite_score=0.50,
        ),
        HypothesisUtilityScore(
            hypothesis_id="ges_failed",
            identification_status="unsupported",
            identifiability_score=0.0,
            stability_score=0.0,
            composite_score=0.99,
        ),
    )

    matrix = EvidenceWeightedAggregator().aggregate(hypotheses, stability, utility)

    entry = matrix.entry_for_key("X->Y")
    assert entry is not None
    assert matrix.hypothesis_weights["dagma_main"] == 0.5
    assert matrix.hypothesis_weights["pc_main"] > matrix.hypothesis_weights["fci_minor"]
    assert "ges_failed" not in matrix.hypothesis_weights
    assert entry.presence_confidence == 1.0
    assert entry.directional_support["X->Y"] > entry.directional_support["Y->X"]
    assert entry.disputed is False


def test_aggregator_preserves_disputed_edge_when_directions_compete() -> None:
    hypotheses = [
        _hypothesis(
            hypothesis_id="pc_a",
            family=DiscoveryAlgorithmFamily.CONSTRAINT_BASED,
            method=DiscoveryMethod.PC,
            edges=[("X", "Y")],
        ),
        _hypothesis(
            hypothesis_id="dagma_b",
            family=DiscoveryAlgorithmFamily.SCORE_BASED,
            method=DiscoveryMethod.DAGMA,
            edges=[("Y", "X")],
        ),
    ]
    stability = _stability(
        HypothesisStabilitySummary(hypothesis_id="pc_a", edge_selection_frequency={"X->Y": 1.0}),
        HypothesisStabilitySummary(hypothesis_id="dagma_b", edge_selection_frequency={"Y->X": 1.0}),
    )
    utility = _utility(
        HypothesisUtilityScore(
            hypothesis_id="pc_a",
            identification_status="identified",
            identifiability_score=1.0,
            stability_score=1.0,
            composite_score=0.80,
        ),
        HypothesisUtilityScore(
            hypothesis_id="dagma_b",
            identification_status="identified",
            identifiability_score=1.0,
            stability_score=1.0,
            composite_score=0.80,
        ),
    )

    matrix = EvidenceWeightedAggregator().aggregate(hypotheses, stability, utility)

    entry = matrix.entry_for_key("Y->X")
    assert entry is not None
    assert entry.disputed is True
    assert "competing_direction_support" in entry.dispute_reasons
    assert matrix.metadata["equivalence_class_summary"]["unresolved_disputes"]


def test_aggregator_excludes_conditional_stability_when_coverage_is_incomplete() -> None:
    hypothesis = _hypothesis(
        hypothesis_id="partial",
        family=DiscoveryAlgorithmFamily.CONSTRAINT_BASED,
        method=DiscoveryMethod.PC,
        edges=[("X", "Y")],
    )
    summary = HypothesisStabilitySummary(
        hypothesis_id="partial",
        edge_selection_frequency={"X->Y": 1.0},
        mean_edge_stability=1.0,
        completed_resamples=1,
        requested_resamples=5,
        run_resamples=5,
        unusable_resamples=4,
        unusable_reasons={"run_error:RuntimeError": 4},
    )
    matrix = EvidenceWeightedAggregator().aggregate(
        [hypothesis],
        _stability(summary),
        _utility(
            HypothesisUtilityScore(
                hypothesis_id="partial",
                identification_status="identified",
                identifiability_score=1.0,
                stability_score=1.0,
                composite_score=1.0,
            )
        ),
    )

    entry = matrix.entry_for_key("X->Y")
    assert entry is not None
    assert entry.presence_confidence == 0.5
    assert entry.metadata["mean_edge_stability"] is None
    assert entry.metadata["stability_incomplete_hypothesis_ids"] == ["partial"]
    assert matrix.metadata["stability_run_coverage"]["partial"]["status"] == "incomplete"


def test_aggregator_does_not_infer_coverage_from_historical_frequency_alone() -> None:
    hypothesis = _hypothesis(
        hypothesis_id="historical",
        family=DiscoveryAlgorithmFamily.CONSTRAINT_BASED,
        method=DiscoveryMethod.PC,
        edges=[("X", "Y")],
    )
    summary = HypothesisStabilitySummary(
        hypothesis_id="historical",
        edge_selection_frequency={"X->Y": 1.0},
        mean_edge_stability=1.0,
        completed_resamples=5,
    )
    matrix = EvidenceWeightedAggregator().aggregate(
        [hypothesis],
        BootstrapStabilityReport(
            bootstrap_mode=BootstrapMode.ROW,
            config=BootstrapStabilityConfig(n_resamples=5),
            summaries=[summary],
        ),
        _utility(
            HypothesisUtilityScore(
                hypothesis_id="historical",
                identification_status="identified",
                identifiability_score=1.0,
                stability_score=1.0,
                composite_score=1.0,
            )
        ),
    )

    entry = matrix.entry_for_key("X->Y")
    assert entry is not None
    assert entry.presence_confidence == 0.5
    assert entry.metadata["mean_edge_stability"] is None
    assert entry.metadata["stability_not_established_hypothesis_ids"] == ["historical"]
    assert matrix.metadata["stability_run_coverage"]["historical"]["status"] == "not_established"
