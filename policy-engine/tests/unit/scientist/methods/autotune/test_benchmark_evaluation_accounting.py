"""Selected CAS bindings and retained attempt accounting for benchmark runs."""

from decimal import Decimal

import pytest
from pydantic import ValidationError

from polisyos.core.artifacts.manifest import ArtifactRef, SchemaInfo, input_ref_from_artifact_ref
from polisyos.core.artifacts.store import FileSystemCAS
from polisyos.core.artifacts.write_contract import ArtifactWriteOptions
from polisyos.core.canon.canon_json import CanonSpec
from polisyos.core.contracts import AgentPipelineCostEvent
from polisyos.scientist.methods.autotune.models import (
    BenchmarkEvaluation,
    BenchmarkEvaluationAttempt,
    BenchmarkExecutionAccounting,
    BenchmarkSplit,
    BenchmarkSplitManifest,
    BenchmarkSuite,
    MutationArtifact,
    load_model_artifact,
    persist_benchmark_evaluation,
    persist_benchmark_suite,
    persist_mutation_artifact,
    persist_split_manifest,
    read_benchmark_evaluation,
)


def _put_json(store: FileSystemCAS, payload: object, *, kind: str, name: str):
    return store.put_json(
        payload,
        ArtifactWriteOptions(
            kind=kind,
            media_type="application/json",
            schema=SchemaInfo(name=name, version="1.0"),
        ),
        canon_spec=CanonSpec(forbid_floats=False),
        return_selected_profile=True,
    )


def _reported_event(event_id: str, *, attempt: int) -> AgentPipelineCostEvent:
    return AgentPipelineCostEvent(
        event_id=event_id,
        cost_origin="reported",
        amount=Decimal("0.125"),
        settlement_status="committed",
        durability="ledger",
        control_job_attempt=attempt,
        receipts=(f"receipt:{event_id}",),
    )


def _unknown_event(event_id: str, *, attempt: int) -> AgentPipelineCostEvent:
    return AgentPipelineCostEvent(
        event_id=event_id,
        cost_origin="unknown",
        settlement_status="unknown",
        durability="ledger",
        control_job_attempt=attempt,
    )


def _persist_accounted_evaluation(
    store: FileSystemCAS,
    *,
    sample_count: int = 3,
    split: BenchmarkSplit = BenchmarkSplit.SELECTION,
):
    suite = BenchmarkSuite(suite_id="synthetic_accounting_suite")
    suite_ref = persist_benchmark_suite(store, suite, return_selected_profile=True)
    candidate_ref = persist_mutation_artifact(
        store,
        MutationArtifact(loop_id="synthetic_accounting"),
        inputs=[input_ref_from_artifact_ref(suite_ref, role="benchmark_suite")],
        return_selected_profile=True,
    )
    assigned_ids = ["case-a", "case-b", "case-c"]
    split_manifest = BenchmarkSplitManifest(
        suite_id=suite.suite_id,
        selection_ids=assigned_ids if split is BenchmarkSplit.SELECTION else [],
        hidden_holdout_ids=assigned_ids if split is BenchmarkSplit.HIDDEN_HOLDOUT else [],
    )
    split_ref = persist_split_manifest(store, split_manifest, suite_ref=suite_ref)
    rule_ref = _put_json(
        store,
        {"rule_id": "synthetic-rule", "revision": "r1"},
        kind="benchmark.rule",
        name="tests.BenchmarkRule",
    )
    linked_evidence_ref = _put_json(
        store,
        {"evidence": "synthetic input"},
        kind="benchmark.evidence",
        name="tests.BenchmarkEvidence",
    )
    attempts: list[BenchmarkEvaluationAttempt] = []
    events = (
        _reported_event("evt-1", attempt=1),
        None,
        _unknown_event("evt-3", attempt=3),
        _reported_event("evt-4", attempt=4),
    )
    outcomes = ("success", "useful_limitation", "unsafe_assumption", "failed")
    for index, (outcome, event) in enumerate(zip(outcomes, events, strict=True), start=1):
        usage_ref = _put_json(
            store,
            {
                "attempt_index": index,
                "cost_events": [] if event is None else [event.model_dump(mode="json")],
            },
            kind="benchmark.usage_report",
            name="tests.BenchmarkUsageReport",
        )
        model_invocations = 0 if event is None else 1
        attempts.append(
            BenchmarkEvaluationAttempt(
                attempt_index=index,
                outcome=outcome,
                model_invocations=model_invocations,
                tool_invocations=0,
                cas_reads=0,
                cas_writes=0,
                usage_source_ref=usage_ref,
                cost_events=() if event is None else (event,),
                cost_events_complete=True,
            )
        )
    evaluation = BenchmarkEvaluation(
        loop_id="synthetic_accounting",
        suite_id=suite.suite_id,
        candidate_ref=candidate_ref,
        runtime_split_type=split,
        sample_counts={split.value: sample_count},
        status="limited",
        benchmark_suite_ref=suite_ref,
        split_manifest_ref=split_ref,
        benchmark_rule_ref=rule_ref,
        linked_evidence_refs=[linked_evidence_ref],
        execution_accounting=BenchmarkExecutionAccounting(
            code_revision="a" * 40,
            model_revision="provider/model-r1",
            run_mode=split,
            repeat_index=1,
            expected_attempt_count=4,
            attempts=attempts,
        ),
    )
    return evaluation, persist_benchmark_evaluation(store, evaluation)


