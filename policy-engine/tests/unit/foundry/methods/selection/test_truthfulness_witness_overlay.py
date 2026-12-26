from __future__ import annotations

import numpy as np

from polisyos.core.contracts.execution_plan import MethodCatalogEntry, MethodCatalogSnapshot
from polisyos.foundry.methods.backends.dispatch import MethodDispatcher
from polisyos.foundry.methods.ml import ConformalPredictionEstimator, PredictionResult
from polisyos.foundry.methods.selection.advisor import (
    MethodAdvisorQuery,
    MethodSelectionCriteria,
    advise_methods,
)
from polisyos.foundry.methods.selection.history import SelectionHistoryStore


def test_real_dispatch_history_cannot_promote_without_catalog_confirmation() -> None:
    """A runtime claim stays a candidate signal when catalog confirmation is absent."""
    history = SelectionHistoryStore()
    dispatcher = MethodDispatcher(runtime_history=history, enable_runtime_selection=False)
    method_class = ConformalPredictionEstimator
    method_fqn = method_class.signature.fqn

    dispatch_result = dispatcher.dispatch(
        method_class=method_class,
        signature=method_class.signature,
        state=PredictionResult(
            method_name="fixture_model",
            predictions=np.asarray([0.0, 0.2, 0.25, 0.3, 0.4, 0.5], dtype=float),
            target=np.asarray([0.05, 0.2, 0.3, 0.5, 0.45, 0.9], dtype=float),
        ),
        params={"alpha": 0.2},
        seed=23,
    )

    assert "truthfulness_receipt" in dispatch_result.artifacts
    record = history.latest_record_for(method_fqn)
    assert record is not None
    assert record.runtime_truthfulness_tier == "exact"
    assert record.truthfulness_evidence_ref is None

    candidate = MethodCatalogEntry(
        fqn=method_fqn,
        namespace="ml.uncertainty",
        name="conformal_prediction",
        version="1.0.0",
        backend="numpy",
        execution_backend="numpy",
        kind=method_class.signature.kind.value,
        family="ml.uncertainty",
        variant="conformal_prediction",
        fidelity_tier="high",
        runnable=True,
        declared_truthfulness_tier=None,
        runtime_truthfulness_tier=None,
        effective_truthfulness_tier="unverified",
        truthfulness_tier="unverified",
        truthfulness_status="missing_both",
        truthfulness_scope="marginal_coverage",
        truthfulness_notes="The catalog has no confirming declaration.",
    )
    catalog = MethodCatalogSnapshot(snapshot_id="truthfulness-witness-missing", entries=[candidate])
    query = MethodAdvisorQuery(
        criteria=MethodSelectionCriteria(preferred_family=candidate.family),
        limit=1,
    )

    result = advise_methods(catalog, query, history=history)

    assert result.payload[0]["fqn"] == method_fqn
    assert result.payload[0]["runtime_truthfulness_tier"] == "exact"
    assert result.payload[0]["truthfulness_evidence_ref"] is None
    assert result.payload[0]["truthfulness_tier"] == "unverified"
    assert result.payload[0]["truthfulness_depth_score"] == 0
    assert "without an evidence reference" in result.payload[0]["truthfulness_notes"]
    assert "does not reopen" not in result.payload[0]["truthfulness_notes"]
