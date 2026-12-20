"""Cyclic identification heuristics for feedback-loop causal graphs.

The implementation is intentionally pragmatic: it provides SCC condensation,
σ-separation as a cycle-aware mixed-graph oracle, and a lightweight fixed-point
well-posedness check that can be driven either by a linear system matrix or by
a generic update function.
"""

from __future__ import annotations

import dataclasses
import json
import math
from collections.abc import Callable
from enum import Enum
from fractions import Fraction
from typing import Any, Literal

import numpy as np
from pydantic import BaseModel, ConfigDict

from polisyos.foundry.methods.catalog.causal._numeric_inputs import lossless_float_array
from polisyos.foundry.methods.catalog.causal.admg_ops import (
    canonical_scalar_query_graph,
    extract_directed_edges,
    has_directed_cycle,
    m_separation,
    tarjan_scc,
)
from polisyos.foundry.methods.catalog.causal.id_engine import (
    HedgeCertificate,
    IdentificationResult,
    IdentificationStatus,
    ProofStep,
    RequiredDataSpec,
    id_algorithm,
)
from polisyos.ir.analytics.causal_graph import CausalEdge, CausalGraphModel, EdgeMark, GraphType
from polisyos.ir.analytics.dynamic_causal_semantics import (
    DynamicReductionStatus,
    DynamicScopeStatement,
    DynamicSemanticsAttachment,
    DynamicSemanticsFamily,
    GraphicalMarkovCertificate,
    GraphicalOracleKind,
    InterventionKind,
    InterventionScope,
    SeparationClaim,
    WellPosednessStatus,
    WellPosednessWitness,
)
from polisyos.ir.analytics.estimand import DistributionDomain, EstimandAST, ExpectationNode
from polisyos.ir.analytics.frontier import materialize_phase1_frontier_sketch


