"""Real CAS publication boundaries; statuses alone cannot establish no writes."""

from __future__ import annotations

import ast
import json
import sys
from dataclasses import replace
from importlib import import_module
from pathlib import Path
from typing import Any, ClassVar, Literal

import pytest
from pydantic import BaseModel, ConfigDict

from polisyos.common.canonical_profile import CanonicalProfileRefusalError
from polisyos.core.artifacts import PutOptions
from polisyos.core.artifacts._manifest_lifecycle import ManifestLifecycle
from polisyos.core.artifacts.manifest import ArtifactManifest
from polisyos.core.artifacts.owned_json import (
    declare_core_json_writer_policy,
    put_core_json_artifact_bounded,
    validate_owned_core_model_json_artifact,
)
from polisyos.core.artifacts.signing import SigningConfig
from polisyos.core.canon import CanonicalResourceLimits, CanonViolation
from polisyos.core.contracts.foundry import MethodArtifactOutputPayload
from polisyos.foundry.execute import read_method_artifact_output_bounded
from polisyos.foundry.execute._internal.graph import _method_artifact_output_writer_policy
from tests._helpers.inventory_resource_profile import inventory_resource_profile
from tests._helpers.method_artifact_writer import (
    capture_fixture,
    cas_content,
    local_store,
    produce,
    selected_ref,
)


