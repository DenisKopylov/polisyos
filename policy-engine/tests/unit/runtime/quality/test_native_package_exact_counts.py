"""Preserve exact subset coordinates across native package JSON boundaries."""

from __future__ import annotations

import json

import pytest

import polisyos.runtime.quality.native_package_partial as native_partial
import polisyos.runtime.quality.native_package_sweep as native_sweep
from polisyos.core.artifacts import (
    CoreJsonReadLimits,
    FileSystemCAS,
    PutOptions,
    SchemaInfo,
    read_core_json_artifact_bounded,
)
from polisyos.core.canon import CanonSpec
from polisyos.core.contracts import ResolvedLimit, resolve_limit
from polisyos.core.resources import encode_exact_count
from polisyos.runtime.quality.native_package_partial import (
    NativePackagePartialOutcome,
    NativePackagePartialRead,
    _PartialPage,
)
from polisyos.runtime.quality.native_package_sweep import (
    NativePackageSweepCursor,
    NativePackageSweepPageRequest,
    NativePackageSweepRead,
    NativePackageSweepSelection,
)
from polisyos.runtime.quality.policy_package import PackageArmReading, PackageLegalReading

_COUNT_ENCODING_VERSION = "core_exact_count.v1"
_READ_LIMITS = CoreJsonReadLimits(
    max_bytes=1_000_000,
    max_depth=64,
    max_elements=20_000,
    max_manifest_bytes=1_000_000,
)
_WIDE = 2**53 + 1


def _source_ref(store: FileSystemCAS):
    return store.put_json(
        {"source": "synthetic package"},
        PutOptions(
            kind="test.native_package",
            media_type="application/json",
            schema=SchemaInfo(name="test.native_package", version="1.0"),
        ),
        canon_spec=CanonSpec(forbid_floats=False),
        return_selected_profile=True,
    )


def _selection(store: FileSystemCAS, *, scenario_capacity: int = 10) -> NativePackageSweepSelection:
    return NativePackageSweepSelection(
        package_ref=_source_ref(store),
        selected_measures=("measure_a",),
        scenario_capacity=scenario_capacity,
    )


def _page_limits() -> tuple[ResolvedLimit, ResolvedLimit, ResolvedLimit]:
    return (
        resolve_limit(
            operation=native_partial.PARTIAL_PAGE_OPERATION,
            unit=native_partial.PARTIAL_PAGE_UNIT,
            constraints={"executor": 4},
            profile_version="unit.native_exact_counts.v1",
        ),
        resolve_limit(
            operation=native_partial.PARTIAL_INSPECTION_OPERATION,
            unit=native_partial.PARTIAL_INSPECTION_UNIT,
            constraints={"executor": 4},
            profile_version="unit.native_exact_counts.v1",
        ),
        resolve_limit(
            operation=native_partial.PARTIAL_REPLAY_OPERATION,
            unit=native_partial.PARTIAL_REPLAY_UNIT,
            constraints={"executor": 4},
            profile_version="unit.native_exact_counts.v1",
        ),
    )


def _partial_page(
    selection: NativePackageSweepSelection,
    *,
    start_index: int,
    total_subsets: int,
) -> _PartialPage:
    page_limit, inspection_limit, _ = _page_limits()
    legal = PackageLegalReading(
        measure_id="measure_a",
        requirement_id=None,
        source_ref=None,
        status="admissible",
        reason="synthetic test basis",
    )
    outcome = NativePackagePartialOutcome(
        measures=("measure_a",),
        observation="unresolved",
        scenario_status="open",
        scenario_resource_state="not_established",
        service_slots_used=None,
        reason="synthetic observation not supplied",
        legal_basis=(legal,),
        package_arm=None,
    )
    inspected = 1
    end = start_index + inspected
    return _PartialPage(
        selection=selection,
        basis_fingerprint="sha256:" + "a" * 64,
        page_limit=page_limit,
        inspection_work_limit=inspection_limit,
        page_size=1,
        inspection_limit=1,
        start_index=start_index,
        inspected_subsets=inspected,
        total_subsets=total_subsets,
        next_index=end if end < total_subsets else None,
        outcomes=(outcome,),
    )


