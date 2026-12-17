"""Probe strict document-owner and replay-session semantics in the selected installation."""

from __future__ import annotations

import hashlib
import importlib
import importlib.machinery
import sys
from pathlib import Path
from types import CodeType, ModuleType
from typing import Any

_MODULES = (
    "polisyos",
    "polisyos.common",
    "polisyos.common.migrations",
    "polisyos.common.migrations.base",
    "polisyos.common.migrations._engine",
    "polisyos.core",
    "polisyos.core.components",
    "polisyos.core.components.ids",
    "polisyos.core.canon",
    "polisyos.core.canon.canon_json",
    "polisyos.core.artifacts",
    "polisyos.core.artifacts.manifest",
    "polisyos.core.artifacts.canonical_profile",
    "polisyos.fabric",
    "polisyos.fabric.identity",
    "polisyos.fabric.identity.manifest",
    "polisyos.fabric.identity.migrations",
    "polisyos.fabric.data_plane",
    "polisyos.fabric.data_plane.temporal",
    "polisyos.fabric.data_plane.replay_store",
    "polisyos.fabric.connectors",
    "polisyos.fabric.connectors.testing",
    "polisyos.fabric.connectors.testing.simulator",
    "tools",
    "tools.ops_runners",
    "tools.ops_runners.migrations",
    "tools.ops_runners.migrations.references",
)
_CODE_BINDINGS = (
    ("polisyos.fabric.identity.migrations", "migrate_manifest_0_9_to_1_0"),
    ("polisyos.common.migrations.base", "migrate_artifact"),
    ("polisyos.common.migrations._engine", "run_linear_migration"),
    ("tools.ops_runners.migrations.references", "document_references"),
    ("polisyos.fabric.data_plane.replay_store", "RecordSession.from_dict"),
    ("polisyos.fabric.data_plane.replay_store", "ReplayStore.load_record_session"),
    ("polisyos.fabric.connectors.testing.simulator", "SimulatorFixture.from_dict"),
)


def _expected_path(import_root: Path, name: str) -> Path:
    base = import_root.joinpath(*name.split("."))
    module_file = base.with_suffix(".py")
    if module_file.is_file():
        return module_file
    return base / "__init__.py"


def _code_for(module: ModuleType, binding: str) -> CodeType:
    value: Any = module
    for part in binding.split("."):
        value = getattr(value, part)
    if hasattr(value, "__func__"):
        value = value.__func__
    code = getattr(value, "__code__", None)
    if not isinstance(code, CodeType):
        raise TypeError("selected_binding_has_no_python_code")
    return code


def _contains_code(tree: CodeType, sought: CodeType) -> bool:
    pending = [tree]
    while pending:
        current = pending.pop()
        if (
            current.co_name == sought.co_name
            and current.co_firstlineno == sought.co_firstlineno
            and current.co_filename == sought.co_filename
            and current.co_qualname == sought.co_qualname
            and current == sought
        ):
            return True
        pending.extend(item for item in current.co_consts if isinstance(item, CodeType))
    return False


def _record(result: dict[str, Any], check_id: str, passed: bool, detail: str) -> None:
    result["checks"].append({"id": check_id, "passed": passed, "detail": detail})
    if not passed:
        result["failures"].append(check_id)


