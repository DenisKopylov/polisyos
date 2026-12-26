"""Public planning run discovery blueprint runtime module API."""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

import numpy as np
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from polisyos.core.components import Capability, ComponentId, ComponentKind, ComponentMetadata
from polisyos.data_forge.read_api.academic import (
    ScholarKnowledgeStore,
    SKGQuery,
    load_academic_vector_search_selection,
)
from polisyos.foundry.methods.catalog.causal.protocols import (
    TabularCausalDiscoveryData,
    TimeSeriesCausalData,
)
from polisyos.ir.analytics.causal import CausalEffectReport
from polisyos.ir.analytics.causal_queries import CausalQuery
from polisyos.ir.analytics.context import ContextProfile
from polisyos.ir.analytics.transportability import SelectionDiagram, SNode
from polisyos.scientist.evidence.sources import normalize_evidence_sources_config
from polisyos.scientist.methods.discovery.aggregator import EvidenceWeightedAggregator
from polisyos.scientist.methods.discovery.output import (
    DiscoveryArtifactBuilder,
    DiscoveryArtifactBuildInput,
    load_discovery_artifact_bundle,
)
from polisyos.scientist.methods.discovery.portfolio import (
    GraphDiscoveryPortfolioRunner,
    PortfolioRunnerConfig,
    run_discovery_method,
)
from polisyos.scientist.methods.discovery.prior_miner import PriorMiner, PriorMinerConfig
from polisyos.scientist.methods.discovery.priors import GraphPriorBuilder
from polisyos.scientist.methods.discovery.schema import (
    ComputeFootprint,
    GraphHypothesis,
    edge_key_for_edge,
    graph_hypothesis_from_report,
)
from polisyos.scientist.methods.discovery.stability import BootstrapStabilityAnalyzer
from polisyos.scientist.methods.discovery.utility_judge import (
    DownstreamUtilityJudge,
    UtilityJudgeInput,
)
from polisyos.scientist.nodes.builtins import errors as node_errors
from polisyos.scientist.nodes.builtins.state_keys import (
    ARTIFACT_DISCOVERY_ARTIFACT_BUNDLE_REF,
    INPUT_GRAPH_PRIOR_BUNDLE_REF,
    INPUT_PRIOR_KNOWLEDGE_BUNDLE_REF,
)
from polisyos.scientist.orchestration.engine.context import ExecutionContext
from polisyos.scientist.orchestration.engine.protocol import (
    NodeError,
    NodeEvent,
    NodeOutcome,
    NodeSpec,
)
from polisyos.scientist.orchestration.engine.skg_snapshot import retain_prepared_skg_read
from polisyos.scientist.orchestration.engine.state import ExperimentState
from polisyos.scientist.orchestration.engine.state_branching import branch_state

if TYPE_CHECKING:
    from polisyos.data_forge.read_api.academic import PreparedSKGRead

_METADATA = ComponentMetadata(
    component_id=ComponentId.parse("scientist.node_run_discovery_blueprint_runtime@1.0.0"),
    kind=ComponentKind.SCIENTIST_NODE,
    abi_targets={"world_abi": "1.x"},
    display_name="Run Discovery Blueprint Runtime",
    description="Execute the blueprint-native discovery portfolio and publish GraphPriorBundle artifacts.",
    tags=["builtin", "planning", "discovery"],
    capabilities=Capability.SCIENTIST_NODE,
)

_SPEC = NodeSpec(
    metadata=_METADATA,
    state_reads=[
        "run_id",
        "params.discovery_data",
        "params.discovery_variable_names",
        "params.discovery_query",
        "params.discovery_academic_search",
        "params.discovery_time_series",
        "params.discovery_time_index",
        "params.discovery_domain",
        "params.discovery_notes",
        "params.discovery_algebraic_blocks",
        "params.discovery_selection_diagram",
        "params.discovery_source_context",
        "params.discovery_target_context",
        "params.discovery_s_nodes",
        "params.discovery_benchmark_reports",
        "params.evidence_sources",
        "params.academic_db_path",
        "params.academic_index_dir",
        "params.datasets_db_path",
        "params.legal_db_path",
        "params.benchmark_suite_path",
        "params.benchmark_report_path",
        "params.academic_demand_backlog_path",
    ],
    state_writes=[
        "params.graph_prior_bundle_ref",
        "params.prior_knowledge_bundle_ref",
        "params.discovery_artifact_bundle_ref",
        f"inputs.{INPUT_GRAPH_PRIOR_BUNDLE_REF}",
        f"inputs.{INPUT_PRIOR_KNOWLEDGE_BUNDLE_REF}",
        f"artifacts_index.{ARTIFACT_DISCOVERY_ARTIFACT_BUNDLE_REF}",
    ],
    produces=[ARTIFACT_DISCOVERY_ARTIFACT_BUNDLE_REF],
)

