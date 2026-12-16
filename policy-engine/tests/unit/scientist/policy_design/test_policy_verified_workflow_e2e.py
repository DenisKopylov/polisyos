from __future__ import annotations

from decimal import Decimal
from types import SimpleNamespace

import pytest

from polisyos.core.artifacts import (
    ensure_ir_artifact_store,
    input_ref_from_artifact_ref,
    profile_bound_ref,
)
from polisyos.core.artifacts.manifest import ArtifactRef, SchemaInfo
from polisyos.core.artifacts.store import FileSystemCAS, PutOptions
from polisyos.core.canon import CanonSpec
from polisyos.core.contracts.fabric import DataSnapshot, DataSnapshotRef
from polisyos.core.contracts.foundry import StateSnapshotRef
from polisyos.core.registry import build_default_registry_bundle
from polisyos.foundry.contracts.state import GlobalState
from polisyos.foundry.execute.executor import put_state_snapshot
from polisyos.ir.governance.policy_spec import InterventionSpec, PolicySpec
from polisyos.ir.governance.problem_frame import ProblemDomain, ProblemFrame
from polisyos.ir.governance.schedule import ScheduleSpec
from polisyos.ir.governance.selector_expr import SelectorPredicate
from polisyos.ir.model_layer.model_spec import ModelSpec
from polisyos.ir.model_layer.types import SelectorOperator
from polisyos.ir.trinity import (
    TrinityBundle,
    load_trinity_bundle_artifact,
    persist_trinity_bundle_artifact,
)
from polisyos.lex.knowledge.types import LegalFactResult, LegalSourceAnchor, LegalSourceBundle
from polisyos.scientist.adapters.foundry_bridge import DefaultFoundryPort
from polisyos.scientist.nodes.builtins.data.bind_foundry_inputs import BindFoundryInputsNode
from polisyos.scientist.nodes.builtins.state_keys import (
    ARTIFACT_PROGRAM_GRAPH_REF,
    INPUT_REGISTRY_BUNDLE_REF,
    INPUT_TRINITY_BUNDLE_REF,
    REPORT_GOVERNANCE_REPORT_REF,
)
from polisyos.scientist.orchestration.engine.state import ExperimentState
from polisyos.scientist.orchestration.workflows.builder import (
    run_policy_verified_workflow,
    run_selected_workflow,
)
from polisyos.scientist.validation.policy_verified import (
    load_source_verification_report,
    load_verified_policy_report,
)
from polisyos.scientist.validation.policy_verified.models import LegalCandidatePack, LegalSourcePack


def _passing_judge_verdict() -> dict[str, object]:
    return {
        "per_judge": {
            name: {"judge_name": name, "passed": True, "is_fatal": True}
            for name in (
                "structural",
                "statistical",
                "robustness",
                "governance",
                "reproducibility",
                "compute",
            )
        },
        "composite_decision": "promote",
        "blocking_failures": [],
        "warnings": [],
    }


def _put_data_snapshot(
    store: FileSystemCAS, state_snapshot_ref: StateSnapshotRef
) -> DataSnapshotRef:
    selected_state_snapshot_ref = profile_bound_ref(store, state_snapshot_ref)
    snapshot = DataSnapshot(data_ref=selected_state_snapshot_ref)
    ref = store.put_json(
        snapshot,
        PutOptions(
            kind="fabric.data_snapshot",
            media_type="application/json",
            schema=SchemaInfo(name="polisyos.core.DataSnapshot", version="0.2.0"),
            inputs=[
                input_ref_from_artifact_ref(
                    selected_state_snapshot_ref,
                    role="data_ref",
                )
            ],
        ),
        canon_spec=CanonSpec(forbid_floats=False),
        return_selected_profile=True,
    )
    snapshot_ref = DataSnapshotRef.model_validate(ref.model_dump(mode="python"))
    manifest = store.get_manifest(snapshot_ref)
    assert manifest.artifact_schema == SchemaInfo(
        name=DataSnapshot.ARTIFACT_SCHEMA_NAME,
        version="0.2.0",
    )
    assert snapshot_ref.manifest_profile_sha256 is not None
    assert any(
        edge.role == "data_ref" and edge.manifest_profile_sha256 is not None
        for edge in manifest.inputs
    )
    return snapshot_ref