def probe_owners(root: Path, *, examples: dict[str, Any]) -> dict[str, object]:
    """Exercise selected owner/consumer semantics and bind the source actually loaded.

    The caller selects a fresh interpreter and its import roots. This probe does not
    alter ``sys.path`` or the working directory and only uses synthetic in-memory data.
    """
    result: dict[str, Any] = {
        "schema": "format-owner-probe/v1",
        "root": str(root),
        "profile": "unresolved",
        "selectors": {},
        "denominator": list(_MODULES),
        "scope_limits": [
            "external Python dependency implementation semantics",
            "non-Python runtime dispatch and callsites outside the selected owner path",
            "ReplayStore selected CAS bytes/profile and evidence-lineage integration",
            "full source-and-installed repository census (caller-owned)",
            "dynamic first-party imports outside the declared semantic module set (caller-owned)",
        ],
        "reads": [],
        "checks": [],
        "failures": [],
        "unresolved": [],
    }
    try:
        root_path = Path(root).resolve(strict=True)
        if (root_path / "src/polisyos").is_dir():
            import_root = root_path / "src"
            result["profile"] = "source"
        elif (root_path / "polisyos").is_dir():
            import_root = root_path
            result["profile"] = "installed"
        else:
            _record(result, "selected_root_layout", False, "expected polisyos package root")
            return result
        import_root = import_root.resolve(strict=True)
        tool_root = (root_path / "tools").resolve(strict=True)
        result["selectors"] = {
            "import_root": str(import_root.relative_to(root_path.parent)),
            "tools_root": str(tool_root.relative_to(root_path)),
            "module_count": len(_MODULES),
            "code_binding_count": len(_CODE_BINDINGS),
        }
    except (OSError, ValueError) as exc:
        _record(result, "selected_root_layout", False, type(exc).__name__)
        return result

    modules: dict[str, ModuleType] = {}
    files_read: dict[str, str] = {}
    import_names = _MODULES
    for name in import_names:
        try:
            module = importlib.import_module(name)
            spec = module.__spec__
            if spec is None or not isinstance(spec.loader, importlib.machinery.SourceFileLoader):
                _record(result, f"module:{name}", False, "not_loaded_by_source_file_loader")
                continue
            if spec.origin is None:
                _record(result, f"module:{name}", False, "missing_source_origin")
                continue
            origin = Path(spec.origin).resolve(strict=True)
            expected_root = (
                root_path if name == "tools" or name.startswith("tools.") else import_root
            )
            expected = _expected_path(expected_root, name)
            if origin != expected.resolve(strict=True):
                _record(result, f"module:{name}", False, "loaded_origin_outside_selected_root")
                continue
            raw = origin.read_bytes()
            loaded_source = spec.loader.get_source(name)
            if loaded_source is None or importlib.util.decode_source(raw) != loaded_source:
                _record(
                    result, f"module:{name}", False, "loader_source_differs_from_selected_bytes"
                )
                continue
            relative = origin.relative_to(root_path).as_posix()
            files_read[relative] = hashlib.sha256(raw).hexdigest()
            modules[name] = module
        except Exception as exc:
            _record(result, f"module:{name}", False, type(exc).__name__)

    result["reads"] = [
        {"path": path, "sha256": digest} for path, digest in sorted(files_read.items())
    ]
    _record(
        result,
        "selected_module_origins_and_bytes",
        len(modules) == len(_MODULES),
        f"loaded={len(modules)}/{len(_MODULES)}; explicit source-byte reads are hashed",
    )

    for module_name, binding in _CODE_BINDINGS:
        module = modules.get(module_name)
        if module is None:
            _record(result, f"code:{module_name}:{binding}", False, "module_not_verified")
            continue
        try:
            spec = module.__spec__
            if spec is None or spec.origin is None:
                raise ValueError("missing_verified_source_origin")
            origin = Path(spec.origin).resolve(strict=True)
            source = importlib.util.decode_source(origin.read_bytes())
            tree = compile(
                source, spec.origin, "exec", dont_inherit=True, optimize=sys.flags.optimize
            )
            bound_code = _code_for(module, binding)
            _record(
                result,
                f"code:{module_name}:{binding}",
                _contains_code(tree, bound_code),
                "loaded callable matches compiled selected source"
                if _contains_code(tree, bound_code)
                else "loaded callable differs from compiled selected source",
            )
        except Exception as exc:
            _record(result, f"code:{module_name}:{binding}", False, type(exc).__name__)

    if not all(
        name in modules
        for name in (
            "polisyos.fabric.identity.manifest",
            "polisyos.fabric.identity.migrations",
            "polisyos.common.migrations.base",
            "tools.ops_runners.migrations.references",
            "polisyos.fabric.data_plane.replay_store",
            "polisyos.fabric.connectors.testing.simulator",
        )
    ):
        result["unresolved"].append(
            "semantic probes skipped because an owner module was not verified"
        )
        return result

    try:
        manifest_module = modules["polisyos.fabric.identity.manifest"]
        migration_module = modules["polisyos.fabric.identity.migrations"]
        common_migrations = modules["polisyos.common.migrations.base"]
        references = modules["tools.ops_runners.migrations.references"].document_references
        model = manifest_module.DatasetManifest
        current_version = manifest_module.MANIFEST_CURRENT_VERSION
        current = examples["dataset_manifest"]["expected"]
        source_path = root_path / ".format-owner-probe-does-not-read-this-path"
        current_model = model.model_validate(current)
        _record(
            result,
            "dataset_manifest_current_owner_accepts",
            current_model.schema_version == current_version
            and current_model.raw_hash == current["raw_hash"],
            "current owner DTO accepts a valid manifest",
        )
        target_refs = references("dataset_manifest", current, current, source_path=source_path)
        _record(
            result,
            "document_references_accepts_current_owner_target",
            target_refs == {},
            "current target validates; no local references are invented",
        )

        legacy = examples["dataset_manifest"]["source"]
        original_legacy = dict(legacy)
        converter = migration_module.migrate_manifest_0_9_to_1_0
        migrated = common_migrations.migrate_artifact(
            legacy,
            "dataset_manifest",
            current_version,
            selected_edges={"0.9": (current_version, converter)},
        )
        migrated_refs = references("dataset_manifest", legacy, migrated, source_path=source_path)
        _record(
            result,
            "selected_legacy_migration_reaches_owner_consumer",
            migrated_refs == {}
            and migrated.get("schema_version") == current_version
            and migrated == current
            and legacy == original_legacy,
            "explicit 0.9 edge preserves caller source and consumer validates the converted target",
        )

        partial = {k: v for k, v in legacy.items() if k in {"schema_version", "datasetName"}}
        partial_converted = common_migrations.migrate_artifact(
            partial,
            "dataset_manifest",
            current_version,
            selected_edges={"0.9": (current_version, converter)},
        )
        partial_rejected = False
        try:
            references("dataset_manifest", partial, partial_converted, source_path=source_path)
        except ValueError:
            partial_rejected = True
        _record(
            result,
            "partial_legacy_conversion_not_admitted",
            set(partial_converted) == {"schema_version", "dataset_name"} and partial_rejected,
            "format rename does not synthesize required manifest content",
        )

        current_aliases = {**legacy, "schema_version": current_version}
        alias_owner_rejected = False
        try:
            model.model_validate(current_aliases)
        except ValueError:
            alias_owner_rejected = True
        alias_consumer_rejected = False
        try:
            references("dataset_manifest", current, current_aliases, source_path=source_path)
        except ValueError:
            alias_consumer_rejected = True
        _record(
            result,
            "current_aliases_refused_by_owner_and_consumer",
            alias_owner_rejected and alias_consumer_rejected,
            "old spellings cannot enter the current document contract",
        )

        missing_required = dict(current)
        missing_required.pop("raw_hash")
        missing_rejected = False
        try:
            references("dataset_manifest", current, missing_required, source_path=source_path)
        except ValueError:
            missing_rejected = True
        _record(
            result,
            "required_field_removal_refused",
            missing_rejected,
            "raw_hash removal remains a consumer refusal",
        )

        replay_module = modules["polisyos.fabric.data_plane.replay_store"]
        session_data = examples["record_session"]["expected"]
        current_session = replay_module.RecordSession.from_dict(session_data)
        old_shape_rejected = False
        try:
            replay_module.RecordSession.from_dict(examples["record_session"]["source"])
        except ValueError as exc:
            old_shape_rejected = str(exc) == "record_session_fixture_v2_shape_mismatch"
        _record(
            result,
            "replay_session_current_and_old_fixture_shape",
            current_session.to_dict() == session_data and old_shape_rejected,
            "current strict decoder accepts the independent golden and refuses its 1.0 source",
        )
    except Exception as exc:
        _record(result, "semantic_owner_consumer_probes", False, type(exc).__name__)

    return result


__all__ = ["probe_owners"]
