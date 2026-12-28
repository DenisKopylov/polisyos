"""Keep trusted frame capacity across candidate persistence and Trinity handoff."""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING

import pytest

from polisyos.core.artifacts.manifest import ArtifactRef, SchemaInfo
from polisyos.core.artifacts.store import FileSystemCAS, PutOptions
from polisyos.core.contracts.foundry import ProgramGraph
from polisyos.foundry._internal.quickstart import build_trivial_trinity_bundle
from polisyos.foundry.execute.model_input_requirements import (
    program_graph_declares_model_input_ports,
)
from polisyos.ir.governance.problem_frame import (
    ProblemFrame,
    ProblemFrameCapacity,
    problem_frame_capacity_scope,
)
from polisyos.ir.model_layer.model_spec import ModelInputPortDeclarationRef
from polisyos.ir.trinity import load_trinity_bundle_artifact
from polisyos.scientist.policy_design.schema import (
    PolicyCandidateSchema,
    load_policy_candidate_schema,
    persist_policy_candidate_schema,
    persist_policy_candidate_trinity_bundle,
)

if TYPE_CHECKING:
    from pathlib import Path

pytestmark = pytest.mark.integration


def test_candidate_and_trinity_require_the_selected_frame_profile(tmp_path: Path) -> None:
    store = FileSystemCAS(tmp_path / "cas")
    profile = ProblemFrameCapacity(
        profile_id="broad",
        version="1",
        max_kpis=31,
        max_narrative_chars=6000,
        max_labels=21,
        max_notes=51,
    )
    other = profile.model_copy(update={"profile_id": "other"})
    frame = ProblemFrame.model_validate(
        {
            "schema_version": "1.1",
            "problem_id": "case",
            "domain": "custom",
            "capacity_profile": profile.model_dump(),
            "narrative": "candidate frame narrative " * 200,
            "labels": [f"label-{i}" for i in range(21)],
            "notes": [f"note-{i}" for i in range(51)],
            "kpis": [
                {"kpi_id": f"k{i}", "metric_id": f"metric{i}", "direction": "maximize"}
                for i in range(31)
            ],
        },
        context={"problem_frame_capacity": profile},
    )
    bundle = build_trivial_trinity_bundle("sha256:" + "0" * 64)
    bundle = bundle.model_copy(
        update={
            "model_spec": bundle.model_spec.model_copy(
                update={
                    "schema_version": "1.1",
                    "model_input_port_declaration_ref": ModelInputPortDeclarationRef(
                        artifact_id="sha256:" + "1" * 64,
                        manifest_profile_sha256="sha256:" + "2" * 64,
                    ),
                }
            )
        }
    )
    base = PolicyCandidateSchema.from_trinity_bundle(bundle, candidate_id="capacity_candidate")
    data = base.model_dump(mode="python")
    data["trinity_bundle"]["problem_frame"] = frame.model_dump(mode="python")
    candidate = PolicyCandidateSchema.model_validate(
        data, context={"problem_frame_capacity": profile}
    )

    with pytest.raises(ValueError, match="not authorized"):
        persist_policy_candidate_schema(store, candidate, return_selected_profile=True)
    with pytest.raises(ValueError, match="not authorized"):
        persist_policy_candidate_schema(
            store, candidate, return_selected_profile=True, problem_frame_capacity=other
        )
    ref = persist_policy_candidate_schema(
        store, candidate, return_selected_profile=True, problem_frame_capacity=profile
    )
    with pytest.raises(ValueError, match="not authorized"):
        load_policy_candidate_schema(store, ref)
    with pytest.raises(ValueError, match="not authorized"):
        load_policy_candidate_schema(store, ref, problem_frame_capacity=other)
    assert (
        len(
            load_policy_candidate_schema(
                store, ref, problem_frame_capacity=profile
            ).trinity_bundle.problem_frame.kpis
        )
        == 31
    )
    with pytest.raises(ValueError, match="not authorized"):
        persist_policy_candidate_trinity_bundle(store, ref)
    trinity_ref = persist_policy_candidate_trinity_bundle(
        store, ref, problem_frame_capacity=profile
    )
    with pytest.raises(ValueError, match="IR owner admission"):
        load_trinity_bundle_artifact(store, trinity_ref)
    with pytest.raises(ValueError, match="IR owner admission"):
        load_trinity_bundle_artifact(store, trinity_ref, problem_frame_capacity=other)
    reopened = load_trinity_bundle_artifact(store, trinity_ref, problem_frame_capacity=profile)
    assert len(reopened.problem_frame.kpis) == 31
    assert reopened.problem_frame.kpis[-1].kpi_id == "k30"
    assert reopened.problem_frame.narrative == frame.narrative
    assert reopened.problem_frame.labels == frame.labels
    assert reopened.problem_frame.notes == frame.notes

    graph = ProgramGraph(ir_ref=ArtifactRef.model_validate(trinity_ref.model_dump(mode="python")))
    graph_ref = store.put_json(
        graph,
        PutOptions(
            kind=ProgramGraph.ARTIFACT_KIND,
            media_type=ProgramGraph.ARTIFACT_MEDIA_TYPE,
            schema=SchemaInfo(
                name=ProgramGraph.ARTIFACT_SCHEMA_NAME,
                version=ProgramGraph.ARTIFACT_SCHEMA_VERSION,
            ),
        ),
    )
    with problem_frame_capacity_scope(profile):
        sibling_bundle = load_trinity_bundle_artifact(store, trinity_ref)
        assert sibling_bundle.problem_frame.notes == frame.notes
        assert program_graph_declares_model_input_ports(store, graph_ref)
    with problem_frame_capacity_scope(other), pytest.raises(ValueError):
        load_trinity_bundle_artifact(store, trinity_ref)

    async def read_after_scope_expires() -> None:
        release = asyncio.Event()

        async def reader() -> None:
            await release.wait()
            with pytest.raises(ValueError, match="scope expired"):
                load_trinity_bundle_artifact(store, trinity_ref)

        with problem_frame_capacity_scope(profile):
            pending = asyncio.create_task(reader())
        release.set()
        await pending

    asyncio.run(read_after_scope_expires())
