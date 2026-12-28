from __future__ import annotations

import ast
import dataclasses
import hashlib
import inspect
from io import BytesIO
from typing import TYPE_CHECKING, Any

import numpy as np
import pytest
from pydantic import ValidationError

import polisyos.foundry.execute._internal.snapshots as snapshots_module
from polisyos.core.artifacts._manifest_lifecycle import ManifestLifecycle
from polisyos.core.artifacts.ids import ArtifactID
from polisyos.core.artifacts.manifest import ArtifactRef, InputRef, SchemaInfo
from polisyos.core.artifacts.ownership import ArtifactOwnershipError
from polisyos.core.artifacts.store import ArtifactIntegrityError, FileSystemCAS, PutOptions
from polisyos.core.canon import CanonSpec
from polisyos.core.contracts.foundry import StateSnapshot, StateSnapshotRef
from polisyos.core.contracts.model_state_layout import (
    ModelAgentBooleanStateLayout,
    ModelScalarStateLayout,
    model_scalar_state_layout_digest,
)
from polisyos.core.registry.builder import build_registry_bundle
from polisyos.core.security.tenant_context import tenant_scope
from polisyos.foundry.contracts.state import GlobalState
from polisyos.foundry.execute import SnapshotStateLayoutError
from polisyos.foundry.execute._internal.models import load_model
from polisyos.foundry.execute._internal.snapshots import (
    BoundedModelStateSnapshotReadLimits,
    StateSnapshotInputReadRefusal,
    _build_dataclass,
    _dataclass_type_hints,
    _decode_snapshot_leaf,
    _flatten_state,
    _nest_state,
    _nest_state_from_keys,
    _SnapshotLeaf,
    _validate_snapshot_blob,
    export_seed_state_npz,
    import_seed_state_npz,
    load_bound_model_state_snapshot,
    load_state_snapshot,
    put_state_snapshot,
    read_state_snapshot_inputs_bounded,
)
from polisyos.foundry.model_state_slots import (
    BoundModelState,
    bind_model_agent_boolean_state,
    bind_model_state,
    read_model_agent_boolean_state_slot,
    read_model_scalar_state_slot,
    write_model_agent_boolean_state_slot,
    write_model_scalar_state_slot,
)
from polisyos.ir.kernel import (
    DEFAULT_MERGE_RULE_REGISTRY,
    ConstraintRegistry,
    MechanismTypeRegistry,
    MergeRuleRegistry,
)
from polisyos.ir.kernel.merge_rules import MergeRuleRef
from polisyos.ir.kernel.slots import SlotKind, SlotRegistry, SlotScope, SlotSpec, SlotValueType
from polisyos.ir.kernel.units import UnitRef
from polisyos.runtime.http.resilience import guard_runtime_cas

if TYPE_CHECKING:
    MissingSnapshotType = Any


@dataclasses.dataclass(frozen=True)
class _ScalarState:
    step: int
    ratio: float
    active: bool


@dataclasses.dataclass(frozen=True)
class _ForwardChild:
    value: Any


@dataclasses.dataclass(frozen=True)
class _ForwardParent:
    child: _ForwardChild
    count: int


@dataclasses.dataclass(frozen=True)
class _UnresolvedAnnotation:
    value: MissingSnapshotType


def _seed_legacy_state_blob(tmp_path, state: GlobalState):
    source = FileSystemCAS(tmp_path / "canonical-source")
    source_snapshot_ref = put_state_snapshot(source, state=state)
    source_snapshot = load_model(source, source_snapshot_ref, StateSnapshot)
    blob_bytes = source.get_bytes(source_snapshot.state_ref.artifact_id)

    store = FileSystemCAS(tmp_path / "legacy-target")
    legacy_inputs = [
        InputRef(artifact_id=ArtifactID.from_sha256_hex("e" * 64), role="base_state"),
        InputRef(artifact_id=ArtifactID.from_sha256_hex("f" * 64), role="state_delta"),
    ]
    legacy_ref = store.put_bytes(
        blob_bytes,
        PutOptions(
            kind="foundry.state_blob",
            media_type="application/x-npz",
            inputs=legacy_inputs,
        ),
    )
    return store, legacy_ref, legacy_inputs


def _build_scalar_stock_registry(store: FileSystemCAS, slot_ids: tuple[str, ...]):
    slots = {
        slot_id: SlotSpec(
            slot_id=slot_id,
            scope=SlotScope.GLOBAL,
            kind=SlotKind.STOCK,
            value_type=SlotValueType.DECIMAL,
            unit=UnitRef(unit_id="usd"),
            merge_rule=MergeRuleRef(rule_id="sum"),
            dtype="float32",
            shape=[],
        )
        for slot_id in slot_ids
    }
    return build_registry_bundle(
        store,
        slot_registry=SlotRegistry(slots=slots),
        merge_registry=MergeRuleRegistry(),
        mechanism_registry=MechanismTypeRegistry(),
        constraint_registry=ConstraintRegistry(),
        return_selected_profile=True,
    )


class _BoundedOnlySnapshotReader:
    """Delegate CAS reads but forbid legacy methods for selected state artifacts."""

    def __init__(self, store: FileSystemCAS, *, bounded_only_refs: set[str]) -> None:
        self._store = store
        self._bounded_only_refs = bounded_only_refs
        self.unbounded_selected_reads: list[str] = []
        self.blob_payload_bytes = 0
        self._state_blob_id: str | None = None

    @staticmethod
    def _artifact_id(reference: object) -> str | None:
        if isinstance(reference, ArtifactRef):
            return str(reference.artifact_id)
        if isinstance(reference, ArtifactID):
            return str(reference)
        if isinstance(reference, str):
            try:
                return str(ArtifactID(reference))
            except ValueError:
                return None
        return None

    def get_bytes(self, reference: ArtifactRef | ArtifactID | str) -> bytes:
        artifact_id = self._artifact_id(reference)
        if artifact_id in self._bounded_only_refs:
            self.unbounded_selected_reads.append("get_bytes")
            raise AssertionError("bounded_state_reader_used_unbounded_get_bytes")
        return self._store.get_bytes(reference)

    def get_manifest(self, reference: ArtifactRef | ArtifactID | str):
        artifact_id = self._artifact_id(reference)
        if artifact_id in self._bounded_only_refs:
            self.unbounded_selected_reads.append("get_manifest")
            raise AssertionError("bounded_state_reader_used_unbounded_get_manifest")
        return self._store.get_manifest(reference)

    def open_member_bounded(self, reference, member, **kwargs):
        attempt = self._store.open_member_bounded(reference, member, **kwargs)
        artifact_id = self._artifact_id(reference)
        if artifact_id != self._state_blob_id:
            return attempt
        return _TrackedBoundedMemberAttempt(attempt, self)

    def open_member(self, reference, member, **kwargs):
        artifact_id = self._artifact_id(reference)
        if artifact_id == self._state_blob_id:
            self.unbounded_selected_reads.append("open_member")
            raise AssertionError("bounded_state_reader_used_unbounded_open_member")
        return self._store.open_member(reference, member, **kwargs)

    def __getattr__(self, name: str):
        return getattr(self._store, name)


class _TrackedBoundedMemberAttempt:
    def __init__(self, attempt, reader: _BoundedOnlySnapshotReader) -> None:
        self._attempt = attempt
        self._reader = reader

    def __enter__(self):
        stream = self._attempt.__enter__()
        return _TrackedBoundedMemberStream(stream, self._reader)

    def __exit__(self, exc_type, exc, traceback):
        return self._attempt.__exit__(exc_type, exc, traceback)


class _TrackedBoundedMemberStream:
    def __init__(self, stream, reader: _BoundedOnlySnapshotReader) -> None:
        self._stream = stream
        self._reader = reader

    def read(self, size: int = -1) -> bytes:
        payload = self._stream.read(size)
        self._reader.blob_payload_bytes += len(payload)
        return payload

    def __getattr__(self, name: str):
        return getattr(self._stream, name)


def _put_legacy_snapshot_with_unknown_field(tmp_path, field_path: str):
    """Build a valid v2.2 GlobalState NPZ plus one unknown root or nested field."""
    store = FileSystemCAS(tmp_path)
    state = GlobalState.empty(n_agents=1, n_firms=1)
    flat = dict(_flatten_state(state))
    flat[field_path] = np.asarray([17], dtype=np.int64)
    buffer = BytesIO()
    np.savez(buffer, **flat)
    blob_bytes = buffer.getvalue()
    blob_ref = store.put_bytes(
        blob_bytes,
        PutOptions(kind="foundry.state_blob", media_type="application/x-npz"),
        return_selected_profile=True,
    )
    state_blob_edge = InputRef(
        artifact_id=blob_ref.artifact_id,
        role="state_blob",
        manifest_profile_sha256=blob_ref.manifest_profile_sha256,
    )
    snapshot = StateSnapshot(
        schema_version="2.2",
        state_ref=blob_ref,
        step=0,
        format_version="npz-v2",
        checksum_sha256=hashlib.sha256(blob_bytes).hexdigest(),
        entry_count=len(flat),
        codec="numpy-npz",
        lineage_inputs=[state_blob_edge],
        notes=["snapshot_format:npz-v2"],
    )
    snapshot_ref = store.put_json(
        snapshot,
        PutOptions(
            kind="foundry.state_snapshot",
            media_type="application/json",
            schema=SchemaInfo(name="polisyos.core.StateSnapshot", version="2.2.0"),
            inputs=[state_blob_edge],
        ),
        return_selected_profile=True,
    )
    return store, snapshot_ref


