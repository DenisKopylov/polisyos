from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import cast

import numpy as np
import pytest

from polisyos.core.artifacts import (
    ArtifactRef,
    CanonInfo,
    FileSystemCAS,
    ProducerInfo,
    PutOptions,
    SchemaInfo,
)
from polisyos.core.canon import CanonSpec, to_canonical_bytes
from polisyos.core.contracts import VariableRepresentationRef
from polisyos.runtime.quality import multi_region_program as multi_region_owner
from polisyos.runtime.quality.multi_region_program import (
    _RESULT_CANON,
    _RESULT_PRODUCER,
    _RESULT_SCHEMA,
    MultiRegionLocalCalculation,
    MultiRegionLocalReading,
    MultiRegionProgramDeclaration,
    _compose_program_status,
    _newly_completed_member_keys,
    _resource_interval_result,
    _validate_result_manifest,
    execute_multi_region_program,
    persist_multi_region_program,
    read_multi_region_program,
)
from polisyos.runtime.quality.policy_package import PolicyPackageTrust


def test_member_completion_reconciles_positional_permutation_by_stable_id() -> None:
    newly_completed = _newly_completed_member_keys(
        baseline_keys=("int:101", "int:203", "int:307"),
        full_keys=("int:307", "int:101", "int:203"),
        baseline_values=np.asarray([0.0, 2.0, 0.0]),
        full_values=np.asarray([2.0, 0.0, 2.0]),
        threshold=1.0,
    )

    assert newly_completed == ("int:307",)


@pytest.mark.parametrize(
    ("baseline_keys", "full_keys", "error_code"),
    [
        (
            ("int:1", "int:1"),
            ("int:1", "int:2"),
            "multi_region_member_identity_not_unique",
        ),
        (
            ("int:1", "int:2"),
            ("int:1", "int:3"),
            "multi_region_member_roster_changed_between_baseline_and_full",
        ),
    ],
)
def test_member_completion_rejects_duplicate_or_changed_membership(
    baseline_keys: tuple[str, ...], full_keys: tuple[str, ...], error_code: str
) -> None:
    with pytest.raises(ValueError, match=error_code):
        _newly_completed_member_keys(
            baseline_keys=baseline_keys,
            full_keys=full_keys,
            baseline_values=np.asarray([0.0, 0.0]),
            full_values=np.asarray([1.0, 1.0]),
            threshold=1.0,
        )


def test_result_numeric_canon_rejects_nonfinite_values() -> None:
    for value in (float("nan"), float("inf"), float("-inf")):
        with pytest.raises(ValueError):
            to_canonical_bytes({"threshold": value}, _RESULT_CANON)


def test_result_reader_rejects_a_changed_canonical_profile() -> None:
    selected_manifest = SimpleNamespace(
        producer=_RESULT_PRODUCER,
        artifact_schema=_RESULT_SCHEMA,
        canon=CanonInfo.from_spec(_RESULT_CANON),
        inputs=[],
    )
    _validate_result_manifest(selected_manifest, [])

    changed_manifest = SimpleNamespace(
        producer=_RESULT_PRODUCER,
        artifact_schema=_RESULT_SCHEMA,
        canon=CanonInfo.from_spec(CanonSpec(forbid_floats=False, exclude_none=False)),
        inputs=[],
    )

    with pytest.raises(ValueError, match="multi_region_result_owner_or_inputs_mismatch"):
        _validate_result_manifest(changed_manifest, [])


def test_result_reader_rejects_mismatched_producer_schema_and_inputs() -> None:
    expected_inputs = ["program-input"]
    manifest = SimpleNamespace(
        producer=_RESULT_PRODUCER,
        artifact_schema=_RESULT_SCHEMA,
        canon=CanonInfo.from_spec(_RESULT_CANON),
        inputs=expected_inputs,
    )
    _validate_result_manifest(manifest, expected_inputs)

    changed_manifests = (
        SimpleNamespace(
            producer=ProducerInfo(component="another.producer", version="1.0"),
            artifact_schema=_RESULT_SCHEMA,
            canon=CanonInfo.from_spec(_RESULT_CANON),
            inputs=expected_inputs,
        ),
        SimpleNamespace(
            producer=_RESULT_PRODUCER,
            artifact_schema=SchemaInfo(name=_RESULT_SCHEMA.name, version="2.0"),
            canon=CanonInfo.from_spec(_RESULT_CANON),
            inputs=expected_inputs,
        ),
        SimpleNamespace(
            producer=_RESULT_PRODUCER,
            artifact_schema=_RESULT_SCHEMA,
            canon=CanonInfo.from_spec(_RESULT_CANON),
            inputs=["another-input"],
        ),
    )
    for changed_manifest in changed_manifests:
        with pytest.raises(ValueError, match="multi_region_result_owner_or_inputs_mismatch"):
            _validate_result_manifest(changed_manifest, expected_inputs)


