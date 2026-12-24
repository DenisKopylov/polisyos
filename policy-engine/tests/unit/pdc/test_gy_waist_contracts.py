from __future__ import annotations

import copy
import gc
import hashlib
import json
import re
import tracemalloc
from collections.abc import Callable

import pytest
from pydantic import ValidationError

import polisyos.pdc as pdc_module
import polisyos.pdc._impl.gy_waist as gy_waist_module
from polisyos.pdc import (
    GY_N11_CONFIDENCE_CONTRACT_PROJECTION_OWNER,
    ApplicabilityResult,
    ArtifactEnvelope,
    ArtifactRef,
    AuthorityBoundary,
    AuthorityDerivationTrace,
    BudgetVector,
    CertifiedOperationEnvelope,
    DecisionGrade,
    EvidenceBasis,
    EvidenceKind,
    GyArtifactProjectionOwner,
    GyArtifactProjectionRule,
    GyComparisonAdmission,
    GyComparisonOwnerRule,
    OperationClass,
    OperationContract,
    OperationInvocationRecord,
    PortSpec,
    PromotionObligationClass,
    PromotionRiskSpendRecord,
    PromotionRiskSpendSummary,
    SearchLedgerEvent,
    SearchTerminalKind,
    SearchTerminalState,
    VOISelectionAudit,
    WorkspaceContract,
    assert_ring2_verifier_provenance,
    build_gy_comparison_projection_plan,
    build_gy_comparison_projection_plan_from_manifest,
    gy_artifact_self_identity_projection,
    gy_comparison_content_hash,
    gy_content_hash,
    gy_content_hash_rows,
    gy_recorded_content_hash,
    is_gy_content_hash_excluded_field,
    is_gy_declared_non_authority_block,
    reconcile_gy_operational_leaves,
    strip_gy_volatile_fields,
)
from polisyos.pdc._impl.gy_waist import (
    PROMOTION_RISK_CONDITIONALITY_CAVEAT,
    ArtifactEnvelopeVerification,
    GyOperationalReconciliationError,
)


def _artifact_ref(artifact_id: str = "artifact-base") -> ArtifactRef:
    return ArtifactRef.from_payload(
        artifact_id=artifact_id,
        artifact_type="BaseDataset",
        payload={"rows": [{"firm_id": 1}], "created_at": "2026-06-15T10:00:00Z"},
        schema_ref="policyos.gy.fixture.v1",
        uri=f"cas://{artifact_id}",
        version="v1",
    )


def _boundary(
    *,
    evidence_kind: EvidenceKind = "measurement",
    decision_grade: DecisionGrade = "descriptive_only",
    authoritative_for: list[str] | None = None,
    may_not_use_for: list[str] | None = None,
    evidence_basis: EvidenceBasis | None = None,
) -> AuthorityBoundary:
    return AuthorityBoundary(
        boundary_id="boundary-test",
        authoritative_for=authoritative_for or ["claim:descriptive:ua-msme"],
        may_not_use_for=may_not_use_for or ["claim:causal:ua-msme"],
        source_authority="deterministic_producer",
        posture="governed",
        rule_version_refs=["policyos.gy.authority.v1"],
        evidence_kind=evidence_kind,
        decision_grade=decision_grade,
        evidence_basis=evidence_basis
        or EvidenceBasis(
            producer_roots=[_artifact_ref()],
            method_refs=["catalog.fetch"],
            calibration_refs=[],
            counterexamples_closed=[],
        ),
        known_limits=["estimate-port only"],
    )


def test_gy_evidence_hash_strips_volatile_time_fields() -> None:
    payload = {"value": 3, "created_at": "2026-06-15T10:00:00Z", "ms": 1}
    first = gy_content_hash(payload)
    second = gy_content_hash({"value": 3, "created_at": "2026-06-15T11:30:00Z", "ms": 999})

    assert first == second
    assert first.startswith("sha256:")
    assert (
        ArtifactRef.from_payload(
            artifact_id="artifact-hash",
            artifact_type="BaseDataset",
            payload=payload,
            schema_ref="policyos.gy.fixture.v1",
            uri="cas://artifact-hash",
            version="v1",
        ).content_hash
        == first
    )