def test_selected_accounting_refs_and_every_attempt_survive_cas_readback(tmp_path) -> None:
    """The persisted evaluation keeps successful, limited, unsafe, and failed attempts."""
    store = FileSystemCAS(tmp_path / "cas")
    evaluation, evaluation_ref = _persist_accounted_evaluation(store)

    replayed = read_benchmark_evaluation(store, evaluation_ref)

    assert replayed == evaluation
    manifest = store.get_manifest(evaluation_ref)
    role_refs = {item.role: item for item in manifest.inputs}
    assert role_refs["benchmark_suite"].manifest_profile_sha256 == (
        evaluation.benchmark_suite_ref.manifest_profile_sha256
    )
    assert role_refs["benchmark_split_manifest"].manifest_profile_sha256 == (
        evaluation.split_manifest_ref.manifest_profile_sha256
    )
    assert role_refs["benchmark_rule"].manifest_profile_sha256 == (
        evaluation.benchmark_rule_ref.manifest_profile_sha256
    )
    assert all(f"benchmark_attempt_usage_{index:04d}" in role_refs for index in range(1, 5))
    assert [attempt.outcome for attempt in replayed.execution_accounting.attempts] == [
        "success",
        "useful_limitation",
        "unsafe_assumption",
        "failed",
    ]


def test_readback_rejects_removed_attempt_usage_edge(tmp_path) -> None:
    """Removing one retry source makes the exact input lineage fail on readback."""
    store = FileSystemCAS(tmp_path / "cas")
    _, evaluation_ref = _persist_accounted_evaluation(store)
    manifest = store.get_manifest(evaluation_ref)
    altered_ref = store.put_bytes(
        store.get_bytes(evaluation_ref),
        ArtifactWriteOptions(
            kind=manifest.kind,
            media_type=manifest.media_type,
            schema=manifest.artifact_schema,
            producer=manifest.producer,
            env=manifest.env,
            inputs=[
                item for item in manifest.inputs if item.role != "benchmark_attempt_usage_0002"
            ],
            canon=manifest.canon,
            governance=manifest.governance,
            tenant_context=manifest.tenant_context,
            same_input_closure=manifest.same_input_closure,
            authority=manifest.authority,
            warnings=manifest.warnings,
        ),
        return_selected_profile=True,
    )

    with pytest.raises(ValueError, match="manifest_lineage_mismatch"):
        read_benchmark_evaluation(store, altered_ref)


def test_persist_refuses_a_selected_but_missing_usage_artifact(tmp_path) -> None:
    """A selected-looking but unresolved source cannot be written into the accounting chain."""
    store = FileSystemCAS(tmp_path / "cas")
    evaluation, _ = _persist_accounted_evaluation(store)
    accounting = evaluation.execution_accounting
    first_attempt = accounting.attempts[0].model_copy(
        update={"usage_source_ref": _fake_selected_ref()}
    )
    changed_accounting = accounting.model_copy(
        update={"attempts": (first_attempt, *accounting.attempts[1:])}
    )
    changed_evaluation = evaluation.model_copy(update={"execution_accounting": changed_accounting})

    with pytest.raises(ValueError, match="selected_source_unverified"):
        persist_benchmark_evaluation(store, changed_evaluation)


