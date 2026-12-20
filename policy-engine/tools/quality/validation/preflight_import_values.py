"""Track guarded import values and immutable type and path bindings."""

from __future__ import annotations

import ast
from collections.abc import Mapping
from dataclasses import dataclass, replace
from dataclasses import fields as dataclass_fields
from pathlib import Path
from typing import Literal

DYNAMIC_CALL_NAMES = {
    "importlib.import_module",
    "__import__",
    "pkgutil.iter_modules",
    "pkgutil.walk_packages",
    "importlib.resources.files",
    "importlib.metadata.entry_points",
    "metadata.entry_points",
    "pkg_resources.iter_entry_points",
    "list_entry_points",
}
_DYNAMIC_IMPORT_GUARDED_ROOTS = frozenset(
    {"importlib", "metadata", "pkgutil", "pkg_resources", "__import__", "list_entry_points"}
)
_DYNAMIC_IMPORT_MODULE_PREFIXES = frozenset(
    {
        "importlib",
        "importlib.metadata",
        "importlib.resources",
        "metadata",
        "pkgutil",
        "pkg_resources",
    }
)
_DYNAMIC_IMPORT_CALLABLE_NAMES = frozenset(
    {
        "import_module",
        "__import__",
        "iter_modules",
        "walk_packages",
        "files",
        "entry_points",
        "iter_entry_points",
        "list_entry_points",
    }
)
_DYNAMIC_IMPORT_TEMPORAL_CALLABLES = DYNAMIC_CALL_NAMES | frozenset(
    {
        "builtins.eval",
        "builtins.exec",
        "builtins.getattr",
        "builtins.globals",
        "builtins.locals",
        "builtins.vars",
    }
)
_DYNAMIC_ITERABLE_CONSTRUCTORS = frozenset({"frozenset", "list", "set", "sorted", "tuple"})
_DYNAMIC_CAPABILITY_PREDICATES = frozenset({"callable", "isinstance", "issubclass"})
_DYNAMIC_MODULE_NAMESPACE_FACTORIES = frozenset(
    {"builtins.globals", "builtins.locals", "builtins.vars"}
)
_DYNAMIC_COMPREHENSION_VALUE_LIMIT = 1024


@dataclass(frozen=True, slots=True)
class _DynamicSourceNodeLocator:
    """Exact selected-source identity for one AST node without retaining its tree."""

    path: Path
    relative_path: str
    content_sha256: str
    node_type: str
    node_name: str | None
    lineno: int
    col_offset: int
    end_lineno: int | None
    end_col_offset: int | None
    structure_sha256: str


@dataclass(frozen=True, slots=True)
class _DynamicSourceCodeOrigin:
    """Selected immutable code identity, separate from a mutable function object."""

    identity: str
    context_identity: str
    content_sha256: str
    source_module: str
    relative_path: str
    node_locator: _DynamicSourceNodeLocator
    free_variables: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class _DynamicGroupedStringMap:
    """Source-owned string routes retained in declaration order without expanding choices."""

    group_origin: str
    groups: tuple[tuple[str, tuple[str, ...]], ...]
    overrides: tuple[tuple[str, str], ...] = ()

    def lookup(self, symbol: str) -> str | None:
        for name, module in reversed(self.overrides):
            if name == symbol:
                return module
        for module, names in reversed(self.groups):
            if symbol in names:
                return module
        return None


