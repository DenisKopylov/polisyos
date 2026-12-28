"""Public causal run causal ensemble module API."""

from __future__ import annotations

import hashlib
import json
import math
import os
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from polisyos.core.artifacts import (
    ensure_ir_artifact_store as _ensure_ir_artifact_store,
)
from polisyos.core.artifacts import (
    input_ref_from_artifact_ref,
    profile_bound_ref,
)
from polisyos.core.artifacts.ids import ArtifactID
from polisyos.core.artifacts.manifest import ArtifactRef, InputRef
from polisyos.core.artifacts.protocol import RootedArtifactStore, matches_runtime_protocol
from polisyos.core.components import Capability, ComponentId, ComponentKind, ComponentMetadata
from polisyos.core.contracts import ResolvedLimit, resolve_limit
from polisyos.foundry.methods import validate_source_bound_gcm_spec
from polisyos.foundry.methods.catalog import (
    ensure_all_methods_registered as ensure_causal_methods_registered,
)
from polisyos.foundry.methods.catalog.causal.protocols import SCMQueryData
from polisyos.ir import CausalQuery, CausalQueryResult, CausalResultKind
from polisyos.ir.analytics.causal_discovery import load_causal_discovery_report
from polisyos.ir.analytics.causal_ensemble import (
    CausalModelEnsemble,
    EnsembleMember,
    causal_model_ensemble_schema_version_for_member_count,
    load_causal_model_ensemble,
    persist_causal_model_ensemble,
)
from polisyos.ir.analytics.causal_graph import (
    CausalEdge,
    CausalGraphModel,
    GraphType,
    PAGIdentificationPolicy,
    load_causal_graph_model,
    persist_causal_graph_model,
)
from polisyos.ir.analytics.causal_queries import load_causal_query_result
from polisyos.ir.analytics.structural_causal_model import (
    StructuralCausalModelSpec,
    load_structural_causal_model_spec,
    persist_structural_causal_model_spec,
)
from polisyos.ir.analytics.uncertainty import persist_uncertainty_envelope
from polisyos.ir.registry.refs import (
    CausalDiscoveryReportRef,
    CausalGraphModelRef,
    CausalModelEnsembleRef,
    CausalQueryResultRef,
    StructuralCausalModelSpecRef,
)
from polisyos.scientist.compute.job_spec import JobSpec
from polisyos.scientist.compute.runner import run_job
from polisyos.scientist.nodes.builtins import errors as node_errors
from polisyos.scientist.nodes.builtins.causal.reconcile_causal_graph import (
    selected_graph_source_matches,
)
from polisyos.scientist.nodes.builtins.causal.run_causal_queries import (
    _load_bound_query_result,
    _read_query_source,
    _validated_query_result,
)
from polisyos.scientist.nodes.builtins.state_keys import (
    ARTIFACT_CAUSAL_ENSEMBLE_ENVELOPE_REF,
    ARTIFACT_CAUSAL_ENSEMBLE_REF,
    ARTIFACT_CAUSAL_ENVELOPE_REF,
    ARTIFACT_CAUSAL_QUERY_RESULT_REF,
    ARTIFACT_RECONCILED_CAUSAL_GRAPH_REF,
    ARTIFACT_STRUCTURAL_CAUSAL_MODEL_SPEC_REF,
    COMPOSITION_SOURCE_STATE_READS,
)
from polisyos.scientist.orchestration.engine.context import ExecutionContext
from polisyos.scientist.orchestration.engine.protocol import (
    NodeError,
    NodeEvent,
    NodeOutcome,
    NodeSpec,
)
from polisyos.scientist.orchestration.engine.state import ExperimentState
from polisyos.scientist.orchestration.engine.state_branching import branch_state

_METHOD_FQN = "causal.structural.gcm_query@1.0.0"
_MEMBER_BUDGET_ENV = "POLISYOS_SCIENTIST_CAUSAL_ENSEMBLE_MAX_MEMBERS"
_DEFAULT_MEMBER_BUDGET = 10
_CONSENSUS_THRESHOLD = 0.5
_MIN_MEMBER_WEIGHT = 1.0e-6

_METADATA = ComponentMetadata(
    component_id=ComponentId.parse("scientist.node_run_causal_ensemble@1.0.0"),
    kind=ComponentKind.SCIENTIST_NODE,
    abi_targets={"world_abi": "1.x"},
    display_name="Run Causal Ensemble",
    description=(
        "Build structural-model ensemble, execute shared causal query for members, "
        "and persist ensemble-level uncertainty envelope."
    ),
    tags=["builtin", "causal", "ensemble"],
    capabilities=Capability.SCIENTIST_NODE,
)

_SPEC = NodeSpec(
    metadata=_METADATA,
    state_reads=[
        *COMPOSITION_SOURCE_STATE_READS,
        f"artifacts_index.{ARTIFACT_RECONCILED_CAUSAL_GRAPH_REF}",
        "run_id",
        "params.random_seed",
        "params.causal_query",
        "params.causal_ensemble_enabled",
        "params.causal_ensemble_members",
        f"artifacts_index.{ARTIFACT_STRUCTURAL_CAUSAL_MODEL_SPEC_REF}",
        f"artifacts_index.{ARTIFACT_CAUSAL_QUERY_RESULT_REF}",
    ],
    state_writes=[
        "params.causal_ensemble_member_count",
        "params.causal_ensemble_member_limit",
        "params.causal_ensemble_methods",
        "params.causal_ensemble_warning",
        f"artifacts_index.{ARTIFACT_CAUSAL_ENSEMBLE_REF}",
        f"artifacts_index.{ARTIFACT_CAUSAL_ENSEMBLE_ENVELOPE_REF}",
        f"artifacts_index.{ARTIFACT_CAUSAL_ENVELOPE_REF}",
    ],
    produces=[
        ARTIFACT_CAUSAL_ENSEMBLE_REF,
        ARTIFACT_CAUSAL_ENSEMBLE_ENVELOPE_REF,
        ARTIFACT_CAUSAL_ENVELOPE_REF,
    ],
)

_CAUSAL_ENSEMBLE_VALIDATION_ERRORS = (TypeError, ValueError, ValidationError)
_CAUSAL_ENSEMBLE_RUNTIME_ERRORS = (
    OSError,
    RuntimeError,
    TypeError,
    ValueError,
    ValidationError,
)


