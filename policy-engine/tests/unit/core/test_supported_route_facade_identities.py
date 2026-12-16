from __future__ import annotations

import os
import subprocess
import sys
from importlib import import_module
from pathlib import Path

import pytest


def test_core_registry_and_contract_facades_preserve_owner_identity() -> None:
    contracts = import_module("polisyos.core.contracts")
    generic = import_module("polisyos.core.registry.generic")
    control = import_module("polisyos.core.contracts.control")
    fabric = import_module("polisyos.core.contracts.fabric")
    foundry = import_module("polisyos.core.contracts.foundry")

    for name in (
        "CompileRequest",
        "ExecPlan",
        "ExecuteRequest",
        "FeedbackConfig",
        "FeedbackConfigRef",
        "FeedbackDiagnosticSpec",
        "FeedbackSolverConfig",
        "FeedbackVariableSpec",
        "FoundryInputBindingTransform",
        "FoundryInputBindings",
        "FoundryInputBindingsRef",
        "ProgramGraph",
        "StateSnapshotRef",
    ):
        assert getattr(contracts, name) is getattr(foundry, name)
    assert contracts.ControlJobResponse is control.ControlJobResponse
    assert contracts.RetrievalSummary is fabric.RetrievalSummary
    assert generic.GenericRegistry is generic.GenericRegistry
    assert import_module("polisyos.core.registry").GenericRegistry is generic.GenericRegistry


def test_core_run_recovery_and_security_facades_preserve_owner_identity() -> None:
    core = import_module("polisyos.core")
    run_context = import_module("polisyos.core.run.context")
    security = import_module("polisyos.core.security")
    access_scope = import_module("polisyos.core.security.access_scope")

    assert "RunManifest" in core.__all__ and "RunContext" not in core.__all__
    assert core.RunManifest is import_module("polisyos.core.run.manifest").RunManifest
    assert "recover_pending_run_finalize" in core.__all__
    assert core.recover_pending_run_finalize is run_context.recover_pending_run_finalize
    assert security.AccessScope is access_scope.AccessScope


def test_importing_core_does_not_eagerly_load_run_recovery_or_runtime() -> None:
    product_root = Path(__file__).parents[3]
    source_root = product_root / "src"
    python_path = os.pathsep.join(
        item for item in (str(source_root), os.environ.get("PYTHONPATH", "")) if item
    )
    result = subprocess.run(
        [
            sys.executable,
            "-B",
            "-c",
            "import sys; import polisyos.core; "
            "assert 'polisyos.core.run.context' not in sys.modules; "
            "assert 'polisyos.core.run.manifest' not in sys.modules; "
            "assert not any(name == 'polisyos.runtime' or "
            "name.startswith('polisyos.runtime.') for name in sys.modules)",
        ],
        cwd=product_root,
        env={**os.environ, "PYTHONPATH": python_path},
        capture_output=True,
        check=False,
        text=True,
        timeout=30,
    )
    assert result.returncode == 0, result.stderr


