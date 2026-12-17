"""Report source-only Python format and loader syntax facts for the workspace gate.

The inspector never imports or evaluates candidate code. Its rows are findings for
an enclosing measured caller to bind to selected source bytes and runtime evidence.
"""

# PythonBindings inherits ast.NodeVisitor. Its dispatch requires visit_<AST class name>.
# ruff: noqa: N802
from __future__ import annotations

import ast
import io
import tokenize
from pathlib import PurePosixPath

from tools.quality.validation.format_python_bindings import (
    DYNAMIC_EVAL_CALLS,
    DYNAMIC_GETATTR_CALLS,
    DYNAMIC_HASATTR_CALLS,
    DYNAMIC_SETATTR_CALLS,
    IMPORT_CALLS,
    MODULE_PROBE_CALLS,
    PLUGIN_DISCOVERY_CALLS,
    PythonBindings,
)
from tools.quality.validation.source_census_roles import classify_python_source_role

_ROW_STATUSES = frozenset(
    {
        "candidate",
        "legacy",
        "unresolved_by_construction",
        "migration_only",
        "historical",
    }
)
_REMOVED_MODULE = "polisyos.common.migrations.manifest"
_REMOVED_FIELDS = frozenset({"datasetName", "rawHash"})
_HISTORICAL_FORMAT = "record_session_v1"
_REGISTERED_MIGRATIONS = frozenset(
    {
        "migrate_manifest_0_9_to_1_0",
        "migrate_record_session_1_to_2",
    }
)
_RELEVANT_IMPORT_MODULES = frozenset(
    {
        "builtins",
        "csv",
        "importlib",
        "importlib.metadata",
        "importlib.util",
        "json",
        "msgpack",
        "orjson",
        "pkg_resources",
        "pkgutil",
        "pydantic",
        "pickle",
        "runpy",
        "tomllib",
        "tomli",
        "tomli_w",
        "yaml",
    }
)
_READ_CALLS = frozenset(
    {
        "load",
        "loads",
        "read",
        "read1",
        "read_bytes",
        "read_text",
        "read_file",
        "read_json",
        "read_csv",
        "read_parquet",
        "safe_load",
        "model_validate",
        "model_validate_json",
        "parse_obj",
        "parse_raw",
        "from_dict",
        "from_json",
        "deserialize",
        "decode",
        "decode_json",
        "fetchone",
        "fetchall",
    }
)
_WRITE_CALLS = frozenset(
    {
        "dump",
        "dumps",
        "write",
        "write_bytes",
        "write_text",
        "write_file",
        "to_json",
        "to_csv",
        "to_parquet",
        "model_dump",
        "model_dump_json",
        "serialize",
        "encode",
        "encode_json",
        "insert",
        "executemany",
    }
)


def inspect_python(path: str, raw: bytes) -> list[dict[str, object]]:
    """Inventory format, import, and dispatch syntax in one Python source file.

    Args:
        path: Logical product-relative source path.
        raw: Exact source bytes supplied by the measured caller.

    Returns:
        Stable, JSON-serializable syntax rows with kind, line, detail, and status.

    Raises:
        SyntaxError: If source bytes cannot be decoded or parsed as Python.
    """
    normalized = PurePosixPath(path.replace(chr(92), "/")).as_posix().removeprefix("./")
    try:
        encoding, _ = tokenize.detect_encoding(io.BytesIO(raw).readline)
        source = raw.decode(encoding)
    except UnicodeDecodeError as exc:
        raise SyntaxError(f"{path}: source encoding cannot be decoded") from exc

    try:
        tree = ast.parse(source, filename=path, type_comments=True)
    except (RecursionError, ValueError) as exc:
        raise SyntaxError(f"{path}: source cannot be represented as a Python AST") from exc

    visitor = _PythonSyntaxInventory(path=normalized)
    visitor.visit(tree)
    return sorted(
        visitor.rows,
        key=lambda row: (
            int(row["line"]),
            str(row["kind"]),
            str(row["detail"]),
            str(row["status"]),
        ),
    )


class _FunctionFrame:
    def __init__(self, node: ast.FunctionDef | ast.AsyncFunctionDef, qualified_name: str) -> None:
        self.node = node
        self.qualified_name = qualified_name
        self.legacy_signal = False
        self.migration_signal = False
        self.io_calls: list[tuple[ast.Call, str, str]] = []