class WellPosednessResult(BaseModel):
    """Result of a cyclic fixed-point well-posedness check."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    well_posed: bool
    method: Literal["exact_linear", "lipschitz_heuristic", "numerical_sampling"]
    confidence: Literal["exact", "approximate"]
    proof_status: Literal["proved", "refuted", "not_established"] = "not_established"
    lipschitz_constant: float | None = None
    warning: str | None = None


def _well_posedness_witness(
    result: WellPosednessResult,
    *,
    source_graph_ref: str | None,
    graph_content_digest: str | None,
    source_model_ref: str | None,
    solver_spec_ref: str | None,
    solver_spec_content: dict[str, Any] | None,
    linear_profile: tuple[tuple[str, ...], np.ndarray] | None,
    intervention_well_posed: bool | None,
    intervention_warning: str | None,
) -> WellPosednessWitness:
    if (
        result.proof_status == "proved"
        and intervention_well_posed is True
        and source_graph_ref is not None
        and source_model_ref is not None
        and solver_spec_ref is not None
    ):
        status = WellPosednessStatus.PROVED
        family = "linear_unique"
    elif (
        result.proof_status == "refuted"
        and source_graph_ref is not None
        and source_model_ref is not None
        and solver_spec_ref is not None
    ):
        status = WellPosednessStatus.REFUTED
        family = "linear_unique"
    else:
        status = WellPosednessStatus.HEURISTIC_BLOCKED
        family = (
            "contraction" if result.method == "lipschitz_heuristic" else "numerical_fixed_point"
        )
    evidence: dict[str, Any] = {
        "well_posed": result.well_posed,
        "proof_status": result.proof_status,
        "method": result.method,
        "confidence": result.confidence,
        "source_graph_ref": source_graph_ref,
        "graph_content_digest": graph_content_digest,
        "source_model_digest": source_model_ref,
        "solver_spec_digest": solver_spec_ref,
        "solver_spec_content": solver_spec_content,
        "intervention_well_posed": intervention_well_posed,
    }
    if linear_profile is not None:
        variables, matrix = linear_profile
        evidence["linear_system_profile"] = {
            "variables": list(variables),
            "matrix": matrix.tolist(),
            "equation_convention": "row=target,column=parent",
        }
    if result.lipschitz_constant is not None:
        evidence["lipschitz_constant"] = float(result.lipschitz_constant)
    if result.warning:
        evidence["warning"] = result.warning
    if intervention_warning:
        evidence["intervention_warning"] = intervention_warning
    return WellPosednessWitness(
        status=status,
        family=family,
        method=result.method,
        confidence=result.confidence,
        lipschitz_constant=result.lipschitz_constant,
        warning=intervention_warning or result.warning,
        evidence=evidence,
    )


def _dynamic_scope_statement(
    result: WellPosednessResult,
    *,
    sigma_ok: bool,
    intervention_well_posed: bool | None,
    source_graph_ref: str | None,
    source_model_ref: str | None,
    solver_spec_ref: str | None,
) -> DynamicScopeStatement:
    covered: tuple[str, ...]
    if (
        result.proof_status == "proved"
        and intervention_well_posed is True
        and sigma_ok
        and source_graph_ref is not None
        and source_model_ref is not None
        and solver_spec_ref is not None
    ):
        covered = ("linear_unique_cycle",)
    else:
        covered = ()
    return DynamicScopeStatement(
        covered_families=covered,
        excluded_families=(
            "sigma_separation_failed_cycle",
            "heuristic_fixed_point_only",
            "multi_equilibrium",
            "intervention_specific_non_unique_cycle",
            "unbound_linear_system_profile",
            "unsupported_soft_dynamic_interventions",
            "continuous_time_local_independence_unreduced",
        ),
        notes=(
            "A validated cyclic reduction requires a resolvable source graph artifact and an "
            "independent consumer; an in-memory digest alone leaves this candidate blocked.",
        ),
    )


def _dynamic_semantics_attachment(
    *,
    graph: CausalGraphModel,
    scm_spec: Any | None,
    linear_profile: tuple[tuple[str, ...], np.ndarray] | None,
    treatment: frozenset[str],
    outcome: frozenset[str],
    sigma_ok: bool,
    well_posed: WellPosednessResult,
    intervention_well_posed: bool | None,
    intervention_warning: str | None,
) -> DynamicSemanticsAttachment:
    graph_content_digest = _source_graph_hash(graph)
    # A digest of an in-memory projection is evidence material, not a resolvable graph artifact.
    source_graph_ref = None
    solver_spec_content = _solver_spec_content(scm_spec, linear_profile)
    solver_spec_ref = _solver_spec_hash(solver_spec_content)
    source_model_ref = _source_model_hash(graph_content_digest, solver_spec_ref)
    validated_reduction = (
        sigma_ok
        and well_posed.proof_status == "proved"
        and intervention_well_posed is True
        and source_graph_ref is not None
        and solver_spec_ref is not None
        and source_model_ref is not None
    )
    intervention_scope = InterventionScope(
        kind=InterventionKind.NODE_DO,
        targets=tuple(sorted(treatment)),
        admissible=True,
        admissibility_theorem="snapshot_node_intervention_only",
    )
    witness = _well_posedness_witness(
        well_posed,
        source_graph_ref=source_graph_ref,
        graph_content_digest=graph_content_digest,
        source_model_ref=source_model_ref,
        solver_spec_ref=solver_spec_ref,
        solver_spec_content=solver_spec_content,
        linear_profile=linear_profile,
        intervention_well_posed=intervention_well_posed,
        intervention_warning=intervention_warning,
    )
    certificate = GraphicalMarkovCertificate(
        certificate_type="sigma_separation",
        semantics_family=DynamicSemanticsFamily.IOSCM,
        graphical_oracle=GraphicalOracleKind.SIGMA,
        theorem_family="Forre-Mooij-2018",
        source_graph_ref=source_graph_ref,
        intervention_spec=intervention_scope,
        separation_claim=SeparationClaim(
            x_set=tuple(sorted(treatment)),
            y_set=tuple(sorted(outcome)),
            z_set=(),
            holds=sigma_ok,
            criterion=GraphicalOracleKind.SIGMA,
        ),
        transformation_trace=(
            "scc_condensation",
            "sigma_connection_graph",
            "do_specific_residual_scc_check",
            *(
                ("validated_linear_fixed_point_witness",)
                if validated_reduction
                else ("frontier_scope_boundary",)
            ),
        ),
        notes=(
            (
                "Graph identity, solver-spec bytes, explicit variable order, and exact linear "
                "profile are separately carried; uniqueness holds for the base and residual SCCs.",
            )
            if validated_reduction
            else (
                "Dynamic proof remains blocked because no resolvable source graph artifact is bound; "
                "the graph digest is candidate evidence only, and other proof conditions may also fail.",
            )
        ),
    )
    return DynamicSemanticsAttachment(
        semantics_family=DynamicSemanticsFamily.IOSCM,
        reduction_status=(
            DynamicReductionStatus.VALIDATED_REDUCTION
            if validated_reduction
            else DynamicReductionStatus.BLOCKED
        ),
        markov_criterion_certificate=certificate,
        well_posedness_witness=witness,
        intervention_scope=intervention_scope,
        scope_statement=_dynamic_scope_statement(
            well_posed,
            sigma_ok=sigma_ok,
            intervention_well_posed=intervention_well_posed,
            source_graph_ref=source_graph_ref,
            source_model_ref=source_model_ref,
            solver_spec_ref=solver_spec_ref,
        ),
    )


def _qualified_type(value: Any) -> str:
    value_type = type(value)
    return f"{value_type.__module__}.{value_type.__qualname__}"


def _trusted_mapping_items(value: Any) -> tuple[tuple[Any, Any], ...] | None:
    """Read exact dicts and this IR owner's verified immutable mapping type."""
    if type(value) is dict:
        return tuple(dict.items(value))
    from polisyos.ir.analytics.causal_graph import read_canonical_immutable_container

    owned = read_canonical_immutable_container(value)
    if owned is not None and owned[0] == "mapping":
        return owned[1]
    return None


def _trusted_sequence_items(value: Any) -> tuple[Any, ...] | None:
    """Read exact list/tuple values and the owner's verified frozen list."""
    if type(value) is list:
        return tuple(list.__iter__(value))
    if type(value) is tuple:
        return tuple(tuple.__iter__(value))
    from polisyos.ir.analytics.causal_graph import read_canonical_immutable_container

    owned = read_canonical_immutable_container(value)
    if owned is not None and owned[0] == "list":
        return owned[1]
    return None


def _declared_spec_fields(value: Any) -> dict[str, Any] | None:
    """Read stored declared fields without invoking arbitrary properties."""
    if isinstance(value, BaseModel):
        try:
            raw = object.__getattribute__(value, "__dict__")
        except AttributeError:
            return None
        if type(raw) is not dict:
            return None
        names = tuple(type(value).model_fields)
        if any(name not in raw for name in names):
            return None
        return {name: dict.__getitem__(raw, name) for name in names}
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        try:
            raw = object.__getattribute__(value, "__dict__")
        except AttributeError:
            return None
        if type(raw) is not dict:
            return None
        names = tuple(field.name for field in dataclasses.fields(value))
        if any(name not in raw for name in names):
            return None
        return {name: dict.__getitem__(raw, name) for name in names}
    return None