def test_core_contract_facade_exposes_supported_fabric_helpers_and_modules(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    contracts = import_module("polisyos.core.contracts")
    fabric = import_module("polisyos.core.contracts.fabric")
    chronology = import_module("polisyos.core.contracts.chronology")
    epoch = import_module("polisyos.core.contracts.epoch")

    for name in (
        "data_snapshot_reference_fields",
        "data_snapshot_reference_input_roles",
    ):
        assert name in contracts.__all__
        assert getattr(contracts, name) is getattr(fabric, name)

    role_name = "acquisition_native_coordinate_role"
    assert role_name in contracts.__all__
    assert getattr(contracts, role_name) is getattr(epoch, role_name)

    for name, owner in (("chronology", chronology), ("epoch", epoch)):
        assert name in contracts.__all__
        assert getattr(contracts, name) is owner

    fields_name = "data_snapshot_reference_fields"
    monkeypatch.delattr(contracts, fields_name)
    monkeypatch.delitem(contracts._LAZY_IMPORTS, fields_name)
    assert fields_name in contracts.__all__
    with pytest.raises(AttributeError):
        getattr(contracts, fields_name)

    monkeypatch.delattr(contracts, role_name)
    monkeypatch.delitem(contracts._LAZY_IMPORTS, role_name)
    assert role_name in contracts.__all__
    with pytest.raises(AttributeError):
        getattr(contracts, role_name)

    owners = {"chronology": chronology, "epoch": epoch}
    for name in owners:
        monkeypatch.delattr(contracts, name)
        monkeypatch.delitem(contracts._SUBMODULES, name)
        assert name in contracts.__all__
        with pytest.raises(AttributeError):
            getattr(contracts, name)

        # A cached child module need not restore its removed package attribute.
        # Returning the package from a from-list import proves no selected export.
        imported_package = __import__("polisyos.core.contracts", fromlist=[name])
        assert imported_package is contracts
        with pytest.raises(AttributeError):
            getattr(imported_package, name)


@pytest.mark.parametrize("name", ["chronology", "epoch"])
def test_core_contract_submodules_bind_cold_and_keep_the_warm_owner(name: str) -> None:
    product_root = Path(__file__).parents[3]
    source_root = product_root / "src"
    python_path = os.pathsep.join(
        item for item in (str(source_root), os.environ.get("PYTHONPATH", "")) if item
    )
    result = subprocess.run(
        [
            sys.executable,
            "-B",
            "-c",
            """
import sys
from polisyos.core import contracts
from pydantic import ValidationError

name = sys.argv[1]
target = f"polisyos.core.contracts.{name}"
assert name not in vars(contracts) and target not in sys.modules
owner = getattr(contracts, name)
assert owner is sys.modules[target] is getattr(contracts, name)
assert name in contracts.__all__
if name == "epoch":
    try:
        owner._epoch_statement_manifest_inputs_after_decode("epoch.prepared", {})
    except ValidationError:
        assert "polisyos.core.contracts.chronology" not in sys.modules
    else:
        raise AssertionError("an empty prepared record must fail validation")
""",
            name,
        ],
        cwd=product_root,
        env={**os.environ, "PYTHONPATH": python_path},
        capture_output=True,
        check=False,
        text=True,
        timeout=30,
    )
    assert result.returncode == 0, result.stderr


@pytest.mark.integration
def test_retained_core_contract_submodules_bind_real_importers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Qualify the actual lazy module targets with their recorded consumers."""

    import json
    import types

    from polisyos.runtime.quality import confidence_ledger as ledger

    host = sys.modules.get("_polisyos_early_host")
    if host is None:
        pytest.skip("requires the selected early authority launcher")
    host.handoff_if_ready()
    facade = import_module("polisyos.core.contracts")
    chronology_consumer = import_module("polisyos.core.security.full_prefix")
    epoch_consumer = import_module("polisyos.runtime.quality.acquisition_evaluation_history")
    bindings = {
        "chronology": (chronology_consumer, "contract"),
        "epoch": (epoch_consumer, "epoch"),
    }
    loaded = {name: import_module(f"{facade.__name__}.{name}") for name in bindings}
    root = ledger._loaded_policy_engine_root()
    analysis = ledger._IntegrityAnalysisContext()
    observed = ledger._n5_locked_optional_imports(root, analysis)
    assert observed is not None

    for name, (consumer, alias) in bindings.items():
        owner = loaded[name]
        assert getattr(consumer, alias) is getattr(facade, name) is owner
        for module in (facade, consumer, owner):
            relative = Path(module.__file__).relative_to(root)
            assert observed.retains_repository_source(module, module.__name__, relative)
        importer = observed.capture.completed(consumer.__name__)
        [event] = [
            event
            for event in observed.events[(consumer.__name__, facade.__name__)]
            if event.caller_code is importer.code and name in event.requested_exports
        ]
        observed.capture._check_import_event_anchor(event)
        assert event.provider is facade and event.retained_exports[name] is owner

    def selected(module: types.ModuleType) -> tuple[str, str]:
        return module.__name__, Path(module.__file__).relative_to(root).as_posix()

    closure = tuple(
        selected(module) for module in (facade, loaded["chronology"], chronology_consumer)
    )

    def project() -> dict[str, object]:
        payload, _ = ledger._source_facade_runtime_projection(
            root, closure, n5_recorded_optional_imports=observed
        )
        return json.loads(payload)

    token = ledger._ACTIVE_INTEGRITY_ANALYSIS.set(analysis)
    try:
        projection = project()
        [facade_row] = [row for row in projection["facades"] if row["module"] == facade.__name__]
        witnessed = {
            row["export"]: row
            for row in facade_row["map_owners"]
            if row["mapping"] == "_SUBMODULES"
        }
        for name, owner in loaded.items():
            assert witnessed[name]["provider"] == owner.__name__
            assert witnessed[name]["symbol"] is None
            assert witnessed[name]["source_owner_status"] == "recomputed"
            with monkeypatch.context() as mutation:
                mutation.delitem(facade._SUBMODULES, name)
                with pytest.raises(
                    ledger.ConfidenceLedgerError,
                    match=r"loaded facade map differs from source: .*contracts\._SUBMODULES",
                ):
                    project()

        chronology = loaded["chronology"]
        replacement = types.ModuleType(chronology.__name__)
        vars(replacement).update(vars(chronology))
        with monkeypatch.context() as mutation:
            mutation.setattr(facade, "chronology", replacement)
            with pytest.raises(
                ledger.ConfidenceLedgerError,
                match=r"cached module facade binding differs: .*contracts\.chronology",
            ):
                project()

        with monkeypatch.context() as mutation:
            mutation.setitem(sys.modules, chronology.__name__, replacement)
            mutation.setattr(facade, "chronology", replacement)
            mutation.setattr(chronology_consumer, "contract", replacement)
            relative = Path(chronology.__file__).relative_to(root)
            assert not observed.retains_repository_source(
                replacement, chronology.__name__, relative
            )
            _, consistent = ledger._loaded_code_manifest(root, (selected(chronology),))
            assert consistent is False

        assert project() == projection
        analysis.assert_sources_unchanged()
    finally:
        ledger._ACTIVE_INTEGRITY_ANALYSIS.reset(token)


@pytest.mark.integration
def test_retained_epoch_chronology_route_uses_the_typed_owner(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Qualify the source owner reached while decoding an actual chronology statement."""
    import json

    from pydantic import ValidationError

    from polisyos.runtime.quality import confidence_ledger as ledger

    host = sys.modules.get("_polisyos_early_host")
    if host is None:
        pytest.skip("requires the selected early authority launcher")
    host.handoff_if_ready()
    facade = import_module("polisyos.core.contracts")
    epoch = facade.epoch
    chronology = facade.chronology
    artifacts = import_module("polisyos.core.artifacts")
    full_prefix = import_module("polisyos.core.security.full_prefix")
    canon = import_module("polisyos.core.canon")
    domain = chronology.ChronologyProofDomain(
        format=chronology.FULL_PREFIX_FORMAT,
        profile=chronology.FULL_PREFIX_PROFILE,
        proof_domain="conformance",
        family="epoch",
        scope_ref=canon.content_hash(b"selected epoch chronology", prefix=True),
        authority_purpose="audit",
    )
    raw_bundle = b"short"
    result = full_prefix.FullPrefixVerifier().verify_bundle(raw_bundle, expected_domain=domain)
    assert isinstance(result, chronology.FullPrefixEnvelopeRejected)
    ref = artifacts.ArtifactRef(
        artifact_id=artifacts.ArtifactID(canon.content_hash(raw_bundle, prefix=True)),
        kind="core.chronology.full_prefix.bundle",
        media_type="application/octet-stream",
        manifest_profile_sha256=canon.content_hash(b"selected manifest profile", prefix=True),
    )
    statement = chronology.FullPrefixVerificationStatement(
        schema_version="polisyos.chronology.full-prefix-verification-result.v1",
        bundle_ref=ref,
        expected_domain=domain,
        expected_prefix=None,
        expected_bundle_content_hash=None,
        result=result,
    )
    decoded = chronology._raw_model_mapping(statement)
    assert epoch._epoch_statement_manifest_inputs_after_decode(
        "core.chronology.full_prefix.verification_result", decoded
    ) == (artifacts.input_ref_from_artifact_ref(ref, role="verified_bundle"),)
    with pytest.raises(ValidationError, match="NativeChronologyProjectionStatement"):
        epoch._epoch_statement_manifest_inputs_after_decode(
            "core.chronology.native_projection", decoded
        )

    root = ledger._loaded_policy_engine_root()
    closure = tuple(
        (module.__name__, Path(module.__file__).relative_to(root).as_posix())
        for module in (facade, epoch, chronology)
    )
    analysis = ledger._IntegrityAnalysisContext()
    observed = ledger._n5_locked_optional_imports(root, analysis)
    assert observed is not None
    for module, (name, relative) in zip((facade, epoch, chronology), closure, strict=True):
        assert observed.retains_repository_source(module, name, Path(relative))
    owner = epoch._chronology_statement_manifest_inputs
    events = [
        event
        for event in observed.events[(epoch.__name__, facade.__name__)]
        if event.caller_code is owner.__code__ and event.requested_exports == ("chronology",)
    ]
    assert events
    for event in events:
        observed.capture._check_import_event_anchor(event)
        assert event.provider is facade and event.retained_exports["chronology"] is chronology

    def project() -> dict[str, object]:
        payload, _ = ledger._source_facade_runtime_projection(
            root, closure, n5_recorded_optional_imports=observed
        )
        return json.loads(payload)

    token = ledger._ACTIVE_INTEGRITY_ANALYSIS.set(analysis)
    try:
        projection = project()
        [binding] = [
            row
            for row in projection["bindings"]
            if (row["facade"], row["export"]) == (facade.__name__, "chronology")
        ]
        assert binding["provider"] == chronology.__name__
        importers = {row["owner"]: row for row in binding["importers"]}
        assert set(importers) == {owner.__name__, "_validate_chronology_query_context_payload"}
        assert importers[owner.__name__] == {
            "module": epoch.__name__,
            "name": "chronology",
            "scope": "function_local",
            "owner": owner.__name__,
            "line": str(events[0].caller_line),
        }
        with monkeypatch.context() as mutation:
            mutation.setattr(epoch, owner.__name__, lambda *args, **kwargs: ())
            with pytest.raises(
                ledger.ConfidenceLedgerError,
                match=r"selected importer owner differs from pinned source",
            ):
                project()
        assert project() == projection
        analysis.assert_sources_unchanged()
    finally:
        ledger._ACTIVE_INTEGRITY_ANALYSIS.reset(token)