def _put_supplied_trinity(
    store: FileSystemCAS, data_snapshot_ref: DataSnapshotRef, *, suffix: str = ""
):
    bundle = TrinityBundle(
        problem_frame=ProblemFrame(
            problem_id=f"policy_verified_supplied_problem{suffix}",
            domain=ProblemDomain.FISCAL,
        ),
        policy_spec=PolicySpec(
            policy_id=f"policy_verified_supplied_policy{suffix}",
            problem_frame_ref="sha256:" + "a" * 64,
            interventions=[
                InterventionSpec(
                    intervention_id=f"supplied_tax_subsidy{suffix}",
                    kind="tax_subsidy",
                    target=SelectorPredicate(
                        field="id",
                        operator=SelectorOperator.EQUALS,
                        value="all",
                    ),
                    schedule=ScheduleSpec(start_step=0, duration_steps=1),
                    params={"rate": Decimal("0.1")},
                )
            ],
        ),
        model_spec=ModelSpec(
            model_id=f"policy_verified_supplied_model{suffix}",
            data_snapshot_ref=str(data_snapshot_ref.artifact_id),
        ),
    )
    return persist_trinity_bundle_artifact(
        ensure_ir_artifact_store(store),
        bundle,
        inputs=[input_ref_from_artifact_ref(data_snapshot_ref, role="data_snapshot")],
    )