def _without_legacy_global_state_layout_validation(function):
    """Return an in-memory mutant with only the shared layout guard call removed."""
    tree = ast.parse(inspect.getsource(function))

    class _RemoveGuardCall(ast.NodeTransformer):
        removed = 0

        def visit_Expr(self, node: ast.Expr) -> ast.AST:
            value = node.value
            if (
                isinstance(value, ast.Call)
                and isinstance(value.func, ast.Name)
                and value.func.id == "_validate_legacy_global_state_layout"
            ):
                self.removed += 1
                return ast.copy_location(ast.Pass(), node)
            return self.generic_visit(node)

    transformer = _RemoveGuardCall()
    mutated = ast.fix_missing_locations(transformer.visit(tree))
    if transformer.removed != 1:
        raise AssertionError("expected to remove only the legacy layout validation call")
    namespace: dict[str, object] = {}
    exec(
        compile(mutated, inspect.getsourcefile(function) or "", "exec"),
        snapshots_module.__dict__,
        namespace,
    )
    return namespace[function.__name__]


def _import_seed_state_without_legacy_layout_guard():
    """Return an in-memory seed importer mutant with only the layout call removed."""
    return _without_legacy_global_state_layout_validation(snapshots_module.import_seed_state_npz)


def test_execute_facade_exports_the_canonical_snapshot_layout_error() -> None:
    assert SnapshotStateLayoutError is snapshots_module._SnapshotStateLayoutError


def test_snapshot_metadata_includes_version_checksum_and_entry_count(tmp_path) -> None:
    store = FileSystemCAS(tmp_path)
    state = GlobalState.empty(n_agents=3, n_firms=2)

    snapshot_ref = put_state_snapshot(store, state=state, step=4)
    assert isinstance(snapshot_ref, StateSnapshotRef)
    snapshot = load_model(store, snapshot_ref, StateSnapshot)
    blob_bytes = store.get_bytes(snapshot.state_ref.artifact_id)

    assert "layout" not in snapshot.model_fields_set
    assert snapshot.schema_version == "2.2"
    assert snapshot.layout is None
    assert "layout" not in snapshot.model_dump(mode="json")
    assert "model_scalar_state_layout_ref" not in snapshot.model_dump(mode="json")
    assert b'"layout"' not in store.get_bytes(snapshot_ref.artifact_id)
    assert snapshot.format_version == "npz-v2"
    assert snapshot.codec == "numpy-npz"
    assert snapshot.checksum_sha256 == hashlib.sha256(blob_bytes).hexdigest()
    assert snapshot.entry_count is not None
    assert snapshot.entry_count > 0
    assert snapshot.step == 4
    assert snapshot.state_ref.manifest_profile_sha256 is not None
    assert "snapshot_format:npz-v2" in snapshot.notes
    assert snapshot.lineage_inputs == [
        InputRef(
            artifact_id=snapshot.state_ref.artifact_id,
            role="state_blob",
            manifest_profile_sha256=snapshot.state_ref.manifest_profile_sha256,
        )
    ]
    assert store.get_manifest(snapshot_ref.artifact_id).artifact_schema == SchemaInfo(
        name="polisyos.core.StateSnapshot", version="2.2.0"
    )


def test_model_scalar_state_snapshot_2_4_roundtrips_in_fresh_bound_reader(tmp_path) -> None:
    store = FileSystemCAS(tmp_path)
    slot_ids = ("finance.reserve", "health.staff_stock")
    registry = _build_scalar_stock_registry(store, slot_ids)
    state = GlobalState.empty(n_agents=1, n_firms=1)
    bound = bind_model_state(
        state,
        store=store,
        selected_registry_bundle_ref=registry.bundle_ref,
        slot_ids=slot_ids,
    )
    for slot_id, amount in ((slot_ids[0], 12.5), (slot_ids[1], 3.0)):
        bound = write_model_scalar_state_slot(
            bound,
            slot_id=slot_id,
            value=np.float32(amount),
            selected_registry_bundle_ref=registry.bundle_ref,
            selected_layout_sha256=bound.layout.layout_sha256,
        )

    snapshot_ref = put_state_snapshot(store, state=bound, step=4)
    snapshot = load_model(store, snapshot_ref, StateSnapshot)

    assert snapshot.schema_version == "2.4"
    assert snapshot.layout == "model_scalar_state_slots"
    assert snapshot.model_scalar_state_layout_ref is not None
    assert snapshot.model_scalar_state_layout_ref.manifest_profile_sha256 is not None
    assert snapshot.state_ref.manifest_profile_sha256 is not None
    assert snapshot.lineage_inputs is not None
    assert snapshot.lineage_inputs[-2].role == "model_scalar_state_layout"
    assert snapshot.lineage_inputs[-1].role == "state_blob"
    snapshot_manifest = store.get_manifest(snapshot_ref)
    layout_manifest = store.get_manifest(snapshot.model_scalar_state_layout_ref)
    assert snapshot_manifest.inputs == snapshot.lineage_inputs
    assert len(layout_manifest.inputs) == 1
    assert layout_manifest.inputs[0].role == "registry_bundle"
    assert layout_manifest.inputs[0].artifact_id == registry.bundle_ref.artifact_id
    assert (
        layout_manifest.inputs[0].manifest_profile_sha256
        == registry.bundle_ref.manifest_profile_sha256
    )
    assert store.get_manifest(snapshot_ref).artifact_schema == SchemaInfo(
        name="polisyos.core.StateSnapshot", version="2.4.0"
    )

    with pytest.raises(SnapshotStateLayoutError, match="layout is explicit"):
        load_state_snapshot(store, snapshot_ref=snapshot_ref)
    bounded_reader = _BoundedOnlySnapshotReader(
        store,
        bounded_only_refs={
            str(snapshot_ref.artifact_id),
            str(snapshot.model_scalar_state_layout_ref.artifact_id),
            str(snapshot.state_ref.artifact_id),
        },
    )
    bounded_reader._state_blob_id = str(snapshot.state_ref.artifact_id)
    restored = load_bound_model_state_snapshot(bounded_reader, snapshot_ref=snapshot_ref)
    assert bounded_reader.unbounded_selected_reads == []
    assert bounded_reader.blob_payload_bytes == len(store.get_bytes(snapshot.state_ref))
    assert restored.source_snapshot_ref == snapshot_ref
    assert restored.layout_ref == snapshot.model_scalar_state_layout_ref
    for slot_id, amount in ((slot_ids[0], 12.5), (slot_ids[1], 3.0)):
        value = read_model_scalar_state_slot(
            restored,
            slot_id=slot_id,
            selected_registry_bundle_ref=registry.bundle_ref,
            selected_layout_sha256=restored.layout.layout_sha256,
        )
        assert float(value) == amount


def test_model_scalar_and_boolean_layout_v2_roundtrip_reopens_257_slots(tmp_path) -> None:
    store = FileSystemCAS(tmp_path)
    scalar_ids = tuple(f"model.scalar_{index:03d}" for index in range(257))
    boolean_ids = tuple(f"model.flag_{index:03d}" for index in range(257))
    slots = {
        slot_id: SlotSpec(
            slot_id=slot_id,
            scope=SlotScope.GLOBAL,
            kind=SlotKind.STOCK,
            value_type=SlotValueType.DECIMAL,
            unit=UnitRef(unit_id="usd"),
            merge_rule=MergeRuleRef(rule_id="sum"),
            dtype="float32",
            shape=[],
        )
        for slot_id in scalar_ids
    }
    slots.update(
        {
            slot_id: SlotSpec(
                slot_id=slot_id,
                scope=SlotScope.PER_AGENT,
                kind=SlotKind.STOCK,
                value_type=SlotValueType.BOOL,
                merge_rule=MergeRuleRef(rule_id="override"),
                dtype="bool",
                shape=[],
            )
            for slot_id in boolean_ids
        }
    )
    registry = build_registry_bundle(
        store,
        slot_registry=SlotRegistry(slots=slots),
        merge_registry=DEFAULT_MERGE_RULE_REGISTRY,
        mechanism_registry=MechanismTypeRegistry(),
        constraint_registry=ConstraintRegistry(),
        return_selected_profile=True,
    )
    initial = GlobalState.empty(n_agents=2, n_firms=1)
    bound = bind_model_state(
        initial,
        store=store,
        selected_registry_bundle_ref=registry.bundle_ref,
        slot_ids=scalar_ids,
    )
    bound = bind_model_agent_boolean_state(
        bound,
        store=store,
        selected_registry_bundle_ref=registry.bundle_ref,
        slot_ids=boolean_ids,
    )
    bound = write_model_scalar_state_slot(
        bound,
        slot_id=scalar_ids[-1],
        value=np.float32(17.5),
        selected_registry_bundle_ref=registry.bundle_ref,
        selected_layout_sha256=bound.layout.layout_sha256,
    )
    bound = write_model_agent_boolean_state_slot(
        bound,
        slot_id=boolean_ids[-1],
        values=np.asarray([True, False], dtype=np.bool_),
        present=np.asarray([True, True], dtype=np.bool_),
        selected_registry_bundle_ref=registry.bundle_ref,
        selected_layout_sha256=bound.agent_boolean_layout.layout_sha256,
    )

    snapshot_ref = put_state_snapshot(store, state=bound)
    snapshot = load_model(store, snapshot_ref, StateSnapshot)
    assert snapshot.schema_version == StateSnapshot.MODEL_STATE_SCHEMA_VERSION
    scalar_manifest = store.get_manifest(snapshot.model_scalar_state_layout_ref)
    boolean_manifest = store.get_manifest(snapshot.model_agent_boolean_state_layout_ref)
    assert scalar_manifest.artifact_schema == SchemaInfo(
        name="polisyos.core.ModelScalarStateLayout", version="2.0"
    )
    assert boolean_manifest.artifact_schema == SchemaInfo(
        name="polisyos.core.ModelAgentBooleanStateLayout", version="2.0"
    )

    restored = load_bound_model_state_snapshot(store, snapshot_ref=snapshot_ref)
    assert isinstance(restored.layout, ModelScalarStateLayout)
    assert isinstance(restored.agent_boolean_layout, ModelAgentBooleanStateLayout)
    assert restored.layout.schema_version == "2.0"
    assert restored.agent_boolean_layout.schema_version == "2.0"
    scalar_value = read_model_scalar_state_slot(
        restored,
        slot_id=scalar_ids[-1],
        selected_registry_bundle_ref=registry.bundle_ref,
        selected_layout_sha256=restored.layout.layout_sha256,
    )
    bool_values, bool_present = read_model_agent_boolean_state_slot(
        restored,
        slot_id=boolean_ids[-1],
        selected_registry_bundle_ref=registry.bundle_ref,
        selected_layout_sha256=restored.agent_boolean_layout.layout_sha256,
    )
    assert float(scalar_value) == 17.5
    assert np.array_equal(bool_values, np.asarray([True, False], dtype=np.bool_))
    assert np.array_equal(bool_present, np.asarray([True, True], dtype=np.bool_))


