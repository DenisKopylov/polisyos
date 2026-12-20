"""Collect source context, lazy exports and module hook observations."""

from __future__ import annotations

import ast
import hashlib
from collections import OrderedDict
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from dataclasses import field as dataclass_field
from pathlib import Path

from tools.quality.validation.decomposition_preflight_scope_bindings import (
    _scope_local_bindings,
)
from tools.quality.validation.preflight_import_values import (
    _DynamicImportBinding,
    _DynamicSourceNodeLocator,
)
from tools.quality.validation.preflight_namespace_values import (
    _dynamic_binding_literal_key_value,
)
from tools.quality.validation.preflight_scope_effects import (
    _dynamic_source_label,
)


@dataclass(frozen=True)
class _DynamicImportSourceMember:
    """One selected source path and its exact, content-pinned input bytes."""

    path: Path
    relative_path: str
    content_sha256: str
    source_bytes: bytes


@dataclass(frozen=True)
class _DynamicImportSourceContext:
    """Invocation-local identity, pinned inputs, and bounded parsed-tree reuse."""

    identity: str
    members: tuple[_DynamicImportSourceMember, ...]
    type_checking_effects: tuple[tuple[str, frozenset[str]], ...] | None = None
    source_class_effects: frozenset[str] | None = None
    module_namespace_effects: tuple[tuple[str, tuple[str, ...] | None], ...] | None = None
    source_mapping_effects: frozenset[str] | None = None
    tree_cache_limit: int = 16
    repo_root: Path | None = None
    _members_by_path: Mapping[Path, _DynamicImportSourceMember] = dataclass_field(
        default_factory=dict,
        init=False,
        compare=False,
        repr=False,
    )
    _tree_cache: OrderedDict[Path, ast.Module] = dataclass_field(
        default_factory=OrderedDict,
        compare=False,
        repr=False,
    )
    _active_trees: dict[Path, tuple[ast.Module, int]] = dataclass_field(
        default_factory=dict,
        compare=False,
        repr=False,
    )

    def __post_init__(self) -> None:
        object.__setattr__(
            self, "_members_by_path", {member.path: member for member in self.members}
        )
        if self.tree_cache_limit < 1:
            raise ValueError("dynamic import AST cache limit must be positive")

    def member_for_path(self, path: Path) -> _DynamicImportSourceMember | None:
        """Return the selected member for one exact physical path."""
        return self._members_by_path.get(path)

    def tree_for(self, member: _DynamicImportSourceMember) -> ast.Module:
        """Return a parsed tree from pinned bytes, retaining only a bounded LRU."""
        from tools.quality.validation import decomposition_preflight as preflight

        selected = self._members_by_path.get(member.path)
        if selected is not member:
            raise preflight.DynamicImportCollectionError(
                f"{member.relative_path}: source member is outside the selected context"
            )
        active = self._active_trees.get(member.path)
        if active is not None:
            return active[0]
        cached = self._tree_cache.get(member.path)
        if cached is not None:
            self._tree_cache.move_to_end(member.path)
            return cached
        try:
            source = member.source_bytes.decode("utf-8")
            tree = ast.parse(source, filename=str(member.path))
        except (SyntaxError, UnicodeError, ValueError, RecursionError) as error:
            raise preflight.DynamicImportCollectionError(
                f"{member.relative_path}: {type(error).__name__}: {error}"
            ) from error
        self._tree_cache[member.path] = tree
        while len(self._tree_cache) > self.tree_cache_limit:
            self._tree_cache.popitem(last=False)
        return tree

    def activate_tree(self, member: _DynamicImportSourceMember, tree: ast.Module) -> None:
        """Pin one selected AST root for the duration of an active scan."""
        from tools.quality.validation import decomposition_preflight as preflight

        if self._members_by_path.get(member.path) is not member:
            raise preflight.DynamicImportCollectionError(
                f"{member.relative_path}: source member is outside the selected context"
            )
        active = self._active_trees.get(member.path)
        if active is None:
            self._active_trees[member.path] = (tree, 1)
        elif active[0] is tree:
            self._active_trees[member.path] = (tree, active[1] + 1)
        else:
            raise preflight.DynamicImportCollectionError(
                f"{member.relative_path}: active source tree identity changed during scan"
            )

    def deactivate_tree(self, member: _DynamicImportSourceMember, tree: ast.Module) -> None:
        """Release one active scan's strong root pin."""
        from tools.quality.validation import decomposition_preflight as preflight

        active = self._active_trees.get(member.path)
        if active is None or active[0] is not tree:
            raise preflight.DynamicImportCollectionError(
                f"{member.relative_path}: active source tree pin is unbalanced"
            )
        if active[1] == 1:
            del self._active_trees[member.path]
        else:
            self._active_trees[member.path] = (tree, active[1] - 1)

    def tree_for_path(self, path: Path) -> ast.Module | None:
        """Return a selected parsed tree, or ``None`` for an unselected path."""
        member = self.member_for_path(path)
        return self.tree_for(member) if member is not None else None

    def node_locator(
        self,
        member: _DynamicImportSourceMember,
        node: ast.AST,
    ) -> _DynamicSourceNodeLocator | None:
        """Bind a node to exact selected bytes using structure and full location."""
        selected = self._members_by_path.get(member.path)
        if selected is not member:
            return None
        lineno = getattr(node, "lineno", None)
        col_offset = getattr(node, "col_offset", None)
        if not isinstance(lineno, int) or not isinstance(col_offset, int):
            return None
        structure = ast.dump(node, annotate_fields=True, include_attributes=False)
        locator = _DynamicSourceNodeLocator(
            path=member.path,
            relative_path=member.relative_path,
            content_sha256=member.content_sha256,
            node_type=type(node).__name__,
            node_name=getattr(node, "name", None),
            lineno=lineno,
            col_offset=col_offset,
            end_lineno=getattr(node, "end_lineno", None),
            end_col_offset=getattr(node, "end_col_offset", None),
            structure_sha256=hashlib.sha256(structure.encode("utf-8")).hexdigest(),
        )
        return locator

    def resolve_node(
        self,
        locator: _DynamicSourceNodeLocator,
    ) -> ast.AST | None:
        """Resolve a node only from the same selected path, digest, and structure."""
        member = self.member_for_path(locator.path)
        if (
            member is None
            or member.relative_path != locator.relative_path
            or member.content_sha256 != locator.content_sha256
        ):
            return None
        tree = self.tree_for(member)
        match: ast.AST | None = None
        for candidate in ast.walk(tree):
            if (
                type(candidate).__name__ != locator.node_type
                or getattr(candidate, "name", None) != locator.node_name
                or getattr(candidate, "lineno", None) != locator.lineno
                or getattr(candidate, "col_offset", None) != locator.col_offset
                or getattr(candidate, "end_lineno", None) != locator.end_lineno
                or getattr(candidate, "end_col_offset", None) != locator.end_col_offset
            ):
                continue
            structure = ast.dump(candidate, annotate_fields=True, include_attributes=False)
            if hashlib.sha256(structure.encode("utf-8")).hexdigest() != locator.structure_sha256:
                continue
            if match is not None:
                return None
            match = candidate
        return match