def _wide_cursor(index: int) -> NativePackageSweepCursor:
    return NativePackageSweepCursor.from_exact_index(
        space_fingerprint="sha256:" + "b" * 64,
        evaluation_basis="unit.native_exact_counts.v1",
        next_index=index,
    )


def test_partial_page_wide_counts_persist_and_reopen_exactly(tmp_path) -> None:
    """The saved page, manifest version, raw projection, and cursor agree exactly."""
    store = FileSystemCAS(tmp_path / "cas")
    selection = _selection(store)
    start_index = _WIDE
    total_subsets = _WIDE + 8
    page = _partial_page(selection, start_index=start_index, total_subsets=total_subsets)

    ref = native_partial._save(store, page)
    stored = read_core_json_artifact_bounded(store, ref, limits=_READ_LIMITS)
    assert stored.manifest.artifact_schema == SchemaInfo(
        name=_PartialPage.ARTIFACT_SCHEMA_NAME, version="1.1"
    )
    assert stored.value["start_index"] == encode_exact_count(start_index)
    assert stored.value["inspected_subsets"] == 1
    assert stored.value["total_subsets"] == encode_exact_count(total_subsets)
    assert stored.value["next_index"] == encode_exact_count(start_index + 1)

    reopened = native_partial._read(store, ref, limits=_READ_LIMITS, page=True)
    assert isinstance(reopened, _PartialPage)
    assert (reopened.start_index, reopened.inspected_subsets) == (start_index, 1)
    assert (reopened.total_subsets, reopened.next_index) == (total_subsets, start_index + 1)

    raw = native_partial.read_native_package_partial_page_raw(store, ref, limits=_READ_LIMITS)
    assert raw["count_encoding_version"] == _COUNT_ENCODING_VERSION
    assert raw["start_index"] == encode_exact_count(start_index)
    assert raw["total_subsets"] == encode_exact_count(total_subsets)
    assert raw["next_cursor"]["count_encoding_version"] == _COUNT_ENCODING_VERSION
    assert raw["next_cursor"]["next_index"] == encode_exact_count(start_index + 1)

    malformed = dict(stored.value)
    malformed["total_subsets"] = "0x0" + format(total_subsets, "x")
    malformed_ref = store.put_json(
        malformed,
        PutOptions(
            kind=native_partial.NATIVE_PARTIAL_PAGE_KIND,
            media_type="application/json",
            schema=SchemaInfo(name=_PartialPage.ARTIFACT_SCHEMA_NAME, version="1.1"),
            producer=native_partial._PRODUCER,
            inputs=native_partial._page_inputs(page),
        ),
        canon_spec=CanonSpec(forbid_floats=False),
        return_selected_profile=True,
    )
    with pytest.raises(ValueError, match=r"count|canonical"):
        native_partial._read(store, malformed_ref, limits=_READ_LIMITS, page=True)

    untagged = dict(stored.value)
    untagged.pop("count_encoding_version")
    untagged_ref = store.put_json(
        untagged,
        PutOptions(
            kind=native_partial.NATIVE_PARTIAL_PAGE_KIND,
            media_type="application/json",
            schema=SchemaInfo(name=_PartialPage.ARTIFACT_SCHEMA_NAME, version="1.1"),
            producer=native_partial._PRODUCER,
            inputs=native_partial._page_inputs(page),
        ),
        canon_spec=CanonSpec(forbid_floats=False),
        return_selected_profile=True,
    )
    with pytest.raises(ValueError, match="wide_count_requires_version"):
        native_partial._read(store, untagged_ref, limits=_READ_LIMITS, page=True)