@pytest.mark.parametrize(
    ("service_limit", "expected_state", "expected_reason", "expected_status"),
    [
        (109, "exceeded", "whole_program_shared_operator_pool_exceeded", "blocked"),
        (
            110,
            "unavailable",
            "whole_program_shared_operator_pool_interval_crosses_limit",
            "contested",
        ),
        (
            115,
            "unavailable",
            "whole_program_shared_operator_pool_interval_crosses_limit",
            "contested",
        ),
        (120, "within_limit", None, "contested"),
    ],
)
def test_repeated_service_interval_requires_both_bounds_and_preserves_overlap_status(
    service_limit: int,
    expected_state: str,
    expected_reason: str | None,
    expected_status: str,
) -> None:
    resource_state, reason = _resource_interval_result(110, 120, service_limit)
    status = _compose_program_status(
        resource_state,
        ("locally_consistent",) * 3,
        ("limited",) * 3,
        has_cross_region_overlap=True,
    )

    assert (resource_state, reason, status) == (expected_state, expected_reason, expected_status)


def test_uncertain_shared_resource_without_a_stronger_gate_is_limited() -> None:
    resource_state, reason = _resource_interval_result(None, 120, 115)

    status = _compose_program_status(
        resource_state,
        ("locally_consistent",) * 3,
        ("admissible",) * 3,
        has_cross_region_overlap=False,
    )

    assert (resource_state, reason, status) == (
        "unavailable",
        "whole_program_shared_operator_pool_unverified",
        "limited",
    )


def test_shared_resource_interval_refuses_missing_or_inverted_bounds() -> None:
    assert _resource_interval_result(None, 120, 115) == (
        "unavailable",
        "whole_program_shared_operator_pool_unverified",
    )
    with pytest.raises(ValueError, match="multi_region_resource_bounds_inverted"):
        _resource_interval_result(121, 120, 115)


@pytest.mark.parametrize(
    ("lower_bound", "upper_bound", "service_limit", "expected"),
    [
        (116, None, 115, ("exceeded", "whole_program_shared_operator_pool_exceeded")),
        (None, 115, 115, ("within_limit", None)),
        (115, None, 115, ("unavailable", "whole_program_shared_operator_pool_unverified")),
        (114, None, 115, ("unavailable", "whole_program_shared_operator_pool_unverified")),
        (None, 116, 115, ("unavailable", "whole_program_shared_operator_pool_unverified")),
    ],
)
def test_one_sided_resource_bound_proves_only_decisive_outcomes(
    lower_bound: int | None,
    upper_bound: int | None,
    service_limit: int,
    expected: tuple[str, str | None],
) -> None:
    assert _resource_interval_result(lower_bound, upper_bound, service_limit) == expected