@dataclass(frozen=True)
class _DynamicImportModuleExecutionSnapshot:
    """Immutable post-module namespace for one exact selected source member."""

    hook: _DynamicImportBinding | None
    namespace: tuple[tuple[str, _DynamicImportBinding], ...]
    namespace_complete: bool
    written_names: frozenset[str]


def _dynamic_source_node_identity(
    node: ast.AST, path: Path, context: _DynamicImportSourceContext | None
) -> _DynamicSourceNodeLocator | int:
    """Bind a source site to the selected bytes or the retained AST for this scan."""
    if context is not None and (member := context.member_for_path(path)) is not None:
        locator = context.node_locator(member, node)
        if locator is not None:
            return locator
    return id(node)


class _DynamicHookRuntimeReadCollector(ast.NodeVisitor):
    """Collect names read while a hook body executes, excluding postponed annotations."""

    def __init__(self, *, future_annotations: bool) -> None:
        self.future_annotations = future_annotations
        self.scope_kind = "function"
        self.read_names: set[str] = set()

    def visit_Name(self, node: ast.Name) -> None:
        if isinstance(node.ctx, ast.Load):
            self.read_names.add(node.id)

    def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
        self._visit_function_definition(node)

    def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
        self._visit_function_definition(node)

    def _visit_function_definition(self, node: ast.FunctionDef | ast.AsyncFunctionDef) -> None:
        for expression in (*node.decorator_list, *node.args.defaults):
            self.visit(expression)
        for expression in node.args.kw_defaults:
            if expression is not None:
                self.visit(expression)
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
        previous_scope = self.scope_kind
        self.scope_kind = "function"
        try:
            for statement in node.body:
                self.visit(statement)
        finally:
            self.scope_kind = previous_scope

    def visit_ClassDef(self, node: ast.ClassDef) -> None:
        for expression in (*node.decorator_list, *node.bases):
            self.visit(expression)
        for keyword in node.keywords:
            self.visit(keyword.value)
        previous_scope = self.scope_kind
        self.scope_kind = "class"
        try:
            for statement in node.body:
                self.visit(statement)
        finally:
            self.scope_kind = previous_scope

    def visit_AnnAssign(self, node: ast.AnnAssign) -> None:
        if self.scope_kind == "class" and not self.future_annotations:
            self.visit(node.annotation)
        if node.value is not None:
            self.visit(node.value)

    def visit_Lambda(self, node: ast.Lambda) -> None:
        for expression in (*node.args.defaults, *node.args.kw_defaults):
            if expression is not None:
                self.visit(expression)
        self.visit(node.body)

    def visit_TypeAlias(self, node: ast.TypeAlias) -> None:
        # Type alias values are lazy and do not execute while the hook body runs.
        del node