def test_accounting_rejects_truncated_attempt_rows() -> None:
    """The expected total catches an accidentally dropped retained attempt."""
    with pytest.raises(ValidationError, match="attempt_count_mismatch"):
        BenchmarkExecutionAccounting(
            code_revision="a" * 40,
            model_revision="provider/model-r1",
            run_mode=BenchmarkSplit.SELECTION,
            repeat_index=0,
            expected_attempt_count=2,
            attempts=[
                BenchmarkEvaluationAttempt(
                    attempt_index=1,
                    outcome="failed",
                    model_invocations=1,
                    usage_source_ref=_fake_selected_ref(),
                    cost_events=(_reported_event("evt-1", attempt=1),),
                    cost_events_complete=True,
                )
            ],
        )


def _fake_selected_ref() -> ArtifactRef:
    from polisyos.core.artifacts.ids import ArtifactID

    return ArtifactRef(
        artifact_id=ArtifactID("sha256:" + "1" * 64),
        kind="benchmark.usage_report",
        media_type="application/json",
        manifest_profile_sha256="sha256:" + "2" * 64,
    )


def test_cost_event_owner_must_match_attempt() -> None:
    """A provider event from a different control-job attempt cannot be reused."""
    with pytest.raises(ValidationError, match="cost_event_attempt_mismatch"):
        BenchmarkEvaluationAttempt(
            attempt_index=1,
            outcome="failed",
            model_invocations=1,
            usage_source_ref=_fake_selected_ref(),
            cost_events=(_reported_event("evt-1", attempt=2),),
            cost_events_complete=True,
        )


def test_accounted_candidate_cannot_set_the_live_promotion_flag(tmp_path) -> None:
    """The existing registry promotion consumer cannot promote an accounted candidate."""
    store = FileSystemCAS(tmp_path / "cas")
    evaluation, _ = _persist_accounted_evaluation(store)

    with pytest.raises(ValidationError, match="accounting_candidate_not_promotable"):
        BenchmarkEvaluation.model_validate({**evaluation.model_dump(), "promotable": True})
    bypassed_model = evaluation.model_copy(update={"promotable": True})
    with pytest.raises(ValidationError, match="accounting_candidate_not_promotable"):
        persist_benchmark_evaluation(store, bypassed_model)


def test_split_manifest_rejects_duplicate_ids_within_one_partition() -> None:
    """The assignment is unique even when the duplicate remains in one split."""
    with pytest.raises(ValidationError, match="duplicate_item_id"):
        BenchmarkSplitManifest(
            suite_id="synthetic",
            selection_ids=["case-a", "case-a"],
        )


def test_split_manifest_preserves_independent_families_for_the_consumer(tmp_path) -> None:
    """The selected split cannot place related synthetic cases on opposite sides."""
    store = FileSystemCAS(tmp_path / "cas")
    suite = BenchmarkSuite(suite_id="independent_family_suite")
    suite_ref = persist_benchmark_suite(store, suite, return_selected_profile=True)
    manifest = BenchmarkSplitManifest(
        suite_id=suite.suite_id,
        id_field="case_id",
        family_field="source_family",
        selection_ids=["selection-a", "selection-b"],
        holdout_ids=["holdout-a"],
        family_assignments={
            "selection-a": " family-public-a ",
            "selection-b": "family-public-a",
            "holdout-a": "family-public-b",
        },
    )

    split_ref = persist_split_manifest(store, manifest, suite_ref=suite_ref)
    replayed = load_model_artifact(store, split_ref, BenchmarkSplitManifest)
    partitions = replayed.partition_rows(
        [
            {"case_id": "selection-b", "source_family": "family-public-a"},
            {"case_id": "holdout-a", "source_family": "family-public-b"},
            {"case_id": "selection-a", "source_family": " family-public-a "},
        ],
        suite=suite,
    )

    assert [row["case_id"] for row in partitions[BenchmarkSplit.SELECTION]] == [
        "selection-b",
        "selection-a",
    ]
    assert [row["case_id"] for row in partitions[BenchmarkSplit.HOLDOUT]] == ["holdout-a"]
    assert replayed.family_assignments["selection-a"] == "family-public-a"


