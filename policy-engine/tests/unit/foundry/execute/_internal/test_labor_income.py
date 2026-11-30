"""Exercise the selected treasury consumed by labor-income replay."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from polisyos.core.artifacts import (
    ArtifactRef,
    FileSystemCAS,
    InputRef,
    PutOptions,
    input_ref_from_artifact_ref,
    validate_core_model_json_artifact,
)
from polisyos.core.contracts import ProgramGraph
from polisyos.foundry.compile import TreasuryPlan
from polisyos.foundry.execute._internal.labor_income import _load_exact_labor_income_treasury
from tests.unit.foundry.compile.test_treasury_execution import _compile

if TYPE_CHECKING:
    from pathlib import Path


def test_labor_income_requires_the_selected_compiler_treasury(tmp_path: Path) -> None:
    store, report, _ = _compile(tmp_path / "cas", seed=17, return_selected_profile=True)
    program_ref, plan_ref, treasury_ref = (
        report.program_graph_ref,
        report.exec_plan_ref,
        report.treasury_plan_ref,
    )
    assert program_ref is not None and plan_ref is not None and treasury_ref is not None
    fresh = FileSystemCAS(store.root)
    graph = validate_core_model_json_artifact(ProgramGraph, fresh, program_ref)
    expected = validate_core_model_json_artifact(TreasuryPlan, fresh, treasury_ref)

    def reopen(selected_plan: ArtifactRef) -> TreasuryPlan:
        return _load_exact_labor_income_treasury(
            fresh, program_ref=program_ref, exec_plan_ref=selected_plan, graph=graph
        )

    assert reopen(plan_ref) == expected
    assert expected.root_seed == 17
    manifest = fresh.get_manifest(plan_ref)

    def rebind(edge: InputRef) -> ArtifactRef:
        rebound = store.put_bytes(
            fresh.get_bytes(plan_ref),
            PutOptions(
                kind=manifest.kind,
                media_type=manifest.media_type,
                schema=manifest.artifact_schema,
                producer=manifest.producer,
                canon=manifest.canon,
                inputs=[edge if row.role == "treasury_plan" else row for row in manifest.inputs],
            ),
            return_selected_profile=True,
        )
        assert rebound.artifact_id == plan_ref.artifact_id
        assert rebound.manifest_profile_sha256 != plan_ref.manifest_profile_sha256
        return rebound

    edge = input_ref_from_artifact_ref(treasury_ref, role="treasury_plan")
    unselected_plan = rebind(edge.model_copy(update={"manifest_profile_sha256": None}))
    with pytest.raises(ValueError, match="execution_source_edge_profile_missing:treasury_plan"):
        reopen(unselected_plan)

    treasury_manifest = fresh.get_manifest(treasury_ref)
    different_treasury = store.put_json(
        expected.model_copy(update={"notes": ["foreign treasury provenance"]}),
        PutOptions(
            kind=treasury_manifest.kind,
            media_type=treasury_manifest.media_type,
            schema=treasury_manifest.artifact_schema,
            producer=treasury_manifest.producer,
            inputs=treasury_manifest.inputs,
        ),
        return_selected_profile=True,
    )
    substituted_plan = rebind(input_ref_from_artifact_ref(different_treasury, role="treasury_plan"))
    with pytest.raises(ValueError, match="randomization source differs from its plan"):
        reopen(substituted_plan)
