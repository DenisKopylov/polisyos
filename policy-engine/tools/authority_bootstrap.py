"""Start a fresh, source-recorded local tooling process.

The host launch is a bounded evidence producer. It does not appoint an authority
profile, issue a deployment identity, or promote the confidence ledger. It can
hand the ledger owner a source-bound, non-authoritative snapshot of reconciled
first-party imports. The initial profile records local measurements and leaves
unsupported providers, state and through-use protection unavailable. Invoke
directly with ``python -I -S -B`` for an isolated host; a normal console-script
parent cannot attest its own startup.
"""

from __future__ import annotations

import argparse
import ast
import base64
import csv
import email.parser
import hashlib
import importlib
import importlib.machinery
import importlib.util
import io
import itertools
import json
import os
import re
import signal
import socket
import stat
import subprocess
import sys
import tempfile
import time
import tomllib
import urllib.parse
import urllib.request
import zipfile
from collections import Counter
from contextlib import ExitStack, contextmanager, suppress
from pathlib import Path, PurePosixPath
from types import CodeType, FunctionType, GetSetDescriptorType, MappingProxyType, ModuleType
from typing import TYPE_CHECKING, cast

if TYPE_CHECKING:
    from collections.abc import Iterator, Sequence
    from typing import Any, BinaryIO, Protocol

    import pytest

    class _CaptureLifecycle(Protocol):
        @property
        def failed(self) -> bool: ...

        def close(self) -> None: ...


_PRODUCT = Path(__file__).resolve().parents[1]
_REPOSITORY = _PRODUCT.parent
_HOST_MODULE = "_polisyos_early_host"
_CAPTURE_MODULE = "_polisyos_loaded_source_capture"
_HOST_SLOT = "_polisyos_loaded_host_v1"
_HOST_SESSION: object | None = None
_MAX_MESSAGE = 8 * 1024 * 1024
_MAX_PROVIDER_WHEEL_BYTES = 32 * 1024 * 1024
_MAX_LOCAL_PYTHON_WHEEL_BYTES = 96 * 1024 * 1024
_MAX_PROVIDER_TOTAL_BYTES = 128 * 1024 * 1024
_MAX_LOCAL_PROVIDER_TOTAL_BYTES = 224 * 1024 * 1024
_MAX_EXPLICIT_LOCAL_READ_MIB = 400
_WHEEL_STREAM_CHUNK_BYTES = 1024 * 1024
_LOCKED_NATIVE_MODULES = frozenset({"pydantic_core._pydantic_core"})
_OWNER_CAPTURE_EXPORTS = frozenset(
    {
        "_observe_unsealed_host_capture",
        "_seal_loaded_execution_capture",
        "_check_loaded_execution_observation_currentness",
    }
)
_N9_REPLAY_MODE = "promotion-contract-replay"
_PROTECTED_PROMOTION_MODE = "protected-promotion"
_N9_REGISTRY_PATH = "architecture/production_quality/confidence_ledger.toml"
_ENTRY_TARGETS = {
    _PROTECTED_PROMOTION_MODE: (
        "polisyos.runtime.quality.promotion_permit",
        "controlled_promotion_main",
        True,
    ),
    "tools": ("tools.cli", "main", True),
    "confidence-ledger": (
        "tools.quality.validation.check_layer3_gy_confidence_ledger",
        "authority_main",
        True,
    ),
    _N9_REPLAY_MODE: (
        "tools.quality.validation.check_layer3_gy_promotion_contract",
        "source_replay_check_main",
        True,
    ),
    "runtime": ("tools.ops_runners.runtime_cli", "main", True),
    "foundry": ("tools.ops_runners.runtime_cli", "foundry_main", True),
    "server": ("polisyos.runtime.http.profiled_server", "main", True),
    "polisy": ("polisyos.foundry.plugins.cli", "main", False),
    "causal-capabilities": ("polisyos.foundry.methods.catalog.causal.capabilities", "main", False),
    "ukraine-data": ("tools.ops_runners.ukraine_data_cli", "main", True),
}

# These values are a narrowly measured local reference, not a signed build
# attestation or a complete dependency profile. The wheel/member relationships
# were measured independently against the selected locked wheel bytes.
_LOCAL_MEASUREMENTS = {
    "python_executable": "14a816f493d6b12ff5f1edec695edcb3590d683c3a904f9e6ea8c171c7a6f403",
    "libpython": "d8c6a79cb92d8551d067d8ae72a0c42fcba46482aad5532e851c5e29619c1ca7",
    "typing": "b474bb90d72d4ea28d0b4635a4fbc42ac54e459b8468a01034f2773656e47a00",
    "annotationlib": "3b8a0f169da1855b873179e2242ea2229413644c738c5e2713864df7206dbc19",
    "functools": "046ec9660146db48862c7b22c78e2ef3818eaed6920e5cbf35f551ef09fec6cd",
    "pydantic/__init__.py": "e62127278c07bf5384cdd2903f368a69929f3b8a524000bae4e0eb608ebf4bc6",
    "pydantic/_internal/_model_construction.py": (
        "c24f9b3460c026f76e686be7d14d3ff33125d06111bb4b2126f37cfd97e461ac"
    ),
    "pydantic_core/__init__.py": "9cad6292b75254af606a970aae9bff6e5ae9f0b08089cd63acafa391b60794d2",
    "pydantic_core/_pydantic_core.cpython-314-darwin.so": (
        "ac3118649cd44d45d951143cc152b34a82d524a499bf74d235a0f827ec3cd771"
    ),
    "uv.lock": "ccfdca0e741dc77795f5af61871af5d62e73feebf55c7ffb28cd16e55fe207e9",
}


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _file_sha(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(65536), b""):
            digest.update(block)
    return digest.hexdigest()


def _git_environment() -> dict[str, str]:
    """Exclude ambient Git repository, object and configuration overrides."""

    env = {name: value for name, value in os.environ.items() if not name.startswith("GIT_")}
    env.update(
        GIT_OPTIONAL_LOCKS="0",
        GIT_CONFIG_NOSYSTEM="1",
        GIT_CONFIG_GLOBAL="/dev/null",
        GIT_NO_REPLACE_OBJECTS="1",
    )
    return env


def _module_name(relative: str) -> str | None:
    path = Path(relative)
    if path.parts[:2] == ("src", "polisyos"):
        parts = list(path.parts[1:])
    elif path.parts and path.parts[0] == "tools":
        parts = list(path.parts)
    else:
        return None
    if not parts[-1].endswith(".py"):
        return None
    parts[-1] = parts[-1][:-3]
    if parts[-1] == "__init__":
        parts.pop()
    return ".".join(parts) if parts and all(part.isidentifier() for part in parts) else None


def _source_optional_arm_import_aliases(tree: ast.Module) -> set[str]:
    """Nominate aliases in finite repository and explicitly flagged external arms."""

    aliases: set[str] = set()
    for statement in tree.body:
        if (
            not isinstance(statement, ast.Try)
            or statement.orelse
            or statement.finalbody
            or len(statement.handlers) != 1
            or len(statement.body) < 2
        ):
            continue
        marker = statement.body[-1]
        if (
            not isinstance(marker, ast.Assign)
            or len(marker.targets) != 1
            or not isinstance(marker.targets[0], ast.Name)
            or not isinstance(marker.value, ast.Constant)
            or marker.value.value is not True
        ):
            continue
        flag = marker.targets[0].id
        handler = statement.handlers[0]
        if (
            handler.name is not None
            or not isinstance(handler.type, ast.Name)
            or handler.type.id not in {"Exception", "ImportError", "ModuleNotFoundError"}
            or not handler.body
            or not isinstance(handler.body[0], ast.Assign)
            or len(handler.body[0].targets) != 1
            or not isinstance(handler.body[0].targets[0], ast.Name)
            or handler.body[0].targets[0].id != flag
            or not isinstance(handler.body[0].value, ast.Constant)
            or handler.body[0].value.value is not False
            or any(
                not isinstance(item, (ast.ClassDef, ast.FunctionDef)) or item.name == flag
                for item in handler.body[1:]
            )
        ):
            continue
        imported: dict[str, ast.alias] = {}
        for node in statement.body[:-1]:
            if (
                not isinstance(node, ast.ImportFrom)
                or node.level
                or node.module is None
                or node.module.partition(".")[0] in {"polisyos", "tools"}
            ):
                break
            for alias in node.names:
                local = alias.asname or alias.name
                if alias.name == "*" or local in imported or local == flag:
                    break
                imported[local] = alias
            else:
                continue
            break
        else:
            aliases.update(imported)
    # Import-only repository arms can publish unflagged aliases. Retain
    # the receiving slots too, including the runtime half of TYPE_CHECKING.
    # This nominates candidates only. The owner must recover the actual site.
    arms = list(tree.body)
    for branch in tree.body:
        if (
            isinstance(branch, ast.If)
            and isinstance(branch.test, ast.Name)
            and branch.test.id == "TYPE_CHECKING"
        ):
            arms.extend(branch.orelse)
    for node in arms:
        if (
            isinstance(node, ast.If)
            and isinstance(node.test, ast.Name)
            and node.test.id != "TYPE_CHECKING"
        ):
            # Keep both ends of possible first-party imports. The ledger
            # independently identifies the complete arm and its actual events.
            for item in node.body:
                if isinstance(item, ast.ImportFrom) and (
                    item.level or (item.module or "").partition(".")[0] in {"polisyos", "tools"}
                ):
                    aliases.add(node.test.id)
                    aliases.update(
                        alias.asname or alias.name for alias in item.names if alias.name != "*"
                    )
        if (
            isinstance(node, ast.Try)
            and not node.orelse
            and not node.finalbody
            and len(node.handlers) == 1
            and isinstance(node.handlers[0].type, ast.Name)
            and node.handlers[0].type.id in {"ImportError", "ModuleNotFoundError"}
            and all(
                isinstance(item, ast.ImportFrom)
                and item.level
                and item.module
                and all(alias.name != "*" for alias in item.names)
                for item in node.body
            )
        ):
            aliases.update(
                alias.asname or alias.name
                for item in node.body
                if isinstance(item, ast.ImportFrom)
                for alias in item.names
            )
    return aliases


def _source_callable_facade_class_candidate(tree: ast.Module) -> str | None:
    """Nominate the local class in one direct self-install for retention."""

    installations: list[str] = []
    for statement in tree.body:
        match statement:
            case ast.Assign(
                targets=[
                    ast.Attribute(
                        value=ast.Subscript(
                            value=ast.Attribute(value=ast.Name(), attr="modules"),
                            slice=ast.Name(id="__name__"),
                        ),
                        attr="__class__",
                    )
                ],
                value=ast.Name(id=class_name),
            ):
                installations.append(class_name)
    if len(installations) != 1:
        return None
    class_name = installations[0]
    return (
        class_name
        if any(isinstance(node, ast.ClassDef) and node.name == class_name for node in tree.body)
        else None
    )


def _source_locked_facade_candidates(tree: ast.Module) -> set[str]:
    """Nominate a package's private resolver, cache and lock without executing it."""
    cls = _source_callable_facade_class_candidate(tree)
    if cls is None:
        return set()
    helpers = {
        call.func.id
        for getter in tree.body
        if isinstance(getter, ast.FunctionDef) and getter.name == "__getattr__"
        for call in ast.walk(getter)
        if isinstance(call, ast.Call) and isinstance(call.func, ast.Name)
    }
    candidates: set[str] = set()
    for helper in tree.body:
        if not isinstance(helper, ast.FunctionDef) or helper.name not in helpers:
            continue
        body = (
            helper.body[1:] if ast.get_docstring(helper, clean=False) is not None else helper.body
        )
        match body:
            case [
                ast.With(
                    items=[ast.withitem(context_expr=ast.Name(id=lock))],
                    body=[
                        ast.Assign(
                            value=ast.Call(func=ast.Attribute(value=ast.Name(id=cache), attr="get"))
                        ),
                        ast.If(),
                        ast.Assign(value=ast.Subscript(value=ast.Name(id=mapping))),
                        ast.Assign(),
                        ast.Assign(),
                        ast.Assign(),
                        ast.Return(),
                    ],
                )
            ]:
                candidates.update((cls, "__getattr__", helper.name, lock, cache, mapping))
    return candidates