def _plain_dynamic_value(value: Any) -> Any:
    """Copy supported immutable containers into plain data for numeric parsing."""
    if isinstance(value, np.ndarray):
        return value
    if isinstance(value, np.generic):
        return value.item()
    items = _trusted_mapping_items(value)
    if items is not None:
        if any(type(key) is not str for key, _ in items):
            raise TypeError("dynamic metadata keys must be strings")
        return {key: _plain_dynamic_value(item) for key, item in items}
    sequence = _trusted_sequence_items(value)
    if sequence is not None:
        if type(value) is tuple:
            return tuple(_plain_dynamic_value(item) for item in sequence)
        return [_plain_dynamic_value(item) for item in sequence]
    if value is None or type(value) in {bool, int, float, str}:
        return value
    raise TypeError(f"unsupported dynamic metadata value: {_qualified_type(value)}")


def _hashable_dynamic_value(value: Any) -> Any:
    """Encode supported solver metadata with collision-resistant type tags."""
    if isinstance(value, np.ndarray):
        if value.dtype.kind not in "biuf" or value.size > 4096:
            raise TypeError("dynamic array metadata is outside the content-addressable profile")
        if value.dtype.kind == "f" and not bool(np.isfinite(value).all()):
            raise ValueError("dynamic array metadata contains a non-finite value")
        return {
            "kind": "numpy.ndarray",
            "dtype": value.dtype.str,
            "shape": list(value.shape),
            "values": _hashable_dynamic_value(value.tolist()),
        }
    if isinstance(value, np.generic):
        return {
            "kind": "numpy.scalar",
            "dtype": value.dtype.str,
            "value": _hashable_dynamic_value(value.item()),
        }
    if callable(value):
        raise TypeError("opaque executable metadata has no content identity")
    if isinstance(value, Enum):
        return {
            "kind": "enum",
            "type": _qualified_type(value),
            "value": _hashable_dynamic_value(value.value),
        }
    declared_fields = _declared_spec_fields(value)
    if declared_fields is not None:
        return {
            "kind": "pydantic" if isinstance(value, BaseModel) else "dataclass",
            "type": _qualified_type(value),
            "fields": _hashable_dynamic_value(declared_fields),
        }
    mapping = _trusted_mapping_items(value)
    if mapping is not None:
        if any(type(key) is not str for key, _ in mapping):
            raise TypeError("dynamic metadata keys must be strings")
        return {
            "kind": "dict",
            "items": [[key, _hashable_dynamic_value(item)] for key, item in sorted(mapping)],
        }
    sequence = _trusted_sequence_items(value)
    if sequence is not None:
        return {
            "kind": "tuple" if type(value) is tuple else "list",
            "items": [_hashable_dynamic_value(item) for item in sequence],
        }
    if type(value) in {set, frozenset}:
        encoded = [_hashable_dynamic_value(item) for item in value]
        encoded.sort(
            key=lambda item: json.dumps(
                item, sort_keys=True, separators=(",", ":"), ensure_ascii=False
            )
        )
        return {"kind": "set" if type(value) is set else "frozenset", "items": encoded}
    if value is None:
        return {"kind": "none"}
    if type(value) is bool:
        return {"kind": "bool", "value": value}
    if type(value) is int:
        return {"kind": "int", "value": str(value)}
    if type(value) is float:
        if not math.isfinite(value):
            raise ValueError("dynamic metadata contains a non-finite value")
        return {"kind": "float", "value": value.hex()}
    if type(value) is str:
        return {"kind": "str", "value": value}
    raise TypeError(f"unsupported dynamic metadata value: {_qualified_type(value)}")


