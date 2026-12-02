"""Direct vector selections reuse the canonical origin and coverage predicates."""

import json
import sys
from decimal import Decimal
from pathlib import Path

import pytest

from polisyos.core.artifacts import (
    FileSystemCAS,
    PutOptions,
    SchemaInfo,
    artifact_ref_identity_key,
    validate_core_model_json_artifact,
)
from polisyos.core.contracts import model_input_requirements
from polisyos.core.contracts.foundry import (
    ExecPlanRef,
    FoundryInputBindings,
    FoundryInputBindingsRef,
    FoundrySelectedMethodInput,
    FoundrySelectedMethodInputAtStep,
    ProgramGraphRef,
    StateSnapshotRef,
)
from polisyos.core.contracts.model_input_period_steps import ModelInputPeriodStepProfile
from polisyos.core.contracts.model_input_requirements import (
    ModelInputContext,
    ModelInputObligation,
    ModelInputObligationSet,
    ProgramGraphInputDependency,
    ProgramGraphInputInvocation,
)
from polisyos.core.contracts.semantic_input_binding import (
    ResolvedInputBindingManifest,
    ResolvedInputBindingManifestRef,
    load_resolved_input_binding_manifest,
    persist_resolved_input_binding_manifest,
)
from polisyos.core.contracts.semantic_step_binding import recompute_resolved_step_input_coverage
from tests.unit.core.contracts.test_entity_vector_binding import (
    _case,
    _ref,
    _scope,
    _vector_row,
)
from tests.unit.core.contracts.test_temporal_data_snapshot_owner import _resolved_derived_input