def test_partial_page_wide_capacity_and_outcome_roundtrip(tmp_path) -> None:
    """Capacity and measured service counts use the exact page wire as well."""
    store = FileSystemCAS(tmp_path / "cas")
    selection = _selection(store, scenario_capacity=_WIDE)
    arm = PackageArmReading(
        measures=("measure_a",),
        status="admissible",
        service_slots_used=_WIDE,
        resource_state="within_limit",
        hard_bounds=(),
        objective_values={},
        measurement_counts={},
        unresolved_prerequisites={},
        reasons=(),
        composition_ref=selection.package_ref,
    )
    legal = PackageLegalReading(
        measure_id="measure_a",
        requirement_id=None,
        source_ref=None,
        status="admissible",
        reason="synthetic test basis",
    )
    outcome = NativePackagePartialOutcome(
        measures=("measure_a",),
        observation="measured",
        scenario_status="admissible",
        scenario_resource_state="within_limit",
        service_slots_used=_WIDE,
        reason=None,
        legal_basis=(legal,),
        package_arm=arm,
    )
    page = _partial_page(selection, start_index=0, total_subsets=1).model_copy(
        update={"outcomes": (outcome,)}
    )

    ref = native_partial._save(store, page)
    stored = read_core_json_artifact_bounded(store, ref, limits=_READ_LIMITS)
    assert stored.manifest.artifact_schema.version == "1.1"
    assert stored.value["selection"]["scenario_capacity"] == encode_exact_count(_WIDE)
    assert stored.value["outcomes"][0]["service_slots_used"] == encode_exact_count(_WIDE)
    assert stored.value["outcomes"][0]["package_arm"]["service_slots_used"] == encode_exact_count(
        _WIDE
    )
    reopened = native_partial._read(store, ref, limits=_READ_LIMITS, page=True)
    assert isinstance(reopened, _PartialPage)
    assert reopened.selection.scenario_capacity == _WIDE
    assert reopened.outcomes[0].service_slots_used == _WIDE
    assert reopened.outcomes[0].package_arm is not None
    assert reopened.outcomes[0].package_arm.service_slots_used == _WIDE


def test_small_partial_page_keeps_legacy_bytes_and_digest(tmp_path) -> None:
    """Ordinary v1.0 pages keep their prior payload and selected artifact identity."""
    store = FileSystemCAS(tmp_path / "cas")
    selection = _selection(store)
    page = _partial_page(selection, start_index=0, total_subsets=1)
    expected = store.put_json(
        page.model_dump(mode="json"),
        PutOptions(
            kind=native_partial.NATIVE_PARTIAL_PAGE_KIND,
            media_type="application/json",
            schema=SchemaInfo(name=page.ARTIFACT_SCHEMA_NAME, version="1.0"),
            producer=native_partial._PRODUCER,
            inputs=native_partial._page_inputs(page),
        ),
        canon_spec=CanonSpec(forbid_floats=False),
        return_selected_profile=True,
    )

    actual = native_partial._save(store, page)
    assert actual == expected
    stored = read_core_json_artifact_bounded(store, actual, limits=_READ_LIMITS)
    assert stored.manifest.artifact_schema.version == "1.0"
    assert "count_encoding_version" not in stored.value
    reopened = native_partial._read(store, actual, limits=_READ_LIMITS, page=True)
    assert isinstance(reopened, _PartialPage)
    assert reopened.model_dump(mode="json") == page.model_dump(mode="json")

    historical_wide = page.model_dump(mode="json")
    historical_wide["total_subsets"] = _WIDE
    historical_wide["next_index"] = page.inspected_subsets
    old_wide_ref = store.put_json(
        historical_wide,
        PutOptions(
            kind=native_partial.NATIVE_PARTIAL_PAGE_KIND,
            media_type="application/json",
            schema=SchemaInfo(name=page.ARTIFACT_SCHEMA_NAME, version="1.0"),
            producer=native_partial._PRODUCER,
            inputs=native_partial._page_inputs(page),
        ),
        canon_spec=CanonSpec(forbid_floats=False),
        return_selected_profile=True,
    )
    old_wide = native_partial._read(store, old_wide_ref, limits=_READ_LIMITS, page=True)
    assert isinstance(old_wide, _PartialPage)
    assert old_wide.total_subsets == _WIDE