def _dynamic_hook_global_names(
    hook: ast.FunctionDef | ast.AsyncFunctionDef,
    *,
    future_annotations: bool,
) -> frozenset[str]:
    """Return module names read by a PEP 562 hook body under its annotation mode."""
    local_names, global_names, nonlocal_names = _scope_local_bindings(hook.body)
    local_names.update(
        argument.arg
        for argument in (
            *hook.args.posonlyargs,
            *hook.args.args,
            *hook.args.kwonlyargs,
            *((hook.args.vararg,) if hook.args.vararg else ()),
            *((hook.args.kwarg,) if hook.args.kwarg else ()),
        )
    )
    collector = _DynamicHookRuntimeReadCollector(future_annotations=future_annotations)
    for statement in hook.body:
        collector.visit(statement)
    return frozenset((collector.read_names - local_names - nonlocal_names) | global_names)


def _dynamic_read_source_context(
    paths: Sequence[Path],
    *,
    tree_cache_limit: int = 16,
    repo_root: Path | None = None,
) -> _DynamicImportSourceContext:
    """Pin every selected input and preflight syntax without retaining every AST."""
    from tools.quality.validation import decomposition_preflight as preflight

    # Bind module lookup to the same root as the selected files. A later
    # lookup must not fall back to SRC_ROOT captured at module import time.
    repo_root = (preflight.REPO_ROOT if repo_root is None else repo_root).absolute()
    if tree_cache_limit < 1:
        raise ValueError("dynamic import AST cache limit must be positive")
    members: list[_DynamicImportSourceMember] = []
    identity = hashlib.sha256()
    for path in paths:
        relative_path = _dynamic_source_label(path, repo_root=repo_root)
        try:
            content = path.read_bytes()
            source = content.decode("utf-8")
            tree = ast.parse(source, filename=str(path))
        except (OSError, SyntaxError, UnicodeError, ValueError, RecursionError) as error:
            raise preflight.DynamicImportCollectionError(
                f"{relative_path}: {type(error).__name__}: {error}"
            ) from error
        digest = hashlib.sha256(content).hexdigest()
        identity.update(relative_path.encode("utf-8"))
        identity.update(b"\0")
        identity.update(bytes.fromhex(digest))
        members.append(_DynamicImportSourceMember(path, relative_path, digest, content))
        # Syntax remains preflighted in original path order, but parsed trees are
        # reconstructed from these exact bytes only when a consumer needs them.
        del tree, source
    return _DynamicImportSourceContext(
        identity.hexdigest(),
        tuple(members),
        tree_cache_limit=tree_cache_limit,
        repo_root=repo_root,
    )


_DYNAMIC_LAZY_EXPORT_RESOLVER_FQN = "polisyos.ir.api.resolve_lazy_export"
_DYNAMIC_LAZY_DIR_FQN = "polisyos.ir.api.lazy_dir"


def _dynamic_lazy_dir_contract_matches(
    node: ast.FunctionDef | ast.AsyncFunctionDef,
) -> bool:
    """Check the source-owned lazy directory reader's bounded read-only contract."""
    if (
        not isinstance(node, ast.FunctionDef)
        or node.name != "lazy_dir"
        or node.decorator_list
        or getattr(node, "type_params", ())
        or node.args.posonlyargs
        or [argument.arg for argument in node.args.args] != ["namespace", "exports"]
        or node.args.kwonlyargs
        or node.args.vararg is not None
        or node.args.kwarg is not None
        or node.args.defaults
        or any(default is not None for default in node.args.kw_defaults)
    ):
        return False
    body = list(node.body)
    if (
        body
        and isinstance(body[0], ast.Expr)
        and isinstance(body[0].value, ast.Constant)
        and isinstance(body[0].value.value, str)
    ):
        body.pop(0)
    expected = ast.parse(
        """\\
def lazy_dir(namespace, exports):
    return sorted(set(namespace) | set(exports))
"""
    ).body[0]
    return ast.dump(ast.Module(body=body, type_ignores=[]), include_attributes=False) == ast.dump(
        ast.Module(body=expected.body, type_ignores=[]), include_attributes=False
    )