def _original_subjects(
    store: FileSystemCAS, monkeypatch: pytest.MonkeyPatch, *, selected_context: str | None = None
):
    """Isolate normalization from the separately tested compiled-model loader.

    Fully typed original subjects replace only that loader. The manifest and
    original predecessor are real selected CAS artifacts. This unit fixture
    does not establish compiled-model preflight, source or physical replay.
    """
    case = _case()
    rows = (_vector_row(case), _vector_row(case, step=1))
    registry_ref = case.args["source_registry_bundle_ref"]
    data_ref = _ref(71, "fabric.data_snapshot")
    state_ref = _ref(72, "foundry.state_snapshot", StateSnapshotRef)
    predecessor_fields = {
        "data_snapshot_ref": data_ref,
        "registry_bundle_ref": registry_ref,
        "bound_state_snapshot_ref": state_ref,
    }
    if selected_context is not None:
        scalar = FoundrySelectedMethodInput(
            model_input_obligation_ref=_ref(76, "runtime.quality.model_input_obligation"),
            binding_id="prior_scalar",
            port_id="prior.scalar",
            slot_id="prior.scalar",
            canonical_value=Decimal(1),
            dtype="float64",
            shape=(),
            npy_value_ref=_ref(
                77, "foundry.selected_method_input_value", media="application/x-npy"
            ),
            value_sha256="c" * 64,
        )
        predecessor_fields["resolved_binding_manifest_ref"] = _ref(
            78, "foundry.resolved_input_binding_manifest", ResolvedInputBindingManifestRef
        )
        if selected_context == "scalar":
            predecessor_fields["schema_version"] = "1.4"
            predecessor_fields["selected_method_inputs"] = (scalar,)
        else:
            predecessor_fields["schema_version"] = "1.5"
            predecessor_fields["selected_method_input_steps"] = (
                FoundrySelectedMethodInputAtStep(
                    step_scope=rows[0].step_scope.model_copy(update={"port_id": scalar.port_id}),
                    input_kind="scalar",
                    input=scalar,
                ),
            )
    predecessor = FoundryInputBindings(**predecessor_fields)
    stored_predecessor = store.put_json(
        predecessor,
        PutOptions(
            kind=predecessor.ARTIFACT_KIND,
            media_type=predecessor.ARTIFACT_MEDIA_TYPE,
            schema=SchemaInfo(
                name=predecessor.ARTIFACT_SCHEMA_NAME, version=predecessor.schema_version
            ),
        ),
        return_selected_profile=True,
    )
    predecessor_ref = FoundryInputBindingsRef.model_validate(
        stored_predecessor.model_dump(mode="python")
    )
    context = ModelInputContext(
        run_id="candidate-run",
        candidate_id="candidate-vector",
        candidate_content_hash="sha256:" + "a" * 64,
        design_problem_ref="candidate:problem",
    )
    invocation = ProgramGraphInputInvocation(
        context=context,
        interface_ref=case.interface_ref,
        program_graph_ref=_ref(73, "foundry.program_graph", ProgramGraphRef),
        exec_plan_ref=_ref(74, "foundry.exec_plan", ExecPlanRef),
        registry_bundle_ref=registry_ref,
        input_bindings_ref=predecessor_ref,
        steps=(0, 1),
    )
    member = ModelInputObligation(
        schema_version="1.2",
        context=context,
        interface_ref=case.interface_ref,
        program_graph_ref=invocation.program_graph_ref,
        exec_plan_ref=invocation.exec_plan_ref,
        registry_bundle_ref=registry_ref,
        input_bindings_ref=predecessor_ref,
        prestate_ref=state_ref,
        port=case.port.model_copy(update={"period_step_profile": ModelInputPeriodStepProfile()}),
        dependencies=(
            ProgramGraphInputDependency(
                node_id="gini",
                kind="method_read",
                first_required_step=0,
                required_steps=(0, 1),
                method_abi_digest="b" * 64,
            ),
        ),
    )
    selected_set = ModelInputObligationSet(
        schema_version="1.2",
        invocation=invocation,
        prestate_ref=state_ref,
        supplied_initial_slots=(),
        obligation_refs=(rows[0].selection.model_input_obligation_ref,),
        required_step_scopes=tuple(row.step_scope for row in rows),
    )
    monkeypatch.setattr(
        model_input_requirements,
        "load_model_input_obligation_set",
        lambda _store, _selected_ref: (selected_set, (member,)),
    )
    manifest = ResolvedInputBindingManifest(
        schema_version="4.0",
        data_snapshot_ref=data_ref,
        model_input_obligation_set_ref=_ref(75, "runtime.quality.model_input_obligation_set"),
        entity_vector_steps=rows,
    )
    return manifest, selected_set


def test_vector_normalizer_retains_full_denominator_and_original_predecessor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = FileSystemCAS(tmp_path / "cas")
    manifest, original = _original_subjects(store, monkeypatch)
    selected = persist_resolved_input_binding_manifest(store, manifest)
    fresh = FileSystemCAS.open_existing_read_only(store.root)
    loaded = load_resolved_input_binding_manifest(fresh, selected)
    coverage = recompute_resolved_step_input_coverage(fresh, loaded)
    assert coverage.required_step_scopes == original.required_step_scopes
    assert coverage.is_complete
    partial = ResolvedInputBindingManifest.model_validate(
        loaded.model_dump(mode="python") | {"entity_vector_steps": loaded.entity_vector_steps[:1]}
    )
    missing = recompute_resolved_step_input_coverage(fresh, partial)
    assert missing.missing_step_scopes == original.required_step_scopes[1:]
    with pytest.raises(ValueError, match="model_input_step_coverage_incomplete"):
        missing.require_complete()