class _MemberPayload(BaseModel):
    model_config = ConfigDict(extra="allow")

    structural_causal_model_spec_ref: Any | None = None
    structural_causal_model_ref: Any | None = None
    scm_ref: Any | None = None
    structural_causal_model_spec: dict[str, Any] | None = None
    graph_ref: Any | None = None
    causal_query_result_ref: Any | None = None
    discovery_report_ref: Any | None = None
    discovery_method: str | None = None
    method: str | None = None
    weight: float | None = Field(default=None, ge=0.0, le=1.0)
    explicit_weight: float | None = Field(default=None, ge=0.0, le=1.0)
    bootstrap_stability: float | None = Field(default=None, ge=0.0, le=1.0)


@dataclass(frozen=True)
class _MemberCandidate:
    order: int
    scm_ref: ArtifactRef | None
    scm_inline: StructuralCausalModelSpec | None
    graph_ref: ArtifactRef | None
    query_result_ref: ArtifactRef | None
    discovery_report_ref: ArtifactRef | None
    discovery_method: str | None
    explicit_weight: float | None
    bootstrap_stability: float | None


@dataclass(frozen=True)
class _ResolvedMember:
    member: EnsembleMember
    graph: CausalGraphModel
    graph_artifact_ref: ArtifactRef
    query_result: CausalQueryResult
    raw_weight: float
    scm_ref: ArtifactRef
    scm_spec: StructuralCausalModelSpec
    replay_seed: int | None


