"""Exercise qualified HTE fields through packet writing and inspection."""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

import pytest

from polisyos.core.artifacts import (
    ArtifactRef,
    FileSystemCAS,
    PutOptions,
    ensure_ir_artifact_store,
    input_ref_from_artifact_ref,
)
from polisyos.core.canon import CanonSpec, from_canonical_bytes
from polisyos.core.registry import build_default_registry_bundle
from polisyos.core.run.context import RunContext
from polisyos.ir.analytics.causal import (
    ATEIntervalEvidence,
    CausalEffectReport,
    CausalMethod,
    persist_causal_effect_report,
)
from polisyos.ir.analytics.hte import HTEResult, persist_hte_result
from polisyos.runtime.http.services.artifact_inspector import ArtifactInspectorService
from polisyos.runtime.http.services.lineage import LineageService
from polisyos.scientist.nodes.builtins.decide.decision_packet.causal_sections import (
    _build_causal_section,
)
from polisyos.scientist.nodes.builtins.decide.decision_packet.outcome_sections import (
    _build_hte_section,
)
from polisyos.scientist.nodes.builtins.state_keys import (
    ARTIFACT_CAUSAL_REPORT_REF,
    ARTIFACT_HTE_RESULT_REF,
)
from polisyos.scientist.orchestration.engine.context import ExecutionContext
from polisyos.scientist.orchestration.engine.state import ExperimentState
from tests.unit.runtime.http.test_artifact_inspector_service import _authority_boundary

if TYPE_CHECKING:
    from pathlib import Path


def _execution_context(store: FileSystemCAS) -> ExecutionContext:
    registry = build_default_registry_bundle(store).bundle_ref
    return ExecutionContext(
        store=store,
        run=RunContext.start(store=store, registry_bundle=registry, run_id="R_hte_packet"),
        logger=logging.getLogger(__name__),
    )


@pytest.mark.parametrize("inject_single_bound", [False, True], ids=["point-only", "half-interval"])
def test_inspector_reopens_a_persisted_hte_point_or_rejects_half_an_interval(
    tmp_path: Path, inject_single_bound: bool
) -> None:
    root = tmp_path / "cas"
    store = FileSystemCAS(root)
    ctx = _execution_context(store)
    evidence = ATEIntervalEvidence(
        source="econml",
        status="interval_unavailable",
        requested_confidence_level=0.8,
    )
    result = HTEResult(
        schema_version="2.0",
        method=CausalMethod.CAUSAL_FOREST,
        ate=0.25,
        cate_values=[0.25],
        n_samples=1,
        n_treated=1,
        confidence_level=None,
        metadata={"ate_interval_evidence": evidence.model_dump(mode="json")},
    )
    hte_ref = persist_hte_result(ensure_ir_artifact_store(store), result)
    core_ref = ArtifactRef.model_validate(hte_ref.model_dump(mode="json", exclude_none=True))
    hte = _build_hte_section(ctx, {ARTIFACT_HTE_RESULT_REF: core_ref})
    assert hte is not None and hte["ate_ci_lower"] is hte["ate_ci_upper"] is None

    if inject_single_bound:
        hte["ate_ci_lower"] = 0.1
        del hte["ate_ci_upper"]

    packet_ref = store.put_json(
        {"authority_boundary": _authority_boundary(), "hte": hte},
        PutOptions(kind="scientist.decision_packet", media_type="application/json"),
        canon_spec=CanonSpec(forbid_floats=False),
    )
    reader = FileSystemCAS(root)
    stored_hte = from_canonical_bytes(reader.get_bytes(packet_ref.artifact_id))["hte"]
    if inject_single_bound:
        assert stored_hte["ate_ci_lower"] == 0.1
        assert "ate_ci_upper" not in stored_hte
    else:
        assert stored_hte["ate_ci_lower"] is stored_hte["ate_ci_upper"] is None

    inspector = ArtifactInspectorService(store=reader, lineage_service=LineageService(store=reader))
    sidecar = inspector.get_content_preview(packet_ref.artifact_id).decision_packet_preview
    assert sidecar is not None and sidecar.hte is None
    if inject_single_bound:
        assert sidecar.hte_projection_status == "invalid"
        assert sidecar.hte_legacy_limited is None
    else:
        assert sidecar.hte_projection_status == "legacy_limited"
        limited = sidecar.hte_legacy_limited
        assert limited is not None and limited.availability == "available"
        assert limited.ate == 0.25
        assert limited.ate_ci_lower is limited.ate_ci_upper is None
        assert limited.source_result_ref == str(hte_ref.artifact_id)
        assert limited.bounds_meaning_status == "not_established"
        assert limited.authority_status == "limited_display_only"