@pytest.mark.integration
def test_retained_vector_coverage_uses_lexical_import_owners(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from polisyos.core import artifacts
    from polisyos.core.artifacts import canonical_profile
    from polisyos.core.contracts import foundry, semantic_input_binding, semantic_step_binding
    from polisyos.runtime.quality import confidence_ledger as ledger

    host = sys.modules.get("_polisyos_early_host")
    if host is None:
        pytest.skip("requires the selected early authority launcher")
    host.handoff_if_ready()
    root = ledger._loaded_policy_engine_root()
    assert Path(__file__).resolve().is_relative_to(root / "tests")
    coverage_modules = (semantic_input_binding, semantic_step_binding, foundry)
    retained_sources = tuple(
        (module, Path(module.__file__).relative_to(root))
        for module in (*coverage_modules, artifacts, canonical_profile, model_input_requirements)
    )
    closure = tuple(
        (module.__name__, relative.as_posix())
        for module, relative in retained_sources
        if module in coverage_modules
    )
    analysis = ledger._IntegrityAnalysisContext()
    observed = ledger._n5_locked_optional_imports(root, analysis)
    assert observed is not None
    capture = observed.capture
    for module, relative in retained_sources:
        assert observed.retains_repository_source(module, module.__name__, relative)

    store = FileSystemCAS(tmp_path / "cas")
    fresh = FileSystemCAS.open_existing_read_only(store.root)
    with monkeypatch.context() as setup:
        manifest, original = _original_subjects(store, setup)
        selected = persist_resolved_input_binding_manifest(store, manifest)
        before = len(capture.import_events())
        assert load_resolved_input_binding_manifest(fresh, selected) == manifest
        vector_events = capture.import_events()[before:]

        row = manifest.entity_vector_steps[0]
        scalar = _resolved_derived_input(
            100,
            binding_id="selected_scalar",
            year=row.step_scope.scope.period_start.year,
            obligation_ref=row.selection.model_input_obligation_ref,
        ).model_copy(
            update={
                "model_interface_ref": row.selection.model_interface_ref,
                "model_port_id": row.selection.model_port_id,
            }
        )
        scalar_row = semantic_input_binding.ResolvedDerivedInputAtStep(
            step_scope=row.step_scope, selection=scalar
        )
        with pytest.raises(
            ValueError, match=r"^model_input_step_selection_mixed_profile_unsupported$"
        ):
            semantic_step_binding.resolve_model_input_step_selections(
                fresh,
                obligation_set_ref=manifest.model_input_obligation_set_ref,
                selections=(scalar_row, row),
            )
        scalar_manifest = ResolvedInputBindingManifest(
            schema_version="3.0",
            data_snapshot_ref=manifest.data_snapshot_ref,
            model_input_obligation_set_ref=manifest.model_input_obligation_set_ref,
            method_input_steps=(scalar_row,),
        )
        scalar_ref = persist_resolved_input_binding_manifest(store, scalar_manifest)
        before = len(capture.import_events())
        assert load_resolved_input_binding_manifest(fresh, scalar_ref) == scalar_manifest
        assert (
            recompute_resolved_step_input_coverage(fresh, scalar_manifest).missing_step_scopes
            == original.required_step_scopes[1:]
        )
        assert not any(
            item.caller_code
            is semantic_step_binding._require_original_entity_vector_predecessor.__code__
            for item in capture.import_events()[before:]
        )

    # Removing the independently reopened test subjects reaches the genuine
    # obligation reader and fails on the absent selected original CAS record.
    before = len(capture.import_events())
    with pytest.raises(FileNotFoundError):
        load_resolved_input_binding_manifest(store, selected)
    original_reader_events = capture.import_events()[before:]

    wrong_lineage = store.put_json(
        manifest,
        PutOptions(
            kind=manifest.ARTIFACT_KIND,
            media_type=manifest.ARTIFACT_MEDIA_TYPE,
            schema=SchemaInfo(name=manifest.ARTIFACT_SCHEMA_NAME, version="4.0"),
        ),
        return_selected_profile=True,
    )

    def forbidden_dispatch(*_args: object) -> None:
        pytest.fail("source proof or rejected lineage dispatched the selected consumer")

    compare_owner = semantic_input_binding._reconcile_selected_step_input_coverage
    predecessor_owner = semantic_step_binding._require_original_entity_vector_predecessor
    subject_owner = semantic_step_binding.resolve_model_input_step_selections
    routes = (
        (
            semantic_input_binding,
            compare_owner,
            semantic_step_binding,
            ("recompute_resolved_step_input_coverage",),
            vector_events,
        ),
        (
            semantic_step_binding,
            predecessor_owner,
            foundry,
            ("FoundryInputBindings",),
            vector_events,
        ),
        (
            semantic_step_binding,
            predecessor_owner,
            artifacts,
            ("validate_core_model_json_artifact",),
            vector_events,
        ),
        (
            semantic_step_binding,
            subject_owner,
            semantic_input_binding,
            ("ResolvedDerivedInputAtStep", "ResolvedEntityVectorInputAtStep"),
            vector_events,
        ),
        (
            semantic_step_binding,
            subject_owner,
            model_input_requirements,
            ("load_model_input_obligation_set",),
            original_reader_events,
        ),
    )

    def project() -> str:
        return ledger._source_facade_runtime_projection(
            root, closure, n5_recorded_optional_imports=observed
        )[0]

    token = ledger._ACTIVE_INTEGRITY_ANALYSIS.set(analysis)
    try:
        first = project()
        bindings = json.loads(first)["bindings"]
        for importer, owner, provider, exports, events in routes:
            initializer = capture.completed(importer.__name__).code
            assert capture._code_belongs_to(initializer, owner.__code__)
            [event] = [
                item
                for item in events
                if item.caller_code is owner.__code__ and item.requested_exports == exports
            ]
            capture._check_import_event_anchor(event)
            assert event.importer is importer and event.provider is event.returned is provider
            for export in exports:
                assert export in owner.__code__.co_varnames
                assert export not in owner.__code__.co_cellvars
                if provider is artifacts:
                    assert event.route == "builtin_import"
                    assert event.unresolved_exports == (export,)
                    assert export not in vars(artifacts)
                    lazy_owner = vars(artifacts)["__getattr__"]
                    assert capture._code_belongs_to(
                        capture.completed(artifacts.__name__).code, lazy_owner.__code__
                    )
                    forwards = [
                        item
                        for item in events
                        if item.caller_code is lazy_owner.__code__
                        and item.route == "import_module"
                        and item.provider is canonical_profile
                    ]
                    assert forwards
                    for forwarded in forwards:
                        capture._check_import_event_anchor(forwarded)
                        assert forwarded.importer is artifacts
                        assert forwarded.returned is canonical_profile
                    reader = vars(canonical_profile)[export]
                    assert capture._code_belongs_to(
                        capture.completed(canonical_profile.__name__).code, reader.__code__
                    )
                    assert reader.__globals__ is vars(canonical_profile)
                    assert getattr(artifacts, export) is reader is validate_core_model_json_artifact
                    continue
                assert event.retained_exports[export] is vars(provider)[export]
                if provider not in coverage_modules:
                    continue
                assert any(
                    item["facade"] == provider.__name__
                    and item["export"] == export
                    and item["selected"] == "true"
                    and {
                        "module": importer.__name__,
                        "name": export,
                        "scope": "function_local",
                        "owner": owner.__name__,
                        "line": str(event.caller_line),
                    }
                    in item["importers"]
                    for item in bindings
                ), (provider.__name__, export, owner.__name__)

        for importer, owner in (
            (semantic_input_binding, compare_owner),
            (semantic_step_binding, predecessor_owner),
            (semantic_step_binding, subject_owner),
        ):
            with monkeypatch.context() as mutation:
                mutation.setattr(importer, owner.__name__, forbidden_dispatch)
                if importer is semantic_input_binding:
                    with pytest.raises(
                        ValueError, match=r"^resolved_input_binding_manifest_lineage_mismatch$"
                    ):
                        load_resolved_input_binding_manifest(
                            fresh,
                            ResolvedInputBindingManifestRef.model_validate(
                                wrong_lineage.model_dump(mode="python")
                            ),
                        )
                with pytest.raises(ledger.ConfidenceLedgerError) as failure:
                    project()
                assert failure.value.detail == (
                    f"selected importer owner differs from pinned source: "
                    f"{importer.__name__}.{owner.__name__}"
                ), failure.value.detail
        assert project() == first
        analysis.assert_sources_unchanged()
    finally:
        ledger._ACTIVE_INTEGRITY_ANALYSIS.reset(token)


@pytest.mark.parametrize("mutation", ["origin", "axis", "scope", "predecessor"])
def test_vector_normalizer_refuses_subject_grafts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mutation: str
) -> None:
    store = FileSystemCAS(tmp_path / "cas")
    manifest, _ = _original_subjects(store, monkeypatch)
    row = manifest.entity_vector_steps[0]
    expected = {
        "origin": "model_input_step_selection_origin_not_member",
        "axis": "model_input_step_selection_entity_axis_mismatch",
        "scope": "model_input_step_selection_scope_mismatch",
        "predecessor": "resolved_entity_vector_original_predecessor_mismatch",
    }[mutation]
    if mutation in {"origin", "axis"}:
        field = "model_input_obligation_ref" if mutation == "origin" else "entity_axis_ref"
        kind = (
            "runtime.quality.model_input_obligation"
            if mutation == "origin"
            else "foundry.selected_entity_axis"
        )
        row = row.model_copy(
            update={"selection": row.selection.model_copy(update={field: _ref(90, kind)})}
        )
        manifest = manifest.model_copy(update={"entity_vector_steps": (row,)})
    elif mutation == "scope":
        row = row.model_copy(
            update={"step_scope": row.step_scope.model_copy(update={"scope": _scope(2021)})}
        )
        manifest = manifest.model_copy(update={"entity_vector_steps": (row,)})
    else:
        manifest = manifest.model_copy(
            update={"data_snapshot_ref": _ref(91, "fabric.data_snapshot")}
        )
    selected = persist_resolved_input_binding_manifest(store, manifest)
    with pytest.raises(ValueError, match=f"^{expected}$"):
        load_resolved_input_binding_manifest(
            FileSystemCAS.open_existing_read_only(store.root), selected
        )