def test_cursor_and_read_dtos_roundtrip_wide_counts_and_reject_aliases(tmp_path) -> None:
    """Public cursor/read JSON uses a tagged exact representation for wide counts."""
    cursor = _wide_cursor(_WIDE)
    cursor_wire = json.loads(cursor.model_dump_json())
    assert cursor_wire["count_encoding_version"] == _COUNT_ENCODING_VERSION
    assert cursor_wire["next_index"] == encode_exact_count(_WIDE)
    assert (
        NativePackageSweepCursor.model_validate_json(cursor.model_dump_json()).next_index == _WIDE
    )

    small_cursor = NativePackageSweepCursor(
        space_fingerprint="sha256:" + "b" * 64,
        evaluation_basis="unit.native_exact_counts.v1",
        next_index=7,
    )
    assert json.loads(small_cursor.model_dump_json()) == {
        "space_fingerprint": "sha256:" + "b" * 64,
        "evaluation_basis": "unit.native_exact_counts.v1",
        "next_index": 7,
    }

    untagged = {
        "space_fingerprint": "sha256:" + "b" * 64,
        "evaluation_basis": "unit.native_exact_counts.v1",
        "next_index": encode_exact_count(_WIDE),
    }
    with pytest.raises(ValueError, match=r"count|integer"):
        NativePackageSweepCursor.model_validate_json(json.dumps(untagged))
    aliased = {
        **cursor_wire,
        "next_index": "0x0" + format(_WIDE, "x"),
    }
    with pytest.raises(ValueError, match="count"):
        NativePackageSweepCursor.model_validate_json(json.dumps(aliased))
    null_marker = {
        "space_fingerprint": "sha256:" + "b" * 64,
        "evaluation_basis": "unit.native_exact_counts.v1",
        "next_index": 7,
        "count_encoding_version": None,
    }
    with pytest.raises(ValueError, match="count"):
        NativePackageSweepCursor.model_validate_json(json.dumps(null_marker))

    selection = _selection(FileSystemCAS(tmp_path / "cas"), scenario_capacity=_WIDE)
    request = NativePackageSweepPageRequest(
        selection=selection,
        page_size=_WIDE,
        inspection_limit=_WIDE,
        continuation=cursor,
    )
    request_wire = json.loads(request.model_dump_json())
    assert request_wire["selection"]["scenario_capacity"] == encode_exact_count(_WIDE)
    assert request_wire["page_size"] == encode_exact_count(_WIDE)
    assert request_wire["inspection_limit"] == encode_exact_count(_WIDE)
    restored_request = NativePackageSweepPageRequest.model_validate_json(request.model_dump_json())
    assert restored_request.page_size == _WIDE
    assert restored_request.selection.scenario_capacity == _WIDE


def test_legacy_float_objective_refuses_only_lossy_integer_projection() -> None:
    """Keep exact ranking inputs where binary64 can represent the integer."""
    objective = native_sweep._exact_service_slots_objective
    assert objective(2**53) == float(2**53)
    assert objective(2**54) == float(2**54)
    with pytest.raises(ValueError, match="exactly representable"):
        objective(2**53 + 1)
    with pytest.raises(ValueError, match="exactly representable"):
        objective(2**1024)