def test_policy_verified_workflow_keeps_unproven_facts_unresolved(monkeypatch, tmp_path) -> None:
    store = FileSystemCAS(tmp_path)
    registry_bundle = build_default_registry_bundle(store, return_selected_profile=True)
    base_state = GlobalState.empty(n_agents=5, n_firms=2)
    snapshot_ref_payload = put_state_snapshot(store, state=base_state, step=0)
    state_snapshot_ref = StateSnapshotRef(artifact_id=snapshot_ref_payload.artifact_id)
    data_snapshot_ref = _put_data_snapshot(store, state_snapshot_ref)
    supplied_trinity_ref = _put_supplied_trinity(store, data_snapshot_ref)
    supplied_core_ref = ArtifactRef.model_validate(supplied_trinity_ref.model_dump(mode="python"))
    assert supplied_core_ref.manifest_profile_sha256 is not None
    assert store.verify(supplied_core_ref).ok

    class _FakeLegalToolkit:
        def assemble_legal_candidate_pack(
            self, query, *, jurisdiction="UA", domain=None, as_of=None
        ):
            del jurisdiction, domain, as_of
            return LegalCandidatePack(
                request_id="toolkit",
                queries=[query],
                fact_hits=[
                    LegalFactResult(
                        fact_id="lf-1",
                        subject_name="Держава",
                        predicate="requires",
                        object_name="ліцензія",
                        fact_text="Ліцензія є обов'язковою для діяльності перевізника.",
                        confidence=0.93,
                        norm_type="obligation",
                        norm_type_canon="obligation",
                        source_quote_uk="Ліцензія є обов'язковою для діяльності перевізника.",
                        trust_tier="grounded_fact",
                        grounding_status="exact_quote",
                        canonical_status="canonicalized",
                        legal_unit_subtype="core_normative_clause",
                        route_class="reasoning",
                        doc_id="doc-1",
                        version_id="v-1",
                        jurisdiction="UA",
                        top_domain="transport",
                        doc_name="Mock transport law",
                        doc_reestr_code="123",
                        provision_anchor="art:1",
                        provision_citation="стаття 1",
                        similarity=0.99,
                    )
                ],
            )

        def expand_legal_source_pack(
            self, candidate_pack, *, max_source_docs=120, max_reference_hops=2
        ):
            del max_source_docs, max_reference_hops
            return LegalSourcePack(
                request_id=candidate_pack.request_id,
                source_bundles=[
                    LegalSourceBundle(
                        bundle_id="bundle-1",
                        doc_id="doc-1",
                        version_id="v-1",
                        doc_name="Mock transport law",
                        doc_reestr_code="123",
                        source_family="law",
                        primary_anchors=[
                            LegalSourceAnchor(
                                doc_id="doc-1",
                                version_id="v-1",
                                anchor="art:1",
                                citation_label="стаття 1",
                                provision_text="Ліцензія є обов'язковою для діяльності перевізника.",
                                struct_kind="article",
                                section_role="normative_unit",
                                legal_unit_subtype="core_normative_clause",
                                route_class="reasoning",
                                context_prefix=["Розділ I"],
                            )
                        ],
                        candidate_fact_ids=["lf-1"],
                    )
                ],
            )

    monkeypatch.setattr(
        "polisyos.scientist.validation.policy_verified.service._build_legal_toolkit",
        lambda ctx, state: _FakeLegalToolkit(),
    )
    monkeypatch.setattr(
        "polisyos.scientist.validation.policy_verified.service.create_traced_gateway_client",
        lambda **kwargs: None,
    )

    state = ExperimentState(
        run_id="R_policy_verified_e2e",
        inputs={
            "registry_bundle_ref": registry_bundle.bundle_ref,
            "data_snapshot_ref": data_snapshot_ref,
            INPUT_TRINITY_BUNDLE_REF: supplied_trinity_ref,
        },
        params={
            "policy_answer_mode": "verified_async",
            "policy_question": "Як реформувати ліцензування перевізників?",
            "policy_request_domain": "transport",
            "initial_rate": Decimal("0.1"),
            "judge_verdict": _passing_judge_verdict(),
        },
    )

    result = run_selected_workflow(
        state,
        store=store,
        foundry=DefaultFoundryPort(),
        registry_bundle_ref=registry_bundle.bundle_ref,
    )
    assert result.state.inputs[INPUT_REGISTRY_BUNDLE_REF] == registry_bundle.bundle_ref

    assert result.state.policy_request_ref is not None
    assert result.state.legal_candidate_pack_ref is not None
    assert result.state.legal_source_pack_ref is not None
    assert result.state.source_verification_report_ref is not None
    assert result.state.policy_option_set_ref is not None
    assert result.state.verified_policy_report_ref is not None
    assert result.state.inputs.get("trinity_bundle_ref") is not None
    assert result.state.inputs[INPUT_TRINITY_BUNDLE_REF] == supplied_core_ref
    assert INPUT_TRINITY_BUNDLE_REF not in result.state.params
    graph_ref = result.state.artifacts_index[ARTIFACT_PROGRAM_GRAPH_REF]
    graph_manifest = store.get_manifest(graph_ref)
    assert store.verify(graph_ref).ok
    assert [edge for edge in graph_manifest.inputs if edge.role == "ir"] == [
        input_ref_from_artifact_ref(supplied_core_ref, role="ir")
    ]
    assert "policy_trinity_generated" not in result.state.params
    assert "workflow_report" in result.state.reports_index

    verification_report = load_source_verification_report(
        store, result.state.source_verification_report_ref
    )
    assert verification_report.verification_cycles_completed == 2
    assert verification_report.schema_version == "1.1"
    assert verification_report.verifier_disagreement_rate is None
    assert "verifier_disagreement_not_established" in verification_report.notes
    assert result.state.params["verification_cycles_completed"] == 2
    assert "gap_recovery_cycle_completed" in verification_report.notes
    assert verification_report.verified_claims == []
    assert verification_report.needs_expert_review is True
    assert any(
        gap.category == "semantic_relation_verification_missing"
        for gap in verification_report.unresolved_critical_gaps
    )

    verified_policy_report = load_verified_policy_report(
        store, result.state.verified_policy_report_ref
    )
    assert verified_policy_report.verified_legal_basis == []
    assert verified_policy_report.verified_findings == []
    assert verified_policy_report.needs_expert_review is True
    assert verified_policy_report.policy_options
    assert all(option.hypothesis_basis for option in verified_policy_report.policy_options)
    assert [option.title for option in verified_policy_report.policy_options] == [
        "Policy option draft"
    ]
    assert verified_policy_report.executive_summary.startswith(
        "Source review found 0 quote-attributed legal claims"
    )
    assert (
        "0 source-grounded option(s) and 1 draft option(s) needing legal evidence"
        in verified_policy_report.executive_summary
    )
    assert "Scientist verified" not in verified_policy_report.executive_summary
    assert (
        result.state.reports_index[REPORT_GOVERNANCE_REPORT_REF].kind
        == "scientist.governance_report"
    )