def test_model_scalar_state_snapshot_refuses_oversized_blob_before_payload_read(tmp_path) -> None:
    store = FileSystemCAS(tmp_path)
    slot_id = "finance.reserve"
    registry = _build_scalar_stock_registry(store, (slot_id,))
    bound = bind_model_state(
        GlobalState.empty(n_agents=1, n_firms=1),
        store=store,
        selected_registry_bundle_ref=registry.bundle_ref,
        slot_ids=(slot_id,),
    )
    snapshot_ref = put_state_snapshot(store, state=bound)
    snapshot = load_model(store, snapshot_ref, StateSnapshot)
    blob_bytes = store.get_bytes(snapshot.state_ref)
    assert len(blob_bytes) > 1

    bounded_reader = _BoundedOnlySnapshotReader(
        store,
        bounded_only_refs={
            str(snapshot_ref.artifact_id),
            str(snapshot.model_scalar_state_layout_ref.artifact_id),
            str(snapshot.state_ref.artifact_id),
        },
    )
    bounded_reader._state_blob_id = str(snapshot.state_ref.artifact_id)
    with pytest.raises(
        SnapshotStateLayoutError,
        match="model_scalar_state_blob_size_limit_exceeded",
    ):
        load_bound_model_state_snapshot(
            bounded_reader,
            snapshot_ref=snapshot_ref,
            limits=BoundedModelStateSnapshotReadLimits(max_blob_bytes=len(blob_bytes) - 1),
        )
    assert bounded_reader.unbounded_selected_reads == []
    assert bounded_reader.blob_payload_bytes == 0


@pytest.mark.parametrize("version", ["2.1", "2.2"])
def test_pinned_default_snapshot_reopens_under_limits_without_inventing_lineage(
    tmp_path, version: str
) -> None:
    """Pin the default wrapper, preserving the version-specific blob binding."""
    from polisyos.core.artifacts import artifact_manifest_profile_sha256

    store = FileSystemCAS(tmp_path)
    expected = GlobalState.empty(n_agents=3, n_firms=2)
    ref = put_state_snapshot(store, state=expected)
    snapshot = load_model(store, ref, StateSnapshot)
    assert ref.manifest_profile_sha256 is None
    assert snapshot.state_ref.manifest_profile_sha256 is not None
    bare_ref = snapshot.state_ref.model_copy(update={"manifest_profile_sha256": None})
    bare_edges = [InputRef(artifact_id=bare_ref.artifact_id, role="state_blob")]
    bare_wrapper = store.put_json(
        snapshot.model_copy(
            update={
                "schema_version": version,
                "state_ref": bare_ref,
                "lineage_inputs": bare_edges,
            }
        ),
        PutOptions(
            kind="foundry.state_snapshot",
            media_type="application/json",
            schema=SchemaInfo(name="polisyos.core.StateSnapshot", version=version + ".0"),
            inputs=bare_edges,
        ),
    )
    if version == "2.1":
        ref = bare_wrapper
    else:
        assert (
            snapshot.lineage_inputs[-1].manifest_profile_sha256
            == snapshot.state_ref.manifest_profile_sha256
        )
        removed = _BoundedOnlySnapshotReader(
            store, bounded_only_refs={str(bare_wrapper.artifact_id), str(bare_ref.artifact_id)}
        )
        removed._state_blob_id = str(bare_ref.artifact_id)
        with pytest.raises(SnapshotStateLayoutError, match="selected_blob_ref_required"):
            load_state_snapshot(
                removed,
                snapshot_ref=bare_wrapper,
                limits=BoundedModelStateSnapshotReadLimits(),
                expected_default_profile_sha256=artifact_manifest_profile_sha256(
                    store.get_manifest(bare_wrapper)
                ),
            )
        assert removed.blob_payload_bytes == 0
        assert removed.unbounded_selected_reads == []
    pin = artifact_manifest_profile_sha256(store.get_manifest(ref))
    payload = store.get_bytes(ref)
    reader = _BoundedOnlySnapshotReader(
        store, bounded_only_refs={str(ref.artifact_id), str(snapshot.state_ref.artifact_id)}
    )
    reader._state_blob_id = str(snapshot.state_ref.artifact_id)
    limits = BoundedModelStateSnapshotReadLimits()
    with pytest.raises(SnapshotStateLayoutError, match="requires_selected_ref"):
        load_state_snapshot(reader, snapshot_ref=ref, limits=limits)
    with pytest.raises(SnapshotStateLayoutError, match="default_binding_mismatch"):
        load_state_snapshot(
            reader, snapshot_ref=ref, limits=limits, expected_default_profile_sha256="f" * 64
        )
    with pytest.raises(SnapshotStateLayoutError, match="default_binding_invalid"):
        load_state_snapshot(
            reader,
            snapshot_ref=ref.model_copy(update={"manifest_profile_sha256": pin}),
            limits=limits,
            expected_default_profile_sha256=pin,
        )
    with pytest.raises(SnapshotStateLayoutError, match="blob_size_limit_exceeded"):
        load_state_snapshot(
            reader,
            snapshot_ref=ref,
            expected_default_profile_sha256=pin,
            limits=BoundedModelStateSnapshotReadLimits(max_blob_bytes=1),
        )
    assert reader.blob_payload_bytes == 0
    restored = load_state_snapshot(
        reader,
        snapshot_ref=ref,
        limits=limits,
        expected_default_profile_sha256=pin,
    )
    assert reader.unbounded_selected_reads == []
    assert reader.blob_payload_bytes == len(store.get_bytes(snapshot.state_ref))
    assert np.array_equal(restored.agents.agent_id, expected.agents.agent_id)
    assert store.get_bytes(ref) == payload