@pytest.mark.parametrize("selected_context", ["scalar", "step"])
def test_vector_readback_refuses_a_valid_prior_selected_context(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, selected_context: str
) -> None:
    store = FileSystemCAS(tmp_path / "cas")
    manifest, original = _original_subjects(store, monkeypatch, selected_context=selected_context)
    fresh = FileSystemCAS.open_existing_read_only(store.root)
    # Prove the precise prerequisite is reached: this is an owner-readable
    # valid prior binding, and both original snapshot identities still match.
    predecessor = validate_core_model_json_artifact(
        FoundryInputBindings, fresh, original.invocation.input_bindings_ref
    )
    assert artifact_ref_identity_key(predecessor.data_snapshot_ref) == artifact_ref_identity_key(
        manifest.data_snapshot_ref
    )
    assert artifact_ref_identity_key(predecessor.bound_state_snapshot_ref) == (
        artifact_ref_identity_key(original.prestate_ref)
    )
    if selected_context == "scalar":
        assert predecessor.schema_version == "1.4"
        assert predecessor.selected_method_inputs is not None
        assert predecessor.selected_method_input_steps is None
    else:
        assert predecessor.schema_version == "1.5"
        assert predecessor.selected_method_inputs is None
        assert predecessor.selected_method_input_steps is not None
    selected = persist_resolved_input_binding_manifest(store, manifest)
    with pytest.raises(ValueError, match=r"^resolved_entity_vector_original_prestate_required$"):
        load_resolved_input_binding_manifest(
            FileSystemCAS.open_existing_read_only(store.root), selected
        )