def _policy_verified_start_state(
    store: FileSystemCAS, input_ref: object | None, launch_ref: object | None = None
) -> ExperimentState:
    """Build an isolated verified-workflow launch envelope for admission probes."""
    registry_ref = build_default_registry_bundle(store, return_selected_profile=True).bundle_ref
    inputs: dict[str, object] = {INPUT_REGISTRY_BUNDLE_REF: registry_ref}
    params: dict[str, object] = {"policy_answer_mode": "verified_async"}
    if input_ref is not None:
        inputs[INPUT_TRINITY_BUNDLE_REF] = input_ref
    if launch_ref is not None:
        params[INPUT_TRINITY_BUNDLE_REF] = (
            launch_ref.model_dump(mode="json") if hasattr(launch_ref, "model_dump") else launch_ref
        )
    return ExperimentState(run_id="R_policy_verified_binding_probe", inputs=inputs, params=params)


def _selected_fixture_trinity(store: FileSystemCAS):
    base_state = GlobalState.empty(n_agents=5, n_firms=2)
    state_snapshot_payload = put_state_snapshot(store, state=base_state, step=0)
    state_snapshot_ref = StateSnapshotRef(artifact_id=state_snapshot_payload.artifact_id)
    data_snapshot_ref = _put_data_snapshot(store, state_snapshot_ref)
    return data_snapshot_ref, _put_supplied_trinity(store, data_snapshot_ref)


@pytest.mark.parametrize("substituted_side", ["input", "launch"])
def test_policy_verified_rejects_each_trinity_reference_substitution_before_simulation(
    tmp_path, substituted_side: str
) -> None:
    store = FileSystemCAS(tmp_path)
    data_snapshot_ref, selected_ref = _selected_fixture_trinity(store)
    _unused_data_ref, other_ref = _selected_fixture_trinity_with_suffix(store, data_snapshot_ref)
    selected_core_ref = ArtifactRef.model_validate(selected_ref.model_dump(mode="python"))
    other_core_ref = ArtifactRef.model_validate(other_ref.model_dump(mode="python"))
    state = _policy_verified_start_state(store, selected_ref, selected_ref)
    if substituted_side == "input":
        state.inputs[INPUT_TRINITY_BUNDLE_REF] = other_core_ref
    else:
        state.params[INPUT_TRINITY_BUNDLE_REF] = other_core_ref.model_dump(mode="json")

    expected_input_ref = other_core_ref if substituted_side == "input" else selected_core_ref
    expected_launch_ref = other_core_ref if substituted_side == "launch" else selected_core_ref
    with pytest.raises(ValueError, match="policy_verified_trinity_launch_ref_mismatch"):
        run_policy_verified_workflow(state, store=store)

    assert ArtifactRef.model_validate(state.inputs[INPUT_TRINITY_BUNDLE_REF]) == (
        expected_input_ref
    )
    assert ArtifactRef.model_validate(state.params[INPUT_TRINITY_BUNDLE_REF]) == (
        expected_launch_ref
    )
    assert expected_input_ref != expected_launch_ref
    assert selected_core_ref != other_core_ref


def _selected_fixture_trinity_with_suffix(store: FileSystemCAS, data_snapshot_ref: DataSnapshotRef):
    return data_snapshot_ref, _put_supplied_trinity(store, data_snapshot_ref, suffix="_other")


@pytest.mark.parametrize(
    "mutation", ["omit_input", "missing_profile", "change_argument", "change_input"]
)
def test_verified_registry_needs_the_selected_input_even_with_a_launch_argument(
    tmp_path, mutation: str
) -> None:
    store = FileSystemCAS(tmp_path)
    _snapshot, trinity = _selected_fixture_trinity(store)
    state = _policy_verified_start_state(store, trinity, trinity)
    selected = state.inputs[INPUT_REGISTRY_BUNDLE_REF]
    launch = selected
    altered = selected.model_copy(update={"manifest_profile_sha256": "sha256:" + "0" * 64})
    if mutation == "omit_input":
        del state.inputs[INPUT_REGISTRY_BUNDLE_REF]
        reason = "registry_bundle_ref_input_missing_or_invalid"
    elif mutation == "missing_profile":
        launch = selected.model_copy(update={"manifest_profile_sha256": None})
        state.inputs[INPUT_REGISTRY_BUNDLE_REF] = launch
        reason = "registry_bundle_ref_selected_profile_missing_or_invalid"
    else:
        if mutation == "change_input":
            state.inputs[INPUT_REGISTRY_BUNDLE_REF] = altered
        else:
            launch = altered
        reason = "registry_bundle_ref must be CAS-pinned"
    with pytest.raises(ValueError, match=reason) as rejected:
        run_policy_verified_workflow(state, store=store, registry_bundle_ref=launch)
    refusal = str(rejected.value)
    assert reason in refusal
    assert state.verified_policy_report_ref is None
    assert ARTIFACT_PROGRAM_GRAPH_REF not in state.artifacts_index