@dataclass(frozen=True, slots=True)
class _DynamicImportBinding:
    """A bounded source-level binding fact for the dynamic-import collector."""

    kind: Literal[
        "module",
        "callable",
        "source_function",
        "source_method",
        "source_code",
        "reconstructed_function",
        "source_closure",
        "unknown",
        "unbound",
        "other",
        "ambiguous",
        "sequence",
        "iterable",
        "mapping",
        "union",
        "string",
        "namespace",
        "object",
        "pathlib_path",
        "builtin_int",
        "builtin_float",
        "builtin_bytes",
        "builtin_str",
        "os_stat_result",
        "argument_parser",
        "type",
        "boolean",
        "none",
    ]
    name: str | None = None
    guarded: bool = False
    items: tuple[_DynamicImportBinding, ...] | None = None
    values: tuple[_DynamicImportBinding, ...] | None = None
    receiver: _DynamicImportBinding | None = None
    boolean: bool | None = None
    component_names: tuple[str | None, ...] | None = None
    origin_name: str | None = None
    immutable: bool = False
    literal_key: object | None = None
    literal_key_known: bool = False
    element: _DynamicImportBinding | None = None
    sequence_type: Literal["list", "tuple"] | None = None
    source_arguments: tuple[_DynamicImportBinding, ...] | None = None
    source_keyword_names: tuple[str | None, ...] | None = None
    importer_origins: tuple[str, ...] = ()
    namespace_origins: tuple[str, ...] = ()
    unresolved_importer_origins: tuple[str, ...] = ()
    temporal_callable_origins: tuple[str, ...] = ()
    module_registry_origins: tuple[str, ...] = ()
    module_registry_names: tuple[str, ...] | None = ()
    module_registry_complete: bool = True
    code_origin: _DynamicSourceCodeOrigin | None = None
    globals_owner: str | None = None
    function_builtins: _DynamicImportBinding | None = None
    closure_names: tuple[str, ...] = ()
    source_execution_origins: tuple[str, ...] = ()
    opaque_payload_origins: tuple[str, ...] = ()
    callable_result_unresolved: bool = False
    grouped_string_map: _DynamicGroupedStringMap | None = None
    mapping_allocation: _DynamicSourceNodeLocator | int | None = None
    passive_native_type: Literal["function", "text", "compiled_code"] | None = None

    def __post_init__(self) -> None:
        self._normalize_negative_execution()

    def _normalize_negative_execution(self) -> None:
        """Make executable uncertainty visible to every existing guarded transfer.

        This is negative capability only. Exact code admission still belongs to the
        selected-source constructor/invocation checks. A guarded unknown has no
        trustworthy body identity, including when a legacy fallback discarded it.
        """
        executable_kinds = {
            "source_method",
            "source_code",
            "reconstructed_function",
            "source_closure",
        }
        origins = set(self.source_execution_origins)
        opaque_origins = set(self.opaque_payload_origins)
        if self.kind in executable_kinds:
            origin = self.code_origin
            origins.add(
                f"{origin.context_identity}:{origin.identity}" if origin is not None else self.kind
            )
        # Derive the entire carrier set from the dataclass, not a second hand-maintained
        # list of binding fields. All normal construction and replace() pass here.
        pending = [
            getattr(self, field.name)
            for field in dataclass_fields(self)
            if field.name != "receiver" or self.kind == "callable"
        ]
        seen: set[int] = {id(self)}
        while pending:
            value = pending.pop()
            if isinstance(value, _DynamicImportBinding):
                if id(value) in seen:
                    continue
                seen.add(id(value))
                origins.update(value.source_execution_origins)
                opaque_origins.update(value.opaque_payload_origins)
                if value.kind in executable_kinds:
                    origin = value.code_origin
                    origins.add(
                        f"{origin.context_identity}:{origin.identity}"
                        if origin is not None
                        else value.kind
                    )
                # Immutable children are canonical by their own construction. Their
                # aggregate origins are the induction step; rewalking dependency graphs
                # would confuse an analysis receiver with a runtime payload and cost O(n²).
            elif isinstance(value, (tuple, list)):
                pending.extend(value)
            elif isinstance(value, dict):
                pending.extend(value.keys())
                pending.extend(value.values())
        if origins or opaque_origins:
            object.__setattr__(self, "guarded", True)
        if opaque_origins:
            object.__setattr__(self, "opaque_payload_origins", tuple(sorted(opaque_origins)))
        if origins:
            object.__setattr__(self, "source_execution_origins", tuple(sorted(origins)))


@dataclass(frozen=True, slots=True)
class _DynamicNamespaceOwnerResolution:
    """Classify a namespace receiver against the selected source context."""

    kind: Literal["selected", "nonselected", "unresolved", "not_namespace"]
    module: str | None = None


def _dynamic_source_class_origins(
    binding: _DynamicImportBinding,
) -> frozenset[str]:
    """Find source class objects carried by one bounded binding value."""
    origins: set[str] = set()
    pending = [binding]
    seen: set[int] = set()
    while pending:
        current = pending.pop()
        identity = id(current)
        if identity in seen:
            continue
        seen.add(identity)
        if (
            current.kind == "other"
            and current.origin_name is not None
            and current.origin_name.startswith("polisyos.")
        ):
            origins.add(current.origin_name)
        pending.extend(current.items or ())
        pending.extend(current.values or ())
        if current.receiver is not None:
            pending.append(current.receiver)
    return frozenset(origins)