@pytest.mark.integration
def test_retained_store_projects_the_bounded_writer_and_local_providers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Reconcile all local Store imports after real custody reads and writes."""
    from polisyos.core.artifacts import owned_json
    from polisyos.core.artifacts import store as store_module
    from polisyos.core.artifacts.backends import config
    from polisyos.core.security import tenant_context
    from polisyos.ir.artifacts import ArtifactID as IRArtifactID
    from polisyos.runtime.quality import confidence_ledger as ledger

    host = sys.modules.get("_polisyos_early_host")
    if host is None:
        pytest.skip("requires the selected early authority launcher")
    host.handoff_if_ready()
    monkeypatch.setenv("POLISYOS_HPC_OBSERVABILITY_ENABLED", "false")
    writer = local_store(tmp_path / "cas")
    capture, occurrence = capture_fixture(writer)
    ref = selected_ref(produce(writer, capture, occurrence, {"sidecar": {"value": 1}}))
    assert read_method_artifact_output_bounded(writer, ref, max_bytes=65536).value["payload"] == {
        "value": 1
    }
    assert writer.has_stock_component_types()
    assert type(writer.artifact_store_config()) is config.ArtifactStoreConfig
    foreign_id = IRArtifactID.model_validate(str(ref.artifact_id))
    assert writer.get_bytes(foreign_id) == writer.get_bytes(ref)
    ambient = writer.with_ambient_ownership_enforcement()
    with tenant_context.tenant_scope(None, tenant_id="tenant", cell_id="cell"):
        options = PutOptions(kind="test.store", media_type="text/plain")
        normal = ambient.put_bytes(b"tenant owner", options)
        assert ambient.get_bytes(normal) == b"tenant owner"
        selected = ambient.put_json(
            {"selected": 7},
            PutOptions(kind="test.store.snapshot", media_type="application/json"),
            return_selected_profile=True,
        )
        assert selected.manifest_profile_sha256 is not None
        snapshot = ambient.read_selected_core_json_snapshot(selected)
        assert snapshot is not None
        read, manifest = snapshot
        assert read.value == {"selected": 7}
        assert manifest.artifact_id == selected.artifact_id
        assert read.selected_artifact_id == str(selected.artifact_id)
        assert read.selected_manifest_profile_sha256 == selected.manifest_profile_sha256

    inventory = local_store(tmp_path / "inventory")
    item = inventory.put_bytes(
        b"retained", PutOptions(kind="test.inventory", media_type="text/plain")
    )
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    assert list(
        inventory._iter_verified_artifact_ids(
            scratch_directory=scratch,
            resource_profile=inventory_resource_profile(tmp_path),
        )
    ) == [item.artifact_id]

    root = ledger._loaded_policy_engine_root()
    analysis = ledger._IntegrityAnalysisContext()
    observed = ledger._n5_locked_optional_imports(root, analysis)
    assert observed is not None
    tree = analysis.source_tree(Path(store_module.__file__))
    scopes, _, _ = ledger._runtime_import_scope_index(tree)
    local_providers: set[str] = set()
    local_routes = set()
    for node in ledger._runtime_ast_nodes(tree):
        if isinstance(node, ast.Import):
            assert not any(alias.name.startswith("polisyos.") for alias in node.names)
        if not isinstance(node, ast.ImportFrom):
            continue
        source = ledger._resolve_import_from_base(node, store_module.__package__)
        if source is None or not source.startswith("polisyos."):
            continue
        kind, owner_name = scopes[id(node)]
        if not kind.startswith("function_local"):
            continue
        assert kind == "function_local"
        local_providers.add(source)
        caller = store_module
        for part in owner_name.split("."):
            caller = getattr(caller, part)
        provider = import_module(source)
        events = observed.events[(store_module.__name__, source)]
        for alias in node.names:
            [event] = {
                id(event): event
                for event in events
                if event.caller_code is caller.__code__
                and alias.name in event.requested_exports
                and event.caller_line == node.lineno
            }.values()
            observed.capture._check_import_event_anchor(event)
            assert event.provider is provider
            assert event.retained_exports[alias.name] is getattr(provider, alias.name)
            local_routes.add((source, alias.name, alias.asname or alias.name, owner_name))
    assert len(local_routes) == 13
    assert (
        "polisyos.core.contracts.resource_policy",
        "resolve_limit",
        "resolve_limit",
        "_resolve_inventory_byte_limit",
    ) in local_routes
    assert (
        "polisyos.core.artifacts.canonical_profile",
        "_decode_core_json_snapshot",
        "_decode_core_json_snapshot",
        "FileSystemCAS.read_selected_core_json_snapshot",
    ) in local_routes

    def project(names: set[str]) -> dict[str, Any]:
        modules = [
            store_module,
            store_module._atomic_write_module,
            store_module._inventory_scratch_module,
            *(import_module(name) for name in sorted(names)),
        ]
        closure = []
        for module in modules:
            relative = Path(module.__file__).relative_to(root)
            assert observed.retains_repository_source(module, module.__name__, relative)
            closure.append((module.__name__, relative.as_posix()))
        payload, _ = ledger._source_facade_runtime_projection(
            root, tuple(closure), n5_recorded_optional_imports=observed
        )
        return json.loads(payload)

    token = ledger._ACTIVE_INTEGRITY_ANALYSIS.set(analysis)
    try:
        narrow = {owned_json.__name__}
        assert project(narrow)["bindings"]
        with monkeypatch.context() as mutation:
            mutation.setattr(
                store_module.FileSystemCAS,
                "_bounded_core_json_manifest_bytes",
                lambda *args, **kwargs: b"",
            )
            with pytest.raises(
                ledger.ConfidenceLedgerError,
                match=r"selected importer owner differs.*FileSystemCAS\._bounded_core_json_manifest_bytes",
            ):
                project(narrow)
        binding_rows = project(local_providers)["bindings"]
        selected_routes = {
            (row["facade"], row["export"], importer["name"], importer["owner"])
            for row in binding_rows
            for importer in row["importers"]
            if importer["module"] == store_module.__name__ and importer["scope"] == "function_local"
        }
        assert selected_routes == local_routes
        analysis.assert_sources_unchanged()
    finally:
        ledger._ACTIVE_INTEGRITY_ANALYSIS.reset(token)


def test_unbound_policy_refused_before_payload_walk(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("POLISYOS_HPC_OBSERVABILITY_ENABLED", "false")
    store = local_store(tmp_path / "cas")
    before = cas_content(tmp_path / "cas")
    with pytest.raises(CanonicalProfileRefusalError):
        put_core_json_artifact_bounded(store, object(), policy=object(), inputs=())
    assert cas_content(tmp_path / "cas") == before


def test_writer_refuses_malformed_stored_input_artifact_id(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("POLISYOS_HPC_OBSERVABILITY_ENABLED", "false")
    store = local_store(tmp_path / "cas")
    capture, occurrence = capture_fixture(store)
    program_graph = capture.program_graph_ref
    malformed_id = program_graph.artifact_id.model_copy(update={"root": "sha256:" + "g" * 64})
    malformed_ref = program_graph.model_copy(update={"artifact_id": malformed_id})
    before = cas_content(tmp_path / "cas")

    with pytest.raises(CanonicalProfileRefusalError) as error:
        put_core_json_artifact_bounded(
            store,
            {
                "schema_version": "1.0",
                "occurrence_id": occurrence.occurrence_id,
                "invocation_id": occurrence.invocation_id,
                "node_id": occurrence.node_id,
                "artifact_key": "sidecar",
                "payload": {},
            },
            policy=_method_artifact_output_writer_policy(),
            inputs=(malformed_ref, capture.exec_plan_ref, capture.method_metric_binding_set_ref),
        )

    assert error.value.code == "core_json_writer_input_owner_mismatch"
    assert cas_content(tmp_path / "cas") == before


@pytest.mark.parametrize(("size", "expected"), [(4096, "captured"), (4097, "unavailable")])
def test_actual_manifest_cap_precedes_durable_publication(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, size: int, expected: str
) -> None:
    monkeypatch.setenv("POLISYOS_HPC_OBSERVABILITY_ENABLED", "false")
    store = local_store(tmp_path / "cas")
    capture, occurrence = capture_fixture(store)
    before = cas_content(tmp_path / "cas")
    original = ManifestLifecycle.to_bytes

    def padded(manifest: Any) -> bytes:
        raw = original(manifest)
        assert len(raw) < size
        return raw + b" " * (size - len(raw))

    monkeypatch.setattr(ManifestLifecycle, "to_bytes", staticmethod(padded))
    rows = produce(store, capture, occurrence, {"sidecar": {"value": 1}})
    assert rows[0][0].status == expected
    if expected == "unavailable":
        assert cas_content(tmp_path / "cas") == before
        assert capture.sidecar_refs_used == 0
    else:
        ref = selected_ref(rows)
        assert len(store.get_manifest_bytes(ref)) == 4096
        assert read_method_artifact_output_bounded(store, ref, max_bytes=65536).value[
            "payload"
        ] == {"value": 1}


def test_signing_backend_is_unqualified_without_callback_or_publication(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("POLISYOS_HPC_OBSERVABILITY_ENABLED", "false")
    store = local_store(tmp_path / "cas")
    capture, occurrence = capture_fixture(store)
    store._signing_config = SigningConfig(enabled=True)
    before = cas_content(tmp_path / "cas")
    rows = produce(store, capture, occurrence, {"sidecar": {"value": 1}})
    assert rows[0][0].status == "unavailable"
    assert cas_content(tmp_path / "cas") == before


def test_policy_mutation_refuses_instead_of_reappointing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("POLISYOS_HPC_OBSERVABILITY_ENABLED", "false")
    store = local_store(tmp_path / "cas")
    capture, occurrence = capture_fixture(store)
    policy = _method_artifact_output_writer_policy()
    before = cas_content(tmp_path / "cas")
    original = policy.limits.max_wire_bytes
    try:
        object.__setattr__(policy.limits, "max_wire_bytes", original + 1)
        rows = produce(store, capture, occurrence, {"sidecar": {"value": 1}})
        assert rows[0][0].status == "unavailable"
        assert cas_content(tmp_path / "cas") == before
    finally:
        object.__setattr__(policy.limits, "max_wire_bytes", original)


def test_same_id_selected_wrong_owner_or_profile_rejected_before_payload(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("POLISYOS_HPC_OBSERVABILITY_ENABLED", "false")
    store = local_store(tmp_path / "cas")
    capture, occurrence = capture_fixture(store)
    ref = selected_ref(
        produce(store, capture, occurrence, {"sidecar": {"_type": "decimal", "value": "2"}})
    )
    manifest = store.get_manifest(ref)
    raw = store.get_bytes(ref)
    selected = store.put_bytes(
        raw,
        PutOptions(
            kind="other.owner",
            media_type=manifest.media_type,
            schema=manifest.artifact_schema,
            canon=manifest.canon,
            inputs=manifest.inputs,
            producer=manifest.producer,
        ),
        return_selected_profile=True,
    )
    assert selected.artifact_id == ref.artifact_id

    def forbidden(*args: Any, **kwargs: Any) -> Any:
        pytest.fail("payload opened before owner refusal")

    # Use the real bounded source port; only its payload-opening method is observed.
    monkeypatch.setattr(store, "open_member_bounded", forbidden)
    with pytest.raises(CanonicalProfileRefusalError):
        read_method_artifact_output_bounded(store, selected, max_bytes=65536)


def test_existing_overcap_default_manifest_refuses_before_new_publication(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("POLISYOS_HPC_OBSERVABILITY_ENABLED", "false")
    store = local_store(tmp_path / "cas")
    capture, occurrence = capture_fixture(store)
    raw = {"sidecar": {"answer": 3}}
    ref = selected_ref(produce(store, capture, occurrence, raw))
    path = store._manifest_path_for_ref(ref.artifact_id, None)
    path.write_bytes(path.read_bytes() + b" " * 4096)
    before = cas_content(tmp_path / "cas")
    rows = produce(store, capture, occurrence, raw)
    assert rows[0][0].status == "unavailable"
    assert cas_content(tmp_path / "cas") == before


def test_custom_ownership_callbacks_never_run_for_unqualified_backend(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("POLISYOS_HPC_OBSERVABILITY_ENABLED", "false")
    store = local_store(tmp_path / "cas")
    capture, occurrence = capture_fixture(store)

    class CallbackOwner:
        @property
        def _coordinator(self) -> Any:
            pytest.fail("custom owner callback before refusal")

    store._ownership_index = CallbackOwner()
    before = cas_content(tmp_path / "cas")
    rows = produce(store, capture, occurrence, {"sidecar": {"value": 1}})
    assert rows[0][0].status == "unavailable"
    assert cas_content(tmp_path / "cas") == before


@pytest.mark.parametrize(
    "method",
    ["_put_bounded_core_json_write", "_put_blob_and_manifest_once", "_prepare_sign_on_put"],
)
def test_stock_backend_method_shadows_refuse_before_callback_or_effect(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, method: str
) -> None:
    monkeypatch.setenv("POLISYOS_HPC_OBSERVABILITY_ENABLED", "false")
    store = local_store(tmp_path / "cas")
    capture, occurrence = capture_fixture(store)
    before = cas_content(tmp_path / "cas")

    def substituted(*args: Any, **kwargs: Any) -> Any:
        pytest.fail("instance method shadow entered before refusal")

    monkeypatch.setattr(store, method, substituted)
    rows = produce(store, capture, occurrence, {"sidecar": {"answer": 1}})
    assert rows[0][0].status == "unavailable"
    assert cas_content(tmp_path / "cas") == before


def test_bounded_store_refuses_manifest_helper_shadow_added_during_publication(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("POLISYOS_HPC_OBSERVABILITY_ENABLED", "false")
    store = local_store(tmp_path / "cas")
    capture, occurrence = capture_fixture(store)
    before = cas_content(tmp_path / "cas")
    original_build = ManifestLifecycle.build
    builds = []

    def shadow(*args: Any, **kwargs: Any) -> bytes:
        pytest.fail("instance shadow ran after the source manifest was built")

    with monkeypatch.context() as mutation:

        def build_and_shadow(**kwargs: Any) -> ArtifactManifest:
            manifest = original_build(**kwargs)
            dry_run = "created_at" in kwargs
            builds.append(("dry_run" if dry_run else "publication", manifest.artifact_id))
            if not dry_run:
                mutation.setitem(vars(store), "_bounded_core_json_manifest_bytes", shadow)
            return manifest

        mutation.setattr(ManifestLifecycle, "build", staticmethod(build_and_shadow))
        rows = produce(store, capture, occurrence, {"sidecar": {"value": 1}})

    assert [stage for stage, _ in builds] == ["dry_run", "publication"]
    assert builds[0][1] == builds[1][1]
    assert rows[0][0].status == "unavailable"
    assert rows[0][0].limitation == (
        "method_artifact_capture_failed:core_json_writer_backend_callbacks_unqualified"
    )
    assert cas_content(tmp_path / "cas") == before
    assert capture.sidecar_refs_used == 0
    assert "_bounded_core_json_manifest_bytes" not in vars(store)
    assert selected_ref(produce(store, capture, occurrence, {"sidecar": {"value": 1}}))


def _declare_like_source(model: type[BaseModel], **changes: Any) -> Any:
    base = _method_artifact_output_writer_policy()
    values = {
        "owner": base.owner,
        "model": model,
        "spec": base.spec,
        "producer_component": base.producer_component,
        "limits": base.limits,
        "read_limits": base.read_limits,
        "input_contracts": base.input_contracts,
        "value_limits": base.value_limits,
    }
    values.update(changes)
    return declare_core_json_writer_policy(**values)


@pytest.mark.parametrize("hook", ["post_init", "custom_init"])
def test_nested_models_are_outside_primitive_writer_domain_before_callbacks(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    hook: str,
) -> None:
    monkeypatch.setenv("POLISYOS_HPC_OBSERVABILITY_ENABLED", "false")
    events = []

    class PostChild(BaseModel):
        model_config = ConfigDict(extra="forbid")
        value: int

        def model_post_init(self, context: Any) -> None:
            events.append("post_init")

    class InitChild(BaseModel):
        model_config = ConfigDict(extra="forbid")
        value: int

        def __init__(self, **data: Any) -> None:
            events.append("custom_init")
            super().__init__(**data)

    child = PostChild if hook == "post_init" else InitChild

    class UnqualifiedNestedDTO(BaseModel):
        model_config = ConfigDict(extra="forbid", frozen=True)
        ARTIFACT_KIND: ClassVar[str] = MethodArtifactOutputPayload.ARTIFACT_KIND
        ARTIFACT_MEDIA_TYPE: ClassVar[str] = MethodArtifactOutputPayload.ARTIFACT_MEDIA_TYPE
        ARTIFACT_SCHEMA_NAME: ClassVar[str] = MethodArtifactOutputPayload.ARTIFACT_SCHEMA_NAME
        ARTIFACT_SCHEMA_VERSION: ClassVar[str] = MethodArtifactOutputPayload.ARTIFACT_SCHEMA_VERSION
        schema_version: Literal["1.0"] = "1.0"
        payload: dict[str, Any]
        child_value: child

    # Local annotations are explicitly resolved; no child instance is constructed.
    UnqualifiedNestedDTO.model_rebuild(_types_namespace={"child": child})
    store = local_store(tmp_path / "cas")
    capture, _occurrence = capture_fixture(store)
    before = cas_content(tmp_path / "cas")
    refusal = None
    try:
        policy = _declare_like_source(UnqualifiedNestedDTO)
        put_core_json_artifact_bounded(
            store,
            {"schema_version": "1.0", "payload": {}, "child_value": {"value": 1}},
            policy=policy,
            inputs=(
                capture.program_graph_ref,
                capture.exec_plan_ref,
                capture.method_metric_binding_set_ref,
            ),
        )
    except CanonicalProfileRefusalError as error:
        refusal = error
    assert events == []
    assert refusal is not None and refusal.code == "core_json_writer_model_domain_unqualified"
    assert cas_content(tmp_path / "cas") == before


@pytest.mark.parametrize(
    "label", ["producer_component", "policy_id", "input_role", "profile_integer"]
)
def test_unbounded_policy_metadata_refuses_before_manifest_materializer(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    label: str,
) -> None:
    monkeypatch.setenv("POLISYOS_HPC_OBSERVABILITY_ENABLED", "false")
    store = local_store(tmp_path / "cas")
    capture, occurrence = capture_fixture(store)
    base = _method_artifact_output_writer_policy()
    before = cas_content(tmp_path / "cas")
    materializer_events = []
    original = ManifestLifecycle.to_bytes

    def observed(manifest: Any) -> bytes:
        materializer_events.append(True)
        return original(manifest)

    monkeypatch.setattr(ManifestLifecycle, "to_bytes", staticmethod(observed))
    large = "x" * 1_000_000
    changes: dict[str, Any] = {}
    if label == "producer_component":
        changes["producer_component"] = large
    elif label == "policy_id":
        changes["limits"] = CanonicalResourceLimits(
            large, base.limits.max_wire_bytes, base.limits.max_wire_depth, base.limits.max_elements
        )
    elif label == "input_role":
        changes["input_contracts"] = (
            (large, *base.input_contracts[0][1:]),
            *base.input_contracts[1:],
        )
    else:
        changes["spec"] = replace(base.spec, max_depth=1 << 1_000_000)
    with pytest.raises((CanonicalProfileRefusalError, CanonViolation, TypeError)) as error:
        policy = _declare_like_source(MethodArtifactOutputPayload, **changes)
        put_core_json_artifact_bounded(
            store,
            {
                "schema_version": "1.0",
                "occurrence_id": occurrence.occurrence_id,
                "invocation_id": occurrence.invocation_id,
                "node_id": occurrence.node_id,
                "artifact_key": "sidecar",
                "payload": {},
            },
            policy=policy,
            inputs=(
                capture.program_graph_ref,
                capture.exec_plan_ref,
                capture.method_metric_binding_set_ref,
            ),
        )
    assert materializer_events == []
    assert type(error.value) is CanonViolation
    assert error.value.args == ("canonical_wire_bytes_exceeded",)
    assert cas_content(tmp_path / "cas") == before


def test_legacy_owned_reader_keeps_compatible_metaclass_subclass(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("POLISYOS_HPC_OBSERVABILITY_ENABLED", "false")

    class CompatibleMeta(type(BaseModel)):
        pass

    class LegacyCompatible(MethodArtifactOutputPayload, metaclass=CompatibleMeta):
        pass

    store = local_store(tmp_path / "cas")
    capture, occurrence = capture_fixture(store, "legacy")
    ref = selected_ref(produce(store, capture, occurrence, {"sidecar": {"answer": 2}}))
    read = validate_owned_core_model_json_artifact(
        LegacyCompatible,
        store,
        ref,
        expected_owner=_method_artifact_output_writer_policy().owner,
    )
    assert read.value.payload == {"answer": 2}
    with pytest.raises(CanonicalProfileRefusalError):
        _declare_like_source(LegacyCompatible)