class _PythonSyntaxInventory(PythonBindings):
    """Collect bounded per-file syntax facts without resolving imports or executing code."""

    def __init__(self, *, path: str) -> None:
        super().__init__()
        self.path = path
        self.rows: list[dict[str, object]] = []
        self.function_stack: list[_FunctionFrame] = []
        self.class_stack: list[str] = []

    def _migration_path(self) -> bool:
        if len(self.function_stack) != 1:
            return False
        return (self.path, self.function_stack[0].qualified_name) in {
            ("src/polisyos/fabric/identity/migrations.py", "migrate_manifest_0_9_to_1_0"),
            (
                "src/polisyos/fabric/data_plane/record_session_migration.py",
                "migrate_record_session_1_to_2",
            ),
        }

    def _historical_path(self) -> bool:
        return (
            self.path.startswith(
                (
                    "tests/_data/",
                    "tests/_golden/",
                    "architecture/baselines/",
                    "docs/archive/",
                    "examples/historical/",
                )
            )
            or "/fixtures/historical/" in self.path
        )

    def _active_source_path(self) -> bool:
        return classify_python_source_role(self.path) == "production_capable"

    def _status(
        self,
        *,
        active_edge: bool = False,
        migration_fact: bool = False,
        unresolved: bool = False,
        historical_fact: bool = False,
    ) -> str:
        if unresolved:
            return "unresolved_by_construction"
        if historical_fact or self._historical_path():
            return "historical"
        if migration_fact and self._migration_path():
            return "migration_only"
        if active_edge and self._active_source_path():
            return "legacy"
        return "candidate"

    def _emit(
        self,
        kind: str,
        node: ast.AST,
        detail: str,
        *,
        active_edge: bool = False,
        migration_fact: bool = False,
        unresolved: bool = False,
        historical_fact: bool = False,
        status: str | None = None,
    ) -> None:
        selected_status = status or self._status(
            active_edge=active_edge,
            migration_fact=migration_fact,
            unresolved=unresolved,
            historical_fact=historical_fact,
        )
        if selected_status not in _ROW_STATUSES:
            raise ValueError(f"unsupported Python inventory status: {selected_status}")
        self.rows.append(
            {
                "kind": kind,
                "line": int(getattr(node, "lineno", 1)),
                "detail": _clip(detail),
                "status": selected_status,
            }
        )

    @staticmethod
    def _removed_module(target: str | None) -> bool:
        return bool(
            target and (target == _REMOVED_MODULE or target.startswith(f"{_REMOVED_MODULE}."))
        )

    def _relative_module(self, node: ast.ImportFrom) -> str:
        if node.level == 0:
            return node.module or ""
        module_path = self.path
        if module_path.startswith("src/"):
            module_path = module_path[4:]
        if module_path.endswith(".py"):
            module_path = module_path[:-3]
        if module_path.endswith("/__init__"):
            package_parts = module_path.split("/")[:-1]
        else:
            package_parts = module_path.split("/")[:-1]
        drop = max(0, node.level - 1)
        if drop:
            package_parts = package_parts[:-drop]
        tail = (node.module or "").split(".") if node.module else []
        return ".".join([*package_parts, *tail])

    def _legacy_field(self, value: str | None) -> bool:
        return value in _REMOVED_FIELDS

    def _mark_legacy(self) -> None:
        if self.function_stack:
            self.function_stack[-1].legacy_signal = True

    def _mark_migration(self) -> None:
        if self.function_stack:
            self.function_stack[-1].migration_signal = True

    def _function_name(self, node: ast.FunctionDef | ast.AsyncFunctionDef) -> str:
        parts = [*self.class_stack, node.name]
        return ".".join(parts)

    def _function_signature(self, frame: _FunctionFrame) -> str:
        node = frame.node
        prefix = "async " if isinstance(node, ast.AsyncFunctionDef) else ""
        try:
            arguments = ast.unparse(node.args)
            result = f"{prefix}def {frame.qualified_name}({arguments})"
            if node.returns is not None:
                result += f" -> {ast.unparse(node.returns)}"
            return result
        except (AttributeError, RecursionError, ValueError):
            return f"{prefix}def {frame.qualified_name}(...)"

    def _enter_callable(self, node: ast.FunctionDef | ast.AsyncFunctionDef | ast.Lambda) -> None:
        for default in (*node.args.defaults, *node.args.kw_defaults):
            if default is not None:
                self.visit(default)
        self.alias_scopes.append(self.alias_scopes[-1].copy())
        self.literal_scopes.append(self.literal_scopes[-1].copy())
        self.plugin_scopes.append(self.plugin_scopes[-1].copy())
        for argument in (
            *node.args.posonlyargs,
            *node.args.args,
            *node.args.kwonlyargs,
        ):
            self.alias_scopes[-1][argument.arg] = None
            self.literal_scopes[-1][argument.arg] = None
            self.plugin_scopes[-1].discard(argument.arg)
        if node.args.vararg:
            self.alias_scopes[-1][node.args.vararg.arg] = None
            self.literal_scopes[-1][node.args.vararg.arg] = None
        if node.args.kwarg:
            self.alias_scopes[-1][node.args.kwarg.arg] = None
            self.literal_scopes[-1][node.args.kwarg.arg] = None

    def _leave_callable(self) -> None:
        self.plugin_scopes.pop()
        self.literal_scopes.pop()
        self.alias_scopes.pop()

    def visit_Lambda(self, node: ast.Lambda) -> None:
        # Defaults are evaluated by the enclosing scope, assignments by the lambda.
        self._enter_callable(node)
        self.visit(node.body)
        self._leave_callable()

    def _visit_scoped_body(self, node: ast.FunctionDef | ast.AsyncFunctionDef) -> None:
        for decorator in node.decorator_list:
            self.visit(decorator)
        for argument in (
            *node.args.posonlyargs,
            *node.args.args,
            *node.args.kwonlyargs,
        ):
            if argument.annotation is not None:
                self.visit(argument.annotation)
        if node.args.vararg and node.args.vararg.annotation:
            self.visit(node.args.vararg.annotation)
        if node.args.kwarg and node.args.kwarg.annotation:
            self.visit(node.args.kwarg.annotation)
        if node.returns is not None:
            self.visit(node.returns)

        self._enter_callable(node)
        frame = _FunctionFrame(node, self._function_name(node))
        self.function_stack.append(frame)
        for statement in node.body:
            self.visit(statement)
        self._leave_callable()

        if frame.legacy_signal:
            self._emit(
                "reader_writer_signature",
                node,
                self._function_signature(frame),
                active_edge=True,
                migration_fact=True,
            )
        elif frame.migration_signal or node.name in _REGISTERED_MIGRATIONS:
            self._emit(
                "registered_migration_signature",
                node,
                self._function_signature(frame),
                migration_fact=True,
            )
        if frame.legacy_signal or frame.migration_signal:
            call_status = self._status(
                active_edge=frame.legacy_signal,
                migration_fact=frame.migration_signal or frame.legacy_signal,
            )
            for call, target, role in frame.io_calls:
                self._emit(
                    "reader_writer_call",
                    call,
                    f"{role} {target} inside {frame.qualified_name}",
                    unresolved=role == "io_unknown",
                    status=None if role == "io_unknown" else call_status,
                )

        self.function_stack.pop()

    def visit_ClassDef(self, node: ast.ClassDef) -> None:
        for decorator in node.decorator_list:
            self.visit(decorator)
        for base in node.bases:
            self.visit(base)
        for keyword in node.keywords:
            self.visit(keyword.value)
        if node.name in {"__getattr__", "__getattribute__"}:
            self._emit(
                "unknown_dynamic_dispatch_definition",
                node,
                f"dynamic attribute hook {node.name}",
                unresolved=True,
            )
        self.class_stack.append(node.name)
        self.alias_scopes.append(self.alias_scopes[-1].copy())
        self.literal_scopes.append(self.literal_scopes[-1].copy())
        self.plugin_scopes.append(self.plugin_scopes[-1].copy())
        for statement in node.body:
            self.visit(statement)
        self.plugin_scopes.pop()
        self.literal_scopes.pop()
        self.alias_scopes.pop()
        self.class_stack.pop()

    def visit_Import(self, node: ast.Import) -> None:
        for imported in node.names:
            local = imported.asname or imported.name.split(".")[0]
            value = imported.name if imported.asname else imported.name.split(".")[0]
            self._assign(local, value, None)
            if self._removed_module(imported.name):
                self._emit(
                    "removed_module_import",
                    node,
                    f"import {imported.name}"
                    + (f" as {imported.asname}" if imported.asname else ""),
                    active_edge=True,
                )
            elif imported.name in _RELEVANT_IMPORT_MODULES or imported.name.startswith(
                "importlib.metadata."
            ):
                self._emit(
                    "direct_module_import",
                    node,
                    f"import {imported.name}"
                    + (f" as {imported.asname}" if imported.asname else ""),
                )

    def visit_ImportFrom(self, node: ast.ImportFrom) -> None:
        module = self._relative_module(node)
        if self._removed_module(module):
            self._emit(
                "removed_module_import",
                node,
                f"from {module} import " + ", ".join(alias.name for alias in node.names),
                active_edge=True,
            )
        elif module == "polisyos.common.migrations" and any(
            alias.name == "manifest" for alias in node.names
        ):
            self._emit(
                "removed_module_import",
                node,
                "from polisyos.common.migrations import manifest",
                active_edge=True,
            )
        if any(alias.name == "*" for alias in node.names) and (
            "migrations" in module or module in {"importlib", "importlib.metadata", "pkgutil"}
        ):
            self._emit(
                "wildcard_import_dispatch",
                node,
                f"from {module} import *",
                unresolved=True,
            )
        for imported in node.names:
            if imported.name == "*":
                continue
            target = f"{module}.{imported.name}" if module else imported.name
            local = imported.asname or imported.name
            self._assign(local, target, None)
            if target.rsplit(".", 1)[-1] in _REGISTERED_MIGRATIONS:
                self._emit(
                    "registered_migration_import",
                    node,
                    f"from {module} import {imported.name}"
                    + (f" as {imported.asname}" if imported.asname else ""),
                    migration_fact=True,
                )
            elif (
                module in _RELEVANT_IMPORT_MODULES
                or module.startswith("importlib.metadata.")
                or target in IMPORT_CALLS
                or target in PLUGIN_DISCOVERY_CALLS
            ):
                self._emit(
                    "direct_symbol_import",
                    node,
                    f"from {module} import {imported.name}"
                    + (f" as {imported.asname}" if imported.asname else ""),
                )

    def visit_Assign(self, node: ast.Assign) -> None:
        self.visit(node.value)
        for target in node.targets:
            self._bind_target(target, node.value)
        for target in node.targets:
            self.visit(target)

    def visit_AnnAssign(self, node: ast.AnnAssign) -> None:
        self.visit(node.annotation)
        if node.value is not None:
            self.visit(node.value)
            self._bind_target(node.target, node.value)
        if isinstance(node.target, ast.Name) and self._legacy_field(node.target.id):
            self._emit(
                "legacy_field_definition",
                node,
                f"annotated field {node.target.id}",
                active_edge=True,
                migration_fact=True,
            )
        elif isinstance(node.target, ast.Name):
            self.alias_scopes[-1][node.target.id] = None
            self.literal_scopes[-1][node.target.id] = None
        self.visit(node.target)

    def visit_NamedExpr(self, node: ast.NamedExpr) -> None:
        self.visit(node.value)
        self._bind_target(node.target, node.value)

    def visit_For(self, node: ast.For) -> None:
        self.visit(node.iter)
        self._bind_target(node.target, ast.Constant(None))
        if isinstance(node.iter, ast.Name) and self._is_plugin_value(node.iter.id):
            for target in ast.walk(node.target):
                if isinstance(target, ast.Name):
                    self.plugin_scopes[-1].add(target.id)
        self.visit(node.target)
        for statement in node.body:
            self.visit(statement)
        for statement in node.orelse:
            self.visit(statement)

    def visit_AsyncFor(self, node: ast.AsyncFor) -> None:
        self.visit_For(node)

    def visit_Constant(self, node: ast.Constant) -> None:
        value = node.value
        if type(value) is not str:
            return
        if value in _REMOVED_FIELDS:
            self._emit("legacy_marker", node, f"wire-field spelling {value!r}")
        elif self._removed_module(value):
            self._emit("legacy_marker", node, f"removed module spelling {value!r}")
        elif _HISTORICAL_FORMAT in value:
            is_fixture = "_data/" in value or value.endswith(".json")
            self._emit(
                "historical_fixture_reference" if is_fixture else "legacy_format_marker",
                node,
                f"historical format spelling {value!r}",
                migration_fact=not is_fixture,
                historical_fact=is_fixture,
            )

    def visit_Subscript(self, node: ast.Subscript) -> None:
        field = self._literal(node.slice)
        if self._legacy_field(field):
            context = self._display(node.value)
            if isinstance(node.ctx, ast.Store):
                kind = "legacy_field_write"
                operation = "write"
            elif isinstance(node.ctx, ast.Del):
                kind = "legacy_field_delete"
                operation = "delete"
            else:
                kind = "legacy_field_read"
                operation = "read"
            self._emit(
                kind,
                node,
                f"{operation} {context}[{field!r}]",
                active_edge=True,
                migration_fact=True,
            )
            self._mark_legacy()
        self.generic_visit(node)

    def visit_Dict(self, node: ast.Dict) -> None:
        for key, value in zip(node.keys, node.values, strict=True):
            field = self._literal(key)
            if self._legacy_field(field):
                self._emit(
                    "legacy_field_output",
                    key if key is not None else node,
                    f"serialized mapping key {field!r}",
                    active_edge=True,
                    migration_fact=True,
                )
                self._mark_legacy()
            if key is not None:
                self.visit(key)
            self.visit(value)

    def visit_Compare(self, node: ast.Compare) -> None:
        field = self._literal(node.left)
        if self._legacy_field(field) and any(
            isinstance(op, (ast.In, ast.NotIn)) for op in node.ops
        ):
            self._emit(
                "legacy_field_probe",
                node,
                f"membership probe for {field!r}",
                active_edge=True,
                migration_fact=True,
            )
            self._mark_legacy()
        self.generic_visit(node)

    def visit_Attribute(self, node: ast.Attribute) -> None:
        resolved = self._resolve(node)
        if self._removed_module(resolved):
            self._emit(
                "removed_module_access",
                node,
                f"attribute access {self._display(node)}",
                active_edge=True,
            )
        if node.attr in _REMOVED_FIELDS:
            if isinstance(node.ctx, ast.Store):
                kind = "legacy_field_write"
                action = "write"
            elif isinstance(node.ctx, ast.Del):
                kind = "legacy_field_delete"
                action = "delete"
            else:
                kind = "legacy_field_read"
                action = "read"
            self._emit(
                kind,
                node,
                f"attribute {action} {self._display(node)}",
                active_edge=True,
                migration_fact=True,
            )
            self._mark_legacy()
        if "importlib.metadata" in (resolved or "") and node.attr == "entry_points":
            self._emit(
                "plugin_discovery",
                node,
                f"metadata entry-point discovery via {self._display(node)}",
                unresolved=True,
            )
        self.generic_visit(node)

    def visit_FunctionDef(self, node: ast.FunctionDef) -> None:  # type: ignore[override]
        if node.name in {"__getattr__", "__getattribute__"}:
            self._emit(
                "unknown_dynamic_dispatch_definition",
                node,
                f"dynamic attribute hook {node.name}",
                unresolved=True,
            )
        self._visit_scoped_body(node)

    def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:  # type: ignore[override]
        if node.name in {"__getattr__", "__getattribute__"}:
            self._emit(
                "unknown_dynamic_dispatch_definition",
                node,
                f"dynamic attribute hook {node.name}",
                unresolved=True,
            )
        self._visit_scoped_body(node)

    def visit_Call(self, node: ast.Call) -> None:
        target = self._resolve(node.func)
        leaf = (
            target.rsplit(".", 1)[-1]
            if target
            else node.func.attr
            if isinstance(node.func, ast.Attribute)
            else ""
        )
        display = self._display(node.func)
        argument = self._call_value(node, 0, ("name", "module_name", "mod_name"))
        imported_name = self._literal(argument) if target in IMPORT_CALLS else None

        if (
            leaf
            in {"import_module", "__import__", "run_module", "run_path", "spec_from_file_location"}
            and target not in IMPORT_CALLS
            and target not in MODULE_PROBE_CALLS
        ):
            self._emit(
                "unknown_dynamic_dispatch",
                node,
                f"unbound module loader {display}",
                unresolved=True,
            )
        if target in IMPORT_CALLS:
            if imported_name is None:
                self._emit(
                    "unknown_dynamic_import",
                    node,
                    f"{display} receives nonliteral module expression {self._display(argument)}",
                    unresolved=True,
                )
            elif self._removed_module(imported_name):
                self._emit(
                    "reflected_removed_module_import",
                    node,
                    f"{display}({imported_name!r})",
                    active_edge=True,
                )
                self._mark_legacy()
            else:
                self._emit(
                    "reflected_import",
                    node,
                    f"{display}({imported_name!r})",
                    unresolved=not isinstance(argument, ast.Constant),
                )

        if (
            target
            and target.startswith("pkgutil.")
            and leaf
            in {
                "iter_modules",
                "walk_packages",
                "find_loader",
                "get_loader",
                "extend_path",
            }
        ):
            self._emit(
                "pkgutil_discovery",
                node,
                f"{display}({self._call_arguments(node)})",
                unresolved=True,
            )
        elif self._is_plugin_discovery(target):
            self._emit(
                "plugin_discovery",
                node,
                f"{display}({self._call_arguments(node)})",
                unresolved=True,
            )

        if target in MODULE_PROBE_CALLS:
            probe_arg = self._call_value(
                node, 0, ("name", "fullname", "module_name", "mod_name", "path_name")
            )
            module_name = self._literal(probe_arg)
            if self._removed_module(module_name):
                self._emit(
                    "removed_module_loader_target",
                    node,
                    f"{display}({module_name!r})",
                    active_edge=True,
                )
            else:
                dynamic = (
                    not node.args or not isinstance(probe_arg, ast.Constant) or module_name is None
                )
                # A literal filesystem path is not bound to an inventoried module.
                if target.endswith(("spec_from_file_location", "module_from_spec", "run_path")):
                    dynamic = True
                self._emit(
                    "dynamic_module_loader",
                    node,
                    f"{display}({self._call_arguments(node)})",
                    unresolved=dynamic,
                )
        if target in DYNAMIC_EVAL_CALLS:
            self._emit(
                "unknown_dynamic_dispatch",
                node,
                f"{display}({self._call_arguments(node)}) evaluates source dynamically",
                unresolved=True,
            )
        if target in DYNAMIC_GETATTR_CALLS:
            attribute = self._literal(node.args[1]) if len(node.args) >= 2 else None
            if attribute in _REMOVED_FIELDS:
                self._emit(
                    "legacy_field_read",
                    node,
                    f"reflected field read {attribute!r}",
                    active_edge=True,
                    migration_fact=True,
                )
                self._mark_legacy()
            elif attribute is None:
                self._emit(
                    "unknown_dynamic_dispatch",
                    node,
                    f"{display} selects an attribute using {self._display(node.args[1]) if len(node.args) >= 2 else 'no name'}",
                    unresolved=True,
                )
            else:
                self._emit(
                    "reflected_attribute",
                    node,
                    f"{display} selects literal attribute {attribute!r}",
                )
        if target in DYNAMIC_HASATTR_CALLS and len(node.args) >= 2:
            attribute = self._literal(node.args[1])
            if self._legacy_field(attribute):
                self._emit(
                    "legacy_field_probe",
                    node,
                    f"reflected presence probe for {attribute!r}",
                    active_edge=True,
                    migration_fact=True,
                )
                self._mark_legacy()
        if target in DYNAMIC_SETATTR_CALLS and len(node.args) >= 3:
            attribute = self._literal(node.args[1])
            if self._legacy_field(attribute):
                self._emit(
                    "legacy_field_write",
                    node,
                    f"reflected field write {attribute!r}",
                    active_edge=True,
                    migration_fact=True,
                )
                self._mark_legacy()

        if leaf in {"get", "pop", "setdefault", "__getitem__", "__setitem__"} and node.args:
            field = self._literal(node.args[0])
            if self._legacy_field(field):
                if leaf == "__setitem__":
                    kind = "legacy_field_write"
                elif leaf == "pop":
                    kind = "legacy_field_delete"
                else:
                    kind = "legacy_field_read"
                self._emit(
                    kind,
                    node,
                    f"mapping {leaf} for {field!r}",
                    active_edge=True,
                    migration_fact=True,
                )
                self._mark_legacy()

        if leaf in _REGISTERED_MIGRATIONS:
            self._emit(
                "registered_offline_migration_call",
                node,
                f"{display}({self._call_arguments(node)})",
                migration_fact=True,
            )
            self._mark_migration()

        entry_points_keyword = next(
            (keyword for keyword in node.keywords if keyword.arg == "entry_points"), None
        )
        if entry_points_keyword is not None:
            groups = self._entry_point_groups(entry_points_keyword.value)
            self._emit(
                "plugin_registration",
                node,
                f"entry_points metadata registration groups={groups}",
            )

        role = self._io_role(leaf, node, target)
        if role is not None:
            if self.function_stack:
                self.function_stack[-1].io_calls.append((node, target or display, role))
            elif self._contains_legacy_payload(node):
                self._emit(
                    "reader_writer_call",
                    node,
                    f"{role} {target or display}",
                    active_edge=True,
                    migration_fact=True,
                )

        if leaf == "load" and isinstance(node.func, ast.Attribute):
            receiver = node.func.value
            if isinstance(receiver, ast.Name) and self._is_plugin_value(receiver.id):
                self._emit(
                    "plugin_load",
                    node,
                    f"entry-point load through {self._display(receiver)}",
                    unresolved=True,
                )
        # An indirect callable can be an importer regardless of its parameter
        # name. A subscript or a call producing the callable is no stronger.
        if (target and target.startswith("<unknown-loader>")) or (
            target is None and isinstance(node.func, (ast.Name, ast.Call, ast.Subscript, ast.IfExp))
        ):
            self._emit(
                "unknown_dynamic_dispatch",
                node,
                f"unresolved indirect call {display}({self._call_arguments(node)})",
                unresolved=True,
            )

        self.generic_visit(node)

    def _contains_legacy_payload(self, node: ast.AST) -> bool:
        for child in ast.walk(node):
            if isinstance(child, ast.Constant) and type(child.value) is str:
                if child.value in _REMOVED_FIELDS or self._removed_module(child.value):
                    return True
                if _HISTORICAL_FORMAT in child.value:
                    return True
        return False

    def _entry_point_groups(self, node: ast.AST) -> str:
        if isinstance(node, ast.Dict):
            groups = [self._literal(key) for key in node.keys if key is not None]
            values = [value for value in groups if value is not None]
            if values:
                return ",".join(sorted(set(values)))
        return "unresolved"

    def _io_role(self, leaf: str, call: ast.Call, target: str | None) -> str | None:
        if leaf in _READ_CALLS:
            return "reader"
        if leaf in _WRITE_CALLS:
            return "writer"
        if leaf != "open":
            return None
        if target == "os.open":
            return "io_unknown"
        mode_node = self._open_mode_node(call, target)
        if mode_node is None:
            return "reader"
        mode = self._literal(mode_node)
        if mode is None:
            return "io_unknown"
        if "+" in mode:
            return "reader_writer"
        if any(flag in mode for flag in "wax"):
            return "writer"
        return "reader"

    def _open_mode_node(self, node: ast.Call, target: str | None) -> ast.AST | None:
        for keyword in node.keywords:
            if keyword.arg == "mode":
                return keyword.value
        standard_open = {"open", "builtins.open", "io.open", "gzip.open", "bz2.open", "lzma.open"}
        index = 1 if target in standard_open else 0
        return node.args[index] if len(node.args) > index else None

    def _call_value(
        self, node: ast.Call, index: int, keyword_names: tuple[str, ...]
    ) -> ast.AST | None:
        if len(node.args) > index:
            return node.args[index]
        for keyword in node.keywords:
            if keyword.arg in keyword_names:
                return keyword.value
        return None

    def _call_arguments(self, node: ast.Call) -> str:
        parts = [self._display(argument) for argument in node.args[:3]]
        parts.extend(
            f"{keyword.arg}={self._display(keyword.value)}"
            for keyword in node.keywords[:3]
            if keyword.arg
        )
        if len(node.args) + len(node.keywords) > 6:
            parts.append("…")
        return ", ".join(parts)

    def _display(self, node: ast.AST | None) -> str:
        if node is None:
            return "<unknown>"
        try:
            text = ast.unparse(node)
        except (AttributeError, RecursionError, ValueError):
            text = type(node).__name__
        return " ".join(text.split())


def _clip(value: str, limit: int = 360) -> str:
    compact = " ".join(value.split())
    return compact if len(compact) <= limit else compact[: limit - 1] + "…"