_DISCOVERY_VALIDATION_ERRORS = (TypeError, ValueError, ValidationError)
_DISCOVERY_RUNTIME_ERRORS = (
    OSError,
    RuntimeError,
    TypeError,
    ValueError,
    ValidationError,
)


class _AcademicSearch(BaseModel):
    """Explicit retrieval request. A vector never establishes study quality."""

    model_config = ConfigDict(extra="forbid", strict=True, allow_inf_nan=False)

    query_vector: list[float] = Field(min_length=1)
    top_k: int = Field(default=20, ge=1)
    min_similarity: float = Field(default=0.3, ge=0.0, le=1.0)


@dataclass(frozen=True)
class RunDiscoveryBlueprintRuntimeNode:
    """Planning DAG node that executes the discovery-first blueprint over tabular evidence inputs.

    Reads discovery data, variable names, context, and evidence-source params, then
    writes graph-prior and prior-knowledge refs together with the discovery artifact
    bundle consumed by later causal and governance stages.
    """

    @property
    def spec(self) -> NodeSpec:
        return _SPEC

    def prepare_cache_input(
        self,
        ctx: ExecutionContext,
        state: ExperimentState,
    ) -> PreparedSKGRead | None:
        """Prepare the academic rows used by discovery prior mining."""
        evidence_source_params = {
            "academic_db_path": state.params.get("academic_db_path"),
            "academic_index_dir": state.params.get("academic_index_dir"),
            "datasets_db_path": state.params.get("datasets_db_path"),
            "legal_db_path": state.params.get("legal_db_path"),
            "benchmark_suite_path": state.params.get("benchmark_suite_path"),
            "benchmark_report_path": state.params.get("benchmark_report_path"),
            "academic_demand_backlog_path": state.params.get("academic_demand_backlog_path"),
            "evidence_sources": state.params.get("evidence_sources"),
        }
        evidence_sources = normalize_evidence_sources_config(evidence_source_params)
        db_path_raw = str(evidence_sources.academic_db_path or "").strip()
        if not db_path_raw:
            return None
        db_path = Path(db_path_raw)
        index_dir = (
            Path(evidence_sources.academic_index_dir)
            if evidence_sources.academic_index_dir
            else db_path.parent
        )
        if "discovery_academic_search" not in state.params:
            if not index_dir.exists():
                index_dir = db_path.parent
            return SKGQuery.prepare_read(db_path=db_path, index_dir=index_dir)
        request = _AcademicSearch.model_validate(state.params["discovery_academic_search"])
        if not evidence_sources.academic_index_dir or not index_dir.is_dir():
            raise ValueError("discovery_academic_index_required")
        prepared = SKGQuery.prepare_read(db_path=db_path, index_dir=index_dir)
        try:
            reader = ScholarKnowledgeStore(db_path, index_dir)
            try:
                prepared.search_selection_ref = reader.record_works_by_vector_search(
                    np.asarray(request.query_vector, dtype=np.float32),
                    prepared_read=prepared,
                    source_snapshot_artifact_ref=retain_prepared_skg_read(ctx.store, prepared),
                    artifact_store=ctx.store,
                    top_k=request.top_k,
                    min_similarity=request.min_similarity,
                )
            finally:
                reader.close()
            return prepared
        except BaseException:
            prepared.close()
            raise

    def execute(self, ctx: ExecutionContext, state: ExperimentState) -> NodeOutcome:
        data = state.params.get("discovery_data")
        variable_names = state.params.get("discovery_variable_names")
        if not isinstance(variable_names, list) or not variable_names:
            return NodeOutcome(
                status="skip",
                state=state,
                events=[
                    NodeEvent(
                        level="info",
                        message="Discovery runtime skipped: no discovery_variable_names present.",
                    )
                ],
            )
        if not isinstance(data, list) or not data:
            return NodeOutcome(
                status="skip",
                state=state,
                events=[
                    NodeEvent(
                        level="info",
                        message="Discovery runtime skipped: no discovery_data present.",
                    )
                ],
            )

        discovery_state = _discovery_state_from_params(state)
        evidence_source_params = {
            "academic_db_path": state.params.get("academic_db_path"),
            "academic_index_dir": state.params.get("academic_index_dir"),
            "datasets_db_path": state.params.get("datasets_db_path"),
            "legal_db_path": state.params.get("legal_db_path"),
            "benchmark_suite_path": state.params.get("benchmark_suite_path"),
            "benchmark_report_path": state.params.get("benchmark_report_path"),
            "academic_demand_backlog_path": state.params.get("academic_demand_backlog_path"),
            "evidence_sources": state.params.get("evidence_sources"),
        }
        evidence_sources = normalize_evidence_sources_config(evidence_source_params)
        try:
            causal_query = _resolve_causal_query(state, variable_names)
        except ValueError as exc:
            return NodeOutcome(
                status="fail",
                state=state,
                error=NodeError(
                    code=node_errors.ERROR_VALIDATION,
                    message=str(exc),
                ),
            )
        portfolio_config = PortfolioRunnerConfig(
            algebraic_blocks=list(state.params.get("discovery_algebraic_blocks", []) or [])
        )
        portfolio_runner = GraphDiscoveryPortfolioRunner(config=portfolio_config)
        portfolio_result = portfolio_runner.run(discovery_state)
        hypotheses = [candidate.hypothesis for candidate in portfolio_result.candidates]
        stability_report = BootstrapStabilityAnalyzer().analyze(
            portfolio_result.candidates,
            discovery_state,
            causal_query=causal_query,
        )
        utility_judge = DownstreamUtilityJudge()
        baseline_utility_report = utility_judge.evaluate(
            UtilityJudgeInput(
                hypotheses=hypotheses,
                stability_report=stability_report,
                causal_query=causal_query,
            )
        )
        shortlist_hypotheses = [
            hypothesis
            for hypothesis in hypotheses
            if hypothesis.hypothesis_id in set(baseline_utility_report.recommended_shortlist)
        ]
        selection_diagram = _resolve_selection_diagram(
            state,
            hypotheses=shortlist_hypotheses or hypotheses,
        )
        s_nodes = _resolve_s_nodes(state, selection_diagram)
        benchmark_reports = _load_shortlist_benchmark_reports(
            state,
            shortlist_hypotheses,
            evidence_sources=evidence_sources,
        )
        utility_report = utility_judge.evaluate(
            UtilityJudgeInput(
                hypotheses=hypotheses,
                stability_report=stability_report,
                causal_query=causal_query,
                selection_diagram=selection_diagram,
                s_nodes=s_nodes,
                benchmark_reports=benchmark_reports,
            )
        )
        matrix = EvidenceWeightedAggregator().aggregate(
            hypotheses,
            stability_report,
            utility_report,
        )
        measured_seed_scores = _measure_seed_reproducibility(
            discovery_state,
            portfolio_config=portfolio_config,
            shortlist=[
                hypothesis
                for hypothesis in hypotheses
                if hypothesis.hypothesis_id in set(utility_report.recommended_shortlist)
            ],
        )
        graph_prior_bundle = GraphPriorBuilder().build(matrix, utility_report)
        miner = PriorMiner(
            config=PriorMinerConfig(
                academic_db_path=evidence_sources.academic_db_path,
                academic_index_dir=evidence_sources.academic_index_dir,
                domain=str(state.params.get("discovery_domain") or "").strip() or None,
            )
        )
        prepared = ctx.prepared_skg_read
        search_requested = "discovery_academic_search" in state.params
        owns_read = search_requested and prepared is None
        try:
            if owns_read:
                # Cache-disabled and timed executions still use the same selection owner.
                prepared = self.prepare_cache_input(ctx, state)
            selection_ref = prepared.search_selection_ref if prepared is not None else None
            if search_requested:
                if selection_ref is None:
                    raise ValueError("discovery_academic_search_not_prepared")
                request = _AcademicSearch.model_validate(state.params["discovery_academic_search"])
                selection = load_academic_vector_search_selection(ctx.store, selection_ref)
                if (
                    selection.query_vector_f32
                    != tuple(np.asarray(request.query_vector, dtype=np.float32).tolist())
                    or selection.top_k != request.top_k
                    or selection.min_similarity != request.min_similarity
                ):
                    raise ValueError("discovery_academic_search_request_mismatch")
            elif selection_ref is not None:
                raise ValueError("discovery_academic_search_unrequested")
            prior_knowledge_bundle = miner.mine(
                graph_prior_bundle,
                prepared_read=prepared,
                search_selection_ref=selection_ref,
                search_store=ctx.store if search_requested else None,
            )
        except _DISCOVERY_RUNTIME_ERRORS as exc:
            if not search_requested and (prepared is None or prepared.search_selection_ref is None):
                raise
            return NodeOutcome(
                status="fail",
                state=state,
                error=NodeError(code=node_errors.ERROR_VALIDATION, message=str(exc)),
            )
        finally:
            if owns_read and prepared is not None:
                prepared.close()
        channel_coverage = dict(utility_report.metadata.get("channel_coverage") or {})
        graph_prior_bundle = graph_prior_bundle.model_copy(
            update={
                "metadata": {
                    **dict(graph_prior_bundle.metadata),
                    "channel_coverage": channel_coverage,
                    "source_grade": (
                        "full"
                        if channel_coverage.get("transportability")
                        and channel_coverage.get("benchmark")
                        and prior_knowledge_bundle.status == "ok"
                        and not search_requested
                        else "degraded"
                    ),
                    "prior_mining_status": prior_knowledge_bundle.status,
                }
            }
        )
        builder = DiscoveryArtifactBuilder()
        bundle_ref = builder.build(
            ctx.store,
            DiscoveryArtifactBuildInput(
                run_id=state.run_id,
                task_id=f"discovery::{state.run_id}",
                variable_names=[str(item) for item in variable_names],
                causal_query=causal_query,
                data_characteristics=portfolio_result.data_characteristics,
                hypotheses=hypotheses,
                portfolio_result=portfolio_result,
                portfolio_config=portfolio_config,
                edge_confidence_matrix=matrix,
                bootstrap_stability_report=stability_report,
                downstream_utility_report=utility_report,
                graph_prior_bundle=graph_prior_bundle,
                prior_knowledge_bundle=prior_knowledge_bundle,
                seed_replay_scores=measured_seed_scores,
                notes=[str(item) for item in state.params.get("discovery_notes", [])]
                if isinstance(state.params.get("discovery_notes"), list)
                else [],
                metadata={
                    "workflow_id": "scientist_discovery",
                    "strict_mode": True,
                    "baseline_shortlist": list(baseline_utility_report.recommended_shortlist),
                },
            ),
        )
        bundle = load_discovery_artifact_bundle(ctx.store, bundle_ref)

        new_state = branch_state(state, write_paths=_SPEC.state_writes).state
        new_state.artifacts_index[ARTIFACT_DISCOVERY_ARTIFACT_BUNDLE_REF] = bundle_ref
        new_state.inputs[INPUT_GRAPH_PRIOR_BUNDLE_REF] = bundle.graph_prior_bundle_ref
        new_state.inputs[INPUT_PRIOR_KNOWLEDGE_BUNDLE_REF] = bundle.prior_knowledge_bundle_ref
        new_state.params["graph_prior_bundle_ref"] = bundle.graph_prior_bundle_ref.model_dump(
            mode="json"
        )
        new_state.params["prior_knowledge_bundle_ref"] = (
            bundle.prior_knowledge_bundle_ref.model_dump(mode="json")
        )
        new_state.params["discovery_artifact_bundle_ref"] = bundle_ref.model_dump(mode="json")

        return NodeOutcome(
            status="ok",
            state=new_state,
            artifacts=[bundle_ref],
            events=[
                NodeEvent(
                    level="info",
                    message="Discovery blueprint runtime produced GraphPriorBundle and artifact bundle.",
                    attrs={
                        "hypothesis_count": len(hypotheses),
                        "shortlist_size": len(utility_report.recommended_shortlist),
                    },
                )
            ],
        )


