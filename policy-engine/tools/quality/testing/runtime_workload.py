"""Collect an exact, profile-bound pytest workload for runtime operations."""

from __future__ import annotations

import hashlib
import inspect
import json
import os
import platform
import re
import shlex
import stat
import sys
from collections import Counter
from pathlib import Path, PurePosixPath
from types import ModuleType
from typing import Any

import pluggy
import pytest

from tools.lib.fs import atomic_write_text

_PROFILE_ENV = "POLISYOS_PYTEST_RUNTIME_WORKLOAD_PROFILE"
_RECEIPT_ENV = "POLISYOS_PYTEST_RUNTIME_WORKLOAD_RECEIPT"
_PROFILE_SCHEMA = "policyos.runtime_workload_profile.v1"
_RECEIPT_SCHEMA = "policyos.runtime_workload_receipt.v1"
_IDENTITY_SCHEMA = "policyos.runtime_workload_identity.v1"
_PROFILE_FIELDS = ("backend", "schema", "shared_state", "cas", "seed", "outcome")
_LEGACY_RECEIPT_ENVS = (
    "POLISYOS_PYTEST_RECEIPT_ATTEMPT_ID",
    "POLISYOS_PYTEST_RECEIPT_SIDECAR",
    "POLISYOS_PYTEST_RECEIPT_OUTPUT_ROOT",
    "POLISYOS_PYTEST_RECEIPT_PHASES_SIDECAR",
    "POLISYOS_PYTEST_RECEIPT_REPO_ROOT",
    "POLISYOS_PYTEST_RECEIPT_TEST_PATHS",
    "POLISYOS_PYTEST_RECEIPT_CODE_ROOT",
    "POLISYOS_PYTEST_RECEIPT_PURPOSE",
)
_SECRET_ARGUMENT = re.compile(
    r"(?:token|password|secret|credential|authorization|api[-_]?key)", re.I
)