def _source_generic_typevar_candidates(
    tree: ast.Module, direct_import_names: Counter[str]
) -> set[str]:
    """Nominate local TypeVars used by stdlib generic classes or callable aliases."""
    typing_names = {
        alias.asname or alias.name: (alias.name, statement.lineno)
        for statement in tree.body
        if isinstance(statement, ast.ImportFrom)
        and statement.level == 0
        and statement.module == "typing"
        for alias in statement.names
        if alias.name in {"Any", "Generic", "Protocol", "TypeVar"}
        and direct_import_names[alias.asname or alias.name] == 1
    }
    abc_imports = {
        alias.asname or alias.name: (alias.name, statement.lineno)
        for statement in tree.body
        if isinstance(statement, ast.ImportFrom)
        and statement.level == 0
        and statement.module == "collections.abc"
        for alias in statement.names
        if alias.name in {"Callable", "Hashable", "Mapping"}
        and direct_import_names[alias.asname or alias.name] == 1
    }
    assignments: dict[str, list[ast.Assign | ast.AnnAssign | ast.AugAssign]] = {}
    definitions: set[str] = set()
    for statement in tree.body:
        if isinstance(statement, ast.Assign):
            targets = statement.targets
        elif isinstance(statement, (ast.AnnAssign, ast.AugAssign)):
            targets = [statement.target]
        else:
            if isinstance(statement, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
                definitions.add(statement.name)
            elif isinstance(statement, ast.TypeAlias):
                definitions.add(statement.name.id)
            continue
        for target in targets:
            for binding in ast.walk(target):
                if isinstance(binding, ast.Name) and isinstance(binding.ctx, ast.Store):
                    assignments.setdefault(binding.id, []).append(statement)

    def imported(names: dict[str, tuple[str, int]], local: str, export: str, before: int) -> bool:
        origin = names.get(local)
        return (
            origin is not None
            and origin[0] == export
            and origin[1] < before
            and local not in assignments
            and local not in definitions
        )

    def hashable_bound(value: ast.expr, before: int) -> bool:
        match value:
            case ast.Name(id=local):
                return imported(abc_imports, local, "Hashable", before)
            case _:
                return False

    def supported_bound(value: ast.expr, before: int) -> bool:
        match value:
            case ast.Name():
                return hashable_bound(value, before)
            case ast.Subscript(
                value=ast.Name(id=local),
                slice=ast.Tuple(elts=[ast.Name(id="str"), ast.Name(id=any_name)]),
            ):
                return (
                    imported(abc_imports, local, "Mapping", before)
                    and imported(typing_names, any_name, "Any", before)
                    and "str" not in assignments
                    and "str" not in definitions
                    and direct_import_names["str"] == 0
                )
            case _:
                return False

    def protocol_options(keywords: list[ast.keyword], before: int) -> bool:
        seen: set[str] = set()
        for keyword in keywords:
            match keyword:
                case ast.keyword(arg="bound", value=value) if (
                    "bound" not in seen and supported_bound(value, before)
                ):
                    seen.add("bound")
                case ast.keyword(
                    arg="covariant" | "contravariant", value=ast.Constant(value=True)
                ) if "variance" not in seen:
                    seen.add("variance")
                case _:
                    return False
        return True

    result: set[str] = set()
    for statement in tree.body:
        match statement:
            case ast.ClassDef(bases=bases, keywords=[], type_params=[]):
                match bases:
                    case [ast.Subscript() as generic_base]:
                        exception_base = False
                    case [ast.Name(id="RuntimeError"), ast.Subscript() as generic_base]:
                        exception_base = True
                    case _:
                        continue
            case _:
                continue
        if not isinstance(generic_base.value, ast.Name):
            continue
        origin = generic_base.value.id
        generic_name = typing_names.get(origin)
        if generic_name is None or generic_name[1] >= statement.lineno:
            continue
        protocol = generic_name[0] == "Protocol"
        if protocol:
            if exception_base or not imported(typing_names, origin, "Protocol", statement.lineno):
                continue
        elif generic_name[0] != "Generic" or (
            exception_base and not isinstance(generic_base.slice, ast.Name)
        ):
            continue
        items = (
            generic_base.slice.elts
            if isinstance(generic_base.slice, ast.Tuple)
            else [generic_base.slice]
        )
        if not 1 <= len(items) <= 16:
            continue
        parameters: set[str] = set()
        for item in items:
            if not isinstance(item, ast.Name) or item.id in parameters:
                break
            parameter = item.id
            match assignments.get(parameter):
                case [
                    ast.Assign(
                        targets=[ast.Name()],
                        value=ast.Call(
                            func=ast.Name(id=constructor),
                            args=[ast.Constant(value=str(literal))],
                            keywords=keywords,
                        ),
                    ) as assignment
                ] if literal == parameter and assignment.lineno < statement.lineno:
                    pass
                case _:
                    break
            if direct_import_names[parameter] != 0:
                break
            if protocol:
                if (
                    parameter in definitions
                    or not imported(typing_names, constructor, "TypeVar", assignment.lineno)
                    or not protocol_options(keywords, assignment.lineno)
                ):
                    break
            else:
                typevar_name = typing_names.get(constructor)
                if (
                    typevar_name is None
                    or typevar_name[0] != "TypeVar"
                    or typevar_name[1] >= assignment.lineno
                ):
                    break
                if keywords:
                    match keywords:
                        case [ast.keyword(arg="bound", value=value)] if hashable_bound(
                            value, assignment.lineno
                        ):
                            pass
                        case _:
                            break
                elif exception_base:
                    break
            parameters.add(parameter)
        else:
            result.update(parameters)

    # A further parameter may appear only in the result of a generic
    # callable. Nominate the spelling at source time, then let the owner
    # verify its value, bound, import event and position in the live alias.
    for statement in tree.body:
        match statement:
            case ast.Assign(
                targets=[ast.Name(id=alias_name)],
                value=ast.Subscript(
                    value=ast.Name(id=origin), slice=ast.Tuple(elts=[ast.List(), _]) as signature
                ),
            ) if (
                imported(abc_imports, origin, "Callable", statement.lineno)
                and not direct_import_names[alias_name]
                and alias_name not in definitions
                and len(assignments.get(alias_name, ())) == 1
                and not any(
                    isinstance(item, ast.Constant) and item.value is not None
                    for item in ast.walk(signature)
                )
            ):
                result.add(alias_name)
            case _:
                continue
        for name in {node.id for node in ast.walk(signature) if isinstance(node, ast.Name)}:
            if direct_import_names[name] or name in definitions:
                continue
            match assignments.get(name):
                case [
                    ast.Assign(
                        targets=[ast.Name()],
                        value=ast.Call(
                            func=ast.Name(id=constructor),
                            args=[ast.Constant(value=str(literal))],
                            keywords=options,
                        ),
                    ) as owner
                ] if (
                    name == literal
                    and owner.lineno < statement.lineno
                    and imported(typing_names, constructor, "TypeVar", owner.lineno)
                    and protocol_options(options, owner.lineno)
                ):
                    result.add(name)
    return result


def _source_regex_tuple_default_candidates(
    tree: ast.Module, direct_import_names: Counter[str]
) -> dict[str, tuple[int, set[str]]]:
    """Nominate a direct regex module and the objects of a literal rule tuple."""
    regex_modules = {
        alias.asname or alias.name: statement.lineno
        for statement in tree.body
        if isinstance(statement, ast.Import)
        for alias in statement.names
        if alias.name == "re" and direct_import_names[alias.asname or alias.name] == 1
    }
    if not regex_modules:
        return {}
    candidates: dict[str, tuple[int, set[str]]] = {}
    for statement in tree.body:
        match statement:
            case ast.AnnAssign(
                target=ast.Name(id=name),
                value=ast.Tuple(elts=rows),
                simple=1,
            ) if 1 <= len(rows) <= 32:
                pass
            case _:
                continue
        owners: set[str] = set()
        for row in rows:
            match row:
                case ast.Call(
                    func=ast.Name(id=constructor),
                    args=[],
                    keywords=[
                        ast.keyword(value=ast.Constant(value=str())),
                        ast.keyword(
                            value=ast.Call(
                                func=ast.Attribute(value=ast.Name(id=provider), attr="compile"),
                                args=[ast.Constant(value=str()), *_],
                                keywords=[],
                            )
                        ),
                    ],
                ) if provider in regex_modules and regex_modules[provider] < statement.lineno:
                    owners.update((constructor, provider))
                case _:
                    break
        else:
            candidates[name] = (statement.lineno, owners)
    return candidates


def _source_named_dataclass_default_candidates(
    tree: ast.Module, direct_import_names: Counter[str]
) -> set[str]:
    """Nominate local factory definitions and closed tuples referenced by stdlib fields."""
    stdlib_names: dict[str, dict[str, int]] = {"dataclass": {}, "field": {}}
    for statement in tree.body:
        if (
            isinstance(statement, ast.ImportFrom)
            and statement.module == "dataclasses"
            and statement.level == 0
        ):
            for alias in statement.names:
                local = alias.asname or alias.name
                if alias.name in stdlib_names and direct_import_names[local] == 1:
                    stdlib_names[alias.name][local] = statement.lineno
    decorators, fields = stdlib_names["dataclass"], stdlib_names["field"]
    if not decorators:
        return set()
    regex_tuples = _source_regex_tuple_default_candidates(tree, direct_import_names)
    if not fields and not regex_tuples:
        return set()
    definitions = [statement for statement in tree.body if isinstance(statement, ast.FunctionDef)]
    definition_counts = Counter(statement.name for statement in definitions)
    factories = {
        statement.name: statement.lineno
        for statement in definitions
        if definition_counts[statement.name] == 1
        and direct_import_names[statement.name] == 0
        and not statement.decorator_list
        and not statement.type_params
        and not (
            statement.args.posonlyargs
            or statement.args.args
            or statement.args.vararg
            or statement.args.kwonlyargs
            or statement.args.kwarg
        )
    }
    result: set[str] = set()
    for statement in tree.body:
        if not isinstance(statement, ast.ClassDef) or not statement.decorator_list:
            continue
        decorator = statement.decorator_list[-1]
        name = decorator.func if isinstance(decorator, ast.Call) else decorator
        if (
            not isinstance(name, ast.Name)
            or name.id not in decorators
            or decorators[name.id] >= decorator.lineno
        ):
            continue
        # A previously defined local record may itself be the factory.
        # The ledger still proves its transform, defaults and exact binding.
        if (
            len(statement.decorator_list) == 1
            and not (statement.bases or statement.keywords or statement.type_params)
            and direct_import_names[statement.name] == 0
            and definition_counts[statement.name] == 0
        ):
            factories[statement.name] = statement.lineno
        for member in statement.body:
            if not isinstance(member, ast.AnnAssign):
                continue
            match member.value:
                case ast.Name(id=default) if default in regex_tuples:
                    line, owners = regex_tuples[default]
                    if line < statement.lineno:
                        result.update((default, *owners))
                case ast.Call(func=ast.Name(id=field), args=[], keywords=keywords) if (
                    field in fields and fields[field] < statement.lineno
                ):
                    named = [item.value for item in keywords if item.arg == "default_factory"]
                    if (
                        len(named) == 1
                        and isinstance(named[0], ast.Name)
                        and named[0].id in factories
                        and factories[named[0].id] < statement.lineno
                    ):
                        result.add(named[0].id)
    return result


def _source_export_candidates(
    module_name: str, relative: str, content: bytes
) -> dict[str, set[str]]:
    """Derive possible provider bindings from this selected source, without importing it.

    These are candidates for retention, not evidence that an import ran or that
    its selected provider is trustworthy. Missing, dynamic and otherwise opaque
    lookups still need to be reconciled by the identity owner.
    """

    tree = ast.parse(content, filename=relative)
    is_package = relative.endswith("/__init__.py")
    package = module_name if is_package else module_name.rpartition(".")[0]
    exports: dict[str, set[str]] = {}
    aliases: dict[str, set[str]] = {}
    optional_aliases = _source_optional_arm_import_aliases(tree)
    if optional_aliases:
        exports.setdefault(module_name, set()).update(optional_aliases)
    direct_import_names = Counter(
        alias.asname or alias.name.partition(".")[0]
        for statement in tree.body
        if isinstance(statement, (ast.Import, ast.ImportFrom))
        for alias in statement.names
    )
    generic_parameters = _source_generic_typevar_candidates(tree, direct_import_names)
    if generic_parameters:
        exports.setdefault(module_name, set()).update(generic_parameters)
    named_defaults = _source_named_dataclass_default_candidates(tree, direct_import_names)
    if named_defaults:
        exports.setdefault(module_name, set()).update(named_defaults)
    for statement in tree.body:
        if isinstance(statement, ast.Import):
            for alias in statement.names:
                if (
                    alias.asname is not None
                    and direct_import_names[alias.asname] == 1
                    and alias.name.partition(".")[0] not in {"polisyos", "tools"}
                ):
                    # The owner still qualifies the full source site and locked member.
                    exports.setdefault(module_name, set()).add(alias.asname)
    if is_package:
        # Lazy facades can cache a leaf without any syntactic import of its
        # symbol. Retain candidates from literal package maps before the leaf
        # initializes. Runtime still verifies the map, route and held object.
        source_root = module_name.partition(".")[0]
        proxy_constructors = {
            alias.asname or alias.name
            for statement in tree.body
            if isinstance(statement, ast.ImportFrom)
            and statement.level == 0
            and statement.module == "types"
            for alias in statement.names
            if alias.name == "MappingProxyType"
        }
        getter_maps = {
            node.value.id
            for statement in tree.body
            if isinstance(statement, (ast.FunctionDef, ast.AsyncFunctionDef))
            and statement.name == "__getattr__"
            for node in ast.walk(statement)
            if isinstance(node, ast.Subscript) and isinstance(node.value, ast.Name)
        }
        if locked_slots := _source_locked_facade_candidates(tree):
            exports.setdefault(module_name, set()).update(locked_slots)
        callable_class = _source_callable_facade_class_candidate(tree) if getter_maps else None
        for statement in tree.body:
            if not isinstance(statement, (ast.Assign, ast.AnnAssign)):
                continue
            value = statement.value
            targets = statement.targets if isinstance(statement, ast.Assign) else [statement.target]
            if (
                isinstance(value, ast.Call)
                and isinstance(value.func, ast.Name)
                and value.func.id in proxy_constructors
                and len(value.args) == 1
                and isinstance(value.args[0], ast.Dict)
                and not value.keywords
                and len(targets) == 1
                and isinstance(targets[0], ast.Name)
                and targets[0].id in getter_maps
            ):
                # This is a retention candidate only. The owner separately
                # proves the constructor, source map and actual held binding.
                exports.setdefault(module_name, set()).update({targets[0].id, "__getattr__"})
                value = value.args[0]
            if not isinstance(value, ast.Dict):
                continue
            finite_map = bool(value.keys)
            for key, entry in zip(value.keys, value.values, strict=True):
                match key, entry:
                    case ast.Constant(value=str(export)), ast.Tuple(
                        elts=[ast.Constant(value=str(provider)), ast.Constant(value=str(symbol))]
                    ) if (
                        export.isidentifier()
                        and provider.startswith(f"{source_root}.")
                        and all(part.isidentifier() for part in provider.split("."))
                        and symbol.isidentifier()
                    ):
                        exports.setdefault(provider, set()).add(symbol)
                    case _:
                        finite_map = False
            if (
                callable_class is not None
                and finite_map
                and len(targets) == 1
                and isinstance(targets[0], ast.Name)
                and targets[0].id in getter_maps
            ):
                # The exact module initializer holds these private protocol
                # slots. The owner still verifies each live binding separately.
                exports.setdefault(module_name, set()).update(
                    {callable_class, "__getattr__", targets[0].id}
                )
                # A child may publish itself under multiple parent slots.
                # Keep the parent it actually used at initialization, before
                # the owner checks both the explicit writes and live aliases.
                for candidate in tree.body:
                    match candidate:
                        case ast.Assign(
                            targets=[ast.Name(id=owner)],
                            value=ast.Call(
                                func=ast.Attribute(
                                    value=ast.Attribute(value=ast.Name(), attr="modules"),
                                    attr="get",
                                ),
                                args=[ast.Constant(value=str(parent))],
                                keywords=[],
                            ),
                        ) if parent and parent == module_name.rpartition(".")[0]:
                            exports[module_name].add(owner)
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                local = alias.asname or alias.name.partition(".")[0]
                import_provider = alias.name if alias.asname else alias.name.partition(".")[0]
                aliases.setdefault(local, set()).add(import_provider)
        elif isinstance(node, ast.ImportFrom):
            try:
                provider = (
                    importlib.util.resolve_name("." * node.level + (node.module or ""), package)
                    if node.level
                    else node.module
                )
            except (ImportError, ValueError):
                continue
            if not provider:
                continue
            for alias in node.names:
                if alias.name == "*":
                    continue
                exports.setdefault(provider, set()).add(alias.name)
                aliases.setdefault(alias.asname or alias.name, set()).add(
                    f"{provider}.{alias.name}"
                )
    for node in ast.walk(tree):
        if not isinstance(node, ast.Attribute):
            continue
        names = [node.attr]
        value = node.value
        while isinstance(value, ast.Attribute):
            names.append(value.attr)
            value = value.value
        if not isinstance(value, ast.Name):
            continue
        names.reverse()
        for provider in aliases.get(value.id, ()):
            owner = ".".join((provider, *names[:-1]))
            exports.setdefault(owner, set()).add(names[-1])
    return exports


def _git(*arguments: str) -> bytes:
    # The local profile trusts this fixed Git executable; its output is still
    # checked against source bytes and is not an authority appointment.
    return subprocess.run(  # noqa: S603
        ["/usr/bin/git", "-C", str(_REPOSITORY), *arguments],
        check=True,
        capture_output=True,
        timeout=30,
        env=_git_environment(),
    ).stdout


class _SourceSnapshotSelectionError(RuntimeError):
    """Carry a source-selection reason formed from launcher-owned inputs."""


def _selected_snapshot(
    *, include_n9_registry: bool = False
) -> tuple[
    dict[str, tuple[str, str]], dict[str, list[str]], list[str], dict[str, str], bytes, bytes
]:
    """Select tracked source bytes; compare host inputs and loaded files separately."""

    head = _git("rev-parse", "HEAD").strip().decode("ascii")
    tree = _git("rev-parse", "HEAD^{tree}").strip().decode("ascii")
    names = (
        "policy-engine/src/polisyos",
        "policy-engine/tools",
        "policy-engine/pyproject.toml",
        "policy-engine/uv.lock",
    )
    required_inputs = {
        "tools/authority",
        "tools/authority_bootstrap.py",
        "tools/loaded_execution_capture.py",
        "pyproject.toml",
        "uv.lock",
    }
    if include_n9_registry:
        names = (*names, f"policy-engine/{_N9_REGISTRY_PATH}")
        required_inputs.add(_N9_REGISTRY_PATH)
    listing = _git("ls-tree", "-rz", "--full-tree", "HEAD", "--", *names)
    selected: list[tuple[str, str]] = []
    for row in listing.split(b"\0"):
        if not row:
            continue
        metadata, path_bytes = row.split(b"\t", 1)
        mode, kind, oid = metadata.decode("ascii").split(" ")
        path = path_bytes.decode("utf-8")
        relative = path.removeprefix("policy-engine/")
        if _module_name(relative) is None and relative not in required_inputs:
            continue
        if kind != "blob" or mode not in ("100644", "100755"):
            raise _SourceSnapshotSelectionError("selected_source_mode_unsupported")
        selected.append((relative, oid))
    if not selected:
        raise _SourceSnapshotSelectionError("selected_source_snapshot_empty")
    # A fixed executable and verb stream only Git blobs for the selected tree.
    process = subprocess.Popen(  # noqa: S603
        ["/usr/bin/git", "-C", str(_REPOSITORY), "cat-file", "--batch"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=_git_environment(),
    )
    if process.stdin is None or process.stdout is None:
        raise _SourceSnapshotSelectionError("git_blob_stream_unavailable")
    sources: dict[str, tuple[str, str]] = {}
    exports: dict[str, set[str]] = {}
    unparsed: list[str] = []
    extras: dict[str, bytes] = {}
    try:
        for relative, oid in selected:
            process.stdin.write((oid + "\n").encode("ascii"))
            process.stdin.flush()
            header = process.stdout.readline().decode("ascii").strip().split(" ")
            if len(header) != 3 or header[0] != oid or header[1] != "blob":
                raise _SourceSnapshotSelectionError("selected_git_blob_unavailable")
            size = int(header[2])
            if size < 0 or size > 16 * 1024 * 1024:
                raise _SourceSnapshotSelectionError("selected_git_blob_size_unsupported")
            content = process.stdout.read(size)
            if len(content) != size or process.stdout.read(1) != b"\n":
                raise _SourceSnapshotSelectionError("selected_git_blob_incomplete")
            name = _module_name(relative)
            if name is not None:
                if name in sources:
                    raise _SourceSnapshotSelectionError("selected_module_name_ambiguous")
                sources[name] = (relative, _sha(content))
                try:
                    candidates = _source_export_candidates(name, relative, content)
                except (SyntaxError, ValueError):
                    unparsed.append(name)
                else:
                    for provider, bindings in candidates.items():
                        exports.setdefault(provider, set()).update(bindings)
            if relative in required_inputs:
                source_path = _PRODUCT / relative
                if (
                    source_path.resolve(strict=True) != source_path
                    or source_path.read_bytes() != content
                ):
                    raise _SourceSnapshotSelectionError(f"selected_host_input_mismatch:{relative}")
                extras[relative] = content
    finally:
        with suppress(OSError):
            process.stdin.close()
        try:
            process.wait(timeout=30)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=5)
            raise
    if process.returncode != 0 or set(extras) != required_inputs:
        raise _SourceSnapshotSelectionError("selected_host_inputs_missing")
    if (
        _git("rev-parse", "HEAD").strip().decode("ascii") != head
        or _git("rev-parse", "HEAD^{tree}").strip().decode("ascii") != tree
    ):
        raise _SourceSnapshotSelectionError("selected_source_frame_changed")
    source_frame = {
        "head": head,
        "tree": tree,
        "lock_sha256": _sha(extras["uv.lock"]),
        "pyproject_sha256": _sha(extras["pyproject.toml"]),
        "host_launcher_sha256": _sha(extras["tools/authority"]),
    }
    if include_n9_registry:
        source_frame["n9_registry_sha256"] = _sha(extras[_N9_REGISTRY_PATH])
    return (
        sources,
        {name: sorted(bindings) for name, bindings in sorted(exports.items()) if name in sources},
        sorted(unparsed),
        source_frame,
        extras["tools/authority_bootstrap.py"],
        extras["tools/loaded_execution_capture.py"],
    )


def _provider_read_limit(*, local: bool, local_read_mib: object = None) -> int:
    """Bound compressed reads per process independently of member eligibility."""
    if local_read_mib is None:
        return _MAX_LOCAL_PROVIDER_TOTAL_BYTES if local else _MAX_PROVIDER_TOTAL_BYTES
    if (
        not local
        or type(local_read_mib) is not int
        or not 1 <= local_read_mib <= _MAX_EXPLICIT_LOCAL_READ_MIB
    ):
        raise ValueError("local_wheel_read_limit_invalid")
    return local_read_mib * 1024 * 1024


class _LockedWheelSourceSelector:
    """Select installed Python and native members from independently locked wheels.

    Installed RECORD and metadata choose a candidate archive; the lock digest,
    archive metadata, and exact member bytes independently reconcile it. This
    does not qualify mapped native code, semantic state, or protected use.
    """

    def __init__(
        self,
        root: Path,
        site: Path,
        lock_bytes: bytes,
        *,
        wheel_directory: Path | None = None,
        local_read_mib: int | None = None,
    ) -> None:
        self._root = root.resolve(strict=True)
        self._site_alias = site.absolute()
        self._site = site.resolve(strict=True)
        if not self._site_alias.is_relative_to(self._root) or ".." in self._site_alias.parts:
            raise ValueError("provider_site_outside_checkout")
        if wheel_directory is not None and (
            wheel_directory.resolve(strict=True) != wheel_directory or not wheel_directory.is_dir()
        ):
            raise ValueError("provider_wheel_directory_unavailable")
        self._wheel_directory = wheel_directory
        document = tomllib.loads(lock_bytes.decode("utf-8"))
        packages = document.get("package")
        if type(packages) is not list:
            raise ValueError("provider_lock_invalid")
        self._packages = packages
        self._owners: dict[str, list[Path]] | None = None
        self._wheels: dict[tuple[Path, str | None], tuple[str, dict[str, str]] | None] = {}
        self._native_wheel_archives: dict[Path, bytes] = {}
        self._wheel_failures: dict[Path, str] = {}
        self._selected: dict[str, tuple[str, str, str]] = {}
        self._refused: dict[str, str] = {}
        self._read_limit_bytes = _provider_read_limit(
            local=wheel_directory is not None, local_read_mib=local_read_mib
        )
        self._remaining_bytes = self._read_limit_bytes
        self._network_unavailable = False

    @staticmethod
    def _normalized_name(value: str) -> str:
        return re.sub(r"[-_.]+", "-", value).lower()

    @staticmethod
    def _safe_member(name: str) -> bool:
        if not name or "\\" in name:
            return False
        path = PurePosixPath(name)
        return (
            not path.is_absolute()
            and path.as_posix() == name
            and all(part not in {"", ".", ".."} for part in path.parts)
        )

    def _record_owners(self) -> dict[str, list[Path]]:
        if self._owners is not None:
            return self._owners
        owners: dict[str, list[Path]] = {}
        for info in sorted(self._site.glob("*.dist-info")):
            record = info / "RECORD"
            if (
                info.is_symlink()
                or not info.is_dir()
                or record.is_symlink()
                or not record.is_file()
            ):
                continue
            try:
                with record.open(encoding="utf-8", newline="") as stream:
                    rows = csv.reader(stream)
                    for row in rows:
                        if (
                            len(row) == 3
                            and row[0].endswith((".py", *importlib.machinery.EXTENSION_SUFFIXES))
                            and self._safe_member(row[0])
                        ):
                            owners.setdefault(row[0], []).append(info)
            except (OSError, UnicodeError, csv.Error):
                continue
        self._owners = owners
        return owners

    @staticmethod
    def _archive_bytes(url: str, size: int) -> bytes:
        parsed = urllib.parse.urlsplit(url)
        if parsed.scheme != "https" or not parsed.hostname:
            raise ValueError("provider_wheel_url_unsupported")
        with urllib.request.urlopen(url, timeout=15) as response:  # noqa: S310
            content = response.read(size + 1)
        if type(content) is not bytes or len(content) != size:
            raise ValueError("provider_wheel_size_mismatch")
        return content

    @contextmanager
    def _open_local_archive(self, directory: Path, url: str, size: int) -> Iterator[BinaryIO]:
        parsed = urllib.parse.urlsplit(url)
        name = PurePosixPath(parsed.path).name
        if parsed.scheme != "https" or not parsed.hostname or not self._safe_member(name):
            raise ValueError("provider_wheel_url_unsupported")
        try:
            descriptor = os.open(directory / name, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
            try:
                info = os.fstat(descriptor)
                if not stat.S_ISREG(info.st_mode):
                    raise ValueError("provider_local_wheel_unavailable")
                if info.st_size != size:
                    raise ValueError("provider_wheel_size_mismatch")
                with os.fdopen(descriptor, "rb", closefd=False) as archive:
                    yield archive
            finally:
                os.close(descriptor)
        except OSError as exc:
            raise ValueError("provider_local_wheel_unavailable") from exc

    def _local_archive_bytes(self, directory: Path, url: str, size: int) -> bytes:
        with self._open_local_archive(directory, url, size) as archive:
            content = archive.read(size + 1)
        if len(content) != size:
            raise ValueError("provider_wheel_size_mismatch")
        return content

    def _remember_platform_archive(self, info: Path, content: bytes) -> None:
        """Keep the existing in-memory ceiling even with more local disk reads."""
        if info in self._native_wheel_archives:
            return
        limit = (
            _MAX_LOCAL_PROVIDER_TOTAL_BYTES
            if self._wheel_directory is not None
            else _MAX_PROVIDER_TOTAL_BYTES
        )
        if sum(map(len, self._native_wheel_archives.values())) + len(content) <= limit:
            self._native_wheel_archives[info] = content

    @contextmanager
    def _verified_wheel_stream(
        self,
        info: Path,
        url: str,
        size: int,
        expected_hash: str,
        *,
        native_member: str | None,
    ) -> Iterator[tuple[str, BinaryIO]]:
        # A local platform distribution may supply both roles. Reopen only
        # the same measured bytes, still checking the requested role's own
        # archive limits, lock digest, member and installed file.
        content = (
            self._native_wheel_archives.get(info)
            if native_member is not None or self._wheel_directory is not None
            else None
        )
        if content is not None and len(content) != size:
            raise ValueError("provider_wheel_size_mismatch")
        if content is None and (self._network_unavailable or size > self._remaining_bytes):
            raise ValueError("provider_wheel_budget_unavailable")
        if size > _MAX_PROVIDER_WHEEL_BYTES:
            directory = self._wheel_directory
            if (
                directory is None
                or native_member is not None
                or size > _MAX_LOCAL_PYTHON_WHEEL_BYTES
            ):
                raise ValueError("provider_locked_wheel_unavailable")
            with ExitStack() as lifetime:
                with self._open_local_archive(directory, url, size) as source:
                    self._remaining_bytes -= size
                    verified = lifetime.enter_context(tempfile.TemporaryFile(mode="w+b"))
                    digest = hashlib.sha256()
                    remaining = size
                    while remaining:
                        chunk = source.read(min(remaining, _WHEEL_STREAM_CHUNK_BYTES))
                        if not chunk:
                            raise ValueError("provider_wheel_size_mismatch")
                        if verified.write(chunk) != len(chunk):
                            raise OSError("provider_wheel_spool_write_incomplete")
                        digest.update(chunk)
                        remaining -= len(chunk)
                    if source.read(1):
                        raise ValueError("provider_wheel_size_mismatch")
                wheel_hash = f"sha256:{digest.hexdigest()}"
                if wheel_hash != expected_hash:
                    raise ValueError("provider_wheel_digest_mismatch")
                # Only the verified anonymous snapshot is read by the ZIP parser.
                verified.seek(0)
                yield wheel_hash, verified
            return

        if content is None:
            if self._wheel_directory is not None:
                content = self._local_archive_bytes(self._wheel_directory, url, size)
                self._remaining_bytes -= size
            else:
                self._remaining_bytes -= size
                try:
                    content = self._archive_bytes(url, size)
                except OSError:
                    self._network_unavailable = True
                    raise
        wheel_hash = f"sha256:{_sha(content)}"
        if wheel_hash != expected_hash:
            raise ValueError("provider_wheel_digest_mismatch")
        if native_member is not None:
            self._remember_platform_archive(info, content)
        with io.BytesIO(content) as verified:
            yield wheel_hash, verified

    @staticmethod
    def _wheel_tags(url: str) -> set[str]:
        filename = PurePosixPath(urllib.parse.urlsplit(url).path).name
        if not filename.endswith(".whl"):
            return set()
        parts = filename[:-4].rsplit("-", 3)
        if len(parts) != 4:
            return set()
        return {
            "-".join(tag) for tag in itertools.product(*(part.split(".") for part in parts[-3:]))
        }

    def _wheel_members(
        self, info: Path, native_member: str | None = None
    ) -> tuple[str, dict[str, str]] | None:
        cache_key = (info, native_member)
        if cache_key in self._wheels:
            return self._wheels[cache_key]
        result: tuple[str, dict[str, str]] | None = None
        try:
            metadata_path = info / "METADATA"
            wheel_path = info / "WHEEL"
            if (
                metadata_path.is_symlink()
                or wheel_path.is_symlink()
                or metadata_path.stat().st_size > 1024 * 1024
                or wheel_path.stat().st_size > 1024 * 1024
            ):
                raise ValueError("provider_installed_metadata_unsupported")
            metadata_bytes = metadata_path.read_bytes()
            wheel_bytes = wheel_path.read_bytes()
            metadata = email.parser.BytesParser().parsebytes(metadata_bytes, headersonly=True)
            wheel_metadata = email.parser.BytesParser().parsebytes(wheel_bytes, headersonly=True)
            names = metadata.get_all("Name", [])
            versions = metadata.get_all("Version", [])
            tags = wheel_metadata.get_all("Tag", [])
            if len(names) != 1 or len(versions) != 1 or not tags:
                raise ValueError("provider_distribution_metadata_invalid")
            name, version = str(names[0]), str(versions[0])
            packages = [
                package
                for package in self._packages
                if type(package) is dict
                and type(package.get("name")) is str
                and self._normalized_name(package["name"]) == self._normalized_name(name)
                and package.get("version") == version
            ]
            if len(packages) != 1 or type(packages[0].get("wheels")) is not list:
                raise ValueError("provider_locked_distribution_unavailable")
            wheel_size_limit = (
                _MAX_LOCAL_PYTHON_WHEEL_BYTES
                if self._wheel_directory is not None and native_member is None
                else _MAX_PROVIDER_WHEEL_BYTES
            )
            wheels = [
                wheel
                for wheel in packages[0]["wheels"]
                if type(wheel) is dict
                and type(wheel.get("url")) is str
                and type(wheel.get("hash")) is str
                and type(wheel.get("size")) is int
                and 0 < wheel["size"] <= wheel_size_limit
                and self._wheel_tags(wheel["url"]).intersection(str(tag) for tag in tags)
            ]
            if len(wheels) != 1:
                raise ValueError("provider_locked_wheel_unavailable")
            wheel = wheels[0]
            with (
                self._verified_wheel_stream(
                    info, wheel["url"], wheel["size"], wheel["hash"], native_member=native_member
                ) as (wheel_hash, source),
                zipfile.ZipFile(source) as archive,
            ):
                members = archive.infolist()
                names_in_archive = [member.filename for member in members]
                if len(names_in_archive) != len(set(names_in_archive)):
                    raise ValueError("provider_wheel_duplicate_member")
                metadata_names = [
                    name for name in names_in_archive if name.endswith(".dist-info/METADATA")
                ]
                if len(metadata_names) != 1:
                    raise ValueError("provider_wheel_metadata_invalid")
                dist_info = metadata_names[0].removesuffix("/METADATA")
                if (
                    archive.getinfo(metadata_names[0]).file_size > 1024 * 1024
                    or archive.getinfo(f"{dist_info}/WHEEL").file_size > 1024 * 1024
                ):
                    raise ValueError("provider_wheel_metadata_unsupported")
                if (
                    archive.read(metadata_names[0]) != metadata_bytes
                    or archive.read(f"{dist_info}/WHEEL") != wheel_bytes
                ):
                    raise ValueError("provider_installed_metadata_mismatch")
                source_hashes: dict[str, str] = {}
                total_size = 0
                for member in members:
                    if not member.filename.endswith(".py") and member.filename != native_member:
                        continue
                    mode = stat.S_IFMT(member.external_attr >> 16)
                    total_size += member.file_size
                    if (
                        not self._safe_member(member.filename)
                        or mode not in (0, stat.S_IFREG)
                        or member.file_size > 16 * 1024 * 1024
                        or total_size > 128 * 1024 * 1024
                    ):
                        raise ValueError("provider_wheel_source_unsupported")
                    source_hashes[member.filename] = _sha(archive.read(member))
                if (
                    native_member is None
                    and self._wheel_directory is not None
                    and isinstance(source, io.BytesIO)
                    and wheel_metadata.get_all("Root-Is-Purelib", []) == ["false"]
                    and any(
                        filename.endswith(tuple(importlib.machinery.EXTENSION_SUFFIXES))
                        for filename in names_in_archive
                    )
                ):
                    # Only small platform archives are in memory. A streamed
                    # Python wheel must never become a native candidate.
                    self._remember_platform_archive(info, source.getvalue())
                result = wheel_hash, source_hashes
        except (
            OSError,
            UnicodeError,
            ValueError,
            KeyError,
            RuntimeError,
            TypeError,
            zipfile.BadZipFile,
        ) as exc:
            result = None
            self._wheel_failures[info] = (
                exc.args[0]
                if type(exc) is ValueError and len(exc.args) == 1 and type(exc.args[0]) is str
                else type(exc).__name__
            )
        self._wheels[cache_key] = result
        return result

    def select_native(
        self, module_name: str, origin: str, *, _retained_only: bool = False
    ) -> tuple[str, str] | None:
        """Bind an explicitly selected extension file to its locked wheel member.

        The selected file is not an assertion about mapped machine code or the
        lifetime of an execution. Callers select the names they actually need.
        Extension package ``__init__`` files are outside this selection.
        """
        if type(module_name) is not str or type(origin) is not str or module_name in self._refused:
            return None
        try:
            path = Path(origin)
            if not path.is_relative_to(self._site_alias):
                return None
            relative = path.relative_to(self._site_alias)
            canonical = self._site / relative
            suffix = next(
                (
                    item
                    for item in importlib.machinery.EXTENSION_SUFFIXES
                    if relative.name.endswith(item)
                ),
                None,
            )
            if (
                suffix is None
                or ".." in relative.parts
                or canonical.resolve(strict=True) != canonical
                or path.resolve(strict=True) != canonical
                or not canonical.is_file()
            ):
                raise ValueError("provider_native_origin_invalid")
            parts = (*relative.parts[:-1], relative.name.removesuffix(suffix))
            if not all(part.isidentifier() for part in parts) or ".".join(parts) != module_name:
                raise ValueError("provider_native_name_mismatch")
            member = relative.as_posix()
            owners = self._record_owners().get(member, [])
            if len(owners) != 1:
                raise ValueError("provider_distribution_owner_unavailable")
            selected = (
                self._wheels.get((owners[0], member))
                if _retained_only
                else self._wheel_members(owners[0], native_member=member)
            )
            if selected is None:
                raise ValueError(self._wheel_failures.get(owners[0], "provider_wheel_unavailable"))
            wheel_hash, members = selected
            digest = members.get(member)
            if digest is None or _file_sha(canonical) != digest:
                raise ValueError("provider_installed_native_mismatch")
            checkout_relative = path.relative_to(self._root).as_posix()
            selection = (checkout_relative, digest, wheel_hash)
            if _retained_only:
                if self._selected.get(module_name) != selection:
                    raise ValueError("provider_selected_member_unavailable")
            else:
                self._selected[module_name] = selection
            return checkout_relative, digest
        except (OSError, ValueError) as exc:
            self._refused[module_name] = (
                exc.args[0]
                if type(exc) is ValueError and len(exc.args) == 1 and type(exc.args[0]) is str
                else type(exc).__name__
            )
            return None

    def select(
        self, module_name: str, origin: str, *, _retained_only: bool = False
    ) -> tuple[str, str] | None:
        """Bind a loaded path to verified wheel bytes or recheck an existing selection."""

        if type(module_name) is not str or type(origin) is not str or module_name in self._refused:
            return None
        try:
            path = Path(origin)
            if not path.is_relative_to(self._site_alias):
                return None
            site_relative = path.relative_to(self._site_alias)
            canonical_path = self._site / site_relative
            if (
                ".." in site_relative.parts
                or canonical_path.resolve(strict=True) != canonical_path
                or path.resolve(strict=True) != canonical_path
                or not canonical_path.is_file()
            ):
                raise ValueError("provider_source_origin_invalid")
            relative = site_relative.as_posix()
            parts = list(PurePosixPath(relative).with_suffix("").parts)
            if parts[-1] == "__init__":
                parts.pop()
            if (
                not parts
                or not all(part.isidentifier() for part in parts)
                or ".".join(parts) != module_name
            ):
                raise ValueError("provider_source_name_mismatch")
            owners = self._record_owners().get(relative, [])
            if len(owners) != 1:
                raise ValueError("provider_distribution_owner_unavailable")
            selected = (
                self._wheels.get((owners[0], None))
                if _retained_only
                else self._wheel_members(owners[0])
            )
            if selected is None:
                raise ValueError(self._wheel_failures.get(owners[0], "provider_wheel_unavailable"))
            wheel_hash, members = selected
            digest = members.get(relative)
            if digest is None or _file_sha(canonical_path) != digest:
                raise ValueError("provider_installed_source_mismatch")
            checkout_relative = path.relative_to(self._root).as_posix()
            member = (checkout_relative, digest, wheel_hash)
            if _retained_only:
                if self._selected.get(module_name) != member:
                    raise ValueError("provider_selected_member_unavailable")
            else:
                self._selected[module_name] = member
            return checkout_relative, digest
        except (OSError, ValueError) as exc:
            self._refused[module_name] = (
                exc.args[0]
                if type(exc) is ValueError and len(exc.args) == 1 and type(exc.args[0]) is str
                else type(exc).__name__
            )
            return None

    def failure_for(self, module_name: str) -> str | None:
        """Return the first unqualified-source reason for this process."""

        return self._refused.get(module_name)


def _measure_profile() -> dict[str, object]:
    """Compare named local assets with the independently retained local reference."""

    base = Path(sys.base_prefix)
    site = Path(sys.prefix) / "lib/python3.14/site-packages"
    paths = {
        "python_executable": Path(sys.executable).resolve(),
        "libpython": base / "lib/libpython3.14.dylib",
        "typing": base / "lib/python3.14/typing.py",
        "annotationlib": base / "lib/python3.14/annotationlib.py",
        "functools": base / "lib/python3.14/functools.py",
        "uv.lock": _PRODUCT / "uv.lock",
    }
    for name in _LOCAL_MEASUREMENTS:
        if name.startswith(("pydantic/", "pydantic_core/")):
            paths[name] = site / name
    rows: dict[str, object] = {}
    for role, path in paths.items():
        try:
            digest = _file_sha(path)
        except OSError:
            digest = None
        rows[role] = {
            "sha256": digest,
            "matches_local_reference": digest == _LOCAL_MEASUREMENTS[role],
        }
    return {
        "profile": "local-cpython-3.14.3-measurement-only",
        "flags": {
            "isolated": sys.flags.isolated,
            "no_site": sys.flags.no_site,
            "dont_write_bytecode": sys.flags.dont_write_bytecode,
            "optimize": sys.flags.optimize,
        },
        "implementation": sys.implementation.name,
        "version": tuple(sys.version_info[:3]),
        "assets": rows,
        "classification": "host_measured_not_independent_build_or_origin_proof",
        "wheel_member_reference": (
            "four selected installed files compared to full locked wheel archives; "
            "other members and actual loaded providers unqualified"
        ),
        "authority": False,
        "unresolved": (
            "host_appointment",
            "stdlib_native_build_mapping",
            "complete_provider_graph",
            "material_state",
            "protected_through_use",
        ),
    }


def _sanitized_environment() -> dict[str, str]:
    env = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith(("PYTHON", "DYLD_", "LD_"))
        and key not in {"PYTEST_ADDOPTS", "PYTEST_PLUGINS", "VIRTUAL_ENV"}
    }
    env["PYTEST_DISABLE_PLUGIN_AUTOLOAD"] = "1"
    return env


def _receive(channel: socket.socket) -> bytes:
    def exact(size: int) -> bytes:
        parts = bytearray()
        while len(parts) < size:
            part = channel.recv(size - len(parts))
            if not part:
                raise RuntimeError("host_channel_closed")
            parts.extend(part)
        return bytes(parts)

    size = int.from_bytes(exact(8), "big")
    if size <= 0 or size > _MAX_MESSAGE:
        raise RuntimeError("host_channel_message_size_invalid")
    return exact(size)


# The child executes this small bootstrap supplied as an argument by its actual
# parent, then compiles the exact host bytes delivered over the inherited socket.
_CHILD = r"""import base64, hashlib, json, os, socket, sys, types
fd = int(sys.argv[1])
channel = socket.socket(fileno=fd)
def read_exact(n):
    out = bytearray()
    while len(out) < n:
        block = channel.recv(n - len(out))
        if not block:
            raise RuntimeError("host_channel_closed")
        out.extend(block)
    return bytes(out)
n = int.from_bytes(read_exact(8), "big")
if n <= 0 or n > 8388608:
    raise RuntimeError("host_channel_message_size_invalid")
request = json.loads(read_exact(n))
if os.getppid() != request["parent_pid"]:
    raise RuntimeError("host_parent_mismatch")
source = base64.b64decode(request["host_source"], validate=True)
if hashlib.sha256(source).hexdigest() != request["host_sha256"]:
    raise RuntimeError("host_source_mismatch")
module = types.ModuleType("_polisyos_early_host")
module.__file__ = request["host_path"]
sys.modules[module.__name__] = module
host_code = compile(source, module.__file__, "exec", dont_inherit=True)
module.__dict__["_HOST_EXECUTION_CODE"] = host_code
exec(host_code, module.__dict__)
raise SystemExit(module._child_main(channel, request))
"""


def _n9_replay_unavailable(code: str) -> int:
    """Report an unavailable pre-dispatch requirement for the N9 replay."""

    print(json.dumps({"status": "unrun", "verdict": "UNRUN", "issues": [{"code": code}]}))
    return 2


def _n9_replay_fts_arguments(argv: Sequence[str]) -> tuple[Path, list[str]]:
    """Select the reference extension directory only for the finite N9 host."""
    parser = argparse.ArgumentParser(add_help=False, allow_abbrev=False)
    parser.add_argument("--fts-directory", type=Path)
    selected, remaining = parser.parse_known_args(argv)
    if selected.fts_directory is None:
        raise ValueError("promotion_contract_replay_fts_directory_required")
    try:
        directory = selected.fts_directory.resolve(strict=True)
        has_material = directory.is_dir() and any(
            path.is_file() for path in directory.glob("*/*/fts.duckdb_extension")
        )
    except (OSError, RuntimeError) as exc:
        raise ValueError("promotion_contract_replay_fts_material_unavailable") from exc
    if not has_material:
        raise ValueError("promotion_contract_replay_fts_material_unavailable")
    return directory, remaining


def _launch(
    mode: str,
    argv: Sequence[str],
    *,
    wheel_directory: Path | None = None,
    native_profile: str = "selected_modules",
    local_read_mib: int | None = None,
) -> int:
    _provider_read_limit(local=wheel_directory is not None, local_read_mib=local_read_mib)
    if type(native_profile) is not str or native_profile not in {
        "selected_modules",
        "locked_wheel_providers",
    }:
        raise ValueError("native_capture_profile_invalid")
    if mode == "confidence-ledger" and (
        wheel_directory is None or native_profile != "locked_wheel_providers"
    ):
        raise RuntimeError("confidence_ledger_requires_locked_wheel_profile")
    parent_startup_isolated = bool(
        sys.flags.isolated and sys.flags.no_site and sys.flags.dont_write_bytecode
    )
    n9_replay = mode == _N9_REPLAY_MODE
    protected = mode == _PROTECTED_PROMOTION_MODE
    if protected and (
        argv
        or not parent_startup_isolated
        or sys.flags.optimize
        or wheel_directory is None
        or native_profile != "locked_wheel_providers"
    ):
        raise RuntimeError("protected_promotion_launch_profile_unavailable")
    reference_fts_directory = None
    if n9_replay:
        if wheel_directory is None or native_profile != "locked_wheel_providers":
            return _n9_replay_unavailable("promotion_contract_replay_requires_locked_wheel_profile")
        if not parent_startup_isolated or sys.flags.optimize:
            return _n9_replay_unavailable("promotion_contract_replay_parent_startup_invalid")
        try:
            reference_fts_directory, argv = _n9_replay_fts_arguments(argv)
        except ValueError as exc:
            return _n9_replay_unavailable(str(exc))
    if (
        not (_PRODUCT / "src/polisyos").is_dir()
        or not (_PRODUCT / "uv.lock").is_file()
        or not (_PRODUCT / ".venv/bin/python").is_file()
    ):
        # Installed/source-export candidate use keeps its existing entry path.
        # It does not acquire a source-checkout host or an identity issuer.
        return _invoke_entry(mode, list(argv), candidate_reason="source_checkout_unavailable")
    try:
        (
            sources,
            exports,
            unparsed,
            source_frame,
            host_source,
            recorder_source,
        ) = _selected_snapshot(include_n9_registry=n9_replay or protected)
    except (OSError, RuntimeError, subprocess.SubprocessError) as exc:
        # Snapshot refusals carry bounded codes and selected relative input
        # names. Other exception text can come from local tools or paths.
        detail = str(exc) if type(exc) is _SourceSnapshotSelectionError else type(exc).__name__
        print(f"source execution evidence unavailable: {detail}", file=sys.stderr)
        return _invoke_entry(mode, list(argv), candidate_reason="source_snapshot_unavailable")
    parent, child = socket.socketpair()
    request = {
        "parent_pid": os.getpid(),
        "mode": mode,
        "argv": list(argv),
        "wheel_directory": None if wheel_directory is None else str(wheel_directory),
        "local_read_mib": local_read_mib,
        "native_capture_profile": native_profile,
        "root": str(_PRODUCT),
        "source_frame": source_frame,
        "sources": sources,
        "exports": exports,
        "unparsed_sources": unparsed,
        "host_path": str(_PRODUCT / "tools/authority_bootstrap.py"),
        "host_source": base64.b64encode(host_source).decode("ascii"),
        "host_sha256": _sha(host_source),
        "recorder_path": str(_PRODUCT / "tools/loaded_execution_capture.py"),
        "recorder_source": base64.b64encode(recorder_source).decode("ascii"),
        "recorder_sha256": _sha(recorder_source),
        "parent_startup_isolated": parent_startup_isolated,
    }
    payload = json.dumps(request, separators=(",", ":")).encode("utf-8")
    if len(payload) > _MAX_MESSAGE:
        raise RuntimeError("host_channel_message_size_invalid")
    process: subprocess.Popen[bytes] | None = None
    child_environment = _sanitized_environment()
    if mode == "confidence-ledger" or n9_replay:
        child_environment["JAX_PLATFORMS"] = "cpu"
    if reference_fts_directory is not None:
        child_environment["POLISYOS_DUCKDB_FTS_DIRECTORY"] = str(reference_fts_directory)
    try:
        # Only the selected checkout interpreter receives the fixed child
        # trampoline; arguments are passed without a shell.
        process = subprocess.Popen(  # noqa: S603
            [
                str(_PRODUCT / ".venv/bin/python"),
                "-I",
                "-S",
                "-B",
                "-c",
                _CHILD,
                str(child.fileno()),
            ],
            cwd=str(_PRODUCT),
            env=child_environment,
            pass_fds=(child.fileno(),),
        )
        child.close()
        parent.sendall(len(payload).to_bytes(8, "big") + payload)
        acknowledgement = bytearray()
        while len(acknowledgement) < len(b"installed\n"):
            block = parent.recv(len(b"installed\n") - len(acknowledgement))
            if not block:
                process.wait()
                raise RuntimeError("child_capture_installation_unavailable")
            acknowledgement.extend(block)
        if bytes(acknowledgement) not in (b"installed\n", b"candidate\n"):
            process.wait()
            raise RuntimeError("child_capture_installation_unavailable")
        return process.wait()
    except BaseException:
        if process is not None and process.returncode is None:
            with suppress(ProcessLookupError):
                os.kill(process.pid, signal.SIGTERM)
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                with suppress(ProcessLookupError):
                    os.kill(process.pid, signal.SIGKILL)
                process.wait(timeout=5)
        raise
    finally:
        parent.close()
        child.close()


def _launch_n11_worker(
    session: dict[str, object],
    *,
    worker_channel_fd: int,
    worker_kwargs: dict[str, object],
) -> tuple[subprocess.Popen[bytes], socket.socket, dict[str, object]]:
    """Launch one direct, source-captured N11 worker from the live host session.

    The worker is the actual isolated child process started here. It receives
    the exact source and lock snapshot already selected by this host, plus the
    N11 protocol descriptor. It does not inherit a multiprocessing spawn hook.
    """

    if (
        session is not _HOST_SESSION
        or sys.__dict__.get(_HOST_SLOT) is not session
        or session.get("phase") != "collecting"
        or session.get("pid") != os.getpid()
        or session.get("parent_pid") != os.getppid()
        or session.get("native_capture_profile") != "locked_wheel_providers"
    ):
        raise RuntimeError("n11_worker_host_session_unavailable")
    try:
        os.fstat(worker_channel_fd)
    except (OSError, TypeError, ValueError) as exc:
        raise RuntimeError("n11_worker_channel_unavailable") from exc
    source_snapshot = session.get("n11_worker_source_snapshot")
    if type(source_snapshot) is not MappingProxyType:
        raise RuntimeError("n11_worker_source_snapshot_unavailable")
    source_frame = source_snapshot.get("source_frame")
    sources = source_snapshot.get("sources")
    exports = source_snapshot.get("exports")
    if (
        type(source_frame) is not MappingProxyType
        or type(sources) is not MappingProxyType
        or type(exports) is not MappingProxyType
    ):
        raise RuntimeError("n11_worker_source_snapshot_invalid")
    request: dict[str, object] = {
        "root": source_snapshot["root"],
        "source_frame": dict(source_frame),
        "sources": {name: list(row) for name, row in sources.items()},
        "exports": {name: list(bindings) for name, bindings in exports.items()},
        "unparsed_sources": list(source_snapshot["unparsed_sources"]),
        "host_path": source_snapshot["host_path"],
        "host_source": source_snapshot["host_source"],
        "host_sha256": source_snapshot["host_sha256"],
        "recorder_path": source_snapshot["recorder_path"],
        "recorder_source": source_snapshot["recorder_source"],
        "recorder_sha256": source_snapshot["recorder_sha256"],
        "parent_startup_isolated": source_snapshot["parent_startup_isolated"],
        "wheel_directory": source_snapshot["wheel_directory"],
        "local_read_mib": source_snapshot.get("local_read_mib"),
    }
    if worker_kwargs.get("authority_scenario") == "missing_wheel_refusal_probe":
        test_path = worker_kwargs.get("_missing_wheel_directory")
        if type(test_path) is not str or Path(test_path).is_dir():
            raise RuntimeError("n11_worker_missing_wheel_fixture_invalid")
        request["wheel_directory"] = test_path
    request.update(
        {
            "parent_pid": os.getpid(),
            "mode": "n11_worker",
            "argv": [],
            "native_capture_profile": "locked_wheel_providers",
            "worker_fd": worker_channel_fd,
            "worker_kwargs": worker_kwargs,
        }
    )
    payload = json.dumps(request, separators=(",", ":")).encode("utf-8")
    if len(payload) > _MAX_MESSAGE:
        raise RuntimeError("n11_worker_request_too_large")

    host_parent, host_child = socket.socketpair()
    process: subprocess.Popen[bytes] | None = None
    startup_deadline = time.monotonic() + 60.0
    try:
        interpreter = _PRODUCT / ".venv/bin/python"
        if interpreter.resolve(strict=True) != Path(sys.executable).resolve(strict=True):
            raise RuntimeError("n11_worker_interpreter_mismatch")
        process = subprocess.Popen(  # noqa: S603
            [
                str(interpreter),
                "-I",
                "-S",
                "-B",
                "-c",
                _CHILD,
                str(host_child.fileno()),
            ],
            cwd=str(_PRODUCT),
            env=_sanitized_environment(),
            pass_fds=(host_child.fileno(), worker_channel_fd),
            start_new_session=True,
        )
        host_child.close()
        host_parent.settimeout(max(0.001, startup_deadline - time.monotonic()))
        host_parent.sendall(len(payload).to_bytes(8, "big") + payload)
        acknowledgement = bytearray()
        expected_ack = b"installed\n"
        while len(acknowledgement) < len(expected_ack):
            remaining = startup_deadline - time.monotonic()
            if remaining <= 0:
                raise RuntimeError("n11_worker_capture_installation_timeout")
            host_parent.settimeout(remaining)
            block = host_parent.recv(len(expected_ack) - len(acknowledgement))
            if not block:
                raise RuntimeError("n11_worker_capture_installation_unavailable")
            acknowledgement.extend(block)
        if bytes(acknowledgement) != expected_ack:
            raise RuntimeError("n11_worker_capture_refused")
        pid = process.pid
        pgid = os.getpgid(pid)
        sid = os.getsid(pid)
        if pid <= 0 or pgid != pid or sid != pid:
            raise RuntimeError("n11_worker_process_group_invalid")
        expected: dict[str, object] = {
            "pid": pid,
            "parent_pid": os.getpid(),
            "pgid": pgid,
            "sid": sid,
            "source_frame": dict(source_frame),
            "python_executable": str(Path(sys.executable).resolve(strict=True)),
            "python_prefix": str(Path(sys.prefix).resolve(strict=True)),
            "python_version": ".".join(str(part) for part in sys.version_info[:3]),
            "native_capture_profile": "locked_wheel_providers",
            "target_source_sha256": sources[
                "tools.quality.validation.check_layer3_gy_confidence_ledger"
            ][1],
        }
        return process, host_parent, expected
    except BaseException:
        if process is not None and process.returncode is None:
            with suppress(ProcessLookupError):
                os.kill(process.pid, signal.SIGTERM)
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                with suppress(ProcessLookupError):
                    os.kill(process.pid, signal.SIGKILL)
                process.wait(timeout=5)
        host_parent.close()
        raise
    finally:
        host_child.close()


def _retained_recorder_surface(
    recorder: ModuleType, recorder_code: CodeType
) -> tuple[
    type[object],
    tuple[tuple[str, object], ...],
    tuple[tuple[str, object], ...],
    tuple[tuple[object, ...], ...],
    tuple[tuple[object, ...], ...],
]:
    """Retain the recorder's source-owned callable and class surface.

    Mutable values reachable from those bindings, external modules and use-time
    mutation ownership remain separate, unestablished premises.
    """

    recorder_type = recorder.__dict__["SourceExecutionCapture"]
    if not isinstance(recorder_type, type):
        raise RuntimeError("recorder_type_unavailable")
    code_tree: list[CodeType] = []
    pending = [recorder_code]
    while pending:
        code = pending.pop()
        code_tree.append(code)
        pending.extend(value for value in code.co_consts if type(value) is CodeType)
    descriptors: list[tuple[str, object]] = []
    referenced_names: set[str] = set()
    pending_functions: list[FunctionType] = []
    pending_classes: list[type[object]] = [recorder_type]
    seen_functions: set[int] = set()
    seen_classes: set[int] = set()
    function_holds: list[tuple[object, ...]] = []
    class_holds: list[tuple[object, ...]] = []

    def descriptor_functions(value: object) -> tuple[FunctionType, ...]:
        if type(value) is FunctionType:
            return (value,)
        if type(value) is property:
            return cast(
                "tuple[FunctionType, ...]",
                tuple(
                    function
                    for function in (value.fget, value.fset, value.fdel)
                    if function is not None
                ),
            )
        if type(value) is classmethod:
            return (cast("FunctionType", value.__func__),)
        if type(value) is staticmethod:
            return (cast("FunctionType", value.__func__),)
        return ()

    for name, value in type.__getattribute__(recorder_type, "__dict__").items():
        if type(value) not in (FunctionType, property, classmethod, staticmethod):
            continue
        functions = descriptor_functions(value)
        if type(name) is not str or any(
            type(function) is not FunctionType
            or not any(function.__code__ is code for code in code_tree)
            or function.__globals__ is not recorder.__dict__
            for function in functions
        ):
            raise RuntimeError("recorder_descriptor_not_source_owned")
        descriptors.append((name, value))

    while pending_functions or pending_classes:
        if pending_classes:
            cls = pending_classes.pop()
            if id(cls) in seen_classes:
                continue
            seen_classes.add(id(cls))
            namespace = type.__getattribute__(cls, "__dict__")
            bases = type.__getattribute__(cls, "__bases__")
            fields = tuple(namespace.items())
            class_holds.append((cls, bases, fields))
            for _, value in fields:
                pending_functions.extend(descriptor_functions(value))
            continue
        function = pending_functions.pop()
        if type(function) is not FunctionType or id(function) in seen_functions:
            continue
        seen_functions.add(id(function))
        kwdefaults = function.__kwdefaults__
        if kwdefaults is not None and (
            type(kwdefaults) is not dict or any(type(key) is not str for key in kwdefaults)
        ):
            raise RuntimeError("recorder_function_defaults_unsupported")
        kwitems = () if kwdefaults is None else tuple(kwdefaults.items())
        closure = function.__closure__
        cells: list[tuple[object, bool, object]] = []
        for cell in closure or ():
            try:
                cells.append((cell, True, cell.cell_contents))
            except ValueError:
                cells.append((cell, False, None))
        function_holds.append(
            (
                function,
                function.__code__,
                function.__defaults__,
                kwdefaults,
                kwitems,
                closure,
                tuple(cells),
            )
        )
        if function.__globals__ is recorder.__dict__:
            names = _code_names(function.__code__)
            referenced_names.update(names)
            for name in names:
                value = recorder.__dict__.get(name)
                if type(value) is FunctionType and value.__globals__ is recorder.__dict__:
                    pending_functions.append(value)
                elif (
                    type(value) is type
                    and type.__getattribute__(value, "__module__") == recorder.__name__
                ):
                    pending_classes.append(value)
    globals_ = tuple(
        (name, recorder.__dict__[name])
        for name in sorted(referenced_names)
        if name in recorder.__dict__
    )
    return recorder_type, tuple(descriptors), globals_, tuple(function_holds), tuple(class_holds)


def _code_names(root: CodeType) -> set[str]:
    """Return the names referenced by a function's nested compiler code tree."""

    names: set[str] = set()
    pending = [root]
    while pending:
        code = pending.pop()
        names.update(code.co_names)
        pending.extend(item for item in code.co_consts if type(item) is CodeType)
    return names


def _same_named_references(expected: object, observed: object) -> bool:
    if type(expected) is not tuple or type(observed) is not tuple or len(expected) != len(observed):
        return False
    return all(
        type(left) is tuple
        and type(right) is tuple
        and len(left) == len(right) == 2
        and type(left[0]) is str
        and type(right[0]) is str
        and left[0] == right[0]
        and left[1] is right[1]
        for left, right in zip(expected, observed, strict=True)
    )


def _same_recorder_surface(expected: object, observed: object) -> bool:
    """Compare the retained recorder surface without calling its functions."""

    if (
        type(expected) is not tuple
        or type(observed) is not tuple
        or len(expected) != 5
        or len(observed) != 5
    ):
        return False
    if (
        expected[0] is not observed[0]
        or not _same_named_references(expected[1], observed[1])
        or not _same_named_references(expected[2], observed[2])
        or any(
            type(rows) is not tuple for rows in (expected[3], observed[3], expected[4], observed[4])
        )
    ):
        return False
    functions = {id(row[0]): row for row in observed[3] if type(row) is tuple and len(row) == 7}
    classes = {id(row[0]): row for row in observed[4] if type(row) is tuple and len(row) == 3}
    if len(functions) != len(expected[3]) or len(classes) != len(expected[4]):
        return False
    for held in expected[3]:
        if type(held) is not tuple or len(held) != 7:
            return False
        current = functions.get(id(held[0]))
        if (
            current is None
            or any(held[index] is not current[index] for index in (0, 1, 2, 3, 5))
            or not _same_named_references(held[4], current[4])
            or type(held[6]) is not tuple
            or type(current[6]) is not tuple
            or len(held[6]) != len(current[6])
            or any(
                type(left) is not tuple
                or type(right) is not tuple
                or len(left) != 3
                or len(right) != 3
                or any(a is not b for a, b in zip(left, right, strict=True))
                for left, right in zip(held[6], current[6], strict=True)
            )
        ):
            return False
    for held in expected[4]:
        if type(held) is not tuple or len(held) != 3:
            return False
        current_class = classes.get(id(held[0]))
        if (
            current_class is None
            or held[0] is not current_class[0]
            or type(held[1]) is not tuple
            or type(current_class[1]) is not tuple
            or len(held[1]) != len(current_class[1])
            or any(a is not b for a, b in zip(held[1], current_class[1], strict=True))
            or not _same_named_references(held[2], current_class[2])
        ):
            return False
    return True


def _recorder_surface_unchanged(session: dict[str, object]) -> bool:
    """Reconcile retained recorder callables before the host invokes any."""

    recorder = session.get("recorder")
    recorder_code = session.get("recorder_code")
    expected = session.get("recorder_surface")
    capture = session.get("capture")
    if (
        type(recorder) is not ModuleType
        or type(recorder_code) is not CodeType
        or type(expected) is not tuple
        or len(expected) != 5
        or type(expected[0]) is not type
        or type(capture) is not expected[0]
    ):
        return False
    try:
        class_namespace = type.__getattribute__(expected[0], "__dict__")
        if type(class_namespace.get("__dict__")) is not GetSetDescriptorType:
            return False
        namespace = object.__getattribute__(capture, "__dict__")
        if type(namespace) is not dict or type(expected[1]) is not tuple:
            return False
        if any(
            type(row) is not tuple or len(row) != 2 or type(row[0]) is not str
            for row in expected[1]
        ):
            return False
        descriptor_names = {row[0] for row in expected[1]}
        if any(type(key) is str and key in descriptor_names for key in namespace):
            return False
        observed = _retained_recorder_surface(recorder, recorder_code)
        return _same_recorder_surface(expected, observed)
    except (AttributeError, KeyError, RuntimeError, TypeError, ValueError):
        return False


def _child_main(channel: socket.socket, request: dict[str, object]) -> int:
    global _HOST_SESSION
    if not (sys.flags.isolated and sys.flags.no_site and sys.flags.dont_write_bytecode):
        raise RuntimeError("child_startup_flags_invalid")
    local_read_mib = request.get("local_read_mib")
    _provider_read_limit(
        local=type(request.get("wheel_directory")) is str, local_read_mib=local_read_mib
    )
    native_profile = request.get("native_capture_profile", "selected_modules")
    if type(native_profile) is not str or native_profile not in {
        "selected_modules",
        "locked_wheel_providers",
    }:
        raise RuntimeError("native_capture_profile_invalid")
    if os.getppid() != request["parent_pid"] or Path(str(request["root"])).resolve() != _PRODUCT:
        raise RuntimeError("child_host_binding_invalid")
    if _HOST_SLOT in sys.__dict__ or _HOST_SESSION is not None:
        raise RuntimeError("child_host_already_installed")
    recorder_bytes = base64.b64decode(str(request["recorder_source"]), validate=True)
    if _sha(recorder_bytes) != request["recorder_sha256"]:
        raise RuntimeError("child_recorder_source_mismatch")
    recorder = ModuleType(_CAPTURE_MODULE)
    recorder.__file__ = str(request["recorder_path"])
    sys.modules[_CAPTURE_MODULE] = recorder
    # The child executes exactly the parent-selected recorder bytes; this is
    # evidence collection, not an authority grant or an arbitrary code sandbox.
    recorder_code = compile(recorder_bytes, recorder.__file__, "exec", dont_inherit=True)
    exec(recorder_code, recorder.__dict__)  # noqa: S102
    sources = {
        name: recorder.ExpectedSource(relative, digest)
        for name, (relative, digest) in cast(
            "dict[str, tuple[str, str]]", request["sources"]
        ).items()
    }
    capture = None
    capture_failure = None
    selector: _LockedWheelSourceSelector | None = None
    selector_failure = None
    lock_path = _PRODUCT / "uv.lock"
    selected_lock_sha256 = None
    site = Path(sys.prefix) / "lib/python3.14/site-packages"
    try:
        lock_bytes = lock_path.read_bytes()
        lock_sha256 = _sha(lock_bytes)
        source_frame = cast("dict[str, str]", request["source_frame"])
        if (
            lock_path.resolve(strict=True) != lock_path
            or lock_sha256 != source_frame["lock_sha256"]
        ):
            raise ValueError("provider_lock_source_changed")
        wheel_directory = request.get("wheel_directory")
        if wheel_directory is not None and type(wheel_directory) is not str:
            raise ValueError("provider_wheel_directory_unavailable")
        selector = _LockedWheelSourceSelector(
            _PRODUCT,
            site,
            lock_bytes,
            wheel_directory=None if wheel_directory is None else Path(wheel_directory),
            local_read_mib=cast("int | None", local_read_mib),
        )
        selected_lock_sha256 = lock_sha256
    except (KeyError, OSError, TypeError, UnicodeError, ValueError) as exc:
        selector_failure = type(exc).__name__
    select_wheel_source = None if selector is None else selector.select
    selector_code = None if select_wheel_source is None else select_wheel_source.__func__.__code__
    select_wheel_native = None if selector is None else selector.select_native
    native_selector_code = (
        None if select_wheel_native is None else select_wheel_native.__func__.__code__
    )
    held_members: dict[str, tuple[str, str, str]] = {}
    held_native_members: dict[str, tuple[str, str, str]] = {}

    def select_locked_source(module_name: str, origin: str) -> tuple[str, str] | None:
        if (
            selector is None
            or select_wheel_source is None
            or select_wheel_source.__func__.__code__ is not selector_code
        ):
            return None
        selected = select_wheel_source(module_name, origin)
        if selected is not None:
            member = selector._selected[module_name]
            if held_members.setdefault(module_name, member) != member:
                return None
        return selected

    def select_locked_native(module_name: str, origin: str) -> tuple[str, str] | None:
        if (
            selector is None
            or select_wheel_native is None
            or select_wheel_native.__func__.__code__ is not native_selector_code
        ):
            return None
        selected = select_wheel_native(module_name, origin)
        if selected is not None:
            member = selector._selected[module_name]
            if held_native_members.setdefault(module_name, member) != member:
                return None
        return selected

    try:
        exports = {
            name: set(bindings)
            for name, bindings in cast("dict[str, list[str]]", request["exports"]).items()
        }
        # The owner handoff is a private bootstrap protocol, not a domain-symbol
        # exception. It is retained before the owner module completes.
        exports.setdefault("polisyos.runtime.quality.confidence_ledger", set()).update(
            _OWNER_CAPTURE_EXPORTS
        )
        capture = recorder.SourceExecutionCapture(
            _PRODUCT,
            sources,
            exports=exports,
            external_source_selector=None if selector is None else select_locked_source,
            external_native_selector=None if selector is None else select_locked_native,
            external_native_modules=frozenset() if selector is None else _LOCKED_NATIVE_MODULES,
            external_source_root=None if selector is None else site,
            external_native_profile="selected_modules" if selector is None else native_profile,
        )
        capture.install()
    except (recorder.CaptureError, OSError, ValueError) as exc:
        capture_failure = type(exc).__name__
        # Constructor failure is an attempted generation too. Do not let a
        # later recorder module adopt imports from this failed startup.
        if recorder._PROCESS_OWNER_SLOT not in sys.__dict__:
            sys.__dict__[recorder._PROCESS_OWNER_SLOT] = object()
    host_code = globals().get("_HOST_EXECUTION_CODE")
    if type(host_code) is not CodeType:
        raise RuntimeError("host_execution_code_unavailable")
    recorder_surface = _retained_recorder_surface(recorder, recorder_code)
    (
        recorder_type,
        recorder_descriptors,
        recorder_globals,
        recorder_functions,
        recorder_classes,
    ) = recorder_surface

    def member_endpoint_is_current(reader_name: str, reader: object) -> bool:
        return (
            _HOST_SESSION is session
            and sys.__dict__.get(_HOST_SLOT) is session
            and session.get("capture") is capture
            and session.get("external_source_selector") is selector
            and session.get(reader_name) is reader
            and session.get("phase") == "collecting"
            and session.get("pid") == os.getpid()
            and session.get("parent_pid") == os.getppid()
            and _recorder_surface_unchanged(session)
        )

    def locked_python_member(module_name: str) -> tuple[str, str, str, str, str] | None:
        """Reconcile a recorded member at this live host endpoint."""
        if (
            type(module_name) is not str
            or selector is None
            or select_wheel_source is None
            or selected_lock_sha256 is None
            or capture is None
            or not member_endpoint_is_current("locked_python_member", locked_python_member)
            or select_wheel_source.__func__.__code__ is not selector_code
            or vars(capture).get("_external_source_selector") is not select_locked_source
        ):
            return None
        member = held_members.get(module_name)
        if member is None or selector._selected.get(module_name) != member:
            return None
        try:
            execution = capture.completed(module_name)
            capture.assert_retained(frozenset({module_name}))
            if (
                type(execution) is not recorder.ModuleExecution
                or (execution.relative_path, execution.source_sha256) != member[:2]
                or lock_path.resolve(strict=True) != lock_path
                or _file_sha(lock_path) != selected_lock_sha256
                or select_wheel_source(module_name, execution.origin, _retained_only=True)
                != member[:2]
            ):
                return None
        except (ImportError, OSError, RuntimeError, TypeError, ValueError):
            return None
        return (module_name, *member, selected_lock_sha256)

    def locked_native_member(module_name: str) -> tuple[str, str, str, str, str] | None:
        """Reopen one completed native selection without reselecting the wheel."""
        if (
            type(module_name) is not str
            or (native_profile == "selected_modules" and module_name not in _LOCKED_NATIVE_MODULES)
            or selector is None
            or select_wheel_native is None
            or selected_lock_sha256 is None
            or capture is None
            or not member_endpoint_is_current("locked_native_member", locked_native_member)
            or select_wheel_native.__func__.__code__ is not native_selector_code
            or vars(capture).get("_external_native_selector") is not select_locked_native
            or vars(capture).get("_external_native_profile") != native_profile
        ):
            return None
        member = held_native_members.get(module_name)
        if member is None or selector._selected.get(module_name) != member:
            return None
        try:
            execution = capture.completed_native(module_name)
            if (
                type(execution) is not recorder.NativeModuleExecution
                or (execution.relative_path, execution.file_sha256) != member[:2]
                or lock_path.resolve(strict=True) != lock_path
                or _file_sha(lock_path) != selected_lock_sha256
                or select_wheel_native(module_name, execution.spec.origin, _retained_only=True)
                != member[:2]
            ):
                return None
        except (ImportError, OSError, RuntimeError, TypeError, ValueError):
            return None
        return (module_name, *member, selected_lock_sha256)

    # Strong live references stay in this child; a serialized request or parent
    # process cannot provide an installed capture to a different process.
    profile = _measure_profile()
    if native_profile == "locked_wheel_providers":
        profile["native_capture_scope"] = "actually-loaded-locked-wheel-providers/1"
    profile["parent_startup_isolated"] = request["parent_startup_isolated"]
    profile["parent_startup_classification"] = "host_reported_not_independent_appointment"
    source_frame_values = cast("dict[str, str]", request["source_frame"])
    source_roster = MappingProxyType(
        {
            name: tuple(member)
            for name, member in cast("dict[str, tuple[str, str]]", request["sources"]).items()
        }
    )
    export_roster = MappingProxyType(
        {
            name: tuple(names)
            for name, names in cast("dict[str, list[str]]", request["exports"]).items()
        }
    )
    worker_source_snapshot = MappingProxyType(
        {
            "root": request["root"],
            "source_frame": MappingProxyType(dict(source_frame_values)),
            "sources": source_roster,
            "exports": export_roster,
            "unparsed_sources": tuple(cast("list[str]", request["unparsed_sources"])),
            "host_path": request["host_path"],
            "host_source": request["host_source"],
            "host_sha256": request["host_sha256"],
            "recorder_path": request["recorder_path"],
            "recorder_source": request["recorder_source"],
            "recorder_sha256": request["recorder_sha256"],
            "parent_startup_isolated": request["parent_startup_isolated"],
            "wheel_directory": request["wheel_directory"],
            "local_read_mib": local_read_mib,
        }
    )
    session = {
        "pid": os.getpid(),
        "parent_pid": os.getppid(),
        "channel": channel,
        "recorder": recorder,
        "host_code": host_code,
        "recorder_code": recorder_code,
        "recorder_type": recorder_type,
        "recorder_descriptors": recorder_descriptors,
        "recorder_globals": recorder_globals,
        "recorder_functions": recorder_functions,
        "recorder_classes": recorder_classes,
        "recorder_surface": recorder_surface,
        "capture": capture,
        "external_source_selector": selector,
        "external_source_selector_failure": selector_failure,
        "native_capture_profile": native_profile,
        "locked_python_member": locked_python_member,
        "locked_native_member": locked_native_member,
        "profile": profile,
        "source_frame": dict(source_frame_values),
        "n11_worker_source_snapshot": worker_source_snapshot,
        "launch_n11_worker": _launch_n11_worker,
        "host_sha256": request["host_sha256"],
        "recorder_sha256": request["recorder_sha256"],
        "unparsed_sources": tuple(cast("list[str]", request["unparsed_sources"])),
        "phase": "collecting" if capture_failure is None else "failed",
        "last_owner_diagnostic": None
        if capture_failure is None
        else {"status": "not_established", "failure": capture_failure},
        "handoff": handoff_if_ready,
    }
    _HOST_SESSION = session
    sys.__dict__[_HOST_SLOT] = session
    sys.path[:0] = [str(_PRODUCT / "src"), str(_PRODUCT), str(site)]
    mode = str(request["mode"])
    session["n11_worker"] = mode == "n11_worker"
    session["worker_terminal"] = None
    session["worker_stage_results"] = []
    arguments = list(cast("list[str]", request["argv"]))
    if mode == "n11_worker" and (
        capture_failure is not None
        or selector is None
        or selector_failure is not None
        or native_profile != "locked_wheel_providers"
        or type(request.get("worker_fd")) is not int
        or type(request.get("worker_kwargs")) is not dict
    ):
        session["phase"] = "failed"
        channel.sendall(b"candidate\n")
        _close_host_capture(session)
        return 1
    if mode in {_N9_REPLAY_MODE, _PROTECTED_PROMOTION_MODE} and (
        capture_failure is not None
        or selector is None
        or selector_failure is not None
        or native_profile != "locked_wheel_providers"
        or request.get("parent_startup_isolated") is not True
        or type(request.get("wheel_directory")) is not str
        or "n9_registry_sha256" not in source_frame_values
    ):
        session["phase"] = "failed"
        channel.sendall(b"candidate\n")
        _close_host_capture(session)
        if mode == _PROTECTED_PROMOTION_MODE:
            return 1
        return _n9_replay_unavailable("promotion_contract_replay_capture_unavailable")
    channel.sendall(b"installed\n" if capture_failure is None else b"candidate\n")
    return_code = 0
    prepared_receipt: dict[str, object] | None = None
    try:
        if mode == "n11_worker":
            from multiprocessing.connection import Connection

            worker_connection = Connection(cast("int", request["worker_fd"]))
            module = importlib.import_module(
                "tools.quality.validation.check_layer3_gy_confidence_ledger"
            )
            handoff_if_ready()
            entry = module.__dict__.get("_closeout_authority_worker_entry")
            if not callable(entry):
                raise RuntimeError("n11_worker_entry_unavailable")
            entry_result = entry(
                worker_connection,
                cast("dict[str, object]", request["worker_kwargs"]),
            )
            return_code = entry_result if type(entry_result) is int else 0
        else:
            return_code = _invoke_entry(mode, arguments)
    finally:
        try:
            sys.stdout.flush()
            sys.stderr.flush()
        finally:
            try:
                if mode == "n11_worker" and session.get("phase") == "collecting":
                    prepared_receipt = _prepare_n11_worker_receipt(session)
            finally:
                _close_host_capture(session)
    if mode == "n11_worker":
        if session.get("phase") != "closed":
            raise RuntimeError("n11_worker_capture_not_closed")
        if prepared_receipt is None:
            raise RuntimeError("n11_worker_capture_receipt_missing")
        receipt = _n11_worker_closed_receipt(session, prepared_receipt)
        payload = json.dumps(receipt, separators=(",", ":")).encode("utf-8")
        channel.sendall(len(payload).to_bytes(8, "big") + payload)
    return return_code


def _prepare_n11_worker_receipt(session: dict[str, object]) -> dict[str, object]:
    """Freeze the live worker capture and consumed provider callbacks before close."""

    if (
        session is not _HOST_SESSION
        or sys.__dict__.get(_HOST_SLOT) is not session
        or session.get("phase") != "collecting"
        or session.get("pid") != os.getpid()
        or session.get("parent_pid") != os.getppid()
    ):
        raise RuntimeError("n11_worker_closed_endpoint_invalid")
    capture = session.get("capture")
    if capture is None:
        raise RuntimeError("n11_worker_capture_missing")
    target_name = "tools.quality.validation.check_layer3_gy_confidence_ledger"
    execution = capture.completed(target_name)
    capture.assert_retained(frozenset({target_name}))
    selector = session.get("external_source_selector")
    if type(selector) is not _LockedWheelSourceSelector:
        raise RuntimeError("n11_worker_source_selector_unavailable")
    provider_names = (
        "sklearn.linear_model",
        "sklearn.linear_model._base",
        "sklearn.linear_model._logistic",
    )
    if any(name in sys.modules and name not in selector._selected for name in provider_names):
        raise RuntimeError("n11_worker_provider_import_unselected")
    python_members: list[list[str]] = []
    for name in provider_names:
        if name in selector._selected:
            member = session["locked_python_member"](name)
            if type(member) is not tuple or len(member) != 5:
                raise RuntimeError("n11_worker_provider_endpoint_not_current")
            python_members.append(list(cast("tuple[str, str, str, str, str]", member)))
    native_names = ("numpy._core._multiarray_umath",)
    if any(name in sys.modules and name not in selector._selected for name in native_names):
        raise RuntimeError("n11_worker_native_import_unselected")
    native_members: list[list[str]] = []
    for name in native_names:
        if name in selector._selected:
            member = session["locked_native_member"](name)
            if type(member) is not tuple or len(member) != 5:
                raise RuntimeError("n11_worker_native_endpoint_not_current")
            native_members.append(list(cast("tuple[str, str, str, str, str]", member)))
    source_snapshot = session.get("n11_worker_source_snapshot")
    if type(source_snapshot) is not MappingProxyType:
        raise RuntimeError("n11_worker_source_snapshot_unavailable")
    source_frame = source_snapshot.get("source_frame")
    if type(source_frame) is not MappingProxyType:
        raise RuntimeError("n11_worker_source_frame_invalid")
    selected_frame = dict(source_frame)
    return {
        "schema": "policyos.e02.n11.authority-worker-capture-closed.v1",
        "status": "observed_candidate",
        "authority": False,
        "pid": os.getpid(),
        "parent_pid": os.getppid(),
        "phase": "collecting",
        "source_frame": selected_frame,
        "native_capture_profile": session["native_capture_profile"],
        "lock_sha256": selected_frame["lock_sha256"],
        "python_executable": str(Path(sys.executable).resolve(strict=True)),
        "python_prefix": str(Path(sys.prefix).resolve(strict=True)),
        "python_version": ".".join(str(part) for part in sys.version_info[:3]),
        "target_module": target_name,
        "target_source_sha256": execution.source_sha256,
        "locked_python_members": python_members,
        "locked_native_members": native_members,
        "worker_terminal": session.get("worker_terminal"),
    }


def _n11_worker_closed_receipt(
    session: dict[str, object], prepared: dict[str, object]
) -> dict[str, object]:
    """Bind the pre-close worker capture to a successful recorder close."""

    if (
        session is not _HOST_SESSION
        or sys.__dict__.get(_HOST_SLOT) is not session
        or session.get("phase") != "closed"
        or prepared.get("phase") != "collecting"
        or prepared.get("pid") != os.getpid()
        or prepared.get("parent_pid") != os.getppid()
    ):
        raise RuntimeError("n11_worker_closed_endpoint_invalid")
    receipt = dict(prepared)
    receipt["phase"] = "closed"
    return receipt


def _close_host_capture(session: dict[str, object]) -> None:
    """Release a verified capture after its target and output are complete."""

    capture = session.get("capture")
    if capture is None:
        return
    if (
        session.get("owner_capture_state") == "retained"
        and session.get("owner_endpoint_checked") is not True
    ):
        _check_owner_capture_at_endpoint(session, "post_target_close")
    host_failed = session.get("phase") == "failed"
    if not _recorder_surface_unchanged(session):
        session["phase"] = "failed"
        raise RuntimeError("host_recorder_surface_changed")
    lifecycle = cast("_CaptureLifecycle", capture)
    try:
        lifecycle.close()
    except BaseException:
        session["phase"] = "failed"
        raise
    session["phase"] = "failed" if host_failed or lifecycle.failed else "closed"


def _attach_tools_handoff() -> None:
    """Install the held host callback only into the actually captured runner."""

    session = _HOST_SESSION
    if type(session) is not dict or session["phase"] != "collecting":
        return
    if not _recorder_surface_unchanged(session):
        session["phase"] = "failed"
        session["last_owner_diagnostic"] = {
            "status": "not_established",
            "failure": "host_recorder_surface_changed",
        }
        return
    capture = session["capture"]
    try:
        runner = capture.completed("tools.lib.runner").module
        for name in ("_HOST_HANDOFF", "_HOST_HANDOFF_ANCHOR", "_HOST_HANDOFF_GLOBALS"):
            found, value = session["recorder"]._passive_lookup(runner.__dict__, name)
            if not found or value is not None:
                return
        runner.__dict__["_HOST_HANDOFF"] = handoff_if_ready
        runner.__dict__["_HOST_HANDOFF_ANCHOR"] = handoff_if_ready
        runner.__dict__["_HOST_HANDOFF_GLOBALS"] = handoff_if_ready.__globals__
    except (AttributeError, ImportError, TypeError):
        return


def _invoke_entry(mode: str, arguments: list[str], *, candidate_reason: str | None = None) -> int:
    if mode == _PROTECTED_PROMOTION_MODE and (candidate_reason is not None or arguments):
        return 1
    if mode == _N9_REPLAY_MODE and candidate_reason is not None:
        return _n9_replay_unavailable(candidate_reason)
    # An unavailable source snapshot stays candidate work, including when the
    # parent was started with -I -S and has no checkout or venv site on sys.path.
    site = Path(sys.prefix) / "lib/python3.14/site-packages"
    for path in reversed((_PRODUCT / "src", _PRODUCT, site)):
        rendered = str(path)
        if path.is_dir() and rendered not in sys.path:
            sys.path.insert(0, rendered)
    if mode == "test":
        previous_autoload = os.environ.get("PYTEST_DISABLE_PLUGIN_AUTOLOAD")
        os.environ["PYTEST_DISABLE_PLUGIN_AUTOLOAD"] = "1"
        try:
            pytest = importlib.import_module("pytest")
            # pytest.ini uses these plugins even when no external tests are selected.
            # Explicit loading is not itself plugin authority qualification.
            # Assertion rewriting installs a mutable finder after the recorder
            # has pinned the import surface. Plain asserts retain their semantics.
            plugin_args = [
                "--assert=plain",
                "-p",
                "pytest_benchmark.plugin",
                "-p",
                "pytest_asyncio.plugin",
            ]
            return int(pytest.main([*plugin_args, *arguments], plugins=[_CollectionHandoff()]))
        finally:
            if previous_autoload is None:
                os.environ.pop("PYTEST_DISABLE_PLUGIN_AUTOLOAD", None)
            else:
                os.environ["PYTEST_DISABLE_PLUGIN_AUTOLOAD"] = previous_autoload
    if mode == "diagnose":
        if arguments:
            raise RuntimeError("host_diagnostic_arguments_unsupported")
        session = _HOST_SESSION
        if candidate_reason is None and type(session) is dict:
            importlib.import_module("polisyos.runtime.quality.confidence_ledger")
            handoff_if_ready()
            _check_owner_capture_at_endpoint(session, "diagnose_before_output")
            report = {"profile": session["profile"], "owner": session["last_owner_diagnostic"]}
            selector = session.get("external_source_selector")
            if type(selector) is _LockedWheelSourceSelector:
                report["external_provider_sources"] = {
                    "selected_modules": len(selector._selected),
                    "refused_modules": len(selector._refused),
                    "archive_read_limit_bytes": selector._read_limit_bytes,
                    "archive_bytes_charged": selector._read_limit_bytes - selector._remaining_bytes,
                    "archive_transport": (
                        "network" if selector._wheel_directory is None else "retained_directory"
                    ),
                    "failure_codes": sorted(set(selector._refused.values())),
                    "scope": (
                        "observed locked wheel source and selected native members; "
                        "provider authority not established"
                    ),
                }
            else:
                report["external_provider_sources"] = {
                    "status": "not_established",
                    "failure": session.get("external_source_selector_failure"),
                }
        else:
            report = {
                "profile": {"authority": False},
                "owner": {
                    "status": "not_established",
                    "failure": candidate_reason or "source_execution_capture_unavailable",
                },
            }
        print(json.dumps(report, sort_keys=True))
        return 0
    if mode not in _ENTRY_TARGETS:
        raise RuntimeError("host_target_unsupported")
    module_name, callable_name, accepts_argv = _ENTRY_TARGETS[mode]
    target_module = importlib.import_module(module_name)
    if mode == "tools":
        _attach_tools_handoff()
    handoff_if_ready()
    target = getattr(target_module, callable_name)
    if accepts_argv:
        result = target(arguments)
    else:
        previous_argv = sys.argv
        sys.argv = ["polisy" if mode == "polisy" else "polisyos-causal-capabilities", *arguments]
        try:
            result = target()
        finally:
            sys.argv = previous_argv
    return result if type(result) is int else 0


class _CollectionHandoff:
    def pytest_configure(self, config: pytest.Config) -> None:
        workers = config.getoption("numprocesses", default=None)
        transports = config.getoption("tx", default=())
        distribution = config.getoption("dist", default="no")
        if workers not in (None, 0, "0") or (transports and distribution != "no"):
            raise RuntimeError("parallel_test_workers_require_independent_bootstrap")

    def pytest_collection_finish(self, session: object) -> None:
        handoff_if_ready()


def _handoff_failure_code(exc: Exception) -> str:
    """Report known owner protocol failures without exposing arbitrary exception text."""
    if type(exc) is RuntimeError and len(exc.args) == 1 and type(exc.args[0]) is str:
        code = exc.args[0]
        if code in {
            "owner_capture_diagnostic_type_unavailable",
            "owner_capture_not_collecting",
            "owner_execution_binding_unavailable",
            "owner_callback_binding_unavailable",
            "owner_capture_finalizer_result_invalid",
        }:
            return code
    return type(exc).__name__


def handoff_if_ready() -> None:
    """Offer one live capture to the completed ledger owner."""

    session = _HOST_SESSION
    if type(session) is not dict or sys.__dict__.get(_HOST_SLOT) is not session:
        return
    if session["phase"] != "collecting":
        return
    if session.get("owner_capture_attempted") is True:
        return
    if session["pid"] != os.getpid() or session["parent_pid"] != os.getppid():
        session["phase"] = "failed"
        session["owner_capture_state"] = "failed"
        return
    if not _recorder_surface_unchanged(session):
        session["phase"] = "failed"
        session["owner_capture_state"] = "failed"
        session["last_owner_diagnostic"] = {
            "status": "not_established",
            "failure": "host_recorder_surface_changed",
        }
        return
    module = sys.modules.get("polisyos.runtime.quality.confidence_ledger")
    if type(module) is not ModuleType:
        return
    capture = session["capture"]
    recorder = session["recorder"]
    capture_failure = None
    try:
        diagnostic = capture.diagnostic()
        if type(diagnostic) is not recorder.__dict__.get("SourceCaptureDiagnostic"):
            raise RuntimeError("owner_capture_diagnostic_type_unavailable")
        if diagnostic.phase != "collecting":
            capture_failure = diagnostic.failure_code
            raise RuntimeError("owner_capture_not_collecting")
        execution = capture.completed(module.__name__)
    except Exception as exc:
        capture_error = recorder.__dict__.get("CaptureError")
        if (
            type(exc) is capture_error
            and type(exc.args) is tuple
            and exc.args == ("module_not_completed",)
        ):
            # A provisional circular-import module may be offered again once
            # its initializer completes. No owner attempt has begun yet.
            return
        session["phase"] = "failed"
        session["owner_capture_state"] = "failed"
        session["owner_capture_attempted"] = True
        session["last_owner_diagnostic"] = {
            "status": "not_established",
            "failure": _handoff_failure_code(exc),
            "capture_failure": capture_failure,
        }
        return
    if (
        type(execution) is not recorder.__dict__.get("ModuleExecution")
        or type(execution.code) is not CodeType
        or execution.module is not module
    ):
        session["phase"] = "failed"
        session["owner_capture_state"] = "failed"
        session["owner_capture_attempted"] = True
        session["last_owner_diagnostic"] = {
            "status": "not_established",
            "failure": "owner_execution_binding_unavailable",
        }
        return

    # A pending owner remains retryable; from this point an exact completed
    # owner has begun its one sticky finalization attempt.
    session["owner_capture_attempted"] = True
    try:
        callback = _completed_owner_callback(
            capture, module, execution, "_seal_loaded_execution_capture"
        )
        report = callback(session["recorder"], capture)
        if (
            type(report) is not dict
            or report.get("status") != "not_established"
            or report.get("protected_loaded_execution_status") != "not_established"
            or report.get("owner_observation_state") not in ("retained", "failed")
        ):
            raise RuntimeError("owner_capture_finalizer_result_invalid")
        session["last_owner_diagnostic"] = report
        session["owner_capture_state"] = report["owner_observation_state"]
        if report["owner_observation_state"] == "failed":
            session["phase"] = "failed"
    except Exception as exc:
        session["phase"] = "failed"
        session["owner_capture_state"] = "failed"
        session["last_owner_diagnostic"] = {
            "status": "not_established",
            "failure": _handoff_failure_code(exc),
        }
    # The owner reports bounded import and provider observations. Full provider
    # qualification and protection through use remain separate.


def _completed_owner_callback(
    capture: object,
    module: ModuleType,
    execution: object,
    callback_name: str,
) -> FunctionType:
    """Return an exact captured callback from the completed ledger module."""

    capture_api = cast("Any", capture)
    execution_record = cast("Any", execution)
    if (
        type(callback_name) is not str
        or type(execution_record.code) is not CodeType
        or execution_record.module is not module
    ):
        raise RuntimeError("owner_execution_binding_unavailable")
    callback = capture_api.completed_binding(module.__name__, callback_name)
    if (
        type(callback) is not FunctionType
        or callback.__globals__ is not module.__dict__
        or not capture_api._code_belongs_to(execution_record.code, callback.__code__)
    ):
        raise RuntimeError("owner_callback_binding_unavailable")
    return callback


def _check_owner_capture_at_endpoint(
    session: object,
    endpoint_role: str,
) -> None:
    """Recheck only the owner-retained bindings before the recorder closes."""

    if type(session) is not dict or session.get("owner_capture_state") != "retained":
        return
    if session.get("owner_endpoint_checked") is True:
        return
    module = sys.modules.get("polisyos.runtime.quality.confidence_ledger")
    capture = session.get("capture")
    if (
        session is not _HOST_SESSION
        or sys.__dict__.get(_HOST_SLOT) is not session
        or session.get("pid") != os.getpid()
        or session.get("parent_pid") != os.getppid()
        or type(module) is not ModuleType
        or not _recorder_surface_unchanged(session)
    ):
        session["phase"] = "failed"
        session["owner_capture_state"] = "failed"
        session["owner_endpoint_checked"] = True
        session["last_owner_diagnostic"] = {
            "status": "not_established",
            "protected_loaded_execution_status": "not_established",
            "owner_observation_state": "failed",
            "held_binding_endpoint_currentness": "failed",
            "held_binding_endpoint_role": endpoint_role,
            "failure": "owner_or_recorder_binding_unavailable_at_endpoint",
            "protected_through_use": "not_established",
        }
        return
    try:
        capture_api = cast("Any", capture)
        execution = capture_api.completed(module.__name__)
        callback = _completed_owner_callback(
            capture,
            module,
            execution,
            "_check_loaded_execution_observation_currentness",
        )
        report = callback(capture)
        if (
            type(report) is not dict
            or report.get("status") != "not_established"
            or report.get("protected_loaded_execution_status") != "not_established"
            or report.get("owner_observation_state") not in ("retained", "failed")
        ):
            raise RuntimeError("owner_endpoint_result_invalid")
        report["held_binding_endpoint_role"] = endpoint_role
        report["currentness_status"] = "not_established"
        report["protected_through_use"] = "not_established"
        last_report = session.get("last_owner_diagnostic")
        if type(last_report) is not dict:
            raise RuntimeError("owner_snapshot_report_unavailable")
        last_report.update(report)
        session["owner_capture_state"] = report["owner_observation_state"]
        session["owner_endpoint_checked"] = True
        if report["owner_observation_state"] == "failed":
            session["phase"] = "failed"
    except Exception as exc:
        session["phase"] = "failed"
        session["owner_capture_state"] = "failed"
        session["owner_endpoint_checked"] = True
        session["last_owner_diagnostic"] = {
            "status": "not_established",
            "protected_loaded_execution_status": "not_established",
            "owner_observation_state": "failed",
            "held_binding_endpoint_currentness": "failed",
            "held_binding_endpoint_role": endpoint_role,
            "failure": type(exc).__name__,
            "protected_through_use": "not_established",
        }


def tools_main(argv: Sequence[str] | None = None) -> int:
    """Launch the existing unified tools entry in a fresh recorder process."""
    return _launch("tools", sys.argv[1:] if argv is None else argv)


def runtime_main(argv: Sequence[str] | None = None) -> int:
    """Launch the existing runtime CLI in a fresh recorder process."""
    return _launch("runtime", sys.argv[1:] if argv is None else argv)


def foundry_main(argv: Sequence[str] | None = None) -> int:
    """Launch the existing Foundry entry in a fresh recorder process."""
    return _launch("foundry", sys.argv[1:] if argv is None else argv)


def polisy_main(argv: Sequence[str] | None = None) -> int:
    """Launch the existing policy plugin CLI in a fresh recorder process."""
    return _launch("polisy", sys.argv[1:] if argv is None else argv)


def causal_capabilities_main(argv: Sequence[str] | None = None) -> int:
    """Launch the existing causal-capabilities CLI in a fresh recorder process."""
    return _launch("causal-capabilities", sys.argv[1:] if argv is None else argv)


def ukraine_data_main(argv: Sequence[str] | None = None) -> int:
    """Launch the existing Ukraine-data CLI in a fresh recorder process."""
    return _launch("ukraine-data", sys.argv[1:] if argv is None else argv)


def main(argv: Sequence[str] | None = None) -> int:
    """Select an existing CLI, HTTP server, or serial pytest entry."""
    args = list(sys.argv[1:] if argv is None else argv)
    wheel_directory = None
    native_profile = "selected_modules"
    seen = set()
    local_read_mib = None
    while args and args[0] in {"--wheel-dir", "--native-profile", "--local-wheel-read-mib"}:
        option = args[0]
        if len(args) < 3 or not args[1] or option in seen:
            raise SystemExit("authority_host_option_invalid")
        seen.add(option)
        if option == "--wheel-dir":
            try:
                wheel_directory = Path(args[1]).resolve(strict=True)
                if not wheel_directory.is_dir():
                    raise ValueError("provider_wheel_directory_unavailable")
            except (OSError, RuntimeError, ValueError) as exc:
                raise SystemExit("provider_wheel_directory_unavailable") from exc
        elif option == "--local-wheel-read-mib":
            if not re.fullmatch(r"[1-9][0-9]{0,2}", args[1]):
                raise SystemExit("local_wheel_read_limit_invalid")
            local_read_mib = int(args[1])
        elif args[1] in {"selected-modules", "locked-wheel-providers"}:
            native_profile = args[1].replace("-", "_")
        else:
            raise SystemExit("native_capture_profile_invalid")
        args = args[2:]
    if not args or args[0] not in {*_ENTRY_TARGETS, "test", "diagnose"}:
        raise SystemExit(
            "usage: authority_bootstrap.py [--wheel-dir DIRECTORY [--local-wheel-read-mib N]] "
            "[--native-profile selected-modules|locked-wheel-providers] "
            "{tools|confidence-ledger|promotion-contract-replay|protected-promotion|"
            "runtime|foundry|server|polisy|causal-capabilities|"
            "ukraine-data|test|diagnose} [arguments...]"
        )
    if args[0] == "confidence-ledger" and (
        wheel_directory is None or native_profile != "locked_wheel_providers"
    ):
        raise SystemExit("confidence_ledger_requires_locked_wheel_profile")
    if local_read_mib is not None:
        try:
            _provider_read_limit(local=wheel_directory is not None, local_read_mib=local_read_mib)
        except ValueError as exc:
            raise SystemExit(str(exc)) from exc
        return _launch(
            args[0],
            args[1:],
            wheel_directory=wheel_directory,
            native_profile=native_profile,
            local_read_mib=local_read_mib,
        )
    return _launch(
        args[0], args[1:], wheel_directory=wheel_directory, native_profile=native_profile
    )


if __name__ == "__main__":
    raise SystemExit(main())