def _discovery_state_from_params(
    state: ExperimentState,
) -> TabularCausalDiscoveryData | TimeSeriesCausalData:
    raw = np.asarray(state.params["discovery_data"], dtype=float)
    variable_names = [str(item) for item in state.params["discovery_variable_names"]]
    if bool(state.params.get("discovery_time_series")):
        return TimeSeriesCausalData(
            data=raw,
            variable_names=variable_names,
            time_index=state.params.get("discovery_time_index"),
            metadata={"run_id": state.run_id},
        )
    return TabularCausalDiscoveryData(
        data=raw,
        variable_names=variable_names,
        metadata={"run_id": state.run_id},
    )


def _resolve_causal_query(
    state: ExperimentState,
    variable_names: list[Any],
) -> CausalQuery:
    raw = state.params.get("discovery_query")
    if isinstance(raw, dict):
        try:
            return CausalQuery.model_validate(raw)
        except _DISCOVERY_VALIDATION_ERRORS as exc:
            raise ValueError(f"Invalid discovery_query payload: {exc}") from exc
    if len(variable_names) < 2:
        raise ValueError("Discovery runtime requires at least two variables.")
    raise ValueError("Discovery requires an explicit discovery_query with a causal target.")


def _resolve_selection_diagram(
    state: ExperimentState,
    *,
    hypotheses: list[GraphHypothesis],
) -> SelectionDiagram | None:
    if not hypotheses:
        return None
    base_graph = hypotheses[0].graph_for_analysis()
    if base_graph is None:
        return None
    raw = state.params.get("discovery_selection_diagram")
    if isinstance(raw, dict):
        try:
            payload = dict(raw)
            payload["base_graph"] = base_graph.model_dump(mode="json")
            return SelectionDiagram.model_validate(payload)
        except _DISCOVERY_VALIDATION_ERRORS:
            return None

    raw_source = state.params.get("discovery_source_context")
    raw_target = state.params.get("discovery_target_context")
    if isinstance(raw_source, dict) and isinstance(raw_target, dict):
        try:
            return SelectionDiagram(
                base_graph=base_graph,
                source_context=ContextProfile.model_validate(raw_source),
                target_context=ContextProfile.model_validate(raw_target),
            )
        except _DISCOVERY_VALIDATION_ERRORS:
            return None
    return None