def test_read_results_emit_and_restore_wide_denominators(tmp_path) -> None:
    """Both native read projections retain exact subset counts and cursor position."""
    store = FileSystemCAS(tmp_path / "cas")
    selection = _selection(store, scenario_capacity=_WIDE)
    source = selection.package_ref
    cursor = _wide_cursor(_WIDE)
    page_limit, inspection_limit, replay_limit = _page_limits()

    partial = NativePackagePartialRead(
        result_ref=source,
        selection=selection,
        page_refs=(source,),
        inspected_subsets=_WIDE,
        total_subsets=_WIDE + 1,
        measured_candidate_rows=_WIDE,
        unresolved_candidate_rows=0,
        enumeration_coverage="open_selected_space",
        next_cursor=cursor,
        partial_page_limit=page_limit,
        partial_inspection_limit=inspection_limit,
        partial_replay_limit=replay_limit,
        native_search_attempts=_WIDE,
        native_search_work_units=_WIDE + 2,
        native_search_work_limit=_WIDE + 3,
        native_search_charge=None,
        composition_limit=None,
        composition_direct_read_limits=None,
    )
    partial_wire = partial.model_dump_json()
    partial_payload = json.loads(partial_wire)
    assert partial_payload["count_encoding_version"] == _COUNT_ENCODING_VERSION
    assert partial_payload["total_subsets"] == encode_exact_count(_WIDE + 1)
    assert partial_payload["measured_candidate_rows"] == encode_exact_count(_WIDE)
    assert partial_payload["native_search_attempts"] == encode_exact_count(_WIDE)
    restored_partial = NativePackagePartialRead.model_validate_json(partial_wire)
    assert restored_partial.total_subsets == _WIDE + 1
    assert restored_partial.next_cursor is not None
    assert restored_partial.next_cursor.next_index == _WIDE

    sweep = NativePackageSweepRead(
        result_ref=source,
        selection=selection,
        page_refs=(source,),
        checked_candidate_rows=_WIDE,
        admissible_candidate_rows=_WIDE,
        admissible_nonempty_candidate_rows=_WIDE - 1,
        limited_candidate_rows=0,
        contested_candidate_rows=0,
        blocked_candidate_rows=0,
        baseline_candidate_status="admissible",
        baseline_observed_service_slots=_WIDE,
        inspected_subsets=_WIDE,
        total_subsets=_WIDE + 1,
        enumeration_coverage="open_selected_space",
        highest_admissible_nonempty_observed_service_slots=_WIDE,
        next_cursor=cursor,
        native_search_attempts=_WIDE,
        native_search_work_units=_WIDE + 2,
        native_search_work_limit=_WIDE + 3,
        native_search_charge=None,
        composition_limit=None,
        composition_direct_read_limits=None,
    )
    sweep_wire = sweep.model_dump_json()
    sweep_payload = json.loads(sweep_wire)
    assert sweep_payload["count_encoding_version"] == _COUNT_ENCODING_VERSION
    assert sweep_payload["total_subsets"] == encode_exact_count(_WIDE + 1)
    assert sweep_payload["checked_candidate_rows"] == encode_exact_count(_WIDE)
    assert sweep_payload["baseline_observed_service_slots"] == encode_exact_count(_WIDE)
    assert sweep_payload["highest_admissible_nonempty_observed_service_slots"] == (
        encode_exact_count(_WIDE)
    )
    restored_sweep = NativePackageSweepRead.model_validate_json(sweep_wire)
    assert restored_sweep.total_subsets == _WIDE + 1
    assert restored_sweep.next_cursor is not None
    assert restored_sweep.next_cursor.next_index == _WIDE

    wrong_cursor = _wide_cursor(_WIDE - 1)
    forged_partial = partial.model_dump(mode="python")
    forged_partial["next_cursor"] = wrong_cursor
    with pytest.raises(ValueError, match=r"cursor|coverage"):
        NativePackagePartialRead.model_validate(forged_partial)
    forged_sweep = sweep.model_dump(mode="python")
    forged_sweep["next_cursor"] = wrong_cursor
    with pytest.raises(ValueError, match=r"cursor|coverage"):
        NativePackageSweepRead.model_validate(forged_sweep)
