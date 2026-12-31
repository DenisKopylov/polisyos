from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from types import SimpleNamespace
from typing import Any

import numpy as np
import pytest

from polisyos.core.artifacts.manifest import ArtifactRef
from polisyos.core.contracts.entity_axis import (
    EntityAxisMemberId,
    SelectedEntityAxis,
    entity_axis_digest,
    entity_axis_membership_digest,
)
from polisyos.foundry.data_plane.sql_state_vectors import (
    align_registered_sql_state_vector_rows,
    align_registered_sql_state_vector_rows_to_axis,
    verify_registered_sql_state_vector_axis,
)


@dataclass(frozen=True)
class _Rule:
    binding_id: str
    source_path: str
    target_slot_id: str
    entity_id_source_path: str = "agent_id"
    required: bool = True
    default_value: object = None
    transforms: tuple[object, ...] = ()


def _rules() -> tuple[_Rule, _Rule]:
    return (
        _Rule("baseline", "baseline", "agents.income"),
        _Rule("scenario", "scenario", "agents.reported_income"),
    )


def _axis(ids: tuple[int, ...]) -> SelectedEntityAxis:
    members = tuple(EntityAxisMemberId(kind="integer", value=value) for value in ids)
    membership = entity_axis_membership_digest(members)
    return SelectedEntityAxis(
        identity_basis="caller_declared_model_axis",
        namespace="fixture:agents",
        model_revision="fixture-v1",
        membership_provenance="consumer_asserted",
        model_selection_status="not_established",
        members=members,
        cardinality=len(members),
        membership_sha256=membership,
        axis_sha256=entity_axis_digest(
            identity_basis="caller_declared_model_axis",
            namespace="fixture:agents",
            source_view_ref=None,
            model_revision="fixture-v1",
            member_values_pointer=None,
            membership_provenance="consumer_asserted",
            model_selection_status="not_established",
            members=members,
            cardinality=len(members),
        ),
    )


def _ref(kind: str = SelectedEntityAxis.ARTIFACT_KIND) -> ArtifactRef:
    return ArtifactRef.model_validate(
        {
            "artifact_id": "sha256:" + "1" * 64,
            "kind": kind,
            "media_type": "application/json",
            "manifest_profile_sha256": "sha256:" + "2" * 64,
        }
    )


def _ports(axis_ref: ArtifactRef, count: int = 2) -> dict[str, Any]:
    return {
        "baseline": SimpleNamespace(
            carrier="state_path",
            purpose="initial_state",
            state_path="agents.income",
            slot_id="agents.income",
            entity_axis_ref=axis_ref,
            physical_encoding=SimpleNamespace(shape=(count,), dtype="float64"),
        ),
        "scenario": SimpleNamespace(
            carrier="state_path",
            purpose="initial_state",
            state_path="agents.reported_income",
            slot_id="agents.reported_income",
            entity_axis_ref=axis_ref,
            physical_encoding=SimpleNamespace(shape=(count,), dtype="float64"),
        ),
    }


def test_rows_align_by_explicit_id_and_do_not_mutate_payload() -> None:
    rows = [
        {"agent_id": 7, "baseline": 40, "scenario": 44, "note": "z"},
        {"agent_id": 2, "baseline": 10.0, "scenario": 11.0, "note": "a"},
    ]
    before = [dict(row) for row in rows]

    aligned = align_registered_sql_state_vector_rows(rows, _rules())

    assert aligned.agent_ids == (2, 7)
    assert aligned.values_by_binding_id == {
        "baseline": (10.0, 40),
        "scenario": (11.0, 44),
    }
    assert [row["agents"]["agent_id"] for row in aligned.ordered_payload] == [2, 7]  # type: ignore[index]
    assert [row["note"] for row in aligned.ordered_payload] == ["a", "z"]
    assert rows == before
    assert all("agents" not in row for row in rows)


def test_explicit_axis_order_reorders_rows_and_values_by_key() -> None:
    rows = [
        {"agent_id": 7, "baseline": 40.0, "scenario": 44.0},
        {"agent_id": 2, "baseline": 10.0, "scenario": 11.0},
    ]

    aligned = align_registered_sql_state_vector_rows_to_axis(rows, _rules(), (7, 2))

    assert aligned.agent_ids == (7, 2)
    assert aligned.values_by_binding_id["baseline"] == (40.0, 10.0)
    assert aligned.values_by_binding_id["scenario"] == (44.0, 11.0)
    assert [row["agents"]["agent_id"] for row in aligned.ordered_payload] == [7, 2]  # type: ignore[index]