def _resolve_s_nodes(
    state: ExperimentState,
    selection_diagram: SelectionDiagram | None,
) -> list[SNode]:
    if selection_diagram is not None and selection_diagram.s_nodes:
        return list(selection_diagram.s_nodes)
    raw = state.params.get("discovery_s_nodes")
    if not isinstance(raw, list):
        return []
    s_nodes: list[SNode] = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        try:
            s_nodes.append(SNode.model_validate(item))
        except _DISCOVERY_VALIDATION_ERRORS:
            continue
    return s_nodes


def _load_shortlist_benchmark_reports(
    state: ExperimentState,
    hypotheses: list[GraphHypothesis],
    *,
    evidence_sources,
) -> dict[str, CausalEffectReport]:
    hypothesis_ids = {hypothesis.hypothesis_id for hypothesis in hypotheses}
    raw = state.params.get("discovery_benchmark_reports")
    if not raw and evidence_sources.benchmark_report_path:
        try:
            raw_text = Path(evidence_sources.benchmark_report_path).read_text(encoding="utf-8")
            raw = json.loads(raw_text)
        except (OSError, ValueError):
            raw = None

    reports: dict[str, CausalEffectReport] = {}
    if isinstance(raw, dict):
        iterable = raw.items()
    elif isinstance(raw, list):
        iterable = []
        for item in raw:
            if not isinstance(item, dict):
                continue
            hypothesis_id = str(item.get("hypothesis_id") or "").strip()
            if hypothesis_id:
                iterable.append((hypothesis_id, item.get("report")))
    else:
        iterable = []

    for hypothesis_id, payload in iterable:
        if hypothesis_id not in hypothesis_ids:
            continue
        candidate_payload = payload
        if isinstance(candidate_payload, CausalEffectReport):
            reports[hypothesis_id] = candidate_payload
            continue
        if not isinstance(candidate_payload, dict):
            continue
        try:
            reports[hypothesis_id] = CausalEffectReport.model_validate(candidate_payload)
        except _DISCOVERY_VALIDATION_ERRORS:
            continue
    return reports