def test_split_manifest_without_family_data_keeps_legacy_serialization() -> None:
    """Existing manifests do not claim independence when no family evidence exists."""
    payload = BenchmarkSplitManifest(
        suite_id="legacy_split_suite",
        selection_ids=["selection-a"],
        holdout_ids=["holdout-a"],
    ).model_dump()

    assert "family_field" not in payload
    assert "family_assignments" not in payload


def test_split_manifest_rejects_a_related_family_across_selection_and_holdout() -> None:
    """A shared synthetic source family invalidates an independent comparison."""
    with pytest.raises(ValidationError, match="family_crosses_splits"):
        BenchmarkSplitManifest(
            suite_id="independent_family_suite",
            selection_ids=["selection-a"],
            holdout_ids=["holdout-a"],
            family_field="source_family",
            family_assignments={
                "selection-a": "same-family",
                "holdout-a": "same-family",
            },
        )


def test_split_manifest_rejects_family_content_drift_before_evaluation() -> None:
    """A changed family binding cannot silently reuse the original split assignment."""
    suite = BenchmarkSuite(suite_id="independent_family_suite")
    manifest = BenchmarkSplitManifest(
        suite_id=suite.suite_id,
        id_field="case_id",
        family_field="source_family",
        selection_ids=["selection-a"],
        holdout_ids=["holdout-a"],
        family_assignments={
            "selection-a": "family-public-a",
            "holdout-a": "family-public-b",
        },
    )

    with pytest.raises(ValueError, match="family_binding_mismatch"):
        manifest.partition_rows(
            [
                {"case_id": "selection-a", "source_family": "family-public-a"},
                {"case_id": "holdout-a", "source_family": "family-public-a"},
            ],
            suite=suite,
        )


@pytest.mark.parametrize(
    ("mutation", "reason"),
    [
        ("append_item", "assignments_incomplete"),
        ("remove_family", "assignments_incomplete"),
        ("merge_families", "family_crosses_splits"),
    ],
)
def test_partition_rows_revalidates_nested_manifest_mutations(mutation, reason) -> None:
    """A mutable list or mapping cannot bypass split checks after construction."""
    suite = BenchmarkSuite(suite_id="independent_family_suite")
    manifest = BenchmarkSplitManifest(
        suite_id=suite.suite_id,
        id_field="case_id",
        family_field="source_family",
        selection_ids=["selection-a"],
        holdout_ids=["holdout-a"],
        family_assignments={
            "selection-a": "family-public-a",
            "holdout-a": "family-public-b",
        },
    )
    if mutation == "append_item":
        manifest.selection_ids.append("selection-b")
    elif mutation == "remove_family":
        manifest.family_assignments.pop("holdout-a")
    else:
        manifest.family_assignments["holdout-a"] = "family-public-a"

    with pytest.raises(ValidationError, match=reason):
        manifest.partition_rows(
            [
                {"case_id": "selection-a", "source_family": "family-public-a"},
                {"case_id": "holdout-a", "source_family": "family-public-b"},
            ],
            suite=suite,
        )


@pytest.mark.parametrize(
    ("field", "expected_reason"),
    [
        (" source_family", "field_not_canonical"),
        ("case_id", "field_matches_id_field"),
    ],
)
def test_split_manifest_requires_a_distinct_canonical_family_field(field, expected_reason) -> None:
    """A padded or ID-identical field does not establish source-family separation."""
    with pytest.raises(ValidationError, match=expected_reason):
        BenchmarkSplitManifest(
            suite_id="independent_family_suite",
            id_field="case_id",
            family_field=field,
            selection_ids=["selection-a"],
            holdout_ids=["holdout-a"],
            family_assignments={
                "selection-a": "family-public-a",
                "holdout-a": "family-public-b",
            },
        )


def test_scoped_accounting_rejects_unselected_usage_source() -> None:
    """A candidate count cannot enter the persisted accounting chain without a selected source."""
    from polisyos.core.artifacts.ids import ArtifactID

    with pytest.raises(ValidationError, match="usage_source_profile_required"):
        BenchmarkEvaluationAttempt(
            attempt_index=1,
            outcome="failed",
            model_invocations=0,
            usage_source_ref=ArtifactRef(
                artifact_id=ArtifactID("sha256:" + "1" * 64),
                kind="benchmark.usage_report",
                media_type="application/json",
            ),
        )