class _ConditionalModelEstimate(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    scm_ref: ArtifactRef
    graph_ref: ArtifactRef
    query: CausalQuery
    mean_difference: float | None
    direction: Literal["target_higher", "comparator_higher", "equal"] | None
    replay_seed: int | None


class _ConditionalModelComparison(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    query: CausalQuery
    status: Literal["conditional_range", "single_model", "scope_unmatched"]
    observation_scope: Literal["same_selected_observations", "declared_model_only", "unmatched"]
    model_count: int
    structural_count: int
    estimates: tuple[_ConditionalModelEstimate, ...]
    range: tuple[float, float] | None
    range_semantics: Literal["member_mean_difference_given_declared_models"] | None = None
    observation_basis_sha256: str | None = None


def _policy_comparator_selected(query: CausalQuery) -> bool:
    return query.contrast is not None and query.contrast.comparator.kind == "interventional"


def _comparison_observation_basis(scm: StructuralCausalModelSpec) -> tuple[object, ...] | None:
    if scm.source_graph is not None:
        metadata = scm.source_graph.metadata
        if "temporal_observation_binding" in metadata:
            binding = metadata["temporal_observation_binding"]
            horizon = metadata["temporal_expansion"]
            return (
                binding["observations_ref"],
                binding["observations_sha256"],
                binding["trajectory_ids"],
                binding["time_unit"],
                horizon["start_step"],
                horizon["end_step"],
                horizon["coordinates"],
            )
    rows = scm.training_rows
    fit = scm.fit_provenance
    if scm.schema_version in {"1.1", "1.2"} and scm.fit_method == "gcm" and rows and fit:
        return (rows.source_ref, rows.row_sha256, rows.data_sha256, fit.resample_indices)
    return None


def _comparison_observation_basis_sha256(basis: tuple[object, ...] | None) -> str | None:
    """Fingerprint a shared data basis without copying private row identities."""
    if basis is None:
        return None
    encoded = json.dumps(
        basis,
        ensure_ascii=True,
        sort_keys=True,
        separators=(",", ":"),
        default=str,
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _structure_identity(scm: StructuralCausalModelSpec) -> tuple[object, ...]:
    graph = scm.graph
    return (
        graph.graph_type,
        frozenset(graph.nodes),
        frozenset(
            (edge.src, edge.dst, edge.mark_src, edge.mark_dst, edge.lag) for edge in graph.edges
        ),
    )


def _conditional_model_comparison(
    members: list[_ResolvedMember],
) -> _ConditionalModelComparison | None:
    query = members[0].query_result.query
    if not _policy_comparator_selected(query):
        return None
    difference_kinds = {
        CausalResultKind.ITE_DISTRIBUTION,
        CausalResultKind.POSTERIOR_CREDIBLE_INTERVAL,
    }
    basis = _comparison_observation_basis(members[0].scm_spec)
    matched = all(
        member.query_result.query == query
        and member.query_result.result_kind in difference_kinds
        and member.graph in (member.scm_spec.graph, member.scm_spec.source_graph)
        and _comparison_observation_basis(member.scm_spec) == basis
        for member in members
    )

    def direction(
        estimate: float | None,
    ) -> Literal["target_higher", "comparator_higher", "equal"] | None:
        if estimate is None:
            return None
        if estimate > 0:
            return "target_higher"
        if estimate < 0:
            return "comparator_higher"
        return "equal"

    estimates = []
    for member in members:
        result = member.query_result
        estimate = result.result_mean if result.result_kind in difference_kinds else None
        estimates.append(
            _ConditionalModelEstimate(
                scm_ref=member.scm_ref,
                graph_ref=member.graph_artifact_ref,
                query=result.query,
                mean_difference=estimate,
                direction=direction(estimate),
                replay_seed=member.replay_seed,
            )
        )
    differences = [item.mean_difference for item in estimates if item.mean_difference is not None]
    model_count = len({str(item.scm_ref.artifact_id) for item in estimates})
    structure_count = len({_structure_identity(member.scm_spec) for member in members})
    status: Literal["conditional_range", "single_model", "scope_unmatched"]
    observation_scope: Literal["same_selected_observations", "declared_model_only", "unmatched"]
    if not matched:
        status = "scope_unmatched"
        observation_scope = "unmatched"
        conditional_range = None
    else:
        status = "single_model" if model_count == 1 else "conditional_range"
        observation_scope = "declared_model_only" if basis is None else "same_selected_observations"
        conditional_range = (
            (min(differences), max(differences))
            if model_count > 1 and len(differences) == len(estimates)
            else None
        )
    return _ConditionalModelComparison(
        query=query,
        status=status,
        observation_scope=observation_scope,
        model_count=model_count,
        structural_count=structure_count,
        estimates=tuple(estimates),
        range=conditional_range,
        range_semantics=(
            "member_mean_difference_given_declared_models"
            if conditional_range is not None
            else None
        ),
        observation_basis_sha256=(_comparison_observation_basis_sha256(basis) if matched else None),
    )


def _canonical_contrast_arms(query: CausalQuery | None) -> dict[str, Any] | None:
    """Return the canonical target/comparator payload used by ensemble members."""
    if query is None or query.contrast is None:
        return None
    return query.contrast.model_dump(mode="json")


def _coerce_ref(raw: Any, *, default_kind: str) -> ArtifactRef | None:
    if raw is None:
        return None
    if isinstance(raw, ArtifactRef):
        return raw
    if isinstance(raw, Mapping):
        try:
            return ArtifactRef.model_validate(raw)
        except _CAUSAL_ENSEMBLE_VALIDATION_ERRORS:
            return None
    if isinstance(raw, str):
        try:
            artifact_id = ArtifactID.model_validate(raw)
        except _CAUSAL_ENSEMBLE_VALIDATION_ERRORS:
            return None
        return ArtifactRef(
            artifact_id=artifact_id,
            kind=default_kind,
            media_type="application/json",
        )
    return None


def _edge_key(edge: CausalEdge) -> str:
    base = f"{edge.src}\u2192{edge.dst}"
    if edge.lag is not None and edge.lag != 0:
        return f"{base}@lag={edge.lag}"
    return base


def _has_directed_cycle(nodes: list[str], edges: list[CausalEdge]) -> bool:
    indegree: dict[str, int] = dict.fromkeys(nodes, 0)
    adjacency: dict[str, list[str]] = {node: [] for node in nodes}
    for edge in edges:
        if edge.lag not in (None, 0):
            continue
        adjacency.setdefault(edge.src, []).append(edge.dst)
        indegree.setdefault(edge.dst, 0)
        indegree[edge.dst] += 1
        indegree.setdefault(edge.src, indegree.get(edge.src, 0))

    queue = [node for node, deg in indegree.items() if deg == 0]
    visited = 0
    while queue:
        node = queue.pop()
        visited += 1
        for nxt in adjacency.get(node, []):
            indegree[nxt] -= 1
            if indegree[nxt] == 0:
                queue.append(nxt)
    return visited != len(indegree)


def _member_capacity(state: ExperimentState) -> ResolvedLimit:
    """Admit the entire requested comparison before opening any member artifacts."""
    raw = state.params.get("causal_ensemble_members")
    if "causal_ensemble_members" in state.params and (not isinstance(raw, list) or not raw):
        raise ValueError("explicit causal ensemble members must be a nonempty list")
    # The legacy fallback evaluates the one current SCM when no members are supplied.
    requested = len(raw) if raw else 1
    configured = os.getenv(_MEMBER_BUDGET_ENV, str(_DEFAULT_MEMBER_BUDGET))
    if not configured.isascii() or not configured.isdecimal():
        raise ValueError(f"invalid operator setting {_MEMBER_BUDGET_ENV}")
    return resolve_limit(
        operation="scientist.causal_ensemble",
        unit="members",
        constraints={"operator": int(configured)},
        requested=requested,
    )


def _resolve_members(state: ExperimentState) -> tuple[list[_MemberCandidate], list[str]]:
    warnings: list[str] = []
    raw_members = state.params.get("causal_ensemble_members")
    candidates: list[_MemberCandidate] = []
    if isinstance(raw_members, list):
        for idx, raw_member in enumerate(raw_members):
            payload = _MemberPayload.model_validate(raw_member)
            scm_ref = (
                _coerce_ref(
                    payload.structural_causal_model_spec_ref,
                    default_kind="ir.structural_causal_model_spec",
                )
                or _coerce_ref(
                    payload.structural_causal_model_ref,
                    default_kind="ir.structural_causal_model_spec",
                )
                or _coerce_ref(payload.scm_ref, default_kind="ir.structural_causal_model_spec")
            )
            scm_inline = None
            if payload.structural_causal_model_spec is not None:
                scm_inline = StructuralCausalModelSpec.model_validate(
                    payload.structural_causal_model_spec
                )
            candidates.append(
                _MemberCandidate(
                    order=idx,
                    scm_ref=scm_ref,
                    scm_inline=scm_inline,
                    graph_ref=_coerce_ref(payload.graph_ref, default_kind="ir.causal_graph_model"),
                    query_result_ref=_coerce_ref(
                        payload.causal_query_result_ref,
                        default_kind="ir.causal_query_result",
                    ),
                    discovery_report_ref=_coerce_ref(
                        payload.discovery_report_ref,
                        default_kind="ir.causal_discovery_report",
                    ),
                    discovery_method=payload.discovery_method or payload.method,
                    explicit_weight=(
                        payload.explicit_weight
                        if payload.explicit_weight is not None
                        else payload.weight
                    ),
                    bootstrap_stability=payload.bootstrap_stability,
                )
            )

    if not candidates:
        scm_ref = _coerce_ref(
            state.artifacts_index.get(ARTIFACT_STRUCTURAL_CAUSAL_MODEL_SPEC_REF),
            default_kind="ir.structural_causal_model_spec",
        )
        query_ref = _coerce_ref(
            state.artifacts_index.get(ARTIFACT_CAUSAL_QUERY_RESULT_REF),
            default_kind="ir.causal_query_result",
        )
        if scm_ref is not None:
            warnings.append(
                "causal_ensemble_members missing; using single-member fallback from current SCM."
            )
            candidates.append(
                _MemberCandidate(
                    order=0,
                    scm_ref=scm_ref,
                    scm_inline=None,
                    graph_ref=None,
                    query_result_ref=query_ref,
                    discovery_report_ref=None,
                    discovery_method="fallback_single_member",
                    explicit_weight=None,
                    bootstrap_stability=None,
                )
            )

    return candidates, warnings


def _seed_from_run_and_graph(run_id: str, graph: CausalGraphModel, offset: int) -> int:
    graph_hash = hashlib.sha256(
        graph.model_dump_json(exclude_none=False, by_alias=True).encode("utf-8")
    ).hexdigest()
    payload = f"{run_id}|{graph_hash}|{offset}".encode()
    return int(hashlib.sha256(payload).hexdigest()[:16], 16) % (2**31 - 1)


def _mean_bootstrap_stability(
    ctx: ExecutionContext,
    discovery_report_ref: ArtifactRef | None,
) -> float:
    if discovery_report_ref is None:
        return 0.0
    try:
        report_ref = CausalDiscoveryReportRef.model_validate(discovery_report_ref.model_dump())
        report = load_causal_discovery_report(_ensure_ir_artifact_store(ctx.store), report_ref)
    except _CAUSAL_ENSEMBLE_RUNTIME_ERRORS:
        return 0.0
    if not report.bootstrap_stability:
        return 0.0
    values = [float(item) for item in report.bootstrap_stability.values()]
    if not values:
        return 0.0
    return float(sum(values) / len(values))


def _load_graph_for_candidate(
    ctx: ExecutionContext,
    *,
    candidate: _MemberCandidate,
    scm_ref: ArtifactRef,
    scm_spec: StructuralCausalModelSpec,
    member_index: int,
) -> tuple[CausalGraphModel, ArtifactRef]:
    store = _ensure_ir_artifact_store(ctx.store)
    if candidate.graph_ref is not None:
        graph_ref = profile_bound_ref(
            ctx.store, ArtifactRef.model_validate(candidate.graph_ref.model_dump(mode="json"))
        )
        graph = load_causal_graph_model(
            store, CausalGraphModelRef.model_validate(graph_ref.model_dump(mode="json"))
        )
        return graph, graph_ref

    selected_scm_ref = profile_bound_ref(
        ctx.store, ArtifactRef.model_validate(scm_ref.model_dump(mode="json"))
    )
    graph_inputs = [
        input_ref_from_artifact_ref(selected_scm_ref, role=f"member_{member_index}.scm")
    ]
    persisted = persist_causal_graph_model(
        store, scm_spec.graph, inputs=graph_inputs, return_selected_profile=True
    )
    graph_ref = profile_bound_ref(ctx.store, persisted)
    return scm_spec.graph, ArtifactRef.model_validate(graph_ref.model_dump(mode="json"))


def _seed_base(value: object) -> int:
    """Preserve JSON int() coercion while narrowing supported scalar inputs."""
    normalized = value or 0
    if not isinstance(normalized, (str, int, float)):
        raise TypeError("random_seed must be int-convertible")
    return int(normalized)


def _run_member_query(
    *,
    ctx: ExecutionContext,
    query: CausalQuery,
    scm_spec: StructuralCausalModelSpec,
    seed: int,
    scm_ref: ArtifactRef | None = None,
    lineage_refs: list[InputRef] | None = None,
) -> CausalQueryResult:
    store = ctx.store
    if not matches_runtime_protocol(store, RootedArtifactStore):
        raise RuntimeError("causal_ensemble_rooted_store_required")
    cas_root = store.root
    if not isinstance(cas_root, Path):
        raise RuntimeError("causal_ensemble_rooted_store_required")
    if scm_ref is None:
        persisted = persist_structural_causal_model_spec(_ensure_ir_artifact_store(store), scm_spec)
        scm_ref = ArtifactRef.model_validate(persisted.model_dump(mode="json"))
    selected = StructuralCausalModelSpecRef.from_selected_write(scm_ref.model_dump(mode="json"))
    loaded = load_structural_causal_model_spec(_ensure_ir_artifact_store(store), selected)
    if loaded.model_dump(mode="json") != scm_spec.model_dump(mode="json"):
        raise ValueError("causal ensemble SCM materialization/source mismatch")
    if (
        scm_spec.source_graph is not None
        and "temporal_observation_binding" in scm_spec.source_graph.metadata
    ):
        validate_source_bound_gcm_spec(scm_spec, store, scm_ref=selected)
    else:
        validate_source_bound_gcm_spec(scm_spec, store)
    method_state = SCMQueryData(scm_spec=scm_spec, query=query)
    result = run_job(
        JobSpec(
            job_kind="method",
            method_fqn=_METHOD_FQN,
            method_params={},
            input_refs={"scm_spec": scm_ref},
            seed=seed,
        ),
        cas_root=cas_root,
        method_state=method_state,
    )
    if result.issues:
        raise RuntimeError(f"gcm_query issues={result.issues}")
    query_result = _load_bound_query_result(ctx, result, query, scm_ref)
    if lineage_refs is not None:
        assert isinstance(result.method_result_ref, ArtifactRef)
        lineage_refs.append(
            input_ref_from_artifact_ref(result.method_result_ref, role="method_result")
        )
        if result.method_evidence_ref is not None:
            lineage_refs.append(
                input_ref_from_artifact_ref(result.method_evidence_ref, role="method_evidence")
            )
    return query_result


@dataclass(frozen=True)
class _ConsensusInput:
    """The complete structural input for one vote, without any query draws."""

    member: EnsembleMember
    graph: CausalGraphModel


def _edge_frequencies(members: list[_ConsensusInput]) -> dict[str, float]:
    frequencies: dict[str, float] = {}
    for item in members:
        for key in {_edge_key(edge) for edge in item.graph.edges}:
            frequencies[key] = frequencies.get(key, 0.0) + item.member.weight
    return {key: max(0.0, min(1.0, value)) for key, value in frequencies.items()}


def _member_vote(
    ctx: ExecutionContext,
    candidate: _MemberCandidate,
    graph: CausalGraphModel,
    scm_spec: StructuralCausalModelSpec,
) -> tuple[float, float, str]:
    """Resolve the same voting inputs at issuance and structural readback."""
    stability = (
        float(candidate.bootstrap_stability)
        if candidate.bootstrap_stability is not None
        else _mean_bootstrap_stability(ctx, candidate.discovery_report_ref)
    )
    if not math.isfinite(stability):
        stability = 0.0
    stability = max(0.0, min(1.0, stability))

    raw_weight = (
        float(candidate.explicit_weight)
        if candidate.explicit_weight is not None
        else max(stability, _MIN_MEMBER_WEIGHT)
    )
    if raw_weight < 0.0 or not math.isfinite(raw_weight):
        raw_weight = _MIN_MEMBER_WEIGHT

    discovery_method = (
        candidate.discovery_method or graph.discovery_method or scm_spec.fit_method or "unknown"
    )
    return stability, raw_weight, str(discovery_method)


def _member_graph_matches(
    ctx: ExecutionContext,
    state: ExperimentState,
    ref: ArtifactRef,
    graph: CausalGraphModel,
    scm: StructuralCausalModelSpec,
) -> bool:
    """Refuse an unrelated graph even when it has its own valid lineage."""
    if graph.reconciliation_is_limited() or graph not in (scm.graph, scm.source_graph):
        return False
    manifest = ctx.store.get_manifest(ref)
    if any(edge.unsupported_by_evidence for edge in graph.edges):
        return False
    needs_replay = graph.discovery_method in {
        "reconciled_prior_graph",
        "scm_fragment_composition",
        "ensemble_consensus",
    } or any(item.role == "data_graph" for item in manifest.inputs)
    if not needs_replay:
        return True
    return selected_graph_source_matches(
        ctx, state, CausalGraphModelRef.model_validate(ref.model_dump(mode="json")), graph
    )


def _selected_edges(inputs: Sequence[InputRef], roles: set[str]) -> dict[str, InputRef]:
    edges = {edge.role: edge for edge in inputs}
    if (
        set(edges) != roles
        or len(edges) != len(inputs)
        or any(not edge.manifest_profile_sha256 for edge in inputs)
    ):
        raise ValueError("causal_ensemble_source_edges_not_exact")
    return edges


def _edge_identity(edge: InputRef | ArtifactRef | CausalGraphModelRef) -> tuple[str, str | None]:
    return str(edge.artifact_id), edge.manifest_profile_sha256


def _member_query_source_matches(
    ctx: ExecutionContext,
    inputs: dict[str, InputRef],
    index: int,
    scm_ref: ArtifactRef,
    query: CausalQuery | None,
    candidate: _MemberCandidate,
) -> bool:
    """Bind each claimed execution to its selected model, without rerunning its draws."""
    from polisyos.core.artifacts import load_core_json_artifact

    if query is None:
        if candidate.query_result_ref is None:
            return False
        selected = profile_bound_ref(ctx.store, candidate.query_result_ref)
        if _edge_identity(selected) != _edge_identity(inputs[f"member_{index}.query_result"]):
            return False
        _selected_precomputed_result(ctx, selected, scm_ref)
        return True

    def selected_input(role: str, kind: str) -> ArtifactRef:
        edge = inputs[f"member_{index}.{role}"]
        return ArtifactRef(
            artifact_id=edge.artifact_id,
            manifest_profile_sha256=edge.manifest_profile_sha256,
            kind=kind,
            media_type="application/json",
        )

    result = selected_input("method_result", "scientist.method_result.causal.structural")
    payload, _ = _read_query_source(ctx, result, scm_ref)
    _validated_query_result(payload, query)
    evidence = selected_input("method_evidence", "scientist.method_evidence")
    manifest = ctx.store.get_manifest(evidence)
    schema = manifest.artifact_schema
    parents = [item for item in manifest.inputs if item.role == "method_result"]
    if (
        manifest.kind != evidence.kind
        or manifest.media_type != evidence.media_type
        or schema is None
        or schema.name != "polisyos.scientist.MethodExecutionEvidence"
        or schema.version != "0.1.0"
        or not ctx.store.verify(evidence).ok
        or len(parents) != 1
        or _edge_identity(parents[0]) != _edge_identity(result)
    ):
        return False
    record = load_core_json_artifact(ctx.store, evidence)
    return (
        isinstance(record, dict)
        and record.get("authority_purpose") == "method_execution"
        and record.get("method_fqn") == _METHOD_FQN
        and ArtifactRef.model_validate(record.get("method_result_ref")) == result
    )


def _selected_precomputed_result(
    ctx: ExecutionContext, selected: ArtifactRef, scm_ref: ArtifactRef
) -> CausalQueryResult:
    """Require exactly the same selected structural input on both read paths."""
    typed = CausalQueryResultRef.model_validate(selected.model_dump(mode="json"))
    result = load_causal_query_result(_ensure_ir_artifact_store(ctx.store), typed)
    parents = [
        item
        for item in ctx.store.get_manifest(selected).inputs
        if item.role == "structural_causal_model_spec"
    ]
    if len(parents) != 1 or _edge_identity(parents[0]) != _edge_identity(scm_ref):
        raise ValueError("causal ensemble result lacks its selected SCM binding")
    return result


def selected_consensus_matches(
    ctx: ExecutionContext,
    state: ExperimentState,
    graph_ref: CausalGraphModelRef,
    graph: CausalGraphModel,
) -> bool:
    """Replay the selected ensemble's structural vote, without inferring legal applicability.

    A vote is conditional on the stored model weights. This check does not
    identify an effect or certify how the weights were estimated.
    """
    try:
        selected = state.artifacts_index[ARTIFACT_CAUSAL_ENSEMBLE_REF]
        ensemble_ref = CausalModelEnsembleRef.model_validate(selected.model_dump(mode="json"))
        if not ensemble_ref.manifest_profile_sha256 or not graph_ref.manifest_profile_sha256:
            return False
        ir = _ensure_ir_artifact_store(ctx.store)
        ensemble = load_causal_model_ensemble(ir, ensemble_ref)
        count = len(ensemble.members)
        if ensemble.consensus_graph_ref != str(graph_ref.artifact_id):
            return False
        capacity = _member_capacity(state)
        if capacity.requested != count or capacity.effective != count:
            return False
        candidates, _ = _resolve_members(state)
        if len(candidates) != count:
            return False
        if not math.isclose(math.fsum(m.weight for m in ensemble.members), 1.0, rel_tol=1e-12):
            return False
        manifest = ctx.store.get_manifest(ensemble_ref)
        raw_query = state.params.get("causal_query")
        query = CausalQuery.model_validate(raw_query) if raw_query is not None else None
        required = ("scm_ref", "graph_ref") + (
            ("method_result", "method_evidence") if query is not None else ("query_result",)
        )
        roles = {"consensus_graph_ref"} | {
            f"member_{i}.{kind}" for i in range(count) for kind in required
        }
        inputs = _selected_edges(manifest.inputs, roles)
        if _edge_identity(inputs["consensus_graph_ref"]) != _edge_identity(graph_ref):
            return False
        parents = _selected_edges(
            ctx.store.get_manifest(graph_ref).inputs,
            {f"member_{i}.graph" for i in range(count)},
        )
        if graph.reconciliation_is_limited() or load_causal_graph_model(ir, graph_ref) != graph:
            return False
        votes: list[_ConsensusInput] = []
        weights: list[float] = []
        for i, member in enumerate(ensemble.members):
            candidate = candidates[i]
            edge = inputs[f"member_{i}.graph_ref"]
            scm_edge = inputs[f"member_{i}.scm_ref"]
            if member.graph_ref != str(edge.artifact_id) or (
                _edge_identity(edge) != _edge_identity(parents[f"member_{i}.graph"])
            ):
                return False
            ref = CausalGraphModelRef(
                artifact_id=edge.artifact_id, manifest_profile_sha256=edge.manifest_profile_sha256
            )
            scm_ref = StructuralCausalModelSpecRef(
                artifact_id=scm_edge.artifact_id,
                manifest_profile_sha256=scm_edge.manifest_profile_sha256,
            )
            model = load_structural_causal_model_spec(ir, scm_ref)
            member_graph = load_causal_graph_model(ir, ref)
            if candidate.scm_inline is not None:
                if candidate.scm_inline != model or ctx.store.get_manifest(scm_ref).inputs:
                    return False
            elif candidate.scm_ref is None or _edge_identity(
                profile_bound_ref(ctx.store, candidate.scm_ref)
            ) != _edge_identity(scm_edge):
                return False
            if candidate.graph_ref is not None:
                if _edge_identity(
                    profile_bound_ref(ctx.store, candidate.graph_ref)
                ) != _edge_identity(edge):
                    return False
            else:
                scm_role = f"member_{i}.scm"
                found = _selected_edges(ctx.store.get_manifest(ref).inputs, {scm_role})
                if member_graph != model.graph or _edge_identity(found[scm_role]) != _edge_identity(
                    scm_edge
                ):
                    return False
            if not _member_query_source_matches(
                ctx,
                inputs,
                i,
                ArtifactRef.model_validate(scm_ref.model_dump(mode="json")),
                query,
                candidate,
            ):
                return False
            stability, weight, method = _member_vote(ctx, candidate, member_graph, model)
            if member.bootstrap_stability != stability or member.discovery_method != method:
                return False
            weights.append(weight)
            if not _member_graph_matches(
                ctx,
                state,
                ArtifactRef.model_validate(ref.model_dump(mode="json")),
                member_graph,
                model,
            ):
                return False
            votes.append(_ConsensusInput(member, member_graph))
        total = sum(weights)
        if total <= 0.0 or any(
            vote.member.weight != weight / total
            for vote, weight in zip(votes, weights, strict=True)
        ):
            return False
        frequencies = _edge_frequencies(votes)
        if frequencies != ensemble.edge_inclusion_frequency:
            return False
        expected, dropped = _build_consensus_graph(resolved_members=votes, frequencies=frequencies)
        return not dropped and expected == graph
    except (KeyError, OSError, RuntimeError, TypeError, ValueError):
        return False


def _build_consensus_graph(
    *,
    resolved_members: list[_ConsensusInput],
    frequencies: dict[str, float],
) -> tuple[CausalGraphModel | None, list[str]]:
    if not resolved_members:
        return None, []

    template_by_key: dict[str, CausalEdge] = {}
    all_nodes: set[str] = set()
    graph_types = {item.graph.graph_type for item in resolved_members}
    for member in resolved_members:
        all_nodes.update(member.graph.nodes)
        for edge in member.graph.edges:
            template_by_key.setdefault(_edge_key(edge), edge)

    selected_keys = sorted(key for key, freq in frequencies.items() if freq >= _CONSENSUS_THRESHOLD)
    selected_edges = [template_by_key[key] for key in selected_keys if key in template_by_key]

    removed_edges: list[str] = []
    removed_edge_records: list[dict[str, Any]] = []
    while selected_edges and _has_directed_cycle(sorted(all_nodes), selected_edges):
        drop_key = min(
            (_edge_key(edge) for edge in selected_edges),
            key=lambda key: (frequencies.get(key, 0.0), key),
        )
        removed_edge = next(edge for edge in selected_edges if _edge_key(edge) == drop_key)
        selected_edges = [edge for edge in selected_edges if _edge_key(edge) != drop_key]
        removed_edges.append(drop_key)
        removed_edge_records.append(
            {
                "reason_code": "ensemble_consensus_cycle_resolution",
                "edge_frequency": frequencies.get(drop_key, 0.0),
                "edge": removed_edge.model_dump(mode="json"),
            }
        )

    if not all_nodes:
        return None, removed_edges

    graph_type = GraphType.DAG
    if GraphType.PAG in graph_types:
        graph_type = GraphType.PAG
    elif GraphType.CPDAG in graph_types:
        graph_type = GraphType.CPDAG

    consensus_graph = CausalGraphModel(
        graph_type=graph_type,
        nodes=sorted(all_nodes),
        edges=selected_edges,
        discovery_method="ensemble_consensus",
        pag_identification_policy=(
            PAGIdentificationPolicy.PROBABILISTIC
            if graph_type is GraphType.PAG
            else PAGIdentificationPolicy.CONSERVATIVE
        ),
        metadata={
            "consensus_threshold": _CONSENSUS_THRESHOLD,
            "removed_cycle_edges": removed_edges,
            "member_count": len(resolved_members),
            "reconciliation_completeness": "limited" if removed_edges else "complete",
            "causal_inference_admissibility": ("not_established" if removed_edges else "candidate"),
            "cycle_resolution": {
                "schema_version": "policyos.causal.cycle_resolution.v1",
                "status": "limited" if removed_edges else "complete",
                "evidence_complete": not removed_edges,
                "budget_exhausted": False,
                "cycle_free": True,
                "limits": {"consensus_threshold": _CONSENSUS_THRESHOLD},
                "removed_edges": removed_edge_records,
                "lagged_edges": [],
            },
        },
    )
    return consensus_graph, removed_edges


@dataclass(frozen=True)
class RunCausalEnsembleNode:
    """Run a shared causal query across an ensemble of structural models.

    The node resolves ensemble members, executes the common query for each
    candidate SCM, and persists both the ensemble artifact and an aggregated
    uncertainty envelope for downstream governance.
    """

    @property
    def spec(self) -> NodeSpec:
        return _SPEC

    def execute(self, ctx: ExecutionContext, state: ExperimentState) -> NodeOutcome:
        if state.params.get("causal_ensemble_enabled") is not True:
            return NodeOutcome(
                status="skip",
                state=state,
                events=[
                    NodeEvent(
                        level="info",
                        message="params.causal_ensemble_enabled is not true; skip ensemble build.",
                    )
                ],
            )

        try:
            capacity = _member_capacity(state)
            if capacity.effective != capacity.requested:
                return NodeOutcome(
                    status="fail",
                    state=state,
                    error=NodeError(
                        code=node_errors.ERROR_INVALID_STATE,
                        message="Causal ensemble exceeds operator capacity; no subset was evaluated.",
                        details={"member_limit": capacity.model_dump(mode="json")},
                    ),
                )
            candidates, warnings = _resolve_members(state)
        except _CAUSAL_ENSEMBLE_VALIDATION_ERRORS as exc:
            return NodeOutcome(
                status="fail",
                state=state,
                error=NodeError(
                    code=node_errors.ERROR_INVALID_STATE,
                    message=f"Invalid params.causal_ensemble_members payload: {exc}",
                ),
            )

        if not candidates:
            new_state = branch_state(state, write_paths=_SPEC.state_writes).state
            new_state.params["causal_ensemble_warning"] = (
                "No causal ensemble candidates available; ensemble node skipped."
            )
            return NodeOutcome(
                status="skip",
                state=new_state,
                events=[
                    NodeEvent(
                        level="warn",
                        message="No structural candidates for causal ensemble; skipped.",
                    )
                ],
            )

        if all(candidate.explicit_weight == 0.0 for candidate in candidates):
            return NodeOutcome(
                status="fail",
                state=state,
                error=NodeError(
                    code=node_errors.ERROR_INVALID_STATE,
                    message="Causal ensemble requires positive total weight.",
                ),
            )

        query_payload = state.params.get("causal_query")
        query: CausalQuery | None = None
        if query_payload is not None:
            try:
                query = CausalQuery.model_validate(query_payload)
            except _CAUSAL_ENSEMBLE_VALIDATION_ERRORS as exc:
                return NodeOutcome(
                    status="fail",
                    state=state,
                    error=NodeError(
                        code=node_errors.ERROR_INVALID_STATE,
                        message=f"Invalid params.causal_query payload: {exc}",
                    ),
                )

        if query is None and any(item.query_result_ref is None for item in candidates):
            new_state = branch_state(state, write_paths=_SPEC.state_writes).state
            new_state.params["causal_ensemble_warning"] = (
                "Missing params.causal_query and no member-level causal_query_result_ref fallback."
            )
            return NodeOutcome(
                status="skip",
                state=new_state,
                events=[
                    NodeEvent(
                        level="warn",
                        message=(
                            "Causal ensemble requires params.causal_query or precomputed "
                            "member query refs; skipped."
                        ),
                    )
                ],
            )

        if query is not None:
            ensure_causal_methods_registered()

        resolved_members: list[_ResolvedMember] = []
        methods: list[str] = []
        input_refs: list[InputRef] = []
        query_results_for_envelope: dict[str, list[float]] = {}
        canonical_arms: dict[str, Any] | None = None
        arms_initialized = False

        run_id = str(state.run_id)
        seed_base = _seed_base(state.params.get("random_seed", 0))

        for idx, candidate in enumerate(candidates):
            if candidate.scm_inline is not None:
                persisted_scm = persist_structural_causal_model_spec(
                    _ensure_ir_artifact_store(ctx.store),
                    candidate.scm_inline,
                )
                scm_ref = profile_bound_ref(ctx.store, persisted_scm)
                scm_ref = ArtifactRef.model_validate(scm_ref.model_dump(mode="json"))
                scm_spec = candidate.scm_inline
            elif candidate.scm_ref is not None:
                scm_spec_ref = profile_bound_ref(
                    ctx.store,
                    StructuralCausalModelSpecRef.model_validate(
                        candidate.scm_ref.model_dump(mode="json")
                    ),
                )
                scm_spec = load_structural_causal_model_spec(
                    _ensure_ir_artifact_store(ctx.store), scm_spec_ref
                )
                scm_ref = ArtifactRef.model_validate(scm_spec_ref.model_dump(mode="json"))
            else:
                return NodeOutcome(
                    status="fail",
                    state=state,
                    error=NodeError(
                        code=node_errors.ERROR_INVALID_STATE,
                        message=f"ensemble member #{idx} missing structural model reference",
                    ),
                )

            graph, graph_ref = _load_graph_for_candidate(
                ctx,
                candidate=candidate,
                scm_ref=scm_ref,
                scm_spec=scm_spec,
                member_index=idx,
            )
            try:
                source_verification_failed = not _member_graph_matches(
                    ctx, state, graph_ref, graph, scm_spec
                )
            except (KeyError, OSError, RuntimeError, TypeError, ValueError):
                source_verification_failed = True
            if graph.reconciliation_is_limited() or source_verification_failed:
                return NodeOutcome(
                    status="fail",
                    state=state,
                    error=NodeError(
                        code=node_errors.ERROR_INVALID_STATE,
                        message=(
                            f"ensemble member #{idx} causal graph has limited or unverified "
                            "cycle reconciliation; its results cannot contribute to a causal ensemble"
                        ),
                        details={
                            "member_index": idx,
                            "graph_ref": str(graph_ref.artifact_id),
                            "causal_inference_admissibility": "not_established",
                        },
                    ),
                )

            member_seed: int | None = None
            if query is not None:
                if _policy_comparator_selected(query):
                    member_seed = seed_base
                else:
                    member_seed = (
                        _seed_from_run_and_graph(run_id, graph, idx)
                        if seed_base == 0
                        else int(seed_base + idx)
                    )
                try:
                    member_inputs: list[InputRef] = []
                    query_result = _run_member_query(
                        ctx=ctx,
                        query=query,
                        scm_spec=scm_spec,
                        seed=member_seed,
                        scm_ref=scm_ref,
                        lineage_refs=member_inputs,
                    )
                    input_refs.extend(
                        item.model_copy(update={"role": f"member_{idx}.{item.role}"})
                        for item in member_inputs
                    )
                except _CAUSAL_ENSEMBLE_RUNTIME_ERRORS as exc:
                    return NodeOutcome(
                        status="fail",
                        state=state,
                        error=NodeError(
                            code=node_errors.ERROR_FOUNDRY_EXECUTE_FAILED,
                            message=f"Failed to execute member #{idx} gcm_query: {exc}",
                        ),
                    )
            else:
                assert candidate.query_result_ref is not None
                try:
                    query_result_ref = profile_bound_ref(ctx.store, candidate.query_result_ref)
                    query_result = _selected_precomputed_result(ctx, query_result_ref, scm_ref)
                    if (
                        scm_spec.source_graph is not None
                        and "temporal_observation_binding" in scm_spec.source_graph.metadata
                    ):
                        validate_source_bound_gcm_spec(scm_spec, ctx.store, scm_ref=scm_ref)
                    else:
                        validate_source_bound_gcm_spec(scm_spec, ctx.store)
                    input_refs.append(
                        input_ref_from_artifact_ref(
                            ArtifactRef.model_validate(query_result_ref.model_dump(mode="json")),
                            role=f"member_{idx}.query_result",
                        )
                    )
                except _CAUSAL_ENSEMBLE_RUNTIME_ERRORS as exc:
                    return NodeOutcome(
                        status="fail",
                        state=state,
                        error=NodeError(
                            code=node_errors.ERROR_MISSING_INPUT,
                            message=f"Failed to load causal_query_result for member #{idx}: {exc}",
                        ),
                    )

            member_arms = _canonical_contrast_arms(query_result.query)
            if not arms_initialized:
                canonical_arms = member_arms
                arms_initialized = True
            elif member_arms != canonical_arms:
                return NodeOutcome(
                    status="fail",
                    state=state,
                    error=NodeError(
                        code=node_errors.ERROR_INVALID_STATE,
                        message=(
                            "causal ensemble members carry mismatched canonical "
                            "target/comparator arms"
                        ),
                        details={
                            "expected_contrast": canonical_arms,
                            "observed_contrast": member_arms,
                            "member_index": idx,
                        },
                    ),
                )

            stability, raw_weight, discovery_method = _member_vote(ctx, candidate, graph, scm_spec)

            distribution = query_result.result_distribution or [float(query_result.result_mean)]
            query_results_for_envelope[f"member_{idx}:{graph_ref.artifact_id}"] = [
                float(x) for x in distribution
            ]
            methods.append(str(discovery_method))

            resolved_members.append(
                _ResolvedMember(
                    member=EnsembleMember(
                        graph_ref=str(graph_ref.artifact_id),
                        discovery_method=str(discovery_method),
                        weight=0.0,  # normalized below
                        bootstrap_stability=stability,
                    ),
                    graph=graph,
                    graph_artifact_ref=graph_ref,
                    query_result=query_result,
                    raw_weight=raw_weight,
                    scm_ref=scm_ref,
                    scm_spec=scm_spec,
                    replay_seed=member_seed,
                )
            )

            input_refs.append(input_ref_from_artifact_ref(scm_ref, role=f"member_{idx}.scm_ref"))
            input_refs.append(
                input_ref_from_artifact_ref(graph_ref, role=f"member_{idx}.graph_ref")
            )

        total_raw_weight = sum(item.raw_weight for item in resolved_members)
        if total_raw_weight <= 0.0:
            return NodeOutcome(
                status="fail",
                state=state,
                error=NodeError(
                    code=node_errors.ERROR_INVALID_STATE,
                    message="Resolved causal ensemble has no positive weight.",
                ),
            )

        normalized_members: list[_ResolvedMember] = []
        for item in resolved_members:
            normalized_weight = float(item.raw_weight / total_raw_weight)
            normalized_members.append(
                replace(
                    item,
                    member=item.member.model_copy(update={"weight": normalized_weight}),
                )
            )

        votes = [_ConsensusInput(item.member, item.graph) for item in normalized_members]
        edge_frequencies = _edge_frequencies(votes)
        consensus_graph, removed_cycle_edges = _build_consensus_graph(
            resolved_members=votes,
            frequencies=edge_frequencies,
        )
        consensus_graph_ref: ArtifactRef | None = None
        if consensus_graph is not None:
            graph_inputs = [
                input_ref_from_artifact_ref(item.graph_artifact_ref, role=f"member_{idx}.graph")
                for idx, item in enumerate(normalized_members)
            ]
            persisted_consensus = persist_causal_graph_model(
                _ensure_ir_artifact_store(ctx.store),
                consensus_graph,
                inputs=graph_inputs,
                return_selected_profile=True,
            )
            selected_consensus_graph_ref = profile_bound_ref(ctx.store, persisted_consensus)
            consensus_graph_ref = ArtifactRef.model_validate(
                selected_consensus_graph_ref.model_dump(mode="json")
            )
            input_refs.append(
                input_ref_from_artifact_ref(consensus_graph_ref, role="consensus_graph_ref")
            )

        ensemble = CausalModelEnsemble(
            schema_version=causal_model_ensemble_schema_version_for_member_count(
                len(normalized_members)
            ),
            members=[item.member for item in normalized_members],
            consensus_graph_ref=(
                str(consensus_graph_ref.artifact_id) if consensus_graph_ref is not None else None
            ),
            edge_inclusion_frequency=edge_frequencies,
        )
        ensemble_ref = profile_bound_ref(
            ctx.store,
            persist_causal_model_ensemble(
                _ensure_ir_artifact_store(ctx.store),
                ensemble,
                inputs=input_refs,
            ),
        )

        comparison = _conditional_model_comparison(normalized_members)
        envelope = ensemble.to_uncertainty_envelope(
            {}
            if comparison is not None and comparison.status == "scope_unmatched"
            else query_results_for_envelope
        )
        envelope_metadata = dict(envelope.metadata)
        envelope_metadata["member_limit"] = capacity.model_dump(mode="json")
        if comparison is not None:
            envelope_metadata["conditional_model_comparison"] = comparison.model_dump(mode="json")
        if canonical_arms is not None:
            envelope_metadata.update(
                {
                    "contrast_target": canonical_arms["target"],
                    "contrast_comparator": canonical_arms["comparator"],
                    "contrast_arms_match": True,
                }
            )
        member_envelopes = [
            item.query_result.to_uncertainty_envelope() for item in normalized_members
        ]
        member_gate_eligible = all(item.gate_eligible for item in member_envelopes)
        envelope_metadata["member_semantics"] = [
            {
                "distribution_family": item.distribution_family.value,
                "interval_semantics": item.interval_semantics.value,
                "gate_eligible": item.gate_eligible,
                "metadata": dict(item.metadata),
            }
            for item in member_envelopes
        ]
        if not member_gate_eligible:
            envelope_metadata["member_gate_eligible"] = False
        envelope = envelope.model_copy(
            update={
                "gate_eligible": bool(envelope.gate_eligible and member_gate_eligible),
                "metadata": envelope_metadata,
            }
        )
        envelope_ref = profile_bound_ref(
            ctx.store,
            persist_uncertainty_envelope(
                _ensure_ir_artifact_store(ctx.store),
                envelope,
                inputs=[
                    input_ref_from_artifact_ref(
                        ArtifactRef.model_validate(ensemble_ref.model_dump(mode="json")),
                        role="causal_ensemble_ref",
                    ),
                    *input_refs,
                ],
            ),
        )

        new_state = branch_state(state, write_paths=_SPEC.state_writes).state
        new_state.artifacts_index[ARTIFACT_CAUSAL_ENSEMBLE_REF] = ArtifactRef.model_validate(
            ensemble_ref.model_dump(mode="json")
        )
        new_state.artifacts_index[ARTIFACT_CAUSAL_ENSEMBLE_ENVELOPE_REF] = (
            ArtifactRef.model_validate(envelope_ref.model_dump(mode="json"))
        )
        new_state.artifacts_index[ARTIFACT_CAUSAL_ENVELOPE_REF] = ArtifactRef.model_validate(
            envelope_ref.model_dump(mode="json")
        )
        new_state.params["causal_ensemble_member_count"] = len(normalized_members)
        new_state.params["causal_ensemble_member_limit"] = capacity.model_dump(mode="json")
        new_state.params["causal_ensemble_methods"] = sorted(
            {method for method in methods if method}
        )
        if warnings or removed_cycle_edges:
            combined = [*warnings]
            if removed_cycle_edges:
                combined.append(
                    "Consensus graph had directed cycles; removed lowest-frequency edges."
                )
            new_state.params["causal_ensemble_warning"] = "; ".join(combined)
        else:
            new_state.params.pop("causal_ensemble_warning", None)

        produced: list[ArtifactRef] = [
            ArtifactRef.model_validate(ensemble_ref.model_dump(mode="json")),
            ArtifactRef.model_validate(envelope_ref.model_dump(mode="json")),
        ]
        if consensus_graph_ref is not None:
            produced.append(consensus_graph_ref)

        return NodeOutcome(
            status="ok",
            state=new_state,
            artifacts=produced,
            events=[
                NodeEvent(
                    level="info",
                    message=(
                        "Causal ensemble built: "
                        f"members={len(normalized_members)}, "
                        f"consensus_edges={len(consensus_graph.edges) if consensus_graph else 0}"
                    ),
                )
            ],
        )


__all__ = ["RunCausalEnsembleNode"]