def _dynamic_source_object_origins(
    binding: _DynamicImportBinding,
) -> frozenset[str]:
    """Find source class identities whose constructed instances are carried by a value."""
    origins: set[str] = set()
    pending = [binding]
    seen: set[int] = set()
    while pending:
        current = pending.pop()
        identity = id(current)
        if identity in seen:
            continue
        seen.add(identity)
        if current.kind == "object" and current.origin_name is not None:
            origins.add(current.origin_name)
        pending.extend(current.items or ())
        pending.extend(current.values or ())
        if current.receiver is not None:
            pending.append(current.receiver)
    return frozenset(origins)


@dataclass(frozen=True, slots=True)
class _DynamicImportSite:
    """A source-owned dynamic importer call with its exact AST identity."""

    node: ast.Call
    call_name: str


@dataclass(frozen=True, slots=True)
class _PendingDynamicImportScope:
    node: ast.AST
    environment_at_definition: Mapping[str, _DynamicImportBinding]
    importer_binding_mutations: Mapping[str, int]


class _DefinitionTimeCallVisitor(ast.NodeVisitor):
    """Find calls evaluated while a deferred source scope is being defined."""

    def __init__(self, *, future_annotations: bool) -> None:
        self.future_annotations = future_annotations
        self.found_call = False
        self.calls: list[ast.Call] = []

    def visit_Call(self, node: ast.Call) -> None:
        self.found_call = True
        self.calls.append(node)
        self.generic_visit(node)

    def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
        self._visit_function_definition_expressions(node)

    def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
        self._visit_function_definition_expressions(node)

    def visit_Lambda(self, node: ast.Lambda) -> None:
        self._visit_defaults(node.args)

    def visit_GeneratorExp(self, node: ast.GeneratorExp) -> None:
        if node.generators:
            self.visit(node.generators[0].iter)

    def visit_TypeAlias(self, node: ast.TypeAlias) -> None:
        # PEP 695 alias values are lazy and do not execute at this statement.
        del node

    def visit_AnnAssign(self, node: ast.AnnAssign) -> None:
        if not self.future_annotations:
            self.visit(node.annotation)
        if node.value is not None:
            self.visit(node.value)

    def _visit_function_definition_expressions(
        self, node: ast.FunctionDef | ast.AsyncFunctionDef
    ) -> None:
        for decorator in node.decorator_list:
            self.visit(decorator)
        self._visit_defaults(node.args)
        if not self.future_annotations:
            for argument in (
                *node.args.posonlyargs,
                *node.args.args,
                *node.args.kwonlyargs,
                *((node.args.vararg,) if node.args.vararg else ()),
                *((node.args.kwarg,) if node.args.kwarg else ()),
            ):
                if argument.annotation is not None:
                    self.visit(argument.annotation)
            if node.returns is not None:
                self.visit(node.returns)

    def _visit_defaults(self, arguments: ast.arguments) -> None:
        for expression in (*arguments.defaults, *arguments.kw_defaults):
            if expression is not None:
                self.visit(expression)


@dataclass(frozen=True, slots=True)
class _DynamicImportFunctionSummary:
    """A module-local function and its exact definition-time default values."""

    defaults: Mapping[str, _DynamicImportBinding]
    node_locator: _DynamicSourceNodeLocator | None = None
    node_without_source_context: ast.FunctionDef | ast.AsyncFunctionDef | None = None
    stdlib_lru_cache_wrapper: bool = False