def test_row_permutation_is_irrelevant_but_key_value_swap_changes_alignment() -> None:
    rows = [
        {"agent_id": 2, "baseline": 10.0, "scenario": 11.0},
        {"agent_id": 7, "baseline": 40.0, "scenario": 44.0},
    ]
    permutation = align_registered_sql_state_vector_rows(list(reversed(rows)), _rules())
    same_aggregate_different_membership = align_registered_sql_state_vector_rows(
        [
            {"agent_id": 7, "baseline": 10.0, "scenario": 11.0},
            {"agent_id": 2, "baseline": 40.0, "scenario": 44.0},
        ],
        _rules(),
    )

    assert permutation.values_by_binding_id["baseline"] == (10.0, 40.0)
    assert permutation == align_registered_sql_state_vector_rows(rows, _rules())
    assert sum(permutation.values_by_binding_id["baseline"]) == sum(
        same_aggregate_different_membership.values_by_binding_id["baseline"]
    )
    assert (
        permutation.values_by_binding_id["baseline"]
        != same_aggregate_different_membership.values_by_binding_id["baseline"]
    )


@pytest.mark.parametrize(
    ("ids", "message"),
    [
        ((2, 2), "axis_id_duplicate"),
        ((2, True), "axis_id_invalid"),
        ((2, 2**31), "axis_id_invalid"),
        ((2, "7"), "axis_id_invalid"),
    ],
)
def test_axis_rejects_duplicate_untyped_and_out_of_range_ids(
    ids: tuple[object, ...], message: str
) -> None:
    with pytest.raises(ValueError, match=message):
        align_registered_sql_state_vector_rows_to_axis(
            [{"agent_id": 2, "baseline": 1.0, "scenario": 2.0}],
            _rules(),
            ids,  # type: ignore[arg-type]
        )


def test_axis_requires_exact_key_membership() -> None:
    rows = [
        {"agent_id": 2, "baseline": 1.0, "scenario": 2.0},
        {"agent_id": 7, "baseline": 3.0, "scenario": 4.0},
    ]

    with pytest.raises(ValueError, match="axis_membership_mismatch"):
        align_registered_sql_state_vector_rows_to_axis(rows, _rules(), (2, 8))


@pytest.mark.parametrize(
    ("bad_id", "message"),
    [
        (True, "entity_id_invalid"),
        (2.0, "entity_id_invalid"),
        ("2", "entity_id_invalid"),
        (2**31, "entity_id_invalid"),
    ],
)
def test_sql_row_ids_are_strict_unique_int32(bad_id: object, message: str) -> None:
    with pytest.raises(ValueError, match=message):
        align_registered_sql_state_vector_rows(
            [{"agent_id": bad_id, "baseline": 1.0, "scenario": 2.0}],
            _rules(),
        )


def test_duplicate_sql_row_ids_are_refused() -> None:
    with pytest.raises(ValueError, match="entity_id_duplicate"):
        align_registered_sql_state_vector_rows(
            [
                {"agent_id": 2, "baseline": 1.0, "scenario": 2.0},
                {"agent_id": 2, "baseline": 3.0, "scenario": 4.0},
            ],
            _rules(),
        )


@pytest.mark.parametrize("bad_value", [True, "10", None, float("nan"), float("inf")])
def test_non_numeric_or_non_finite_vector_values_are_refused(bad_value: object) -> None:
    with pytest.raises(ValueError, match="value_invalid"):
        align_registered_sql_state_vector_rows(
            [{"agent_id": 2, "baseline": bad_value, "scenario": 2.0}],
            _rules(),
        )


def test_unmatched_keys_columns_and_alias_rules_are_refused() -> None:
    first, second = _rules()
    different_key = _Rule("scenario", "scenario", "agents.reported_income", "other_id")
    with pytest.raises(ValueError, match="entity_key_mismatch"):
        align_registered_sql_state_vector_rows(
            [{"agent_id": 2, "other_id": 2, "baseline": 1.0, "scenario": 2.0}],
            (first, different_key),
        )
    with pytest.raises(ValueError, match="value_invalid"):
        align_registered_sql_state_vector_rows([{"agent_id": 2, "baseline": 1.0}], _rules())
    duplicate_binding = _Rule("baseline", "scenario", "agents.reported_income")
    with pytest.raises(ValueError, match="alias_not_established"):
        align_registered_sql_state_vector_rows(
            [{"agent_id": 2, "baseline": 1.0, "scenario": 2.0}], (first, duplicate_binding)
        )
    with pytest.raises(ValueError, match="agent_identity_collision"):
        align_registered_sql_state_vector_rows(
            [
                {
                    "agent_id": 2,
                    "baseline": 1.0,
                    "scenario": 2.0,
                    "agents": {"agent_id": 2},
                }
            ],
            _rules(),
        )