def test_selected_legacy_state_snapshot_is_bounded_before_global_state_materialization(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = FileSystemCAS(tmp_path)
    expected = GlobalState.empty(n_agents=3, n_firms=2)
    snapshot_ref = put_state_snapshot(store, state=expected, return_selected_profile=True)
    snapshot = load_model(store, snapshot_ref, StateSnapshot)
    assert snapshot.schema_version == "2.2"
    blob_bytes = store.get_bytes(snapshot.state_ref)
    selected_ids = {str(snapshot_ref.artifact_id), str(snapshot.state_ref.artifact_id)}
    with pytest.raises(SnapshotStateLayoutError, match="requires_selected_ref"):
        load_state_snapshot(
            store,
            snapshot_ref=snapshot_ref.artifact_id,
            limits=BoundedModelStateSnapshotReadLimits(),
        )

    bounded_reader = _BoundedOnlySnapshotReader(store, bounded_only_refs=selected_ids)
    bounded_reader._state_blob_id = str(snapshot.state_ref.artifact_id)
    restored = load_state_snapshot(
        bounded_reader,
        snapshot_ref=snapshot_ref,
        limits=BoundedModelStateSnapshotReadLimits(),
    )
    assert bounded_reader.unbounded_selected_reads == []
    assert bounded_reader.blob_payload_bytes == len(blob_bytes)
    assert np.array_equal(
        np.asarray(restored.agents.agent_id), np.asarray(expected.agents.agent_id)
    )
    assert np.array_equal(np.asarray(restored.firms.firm_id), np.asarray(expected.firms.firm_id))

    narrow_reader = _BoundedOnlySnapshotReader(store, bounded_only_refs=selected_ids)
    narrow_reader._state_blob_id = str(snapshot.state_ref.artifact_id)
    with pytest.raises(SnapshotStateLayoutError, match="blob_size_limit_exceeded"):
        load_state_snapshot(
            narrow_reader,
            snapshot_ref=snapshot_ref,
            limits=BoundedModelStateSnapshotReadLimits(max_blob_bytes=len(blob_bytes) - 1),
        )
    assert narrow_reader.unbounded_selected_reads == []
    assert narrow_reader.blob_payload_bytes == 0

    def reject_materialization(*_args, **_kwargs):
        raise AssertionError("unbounded_snapshot_reached_numpy_load")

    monkeypatch.setattr(snapshots_module.np, "load", reject_materialization)
    array_limited_reader = _BoundedOnlySnapshotReader(store, bounded_only_refs=selected_ids)
    array_limited_reader._state_blob_id = str(snapshot.state_ref.artifact_id)
    with pytest.raises(SnapshotStateLayoutError, match="npz_array_bounds_invalid"):
        load_state_snapshot(
            array_limited_reader,
            snapshot_ref=snapshot_ref,
            limits=BoundedModelStateSnapshotReadLimits(max_array_elements=1),
        )
    assert array_limited_reader.unbounded_selected_reads == []
    assert array_limited_reader.blob_payload_bytes == len(blob_bytes)


def test_model_scalar_state_snapshot_requires_bound_context_and_exact_snapshot_ref(
    tmp_path,
) -> None:
    store = FileSystemCAS(tmp_path)
    slot_id = "finance.reserve"
    registry = _build_scalar_stock_registry(store, (slot_id,))
    bound = bind_model_state(
        GlobalState.empty(n_agents=1, n_firms=1),
        store=store,
        selected_registry_bundle_ref=registry.bundle_ref,
        slot_ids=(slot_id,),
    )
    with pytest.raises(
        SnapshotStateLayoutError,
        match="model_scalar_state_snapshot_requires_bound_context",
    ):
        put_state_snapshot(store, state=bound.state)

    bound = write_model_scalar_state_slot(
        bound,
        slot_id=slot_id,
        value=np.float32(1.0),
        selected_registry_bundle_ref=registry.bundle_ref,
        selected_layout_sha256=bound.layout.layout_sha256,
    )
    snapshot_ref = put_state_snapshot(store, state=bound)
    with pytest.raises(
        SnapshotStateLayoutError,
        match="model_scalar_state_snapshot_requires_selected_ref",
    ):
        load_bound_model_state_snapshot(store, snapshot_ref=snapshot_ref.artifact_id)


def test_model_scalar_state_snapshot_writer_recomputes_layout_from_selected_registry(
    tmp_path,
) -> None:
    store = FileSystemCAS(tmp_path)
    slot_id = "finance.reserve"
    registry = _build_scalar_stock_registry(store, (slot_id,))
    bound = bind_model_state(
        GlobalState.empty(n_agents=1, n_firms=1),
        store=store,
        selected_registry_bundle_ref=registry.bundle_ref,
        slot_ids=(slot_id,),
    )
    original = bound.layout.slots[0]
    forged_slot = original.model_copy(update={"slot_spec_sha256": f"sha256:{'f' * 64}"})
    forged_slots = (forged_slot,)
    forged_layout = ModelScalarStateLayout(
        registry_bundle_ref=registry.bundle_ref,
        slots=forged_slots,
        layout_sha256=model_scalar_state_layout_digest(
            registry_bundle_ref=registry.bundle_ref,
            slots=forged_slots,
        ),
    )
    forged_bound = BoundModelState(state=bound.state, layout=forged_layout)

    with pytest.raises(
        SnapshotStateLayoutError,
        match="layout_registry_content_mismatch",
    ):
        put_state_snapshot(store, state=forged_bound)


def test_snapshot_flattens_named_mapping_values_deterministically() -> None:
    first = dict(
        _flatten_state(
            {
                "scenario": np.asarray([2.0, 4.0]),
                "baseline": np.asarray([1.0, 3.0]),
            }
        )
    )
    second = dict(
        _flatten_state(
            {
                "baseline": np.asarray([1.0, 3.0]),
                "scenario": np.asarray([2.0, 4.0]),
            }
        )
    )

    assert tuple(first) == ("baseline", "scenario")
    assert tuple(second) == tuple(first)
    assert np.array_equal(first["baseline"], second["baseline"])
    assert np.array_equal(first["scenario"], second["scenario"])


def test_sparse_method_input_snapshot_has_typed_layout_and_never_loads_as_global_state(
    tmp_path,
) -> None:
    store = FileSystemCAS(tmp_path)
    snapshot_ref = StateSnapshotRef.model_validate(
        put_state_snapshot(
            store,
            state={
                "baseline": np.asarray([1.0, 2.0]),
                "scenario": np.asarray([2.0, 4.0]),
            },
            step=0,
            return_selected_profile=True,
        ).model_dump(mode="python")
    )
    snapshot = load_model(store, snapshot_ref, StateSnapshot)

    assert snapshot.schema_version == StateSnapshot.METHOD_INPUT_SCHEMA_VERSION
    assert snapshot.layout == StateSnapshot.METHOD_INPUT_LAYOUT
    assert "layout" in snapshot.model_fields_set
    assert store.get_manifest(snapshot_ref).artifact_schema == SchemaInfo(
        name="polisyos.core.StateSnapshot",
        version=StateSnapshot.SCHEMA_MANIFEST_VERSION_BY_PAYLOAD_VERSION["2.3"],
    )
    missing_layout = snapshot.model_dump(mode="python")
    missing_layout.pop("layout")
    with pytest.raises(ValidationError):
        StateSnapshot.model_validate(missing_layout)
    wrong_version_layout = snapshot.model_dump(mode="python")
    wrong_version_layout["schema_version"] = "2.2"
    with pytest.raises(ValidationError):
        StateSnapshot.model_validate(wrong_version_layout)
    with pytest.raises(ValidationError):
        StateSnapshot.model_validate({**snapshot.model_dump(mode="python"), "layout": "unknown"})
    with pytest.raises(SnapshotStateLayoutError, match="layout is explicit"):
        load_state_snapshot(store, snapshot_ref=snapshot_ref)

    for layout_state in ("missing", "explicit-null"):
        payload = snapshot.model_dump(mode="json")
        if layout_state == "missing":
            payload.pop("layout")
        else:
            payload["layout"] = None
        unqualified_ref = store.put_json(
            payload,
            PutOptions(
                kind="foundry.state_snapshot",
                media_type="application/json",
                schema=SchemaInfo(name="polisyos.core.StateSnapshot", version="2.3.0"),
                inputs=snapshot.lineage_inputs,
            ),
            canon_spec=CanonSpec(exclude_none=False),
            return_selected_profile=True,
        )
        with pytest.raises(
            StateSnapshotInputReadRefusal,
            match="state_snapshot_payload_parse_failed",
        ):
            read_state_snapshot_inputs_bounded(
                store,
                snapshot_ref=StateSnapshotRef.model_validate(
                    unqualified_ref.model_dump(mode="python")
                ),
                slot_ids=("baseline", "scenario"),
                max_manifest_bytes=64 * 1024,
                max_snapshot_payload_bytes=256 * 1024,
                max_state_blob_bytes=1024 * 1024,
                max_entries=8,
                max_elements=32,
            )


def test_legacy_layoutless_2_2_mapping_is_not_admitted_as_method_input(tmp_path) -> None:
    """Legacy 2.2 data cannot self-identify as sparse method input."""
    store = FileSystemCAS(tmp_path)
    arrays = {
        "baseline": np.asarray([1.0, 2.0], dtype=np.float64),
        "scenario": np.asarray([2.0, 4.0], dtype=np.float64),
    }
    buffer = BytesIO()
    np.savez(buffer, **arrays)
    blob_bytes = buffer.getvalue()
    blob_ref = store.put_bytes(
        blob_bytes,
        PutOptions(kind="foundry.state_blob", media_type="application/x-npz"),
        return_selected_profile=True,
    )
    blob_edge = InputRef(
        artifact_id=blob_ref.artifact_id,
        role="state_blob",
        manifest_profile_sha256=blob_ref.manifest_profile_sha256,
    )
    legacy_snapshot = StateSnapshot(
        schema_version="2.2",
        state_ref=blob_ref,
        step=0,
        format_version="npz-v2",
        checksum_sha256=hashlib.sha256(blob_bytes).hexdigest(),
        entry_count=len(arrays),
        codec="numpy-npz",
        lineage_inputs=[blob_edge],
    )
    legacy_ref = store.put_json(
        legacy_snapshot,
        PutOptions(
            kind="foundry.state_snapshot",
            media_type="application/json",
            schema=SchemaInfo(name="polisyos.core.StateSnapshot", version="2.2.0"),
            inputs=[blob_edge],
        ),
        return_selected_profile=True,
    )

    with pytest.raises(
        StateSnapshotInputReadRefusal,
        match="state_snapshot_manifest_identity_mismatch",
    ):
        read_state_snapshot_inputs_bounded(
            store,
            snapshot_ref=StateSnapshotRef.model_validate(legacy_ref.model_dump(mode="python")),
            slot_ids=("baseline", "scenario"),
            max_manifest_bytes=64 * 1024,
            max_snapshot_payload_bytes=256 * 1024,
            max_state_blob_bytes=1024 * 1024,
            max_entries=8,
            max_elements=32,
        )


def test_state_snapshot_schema_registry_pins_historical_and_sparse_versions() -> None:
    assert dict(StateSnapshot.SCHEMA_MANIFEST_VERSION_BY_PAYLOAD_VERSION) == {
        "2.0": "1.0",
        "2.1": "2.1.0",
        "2.2": "2.2.0",
        "2.3": "2.3.0",
        "2.4": "2.4.0",
        "2.5": "2.5.0",
    }
    assert StateSnapshot.METHOD_INPUT_SCHEMA_VERSION == "2.3"
    assert StateSnapshot.METHOD_INPUT_LAYOUT == "method_input_slots"
    assert StateSnapshot.MODEL_SCALAR_STATE_SCHEMA_VERSION == "2.4"
    assert StateSnapshot.MODEL_SCALAR_STATE_LAYOUT == "model_scalar_state_slots"
    assert StateSnapshot.MODEL_STATE_SCHEMA_VERSION == "2.5"
    assert StateSnapshot.MODEL_STATE_LAYOUT == "model_state_slots"


def test_valid_legacy_global_state_uses_cpu_fallback_when_jax_discovery_fails(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = FileSystemCAS(tmp_path)
    expected_state = GlobalState.empty(n_agents=1, n_firms=1)
    snapshot_ref = put_state_snapshot(store, state=expected_state, step=3)
    discovered_backends: list[object] = []

    def unavailable_devices(*args: object, **_kwargs: object) -> list[object]:
        discovered_backends.extend(args)
        raise ValueError("simulated JAX backend discovery failure")

    monkeypatch.setattr(snapshots_module.jax, "devices", unavailable_devices)

    restored = load_state_snapshot(store, snapshot_ref=snapshot_ref)

    assert discovered_backends == ["cpu"]
    assert int(np.asarray(restored.step)) == int(np.asarray(expected_state.step))


def _write_legacy_seed_npz_with_unknown_field(tmp_path, field_path: str):
    state = GlobalState.empty(n_agents=1, n_firms=1)
    flat = dict(_flatten_state(state))
    flat[field_path] = np.asarray([17], dtype=np.int64)
    path = tmp_path / "legacy_seed_with_unknown_field.npz"
    np.savez(path, **flat)
    return path


@pytest.mark.parametrize("unknown_path", ["unknown_root", "agents.unknown_nested"])
def test_seed_global_state_rejects_unknown_fields_before_jax_fallback(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
    unknown_path: str,
) -> None:
    path = _write_legacy_seed_npz_with_unknown_field(tmp_path, unknown_path)
    device_discovery_calls: list[object] = []

    def unavailable_devices(*args: object, **_kwargs: object) -> list[object]:
        device_discovery_calls.extend(args)
        raise ValueError("simulated JAX backend discovery failure")

    monkeypatch.setattr(snapshots_module.jax, "devices", unavailable_devices)
    with pytest.raises(SnapshotStateLayoutError, match="incompatible with canonical GlobalState"):
        import_seed_state_npz(path)
    assert device_discovery_calls == []


@pytest.mark.parametrize("unknown_path", ["unknown_root", "agents.unknown_nested"])
def test_seed_layout_guard_removal_probe_accepts_unknown_fields(
    tmp_path,
    unknown_path: str,
) -> None:
    path = _write_legacy_seed_npz_with_unknown_field(tmp_path, unknown_path)
    mutant_importer = _import_seed_state_without_legacy_layout_guard()

    restored = mutant_importer(path)

    assert isinstance(restored, GlobalState)


def test_valid_seed_global_state_uses_cpu_fallback_when_jax_discovery_fails(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    expected_state = GlobalState.empty(n_agents=1, n_firms=1)
    path = export_seed_state_npz(expected_state, tmp_path / "valid_seed.npz")
    device_discovery_calls: list[object] = []

    def unavailable_devices(*args: object, **_kwargs: object) -> list[object]:
        device_discovery_calls.extend(args)
        raise ValueError("simulated JAX backend discovery failure")

    monkeypatch.setattr(snapshots_module.jax, "devices", unavailable_devices)

    restored = import_seed_state_npz(path)

    assert device_discovery_calls == ["cpu"]
    assert int(np.asarray(restored.step)) == int(np.asarray(expected_state.step))


@pytest.mark.parametrize("unknown_path", ["unknown_root", "agents.unknown_nested"])
def test_legacy_global_state_snapshot_rejects_unknown_fields_before_jax_fallback(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
    unknown_path: str,
) -> None:
    store, snapshot_ref = _put_legacy_snapshot_with_unknown_field(tmp_path, unknown_path)
    device_discovery_calls: list[object] = []

    def unavailable_devices(*args: object, **_kwargs: object) -> list[object]:
        device_discovery_calls.extend(args)
        raise ValueError("simulated JAX backend discovery failure")

    monkeypatch.setattr(snapshots_module.jax, "devices", unavailable_devices)
    with pytest.raises(SnapshotStateLayoutError, match="incompatible with canonical GlobalState"):
        load_state_snapshot(store, snapshot_ref=snapshot_ref)
    assert device_discovery_calls == []


@pytest.mark.parametrize("unknown_path", ["unknown_root", "agents.unknown_nested"])
def test_legacy_layout_guard_removal_probe_accepts_unknown_fields(
    tmp_path,
    unknown_path: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Removing only the call leaves its helper but makes the bad payload loadable."""
    store, snapshot_ref = _put_legacy_snapshot_with_unknown_field(tmp_path, unknown_path)
    mutant_payload_loader = _without_legacy_global_state_layout_validation(
        snapshots_module._load_global_state_payload
    )
    monkeypatch.setattr(snapshots_module, "_load_global_state_payload", mutant_payload_loader)

    restored = load_state_snapshot(store, snapshot_ref=snapshot_ref)

    assert isinstance(restored, GlobalState)


def test_state_snapshot_payload_without_version_keeps_historical_2_1_default() -> None:
    """An omitted version remains interpreted through the historical 2.1 contract."""
    state_ref = ArtifactRef(
        artifact_id=ArtifactID.from_sha256_hex("c" * 64),
        kind="foundry.state_blob",
        media_type="application/x-npz",
    )

    snapshot = StateSnapshot.model_validate({"state_ref": state_ref.model_dump(mode="json")})

    assert snapshot.schema_version == "2.1"
    assert snapshot.lineage_inputs is None


def test_tenant_scoped_snapshot_creation_accepts_absent_blob(tmp_path) -> None:
    """A missing deterministic blob falls through before ownership lookup."""
    store = FileSystemCAS(
        tmp_path / "cas",
        tenant_id="tenant-a",
        cell_id="cell-a",
    )

    snapshot_ref = put_state_snapshot(
        store,
        state=GlobalState.empty(n_agents=1, n_firms=1),
        step=0,
    )

    snapshot = load_model(store, snapshot_ref, StateSnapshot)
    blob_path, manifest_path = store._paths(snapshot.state_ref.artifact_id)
    assert blob_path.is_file()
    assert manifest_path.is_file()


def test_guarded_tenant_scoped_snapshot_put_claims_new_blob_and_denies_foreign_read(
    tmp_path,
) -> None:
    """A guarded CAS can write under its tenant and refuses a foreign reader."""
    raw_store = FileSystemCAS(tmp_path / "cas").with_ambient_ownership_enforcement()
    store = guard_runtime_cas(raw_store)
    state = GlobalState.empty(n_agents=1, n_firms=1)

    try:
        with tenant_scope(None, tenant_id="tenant-a", cell_id="cell-a"):
            snapshot_ref = put_state_snapshot(store, state=state, step=0)
            snapshot = load_model(store, snapshot_ref, StateSnapshot)
            state_blob_id = snapshot.state_ref.artifact_id
            assert store.has(snapshot_ref.artifact_id)
            assert store.has(state_blob_id)
            assert store.get_bytes(state_blob_id)

        with tenant_scope(None, tenant_id="tenant-b", cell_id="cell-b"):
            with pytest.raises(ArtifactOwnershipError):
                store.get_bytes(snapshot_ref.artifact_id)
            with pytest.raises(ArtifactOwnershipError):
                store.get_bytes(state_blob_id)
    finally:
        store.close()


def test_tenant_scoped_snapshot_deduplicates_foreign_owned_blob_through_exact_view(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An explicit re-put claims a compatible shared blob after read denial."""
    cas_root = tmp_path / "cas"
    state = GlobalState.empty(n_agents=1, n_firms=1)
    foreign_store = FileSystemCAS(cas_root, tenant_id="tenant-b", cell_id="cell-b")
    foreign_snapshot_ref = put_state_snapshot(foreign_store, state=state, step=0)
    foreign_snapshot = load_model(foreign_store, foreign_snapshot_ref, StateSnapshot)
    foreign_blob_id = foreign_snapshot.state_ref.artifact_id

    tenant_store = FileSystemCAS(cas_root, tenant_id="tenant-a", cell_id="cell-a")
    with pytest.raises(ArtifactOwnershipError):
        tenant_store.get_bytes(foreign_blob_id)

    guarded_tenant_store = guard_runtime_cas(tenant_store)
    try:
        tenant_snapshot_ref = put_state_snapshot(guarded_tenant_store, state=state, step=0)
        tenant_snapshot = load_model(guarded_tenant_store, tenant_snapshot_ref, StateSnapshot)
        expected_blob_input = InputRef(
            artifact_id=foreign_blob_id,
            role="state_blob",
            manifest_profile_sha256=tenant_snapshot.state_ref.manifest_profile_sha256,
        )
        wrapper_manifest = guarded_tenant_store.get_manifest(tenant_snapshot_ref)

        assert tenant_snapshot.state_ref.artifact_id == foreign_blob_id
        assert tenant_snapshot.state_ref.manifest_profile_sha256 is not None
        assert tenant_snapshot.lineage_inputs is not None
        assert tenant_snapshot.lineage_inputs[-1] == expected_blob_input
        assert wrapper_manifest.inputs[-1] == expected_blob_input
        assert guarded_tenant_store.has(tenant_snapshot.state_ref)
        assert guarded_tenant_store.get_bytes(tenant_snapshot.state_ref) == (
            foreign_store.get_bytes(foreign_blob_id)
        )
        assert foreign_store.has(foreign_blob_id)
        restored = load_state_snapshot(
            guarded_tenant_store,
            snapshot_ref=tenant_snapshot_ref,
        )
        assert int(np.asarray(restored.step)) == int(np.asarray(state.step))

        original_ref_to_input = snapshots_module.artifact_input_ref

        def _drop_selected_view(ref: ArtifactRef, *, role: str) -> InputRef:
            edge = original_ref_to_input(ref, role=role)
            if role != "state_blob":
                return edge
            assert ref.manifest_profile_sha256 is not None
            return InputRef(artifact_id=edge.artifact_id, role=edge.role)

        monkeypatch.setattr(snapshots_module, "artifact_input_ref", _drop_selected_view)
        with pytest.raises(ArtifactOwnershipError):
            put_state_snapshot(guarded_tenant_store, state=state, step=1)
    finally:
        guarded_tenant_store.close()


def test_state_blob_is_content_only_while_wrapper_preserves_lineage(tmp_path) -> None:
    store = FileSystemCAS(tmp_path)
    state = GlobalState.empty(n_agents=1, n_firms=1)
    first_inputs = [
        InputRef(artifact_id=ArtifactID.from_sha256_hex("a" * 64), role="base_state"),
        InputRef(artifact_id=ArtifactID.from_sha256_hex("b" * 64), role="state_delta"),
    ]
    second_inputs = [
        InputRef(artifact_id=ArtifactID.from_sha256_hex("c" * 64), role="base_state"),
        InputRef(artifact_id=ArtifactID.from_sha256_hex("d" * 64), role="state_delta"),
    ]

    first_ref = put_state_snapshot(store, state=state, step=1, inputs=first_inputs)
    second_ref = put_state_snapshot(store, state=state, step=2, inputs=second_inputs)

    first_snapshot = load_model(store, first_ref, StateSnapshot)
    second_snapshot = load_model(store, second_ref, StateSnapshot)
    blob_manifest = store.get_manifest(first_snapshot.state_ref.artifact_id)
    first_manifest = store.get_manifest(first_ref.artifact_id)
    second_manifest = store.get_manifest(second_ref.artifact_id)

    assert first_snapshot.state_ref.artifact_id == second_snapshot.state_ref.artifact_id
    assert blob_manifest.kind == "foundry.state_blob"
    assert blob_manifest.inputs == []
    assert {item.role for item in first_manifest.inputs} == {
        "base_state",
        "state_delta",
        "state_blob",
    }
    assert {item.role for item in second_manifest.inputs} == {
        "base_state",
        "state_delta",
        "state_blob",
    }
    assert first_manifest.inputs[:2] != second_manifest.inputs[:2]
    assert first_snapshot.lineage_inputs == first_manifest.inputs
    assert second_snapshot.lineage_inputs == second_manifest.inputs


def test_state_snapshot_wrapper_identity_includes_ordered_lineage(tmp_path) -> None:
    store = FileSystemCAS(tmp_path)
    state = GlobalState.empty(n_agents=1, n_firms=1)
    first_inputs = [
        InputRef(artifact_id=ArtifactID.from_sha256_hex("1" * 64), role="base_state"),
        InputRef(artifact_id=ArtifactID.from_sha256_hex("2" * 64), role="state_delta"),
    ]
    second_inputs = list(reversed(first_inputs))

    first_ref = put_state_snapshot(store, state=state, step=5, inputs=first_inputs)
    second_ref = put_state_snapshot(store, state=state, step=5, inputs=second_inputs)

    first_snapshot = load_model(store, first_ref, StateSnapshot)
    second_snapshot = load_model(store, second_ref, StateSnapshot)
    first_manifest = store.get_manifest(first_ref.artifact_id)
    second_manifest = store.get_manifest(second_ref.artifact_id)
    assert first_snapshot.state_ref.manifest_profile_sha256 is not None
    assert (
        first_snapshot.state_ref.manifest_profile_sha256
        == second_snapshot.state_ref.manifest_profile_sha256
    )
    expected_first_lineage = [
        *first_inputs,
        InputRef(
            artifact_id=first_snapshot.state_ref.artifact_id,
            role="state_blob",
            manifest_profile_sha256=first_snapshot.state_ref.manifest_profile_sha256,
        ),
    ]
    expected_second_lineage = [
        *second_inputs,
        InputRef(
            artifact_id=second_snapshot.state_ref.artifact_id,
            role="state_blob",
            manifest_profile_sha256=second_snapshot.state_ref.manifest_profile_sha256,
        ),
    ]

    assert first_ref.artifact_id != second_ref.artifact_id
    assert first_snapshot.state_ref.artifact_id == second_snapshot.state_ref.artifact_id
    assert first_snapshot.lineage_inputs == expected_first_lineage
    assert second_snapshot.lineage_inputs == expected_second_lineage
    assert first_manifest.inputs == expected_first_lineage
    assert second_manifest.inputs == expected_second_lineage
    assert store.get_manifest(first_snapshot.state_ref.artifact_id).inputs == []


def test_state_snapshot_reuses_identical_ordered_lineage(tmp_path) -> None:
    store = FileSystemCAS(tmp_path)
    state = GlobalState.empty(n_agents=1, n_firms=1)
    inputs = [
        InputRef(artifact_id=ArtifactID.from_sha256_hex("5" * 64), role="base_state"),
        InputRef(artifact_id=ArtifactID.from_sha256_hex("6" * 64), role="state_delta"),
    ]

    first_ref = put_state_snapshot(store, state=state, step=6, inputs=inputs)
    first_manifest_bytes = store.get_manifest_bytes(first_ref.artifact_id)
    second_ref = put_state_snapshot(store, state=state, step=6, inputs=inputs)

    assert second_ref.artifact_id == first_ref.artifact_id
    assert store.get_manifest_bytes(second_ref.artifact_id) == first_manifest_bytes


def test_state_snapshot_2_2_readback_rejects_manifest_lineage_mismatch(tmp_path) -> None:
    store = FileSystemCAS(tmp_path)
    state = GlobalState.empty(n_agents=1, n_firms=1)
    inputs = [
        InputRef(artifact_id=ArtifactID.from_sha256_hex("7" * 64), role="base_state"),
    ]
    snapshot_ref = put_state_snapshot(store, state=state, step=7, inputs=inputs)
    manifest = store.get_manifest(snapshot_ref)
    assert manifest.canon is not None
    selected_manifest_ref = store.put_bytes(
        store.get_bytes(snapshot_ref),
        PutOptions(
            kind=manifest.kind,
            media_type=manifest.media_type,
            schema=manifest.artifact_schema,
            inputs=[
                InputRef(
                    artifact_id=ArtifactID.from_sha256_hex("8" * 64),
                    role="different_context",
                ),
                *manifest.inputs[1:],
            ],
            canon=manifest.canon,
        ),
        return_selected_profile=True,
    )
    assert selected_manifest_ref.artifact_id == snapshot_ref.artifact_id
    assert selected_manifest_ref.manifest_profile_sha256 != snapshot_ref.manifest_profile_sha256

    with pytest.raises(ValueError, match="lineage.*manifest"):
        load_state_snapshot(store, snapshot_ref=selected_manifest_ref)


def test_state_snapshot_2_2_readback_rejects_manifest_schema_mismatch(tmp_path) -> None:
    store = FileSystemCAS(tmp_path)
    state = GlobalState.empty(n_agents=1, n_firms=1)
    snapshot_ref = put_state_snapshot(store, state=state, step=7)
    manifest = store.get_manifest(snapshot_ref)
    assert manifest.canon is not None
    selected_manifest_ref = store.put_bytes(
        store.get_bytes(snapshot_ref),
        PutOptions(
            kind=manifest.kind,
            media_type=manifest.media_type,
            schema=SchemaInfo(name="polisyos.core.StateSnapshot", version="2.0.0"),
            inputs=manifest.inputs,
            canon=manifest.canon,
        ),
        return_selected_profile=True,
    )
    assert selected_manifest_ref.artifact_id == snapshot_ref.artifact_id
    assert selected_manifest_ref.manifest_profile_sha256 != snapshot_ref.manifest_profile_sha256

    with pytest.raises(ValueError, match="manifest schema"):
        load_state_snapshot(store, snapshot_ref=selected_manifest_ref)


def test_legacy_state_snapshot_2_0_without_lineage_remains_readable(tmp_path) -> None:
    store = FileSystemCAS(tmp_path)
    state = GlobalState.empty(n_agents=1, n_firms=1)
    source_ref = put_state_snapshot(store, state=state, step=0)
    source_snapshot = load_model(store, source_ref, StateSnapshot)
    legacy_inputs = [
        InputRef(artifact_id=ArtifactID.from_sha256_hex("9" * 64), role="legacy_context"),
        InputRef(artifact_id=source_snapshot.state_ref.artifact_id, role="state_blob"),
    ]
    legacy_snapshot = StateSnapshot(
        schema_version="2.0",
        state_ref=source_snapshot.state_ref,
        step=source_snapshot.step,
        format_version=source_snapshot.format_version,
        checksum_sha256=source_snapshot.checksum_sha256,
        entry_count=source_snapshot.entry_count,
        codec=source_snapshot.codec,
        notes=source_snapshot.notes,
    )
    legacy_ref = store.put_json(
        legacy_snapshot,
        PutOptions(
            kind="foundry.state_snapshot",
            media_type="application/json",
            schema=SchemaInfo(name="polisyos.core.StateSnapshot", version="2.0.0"),
            inputs=legacy_inputs,
        ),
    )
    prior_manifest_bytes = store.get_manifest_bytes(legacy_ref.artifact_id)

    restored = load_state_snapshot(store, snapshot_ref=legacy_ref)
    persisted_legacy = load_model(store, legacy_ref, StateSnapshot)

    assert legacy_snapshot.lineage_inputs is None
    assert persisted_legacy.schema_version == "2.0"
    assert persisted_legacy.lineage_inputs is None
    assert b"lineage_inputs" not in store.get_bytes(legacy_ref.artifact_id)
    assert int(np.asarray(restored.step)) == int(np.asarray(state.step))
    assert store.get_manifest_bytes(legacy_ref.artifact_id) == prior_manifest_bytes


def test_state_snapshot_2_1_selected_state_ref_replays_legacy_bare_edge_without_rewrite(
    tmp_path,
) -> None:
    """Historical 2.1 selector metadata never upgrades its bare lineage edge."""
    store = FileSystemCAS(tmp_path)
    state = GlobalState.empty(n_agents=1, n_firms=1)
    source_ref = put_state_snapshot(store, state=state, step=4)
    source_snapshot = load_model(store, source_ref, StateSnapshot)
    blob_bytes = store.get_bytes(source_snapshot.state_ref.artifact_id)
    default_manifest_bytes = store.get_manifest_bytes(source_snapshot.state_ref.artifact_id)
    selected_state_ref = store.put_bytes(
        blob_bytes,
        PutOptions(
            kind="foundry.state_blob",
            media_type="application/x-npz",
            inputs=[
                InputRef(
                    artifact_id=ArtifactID.from_sha256_hex("a" * 64),
                    role="historical_context",
                )
            ],
        ),
    )
    assert selected_state_ref.manifest_profile_sha256 is not None
    historical_edge = InputRef(artifact_id=selected_state_ref.artifact_id, role="state_blob")
    historical_snapshot = StateSnapshot(
        schema_version="2.1",
        state_ref=selected_state_ref,
        step=source_snapshot.step,
        format_version=source_snapshot.format_version,
        checksum_sha256=source_snapshot.checksum_sha256,
        entry_count=source_snapshot.entry_count,
        codec=source_snapshot.codec,
        lineage_inputs=[historical_edge],
        notes=source_snapshot.notes,
    )
    historical_ref = store.put_json(
        historical_snapshot,
        PutOptions(
            kind="foundry.state_snapshot",
            media_type="application/json",
            schema=SchemaInfo(name="polisyos.core.StateSnapshot", version="2.1.0"),
            inputs=[historical_edge],
        ),
    )
    historical_payload_bytes = store.get_bytes(historical_ref.artifact_id)
    historical_manifest_bytes = store.get_manifest_bytes(historical_ref.artifact_id)

    from polisyos.core.artifacts import artifact_manifest_profile_sha256

    with pytest.raises(SnapshotStateLayoutError, match="default_blob_selector_invalid"):
        load_state_snapshot(
            store,
            snapshot_ref=historical_ref,
            limits=BoundedModelStateSnapshotReadLimits(),
            expected_default_profile_sha256=artifact_manifest_profile_sha256(
                store.get_manifest(historical_ref)
            ),
        )
    restored = load_state_snapshot(store, snapshot_ref=historical_ref)

    replayed = load_model(store, historical_ref, StateSnapshot)
    assert replayed.schema_version == "2.1"
    assert replayed.state_ref.manifest_profile_sha256 == (
        selected_state_ref.manifest_profile_sha256
    )
    assert replayed.lineage_inputs == [historical_edge]
    assert store.get_bytes(replayed.state_ref.artifact_id) == blob_bytes
    assert int(np.asarray(restored.step)) == int(np.asarray(state.step))
    assert store.get_bytes(historical_ref.artifact_id) == historical_payload_bytes
    assert store.get_manifest_bytes(historical_ref.artifact_id) == historical_manifest_bytes
    assert store.get_manifest_bytes(replayed.state_ref.artifact_id) == default_manifest_bytes


def test_state_snapshot_2_1_readback_requires_lineage_payload(tmp_path) -> None:
    store = FileSystemCAS(tmp_path)
    state = GlobalState.empty(n_agents=1, n_firms=1)
    source_ref = put_state_snapshot(store, state=state, step=0)
    source_snapshot = load_model(store, source_ref, StateSnapshot)
    state_blob_input = InputRef(
        artifact_id=source_snapshot.state_ref.artifact_id, role="state_blob"
    )
    incomplete_snapshot = StateSnapshot(
        schema_version="2.1",
        state_ref=source_snapshot.state_ref,
        step=source_snapshot.step,
        format_version=source_snapshot.format_version,
        checksum_sha256=source_snapshot.checksum_sha256,
        entry_count=source_snapshot.entry_count,
        codec=source_snapshot.codec,
        notes=source_snapshot.notes,
    )
    incomplete_ref = store.put_json(
        incomplete_snapshot,
        PutOptions(
            kind="foundry.state_snapshot",
            media_type="application/json",
            schema=SchemaInfo(name="polisyos.core.StateSnapshot", version="2.1.0"),
            inputs=[state_blob_input],
        ),
    )

    with pytest.raises(ValueError, match="lineage_inputs"):
        load_state_snapshot(store, snapshot_ref=incomplete_ref)


@pytest.mark.parametrize("schema_version", ["2.6", "9.9"])
def test_unknown_state_snapshot_schema_fails_closed_before_lineage_bypass(
    tmp_path, schema_version: str
) -> None:
    store = FileSystemCAS(tmp_path)
    state = GlobalState.empty(n_agents=1, n_firms=1)
    source_ref = put_state_snapshot(store, state=state, step=0)
    source_snapshot = load_model(store, source_ref, StateSnapshot)
    state_blob_input = InputRef(
        artifact_id=source_snapshot.state_ref.artifact_id,
        role="state_blob",
    )
    unknown_snapshot = StateSnapshot(
        schema_version=schema_version,
        state_ref=source_snapshot.state_ref,
        step=source_snapshot.step,
        format_version=source_snapshot.format_version,
        checksum_sha256=source_snapshot.checksum_sha256,
        entry_count=source_snapshot.entry_count,
        codec=source_snapshot.codec,
        lineage_inputs=[state_blob_input],
        notes=source_snapshot.notes,
    )
    unknown_ref = store.put_json(
        unknown_snapshot,
        PutOptions(
            kind="foundry.state_snapshot",
            media_type="application/json",
            schema=SchemaInfo(name="polisyos.core.StateSnapshot", version=f"{schema_version}.0"),
            inputs=[state_blob_input],
        ),
    )

    with pytest.raises(ValueError, match="Unsupported StateSnapshot schema_version"):
        load_state_snapshot(store, snapshot_ref=unknown_ref)


def test_legacy_state_blob_gets_content_only_view_and_preserves_default_lineage(tmp_path) -> None:
    state = GlobalState.empty(n_agents=1, n_firms=1)
    store, legacy_ref, legacy_inputs = _seed_legacy_state_blob(tmp_path, state)
    prior_manifest_bytes = store.get_manifest_bytes(legacy_ref.artifact_id)
    contextual_inputs = [
        InputRef(artifact_id=ArtifactID.from_sha256_hex("1" * 64), role="input.data_snapshot_ref"),
        InputRef(
            artifact_id=ArtifactID.from_sha256_hex("2" * 64),
            role="input.registry_bundle_ref",
        ),
    ]

    snapshot_ref = put_state_snapshot(
        store,
        state=state,
        step=3,
        inputs=contextual_inputs,
    )

    snapshot = load_model(store, snapshot_ref, StateSnapshot)
    default_blob_manifest = store.get_manifest(legacy_ref.artifact_id)
    selected_blob_manifest = store.get_manifest(snapshot.state_ref)
    wrapper_manifest = store.get_manifest(snapshot_ref)
    expected_blob_input = InputRef(
        artifact_id=legacy_ref.artifact_id,
        role="state_blob",
        manifest_profile_sha256=snapshot.state_ref.manifest_profile_sha256,
    )

    assert snapshot.state_ref.artifact_id == legacy_ref.artifact_id
    assert snapshot.state_ref.manifest_profile_sha256 is not None
    assert store.get_manifest_bytes(legacy_ref.artifact_id) == prior_manifest_bytes
    assert default_blob_manifest.inputs == legacy_inputs
    assert selected_blob_manifest.inputs == []
    assert selected_blob_manifest.kind == "foundry.state_blob"
    assert selected_blob_manifest.media_type == "application/x-npz"
    assert wrapper_manifest.inputs[:2] == contextual_inputs
    assert wrapper_manifest.inputs[-1] == expected_blob_input
    assert snapshot.lineage_inputs == wrapper_manifest.inputs
    restored = load_state_snapshot(store, snapshot_ref=snapshot_ref)
    assert int(np.asarray(restored.step)) == int(np.asarray(state.step))


def test_legacy_state_blob_profile_mismatch_gets_tenant_owned_view(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    state = GlobalState.empty(n_agents=1, n_firms=1)
    canonical_source = FileSystemCAS(tmp_path / "canonical-source")
    source_snapshot_ref = put_state_snapshot(canonical_source, state=state)
    source_snapshot = load_model(canonical_source, source_snapshot_ref, StateSnapshot)
    blob_bytes = canonical_source.get_bytes(source_snapshot.state_ref.artifact_id)

    cas_root = tmp_path / "legacy-target"
    foreign_store = FileSystemCAS(cas_root, tenant_id="tenant-b", cell_id="cell-b")
    foreign_input_ref = foreign_store.put_bytes(
        b"foreign legacy input",
        PutOptions(kind="foundry.legacy_input", media_type="application/octet-stream"),
    )
    foreign_blob_ref = foreign_store.put_bytes(
        blob_bytes,
        PutOptions(
            kind="foundry.state_blob",
            media_type="application/x-legacy-npz",
            inputs=[
                InputRef(
                    artifact_id=foreign_input_ref.artifact_id,
                    role="base_state",
                )
            ],
        ),
    )
    tenant_store = FileSystemCAS(cas_root, tenant_id="tenant-a", cell_id="cell-a")
    foreign_manifest = foreign_store.get_manifest(foreign_blob_ref)
    foreign_profile = ManifestLifecycle.profile_sha256(foreign_manifest)
    prior_foreign_manifest_bytes = foreign_store.get_manifest_bytes(foreign_blob_ref.artifact_id)
    foreign_default_manifest_path = foreign_store._paths(foreign_blob_ref.artifact_id)[1]
    prewrite_foreign_manifest_reads: list[Any] = []
    write_started = False
    original_manifest_read = tenant_store._manifests.read
    original_put_bytes = tenant_store.put_bytes
    observed_has_refs: list[ArtifactRef | ArtifactID | str] = []
    original_has = tenant_store.has

    def _record_manifest_read(path: Any) -> Any:
        if not write_started and path == foreign_default_manifest_path:
            prewrite_foreign_manifest_reads.append(path)
        return original_manifest_read(path)

    def _record_put_bytes(
        data: bytes,
        options: PutOptions,
        *,
        return_selected_profile: bool = False,
    ) -> ArtifactRef:
        nonlocal write_started
        write_started = True
        return original_put_bytes(
            data,
            options,
            return_selected_profile=return_selected_profile,
        )

    def _record_has(ref: ArtifactRef | ArtifactID | str) -> bool:
        observed_has_refs.append(ref)
        return original_has(ref)

    monkeypatch.setattr(tenant_store._manifests, "read", _record_manifest_read)
    monkeypatch.setattr(tenant_store, "put_bytes", _record_put_bytes)
    monkeypatch.setattr(tenant_store, "has", _record_has)
    with pytest.raises(ArtifactOwnershipError):
        tenant_store.get_bytes(foreign_blob_ref.artifact_id)

    snapshot_ref = put_state_snapshot(tenant_store, state=state, step=3)
    snapshot = load_model(tenant_store, snapshot_ref, StateSnapshot)
    expected_blob_input = InputRef(
        artifact_id=foreign_blob_ref.artifact_id,
        role="state_blob",
        manifest_profile_sha256=snapshot.state_ref.manifest_profile_sha256,
    )
    selected_blob_manifest = tenant_store.get_manifest(snapshot.state_ref)
    wrapper_manifest = tenant_store.get_manifest(snapshot_ref)

    assert not prewrite_foreign_manifest_reads
    assert not any(ref == foreign_blob_ref.artifact_id for ref in observed_has_refs)
    assert snapshot.state_ref.artifact_id == foreign_blob_ref.artifact_id
    assert snapshot.state_ref.manifest_profile_sha256 is not None
    assert tenant_store.has(snapshot.state_ref)
    assert selected_blob_manifest.kind == "foundry.state_blob"
    assert selected_blob_manifest.media_type == "application/x-npz"
    assert selected_blob_manifest.inputs == []
    assert wrapper_manifest.inputs[-1] == expected_blob_input
    assert snapshot.lineage_inputs is not None
    assert snapshot.lineage_inputs[-1] == expected_blob_input
    assert tenant_store.get_bytes(snapshot.state_ref) == blob_bytes
    assert (
        tenant_store.has_manifest_view(
            foreign_blob_ref.artifact_id,
            foreign_profile,
        )
        is False
    )
    assert foreign_store.has_manifest_view(
        foreign_blob_ref.artifact_id,
        foreign_profile,
    )
    assert foreign_store.get_manifest_bytes(foreign_blob_ref.artifact_id) == (
        prior_foreign_manifest_bytes
    )
    assert foreign_store.get_manifest(foreign_blob_ref).media_type == "application/x-legacy-npz"
    assert foreign_store.get_bytes(foreign_blob_ref) == blob_bytes
    restored = load_state_snapshot(tenant_store, snapshot_ref=snapshot_ref)
    assert int(np.asarray(restored.step)) == int(np.asarray(state.step))


def test_corrupt_legacy_state_blob_fails_closed(tmp_path) -> None:
    state = GlobalState.empty(n_agents=1, n_firms=1)
    store, legacy_ref, _legacy_inputs = _seed_legacy_state_blob(tmp_path, state)
    blob_path, _manifest_path = store._paths(legacy_ref.artifact_id)
    blob_path.write_bytes(b"corrupt legacy state blob")

    with pytest.raises(ArtifactIntegrityError, match="Blob sha256 mismatch"):
        put_state_snapshot(store, state=state, step=3)


def test_load_state_snapshot_rejects_corrupt_blob_checksum(tmp_path) -> None:
    store = FileSystemCAS(tmp_path)
    state = GlobalState.empty(n_agents=2, n_firms=1)
    snapshot_ref = put_state_snapshot(store, state=state, step=0)
    snapshot = load_model(store, snapshot_ref, StateSnapshot)

    blob_path, _manifest_path = store._paths(snapshot.state_ref.artifact_id)
    blob_path.write_bytes(b"not a valid snapshot blob")

    with pytest.raises(ValueError, match="Snapshot checksum mismatch"):
        load_state_snapshot(store, snapshot_ref=snapshot_ref)


def test_put_state_snapshot_does_not_publish_snapshot_when_blob_not_visible(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = FileSystemCAS(tmp_path)
    monkeypatch.setattr(store, "has", lambda _artifact_id: False)

    with pytest.raises(ValueError, match="not fully persisted"):
        put_state_snapshot(store, state=GlobalState.empty(n_agents=1, n_firms=1), step=0)

    persisted_kinds = [
        store.get_manifest(artifact_id).kind for artifact_id in store.iter_artifact_ids()
    ]
    assert "foundry.state_snapshot" not in persisted_kinds


def test_flatten_state_iterative_codec_handles_scalar_values() -> None:
    flat = dict(_flatten_state(_ScalarState(step=7, ratio=0.25, active=True)))

    assert flat["step"].shape == ()
    assert flat["ratio"].shape == ()
    assert flat["active"].shape == ()

    restored = _build_dataclass(_ScalarState, _nest_state(flat))

    assert int(np.asarray(restored.step)) == 7
    assert float(np.asarray(restored.ratio)) == pytest.approx(0.25)
    assert bool(np.asarray(restored.active)) is True


def test_flatten_state_supports_root_named_numeric_input_mappings() -> None:
    baseline = np.asarray([1.0, 2.0], dtype=np.float64)
    scenario = np.asarray([2.0, 1.0], dtype=np.float64)

    flat = dict(_flatten_state({"baseline": baseline, "scenario": scenario}))

    assert set(flat) == {"baseline", "scenario"}
    assert np.array_equal(flat["baseline"], baseline)
    assert np.array_equal(flat["scenario"], scenario)


def test_snapshot_helpers_fail_closed_on_invalid_shapes_and_types() -> None:
    with pytest.raises(ValueError, match="unnamed scalar root"):
        dict(_flatten_state(1))

    with pytest.raises(ValueError, match="Sparse snapshot input maps must be at the root"):
        dict(_flatten_state({"not": "a dataclass"}, prefix="payload."))

    with pytest.raises(ValueError, match="Invalid snapshot mapping key"):
        dict(_flatten_state({"invalid.key": np.asarray([1.0])}))

    with pytest.raises(ValueError, match="Invalid snapshot mapping key"):
        dict(_flatten_state({1: np.asarray([1.0])}))

    with pytest.raises(ValueError, match="Cannot snapshot an empty mapping"):
        dict(_flatten_state({}))

    with pytest.raises(TypeError, match="require NumPy arrays"):
        dict(_flatten_state({"baseline": [1.0, 2.0]}))

    with pytest.raises(ValueError, match="finite numeric vectors"):
        dict(_flatten_state({"baseline": np.asarray([[1.0, 2.0]])}))

    cyclic: dict[str, object] = {}
    cyclic["self"] = cyclic
    with pytest.raises(TypeError, match="require NumPy arrays"):
        dict(_flatten_state(cyclic))

    with pytest.raises(ValueError, match="Invalid snapshot mapping key"):
        dict(_flatten_state({"baseline.slot": np.asarray([1.0])}))

    with pytest.raises(ValueError, match="Invalid snapshot mapping key"):
        dict(_flatten_state({"é": np.asarray([1.0])}))

    with pytest.raises(TypeError, match="require NumPy arrays"):
        dict(_flatten_state({"baseline": {"nested": np.asarray([1.0])}}))

    with pytest.raises(ValueError, match="finite numeric vectors"):
        dict(_flatten_state({"baseline": np.asarray([np.nan])}))

    with pytest.raises(ValueError, match="finite numeric vectors"):
        dict(_flatten_state({"baseline": np.asarray([True])}))

    with pytest.raises(ValueError, match="finite numeric vectors"):
        dict(_flatten_state({"baseline": np.asarray([object()], dtype=object)}))

    with pytest.raises(ValueError, match="slot limit"):
        dict(_flatten_state({f"slot_{index}": np.asarray([index]) for index in range(33)}))

    with pytest.raises(ValueError, match="element limit"):
        dict(_flatten_state({"baseline": np.zeros(1_000_001, dtype=np.float64)}))

    with pytest.raises(ValueError, match="Invalid snapshot key"):
        _nest_state_from_keys(["agents..income"])

    with pytest.raises(ValueError, match="key collision"):
        _nest_state_from_keys(["agents", "agents.income"])

    with pytest.raises(ValueError, match="Expected dataclass type"):
        _build_dataclass(dict, {})

    with pytest.raises(ValueError, match="Missing nested data"):
        _build_dataclass(_ForwardParent, {"count": np.asarray(1)})

    with pytest.raises(ValueError, match="Missing nested data"):
        _build_dataclass(_ForwardParent, {"child": np.asarray(1), "count": np.asarray(1)})

    with pytest.raises(ValueError, match="Missing value"):
        _build_dataclass(_ScalarState, {"step": np.asarray(1), "ratio": np.asarray(1.0)})

    with pytest.raises(ValueError, match="requires an open NPZ blob"):
        _decode_snapshot_leaf(_SnapshotLeaf("missing"), blob=None)

    assert _dataclass_type_hints(_UnresolvedAnnotation) == {}


def test_validate_snapshot_blob_rejects_unknown_format_and_codec() -> None:
    state_ref = ArtifactRef(
        artifact_id=ArtifactID.from_sha256_hex("c" * 64),
        kind="foundry.state_blob",
        media_type="application/x-npz",
    )

    with pytest.raises(ValueError, match="Unsupported snapshot format_version"):
        _validate_snapshot_blob(
            StateSnapshot(state_ref=state_ref, format_version="npz-v99"),
            b"",
        )

    with pytest.raises(ValueError, match="Unsupported snapshot codec"):
        _validate_snapshot_blob(
            StateSnapshot(state_ref=state_ref, codec="native-array"),
            b"",
        )

    _validate_snapshot_blob(
        StateSnapshot(
            state_ref=state_ref,
            checksum_sha256=hashlib.sha256(b"ok").hexdigest(),
        ),
        b"ok",
    )


def test_build_dataclass_resolves_forward_refs_without_eager_blob_materialization() -> None:
    accessed: list[str] = []

    class LazyBlob:
        files = ["child.value", "count"]

        def __getitem__(self, key: str) -> np.ndarray:
            accessed.append(key)
            if key == "child.value":
                return np.asarray([1, 2, 3], dtype=np.int32)
            if key == "count":
                return np.asarray(3, dtype=np.int32)
            raise KeyError(key)

    blob = LazyBlob()
    nested = _nest_state_from_keys(blob.files)

    assert isinstance(nested["child"]["value"], _SnapshotLeaf)

    restored = _build_dataclass(_ForwardParent, nested, blob=blob)

    assert isinstance(restored.child, _ForwardChild)
    assert np.array_equal(np.asarray(restored.child.value), np.asarray([1, 2, 3]))
    assert int(np.asarray(restored.count)) == 3
    assert accessed == ["child.value", "count"]


def test_large_state_snapshot_round_trips_with_bounded_memory(tmp_path) -> None:
    store = FileSystemCAS(tmp_path)
    state = GlobalState.empty(
        n_agents=2048,
        n_firms=512,
        n_cells=64,
        n_household_cells=128,
    )

    snapshot_ref = put_state_snapshot(store, state=state, step=8)
    restored = load_state_snapshot(store, snapshot_ref=snapshot_ref)

    assert int(np.asarray(restored.step)) == int(np.asarray(state.step))
    assert restored.agents.income.shape == (2048,)
    assert restored.firms.wage_offer.shape == (512,)
    assert restored.cells is not None
    assert restored.cells.population.shape == (64,)
    assert restored.household_cells is not None
    assert restored.household_cells.disposable_income.shape == (128,)