class RuntimeWorkloadError(ValueError):
    """A runtime workload receipt cannot make a complete identity claim."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


def _canonical_json(value: object) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _sha256(payload: bytes) -> str:
    return "sha256:" + hashlib.sha256(payload).hexdigest()


def _duplicate_rejecting_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise RuntimeWorkloadError("duplicate_profile_key", f"duplicate JSON key: {key}")
        result[key] = value
    return result


def _safe_relative_source(path: object) -> str:
    if not isinstance(path, str) or not path or "\\" in path:
        raise RuntimeWorkloadError(
            "invalid_profile_path", "profile source paths must be relative POSIX paths"
        )
    candidate = PurePosixPath(path)
    if (
        candidate.is_absolute()
        or candidate.as_posix() != path
        or any(part in {"", ".", ".."} for part in candidate.parts)
        or not path.endswith(".py")
    ):
        raise RuntimeWorkloadError(
            "invalid_profile_path", f"unsafe relative Python source path: {path!r}"
        )
    return path


def _absolute_regular_file(raw: str, *, label: str) -> tuple[Path, bytes]:
    path = Path(raw)
    if not path.is_absolute():
        raise RuntimeWorkloadError("non_absolute_input", f"{label} must be an absolute path")
    try:
        absolute = path.absolute()
        resolved = path.resolve(strict=True)
        info = path.stat()
        if resolved != absolute or not stat.S_ISREG(info.st_mode):
            raise RuntimeWorkloadError(
                "invalid_input_file", f"{label} must be a canonical regular file"
            )
        payload = path.read_bytes()
    except OSError as exc:
        raise RuntimeWorkloadError("unreadable_input", f"cannot read {label}: {exc}") from exc
    return path, payload


def _new_absolute_output(raw: str) -> Path:
    path = Path(raw)
    if not path.is_absolute():
        raise RuntimeWorkloadError("non_absolute_output", "receipt output must be an absolute path")
    try:
        absolute = path.absolute()
        parent_resolved = path.parent.resolve(strict=True)
        if parent_resolved != path.parent.absolute() or not path.parent.is_dir():
            raise RuntimeWorkloadError(
                "invalid_output_parent", "receipt parent must be a canonical directory"
            )
        if path.exists() or path.is_symlink():
            raise RuntimeWorkloadError("output_exists", "receipt output must be a new file")
    except OSError as exc:
        raise RuntimeWorkloadError(
            "invalid_output_parent", f"cannot inspect receipt parent: {exc}"
        ) from exc
    if absolute != path:
        raise RuntimeWorkloadError("non_canonical_output", "receipt output path is not canonical")
    return path


def _relative_identity(path: Path, root: Path) -> str:
    try:
        return path.relative_to(root).as_posix()
    except ValueError:
        return "outside:" + path.as_posix()


def _redact_arguments(arguments: list[str]) -> list[str]:
    result: list[str] = []
    redact_next = False
    for argument in arguments:
        if redact_next:
            result.append("<redacted>")
            redact_next = False
            continue
        if argument.startswith("-") and _SECRET_ARGUMENT.search(argument):
            if "=" in argument:
                key = argument.split("=", 1)[0]
                result.append(key + "=<redacted>")
            else:
                result.append(argument)
                redact_next = True
        else:
            result.append(argument)
    return result


def _strings(value: object) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        return [value]
    if isinstance(value, (tuple, list, set, frozenset)):
        return [str(item) for item in value]
    return [str(value)]


def _is_collection_hook(name: str) -> bool:
    return (
        "collect" in name
        or name.startswith("pytest_collection")
        or name in {"pytest_generate_tests", "pytest_itemcollected"}
    )


def _plugin_source_records(
    config: pytest.Config, root: Path
) -> tuple[list[str], list[dict[str, str]]]:
    plugin_names: set[str] = set()
    sources: dict[str, dict[str, str]] = {}

    def record_module(module_name: str, module: ModuleType | None) -> None:
        if module_name == "pytest" or module_name.startswith(("_pytest.", "pluggy.")):
            return
        if module is None:
            raise RuntimeWorkloadError(
                "unresolved_plugin_source",
                f"cannot locate pytest selector plugin module {module_name!r}",
            )
        source_name = getattr(module, "__file__", None)
        if not isinstance(source_name, str):
            raise RuntimeWorkloadError(
                "unresolved_plugin_source",
                f"pytest selector plugin has no source file: {module_name}",
            )
        source = Path(source_name)
        try:
            resolved = source.resolve(strict=True)
            info = resolved.stat()
            if not stat.S_ISREG(info.st_mode) or info.st_size > 64 * 1024 * 1024:
                raise RuntimeWorkloadError(
                    "unsupported_plugin_source",
                    f"pytest selector plugin source is not a bounded regular file: {module_name}",
                )
            content = resolved.read_bytes()
        except OSError as exc:
            raise RuntimeWorkloadError(
                "unreadable_plugin_source",
                f"cannot read pytest selector plugin source {module_name}: {exc}",
            ) from exc
        identity = _relative_identity(resolved, root)
        record = {
            "module": module_name,
            "path": identity,
            "sha256": _sha256(content),
        }
        previous = sources.get(identity)
        if previous is not None and previous["sha256"] != record["sha256"]:
            raise RuntimeWorkloadError(
                "plugin_source_drift",
                f"pytest plugin source changed while collecting: {identity}",
            )
        sources[identity] = record

    for name, plugin in config.pluginmanager.list_name_plugin():
        plugin_name = str(name or "<unnamed>")
        if plugin is None:
            plugin_names.add(f"blocked:{plugin_name}")
            continue
        plugin_names.add(plugin_name)
        module = plugin if isinstance(plugin, ModuleType) else inspect.getmodule(plugin)
        module_name = getattr(module, "__name__", plugin_name)
        record_module(module_name, module)

    hooks = config.pluginmanager.hook
    for hook_name in dir(hooks):
        if not hook_name.startswith("pytest_") or not _is_collection_hook(hook_name):
            continue
        caller = getattr(hooks, hook_name)
        if not isinstance(caller, pluggy.HookCaller):
            continue
        for implementation in caller.get_hookimpls():
            module_name = str(getattr(implementation.function, "__module__", ""))
            module = sys.modules.get(module_name)
            if module is None:
                module = inspect.getmodule(implementation.function)
            record_module(module_name, module)

    for module_name in (__name__, "tools.lib.fs"):
        record_module(module_name, sys.modules.get(module_name))

    return sorted(plugin_names), [sources[path] for path in sorted(sources)]


class RuntimeWorkloadCollector:
    """Capture a profile-bound, ordered inventory from pytest's real collection hooks."""

    def __init__(self, config: pytest.Config, profile_path: str, receipt_path: Path) -> None:
        root = Path(config.rootpath)
        try:
            self.root = root.resolve(strict=True)
        except OSError as exc:
            raise RuntimeWorkloadError(
                "unresolved_pytest_root", f"cannot resolve pytest root: {exc}"
            ) from exc
        self.config = config
        self.profile_path_raw = profile_path
        self.receipt_path = receipt_path
        self.profile_path: Path | None = None
        self.profile_digest: str | None = None
        self.profiles: dict[str, dict[str, str]] = {}
        self.source_digests: dict[str, str] = {}
        self.config_identity: dict[str, str | None] = {
            "path": None,
            "sha256": None,
            "status": "absent",
        }
        self.plugin_names: list[str] = []
        self.plugin_sources: list[dict[str, str]] = []
        self._initial_plugin_sources: list[dict[str, str]] = []
        self.selector_context: dict[str, object] = {}
        self.pre_items: list[dict[str, object]] | None = None
        self.final_raw_ids: list[str] | None = None
        self.deselected_raw_ids: set[str] = set()
        self.phase_reports: list[dict[str, str | None]] = []
        self.errors: list[dict[str, str]] = []
        self._written = False
        self._validated = False
        self._raw_to_relative: dict[str, str | None] = {}
        self._raw_to_source: dict[str, str] = {}
        self._observed_source_digests: dict[str, str] = {}
        self.final_item_rows: list[dict[str, object]] | None = None

    @classmethod
    def from_environment(cls, config: pytest.Config) -> RuntimeWorkloadCollector | None:
        profile_raw = os.environ.get(_PROFILE_ENV)
        receipt_raw = os.environ.get(_RECEIPT_ENV)
        if profile_raw is None and receipt_raw is None:
            return None
        if profile_raw is None or receipt_raw is None:
            raise RuntimeWorkloadError(
                "incomplete_opt_in",
                f"{_PROFILE_ENV} and {_RECEIPT_ENV} must be set together",
            )
        receipt_path = _new_absolute_output(receipt_raw)
        collector = cls(config, profile_raw, receipt_path)
        try:
            mixed = sorted(name for name in _LEGACY_RECEIPT_ENVS if name in os.environ)
            if mixed:
                raise RuntimeWorkloadError(
                    "mixed_receipt_profiles",
                    "runtime workload receipt cannot be combined with C7/timed receipt fields: "
                    + ", ".join(mixed),
                )
            collector._load_profile()
            collector._observe_context()
        except RuntimeWorkloadError as exc:
            collector._record_error(exc.code, str(exc))
            if collector.profile_digest is None:
                try:
                    collector._load_profile()
                except RuntimeWorkloadError as profile_exc:
                    collector._record_error(profile_exc.code, str(profile_exc))
            if not collector.selector_context:
                try:
                    collector._observe_context()
                except RuntimeWorkloadError as context_exc:
                    collector._record_error(context_exc.code, str(context_exc))
            collector._write_receipt(exit_status=int(pytest.ExitCode.USAGE_ERROR))
            raise
        return collector

    def _load_profile(self) -> None:
        path, content = _absolute_regular_file(
            self.profile_path_raw, label="runtime workload profile"
        )
        self.profile_path = path
        self.profile_digest = _sha256(content)
        try:
            raw = json.loads(content.decode("utf-8"), object_pairs_hook=_duplicate_rejecting_object)
        except RuntimeWorkloadError:
            raise
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise RuntimeWorkloadError(
                "invalid_profile_json", f"runtime workload profile is not valid UTF-8 JSON: {exc}"
            ) from exc
        if not isinstance(raw, dict) or set(raw) != {"schema_version", "files"}:
            raise RuntimeWorkloadError(
                "invalid_profile_shape",
                "profile must contain exactly schema_version and files",
            )
        if raw["schema_version"] != _PROFILE_SCHEMA:
            raise RuntimeWorkloadError(
                "unsupported_profile_schema", "unsupported runtime workload profile schema"
            )
        files = raw["files"]
        if not isinstance(files, dict) or not files:
            raise RuntimeWorkloadError(
                "empty_profile", "runtime workload profile must list at least one source file"
            )
        for relative, fields in files.items():
            path_text = _safe_relative_source(relative)
            if not isinstance(fields, dict) or set(fields) != set(_PROFILE_FIELDS):
                raise RuntimeWorkloadError(
                    "invalid_file_profile",
                    f"{path_text} must define exactly: {', '.join(_PROFILE_FIELDS)}",
                )
            normalized_fields: dict[str, str] = {}
            for name in _PROFILE_FIELDS:
                value = fields[name]
                if not isinstance(value, str) or not value.strip() or value != value.strip():
                    raise RuntimeWorkloadError(
                        "invalid_file_profile",
                        f"{path_text} profile field {name} must be a non-empty trimmed string",
                    )
                normalized_fields[name] = value
            source = self.root / path_text
            try:
                absolute = source.absolute()
                resolved = source.resolve(strict=True)
                info = resolved.stat()
                if resolved != absolute or not stat.S_ISREG(info.st_mode):
                    raise RuntimeWorkloadError(
                        "invalid_profile_source",
                        f"profile source is not a canonical regular file: {path_text}",
                    )
                digest = _sha256(resolved.read_bytes())
            except OSError as exc:
                raise RuntimeWorkloadError(
                    "missing_profile_source",
                    f"profile source is missing or unreadable: {path_text}",
                ) from exc
            self.profiles[path_text] = normalized_fields
            self.source_digests[path_text] = digest

    def _observe_context(self) -> None:
        config_path = self.config.inipath
        if config_path is not None:
            path = Path(config_path)
            try:
                resolved = path.resolve(strict=True)
                info = resolved.stat()
                if not stat.S_ISREG(info.st_mode):
                    raise RuntimeWorkloadError(
                        "invalid_pytest_config", "pytest config is not a regular file"
                    )
                self.config_identity = {
                    "path": _relative_identity(resolved, self.root),
                    "sha256": _sha256(resolved.read_bytes()),
                    "status": "read",
                }
            except OSError as exc:
                raise RuntimeWorkloadError(
                    "unreadable_pytest_config", f"cannot read pytest config: {exc}"
                ) from exc

        option = self.config.option
        arguments = [str(item) for item in self.config.invocation_params.args]
        raw_addopts = os.environ.get("PYTEST_ADDOPTS", "")
        try:
            parsed_addopts = shlex.split(raw_addopts)
        except ValueError as exc:
            raise RuntimeWorkloadError(
                "malformed_pytest_addopts", "PYTEST_ADDOPTS cannot be tokenized"
            ) from exc
        self.selector_context = {
            "root_path": str(self.root),
            "working_directory": str(Path.cwd().resolve()),
            "argv": _redact_arguments(arguments),
            "argv_sha256": _sha256(_canonical_json(arguments).encode("utf-8")),
            "keyword_expression": str(getattr(option, "keyword", "") or ""),
            "mark_expression": str(getattr(option, "markexpr", "") or ""),
            "deselect_prefixes": _strings(getattr(option, "deselect", None)),
            "ignored_paths": _strings(getattr(option, "ignore", None)),
            "ignored_globs": _strings(getattr(option, "ignore_glob", None)),
            "collect_only": bool(getattr(option, "collectonly", False)),
            "pytest_addopts": _redact_arguments(parsed_addopts),
            "pytest_addopts_sha256": _sha256(raw_addopts.encode("utf-8")),
            "pytest_plugins_env": os.environ.get("PYTEST_PLUGINS", ""),
            "plugin_autoload_disabled": os.environ.get("PYTEST_DISABLE_PLUGIN_AUTOLOAD") == "1",
            "pythonpath_env_sha256": _sha256(os.environ.get("PYTHONPATH", "").encode("utf-8")),
            "python_import_paths": [str(Path(entry or Path.cwd()).resolve()) for entry in sys.path],
            "testpaths": _strings(self.config.getini("testpaths")),
            "python_files": _strings(self.config.getini("python_files")),
            "python_classes": _strings(self.config.getini("python_classes")),
            "python_functions": _strings(self.config.getini("python_functions")),
        }
        self.plugin_names, self.plugin_sources = _plugin_source_records(self.config, self.root)
        self._initial_plugin_sources = [dict(record) for record in self.plugin_sources]

    def _item_record(self, item: pytest.Item, order: int) -> dict[str, object]:
        raw_node_id = str(item.nodeid)
        item_path = Path(str(item.path))
        try:
            resolved = item_path.resolve(strict=True)
            source_identity = _relative_identity(resolved, self.root)
            relative_path = source_identity if not source_identity.startswith("outside:") else None
            if not resolved.is_file():
                raise RuntimeWorkloadError(
                    "invalid_collected_source", "collected pytest source is not a file"
                )
            if relative_path is not None and relative_path in self.source_digests:
                source_digest = self.source_digests[relative_path]
            else:
                source_key = str(resolved)
                source_digest = self._observed_source_digests.get(source_key)
                if source_digest is None:
                    source_digest = _sha256(resolved.read_bytes())
                    self._observed_source_digests[source_key] = source_digest
        except (OSError, RuntimeWorkloadError) as exc:
            source_identity = "unreadable:" + str(item_path)
            relative_path = None
            source_digest = None
            self._record_error("unreadable_collected_source", str(exc))

        node_id: str | None = None
        if relative_path is not None:
            _, separator, suffix = raw_node_id.partition("::")
            node_id = relative_path + ("::" + suffix if separator else "")
            self._raw_to_relative.setdefault(raw_node_id, node_id)
            self._raw_to_source.setdefault(raw_node_id, source_identity)
        return {
            "node_id": node_id,
            "source_path": source_identity,
            "source_sha256": source_digest,
            "order": order,
            "fixtures": [str(name) for name in getattr(item, "fixturenames", ())],
            "_raw_node_id": raw_node_id,
        }

    def capture_pre_selection(self, items: list[pytest.Item]) -> None:
        if self.pre_items is not None:
            self._record_error(
                "duplicate_collection_snapshot",
                "pytest collection snapshot hook ran more than once",
            )
            return
        self.pre_items = [self._item_record(item, order) for order, item in enumerate(items)]

    def capture_post_selection(self, items: list[pytest.Item]) -> None:
        self.final_raw_ids = [str(item.nodeid) for item in items]
        self.final_item_rows = [self._item_record(item, order) for order, item in enumerate(items)]

    def capture_deselected(self, items: list[pytest.Item]) -> None:
        self.deselected_raw_ids.update(str(item.nodeid) for item in items)

    def capture_collection_report(self, report: pytest.CollectReport) -> None:
        if report.failed:
            self._record_error(
                "pytest_collection_failure",
                f"pytest collection failed for {str(report.nodeid)[:300]}",
            )

    def capture_phase_report(self, report: pytest.TestReport) -> None:
        was_xfail = report.outcome == "passed" and getattr(report, "wasxfail", None) is not None
        outcome = "xpassed" if was_xfail else str(report.outcome)
        raw_id = str(report.nodeid)
        reason = None if outcome == "passed" else f"pytest reported {outcome}"
        self.phase_reports.append(
            {
                "node_id": self._raw_to_relative.get(raw_id),
                "when": str(report.when),
                "outcome": outcome,
                "reason": reason,
            }
        )

    def _record_error(self, code: str, message: str) -> None:
        entry = {"code": code, "message": message[:1000]}
        if entry not in self.errors:
            self.errors.append(entry)

    def _deselection_reason(self, raw_node_id: str) -> str:
        selectors = self.selector_context
        for prefix in selectors.get("deselect_prefixes", []):
            if raw_node_id.startswith(str(prefix)):
                return f"pytest --deselect matched prefix {prefix}"
        active: list[str] = []
        keyword = str(selectors.get("keyword_expression", ""))
        marks = str(selectors.get("mark_expression", ""))
        if keyword:
            active.append(f"-k {keyword}")
        if marks:
            active.append(f"-m {marks}")
        if active:
            return (
                "not retained after collection selection; active selector context: "
                + ", ".join(active)
                + "; exact cause is not exposed by pytest hooks"
            )
        if raw_node_id in self.deselected_raw_ids:
            return "pytest reported deselection; cause is not exposed by the hook"
        return "removed by collection hook; cause is not exposed"

    def validate_collection(self, session: pytest.Session) -> None:
        if self.pre_items is None or self.final_raw_ids is None:
            self._record_error(
                "collection_snapshot_missing", "pytest did not provide both collection snapshots"
            )
        if self.pre_items is None:
            self.pre_items = []
        if self.final_raw_ids is None:
            self.final_raw_ids = [str(item.nodeid) for item in session.items]

        pre_ids = [str(item["_raw_node_id"]) for item in self.pre_items]
        final_ids = list(self.final_raw_ids)
        actual_session_ids = [str(item.nodeid) for item in session.items]
        if actual_session_ids != final_ids:
            self._record_error(
                "post_selection_snapshot_drift",
                "pytest session items changed after the post-selection snapshot",
            )
        for label, ids in (("pre-selection", pre_ids), ("selected", final_ids)):
            duplicates = sorted(node_id for node_id, count in Counter(ids).items() if count > 1)
            if duplicates:
                self._record_error(
                    "duplicate_node_id",
                    f"duplicate {label} pytest node IDs: {', '.join(duplicates[:20])}",
                )

        relative_pre_ids = [
            str(item["node_id"]) for item in self.pre_items if item["node_id"] is not None
        ]
        relative_final_ids = [
            self._raw_to_relative[raw]
            for raw in final_ids
            if self._raw_to_relative.get(raw) is not None
        ]
        for label, ids in (
            ("pre-selection relative", relative_pre_ids),
            ("selected relative", relative_final_ids),
        ):
            duplicates = sorted(node_id for node_id, count in Counter(ids).items() if count > 1)
            if duplicates:
                self._record_error(
                    "duplicate_relative_node_id",
                    f"duplicate {label} node IDs: {', '.join(duplicates[:20])}",
                )
        if self.errors:
            raise RuntimeWorkloadError(
                "collection_incomplete", "pytest collection has unresolved errors"
            )

        initial_paths = {str(item["source_path"]) for item in self.pre_items}
        expected_paths = set(self.profiles)
        missing = sorted(expected_paths - initial_paths)
        outside = sorted(
            path for path in initial_paths - expected_paths if not path.startswith("outside:")
        )
        external = sorted(path for path in initial_paths if path.startswith("outside:"))
        if missing:
            self._record_error(
                "profile_sources_not_collected",
                "profile sources produced no pytest items: "
                + ", ".join(missing)
                + "; exact exclusion cause is not exposed by pytest item hooks",
            )
        if outside or external:
            self._record_error(
                "outside_profile_universe",
                "pytest collected items outside the exact profile universe: "
                + ", ".join((outside + external)[:20]),
            )
        pre_source_by_id = {
            str(item["_raw_node_id"]): str(item["source_path"]) for item in self.pre_items
        }
        changed_sources = sorted(
            str(item["_raw_node_id"])
            for item in self.final_item_rows or ()
            if str(item["_raw_node_id"]) in pre_source_by_id
            and str(item["source_path"]) != pre_source_by_id[str(item["_raw_node_id"])]
        )
        if changed_sources:
            self._record_error(
                "post_selection_source_changed",
                "pytest item source paths changed after the pre-selection snapshot: "
                + ", ".join(changed_sources[:20]),
            )
        new_items = sorted(set(final_ids) - set(pre_ids))
        if new_items:
            self._record_error(
                "post_snapshot_items",
                "pytest selectors added items after the pre-selection snapshot: "
                + ", ".join(new_items[:20]),
            )
        unknown_deselections = sorted(self.deselected_raw_ids - set(pre_ids))
        if unknown_deselections:
            self._record_error(
                "unknown_deselection_ids",
                "pytest reported deselected IDs outside the pre-selection snapshot: "
                + ", ".join(unknown_deselections[:20]),
            )

        for relative, expected_digest in self.source_digests.items():
            try:
                current_digest = _sha256((self.root / relative).read_bytes())
            except OSError:
                current_digest = None
            if current_digest != expected_digest:
                self._record_error(
                    "source_changed_during_collection",
                    f"profile source changed or became unreadable during collection: {relative}",
                )
        if self.errors:
            raise RuntimeWorkloadError(
                "collection_incomplete", "pytest collection is outside or incomplete"
            )
        self._recheck_read_inputs()
        if self.errors:
            raise RuntimeWorkloadError(
                "changed_collection_input", "profile or pytest config changed during collection"
            )
        try:
            self.plugin_names, self.plugin_sources = _plugin_source_records(
                session.config, self.root
            )
        except RuntimeWorkloadError as exc:
            self._record_error(exc.code, str(exc))
            raise RuntimeWorkloadError(
                "unresolved_selector_inputs", "pytest selector inputs are not fully bound"
            ) from exc
        original = {row["path"]: row["sha256"] for row in self._initial_plugin_sources}
        current = {row["path"]: row["sha256"] for row in self.plugin_sources}
        drift = sorted(path for path, digest in original.items() if current.get(path) != digest)
        if drift:
            self._record_error(
                "plugin_source_drift",
                "pytest plugin source changed during collection: " + ", ".join(drift[:20]),
            )
            raise RuntimeWorkloadError(
                "unresolved_selector_inputs", "pytest selector source changed during collection"
            )
        self._validated = True

    def _recheck_read_inputs(self) -> None:
        if self.profile_path is not None and self.profile_digest is not None:
            try:
                current_profile_digest = _sha256(self.profile_path.read_bytes())
            except OSError:
                current_profile_digest = None
            if current_profile_digest != self.profile_digest:
                self._record_error(
                    "profile_changed_during_collection", "profile bytes changed during collection"
                )
        if self.config_identity.get("status") == "read":
            config_path = self.config.inipath
            try:
                current_path = (
                    Path(config_path).resolve(strict=True) if config_path is not None else None
                )
                current_digest = (
                    _sha256(current_path.read_bytes()) if current_path is not None else None
                )
            except OSError:
                current_path = None
                current_digest = None
            if (
                current_path is None
                or _relative_identity(current_path, self.root) != self.config_identity.get("path")
                or current_digest != self.config_identity.get("sha256")
            ):
                self._record_error(
                    "pytest_config_changed", "pytest config bytes or path changed during collection"
                )

    def fail_collection(self, error: RuntimeWorkloadError) -> None:
        self._record_error(error.code, str(error))
        self._write_receipt(exit_status=int(pytest.ExitCode.USAGE_ERROR))

    def _unique_item_rows(self) -> list[dict[str, object]]:
        if self.pre_items is None:
            return []
        ordered_final_ids = self._unique_raw_final_ids()
        final_order = {raw: index for index, raw in enumerate(ordered_final_ids)}
        selected = set(final_order)
        seen: set[str] = set()
        result: list[dict[str, object]] = []
        for item in self.pre_items:
            raw_node_id = str(item["_raw_node_id"])
            node_id = item["node_id"]
            if isinstance(node_id, str) and node_id in seen:
                continue
            if isinstance(node_id, str):
                seen.add(node_id)
            disposition = "selected" if raw_node_id in selected else "deselected"
            reason = (
                "retained after pytest collection selection"
                if disposition == "selected"
                else self._deselection_reason(raw_node_id)
            )
            result.append(
                {
                    "node_id": node_id,
                    "order": item["order"],
                    "pre_selection_order": item["order"],
                    "selection_order": final_order.get(raw_node_id),
                    "source_path": item["source_path"],
                    "source_sha256": item["source_sha256"],
                    "fixtures": item["fixtures"],
                    "disposition": disposition,
                    "reason": reason,
                }
            )
        return result

    def _unique_raw_final_ids(self) -> list[str]:
        result: list[str] = []
        seen: set[str] = set()
        for raw in self.final_raw_ids or ():
            relative = self._raw_to_relative.get(raw)
            identity = relative if relative is not None else raw
            if identity not in seen:
                seen.add(identity)
                result.append(raw)
        return result

    def _identity(self) -> dict[str, object]:
        item_rows = self._unique_item_rows()
        files: dict[str, object] = {}
        for relative, profile in self.profiles.items():
            matching = [row for row in item_rows if row["source_path"] == relative]
            selected_in_final_order = [
                str(self._raw_to_relative[raw])
                for raw in self._unique_raw_final_ids()
                if self._raw_to_relative.get(raw) is not None
                and self._raw_to_source.get(raw) == relative
            ]
            files[relative] = {
                "source_sha256": self.source_digests.get(relative),
                "profile": profile,
                "node_ids": [str(row["node_id"]) for row in matching if row["node_id"] is not None],
                "selected_node_ids": selected_in_final_order,
                "deselected_node_ids": [
                    str(row["node_id"])
                    for row in matching
                    if row["node_id"] is not None and row["disposition"] == "deselected"
                ],
            }
        final_ids = [
            str(self._raw_to_relative[raw])
            for raw in self._unique_raw_final_ids()
            if self._raw_to_relative.get(raw) is not None
        ]
        post_selection_items: list[dict[str, object]] = []
        seen_post_ids: set[str] = set()
        for row in self.final_item_rows or ():
            node_id = row["node_id"]
            if not isinstance(node_id, str) or node_id in seen_post_ids:
                continue
            seen_post_ids.add(node_id)
            post_selection_items.append(
                {
                    "node_id": node_id,
                    "order": row["order"],
                    "source_path": row["source_path"],
                    "source_sha256": row["source_sha256"],
                    "fixtures": row["fixtures"],
                }
            )
        return {
            "schema_version": _IDENTITY_SCHEMA,
            "root_path": str(self.root),
            "profile": {
                "path": str(self.profile_path)
                if self.profile_path is not None
                else self.profile_path_raw,
                "sha256": self.profile_digest,
                "schema_version": _PROFILE_SCHEMA,
            },
            "pytest_config": self.config_identity,
            "runtime_versions": {
                "python": platform.python_version(),
                "pytest": pytest.__version__,
                "pluggy": pluggy.__version__,
            },
            "selection": self.selector_context,
            "loaded_plugins": self.plugin_names,
            "plugin_sources": self.plugin_sources,
            "files": files,
            "items": item_rows,
            "post_selection_items": post_selection_items,
            "unresolved_by_construction": [
                "dynamic fixture requests are not visible in collected fixturenames",
                "source hashes bind file bytes but not runtime loader or transitive import bytes",
                "pytest deselection hooks do not identify the exact responsible filter or plugin",
                "a missing pre-selection item cannot be attributed to one selector from item hooks alone",
            ],
            "pre_selection_node_ids": [
                str(row["node_id"]) for row in item_rows if row["node_id"] is not None
            ],
            "post_selection_node_ids": final_ids,
            "selected_node_ids": final_ids,
            "deselected_node_ids": [
                str(row["node_id"])
                for row in item_rows
                if row["node_id"] is not None and row["disposition"] == "deselected"
            ],
            "errors": self.errors,
        }

    def _execution_observations(
        self,
        identity: dict[str, object],
        *,
        collect_only: bool,
    ) -> list[dict[str, object]]:
        outcomes_by_id: dict[str, set[str]] = {}
        for report in self.phase_reports:
            raw_node_id = report["node_id"]
            if raw_node_id is not None:
                outcomes_by_id.setdefault(raw_node_id, set()).add(str(report["outcome"]))
        item_rows = identity.get("items")
        if not isinstance(item_rows, list):
            return []
        result: list[dict[str, object]] = []
        for item in item_rows:
            if not isinstance(item, dict):
                continue
            raw_node_id = item.get("node_id")
            node_id = raw_node_id if isinstance(raw_node_id, str) else None
            if node_id is None:
                status = "node_id_unresolved"
            elif item.get("disposition") == "deselected":
                status = "not_selected"
            elif collect_only:
                status = "not_executed_collect_only"
            elif self.errors or not self._validated:
                status = "not_started"
            elif outcomes_by_id.get(node_id):
                status = "phase_reports_observed"
            else:
                status = "no_phase_report"
            result.append(
                {
                    "node_id": node_id,
                    "status": status,
                    "phase_outcomes": sorted(outcomes_by_id.get(node_id or "", set())),
                }
            )
        return result

    def _write_receipt(self, *, exit_status: int | None) -> None:
        if self._written:
            return
        if self.receipt_path.exists() or self.receipt_path.is_symlink():
            raise RuntimeWorkloadError(
                "output_exists", "receipt output appeared before it could be written"
            )
        identity = self._identity()
        collection_status = "error" if self.errors else "complete"
        collect_only = bool(getattr(self.config.option, "collectonly", False))
        execution_status = (
            "collect_only_no_execution"
            if collect_only
            else "not_started"
            if self.errors or not self._validated
            else "run_finished"
            if exit_status is not None
            else "not_started"
        )
        body: dict[str, object] = {
            "schema_version": _RECEIPT_SCHEMA,
            "collection_status": collection_status,
            "execution_status": execution_status,
            "pytest_exit_status": exit_status,
            "identity": identity,
            "workload_digest": _sha256(_canonical_json(identity).encode("utf-8")),
            "execution_items": self._execution_observations(identity, collect_only=collect_only),
            "phase_reports": self.phase_reports,
            "errors": self.errors,
        }
        body["receipt_digest"] = _sha256(_canonical_json(body).encode("utf-8"))
        atomic_write_text(self.receipt_path, _canonical_json(body) + "\n")
        self._written = True

    def finish_session(self, session: pytest.Session, exitstatus: int) -> None:
        if self._written:
            return
        if self._validated and self.final_raw_ids != [str(item.nodeid) for item in session.items]:
            self._record_error(
                "post_selection_snapshot_drift",
                "pytest session items changed after collection finished",
            )
            if exitstatus == pytest.ExitCode.OK:
                session.exitstatus = pytest.ExitCode.USAGE_ERROR
                exitstatus = session.exitstatus
        if not self._validated and not self.errors:
            self._record_error(
                "collection_not_validated",
                "pytest ended before the runtime workload collection was validated",
            )
        if self.errors:
            self._record_error(
                "collection_incomplete", "pytest did not establish the complete workload"
            )
        if session.config is not self.config:
            self._record_error(
                "pytest_config_changed", "pytest configuration changed during this collection"
            )
        self._write_receipt(exit_status=int(exitstatus))