def _canonical_sha256(payload: Any) -> str:
    import hashlib

    encoded = json.dumps(
        payload,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _source_graph_hash(graph: CausalGraphModel) -> str | None:
    """Hash the canonical graph evidence without conflating solver provenance."""
    from polisyos.foundry.methods.catalog.causal.admg_ops import (
        canonical_causal_graph_snapshot,
    )

    try:
        canonical = canonical_causal_graph_snapshot(graph)
        graph_payload = BaseModel.model_dump(canonical, mode="python")
        metadata = graph_payload.get("metadata")
        if type(metadata) is dict:
            graph_payload["metadata"] = {
                key: value
                for key, value in metadata.items()
                if key not in {"well_posedness_spec", "scm_spec"}
            }
        payload = {
            "kind": "polisyos.dynamic-graph-evidence.v1",
            "graph": _hashable_dynamic_value(graph_payload),
        }
        return _canonical_sha256(payload)
    except (OverflowError, TypeError, ValueError):
        return None


def _solver_spec_content(
    spec: Any,
    profile: tuple[tuple[str, ...], np.ndarray] | None,
) -> dict[str, Any] | None:
    if profile is None:
        return None
    try:
        variables, matrix = profile
        current_variables = _spec_linear_variables(spec)
        current_matrix = _spec_linear_matrix(spec)
        if (
            current_variables != variables
            or current_matrix is None
            or current_matrix.shape != matrix.shape
            or not np.array_equal(current_matrix, matrix)
        ):
            return None
        lossless_matrix = lossless_float_array(current_matrix, ndim=2)
        if lossless_matrix is None or not np.array_equal(lossless_matrix, matrix):
            return None
        return {
            "kind": "polisyos.linear-solver-evidence.v1",
            "spec": _hashable_dynamic_value(spec),
            "profile": {
                "variables": list(variables),
                "matrix": _hashable_dynamic_value(matrix),
                "equation_convention": "row=target,column=parent",
            },
        }
    except (OverflowError, TypeError, ValueError):
        return None


def _solver_spec_hash(content: dict[str, Any] | None) -> str | None:
    if content is None:
        return None
    try:
        return _canonical_sha256(content)
    except (OverflowError, TypeError, ValueError):
        return None


def _source_model_hash(
    graph_content_digest: str | None,
    solver_spec_ref: str | None,
) -> str | None:
    if graph_content_digest is None or solver_spec_ref is None:
        return None
    try:
        return _canonical_sha256(
            {
                "kind": "polisyos.dynamic-model-evidence.v1",
                "graph_content_digest": graph_content_digest,
                "solver_spec_ref": solver_spec_ref,
            }
        )
    except (OverflowError, TypeError, ValueError):
        return None


def _legacy_source_graph_hash(graph: CausalGraphModel) -> str:
    """Preserve the historical sigma-view hash alias for existing consumers.

    This legacy string form remains descriptive only. Proof authority uses the
    collision-resistant, type-tagged ``source_graph_ref``.
    """
    import hashlib

    payload = graph.model_dump(mode="python")
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def _mapping_lookup(value: Any, key: str) -> Any:
    items = _trusted_mapping_items(value)
    if items is None:
        return None
    return next((item for name, item in items if name == key), None)


def _resolve_spec(graph: CausalGraphModel, scm_spec: Any | None) -> Any | None:
    if scm_spec is not None:
        return scm_spec
    metadata = graph.metadata
    resolved = _mapping_lookup(metadata, "well_posedness_spec")
    if resolved is not None:
        return resolved
    return _mapping_lookup(metadata, "scm_spec")


def _spec_fields(spec: Any) -> dict[str, Any] | None:
    mapping = _trusted_mapping_items(spec)
    if mapping is not None:
        if any(type(key) is not str for key, _ in mapping):
            return None
        return {key: value for key, value in mapping}
    return _declared_spec_fields(spec)


def _spec_has_linear_matrix(spec: Any) -> bool:
    if isinstance(spec, np.ndarray):
        return True
    fields = _spec_fields(spec)
    return fields is not None and any(
        key in fields for key in ("linear_system_matrix", "coefficient_matrix", "A")
    )


def _spec_linear_matrix(spec: Any) -> np.ndarray | None:
    if isinstance(spec, np.ndarray):
        return spec
    fields = _spec_fields(spec)
    if fields is None:
        return None
    keys = [key for key in ("linear_system_matrix", "coefficient_matrix", "A") if key in fields]
    if len(keys) != 1:
        return None
    try:
        value = _plain_dynamic_value(fields[keys[0]])
        # Homogeneous inference can silently round an integer in a mixed
        # sequence before the lossless check sees the source coefficient.
        return value if isinstance(value, np.ndarray) else np.asarray(value, dtype=object)
    except (TypeError, ValueError, OverflowError):
        return None


def _spec_linear_variables(spec: Any) -> tuple[str, ...] | None:
    fields = _spec_fields(spec)
    if fields is None or "linear_system_variables" not in fields:
        return None
    raw = fields["linear_system_variables"]
    sequence = _trusted_sequence_items(raw)
    if sequence is None or any(type(name) is not str for name in sequence):
        return ()
    return tuple(sequence)


def _spec_update_fn(spec: Any) -> Callable[[Any], Any] | None:
    if callable(spec):
        return spec
    if isinstance(spec, dict):
        for key in ("fixed_point_fn", "update_fn", "solver_fn"):
            fn = spec.get(key)
            if callable(fn):
                return fn
    for key in ("fixed_point_fn", "update_fn", "solver_fn"):
        fn = getattr(spec, key, None)
        if callable(fn):
            return fn
    return None


def _as_numeric_vector(value: Any) -> np.ndarray:
    arr = np.asarray(value, dtype=float)
    if arr.ndim == 0:
        arr = arr.reshape(1)
    return arr.astype(float)


def _multi_start_fixed_point_search(
    update_fn: Callable[[Any], Any],
    *,
    n_starts: int = 50,
    max_iterations: int = 100,
    tol: float = 1e-6,
) -> tuple[list[np.ndarray], bool]:
    """Return distinct fixed points found from deterministic multi-start search."""
    seeds = np.linspace(-2.0, 2.0, num=n_starts)
    found: list[np.ndarray] = []
    converged = True

    for seed in seeds:
        current = _as_numeric_vector(seed)
        for _ in range(max_iterations):
            nxt = _as_numeric_vector(update_fn(current if current.size > 1 else float(current[0])))
            if nxt.shape != current.shape:
                nxt = nxt.reshape(current.shape)
            if float(np.max(np.abs(nxt - current))) < tol:
                current = nxt
                break
            current = nxt
        else:
            converged = False

        if not any(float(np.max(np.abs(current - prev))) < 5 * tol for prev in found):
            found.append(current.copy())

    return found, converged


def _structural_cyclic_projection(graph: CausalGraphModel) -> CausalGraphModel:
    """Detach structural endpoints from source metadata before graph primitives."""
    return CausalGraphModel.model_construct(
        schema_version=graph.schema_version,
        graph_type=graph.graph_type,
        nodes=list(graph.nodes),
        edges=[
            CausalEdge(
                src=edge.src,
                dst=edge.dst,
                mark_src=edge.mark_src,
                mark_dst=edge.mark_dst,
                lag=edge.lag,
            )
            for edge in graph.edges
        ],
        discovery_method=graph.discovery_method,
        skg_version_id=graph.skg_version_id,
        pag_identification_policy=graph.pag_identification_policy,
        id_confidence_under_pag=graph.id_confidence_under_pag,
        metadata={},
    )


def build_sigma_connection_graph(graph: CausalGraphModel) -> CausalGraphModel:
    """Return a sigma-connection graph preserving source metadata and provenance."""
    legacy_source_hash = _legacy_source_graph_hash(graph)
    source_graph = canonical_scalar_query_graph(graph)
    structural_graph = _structural_cyclic_projection(source_graph)
    sccs = tarjan_scc(structural_graph)

    seen: set[tuple[str, str, EdgeMark, EdgeMark, int | None]] = set()
    edges: list[CausalEdge] = []
    for edge in source_graph.edges:
        sig = (edge.src, edge.dst, edge.mark_src, edge.mark_dst, edge.lag)
        if sig not in seen:
            seen.add(sig)
            edges.append(edge)

    for component in sccs:
        if len(component) < 2:
            continue
        ordered = sorted(component)
        for i, src in enumerate(ordered):
            for dst in ordered[i + 1 :]:
                sig = (src, dst, EdgeMark.ARROW, EdgeMark.ARROW, None)
                if sig in seen:
                    continue
                seen.add(sig)
                edges.append(
                    CausalEdge(
                        src=src,
                        dst=dst,
                        mark_src=EdgeMark.ARROW,
                        mark_dst=EdgeMark.ARROW,
                    )
                )

    source_graph_ref = _source_graph_hash(source_graph)
    derived_metadata = dict(source_graph.metadata)
    derived_metadata.update(
        {
            "derived_view": "sigma_connection",
            "source_graph_hash": legacy_source_hash,
            "source_graph_content_digest": source_graph_ref,
            "sigma_sccs": [sorted(component) for component in sccs],
        }
    )
    return CausalGraphModel.model_construct(
        schema_version=structural_graph.schema_version,
        graph_type=GraphType.ADMG,
        nodes=list(structural_graph.nodes),
        edges=edges,
        discovery_method=structural_graph.discovery_method,
        skg_version_id=structural_graph.skg_version_id,
        pag_identification_policy=structural_graph.pag_identification_policy,
        id_confidence_under_pag=structural_graph.id_confidence_under_pag,
        metadata=derived_metadata,
    )


def sigma_separation(
    graph: CausalGraphModel,
    x_set: frozenset[str],
    y_set: frozenset[str],
    z_set: frozenset[str],
) -> bool:
    """Apply M-separation to the sigma graph's structural projection."""
    node_set = set(graph.nodes)
    missing = (x_set | y_set | z_set) - node_set
    if missing:
        raise ValueError(f"Unknown nodes in sigma_separation query: {sorted(missing)}")
    sigma_graph = build_sigma_connection_graph(graph)
    structural_graph = CausalGraphModel.model_construct(
        schema_version=sigma_graph.schema_version,
        graph_type=sigma_graph.graph_type,
        nodes=list(sigma_graph.nodes),
        edges=[
            CausalEdge(
                src=edge.src,
                dst=edge.dst,
                mark_src=edge.mark_src,
                mark_dst=edge.mark_dst,
                lag=edge.lag,
            )
            for edge in sigma_graph.edges
        ],
        discovery_method=sigma_graph.discovery_method,
        skg_version_id=sigma_graph.skg_version_id,
        pag_identification_policy=sigma_graph.pag_identification_policy,
        id_confidence_under_pag=sigma_graph.id_confidence_under_pag,
        metadata={},
    )
    return m_separation(structural_graph, x_set, y_set, z_set)


def _linear_matrix_profile(
    graph: CausalGraphModel,
    spec: Any | None,
) -> tuple[tuple[str, ...], np.ndarray] | None:
    """Bind a numeric matrix to the graph's named cyclic variables and edges."""
    if spec is None:
        return None
    fields = _spec_fields(spec)
    if fields is None:
        return None
    # A solver callback alongside a matrix makes the operative semantics ambiguous.
    if any(callable(fields.get(key)) for key in ("fixed_point_fn", "update_fn", "solver_fn")):
        return None
    variables = _spec_linear_variables(spec)
    raw_matrix = _spec_linear_matrix(spec)
    if variables is None or not variables or raw_matrix is None:
        return None
    if any(type(name) is not str or not name for name in variables):
        return None
    if len(set(variables)) != len(variables):
        return None
    matrix = lossless_float_array(raw_matrix, ndim=2)
    if matrix is None or matrix.shape != (len(variables), len(variables)):
        return None

    structural = _structural_cyclic_projection(graph)
    cyclic_nodes = frozenset(
        name
        for component in tarjan_scc(structural)
        if len(component) > 1
        or any(edge.src == edge.dst and edge.src in component for edge in structural.edges)
        for name in component
    )
    if set(variables) != set(cyclic_nodes):
        return None
    for edge in structural.edges:
        if edge.src in cyclic_nodes and edge.dst in cyclic_nodes and edge.lag not in (None, 0):
            return None

    directed_edges = set(extract_directed_edges(structural))
    for row, target in enumerate(variables):
        for column, parent in enumerate(variables):
            if matrix[row, column] != 0.0 and (parent, target) not in directed_edges:
                return None
    matrix.setflags(write=False)
    return variables, matrix


def _exact_matrix_invertible(matrix: np.ndarray) -> bool | None:
    """Determine nonsingularity over the exact rationals represented by floats."""
    array = np.asarray(matrix)
    if array.ndim != 2 or array.shape[0] != array.shape[1]:
        return None
    size = int(array.shape[0])
    if size > 16:
        return None
    try:
        numeric = np.asarray(array, dtype=float)
    except (TypeError, ValueError, OverflowError):
        return None
    if not bool(np.isfinite(numeric).all()):
        return None
    work = [
        [Fraction.from_float(float(numeric[row, column])) for column in range(size)]
        for row in range(size)
    ]
    for column in range(size):
        pivot = next((row for row in range(column, size) if work[row][column]), None)
        if pivot is None:
            return False
        if pivot != column:
            work[column], work[pivot] = work[pivot], work[column]
        pivot_value = work[column][column]
        for row in range(column + 1, size):
            if not work[row][column]:
                continue
            factor = work[row][column] / pivot_value
            for trailing in range(column + 1, size):
                work[row][trailing] -= factor * work[column][trailing]
            work[row][column] = Fraction(0)
    return True


def well_posedness_check(
    graph: CausalGraphModel,
    scm_spec: Any | None = None,
) -> WellPosednessResult:
    """Check uniqueness using an explicitly named, immutable linear profile."""
    spec = _resolve_spec(graph, scm_spec)
    return _check_resolved_uniqueness(spec, _linear_matrix_profile(graph, spec))


def _check_resolved_uniqueness(
    spec: Any,
    profile: tuple[tuple[str, ...], np.ndarray] | None,
) -> WellPosednessResult:
    if _spec_has_linear_matrix(spec):
        if profile is None:
            return WellPosednessResult(
                well_posed=False,
                method="exact_linear",
                confidence="approximate",
                proof_status="not_established",
                warning=(
                    "linear_system_matrix must bind every cyclic node to an explicit "
                    "variable order, finite coefficients, and directed edges"
                ),
            )
        variables, linear_matrix = profile
        invertible = _exact_matrix_invertible(np.eye(len(variables), dtype=float) - linear_matrix)
        if invertible is None:
            return WellPosednessResult(
                well_posed=False,
                method="exact_linear",
                confidence="approximate",
                proof_status="not_established",
                warning="exact rational uniqueness checks are limited to 16 cycle variables",
            )
        return WellPosednessResult(
            well_posed=invertible,
            method="exact_linear",
            confidence="exact",
            proof_status="proved" if invertible else "refuted",
            lipschitz_constant=float(np.linalg.norm(linear_matrix, ord=2)),
            warning=None if invertible else "det(I - A) is exactly zero for the bound matrix",
        )

    update_fn = _spec_update_fn(spec)
    if update_fn is None:
        return WellPosednessResult(
            well_posed=True,
            method="lipschitz_heuristic",
            confidence="approximate",
            proof_status="not_established",
            warning="No fixed-point specification supplied; assuming locally well posed.",
        )

    fixed_points, converged = _multi_start_fixed_point_search(update_fn)
    unique_fixed_points = len(fixed_points)
    if unique_fixed_points > 1:
        return WellPosednessResult(
            well_posed=False,
            method="numerical_sampling",
            confidence="approximate",
            proof_status="not_established",
            warning=f"Multiple fixed points found ({unique_fixed_points}); uniqueness is not established.",
        )

    lipschitz_constant = None
    if isinstance(spec, dict):
        lipschitz_constant = spec.get("lipschitz_constant")
    else:
        lipschitz_constant = getattr(spec, "lipschitz_constant", None)

    if lipschitz_constant is not None:
        try:
            lipschitz_value = float(lipschitz_constant)
        except (TypeError, ValueError):
            lipschitz_value = None
        else:
            return WellPosednessResult(
                well_posed=lipschitz_value < 1.0 and converged,
                method="lipschitz_heuristic",
                confidence="approximate",
                proof_status="not_established",
                lipschitz_constant=lipschitz_value,
                warning=(
                    None
                    if lipschitz_value < 1.0 and converged
                    else "Lipschitz heuristic did not guarantee a unique fixed point."
                ),
            )

    return WellPosednessResult(
        well_posed=converged,
        method="numerical_sampling",
        confidence="approximate",
        proof_status="not_established",
        warning=None if converged else "Fixed-point iteration did not converge from all starts.",
    )


def _intervention_linear_system_check(
    graph: CausalGraphModel,
    spec: Any,
    treatment: frozenset[str],
    *,
    profile: tuple[tuple[str, ...], np.ndarray] | None = None,
) -> tuple[bool | None, str | None]:
    """Check exact linear uniqueness for every cycle SCC left by do(treatment)."""
    profile = profile or _linear_matrix_profile(graph, spec)
    if profile is None:
        return None, "Exact intervention-specific matrix profile is not established."
    variables, matrix = profile
    directed = extract_directed_edges(_structural_cyclic_projection(graph))
    residual_edges = {(source, target) for source, target in directed if target not in treatment}
    residual_graph = CausalGraphModel.model_construct(
        schema_version=graph.schema_version,
        graph_type=graph.graph_type,
        nodes=list(graph.nodes),
        edges=[
            CausalEdge(
                src=source,
                dst=target,
                mark_src=EdgeMark.TAIL,
                mark_dst=EdgeMark.ARROW,
            )
            for source, target in sorted(residual_edges)
        ],
        discovery_method=graph.discovery_method,
        skg_version_id=graph.skg_version_id,
        pag_identification_policy=graph.pag_identification_policy,
        id_confidence_under_pag=graph.id_confidence_under_pag,
        metadata={},
    )
    index = {name: position for position, name in enumerate(variables)}
    for component in tarjan_scc(residual_graph):
        cyclic = len(component) > 1 or any(
            source == target and source in component for source, target in residual_edges
        )
        if not cyclic:
            continue
        positions = [index[name] for name in sorted(component)]
        block = matrix[np.ix_(positions, positions)]
        invertible = _exact_matrix_invertible(np.eye(len(positions), dtype=float) - block)
        if invertible is None:
            return None, "Exact residual-cycle uniqueness exceeds the 16-variable profile limit."
        if not invertible:
            names = ", ".join(sorted(component))
            return False, (
                f"do({', '.join(sorted(treatment))}) leaves an exactly singular residual cycle "
                f"on {{{names}}}: det(I - A_block) is zero"
            )
    return True, None


def _component_for_nodes(
    sccs: list[frozenset[str]], nodes: frozenset[str]
) -> frozenset[str] | None:
    for comp in sccs:
        if nodes & comp:
            return comp
    return None


def cyclic_id_algorithm(
    treatment: frozenset[str],
    outcome: frozenset[str],
    graph: CausalGraphModel,
    *,
    scm_spec: Any | None = None,
    dataset_ref: str | None = None,
    domain: DistributionDomain = DistributionDomain.SOURCE,
    _depth: int = 0,
) -> IdentificationResult:
    """Heuristic cyclic ID engine.

    The algorithm first collapses SCCs, then uses σ-separation and a fixed-point
    well-posedness check to decide whether the query can be routed to a symbolic
    estimand. The result is marked experimental via the algorithm_version.
    """
    source_graph = canonical_scalar_query_graph(graph)
    graph = _structural_cyclic_projection(source_graph)
    trace: list[str] = [
        f"[depth={_depth}] cyclic_id_algorithm(X={sorted(treatment)}, Y={sorted(outcome)})"
    ]
    proof_steps: list[ProofStep] = [
        ProofStep(
            rule_name="CYCLIC_START",
            antecedent_vars=tuple(sorted(treatment)),
            consequent_vars=tuple(sorted(outcome)),
            applied_to_graph_state="experimental cyclic identification entry point",
            depth=_depth,
        )
    ]

    if not has_directed_cycle(graph):
        trace.append(f"[depth={_depth}] no directed cycle detected; delegating to id_algorithm")
        inner = id_algorithm(
            treatment=treatment,
            outcome=outcome,
            graph=source_graph,
            dataset_ref=dataset_ref,
            domain=domain,
            _depth=_depth,
            _trace=trace,
        )
        return dataclasses.replace(
            inner,
            algorithm_version="cyclic_id_scoped_v1",
            trace=list(inner.trace),
            proof_steps=proof_steps + list(inner.proof_steps),
        )

    sccs = tarjan_scc(graph)
    cycle_component = _component_for_nodes(sccs, treatment | outcome)
    if cycle_component is None:
        cycle_component = next((comp for comp in sccs if len(comp) > 1), frozenset(graph.nodes))

    trace.append(f"[depth={_depth}] SCCs={[sorted(comp) for comp in sccs]}")
    proof_steps.append(
        ProofStep(
            rule_name="CYCLIC_SCC",
            antecedent_vars=tuple(sorted(cycle_component)),
            consequent_vars=tuple(sorted(cycle_component)),
            applied_to_graph_state="Tarjan SCC condensation for feedback loop handling",
            depth=_depth,
        )
    )

    resolved_spec = _resolve_spec(source_graph, scm_spec)
    linear_profile = _linear_matrix_profile(source_graph, resolved_spec)
    well_posed = _check_resolved_uniqueness(resolved_spec, linear_profile)
    intervention_well_posed, intervention_warning = _intervention_linear_system_check(
        source_graph,
        resolved_spec,
        treatment,
        profile=linear_profile,
    )
    trace.append(
        f"[depth={_depth}] well_posed={well_posed.well_posed} "
        f"proof_status={well_posed.proof_status} method={well_posed.method}"
    )
    if intervention_warning:
        trace.append(f"[depth={_depth}] intervention_profile={intervention_warning}")
    proof_steps.append(
        ProofStep(
            rule_name="CYCLIC_WELL_POSED",
            antecedent_vars=tuple(sorted(cycle_component)),
            consequent_vars=tuple(sorted(cycle_component)),
            applied_to_graph_state=well_posed.warning or well_posed.method,
            depth=_depth,
        )
    )

    sigma_ok = sigma_separation(graph, treatment, outcome, frozenset())
    dynamic_semantics = _dynamic_semantics_attachment(
        graph=source_graph,
        scm_spec=resolved_spec,
        linear_profile=linear_profile,
        treatment=treatment,
        outcome=outcome,
        sigma_ok=sigma_ok,
        well_posed=well_posed,
        intervention_well_posed=intervention_well_posed,
        intervention_warning=intervention_warning,
    )
    if not sigma_ok:
        trace.append(
            f"[depth={_depth}] sigma-separation failed; continuing with fixed-point heuristic"
        )
        proof_steps.append(
            ProofStep(
                rule_name="CYCLIC_SIGMA_WARN",
                antecedent_vars=tuple(sorted(treatment)),
                consequent_vars=tuple(sorted(outcome)),
                applied_to_graph_state="σ-separation failed, but the feedback loop may still be well posed",
                depth=_depth,
            )
        )

    witness_evidence = dynamic_semantics.well_posedness_witness.evidence
    exact_negative_is_bound = (
        well_posed.proof_status == "refuted"
        and dynamic_semantics.markov_criterion_certificate.source_graph_ref is not None
        and witness_evidence.get("source_model_digest") is not None
        and witness_evidence.get("solver_spec_digest") is not None
        and witness_evidence.get("linear_system_profile") is not None
    )
    if exact_negative_is_bound:
        trace.append(f"[depth={_depth}] bound exact profile refutes fixed-point uniqueness")
        proof_steps.append(
            ProofStep(
                rule_name="CYCLIC_NON_WELL_POSED",
                antecedent_vars=tuple(sorted(cycle_component)),
                consequent_vars=tuple(sorted(cycle_component)),
                applied_to_graph_state=well_posed.warning or "exactly singular fixed-point system",
                depth=_depth,
            )
        )
        cert = HedgeCertificate(
            treatment=treatment,
            outcome=outcome,
            hedge_forest=cycle_component,
            hedge_root=cycle_component,
            c_component_witness=cycle_component,
            description=well_posed.warning or "Cyclic system not well posed",
            required_data=RequiredDataSpec(
                missing_distributions=(),
                alternative_identification=(
                    "The content-bound linear fixed-point system is singular; "
                    "its solution is not unique."
                ),
            ),
        )
        return IdentificationResult(
            status=IdentificationStatus.HEDGE_FOUND,
            estimand_ast=None,
            hedge_certificate=cert,
            trace=trace,
            required_distributions=[],
            algorithm_version="cyclic_id_scoped_v1",
            proof_steps=proof_steps,
            metadata={"dynamic_semantics": dynamic_semantics.model_dump(mode="json")},
        )
    if not well_posed.well_posed and well_posed.method == "numerical_sampling":
        trace.append(
            f"[depth={_depth}] numerical search found multiple candidates; uniqueness is unproved"
        )
        proof_steps.append(
            ProofStep(
                rule_name="CYCLIC_FIXED_POINT_UNCERTAIN",
                antecedent_vars=tuple(sorted(cycle_component)),
                consequent_vars=tuple(sorted(cycle_component)),
                applied_to_graph_state=well_posed.warning
                or "numerical uniqueness is unestablished",
                depth=_depth,
            )
        )
    elif well_posed.proof_status == "refuted":
        trace.append(
            f"[depth={_depth}] exact refutation lacks content-bound source evidence; authority blocked"
        )
        proof_steps.append(
            ProofStep(
                rule_name="CYCLIC_NEGATIVE_IDENTITY_UNAVAILABLE",
                antecedent_vars=tuple(sorted(cycle_component)),
                consequent_vars=tuple(sorted(cycle_component)),
                applied_to_graph_state="Exact numeric result has no resolved graph and solver-spec identity.",
                depth=_depth,
            )
        )

    validated_reduction = (
        dynamic_semantics.reduction_status is DynamicReductionStatus.VALIDATED_REDUCTION
    )
    if not validated_reduction:
        known_limitations = []
        if not sigma_ok:
            known_limitations.append("sigma_separation_failed")
        if well_posed.proof_status != "proved":
            known_limitations.append("base_linear_uniqueness_not_proved")
        if intervention_well_posed is not True:
            known_limitations.append("intervention_specific_uniqueness_not_proved")
        if dynamic_semantics.markov_criterion_certificate.source_graph_ref is None:
            known_limitations.append("source_graph_artifact_binding_unavailable")
        if dynamic_semantics.well_posedness_witness.evidence.get("solver_spec_digest") is None:
            known_limitations.append("solver_spec_content_identity_unavailable")
        frontier_sketch = materialize_phase1_frontier_sketch(
            stage_id="4.4",
            family="cyclic_sigma_certificate",
            sketch_type="scope_split",
            hypothesis=(
                "Validated cyclic proofs currently require exact linear-unique well-posedness and sigma success."
            ),
            known_limitations=known_limitations or ["validated_reduction_unavailable"],
            metadata={
                "cycle_component": sorted(cycle_component),
                "sigma_ok": sigma_ok,
                "well_posed_method": well_posed.method,
                "well_posed_confidence": well_posed.confidence,
                "well_posed_proof_status": well_posed.proof_status,
                "intervention_well_posed": intervention_well_posed,
            },
        )
        trace.append(
            f"[depth={_depth}] cyclic query left at frontier boundary; validated reduction unavailable"
        )
        proof_steps.append(
            ProofStep(
                rule_name="CYCLIC_FRONTIER_BOUNDARY",
                antecedent_vars=tuple(sorted(cycle_component)),
                consequent_vars=tuple(sorted(outcome)),
                applied_to_graph_state=(
                    "Validated cyclic reduction unavailable; escalate to oracle/research path."
                ),
                depth=_depth,
            )
        )
        return IdentificationResult(
            status=IdentificationStatus.ORACLE_NEEDED,
            estimand_ast=None,
            hedge_certificate=None,
            trace=trace,
            required_distributions=[],
            algorithm_version="cyclic_id_scoped_v1",
            proof_steps=proof_steps,
            metadata={
                "dynamic_semantics": dynamic_semantics.model_dump(mode="json"),
                "frontier_sketch": frontier_sketch.model_dump(mode="json"),
                "frontier_reason": "validated_reduction_unavailable",
            },
        )

    representative_outcome = next(iter(sorted(outcome)))
    representative_treatment = (
        next(iter(sorted(treatment))) if treatment else representative_outcome
    )
    ast = EstimandAST(
        query_str=f"E[{representative_outcome} | cyclic do({representative_treatment})]",
        root=ExpectationNode(
            outcome=representative_outcome,
            conditioning=tuple(sorted(treatment)),
            intervention_set=tuple(sorted(treatment)),
            domain=domain,
            dataset_ref=dataset_ref,
        ),
        treatment=representative_treatment,
        outcome=representative_outcome,
        all_variables=tuple(sorted(graph.nodes)),
        identification_method=(
            f"cyclic_id|scc={','.join(sorted(cycle_component))}|solver={well_posed.method}"
        ),
    )
    proof_steps.append(
        ProofStep(
            rule_name="CYCLIC_SOLVER",
            antecedent_vars=tuple(sorted(cycle_component)),
            consequent_vars=tuple(sorted(outcome)),
            applied_to_graph_state="validated linear fixed-point route accepted",
            depth=_depth,
        )
    )
    trace.append(f"[depth={_depth}] cyclic_id identified on validated Phase 1 slice")
    return IdentificationResult(
        status=IdentificationStatus.IDENTIFIED,
        estimand_ast=ast,
        hedge_certificate=None,
        trace=trace,
        required_distributions=[],
        algorithm_version="cyclic_id_scoped_v1",
        proof_steps=proof_steps,
        metadata={"dynamic_semantics": dynamic_semantics.model_dump(mode="json")},
    )


__all__ = [
    "WellPosednessResult",
    "build_sigma_connection_graph",
    "cyclic_id_algorithm",
    "sigma_separation",
    "well_posedness_check",
]