def test_policy_verified_rejects_argument_only_trinity_binding(tmp_path) -> None:
    store = FileSystemCAS(tmp_path)
    _data_ref, selected_ref = _selected_fixture_trinity(store)
    state = _policy_verified_start_state(store, None, selected_ref)

    with pytest.raises(ValueError, match="policy_verified_trinity_input_ref_missing_or_invalid"):
        run_policy_verified_workflow(state, store=store)

    assert INPUT_TRINITY_BUNDLE_REF not in state.inputs


def test_policy_verified_does_not_fill_a_missing_trinity_manifest_profile(tmp_path) -> None:
    store = FileSystemCAS(tmp_path)
    _data_ref, selected_ref = _selected_fixture_trinity(store)
    profileless_ref = selected_ref.model_copy(update={"manifest_profile_sha256": None})
    state = _policy_verified_start_state(store, profileless_ref)

    with pytest.raises(ValueError, match="policy_verified_trinity_selected_profile_missing"):
        run_policy_verified_workflow(state, store=store)

    assert INPUT_TRINITY_BUNDLE_REF not in state.params
    assert profileless_ref.manifest_profile_sha256 is None


def _assert_trinity_bind_rejected(store: FileSystemCAS, ref: object) -> None:
    state = ExperimentState(
        run_id="R_policy_verified_bind_probe",
        inputs={INPUT_TRINITY_BUNDLE_REF: ref},
    )
    outcome = BindFoundryInputsNode().execute(SimpleNamespace(store=store), state)
    assert outcome.status == "fail"
    assert outcome.error is not None
    assert "Unable to verify the selected Trinity bundle" in outcome.error.message


def test_policy_verified_rejects_a_substituted_trinity_profile(tmp_path) -> None:
    store = FileSystemCAS(tmp_path)
    _data_ref, selected_ref = _selected_fixture_trinity(store)
    selected_core_ref = ArtifactRef.model_validate(selected_ref.model_dump(mode="python"))
    bad_profile_ref = selected_core_ref.model_copy(
        update={"manifest_profile_sha256": "sha256:" + "0" * 64}
    )
    _assert_trinity_bind_rejected(store, bad_profile_ref)


def test_policy_verified_rejects_trinity_cas_content_mutation(tmp_path) -> None:
    store = FileSystemCAS(tmp_path)
    _data_ref, selected_ref = _selected_fixture_trinity(store)
    selected_core_ref = ArtifactRef.model_validate(selected_ref.model_dump(mode="python"))
    blob_path, _manifest_path = store._paths(selected_core_ref.artifact_id)
    blob_path.write_bytes(blob_path.read_bytes() + b" ")
    _assert_trinity_bind_rejected(store, selected_core_ref)


def test_policy_verified_rejects_unsupported_trinity_schema_version(tmp_path) -> None:
    store = FileSystemCAS(tmp_path)
    _data_ref, selected_ref = _selected_fixture_trinity(store)
    bundle = load_trinity_bundle_artifact(ensure_ir_artifact_store(store), selected_ref)
    payload = bundle.model_dump(mode="json")
    payload["schema_version"] = "2.0"
    unsupported_ref = store.put_json(
        payload,
        PutOptions(
            kind=TrinityBundle.ARTIFACT_KIND,
            media_type=TrinityBundle.ARTIFACT_MEDIA_TYPE,
            schema=SchemaInfo(name=TrinityBundle.ARTIFACT_SCHEMA_NAME, version="2.0"),
        ),
        canon_spec=CanonSpec(forbid_floats=False),
        return_selected_profile=True,
    )
    _assert_trinity_bind_rejected(store, unsupported_ref)
