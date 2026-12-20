"""Execute an observed conditional law from one selected Fabric capture."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

import numpy as np

from polisyos.core.artifacts import ArtifactRef

if TYPE_CHECKING:
    from polisyos.core.artifacts import ArtifactStore
    from polisyos.foundry.methods.catalog.causal.estimand_compiler import (
        ExecutorGraph,
        ExecutorNode,
    )

_METHOD = "causal.nuisance.empirical_conditional_law"
_VERSION = "1.0.0"


class _ObservedConditionalLawRefusal(ValueError):
    def __init__(self, code: str) -> None:
        self.code = code
        super().__init__(code)


@dataclass(frozen=True)
class _ObservedConditionalLaw:
    fetch_receipt_ref: ArtifactRef
    payload_ref: ArtifactRef
    fetched_at: str
    source_row_count: int
    assignments: tuple[tuple[str, float], ...]
    columns: tuple[str, ...]
    atoms: tuple[tuple[float, ...], ...]

    def audit_projection(self) -> dict[str, Any]:
        return {
            "status": "candidate",
            "policy_authority": False,
            "evidence_scope": "retained_observational_sample",
            "fetch_receipt_ref": self.fetch_receipt_ref.model_dump(mode="json"),
            "payload_ref": self.payload_ref.model_dump(mode="json"),
            "fetched_at": self.fetched_at,
            "source_row_count": self.source_row_count,
            "conditioning_values": [list(pair) for pair in self.assignments],
            "columns": list(self.columns),
            "atoms": [list(row) for row in self.atoms],
        }


def _observed_law_node(graph: ExecutorGraph) -> ExecutorNode | None:
    """Allow one observed law as a terminal result and reject composition."""
    if any(
        inner.method_fqn == _METHOD
        for node in graph.nodes
        for inner in getattr(node, "inner_nodes", ())
    ):
        raise _ObservedConditionalLawRefusal("observed_conditional_law_requires_terminal_node")
    law_nodes = [node for node in graph.nodes if node.method_fqn == _METHOD]
    if not law_nodes:
        return None
    if (
        len(graph.nodes) != 1
        or graph.edges
        or law_nodes[0].depends_on
        or law_nodes[0].method_version != _VERSION
    ):
        raise _ObservedConditionalLawRefusal("observed_conditional_law_requires_terminal_node")
    return law_nodes[0]


def _project_table(
    data: Any, encoding: str, names: tuple[str, ...], expected_rows: int
) -> list[dict[str, Any]]:
    if encoding == "canonical_json":
        rows = data
    elif encoding == "arrow_ipc":
        if any(data.column_names.count(name) != 1 for name in names):
            raise _ObservedConditionalLawRefusal("observed_conditional_columns_unavailable")
        rows = data.select(list(names)).to_pylist()
    else:
        column_names = list(data.columns)
        if any(column_names.count(name) != 1 for name in names):
            raise _ObservedConditionalLawRefusal("observed_conditional_columns_unavailable")
        rows = data.loc[:, list(names)].to_dict(orient="records")
    if (
        type(rows) is not list
        or not rows
        or len(rows) != expected_rows
        or any(type(row) is not dict or any(name not in row for name in names) for row in rows)
    ):
        raise _ObservedConditionalLawRefusal("observed_conditional_columns_unavailable")
    return rows


def _estimate_observed_law(
    node: ExecutorNode,
    *,
    data_dict: dict[str, Any],
    source_ref: ArtifactRef | None,
    store: ArtifactStore | None,
    registry: Any,
) -> dict[str, Any]:
    from polisyos.fabric.retrieval import FabricFetchCustodyError, read_captured_fetch
    from polisyos.foundry.methods.catalog.causal.nuisance_resolver import (
        EmpiricalConditionalLawEstimator,
        ObservedConditionalSupportError,
    )

    if data_dict:
        raise _ObservedConditionalLawRefusal("observed_conditional_requires_captured_rows")
    if store is None or source_ref is None or registry is None:
        raise _ObservedConditionalLawRefusal("observed_conditional_source_unavailable")
    if (
        type(source_ref) is not ArtifactRef
        or source_ref.manifest_profile_sha256 is None
        or node.dataset_ref != str(source_ref.artifact_id)
        or node.params.get("domain") != "source"
        or node.params.get("intervention_set")
    ):
        raise _ObservedConditionalLawRefusal("observed_conditional_source_selection_mismatch")
    try:
        captured = read_captured_fetch(
            store=store,
            fetch_receipt_ref=source_ref,
            catalog=None,
        )
    except FabricFetchCustodyError as exc:
        raise _ObservedConditionalLawRefusal("observed_conditional_source_unverified") from exc
    result = captured.result
    if (
        not result.row_count
        or result.has_more
        or result.next_page_token is not None
        or result.not_modified
        or (result.total_count is not None and result.total_count != result.row_count)
    ):
        raise _ObservedConditionalLawRefusal("observed_conditional_source_incomplete")

    variables = tuple(node.params.get("variables", ()))
    column_order = tuple(node.params.get("conditioning_column_order", ()))
    if len(variables) != 1 or not column_order:
        raise _ObservedConditionalLawRefusal("observed_conditional_columns_unavailable")
    rows = _project_table(
        result.data,
        captured.receipt.payload_encoding,
        (*column_order, variables[0]),
        result.row_count,
    )
    state = {
        "X": [[row[name] for name in column_order] for row in rows],
        "X_column_names": column_order,
        "outcome": [row[variables[0]] for row in rows],
    }
    try:
        method = registry.get(f"{_METHOD}@{_VERSION}")
        if method is not EmpiricalConditionalLawEstimator:
            raise _ObservedConditionalLawRefusal("observed_conditional_method_unavailable")
        output = method.pure_step(state, node.params)
    except ObservedConditionalSupportError as exc:
        raise _ObservedConditionalLawRefusal("observed_conditional_no_support") from exc
    except _ObservedConditionalLawRefusal:
        raise
    except (KeyError, TypeError, ValueError, OverflowError) as exc:
        raise _ObservedConditionalLawRefusal("observed_conditional_estimation_failed") from exc

    atoms = output["conditional_law_atoms"]
    columns = output["conditional_law_columns"]
    supported = atoms[atoms[:, 1] > 0.0]
    if supported.size == 0 or not bool(np.isfinite(supported).all()):
        raise _ObservedConditionalLawRefusal("observed_conditional_law_unavailable")
    return {
        **output,
        "observed_conditional_law": _ObservedConditionalLaw(
            fetch_receipt_ref=captured.fetch_receipt_ref,
            payload_ref=captured.payload_ref,
            fetched_at=result.fetched_at.isoformat(),
            source_row_count=result.row_count,
            assignments=tuple((name, value) for name, value in node.params["conditioning_values"]),
            columns=columns,
            atoms=tuple(map(tuple, supported.tolist())),
        ),
    }
