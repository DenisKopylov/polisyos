from __future__ import annotations

from pathlib import Path

import pytest

from polisyos.core.artifacts import ArtifactRef, InputRef, SchemaInfo, input_ref_from_artifact_ref
from polisyos.core.artifacts.store import FileSystemCAS, PutOptions
from polisyos.core.contracts.execution_plan import ExecutionPlan, ExecutionPlanRef
from polisyos.ir import ModelSpec, PolicySpec, ProblemDomain, ProblemFrame, TrinityBundle
from polisyos.runtime.quality.authority import AuthorityEnvelopeError
from polisyos.runtime.quality.owned_execution_identity import (
    _validate_sql_candidate_plan,
)
from polisyos.scientist.nodes.builtins.decide.policy_runtime_method_metrics import (
    _BoundedExecutionSourceReader,
    _ProjectionReadBudget,
)
from polisyos.scientist.orchestration.llm.cycle import (
    persist_candidate_execution_plan,
    persist_execution_plan,
)


def _candidate_ref(store: FileSystemCAS) -> ArtifactRef:
    candidate = TrinityBundle(
        problem_frame=ProblemFrame(problem_id="sql_plan_case", domain=ProblemDomain.FISCAL),
        policy_spec=PolicySpec(policy_id="sql_plan_case"),
        model_spec=ModelSpec(
            model_id="sql_plan_case",
            data_snapshot_ref="sha256:" + "1" * 64,
        ),
    )
    ref = store.put_json(
        candidate,
        PutOptions(
            kind=TrinityBundle.ARTIFACT_KIND,
            media_type=TrinityBundle.ARTIFACT_MEDIA_TYPE,
            schema=SchemaInfo(
                name=TrinityBundle.ARTIFACT_SCHEMA_NAME,
                version=TrinityBundle.ARTIFACT_SCHEMA_VERSION,
            ),
        ),
        return_selected_profile=True,
    )
    assert ref.manifest_profile_sha256 is not None
    return ref


def _validate(
    store: FileSystemCAS, plan_ref: ExecutionPlanRef, candidate_ref: ArtifactRef
) -> ExecutionPlan:
    reader = _BoundedExecutionSourceReader(store, _ProjectionReadBudget())
    return _validate_sql_candidate_plan(reader, plan_ref, candidate_ref)


def _assert_candidate_edge(
    store: FileSystemCAS, plan_ref: ExecutionPlanRef, candidate_ref: ArtifactRef
) -> None:
    edges = [
        edge for edge in store.get_manifest(plan_ref).inputs if edge.role == "policy_candidate"
    ]
    assert edges == [input_ref_from_artifact_ref(candidate_ref, role="policy_candidate")]


def test_accepts_fresh_selected_sql_candidate_plan(tmp_path: Path) -> None:
    store = FileSystemCAS(tmp_path / "cas")
    candidate_ref = _candidate_ref(store)
    plan = ExecutionPlan(schema_version="1.2", plan_id="fresh-sql-plan")
    plan_ref, exact_candidate_ref = persist_candidate_execution_plan(
        store,
        plan,
        candidate_ref,
    )

    assert _validate(store, plan_ref, exact_candidate_ref) == plan


def test_accepts_rebound_selected_sql_candidate_plan(tmp_path: Path) -> None:
    store = FileSystemCAS(tmp_path / "cas")
    candidate_ref = _candidate_ref(store)
    plan = ExecutionPlan(schema_version="1.2", plan_id="rebound-sql-plan")
    source_ref, exact_candidate_ref = persist_candidate_execution_plan(
        store,
        plan,
        candidate_ref,
    )
    rebound_ref, rebound_candidate_ref = persist_candidate_execution_plan(
        store,
        plan,
        exact_candidate_ref,
        source_plan_ref=source_ref,
    )

    assert rebound_candidate_ref == exact_candidate_ref
    assert _validate(store, rebound_ref, exact_candidate_ref) == plan


def test_rejects_rebound_plan_when_selected_source_payload_differs(tmp_path: Path) -> None:
    store = FileSystemCAS(tmp_path / "cas")
    candidate_ref = _candidate_ref(store)
    source_plan = ExecutionPlan(schema_version="1.2", plan_id="selected-source-plan")
    source_ref, exact_candidate_ref = persist_candidate_execution_plan(
        store,
        source_plan,
        candidate_ref,
    )
    changed_plan = source_plan.model_copy(update={"plan_id": "changed-rebound-plan"})
    rebound_ref, _ = persist_candidate_execution_plan(
        store,
        changed_plan,
        exact_candidate_ref,
        source_plan_ref=source_ref,
    )
    _assert_candidate_edge(store, rebound_ref, exact_candidate_ref)

    with pytest.raises(AuthorityEnvelopeError) as refused:
        _validate(store, rebound_ref, exact_candidate_ref)

    assert refused.value.code.endswith("debug_source_plan_selection_mismatch")


def test_rejects_rebound_plan_with_source_edge_missing_selected_profile(tmp_path: Path) -> None:
    store = FileSystemCAS(tmp_path / "cas")
    candidate_ref = _candidate_ref(store)
    plan = ExecutionPlan(schema_version="1.2", plan_id="missing-source-profile-plan")
    source_ref, exact_candidate_ref = persist_candidate_execution_plan(
        store,
        plan,
        candidate_ref,
    )
    malformed_rebound_ref = persist_execution_plan(
        store,
        plan,
        inputs=[
            InputRef(artifact_id=source_ref.artifact_id, role="source_plan"),
            input_ref_from_artifact_ref(exact_candidate_ref, role="policy_candidate"),
        ],
    )
    _assert_candidate_edge(store, malformed_rebound_ref, exact_candidate_ref)

    with pytest.raises(AuthorityEnvelopeError) as refused:
        _validate(store, malformed_rebound_ref, exact_candidate_ref)

    assert refused.value.code.endswith("debug_source_plan_selection_mismatch")