def _measure_seed_reproducibility(
    discovery_state: TabularCausalDiscoveryData | TimeSeriesCausalData,
    *,
    portfolio_config: PortfolioRunnerConfig,
    shortlist: list[GraphHypothesis],
    replay_count: int = 2,
) -> dict[str, float]:
    measured: dict[str, float] = {}
    for hypothesis in shortlist:
        base_graph = hypothesis.graph_for_analysis() or hypothesis.graph
        base_edges = {edge_key_for_edge(edge) for edge in base_graph.edges}
        overlaps: list[float] = []
        for replay_index in range(1, replay_count + 1):
            params = portfolio_config.params_for(
                hypothesis.method,
                seed_offset=100 + replay_index,
            )
            try:
                report = run_discovery_method(discovery_state, hypothesis.method, params)
            except _DISCOVERY_RUNTIME_ERRORS:
                continue
            replay = graph_hypothesis_from_report(
                report,
                hypothesis_id=f"{hypothesis.hypothesis_id}_seed_{replay_index}",
                compute_footprint=ComputeFootprint(method_params=params),
            )
            replay_edges = {
                edge_key_for_edge(edge)
                for edge in (replay.graph_for_analysis() or replay.graph).edges
            }
            overlaps.append(_edge_jaccard(base_edges, replay_edges))
        if overlaps:
            measured[hypothesis.hypothesis_id] = float(sum(overlaps) / len(overlaps))
    return measured


def _edge_jaccard(left: set[str], right: set[str]) -> float:
    union = left | right
    if not union:
        return 1.0
    return float(len(left & right) / len(union))


__all__ = ["RunDiscoveryBlueprintRuntimeNode"]