def _write_hte_causal_report(
    store: FileSystemCAS, *, observed: bool = False
) -> tuple[ArtifactRef, CausalEffectReport]:
    metadata = {}
    if observed:
        evidence = ATEIntervalEvidence(
            source="econml",
            status="native_interval",
            requested_confidence_level=0.8,
            native_route="conf_int_mean",
            native_interval=(0.1, 0.5),
        )
        metadata["ate_interval_evidence"] = evidence.model_dump(mode="json")
    report = CausalEffectReport(
        schema_version="2.0" if observed else "1.1",
        method=CausalMethod.CAUSAL_FOREST,
        estimand="ATE_from_CATE",
        inference_method="causal_forest_dml",
        point_estimate=0.25,
        confidence_interval=(0.1, 0.5),
        confidence_level=0.8,
        n_treated=10,
        n_control=10,
        sample_size=20,
        pre_periods=0,
        post_periods=0,
        metadata=metadata,
    )
    ref = persist_causal_effect_report(
        ensure_ir_artifact_store(store), report, return_selected_profile=True
    )
    return ArtifactRef.model_validate(ref.model_dump(mode="json", exclude_none=True)), report


def test_packet_builder_keeps_legacy_hte_point_without_a_reported_interval(tmp_path: Path) -> None:
    cas = FileSystemCAS(tmp_path)
    ctx = _execution_context(cas)
    core_ref, report = _write_hte_causal_report(cas)
    section = _build_causal_section(
        ctx,
        ExperimentState(run_id=ctx.run.run_manifest.run_id),
        {ARTIFACT_CAUSAL_REPORT_REF: core_ref},
    )
    assert section is not None and section["point_estimate"] == report.point_estimate
    assert section["confidence_interval"] is None


@pytest.mark.parametrize("packet_shape", ["historical", "current", "native", "forged"])
def test_inspector_reconciles_legacy_hte_then_projects_only_observed_bounds(
    tmp_path: Path, packet_shape: str
) -> None:
    cas = FileSystemCAS(tmp_path)
    ctx = _execution_context(cas)
    report_ref, report = _write_hte_causal_report(cas, observed=packet_shape == "native")
    section = _build_causal_section(
        ctx,
        ExperimentState(run_id=ctx.run.run_manifest.run_id),
        {ARTIFACT_CAUSAL_REPORT_REF: report_ref},
    )
    assert section is not None
    if packet_shape == "historical":
        section["confidence_interval"] = report.confidence_interval
    elif packet_shape == "forged":
        section["confidence_interval"] = (0.2, 0.4)

    packet_ref = cas.put_json(
        {"authority_boundary": _authority_boundary(), "causal": section},
        PutOptions(
            kind="scientist.decision_packet",
            media_type="application/json",
            inputs=[input_ref_from_artifact_ref(report_ref, role="artifact.causal_report_ref")],
        ),
        canon_spec=CanonSpec(forbid_floats=False),
        return_selected_profile=True,
    )

    reader = FileSystemCAS(tmp_path)
    inspector = ArtifactInspectorService(store=reader, lineage_service=LineageService(store=reader))
    result = inspector.get_content_preview(
        packet_ref.artifact_id,
        manifest=reader.get_manifest(packet_ref),
        can_read_causal_report=lambda edge: (
            edge.artifact_id == report_ref.artifact_id
            and edge.manifest_profile_sha256 == report_ref.manifest_profile_sha256
        ),
    )
    preview = result.decision_packet_preview
    assert preview is not None
    if packet_shape == "historical":
        assert result.preview["causal"]["confidence_interval"] == [0.1, 0.5]
    if packet_shape == "forged":
        assert preview.causal_projection_status == "not_established"
        assert preview.causal is None
    else:
        assert preview.causal_projection_status == "reconciled"
        assert preview.causal is not None
        assert preview.causal["point_estimate"] == 0.25
        assert preview.causal["confidence_interval"] == (
            [0.1, 0.5] if packet_shape == "native" else None
        )