@pytest.mark.parametrize(
    ("unavailable_regions", "known_lower_exceeds", "expected_state", "expected_status"),
    [
        (("east",), True, "exceeded", "blocked"),
        (("south", "east"), False, "unavailable", "limited"),
    ],
)
def test_partial_regional_samples_preserve_unknown_counts_through_result_readback(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    unavailable_regions: tuple[str, ...],
    known_lower_exceeds: bool,
    expected_state: str,
    expected_status: str,
) -> None:
    """Persist and replay only the conclusions supported by available regional samples."""
    store = FileSystemCAS(tmp_path / "cas")

    def persist_ref(label: str, kind: str) -> ArtifactRef:
        return store.put_json(
            {"label": label},
            PutOptions(
                kind=kind,
                media_type="application/json",
                schema=SchemaInfo(name="test.MultiRegionInput", version="1.0"),
                producer=ProducerInfo(
                    component="tests.multi_region_program_partial", version="1.0"
                ),
            ),
            return_selected_profile=True,
        )

    package_refs = {
        region: persist_ref(f"package:{region}", "runtime.quality.policy_package")
        for region in ("north", "south", "east")
    }
    capacity_ref = persist_ref("capacity", "runtime.quality.policy_delivery_capacity")
    policy_ref = persist_ref("policy", "runtime.quality.policy")
    representation_ref = VariableRepresentationRef.model_validate(
        persist_ref("metric", "catalog.variable_representation").model_dump(mode="python")
    )
    declaration = MultiRegionProgramDeclaration(
        world_program_id=f"partial-samples-{'-'.join(unavailable_regions)}",
        member_identity_namespace="controlled-district-resident-roster-v1",
        shared_resource_concept="completed counter service slots",
        shared_operator_pool_id="district-wide-staff-pool",
        local_calculations=tuple(
            MultiRegionLocalCalculation(
                region_id=region,
                package_ref=package_refs[region],
                member_identity_state_path="agents.agent_id",
            )
            for region in ("north", "south", "east")
        ),
    )
    program_ref = persist_multi_region_program(store, declaration)
    members_by_region: dict[str, tuple[str, ...] | None] = {
        "north": tuple(f"int:{index}" for index in range(40)),
        "south": (
            tuple(f"int:{index}" for index in range(30, 70))
            if "south" not in unavailable_regions
            else None
        ),
        "east": (
            tuple(f"int:{index}" for index in range(70, 110))
            if "east" not in unavailable_regions
            else None
        ),
    }
    # With the east region absent, the known north/south union is 70 against
    # limit 69. With only north known, the 40-member lower bound cannot settle it.
    assert all(members_by_region[region] is None for region in unavailable_regions)

    def read_local(
        _store: FileSystemCAS,
        local: MultiRegionLocalCalculation,
        _trust: object,
        _declaration: MultiRegionProgramDeclaration,
    ) -> tuple[
        MultiRegionLocalReading,
        tuple[str, ...] | None,
        tuple[str, ...] | None,
        str,
        int,
    ]:
        members = members_by_region[local.region_id]
        unavailable = members is None
        reading = MultiRegionLocalReading(
            region_id=local.region_id,
            package_ref=local.package_ref,
            capacity_ref=capacity_ref,
            policy_ref=policy_ref,
            full_composition_ref=None,
            as_of="2026-01-01T00:00:00Z",
            known_at="2026-01-02T00:00:00Z",
            model_population_scope="population:districts",
            model_valid_time_scope="valid:2026-01",
            model_transaction_time="transaction:2026-01-02",
            resource_metric_id="completed_counter_slots",
            resource_metric_definition_ref=representation_ref,
            resource_metric_slot_id="agents.income",
            resource_metric_slot_unit="usd",
            resource_metric_population_ref="population:districts",
            resource_metric_threshold=10.8,
            local_package_status="limited" if unavailable else "admissible",
            local_constraint_status="limited" if unavailable else "locally_consistent",
            capacity_evidence_status="declared_local_scenario",
            local_hard_bounds=(),
            local_legal_readings=(),
            model_state_roster_count=None if unavailable else len(members),
            newly_completed_member_count=None if unavailable else len(members),
            local_physical_slot_limit=40,
            local_physical_resource_state="unavailable" if unavailable else "within_limit",
            shared_pool_minutes=69,
            operator_minutes_per_delivery=1,
            reasons=("local_member_sample_unavailable",) if unavailable else (),
        )
        return reading, members, members, "2026-01-01:2026-02-01", 69

    monkeypatch.setattr(multi_region_owner, "_trusts_for", lambda _declaration, trusts: trusts)
    monkeypatch.setattr(multi_region_owner, "_read_local", read_local)
    trusts = {
        region: cast("PolicyPackageTrust", object()) for region in ("north", "south", "east")
    }
    result_ref = execute_multi_region_program(store, program_ref, trusts=trusts)
    reading = read_multi_region_program(store, result_ref, trusts=trusts)

    assert reading.raw_local_new_member_count is None
    assert reading.unique_new_member_count is None
    assert reading.duplicated_local_assignments is None
    assert reading.raw_local_roster_count is None
    assert reading.unique_population_member_count is None
    assert reading.duplicated_local_roster_rows is None
    assert reading.whole_program_resource_state == expected_state
    assert reading.status == expected_status
    assert reading.shared_pool_service_limit == 69
    assert reading.authority_purpose == "candidate_multi_region_composition"
    assert "candidate_model_state_identity_not_institutionally_verified" in reading.limitations
    assert "one_or_more_actual_member_samples_unavailable" in reading.reasons
    if known_lower_exceeds:
        assert "whole_program_shared_operator_pool_exceeded" in reading.reasons
    else:
        assert "whole_program_shared_operator_pool_unverified" in reading.reasons