_DYNAMIC_SOURCE_CLASS_SAFE_EXTERNAL_BASES = frozenset({"pydantic.BaseModel", "typing.Generic"})
_DYNAMIC_SOURCE_CLASS_HOOKS = frozenset(
    {
        "__call__",
        "__delattr__",
        "__get__",
        "__getattribute__",
        "__getattr__",
        "__init__",
        "__init_subclass__",
        "__new__",
        "__set__",
        "__setattr__",
        "__delete__",
        "model_post_init",
    }
)


def _dynamic_lazy_export_resolver_contract_matches(
    node: ast.FunctionDef | ast.AsyncFunctionDef,
) -> bool:
    """Check the source-owned lazy export resolver's bounded lookup contract."""
    if (
        not isinstance(node, ast.FunctionDef)
        or node.name != "resolve_lazy_export"
        or node.decorator_list
        or getattr(node, "type_params", ())
        or node.args.posonlyargs
        or [argument.arg for argument in node.args.args] != ["name"]
        or [argument.arg for argument in node.args.kwonlyargs] != ["namespace", "exports"]
        or node.args.vararg is not None
        or node.args.kwarg is not None
        or node.args.defaults
        or any(default is not None for default in node.args.kw_defaults)
    ):
        return False

    body = list(node.body)
    if (
        body
        and isinstance(body[0], ast.Expr)
        and isinstance(body[0].value, ast.Constant)
        and isinstance(body[0].value.value, str)
    ):
        body.pop(0)
    expected = ast.parse(
        """\
def resolve_lazy_export(name, *, namespace, exports):
    try:
        module_name, attr_name = exports[name]
    except KeyError as exc:
        module_name = namespace.get("__name__", "<unknown>")
        raise AttributeError(f"module {module_name!r} has no attribute {name!r}") from exc
    module = importlib.import_module(module_name)
    value = getattr(module, attr_name)
    namespace[name] = value
    return value
"""
    ).body[0]
    return ast.dump(ast.Module(body=body, type_ignores=[]), include_attributes=False) == ast.dump(
        ast.Module(body=expected.body, type_ignores=[]), include_attributes=False
    )


@dataclass(frozen=True, slots=True)
class _DynamicGroupedMapInitializer:
    groups: str
    exports: str
    suffix: str
    names: str
    module_name: str
    symbol: str


def _dynamic_grouped_map_initializers(
    tree: ast.Module, module: str | None
) -> dict[int, _DynamicGroupedMapInitializer]:
    """Recognize closed module initializers that invert literal owner groups."""
    if module is None or not module.startswith("polisyos."):
        return {}
    initializers = {}
    for statement in tree.body:
        match statement:
            case ast.For(
                target=ast.Tuple(elts=[ast.Name(id=suffix), ast.Name(id=names)]),
                iter=ast.Call(
                    func=ast.Attribute(value=ast.Name(id=groups), attr="items"),
                    args=[],
                    keywords=[],
                ),
                body=[
                    ast.Assign(
                        targets=[ast.Name(id=full_name)],
                        value=ast.JoinedStr(
                            values=[
                                ast.Constant(value=prefix),
                                ast.FormattedValue(
                                    value=ast.Name(id=read_suffix),
                                    conversion=-1,
                                    format_spec=None,
                                ),
                            ]
                        ),
                    ),
                    ast.For(
                        target=ast.Name(id=symbol),
                        iter=ast.Name(id=read_names),
                        body=[
                            ast.Assign(
                                targets=[
                                    ast.Subscript(
                                        value=ast.Name(id=exports),
                                        slice=ast.Name(id=read_symbol),
                                    ),
                                ],
                                value=ast.Name(id=read_full_name),
                            ),
                        ],
                        orelse=[],
                    ),
                ],
                orelse=[],
            ) if (
                prefix == module
                and (suffix, names, symbol, full_name)
                == (read_suffix, read_names, read_symbol, read_full_name)
                and len({groups, exports, suffix, names, full_name, symbol}) == 6
            ):
                initializers[id(statement)] = _DynamicGroupedMapInitializer(
                    groups, exports, suffix, names, full_name, symbol
                )
    return initializers