_DYNAMIC_UNKNOWN = _DynamicImportBinding("unknown")
_DYNAMIC_UNBOUND = _DynamicImportBinding("unbound")
_DYNAMIC_OTHER = _DynamicImportBinding("other")
_DYNAMIC_AMBIGUOUS = _DynamicImportBinding("ambiguous", guarded=True)
_DYNAMIC_DEFERRED = _DynamicImportBinding("ambiguous")
_DYNAMIC_NONE = _DynamicImportBinding("none")
_DYNAMIC_PATH = _DynamicImportBinding("pathlib_path", "pathlib.Path")
_DYNAMIC_BUILTIN_INT = _DynamicImportBinding("builtin_int")
_DYNAMIC_BUILTIN_FLOAT = _DynamicImportBinding("builtin_float")
_DYNAMIC_BUILTIN_BYTES = _DynamicImportBinding("builtin_bytes")
_DYNAMIC_BUILTIN_STR = _DynamicImportBinding("builtin_str")
_DYNAMIC_NATIVE_UTF8 = replace(_DYNAMIC_BUILTIN_BYTES, origin_name="builtins.str.encode")
_DYNAMIC_NATIVE_UTF8_LENGTH = replace(_DYNAMIC_BUILTIN_INT, origin_name="builtins.len")
_DYNAMIC_PASSIVE_COMPILER_ORIGIN = "passive_compiled_code"
_DYNAMIC_PASSIVE_COMPILED_CODE = _DynamicImportBinding(
    "other",
    passive_native_type="compiled_code",
    source_execution_origins=(_DYNAMIC_PASSIVE_COMPILER_ORIGIN,),
)
_DYNAMIC_STAT_RESULT = _DynamicImportBinding("os_stat_result", "os.stat_result")
_DYNAMIC_PATH_METHOD_RESULTS: Mapping[str, _DynamicImportBinding] = {
    "absolute": _DYNAMIC_PATH,
    "expanduser": _DYNAMIC_PATH,
    "relative_to": _DYNAMIC_PATH,
    "resolve": _DYNAMIC_PATH,
    "with_name": _DYNAMIC_PATH,
    "with_stem": _DYNAMIC_PATH,
    "with_suffix": _DYNAMIC_PATH,
    "stat": _DYNAMIC_STAT_RESULT,
    "chmod": _DYNAMIC_NONE,
    "write_bytes": _DYNAMIC_BUILTIN_INT,
    "write_text": _DYNAMIC_BUILTIN_INT,
    "read_bytes": _DYNAMIC_BUILTIN_BYTES,
    "read_text": _DYNAMIC_BUILTIN_STR,
    "mkdir": _DYNAMIC_NONE,
}
_DYNAMIC_PATH_METHOD_ARGUMENTS: Mapping[str, tuple[frozenset[str], ...]] = {
    "absolute": (),
    "expanduser": (),
    "relative_to": (frozenset({"pathlib_path", "string", "builtin_str"}),),
    "resolve": (),
    "with_name": (frozenset({"string", "builtin_str"}),),
    "with_stem": (frozenset({"string", "builtin_str"}),),
    "with_suffix": (frozenset({"string", "builtin_str"}),),
    "stat": (),
    "chmod": (frozenset({"builtin_int"}),),
    "write_bytes": (frozenset({"builtin_bytes"}),),
    "write_text": (frozenset({"string", "builtin_str"}),),
    "read_bytes": (),
    "read_text": (),
    "mkdir": (),
}
_DYNAMIC_PATH_METHOD_KEYWORDS: Mapping[str, Mapping[str, frozenset[str]]] = {
    "resolve": {"strict": frozenset({"boolean"})},
    "mkdir": {
        "mode": frozenset({"builtin_int"}),
        "parents": frozenset({"boolean"}),
        "exist_ok": frozenset({"boolean"}),
    },
    "stat": {"follow_symlinks": frozenset({"boolean"})},
    "chmod": {"follow_symlinks": frozenset({"boolean"})},
    "write_text": {
        "encoding": frozenset({"string", "builtin_str", "none"}),
        "errors": frozenset({"string", "builtin_str", "none"}),
        "newline": frozenset({"string", "builtin_str", "none"}),
    },
    "read_text": {
        "encoding": frozenset({"string", "builtin_str", "none"}),
        "errors": frozenset({"string", "builtin_str", "none"}),
        "newline": frozenset({"string", "builtin_str", "none"}),
    },
}
_DYNAMIC_TYPE_CHECKING_MODULE_ORIGIN = "typing-type-checking-module"
_DYNAMIC_TYPE_CHECKING_VALUE_ORIGIN = "typing-type-checking-value"
_DYNAMIC_TYPE_CHECKING_MODULES = frozenset({"typing", "typing_extensions"})
_DYNAMIC_LRU_CACHE_FACTORY = "functools.lru_cache"
_DYNAMIC_LRU_CACHE_MODULES = frozenset({"functools", "_functools"})
_DYNAMIC_LRU_CACHE_METHODS = frozenset({"cache_clear", "cache_info"})