@pytest.mark.parametrize(
    ("change", "message"),
    [
        ({"required": False}, "mutates_or_defaults"),
        ({"default_value": 0.0}, "mutates_or_defaults"),
        ({"transforms": ("scale",)}, "mutates_or_defaults"),
        ({"source_path": "nested.baseline"}, "rule_path_invalid"),
        ({"entity_id_source_path": "nested.agent_id"}, "rule_path_invalid"),
        ({"source_path": "agent_id"}, "key_value_collision"),
    ],
)
def test_rules_reject_defaults_transforms_aliases_and_nested_paths(
    change: dict[str, object], message: str
) -> None:
    first, second = _rules()
    changed = _Rule(**{**first.__dict__, **change})
    with pytest.raises(ValueError, match=message):
        align_registered_sql_state_vector_rows(
            [{"agent_id": 2, "baseline": 1.0, "scenario": 2.0}],
            (changed, second),
        )


def test_axis_validation_keeps_candidate_status_and_checks_each_port() -> None:
    rows = [
        {"agent_id": 2, "baseline": 1.0, "scenario": 2.0},
        {"agent_id": 7, "baseline": 3.0, "scenario": 4.0},
    ]
    reference = _ref()
    aligned = align_registered_sql_state_vector_rows(rows, _rules())

    verify_registered_sql_state_vector_axis(
        aligned, _ports(reference), _axis((2, 7)), axis_ref=reference
    )
    assert _axis((2, 7)).model_selection_status == "not_established"


def test_axis_validation_rejects_wrong_axis_population_or_port_shape() -> None:
    rows = [
        {"agent_id": 2, "baseline": 1.0, "scenario": 2.0},
        {"agent_id": 7, "baseline": 3.0, "scenario": 4.0},
    ]
    reference = _ref()
    aligned = align_registered_sql_state_vector_rows(rows, _rules())

    with pytest.raises(ValueError, match="axis_membership_mismatch"):
        verify_registered_sql_state_vector_axis(aligned, _ports(reference), _axis((2, 8)))
    with pytest.raises(ValueError, match="physical_shape_mismatch"):
        verify_registered_sql_state_vector_axis(aligned, _ports(reference, count=3), _axis((2, 7)))


@pytest.mark.parametrize("precision", ["float32", "float64"])
def test_sql_vector_replay_uses_selected_encoding_and_exact_state(precision: str) -> None:
    rows = [
        {"agent_id": 7, "baseline": 3.0, "scenario": 4.0},
        {"agent_id": 2, "baseline": 1.0, "scenario": 2.0},
    ]
    aligned = align_registered_sql_state_vector_rows(rows, _rules())
    port = _ports(_ref())["baseline"]
    port.physical_encoding.dtype = precision
    port.physical_encoding.max_absolute_error = Decimal(0)
    physical = np.array([1.0, 3.0], dtype=precision)
    aligned.verify_materialized_values("baseline", port, physical)
    for changed in (
        physical[::-1],
        physical.reshape(1, 2),
        physical.astype("float32" if precision == "float64" else "float64"),
        np.nextafter(physical, np.full_like(physical, np.inf)),
    ):
        with pytest.raises(ValueError, match="registered_sql_state_vector_physical_value_mismatch"):
            aligned.verify_materialized_values("baseline", port, changed)


def test_sql_vector_roundtrip_cannot_hide_loss_above_the_selected_tolerance() -> None:
    rows = [
        {"agent_id": 2, "baseline": 16777217, "scenario": 2},
        {"agent_id": 7, "baseline": 3, "scenario": 4},
    ]
    aligned = align_registered_sql_state_vector_rows(rows, _rules())
    port = _ports(_ref())["baseline"]
    port.physical_encoding.dtype = "float32"
    port.physical_encoding.max_absolute_error = Decimal("0.99")
    narrowed = np.asarray([16777216, 3], dtype=np.float32)
    with pytest.raises(ValueError, match="semantic_binding_precision_loss"):
        aligned.verify_materialized_values("baseline", port, narrowed)
    port.physical_encoding.max_absolute_error = Decimal(1)
    aligned.verify_materialized_values("baseline", port, narrowed)