def test_gy_operation_rule_identity_tracks_live_policy_and_refuses_closures(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The local discriminator is not a persisted hash or authority claim."""
    identity = pdc_module.gy_content_hash_operation_rule_identity()
    assert identity is not None
    assert pdc_module.gy_content_hash_operation_rule_identity() == identity
    with monkeypatch.context() as changed:
        changed.setattr(
            gy_waist_module,
            "GY_CONTENT_HASH_EXCLUDED_FIELDS",
            (*gy_waist_module.GY_CONTENT_HASH_EXCLUDED_FIELDS, "extra_field"),
        )
        assert pdc_module.gy_content_hash_operation_rule_identity() != identity
    original = gy_waist_module.is_gy_content_hash_excluded_field

    def closure(key: str) -> bool:
        return original(key)

    with monkeypatch.context() as changed:
        changed.setattr(gy_waist_module, "is_gy_content_hash_excluded_field", closure)
        assert pdc_module.gy_content_hash_operation_rule_identity() is None
    with monkeypatch.context() as changed:
        changed.setattr(
            gy_waist_module,
            "GY_CONTENT_HASH_EXCLUDED_FIELDS",
            list(gy_waist_module.GY_CONTENT_HASH_EXCLUDED_FIELDS),
        )
        assert pdc_module.gy_content_hash_operation_rule_identity() is None


def _reference_gy_content_hash_excluded_field(key: str) -> bool:
    """Retain the pre-index predicate as an independent behavioral oracle."""

    normalized = key.lower()
    return any(
        normalized.endswith(rule[1:]) if rule.startswith("*") else normalized == rule
        for rule in pdc_module.GY_CONTENT_HASH_EXCLUDED_FIELDS
    )


def _reference_strip_gy_volatile_fields(value: object) -> object:
    """Recompute the existing recursive projection without production helpers."""

    if isinstance(value, dict):
        return {
            str(key): _reference_strip_gy_volatile_fields(item)
            for key, item in value.items()
            if not _reference_gy_content_hash_excluded_field(str(key))
        }
    if isinstance(value, (list, tuple)):
        return [_reference_strip_gy_volatile_fields(item) for item in value]
    return value


def _reference_gy_content_hash(value: object) -> str:
    """Recompute the established canonical hash over the reference projection."""

    payload = json.dumps(
        _reference_strip_gy_volatile_fields(value),
        sort_keys=True,
        separators=(",", ":"),
        default=str,
    ).encode("utf-8")
    return "sha256:" + hashlib.sha256(payload).hexdigest()


def test_gy_hash_exclusion_index_matches_all_declared_rules_and_near_misses() -> None:
    rules = pdc_module.GY_CONTENT_HASH_EXCLUDED_FIELDS
    expected_exact = frozenset(rule for rule in rules if not rule.startswith("*"))
    expected_suffixes = tuple(rule[1:] for rule in rules if rule.startswith("*"))
    assert expected_exact == gy_waist_module._GY_CONTENT_HASH_EXCLUDED_EXACT_FIELDS
    assert expected_suffixes == gy_waist_module._GY_CONTENT_HASH_EXCLUDED_SUFFIXES

    candidates = [
        "",
        "*",
        "*_ms",
        "_ms",
        "elapsed_msx",
        "elapsed_msm",
        "not_runtime_metrics",
        "runtime_metrics_extra",
        "not_at",
        "payload-at",
        "payload_latency",
        "payload_latencyx",
        "payload_duration",
        "payload_durationx",
        "ITEM_MS",
        "Item_At",
        "ẞ_ms",
        "ß_ms",
        "emoji_µs",
    ]
    for rule in rules:
        if rule.startswith("*"):
            positive = "payload" + rule[1:]
            uppercase = "PAYLOAD" + rule[1:].upper()
        else:
            positive = rule
            uppercase = rule.upper()
        assert is_gy_content_hash_excluded_field(positive)
        assert is_gy_content_hash_excluded_field(uppercase)
        candidates.extend(
            (
                positive,
                uppercase,
                positive + "x",
                "prefix_" + positive,
                "not-" + positive,
            )
        )

    for key in candidates:
        assert is_gy_content_hash_excluded_field(key) is (
            _reference_gy_content_hash_excluded_field(key)
        ), key


def test_gy_hash_exclusion_index_preserves_rebound_public_rule_tuple(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        gy_waist_module,
        "GY_CONTENT_HASH_EXCLUDED_FIELDS",
        ("exact_marker", "*_suffix"),
    )

    assert is_gy_content_hash_excluded_field("EXACT_MARKER")
    assert is_gy_content_hash_excluded_field("row_suffix")
    assert not is_gy_content_hash_excluded_field("created_at")


def test_gy_hash_index_preserves_nested_semantic_rows_and_reference_hash() -> None:
    payload = {
        "semantic_rows": [
            {
                "row_id": "row-1",
                "value": 2,
                "created_at": "2026-10-13T10:00:00Z",
                "diagnostics": {"policy_atlas": "retained", "p95_latency": 4},
            },
            {
                "row_id": "row-2",
                "value": 3,
                "finished_at": "2026-10-13T10:01:00Z",
            },
        ],
        "trace": (
            {"elapsed": 3, "elapsed_ms": 20, "nested": [{"name": "kept"}]},
            [{"runtime_metrics": {"sample_ms": 10}, "content": "retained"}],
        ),
        7: {"timestamp": "2026-10-13T10:02:00Z", "label": "retained"},
    }

    projected = strip_gy_volatile_fields(payload)
    expected = _reference_strip_gy_volatile_fields(payload)
    assert projected == expected
    assert isinstance(projected, dict)
    assert projected["semantic_rows"] == [
        {
            "row_id": "row-1",
            "value": 2,
            "diagnostics": {"policy_atlas": "retained"},
        },
        {"row_id": "row-2", "value": 3},
    ]
    assert gy_content_hash(payload) == _reference_gy_content_hash(payload)


def test_gy_content_hash_streams_five_measurement_rows_and_reduces_peak() -> None:
    """Stream the whole semantic payload while preserving the legacy digest."""

    profile = {
        "profile_id": "selected-profile-5",
        "schema_version": "controlled.measurement-profile.v1",
        "created_at": "2026-10-20T10:00:00Z",
    }
    shared_basis = {
        "basis_id": "producer-basis-5",
        "source_family": "measurement",
        "label": "доказ — measurement",
        "verification": {"status": "candidate", "method": "controlled-fixture"},
    }
    sample_text = "x" * 1024
    measurements = [
        {
            "measurement_id": f"measurement-{index}",
            "estimate": float(index),
            "selected_source_profile": profile,
            "source_basis": shared_basis,
            "lineage": [
                {
                    "sample_id": f"sample-{index}-{sample_index}",
                    "content": f"{index}:{sample_index}:{sample_text}",
                }
                for sample_index in range(64)
            ],
            "runtime_metrics": {"duration_ms": index + 1},
        }
        for index in range(5)
    ]
    payload = {"selected_source_profile": profile, "measurements": measurements}

    def measure_peak(operation: Callable[[], str]) -> tuple[str, int]:
        gc.collect()
        tracemalloc.start()
        try:
            result = operation()
            _, peak = tracemalloc.get_traced_memory()
        finally:
            tracemalloc.stop()
        return result, peak

    gc_was_enabled = gc.isenabled()
    gc.disable()
    try:
        expected_hash, legacy_peak = measure_peak(lambda: _reference_gy_content_hash(payload))
        actual_hash, streamed_peak = measure_peak(lambda: gy_content_hash(payload))
    finally:
        if gc_was_enabled:
            gc.enable()

    assert actual_hash == expected_hash
    assert streamed_peak < legacy_peak / 2

    equal_unshared_payload = {
        "selected_source_profile": copy.deepcopy(profile),
        "measurements": [
            {
                **measurement,
                "selected_source_profile": copy.deepcopy(profile),
                "source_basis": copy.deepcopy(shared_basis),
            }
            for measurement in measurements
        ],
    }
    assert gy_content_hash(equal_unshared_payload) == actual_hash

    changed_measurements = list(measurements)
    changed_measurements[-1] = {**measurements[-1], "estimate": 99.0}
    changed_payload = {**payload, "measurements": changed_measurements}
    assert gy_content_hash(changed_payload) != actual_hash


def test_gy_content_hash_retains_legacy_default_str_fallback() -> None:
    """Keep established hashing for custom containers and non-JSON scalar values."""

    class DictSubclass(dict[str, object]):
        pass

    class RenderedValue:
        def __str__(self) -> str:
            return "legacy-rendered-value"

    payload = {
        "custom_mapping": DictSubclass({"created_at": "excluded", "value": 3}),
        "custom_scalar": RenderedValue(),
        "bytes": b"legacy-bytes",
    }

    assert gy_content_hash(payload) == _reference_gy_content_hash(payload)


def test_gy_content_hash_rows_matches_the_legacy_complete_envelope() -> None:
    """A one-shot row stream preserves the exact historical columns/rows digest."""
    columns = ["dataset_id", "raw_variable", "canonical_var", "confidence", "evidence"]
    rows = [
        ("dataset-1", "довіра", "trust", 0.75, None),
        (
            "dataset-2",
            "GDP",
            "income",
            0.0,
            {"nested": {"created_at": "volatile", "semantic": "retained"}, "ok": True},
        ),
    ]
    expected = _reference_gy_content_hash({"columns": columns, "rows": rows})

    assert gy_content_hash_rows(columns, iter(rows)) == expected
    assert gy_content_hash_rows(columns, iter(rows[:-1])) != expected

    with pytest.raises(TypeError, match="row_not_plain_json_sequence"):
        gy_content_hash_rows(columns, iter([{"not": "a database row sequence"}]))


def test_gy_content_hash_rows_handles_empty_stream_and_rejects_cycles() -> None:
    """The canonical envelope keeps empty input and rejects an unrepeatable cycle."""
    columns = ["dataset_id", "value"]
    expected = _reference_gy_content_hash({"columns": columns, "rows": ()})
    assert gy_content_hash_rows(columns, iter(())) == expected

    cyclic_row: list[object] = []
    cyclic_row.append(cyclic_row)
    with pytest.raises(TypeError, match="row_not_plain_json_sequence"):
        gy_content_hash_rows(columns, iter(((cyclic_row,),)))


def test_gy_content_hash_rows_encodes_before_consuming_the_next_row(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A source row is encoded before the stream advances to its next batch item."""

    class OneShotRows:
        def __init__(self) -> None:
            self.iterations = 0
            self.yielded = 0
            self.finished = False

        def __iter__(self) -> OneShotRows:
            self.iterations += 1
            if self.iterations != 1:
                raise AssertionError("row_source_reiterated")
            return self

        def __next__(self) -> tuple[str]:
            if self.yielded == 2:
                self.finished = True
                raise StopIteration
            self.yielded += 1
            return ("first" if self.yielded == 1 else "second",)

    rows = OneShotRows()
    encoder_type = gy_waist_module.json.JSONEncoder

    class ObservingEncoder(encoder_type):
        def encode(self, value: object) -> str:
            if value == "first":
                assert rows.yielded == 1
                assert not rows.finished
            return super().encode(value)

    monkeypatch.setattr(gy_waist_module.json, "JSONEncoder", ObservingEncoder)
    digest = gy_content_hash_rows(["value"], rows)

    assert digest.startswith("sha256:")
    assert rows.iterations == 1
    assert rows.yielded == 2
    assert rows.finished


def test_gy_content_hash_rows_propagates_source_errors_without_retry() -> None:
    """A one-shot owner error propagates once without a second traversal."""

    class FailingRows:
        def __init__(self) -> None:
            self.iterations = 0
            self.next_calls = 0

        def __iter__(self) -> FailingRows:
            self.iterations += 1
            if self.iterations != 1:
                raise AssertionError("row_source_reiterated")
            return self

        def __next__(self) -> tuple[str]:
            self.next_calls += 1
            if self.next_calls == 1:
                return ("before-error",)
            raise RuntimeError("fixture_row_stream_failed")

    rows = FailingRows()
    with pytest.raises(RuntimeError, match="fixture_row_stream_failed"):
        gy_content_hash_rows(["value"], rows)
    assert rows.iterations == 1
    assert rows.next_calls == 2


def test_gy_content_hash_rows_supports_reentrant_hashing() -> None:
    """Nested hash calls do not share traversal state or consume another source pass."""

    nested_rows = ("nested",)
    expected_nested = _reference_gy_content_hash({"columns": ["value"], "rows": [nested_rows]})

    class ReentrantRows:
        def __init__(self) -> None:
            self.iterations = 0
            self.next_calls = 0
            self.nested_digest: str | None = None

        def __iter__(self) -> ReentrantRows:
            self.iterations += 1
            if self.iterations != 1:
                raise AssertionError("row_source_reiterated")
            return self

        def __next__(self) -> tuple[str]:
            self.next_calls += 1
            if self.next_calls == 1:
                self.nested_digest = gy_content_hash_rows(["value"], iter((nested_rows,)))
                return ("outer",)
            raise StopIteration

    rows = ReentrantRows()
    actual_outer = gy_content_hash_rows(["value"], rows)

    assert actual_outer == _reference_gy_content_hash({"columns": ["value"], "rows": [("outer",)]})
    assert rows.nested_digest == expected_nested
    assert rows.iterations == 1


@pytest.mark.parametrize("depth", [499, 500, 600, 800])
def test_gy_content_hash_matches_legacy_at_deep_builtin_json_depths(depth: int) -> None:
    """Keep deep built-in payloads within the legacy digest boundary."""

    payload: object = 0
    for _ in range(depth):
        payload = {"x": payload}

    expected_hash = _reference_gy_content_hash(payload)
    if depth == 500:
        assert expected_hash == (
            "sha256:067fc5e142269deaabceaa85887c32a87a5263010b2e56194642be954d53a80b"
        )
    assert gy_content_hash(payload) == expected_hash


def test_gy_content_hash_uses_live_exclusion_behavior_not_rule_markers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    first = {"semantic": "same", "created_at": "2026-10-13T10:00:00Z"}
    second = {"semantic": "same", "created_at": "2026-10-13T11:00:00Z"}

    assert gy_content_hash(first) == gy_content_hash(second)
    monkeypatch.setattr(
        gy_waist_module,
        "is_gy_content_hash_excluded_field",
        lambda key: False,
    )
    assert gy_content_hash(first) != gy_content_hash(second)


@pytest.mark.parametrize(
    "declaration",
    [
        pytest.param("verification", id="scalar"),
        pytest.param(["verification"], id="list"),
        pytest.param(["verification", "verification"], id="repeated-list"),
    ],
)
def test_gy_comparison_predicate_recognizes_only_entirely_non_authority_declarations(
    declaration: object,
) -> None:
    block = {
        "authority_provenance": declaration,
        "deployment_identity": "run-specific",
    }

    assert is_gy_declared_non_authority_block(block)
    assert not is_gy_content_hash_excluded_field("confidence_ledger_projection")


@pytest.mark.parametrize(
    "block",
    [
        pytest.param({}, id="absent"),
        pytest.param({"authority_provenance": None}, id="null"),
        pytest.param({"authority_provenance": ""}, id="empty-scalar"),
        pytest.param({"authority_provenance": []}, id="empty-list"),
        pytest.param({"authority_provenance": {}}, id="mapping"),
        pytest.param({"authority_provenance": 42}, id="number"),
        pytest.param({"authority_provenance": [42]}, id="number-list"),
        pytest.param(
            {"authority_provenance": ["not_established"]},
            id="unrecognized",
        ),
        pytest.param(
            {"authority_provenance": ["verification", "canonical_repo"]},
            id="mixed-authority",
        ),
    ],
)
def test_gy_comparison_predicate_keeps_malformed_or_authority_blocks_governing(
    block: dict[str, object],
) -> None:
    assert not is_gy_declared_non_authority_block(block)


def _verification_semantic_projection(block: dict[str, object]) -> dict[str, object]:
    if not is_gy_declared_non_authority_block(block):
        raise ValueError("verification_declaration_invalid")
    return {
        "authority_provenance": block["authority_provenance"],
        "status": block["status"],
    }


def _verification_admission(
    block: dict[str, object],
    *,
    action: str = "project",
) -> GyComparisonAdmission:
    return GyComparisonAdmission(
        owner_rule="test.verification_receipt.v1",
        source_content_hash=gy_recorded_content_hash(block),
        projector=_verification_semantic_projection,
        action=action,  # type: ignore[arg-type]
    )


_VERIFICATION_OWNER_RULE = GyComparisonOwnerRule(
    projector=_verification_semantic_projection,
    action="project",
    predicate_provenance="recomputed",
)


def test_gy_comparison_projection_requires_owner_admission_and_preserves_full_record() -> None:
    recorded = {
        "governing_input": {"node_ref": "node-a"},
        "confidence_ledger_projection": {
            "authority_provenance": "verification",
            "deployment_identity": "deployment-a",
            "status": "refused",
        },
    }
    replayed = {
        "governing_input": {"node_ref": "node-a"},
        "confidence_ledger_projection": {
            "authority_provenance": "verification",
            "deployment_identity": "deployment-b",
            "status": "refused",
        },
    }

    recorded_plan = build_gy_comparison_projection_plan(
        recorded,
        admissions=(_verification_admission(recorded["confidence_ledger_projection"]),),
    )
    replayed_plan = build_gy_comparison_projection_plan(
        replayed,
        admissions=(_verification_admission(replayed["confidence_ledger_projection"]),),
    )

    assert gy_content_hash(recorded) != gy_content_hash(replayed)
    assert gy_comparison_content_hash(
        recorded,
        comparison_plan=recorded_plan,
    ) == gy_comparison_content_hash(
        replayed,
        comparison_plan=replayed_plan,
    )
    assert replayed_plan.preserve_admitted_blocks(recorded, replayed) == recorded
    assert strip_gy_volatile_fields(recorded) == recorded
    assert recorded["confidence_ledger_projection"]["deployment_identity"] == "deployment-a"

    unadmitted = copy.deepcopy(replayed)
    unadmitted["confidence_ledger_projection"]["deployment_identity"] = "deployment-c"
    with pytest.raises(ValueError, match="live_admission_unbound"):
        build_gy_comparison_projection_plan(
            unadmitted,
            admissions=(_verification_admission(recorded["confidence_ledger_projection"]),),
        )

    governing_replay = {
        **replayed,
        "governing_input": {"node_ref": "node-b"},
    }
    assert gy_comparison_content_hash(
        recorded,
        comparison_plan=recorded_plan,
    ) != gy_comparison_content_hash(
        governing_replay,
        comparison_plan=replayed_plan,
    )

    mixed_authority = copy.deepcopy(recorded)
    mixed_authority["confidence_ledger_projection"]["authority_provenance"] = [
        "verification",
        "canonical_repo",
    ]
    mixed_shift = copy.deepcopy(mixed_authority)
    mixed_shift["confidence_ledger_projection"]["deployment_identity"] = "deployment-b"
    assert gy_content_hash(mixed_authority) != gy_content_hash(mixed_shift)


def test_gy_comparison_legacy_migration_is_ephemeral_and_owner_bound() -> None:
    """A live owner may augment legacy custody without changing an old raw leaf."""

    def _project_v2(value: dict[str, object]) -> dict[str, object]:
        semantic = value.get("semantic_projection")
        if not isinstance(semantic, dict):
            raise ValueError("semantic_projection_missing")
        return {
            "governing_input": value["governing_input"],
            "semantic_projection": semantic,
        }

    def _migrate_legacy(
        previous: dict[str, object],
        current: dict[str, object],
    ) -> dict[str, object]:
        if previous.get("governing_input") != current.get("governing_input"):
            raise ValueError("legacy_governing_input_mismatch")
        migrated = copy.deepcopy(previous)
        migrated["semantic_projection"] = copy.deepcopy(current["semantic_projection"])
        return migrated

    previous = {
        "receipt": {
            "governing_input": "stable",
            "raw_session_identity": "frozen",
        }
    }
    current = {
        "receipt": {
            "governing_input": "stable",
            "raw_session_identity": "live",
            "semantic_projection": {"semantic_hash": "sha256:semantic"},
        }
    }
    admission = GyComparisonAdmission(
        owner_rule="test.verification_receipt.v2",
        source_content_hash=gy_recorded_content_hash(current["receipt"]),
        projector=_project_v2,
        legacy_migrator=_migrate_legacy,
    )
    plan = build_gy_comparison_projection_plan(current, admissions=(admission,))

    with pytest.raises(ValueError, match="semantic_projection_missing"):
        plan.project(previous)
    reconciled = plan.preserve_admitted_blocks(previous, current)

    assert reconciled["receipt"]["raw_session_identity"] == "frozen"
    assert reconciled["receipt"]["semantic_projection"] == {"semantic_hash": "sha256:semantic"}
    assert plan.project(reconciled) == plan.project(current)

    governing_drift = copy.deepcopy(previous)
    governing_drift["receipt"]["governing_input"] = "changed"
    with pytest.raises(
        GyOperationalReconciliationError,
        match="gy_operational_reconciliation_semantic_projection_mismatch",
    ):
        pdc_module.reconcile_gy_comparison_projection(
            governing_drift,
            current,
            comparison_plan=plan,
            recording_role="first_vertical",
            admission_arm="migrated",
        )

    reconstructed = build_gy_comparison_projection_plan_from_manifest(
        reconciled,
        manifest=plan.manifest,
        owner_rule_registry={
            "test.verification_receipt.v2": GyComparisonOwnerRule(
                projector=_project_v2,
                action="project",
                predicate_provenance="recomputed",
            )
        },
    )
    assert reconstructed.project(reconciled) == plan.project(current)
    with pytest.raises(ValueError, match="legacy_governing_input_mismatch"):
        plan.preserve_admitted_blocks(
            {"receipt": {**previous["receipt"], "governing_input": "changed"}},
            current,
        )


def test_reconcile_gy_comparison_projection_migrates_legacy_before_projection() -> None:
    """The comparison owner must align admitted legacy custody before projecting it."""

    migration_calls = 0

    def _project_v2(value: dict[str, object]) -> dict[str, object]:
        semantic = value.get("semantic_projection")
        if not isinstance(semantic, dict):
            raise ValueError("semantic_projection_missing")
        return {
            "governing_input": value["governing_input"],
            "semantic_projection": semantic,
        }

    def _migrate_legacy(
        previous: dict[str, object],
        current: dict[str, object],
    ) -> dict[str, object]:
        nonlocal migration_calls
        migration_calls += 1
        if migration_calls > 1:
            raise ValueError("legacy_migrator_called_twice")
        if previous.get("governing_input") != current.get("governing_input"):
            raise ValueError("legacy_governing_input_mismatch")
        return {
            **copy.deepcopy(previous),
            "semantic_projection": copy.deepcopy(current["semantic_projection"]),
        }

    previous = {
        "receipt": {
            "governing_input": "stable",
            "raw_session_identity": "frozen",
        }
    }
    current = {
        "receipt": {
            "governing_input": "stable",
            "raw_session_identity": "live",
            "semantic_projection": {"semantic_hash": "sha256:semantic"},
        }
    }
    plan = build_gy_comparison_projection_plan(
        current,
        admissions=(
            GyComparisonAdmission(
                owner_rule="test.verification_receipt.v2",
                source_content_hash=gy_recorded_content_hash(current["receipt"]),
                projector=_project_v2,
                legacy_migrator=_migrate_legacy,
            ),
        ),
    )

    reconciled = pdc_module.reconcile_gy_comparison_projection(
        previous,
        current,
        comparison_plan=plan,
        recording_role="first_vertical",
        admission_arm="migrated",
    )

    assert reconciled["receipt"]["raw_session_identity"] == "frozen"
    assert reconciled["receipt"]["semantic_projection"] == {"semantic_hash": "sha256:semantic"}
    assert plan.project(reconciled) == plan.project(current)
    assert migration_calls == 1

    governing_drift = copy.deepcopy(previous)
    governing_drift["receipt"]["governing_input"] = "changed"
    with pytest.raises(
        GyOperationalReconciliationError,
        match="gy_operational_reconciliation_semantic_projection_mismatch",
    ):
        pdc_module.reconcile_gy_comparison_projection(
            governing_drift,
            current,
            comparison_plan=plan,
            recording_role="first_vertical",
            admission_arm="migrated",
        )


def test_reconcile_gy_comparison_projection_diagnostic_keeps_frozen_identity() -> None:
    """A migrated comparison still labels the raw frozen operand truthfully."""

    def _project_v2(value: dict[str, object]) -> dict[str, object]:
        semantic = value.get("semantic_projection")
        if not isinstance(semantic, dict):
            raise ValueError("semantic_projection_missing")
        return {"semantic_projection": semantic}

    def _migrate_legacy(
        previous: dict[str, object],
        current: dict[str, object],
    ) -> dict[str, object]:
        return {
            **copy.deepcopy(previous),
            "semantic_projection": copy.deepcopy(current["semantic_projection"]),
        }

    previous = {
        "governing_outer": "frozen",
        "receipt": {"raw_session_identity": "frozen"},
    }
    current = {
        "governing_outer": "live",
        "receipt": {
            "raw_session_identity": "live",
            "semantic_projection": {"semantic_hash": "sha256:semantic"},
        },
    }
    plan = build_gy_comparison_projection_plan(
        current,
        admissions=(
            GyComparisonAdmission(
                owner_rule="test.verification_receipt.v2",
                source_content_hash=gy_recorded_content_hash(current["receipt"]),
                projector=_project_v2,
                legacy_migrator=_migrate_legacy,
            ),
        ),
    )

    with pytest.raises(GyOperationalReconciliationError) as exc_info:
        pdc_module.reconcile_gy_comparison_projection(
            previous,
            current,
            comparison_plan=plan,
            recording_role="first_vertical",
            admission_arm="migrated",
        )

    report = json.loads(str(exc_info.value).partition(":")[2])
    frozen_payload = json.dumps(
        {"type": type(previous).__name__, "value": previous},
        ensure_ascii=True,
        separators=(",", ":"),
        sort_keys=True,
        default=str,
    ).encode("utf-8")
    assert report["expected_frozen"]["content_identity"] == (
        "sha256:" + hashlib.sha256(frozen_payload).hexdigest()
    )


def test_gy_comparison_projection_excludes_admitted_non_authority_blocks_in_lists() -> None:
    payload = {
        "receipts": [
            {
                "authority_provenance": ["verification"],
                "status": "refused",
                "receipt_id": "run-specific",
            },
            {
                "authority_provenance": ["not_established"],
                "receipt_id": "governing",
            },
        ]
    }

    plan = build_gy_comparison_projection_plan(
        payload,
        admissions=(_verification_admission(payload["receipts"][0], action="exclude"),),
    )
    assert plan.project(payload) == {
        "receipts": [
            {
                "authority_provenance": ["not_established"],
                "receipt_id": "governing",
            }
        ]
    }
    assert strip_gy_volatile_fields(payload) == payload
    shifted = copy.deepcopy(payload)
    shifted["receipts"][1]["receipt_id"] = "governing-shifted"
    assert gy_comparison_content_hash(
        payload,
        comparison_plan=plan,
    ) != gy_comparison_content_hash(
        shifted,
        comparison_plan=plan,
    )
    semantic_shift = copy.deepcopy(payload)
    semantic_shift["receipts"][0]["status"] = "promoted"
    with pytest.raises(ValueError, match="admitted_block_semantic_mismatch"):
        plan.preserve_admitted_blocks(payload, semantic_shift)


def test_gy_comparison_admission_is_exact_and_does_not_cover_a_copied_block() -> None:
    block = {
        "authority_provenance": "verification",
        "deployment_identity": "deployment-a",
        "status": "refused",
    }
    payload = {"receipts": [copy.deepcopy(block), copy.deepcopy(block)]}
    plan = build_gy_comparison_projection_plan(
        payload,
        admissions=(_verification_admission(block),),
    )

    shifted = copy.deepcopy(payload)
    shifted["receipts"][1]["deployment_identity"] = "forged-copy"
    assert gy_comparison_content_hash(
        payload,
        comparison_plan=plan,
    ) != gy_comparison_content_hash(
        shifted,
        comparison_plan=plan,
    )


def test_gy_comparison_manifest_is_integrity_only_and_cannot_choose_a_new_path() -> None:
    block = {
        "authority_provenance": "verification",
        "deployment_identity": "deployment-a",
        "status": "refused",
    }
    payload = {"governing_input": {"node_ref": "node-a"}, "receipt": block}
    plan = build_gy_comparison_projection_plan(
        payload,
        admissions=(_verification_admission(block),),
    )
    reconstructed = build_gy_comparison_projection_plan_from_manifest(
        payload,
        manifest=plan.manifest,
        owner_rule_registry={"test.verification_receipt.v1": _VERIFICATION_OWNER_RULE},
    )
    assert reconstructed.project(payload) == plan.project(payload)

    forged_manifest = copy.deepcopy(plan.manifest)
    forged_manifest[0]["json_pointer"] = "/governing_input"
    with pytest.raises(ValueError, match="verification_declaration_invalid"):
        build_gy_comparison_projection_plan_from_manifest(
            payload,
            manifest=forged_manifest,
            owner_rule_registry={"test.verification_receipt.v1": _VERIFICATION_OWNER_RULE},
        )

    for field, forged_value in (
        ("action", "exclude"),
        ("predicate_provenance", "independently_reconciled"),
    ):
        forged_policy = copy.deepcopy(plan.manifest)
        forged_policy[0][field] = forged_value
        with pytest.raises(ValueError, match="manifest_owner_policy_mismatch"):
            build_gy_comparison_projection_plan_from_manifest(
                payload,
                manifest=forged_policy,
                owner_rule_registry={"test.verification_receipt.v1": _VERIFICATION_OWNER_RULE},
            )


def test_gy_artifact_projection_is_shared_by_writer_draft_and_verifier() -> None:
    draft = {"value": 3, "created_at": "2026-06-15T10:00:00Z"}
    artifact = {**draft, "content_hash": "sha256:self"}

    assert gy_artifact_self_identity_projection(draft) == {"value": 3}
    assert gy_artifact_self_identity_projection(artifact) == {"value": 3}

    with pytest.raises(ValueError, match="artifact_self_identity_ambiguous"):
        gy_artifact_self_identity_projection({**artifact, "record_hash": "sha256:other"})


def test_world_and_method_bindings_share_slot_grammar_without_imposing_abi_limits() -> None:
    from polisyos.core.contracts.method_input import RegistrySlotInputPortSource

    def bind(slot: str) -> pdc_module.PolicySlotBinding:
        return pdc_module.PolicySlotBinding(
            slot_id=slot,
            state_path="ledger.balance",
            entity_scope="firm",
            temporal_granularity="annual",
        )

    for invalid in ("Credit.rate", "credit rate", "1credit", "credit/amount"):
        with pytest.raises(ValidationError):
            bind(invalid)
        with pytest.raises(ValidationError):
            RegistrySlotInputPortSource(source_kind="registry_slot", slot_id=invalid)
    long_slot = "ledger." + "a" * 250
    assert bind(long_slot).slot_id == long_slot
    with pytest.raises(ValidationError):
        RegistrySlotInputPortSource(source_kind="registry_slot", slot_id=long_slot)
    with pytest.raises(ValueError, match="artifact_self_identity_missing"):
        gy_artifact_self_identity_projection(bind("ledger.balance"))


def test_gy_n11_projection_owner_retains_nulls_and_declares_exclusions() -> None:
    payload = {
        "required_nullable": None,
        "comparison_content_hash": None,
        "comparison_projection_schema_version": None,
        "comparison_rule_version": None,
        "artifact_content_hash": "sha256:self",
    }

    assert GY_N11_CONFIDENCE_CONTRACT_PROJECTION_OWNER.artifact_projection(payload) == {
        "required_nullable": None,
        "artifact_content_hash": "sha256:self",
    }
    assert GY_N11_CONFIDENCE_CONTRACT_PROJECTION_OWNER.identity_projection(payload) == {
        "required_nullable": None,
    }
    assert tuple(
        (rule.applies_to, rule.reason)
        for rule in GY_N11_CONFIDENCE_CONTRACT_PROJECTION_OWNER.exclusion_rules
    ) == (
        ("artifact_and_identity", "non_governing_verification_identity"),
        ("identity_only", "recursive_self_identity"),
    )


@pytest.mark.parametrize(
    ("applies_to", "reason", "code"),
    [
        (
            "invalid",
            "declared_reason",
            "gy_artifact_projection_rule_scope_invalid",
        ),
        (
            "identity_only",
            " ",
            "gy_artifact_projection_rule_reason_required",
        ),
    ],
)
def test_gy_artifact_projection_owner_rejects_malformed_declarations(
    applies_to: str,
    reason: str,
    code: str,
) -> None:
    with pytest.raises(ValueError, match=code):
        GyArtifactProjectionOwner(
            exclusion_rules=(
                GyArtifactProjectionRule(
                    top_level_fields=frozenset({"field"}),
                    applies_to=applies_to,  # type: ignore[arg-type]
                    reason=reason,
                ),
            )
        )


def test_reconcile_gy_operational_leaves_requires_equal_semantics_and_shape() -> None:
    previous = {
        "content_hash": "sha256:one",
        "value": {"score": 1, "generated_at": "old"},
        "elapsed_ms": 10,
    }
    current = {
        "content_hash": "sha256:one",
        "value": {"score": 1, "generated_at": "new"},
        "elapsed_ms": 20,
    }

    assert reconcile_gy_operational_leaves(previous, current) == previous

    with pytest.raises(ValueError, match="semantic_projection_mismatch"):
        reconcile_gy_operational_leaves(
            previous, {**current, "value": {"score": 2, "generated_at": "new"}}
        )
    with pytest.raises(ValueError, match="shape_mismatch"):
        reconcile_gy_operational_leaves(
            previous,
            {"content_hash": "sha256:one", "value": {"score": 1}, "elapsed_ms": 20},
        )
    with pytest.raises(ValueError, match="shape_mismatch"):
        reconcile_gy_operational_leaves(
            previous,
            {**current, "added_at": "new"},
        )


def test_overlay_gy_shared_operational_leaves_retains_live_semantics_and_shape() -> None:
    """Writer overlay preserves shared operations without minting frozen structure."""

    previous = {
        "content_hash": "sha256:frozen",
        "semantic": {
            "score": 1,
            "generated_at": "frozen-shared",
            "completed_at": "frozen-only",
        },
        "runtime_metrics": {"wall_time_seconds": 1.0},
        "frozen_only_branch": {"generated_at": "frozen-only-branch"},
        "rows": [
            {"name": "shared", "generated_at": "frozen-row"},
            {"name": "frozen-extra", "generated_at": "frozen-extra-row"},
        ],
    }
    current = {
        "content_hash": "sha256:live",
        "semantic": {
            "score": 2,
            "generated_at": "live-shared",
            "started_at": "live-only",
        },
        "runtime_metrics": {"wall_time_seconds": 9.0},
        "live_only_branch": {"generated_at": "live-only-branch"},
        "rows": [
            {"name": "shared", "generated_at": "live-row"},
            {"name": "frozen-extra", "generated_at": "live-second-row"},
            {"name": "live-extra", "generated_at": "live-extra-row"},
        ],
    }

    overlaid = pdc_module.overlay_gy_shared_operational_leaves(previous, current)

    assert overlaid == {
        "content_hash": "sha256:live",
        "semantic": {
            "score": 2,
            "generated_at": "frozen-shared",
            "started_at": "live-only",
        },
        "runtime_metrics": {"wall_time_seconds": 1.0},
        "live_only_branch": {"generated_at": "live-only-branch"},
        "rows": [
            {"name": "shared", "generated_at": "frozen-row"},
            {"name": "frozen-extra", "generated_at": "frozen-extra-row"},
            {"name": "live-extra", "generated_at": "live-extra-row"},
        ],
    }


def test_reconcile_gy_comparison_projection_preserves_admitted_raw_record() -> None:
    """A producer-bound projection may preserve raw evidence but not governing drift."""

    def _project_verified_block(value: dict[str, object]) -> dict[str, object]:
        if value.get("authority_provenance") != "verification":
            raise ValueError("verification_declaration_invalid")
        return {
            str(key): item
            for key, item in value.items()
            if key not in {"session_ref", "projection_hash"}
        }

    previous = {
        "recording": {
            "authority_provenance": "verification",
            "governing_result": "refused",
            "session_ref": "confidence-session:frozen",
            "projection_hash": "sha256:" + "1" * 64,
        },
        "generated_at": "2026-08-09T10:33:22Z",
        "governing_input": "stable",
    }
    current = copy.deepcopy(previous)
    current["recording"]["session_ref"] = "confidence-session:live"
    current["recording"]["projection_hash"] = "sha256:" + "2" * 64
    current["generated_at"] = "2026-08-12T10:33:22Z"
    admission = GyComparisonAdmission(
        owner_rule="test.recording.verification_projection.v1",
        source_content_hash=gy_recorded_content_hash(current["recording"]),
        projector=_project_verified_block,
    )
    plan = build_gy_comparison_projection_plan(current, admissions=(admission,))

    reconciled = pdc_module.reconcile_gy_comparison_projection(
        previous,
        current,
        comparison_plan=plan,
        recording_role="education",
        admission_arm="migrated",
    )

    assert reconciled == previous
    assert json.dumps(reconciled, sort_keys=True) == json.dumps(previous, sort_keys=True)

    changed = copy.deepcopy(current)
    changed["governing_input"] = "changed"
    with pytest.raises(
        GyOperationalReconciliationError,
        match="gy_operational_reconciliation_semantic_projection_mismatch",
    ):
        pdc_module.reconcile_gy_comparison_projection(
            previous,
            changed,
            comparison_plan=plan,
            recording_role="education",
            admission_arm="migrated",
        )


def test_reconcile_gy_operational_leaves_reports_recursive_drift_without_values() -> None:
    """A recursive mismatch names safe leaf identities and operand roles."""

    expected = {
        "compiled_run": {
            "recursive_run": {
                "generated_at": "frozen-operational-secret",
                "nodes": [
                    {
                        "cycle_run": {
                            "semantic_marker": "frozen-semantic-secret",
                        }
                    }
                ],
            }
        }
    }
    replayed = {
        "compiled_run": {
            "recursive_run": {
                "generated_at": "replayed-operational-secret",
                "nodes": [
                    {
                        "cycle_run": {
                            "semantic_marker": "replayed-semantic-secret",
                        }
                    }
                ],
            }
        }
    }

    with pytest.raises(ValueError) as exc_info:
        reconcile_gy_operational_leaves(
            expected,
            replayed,
            recording_role="education",
            admission_arm="migrated",
            require_exact_match=True,
        )

    assert isinstance(exc_info.value, GyOperationalReconciliationError)
    message = str(exc_info.value)
    error_code, separator, serialized = message.partition(":")
    assert separator == ":"
    assert error_code == "gy_operational_reconciliation_semantic_projection_mismatch"
    report = json.loads(serialized)
    assert report["admission_arm"] == "migrated"
    assert report["recording_role"] == "education"
    assert report["expected_frozen"]["operand_role"] == "expected_frozen"
    assert report["live_replayed"]["operand_role"] == "live_replayed"

    leaves = {leaf["path"]: leaf for leaf in report["changed_leaves"]}
    semantic = leaves["/compiled_run/recursive_run/nodes/0/cycle_run/semantic_marker"]
    operational = leaves["/compiled_run/recursive_run/generated_at"]
    assert semantic["operational"] is False
    assert operational["operational"] is True
    for leaf in (semantic, operational):
        expected_identity = leaf["expected_frozen"]["content_identity"]
        replayed_identity = leaf["live_replayed"]["content_identity"]
        assert re.fullmatch(r"sha256:[0-9a-f]{64}", expected_identity)
        assert re.fullmatch(r"sha256:[0-9a-f]{64}", replayed_identity)
        assert expected_identity != replayed_identity

    for secret in (
        "frozen-operational-secret",
        "replayed-operational-secret",
        "frozen-semantic-secret",
        "replayed-semantic-secret",
    ):
        assert secret not in message


def test_reconcile_gy_operational_leaves_descends_into_added_branch() -> None:
    """A missing nested branch reports its changed leaf, not only its container."""

    expected = {"compiled_run": {"nodes": []}}
    replayed = {
        "compiled_run": {
            "nodes": [
                {
                    "payload": {
                        "metric/score": "nested-secret",
                    }
                }
            ]
        }
    }

    with pytest.raises(ValueError) as exc_info:
        reconcile_gy_operational_leaves(
            expected,
            replayed,
            require_exact_match=True,
        )

    report = json.loads(str(exc_info.value).partition(":")[2])
    leaves = {leaf["path"]: leaf for leaf in report["changed_leaves"]}
    changed = leaves["/compiled_run/nodes/0/payload/metric~1score"]
    assert changed["expected_frozen"] == {
        "content_identity": "absent",
        "presence": "absent",
        "value_type": "absent",
    }
    assert re.fullmatch(
        r"sha256:[0-9a-f]{64}",
        changed["live_replayed"]["content_identity"],
    )
    assert "nested-secret" not in str(exc_info.value)


def test_non_verifier_writer_cannot_set_ring2_field() -> None:
    payload = {
        "ref": _artifact_ref().model_dump(mode="json"),
        "payload_ref": "cas://artifact-base",
        "payload_schema_ref": "policyos.gy.fixture.v1",
        "lifecycle_state": "shadow",
        "created_by": {"kind": "agent", "id": "agent-b"},
        "producer_operation": {
            "invocation_id": "invoke-bind",
            "operation_id": "bind.worldbank",
            "operation_version": "v1",
        },
        "input_artifacts": [],
        "producer_roots": [],
        "authority_boundary": _boundary().model_dump(mode="json"),
        "obligations": [],
        "verification": {
            "latest_applicability_result": None,
            "latest_promotion_result": "promotion-pass",
        },
    }

    with pytest.raises(ValidationError, match="verifier-only"):
        ArtifactEnvelope.model_validate(payload, context={"writer_role": "agent"})

    envelope = ArtifactEnvelope.model_validate(payload, context={"writer_role": "verifier"})
    assert envelope.authority_boundary is not None


def test_ring2_consumption_boundary_rejects_constructed_bypass_fields() -> None:
    ref = _artifact_ref()
    boundary = _boundary()
    envelope = CertifiedOperationEnvelope(
        envelope_id="envelope-slice0-estimate",
        domains=["ukrainian_msme_credit"],
        posture_scopes=["governed"],
        epistemic_regime_scopes=[],
        actor_scopes=["workspace_loop"],
        method_scopes=["measurement_root_summary"],
        certified_for=["slice0_estimate_port_authority"],
        not_certified_for=["design_candidate", "grounded_admissible"],
        rule_version_ref="policyos.gy.authority.v1",
    )
    constructed_verification = ArtifactEnvelopeVerification.model_construct(
        latest_promotion_result="promotion-pass"
    )

    constructed_envelope = ArtifactEnvelope.model_construct(
        ref=ref,
        payload_ref="cas://artifact-base",
        payload_schema_ref="policyos.gy.fixture.v1",
        lifecycle_state="shadow",
        created_by={"kind": "agent", "id": "agent-b"},
        producer_operation={"operation_id": "slice0.estimate.measurement_summary"},
        authority_boundary=boundary,
        certified_operation_envelope=envelope,
        verification=constructed_verification,
    )
    constructed_port = PortSpec.model_construct(
        port_id="port-estimate",
        direction="produces",
        port_type="Estimate",
        claim_shape={},
        multiplicity={"min": 0, "max": 1},
        provided_authority=boundary,
    )
    constructed_event = SearchLedgerEvent.model_construct(
        event_id="event-authority-delta",
        workspace_id="ws-slice0",
        cycle_index=0,
        event_type="operation_finished",
        actor={"kind": "system"},
        input_artifacts=[],
        output_artifacts=[],
        authority_delta=boundary.model_dump(mode="json"),
        created_obligations=[],
        timestamp="2026-06-15T00:00:00Z",
    )

    for constructed in (
        constructed_envelope,
        constructed_verification,
        constructed_port,
        constructed_event,
    ):
        with pytest.raises(ValueError, match="Ring-2"):
            assert_ring2_verifier_provenance(
                constructed,
                context={"writer_role": "agent"},
            )

    assert_ring2_verifier_provenance(
        constructed_envelope,
        context={"writer_role": "system_verifier"},
    )


def test_ring1_contracts_are_constructible_without_ring2_authority() -> None:
    port = PortSpec(
        port_id="port-dataset",
        direction="consumes",
        port_type="Dataset",
        claim_shape={
            "kind": "descriptive",
            "subject_type": "firm",
            "predicate_type": "credit",
        },
        multiplicity={"min": 1, "max": 1},
        constraints={"jurisdiction": "UA"},
    )
    op = OperationContract(
        operation_id="slice0.bind.catalog",
        operation_version="v1",
        operation_class=OperationClass.BIND,
        consumes=[port],
        produces=[port.model_copy(update={"direction": "produces"})],
        formal_preconditions=[],
        allowed_internal_execution=["tool_call"],
        implementation_refs=[
            {
                "kind": "python_function",
                "ref": "polisyos.runtime.quality.workspace.loop",
            }
        ],
        cost_model={"compute": {"max_operation_invocations": 1}},
        authority_transform={
            "kind": "preserves",
            "rule_ref": "policyos.gy.authority.v1",
        },
        failure_modes=[],
        repair_options=[],
    )
    invocation = OperationInvocationRecord(
        invocation_id="invoke-bind",
        operation_id=op.operation_id,
        operation_version=op.operation_version,
        workspace_id="ws-slice0",
        cycle_index=0,
        selected_by={"kind": "refinement_policy", "id": "seed-trajectory"},
        input_artifacts=[],
        parameters={"schema_ref": "policyos.gy.params.v1", "value_ref": "cas://params"},
        internal_trace={"trace_kind": "deterministic", "trace_ref": "trace://bind"},
        output_artifacts=[_artifact_ref()],
        applicability_result="applicability-bind",
        budget_delta={"compute": {"operation_invocations": 1}},
        status="completed",
    )
    applicability = ApplicabilityResult(
        result_id="applicability-bind",
        invocation_id=invocation.invocation_id,
        status="applicable",
        checked_preconditions=[],
        failed_preconditions=[],
        type_errors=[],
        repair_options=[],
    )
    workspace = WorkspaceContract(
        workspace_id="ws-slice0",
        intent_ref=_artifact_ref("intent-ref"),
        scope={
            "domain": "msme_credit",
            "jurisdiction": "UA",
            "scale": "national",
            "time_horizon": "2020-2024",
            "posture": "advisory",
        },
        artifact_graph_ref="cas://graph",
        constraint_store_ref="cas://constraints",
        agenda_ref="cas://agenda",
        frontier_ref="cas://frontier",
        allowed_operations=[op.operation_id],
        budget=BudgetVector.slice0(),
    )
    event = SearchLedgerEvent(
        event_id="event-operation-finished",
        workspace_id=workspace.workspace_id,
        cycle_index=0,
        event_type="operation_finished",
        actor={"kind": "system", "id": "workspace-loop"},
        input_artifacts=[],
        output_artifacts=[_artifact_ref()],
        operation_invocation_ref=invocation.invocation_id,
        created_obligations=[],
        timestamp="2026-06-15T00:00:00Z",
    )

    assert op.operation_class is OperationClass.BIND
    assert applicability.status == "applicable"
    assert workspace.budget.compute["max_operation_invocations"] == 3
    assert event.output_artifacts[0].artifact_type == "BaseDataset"


def test_slice0_budget_vector_uses_only_minimal_cut_line_subset() -> None:
    budget = BudgetVector.slice0()
    dumped = budget.model_dump(mode="json")
    non_empty_axes = {axis for axis, value in dumped.items() if value}

    assert non_empty_axes == {"compute", "search_quality"}
    assert set(budget.compute) == {
        "max_operation_invocations",
        "max_wall_seconds",
        "hard",
    }
    assert set(budget.search_quality) == {
        "min_recall_at_known_seeds",
        "required_source_classes",
    }


def test_search_terminal_and_voi_audit_are_typed_contracts() -> None:
    terminal = SearchTerminalState(
        kind=SearchTerminalKind.ACQUISITION_REQUIRED,
        reason="Costed acquisition is required.",
        blocking_obligations=[],
        costed_plan={"missing_distribution": "local_tourism_site_traffic"},
    )
    audit = VOISelectionAudit(
        audit_id="voi-slice0",
        workspace_id="ws-slice0",
        selected_terminal=SearchTerminalKind.ACQUISITION_REQUIRED,
        candidates=[
            {
                "operation_proposal_ref": "slice0.acquire.costed_plan",
                "estimated_voi": 0.82,
                "estimated_cost": {"money": 2500, "expert_hours": 0},
                "voi_per_cost": 0.000328,
                "hard_budgets_allow": False,
            }
        ],
        selected_action_ref="slice0.acquire.costed_plan",
        continuation_allowed=False,
        decision_rule_ref="policyos.gy.anytime_exit.v1",
    )

    assert terminal["kind"] == "acquisition_required"
    assert audit.selected_terminal == SearchTerminalKind.ACQUISITION_REQUIRED
    assert audit.continuation_allowed is False

    with pytest.raises(ValidationError):
        SearchTerminalState(kind="not_a_terminal", reason="bad", blocking_obligations=[])


def test_authority_boundary_meet_uses_two_independent_axes() -> None:
    measurement_descriptive = _boundary(
        evidence_kind="measurement",
        decision_grade="descriptive_only",
        authoritative_for=["claim:descriptive"],
        may_not_use_for=["claim:causal"],
    )
    bounds_advisory = _boundary(
        evidence_kind="bounds",
        decision_grade="advisory_admissible",
        authoritative_for=["claim:descriptive", "claim:causal"],
        may_not_use_for=["claim:production"],
    )

    met = measurement_descriptive.meet(bounds_advisory, boundary_id="boundary-meet")

    assert met.authoritative_for == ["claim:descriptive"]
    assert met.may_not_use_for == ["claim:causal", "claim:production"]
    assert met.evidence_kind == "bounds"
    assert met.decision_grade == "descriptive_only"


def test_authority_boundary_enforces_calibrated_simulation_advisory_cap() -> None:
    with pytest.raises(ValidationError, match="uncalibrated simulation"):
        _boundary(
            evidence_kind="simulation",
            decision_grade="advisory_admissible",
            evidence_basis=EvidenceBasis(
                producer_roots=[_artifact_ref()],
                method_refs=["simulation.structural"],
                calibration_refs=[],
                counterexamples_closed=[],
            ),
        )

    calibrated = _boundary(
        evidence_kind="simulation",
        decision_grade="advisory_admissible",
        evidence_basis=EvidenceBasis(
            producer_roots=[_artifact_ref()],
            method_refs=["simulation.structural"],
            calibration_refs=[_artifact_ref("calibration-ref")],
            counterexamples_closed=[],
        ),
    )

    assert calibrated.evidence_kind == "simulation"
    assert calibrated.decision_grade == "advisory_admissible"


def test_ungrounded_emergent_simulation_caps_composed_program_authority() -> None:
    measurement_decision = _boundary(
        evidence_kind="measurement",
        decision_grade="decision_admissible",
        authoritative_for=["program:chapter-a"],
        may_not_use_for=["program:ungrounded-emergent"],
        evidence_basis=EvidenceBasis(
            producer_roots=[_artifact_ref()],
            method_refs=["measurement.design"],
            calibration_refs=[_artifact_ref("calibration-ref")],
            counterexamples_closed=[_artifact_ref("counterexample-closed")],
        ),
    )
    emergent_cap = _boundary(
        evidence_kind="simulation",
        decision_grade="advisory_admissible",
        authoritative_for=["program:chapter-a", "program:emergent"],
        may_not_use_for=["program:production"],
        evidence_basis=EvidenceBasis(
            producer_roots=[_artifact_ref("simulation-root")],
            method_refs=["system-dynamics.emergent-cap"],
            calibration_refs=[_artifact_ref("calibration-ref-2")],
            counterexamples_closed=[],
        ),
    )

    met = measurement_decision.meet(emergent_cap, boundary_id="boundary-emergent-cap")

    assert met.authoritative_for == ["program:chapter-a"]
    assert met.may_not_use_for == ["program:production", "program:ungrounded-emergent"]
    assert met.evidence_kind == "simulation"
    assert met.decision_grade == "advisory_admissible"


def test_authority_derivation_trace_downgrades_optimistic_transform() -> None:
    boundary = _boundary(evidence_kind="elicitation", decision_grade="unsupported")
    trace = AuthorityDerivationTrace(
        operation_invocation_id="invoke-estimate",
        output_artifact_ref=_artifact_ref("estimate-ref"),
        declared_authority_transform={
            "kind": "calibrates",
            "requested_evidence_kind": "measurement",
            "requested_decision_grade": "decision_admissible",
            "rule_ref": "policyos.gy.authority.v1",
        },
        computed_evidence_kind="elicitation",
        computed_decision_grade="unsupported",
        producer_root_classes=["llm_candidate"],
        method_classification="llm_or_expert_only",
        applicability_result_ref="applicability-estimate",
        calibration_refs=[],
        counterexamples_closed=[],
        certified_envelope_ref=None,
        unresolved_blockers=["producer_root_missing"],
        resulting_authority_boundary_ref=boundary.boundary_id,
        transform_mismatch_disposition="downgraded",
    )

    assert trace.computed_decision_grade == "unsupported"

    with pytest.raises(ValidationError, match="self-promote"):
        AuthorityDerivationTrace(
            **{
                **trace.model_dump(mode="json"),
                "computed_decision_grade": "decision_admissible",
                "transform_mismatch_disposition": "upgraded",
            }
        )


def test_authority_derivation_trace_rejects_matched_self_promotion() -> None:
    with pytest.raises(ValidationError, match="authority_transform hints cannot self-promote"):
        AuthorityDerivationTrace(
            operation_invocation_id="invoke-estimate",
            output_artifact_ref=_artifact_ref("estimate-ref"),
            declared_authority_transform={
                "kind": "calibrates",
                "requested_evidence_kind": "measurement",
                "requested_decision_grade": "decision_admissible",
                "rule_ref": "policyos.gy.authority.v1",
            },
            computed_evidence_kind="measurement",
            computed_decision_grade="descriptive_only",
            producer_root_classes=["measurement"],
            method_classification="measurement_root_summary",
            applicability_result_ref="applicability-estimate",
            calibration_refs=[],
            counterexamples_closed=[],
            certified_envelope_ref=None,
            unresolved_blockers=[],
            resulting_authority_boundary_ref="boundary-test",
            transform_mismatch_disposition="matched",
        )


@pytest.mark.parametrize(
    ("certificate_role", "claim_polarity"),
    [
        ("promotion", "false_accept"),
        ("refusal", "confident_wrong_refusal"),
        ("acquisition", "confident_wrong_refusal"),
        ("admission", "confident_wrong_admission"),
        ("promotion_conformance", "conformance_only"),
    ],
)
def test_promotion_risk_spend_record_binds_role_polarity_and_ledger_check(
    certificate_role: str,
    claim_polarity: str,
) -> None:
    payload = {
        "obligation_class": PromotionObligationClass.CALIBRATION,
        "certificate_ref": "certificate://n9/calibration",
        "instrument": "owner_verified_confidence_sequence",
        "certificate_role": certificate_role,
        "claim_polarity": claim_polarity,
        "declared_delta_spend": 0.001,
        "deterministic_proof": False,
        "n11_confidence_ledger_ref": "confidence-check:sha256:" + "1" * 64,
    }

    record = PromotionRiskSpendRecord.model_validate(payload)

    assert record.certificate_role == certificate_role
    assert record.claim_polarity == claim_polarity

    missing_ref = dict(payload)
    missing_ref.pop("n11_confidence_ledger_ref")
    with pytest.raises(ValidationError, match="n11_confidence_ledger_ref"):
        PromotionRiskSpendRecord.model_validate(missing_ref)

    with pytest.raises(ValidationError, match="n11_confidence_ledger_ref"):
        PromotionRiskSpendRecord.model_validate(
            {**payload, "n11_confidence_ledger_ref": "caller://unbound"}
        )


def test_promotion_risk_spend_record_rejects_role_polarity_mismatch() -> None:
    with pytest.raises(ValidationError, match="certificate_role_claim_polarity_mismatch"):
        PromotionRiskSpendRecord(
            obligation_class=PromotionObligationClass.CALIBRATION,
            certificate_ref="certificate://n9/calibration",
            instrument="owner_verified_confidence_sequence",
            certificate_role="promotion",
            claim_polarity="confident_wrong_admission",
            declared_delta_spend=0.001,
            deterministic_proof=False,
            n11_confidence_ledger_ref="confidence-check:sha256:" + "2" * 64,
        )


def test_promotion_risk_summary_requires_exact_conditionality_caveat() -> None:
    payload = {
        "total_declared_delta": 0.0,
        "budget_delta": 0.01,
        "within_budget": True,
        "spend_records": [],
        "caveat": PROMOTION_RISK_CONDITIONALITY_CAVEAT,
    }

    summary = PromotionRiskSpendSummary.model_validate(payload)

    assert summary.caveat == PROMOTION_RISK_CONDITIONALITY_CAVEAT
    missing = dict(payload)
    missing.pop("caveat")
    with pytest.raises(ValidationError, match="caveat"):
        PromotionRiskSpendSummary.model_validate(missing)
    with pytest.raises(ValidationError, match="promotion_risk_conditionality_caveat_mismatch"):
        PromotionRiskSpendSummary.model_validate({**payload, "caveat": "unconditional"})


def _promotion_trace_payload() -> dict[str, object]:
    return {
        "operation_invocation_id": "n9-promotion-trace",
        "output_artifact_ref": _artifact_ref("n9-promotion-output"),
        "declared_authority_transform": {
            "requested_evidence_kind": "transport",
            "requested_decision_grade": "advisory_admissible",
        },
        "computed_evidence_kind": "transport",
        "computed_decision_grade": "advisory_admissible",
        "producer_root_classes": ["deterministic_producer"],
        "method_classification": "canonical_n9_promotion_sequence",
        "applicability_result_ref": "n9://applicability/current",
        "resulting_authority_boundary_ref": "n9://boundary/current",
        "transform_mismatch_disposition": "matched",
        "promotion_sequence_ref": (
            "polisyos.runtime.quality.promotion_sequence.run_canonical_promotion_sequence"
        ),
        "gate_outcome_hash": "sha256:" + "3" * 64,
        "confidence_ledger_scope_ref": "confidence-scope://n9/design-problem",
        "confidence_ledger_head_id": "confidence-event:sha256:" + "4" * 64,
        "confidence_ledger_receipt_id": "confidence-ledger:sha256:" + "5" * 64,
        "confidence_ledger_projection_hash": "sha256:" + "6" * 64,
        "risk_spend_total": 0.001,
        "risk_budget_delta": 0.01,
    }


def test_promotion_trace_requires_current_ledger_binding() -> None:
    trace = AuthorityDerivationTrace.model_validate(_promotion_trace_payload())

    assert trace.confidence_ledger_scope_ref == "confidence-scope://n9/design-problem"
    assert trace.confidence_ledger_head_id == "confidence-event:sha256:" + "4" * 64


@pytest.mark.parametrize(
    "missing_field",
    [
        "confidence_ledger_scope_ref",
        "confidence_ledger_head_id",
        "confidence_ledger_receipt_id",
        "confidence_ledger_projection_hash",
        "risk_spend_total",
        "risk_budget_delta",
    ],
)
def test_promotion_trace_rejects_deleted_ledger_binding_field(
    missing_field: str,
) -> None:
    payload = _promotion_trace_payload()
    payload.pop(missing_field)

    with pytest.raises(
        ValidationError,
        match="promotion_trace_confidence_ledger_binding_missing",
    ):
        AuthorityDerivationTrace.model_validate(payload)


def test_promotion_trace_rejects_spend_above_bound_budget() -> None:
    payload = _promotion_trace_payload()
    payload["risk_spend_total"] = 0.02

    with pytest.raises(ValidationError, match="promotion_trace_risk_spend_exceeds_budget"):
        AuthorityDerivationTrace.model_validate(payload)


def test_gy_artifact_ref_carries_selected_manifest_profile_without_changing_legacy_shape() -> None:
    ref = _artifact_ref()
    assert "manifest_profile_sha256" not in ref.model_dump(mode="json")
    profile = "sha256:" + "e" * 64
    selected = ref.model_copy(update={"manifest_profile_sha256": profile})
    assert selected.model_dump(mode="json")["manifest_profile_sha256"] == profile
    from pydantic import ValidationError

    with pytest.raises(ValidationError):
        ArtifactRef.model_validate(
            {
                **ref.model_dump(mode="json"),
                "manifest_profile_sha256": "present-but-invalid",
            }
        )


def test_artifact_envelope_preserves_optional_selected_payload_profile() -> None:
    profile = "sha256:" + "f" * 64
    envelope = ArtifactEnvelope(
        ref=_artifact_ref(),
        payload_ref="sha256:" + "a" * 64,
        payload_schema_ref="policyos.gy.fixture.v1",
        lifecycle_state="shadow",
        created_by={"kind": "producer"},
        producer_operation={"operation_id": "fixture"},
    )
    assert "payload_manifest_profile_sha256" not in envelope.model_dump(mode="json")
    selected = ArtifactEnvelope.model_validate(
        {**envelope.model_dump(mode="json"), "payload_manifest_profile_sha256": profile}
    )
    assert selected.model_dump(mode="json")["payload_manifest_profile_sha256"] == profile
    with pytest.raises(ValidationError):
        ArtifactEnvelope.model_validate(
            {
                **envelope.model_dump(mode="json"),
                "payload_manifest_profile_sha256": "sha256:bad",
            }
        )


def test_gy_hash_exclusion_preserves_lowered_string_subclass_protocol() -> None:
    """A public string subtype may distinguish scalar and tuple suffix checks."""
    calls: list[object] = []

    class Lowered(str):
        def endswith(self, suffix, *args):
            calls.append(suffix)
            if type(suffix) is not str:
                raise TypeError("this string subtype accepts only one scalar suffix")
            return super().endswith(suffix, *args)

    class Key(str):
        def lower(self):
            return Lowered(super().lower())

    for text in ("PAYLOAD_MS", "PAYLOAD_MSX", "ΔΕΙΓΜΑ_LATENCY", "elapsed", "ẞ_duration"):
        key = Key(text)
        expected = _reference_gy_content_hash_excluded_field(key)
        reference_calls = tuple(calls)
        calls.clear()
        assert is_gy_content_hash_excluded_field(key) is expected
        assert tuple(calls) == reference_calls
        assert all(type(suffix) is str for suffix in calls)
        calls.clear()


def test_gy_hash_scalar_fallback_and_signed_zero_keep_exact_legacy_bytes() -> None:
    from decimal import Decimal

    payloads = (
        {"value": 0.0, "nested": [{"unit": "ratio", "created_at": "excluded"}]},
        {"value": -0.0, "nested": [{"unit": "ratio", "created_at": "excluded"}]},
        {"value": Decimal("1.00"), "negative_zero": Decimal("-0.00")},
        {"value": (Decimal("1.00"), -0.0, b"\xff"), "δ_ms": "excluded"},
        {True: "bool-key", "True": "last stringified key wins", None: {"ITEM_MS": 3}},
    )
    for payload in payloads:
        assert gy_content_hash(payload) == _reference_gy_content_hash(payload)
    assert gy_content_hash(payloads[0]) != gy_content_hash(payloads[1])


def test_gy_hash_cycles_keep_included_failure_and_excluded_branch_behavior() -> None:
    cycle: dict[str, object] = {}
    cycle["self"] = cycle
    for operation in (gy_content_hash, _reference_gy_content_hash):
        with pytest.raises(RecursionError):
            operation(cycle)
    for payload in (
        {"value": 1, "timestamp": cycle},
        {"value": 1, "nested": {"FINISHED_AT": cycle}},
        {"value": 1, "rows": [{"payload_latency": cycle, "semantic": "retained"}]},
    ):
        assert gy_content_hash(payload) == _reference_gy_content_hash(payload)


def test_gy_hash_recomputes_mutable_values_and_rebound_exclusion_rules(monkeypatch) -> None:
    payload = {"row_ms": 1, "row_tail": 2, "semantic": {"value": -0.0}}
    before = gy_content_hash(payload)
    payload["row_ms"] = 99
    assert gy_content_hash(payload) == before
    payload["semantic"]["value"] = 1.0
    assert gy_content_hash(payload) != before
    assert gy_content_hash(payload) == _reference_gy_content_hash(payload)
    for rules in (("semantic", "*_tail"), ("*",), (), ("row_ms",)):
        with monkeypatch.context() as scope:
            scope.setattr(gy_waist_module, "GY_CONTENT_HASH_EXCLUDED_FIELDS", rules)
            scope.setattr(pdc_module, "GY_CONTENT_HASH_EXCLUDED_FIELDS", rules)
            assert gy_content_hash(payload) == _reference_gy_content_hash(payload)
            for key in ("row_ms", "ROW_MS", "row_tail", "semantic", "ΔΕΙΓΜΑ_MS"):
                assert is_gy_content_hash_excluded_field(key) is (
                    _reference_gy_content_hash_excluded_field(key)
                )