def _dynamic_literal_export_list_extensions(tree: ast.Module) -> tuple[int | None, set[int]]:
    """Select direct literal list extensions with no other source-local list uses."""
    declaration = None
    names: set[int] = set()
    extensions: set[int] = set()
    for statement in tree.body:
        match statement:
            case ast.Assign(
                targets=[ast.Name(id="__all__") as target],
                value=ast.List(elts=items),
            ) if all(
                isinstance(item, ast.Constant) and isinstance(item.value, str) for item in items
            ):
                if declaration is not None:
                    return None, set()
                declaration = id(statement)
                names.add(id(target))
            case ast.Expr(
                value=ast.Call(
                    func=ast.Attribute(value=ast.Name(id="__all__") as receiver, attr="extend"),
                    args=[ast.List(elts=items) | ast.Tuple(elts=items)],
                    keywords=[],
                ) as call,
            ) if all(
                isinstance(item, ast.Constant) and isinstance(item.value, str) for item in items
            ):
                names.add(id(receiver))
                extensions.add(id(call))
    if (
        declaration is not None
        and extensions
        and all(
            id(node) in names
            for node in ast.walk(tree)
            if isinstance(node, ast.Name) and node.id == "__all__"
        )
    ):
        return declaration, extensions
    return None, set()


def _dynamic_string_items(
    items: Sequence[_DynamicImportBinding] | None,
) -> tuple[str, ...] | None:
    if items is None or any(
        item.kind != "string" or item.name is None or item.guarded for item in items
    ):
        return None
    return tuple(item.name for item in items if item.name is not None)


def _dynamic_relative_group(value: str) -> bool:
    return value.startswith(".") and all(part.isidentifier() for part in value[1:].split("."))


def _dynamic_group_names(value: _DynamicImportBinding) -> tuple[str, ...] | None:
    if value.kind != "sequence" or value.sequence_type != "tuple" or not value.immutable:
        return None
    return _dynamic_string_items(value.items)


def _dynamic_is_source_lazy_export_map(
    module: str,
    name: str,
    expression: ast.AST,
    binding: _DynamicImportBinding,
    *,
    grouped_declaration: bool = False,
) -> bool:
    """Recognize a source-owned literal export map without importing its owner."""
    if (
        not module.startswith("polisyos.")
        or not name
        or not isinstance(expression, ast.Dict)
        or binding.kind != "mapping"
        or binding.guarded
        or binding.items is None
        or binding.values is None
    ):
        return False
    for key, value in zip(expression.keys, expression.values, strict=True):
        if (
            not isinstance(key, ast.Constant)
            or not isinstance(key.value, str)
            or not isinstance(value, ast.Tuple)
            or (
                not _dynamic_relative_group(key.value)
                if grouped_declaration
                else len(value.elts) != 2
            )
            or any(
                not isinstance(item, ast.Constant) or not isinstance(item.value, str)
                for item in value.elts
            )
        ):
            return False
    return True


def _dynamic_is_source_lazy_export_map_binding(
    binding: _DynamicImportBinding,
    selected_modules: Iterable[str],
) -> bool:
    origin = binding.origin_name
    owner, separator, symbol = origin.rpartition(".") if origin is not None else ("", "", "")
    return (
        binding.kind == "mapping"
        and not binding.guarded
        and (
            binding.grouped_string_map is not None
            or (binding.items is not None and binding.values is not None)
        )
        and separator == "."
        and bool(symbol)
        and owner in selected_modules
    )


def _dynamic_source_lazy_export_map_entries(
    binding: _DynamicImportBinding,
) -> tuple[tuple[str, tuple[str, str]], ...] | None:
    if binding.kind != "mapping" or binding.items is None or binding.values is None:
        return None
    if len(binding.items) != len(binding.values):
        return None
    entries: list[tuple[str, tuple[str, str]]] = []
    for key, value in zip(binding.items, binding.values, strict=True):
        key_known, key_value = _dynamic_binding_literal_key_value(key)
        if (
            not key_known
            or not isinstance(key_value, str)
            or value.kind != "sequence"
            or value.sequence_type != "tuple"
            or not value.immutable
            or value.items is None
            or len(value.items) != 2
        ):
            return None
        pair: list[str] = []
        for item in value.items:
            item_known, item_value = _dynamic_binding_literal_key_value(item)
            if not item_known or not isinstance(item_value, str):
                return None
            pair.append(item_value)
        entries.append((key_value, (pair[0], pair[1])))
    return tuple(entries)
