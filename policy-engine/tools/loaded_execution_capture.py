"""Collect source execution evidence for an already appointed Python process.

This module is an evidence producer, not an authority issuer. Its input mapping
must be independently derived from the selected source snapshot by the host and
reconciled by the confidence-ledger owner. Constructing a recorder, providing a
mapping, or serializing its output cannot appoint a runtime profile or establish
policy authority. It deliberately does not claim material-state completeness or
protection through a later decision.
"""

from __future__ import annotations

import _imp
import ast
import builtins
import gc
import hashlib
import importlib
import importlib.abc
import importlib.machinery
import importlib.util
import json
import os
import sys
from contextlib import suppress
from dataclasses import dataclass
from inspect import CO_OPTIMIZED
from pathlib import Path
from types import (
    CellType,
    CodeType,
    FrameType,
    FunctionType,
    GetSetDescriptorType,
    MappingProxyType,
    MemberDescriptorType,
    ModuleType,
)
from typing import TYPE_CHECKING, Any, Literal, cast

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping, Sequence

_COMPILE = compile
_EXEC = exec
_PATH_FINDER = importlib.machinery.PathFinder
_PATH_FINDER_DESCRIPTOR = type.__getattribute__(_PATH_FINDER, "__dict__")["find_spec"]
_FIND_SPEC = _PATH_FINDER.find_spec
_SOURCE_LOADER = importlib.machinery.SourceFileLoader
_EXTENSION_LOADER = importlib.machinery.ExtensionFileLoader
_EXTENSION_CREATE = _EXTENSION_LOADER.create_module
_EXTENSION_EXEC = _EXTENSION_LOADER.exec_module
_EXTENSION_CREATE_CODE = _EXTENSION_CREATE.__code__
_EXTENSION_EXEC_CODE = _EXTENSION_EXEC.__code__
_GETPID = os.getpid
_PROCESS_CAPTURE: SourceExecutionCapture | None = None
_PROCESS_OWNER_SLOT = "_polisyos_loaded_execution_owner_v1"
_MISSING = object()


def _native_file_sha256(path: Path) -> str:
    """Hash a bounded selected extension without reading an unbounded file."""
    digest = hashlib.sha256()
    remaining = 16 * 1024 * 1024
    with path.open("rb") as stream:
        while block := stream.read(min(65536, remaining + 1)):
            remaining -= len(block)
            if remaining < 0:
                raise ValueError("native_selected_file_too_large")
            digest.update(block)
    return digest.hexdigest()


def _passive_lookup(mapping: object, key: str) -> tuple[bool, object]:
    """Find an exact string key without invoking candidate hash/equality hooks."""

    if type(mapping) not in (dict, MappingProxyType) or type(key) is not str:
        return False, None
    try:
        for candidate, value in mapping.items():
            if type(candidate) is str and candidate == key:
                return True, value
    except RuntimeError:
        # A concurrent mutation cannot establish a passive read.
        return False, None
    return False, None


def _passive_binding_matches(mapping: object, key: str, expected: object) -> bool:
    """Require the exact binding to be present, including a held None value."""

    found, actual = _passive_lookup(mapping, key)
    return found and actual is expected


def _is_module_object(value: object) -> bool:
    """Recognize a real module by its static type hierarchy."""

    value_type = type(value)
    if value_type is ModuleType:
        return True
    if type(value_type) is not type:
        return False
    mro = type.__getattribute__(value_type, "__mro__")
    return type(mro) is tuple and any(cls is ModuleType for cls in mro)


def _raw_module_namespace(module: object) -> dict[str, object] | None:
    """Read a module dictionary without dispatching a subclass's getters."""

    module_type = type(module)
    if module_type is not ModuleType:
        if type(module_type) is not type:
            return None
        mro = type.__getattribute__(module_type, "__mro__")
        if type(mro) is not tuple:
            return None
        for cls in mro:
            if cls is ModuleType:
                break
            if (
                type(cls) is not type
                or _passive_lookup(type.__getattribute__(cls, "__dict__"), "__dict__")[0]
            ):
                return None
        else:
            return None
    try:
        namespace = ModuleType.__getattribute__(module, "__dict__")
    except (AttributeError, TypeError):
        return None
    return namespace if type(namespace) is dict else None


def _module_class_plain_value(value: object) -> bool:
    """Limit non-callable facade class fields to simple immutable values."""

    primitive = (type(None), bool, int, float, complex, str, bytes)
    if type(value) in primitive:
        return True
    if type(value) is tuple:
        return all(type(item) in primitive for item in cast("tuple[object, ...]", value))
    if type(value) is frozenset:
        return all(type(item) in primitive for item in cast("frozenset[object]", value))
    return False


def _module_callable_state_supported(function: FunctionType, cls: type[object]) -> bool:
    """Refuse opaque mutable defaults and closure cells on facade methods."""

    defaults = function.__defaults__
    if defaults is not None and (
        type(defaults) is not tuple or any(not _module_class_plain_value(item) for item in defaults)
    ):
        return False
    kwdefaults = function.__kwdefaults__
    if kwdefaults is not None and (
        type(kwdefaults) is not dict
        or any(
            type(key) is not str or not _module_class_plain_value(value)
            for key, value in kwdefaults.items()
        )
    ):
        return False
    for cell in function.__closure__ or ():
        try:
            value = cell.cell_contents
        except ValueError:
            return False
        if value is not cls and not _module_class_plain_value(value):
            return False
    return True


def _finder_descriptor_functions(value: object) -> tuple[FunctionType, ...] | None:
    """Read supported descriptor representations without invoking them."""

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
    return None


def _finder_callable_hold(function: FunctionType) -> tuple[object, ...] | None:
    """Retain callable bindings without invoking descriptors or callbacks."""

    kwdefaults = function.__kwdefaults__
    if kwdefaults is not None and (
        type(kwdefaults) is not dict or any(type(key) is not str for key in kwdefaults)
    ):
        return None
    closure = function.__closure__
    cells: list[tuple[object, bool, object]] = []
    for cell in closure or ():
        try:
            cells.append((cell, True, cell.cell_contents))
        except ValueError:
            cells.append((cell, False, None))
    return (
        function,
        function.__code__,
        function.__defaults__,
        kwdefaults,
        () if kwdefaults is None else tuple(kwdefaults.items()),
        closure,
        tuple(cells),
    )


def _finder_callable_unchanged(held: tuple[object, ...]) -> bool:
    if len(held) != 7:
        return False
    function = held[0]
    if type(function) is not FunctionType:
        return False
    _, code, defaults, kwdefaults, kwitems, closure, cells = held
    if (
        function.__code__ is not code
        or function.__defaults__ is not defaults
        or function.__kwdefaults__ is not kwdefaults
        or function.__closure__ is not closure
        or type(kwitems) is not tuple
        or type(cells) is not tuple
    ):
        return False
    if kwdefaults is None:
        if kwitems:
            return False
    elif (
        type(kwdefaults) is not dict
        or len(kwdefaults) != len(kwitems)
        or any(type(key) is not str for key in kwdefaults)
        or any(
            type(item) is not tuple
            or len(item) != 2
            or type(item[0]) is not str
            or not _passive_binding_matches(kwdefaults, item[0], item[1])
            for item in kwitems
        )
    ):
        return False
    if closure is None:
        return not cells
    if type(closure) is not tuple or len(closure) != len(cells):
        return False
    for cell, prior in zip(closure, cells, strict=True):
        if (
            type(cell) is not CellType
            or type(prior) is not tuple
            or len(prior) != 3
            or prior[0] is not cell
            or type(prior[1]) is not bool
        ):
            return False
        try:
            value = cell.cell_contents
        except ValueError:
            if prior[1]:
                return False
        else:
            if not prior[1] or value is not prior[2]:
                return False
    return True


def _is_class_object(value: object) -> bool:
    """Recognize class objects through the metaclass MRO without dispatch."""

    metaclass = type(value)
    if metaclass is type:
        return True
    if type(metaclass) is not type:
        return False
    try:
        mro = type.__getattribute__(metaclass, "__mro__")
    except (AttributeError, TypeError):
        return False
    return type(mro) is tuple and any(item is type for item in mro)


def _class_module_name(cls: type[object]) -> str | None:
    """Read a class's declared module from its passive namespace."""

    try:
        namespace = type.__getattribute__(cls, "__dict__")
    except (AttributeError, TypeError):
        return None
    if type(namespace) is not MappingProxyType:
        return None
    found, module_name = _passive_lookup(namespace, "__module__")
    return module_name if found and type(module_name) is str else None


def _pydantic_model_instance(value: object) -> bool:
    """Identify Pydantic model storage from class dictionaries only."""

    value_type = type(value)
    if not _is_class_object(value_type):
        return False
    try:
        mro = type.__getattribute__(value_type, "__mro__")
    except (AttributeError, TypeError):
        return False
    if type(mro) is not tuple:
        return False
    for base in mro:
        try:
            namespace = type.__getattribute__(base, "__dict__")
        except (AttributeError, TypeError):
            return False
        if type(namespace) is not MappingProxyType:
            return False
        found, fields = _passive_lookup(namespace, "__pydantic_fields__")
        if found and type(fields) in (dict, MappingProxyType):
            return True
    return False


def _safe_instance_namespace(value: object) -> dict[str, object] | None:
    """Read an instance dictionary through its exact builtin descriptor."""

    value_type = type(value)
    if not _is_class_object(value_type):
        return None
    try:
        mro = type.__getattribute__(value_type, "__mro__")
    except (AttributeError, TypeError):
        return None
    if type(mro) is not tuple:
        return None
    for base in mro:
        try:
            class_namespace = type.__getattribute__(base, "__dict__")
        except (AttributeError, TypeError):
            return None
        if type(class_namespace) is not MappingProxyType:
            return None
        found, descriptor = _passive_lookup(class_namespace, "__dict__")
        if not found:
            continue
        if type(descriptor) is not GetSetDescriptorType:
            return None
        try:
            namespace = GetSetDescriptorType.__get__(descriptor, value, value_type)
        except (AttributeError, TypeError):
            return None
        return namespace if type(namespace) is dict else None
    return None


def _scalar_state(value: object) -> tuple[object, ...] | None:
    """Return a passive, equality-safe representation for exact scalar types."""

    value_type = type(value)
    if (
        value_type is type(None)
        or value_type is bool
        or value_type is int
        or value_type is str
        or value_type is bytes
    ):
        return ("scalar", value_type, value)
    if value_type is float:
        return ("scalar", float, float.hex(value))
    if value_type is complex:
        return ("scalar", complex, (float.hex(value.real), float.hex(value.imag)))
    return None


def _snapshot_value(
    value: object,
    *,
    source_class_ids: frozenset[int],
    visiting: set[int],
    budget: list[int],
    depth: int = 0,
) -> tuple[object, ...]:
    """Capture finite builtin and model storage without calling application code.

    Exact containers are copied structurally. Opaque objects are retained by
    identity only. Pydantic models and instances of classes in the selected
    source module also retain their native instance dictionary and Pydantic
    slots. A cycle or repeated mutable reference is an identity observation,
    since recursively interpreting it would create a graph-closure claim.
    """

    budget[0] -= 1
    if budget[0] < 0 or depth > 64:
        raise CaptureError("completed_state_too_complex")
    value_type = type(value)
    scalar = _scalar_state(value)
    if scalar is not None:
        return scalar
    if value_type is bytearray:
        return ("bytearray", value, bytes(value))
    if (
        value_type is tuple
        or value_type is list
        or value_type is dict
        or value_type is set
        or value_type is frozenset
    ):
        key = id(value)
        if key in visiting:
            return ("identity", value_type, value)
        visiting.add(key)
        try:
            if value_type is tuple or value_type is list:
                items = tuple(
                    _snapshot_value(
                        item,
                        source_class_ids=source_class_ids,
                        visiting=visiting,
                        budget=budget,
                        depth=depth + 1,
                    )
                    for item in value
                )
                return ("sequence", value_type, value, items)
            if value_type is dict:
                rows = tuple(
                    (
                        _snapshot_value(
                            item_key,
                            source_class_ids=source_class_ids,
                            visiting=visiting,
                            budget=budget,
                            depth=depth + 1,
                        ),
                        _snapshot_value(
                            item_value,
                            source_class_ids=source_class_ids,
                            visiting=visiting,
                            budget=budget,
                            depth=depth + 1,
                        ),
                    )
                    for item_key, item_value in value.items()
                )
                return ("mapping", value, rows)
            items = tuple(
                _snapshot_value(
                    item,
                    source_class_ids=source_class_ids,
                    visiting=visiting,
                    budget=budget,
                    depth=depth + 1,
                )
                for item in value
            )
            return ("set", value_type, value, items)
        except RuntimeError as exc:
            raise CaptureError("completed_state_changed_during_observation") from exc
        finally:
            visiting.remove(key)
    source_owned_instance = id(value_type) in source_class_ids
    pydantic_instance = _pydantic_model_instance(value)
    if source_owned_instance or pydantic_instance:
        key = id(value)
        if key in visiting:
            return ("identity", value_type, value)
        visiting.add(key)
        try:
            state: list[tuple[str, tuple[object, ...]]] = []
            namespace = _safe_instance_namespace(value)
            if namespace is None:
                return ("identity", value_type, value)
            state.append(
                (
                    "__dict__",
                    _snapshot_value(
                        namespace,
                        source_class_ids=source_class_ids,
                        visiting=visiting,
                        budget=budget,
                        depth=depth + 1,
                    ),
                )
            )
            if pydantic_instance:
                seen_slots: set[str] = set()
                try:
                    mro = type.__getattribute__(value_type, "__mro__")
                except (AttributeError, TypeError) as exc:
                    raise CaptureError("completed_state_not_established") from exc
                for base in mro:
                    try:
                        class_namespace = type.__getattribute__(base, "__dict__")
                    except (AttributeError, TypeError) as exc:
                        raise CaptureError("completed_state_not_established") from exc
                    if type(class_namespace) is not MappingProxyType:
                        raise CaptureError("completed_state_not_established")
                    for slot_name, descriptor in class_namespace.items():
                        if (
                            type(slot_name) is not str
                            or not slot_name.startswith("__pydantic_")
                            or slot_name in seen_slots
                            or (
                                type(descriptor) is not GetSetDescriptorType
                                and type(descriptor) is not MemberDescriptorType
                            )
                        ):
                            continue
                        seen_slots.add(slot_name)
                        try:
                            if type(descriptor) is GetSetDescriptorType:
                                slot_value = GetSetDescriptorType.__get__(
                                    descriptor, value, value_type
                                )
                            else:
                                slot_value = MemberDescriptorType.__get__(
                                    descriptor, value, value_type
                                )
                        except AttributeError:
                            state.append((slot_name, ("uninitialized_slot",)))
                        except TypeError as exc:
                            raise CaptureError("completed_state_not_established") from exc
                        else:
                            state.append(
                                (
                                    slot_name,
                                    _snapshot_value(
                                        slot_value,
                                        source_class_ids=source_class_ids,
                                        visiting=visiting,
                                        budget=budget,
                                        depth=depth + 1,
                                    ),
                                )
                            )
            return ("object", value_type, value, tuple(state))
        finally:
            visiting.remove(key)
    return ("identity", value_type, value)


def _snapshot_matches(value: object, snapshot: tuple[object, ...]) -> bool:
    """Compare a passive snapshot without candidate equality or lookup hooks."""

    if type(snapshot) is not tuple or not snapshot or type(snapshot[0]) is not str:
        return False
    kind = snapshot[0]
    if kind == "scalar":
        # Float and complex captures store hexadecimal components. Reapply
        # exactly the same passive encoding, including the sign of zero.
        observed = _scalar_state(value)
        return (
            observed is not None
            and len(snapshot) == 3
            and type(value) is snapshot[1]
            and observed[2] == snapshot[2]
        )
    if kind == "bytearray":
        return (
            len(snapshot) == 3
            and type(value) is bytearray
            and value is snapshot[1]
            and bytes(value) == snapshot[2]
        )
    if kind == "sequence":
        if len(snapshot) != 4 or type(value) is not snapshot[1] or value is not snapshot[2]:
            return False
        items = snapshot[3]
        return (
            type(items) is tuple
            and len(value) == len(items)
            and all(_snapshot_matches(item, held) for item, held in zip(value, items, strict=True))
        )
    if kind == "mapping":
        if len(snapshot) != 3 or type(value) is not dict or value is not snapshot[1]:
            return False
        rows = snapshot[2]
        if type(rows) is not tuple or len(value) != len(rows):
            return False
        try:
            iterator = iter(value.items())
            for key_state, value_state in rows:
                actual_key, actual_value = next(iterator)
                if not _snapshot_matches(actual_key, key_state):
                    return False
                if not _snapshot_matches(actual_value, value_state):
                    return False
        except (RuntimeError, StopIteration):
            return False
        try:
            next(iterator)
        except StopIteration:
            return True
        except RuntimeError:
            return False
        return False
    if kind == "set":
        if len(snapshot) != 4 or type(value) is not snapshot[1] or value is not snapshot[2]:
            return False
        items = snapshot[3]
        if type(items) is not tuple or len(value) != len(items):
            return False
        for held in items:
            try:
                found = any(_snapshot_matches(item, held) for item in value)
            except RuntimeError:
                return False
            if not found:
                return False
        return True
    if kind == "object":
        if len(snapshot) != 4 or type(value) is not snapshot[1] or value is not snapshot[2]:
            return False
        fields = snapshot[3]
        if type(fields) is not tuple:
            return False
        namespace = _safe_instance_namespace(value)
        if namespace is None:
            return False
        for name, state in fields:
            if name == "__dict__":
                if not _snapshot_matches(namespace, state):
                    return False
                continue
            if type(name) is not str:
                return False
            found, current = _native_pydantic_slot(value, type(value), name)
            if len(state) == 1 and type(state[0]) is str and state[0] == "uninitialized_slot":
                if found:
                    return False
                continue
            if not found or not _snapshot_matches(current, state):
                return False
        return True
    if kind == "identity":
        return len(snapshot) == 3 and type(value) is snapshot[1] and value is snapshot[2]
    return False


def _native_pydantic_slot(value: object, owner: type[object], name: str) -> tuple[bool, object]:
    """Read one recorded Pydantic slot through its native descriptor only."""

    try:
        mro = type.__getattribute__(owner, "__mro__")
    except (AttributeError, TypeError):
        return False, None
    if type(mro) is not tuple:
        return False, None
    for base in mro:
        try:
            namespace = type.__getattribute__(base, "__dict__")
        except (AttributeError, TypeError):
            return False, None
        if type(namespace) is not MappingProxyType:
            return False, None
        found, descriptor = _passive_lookup(namespace, name)
        if not found:
            continue
        if type(descriptor) is GetSetDescriptorType:
            try:
                return True, GetSetDescriptorType.__get__(descriptor, value, owner)
            except AttributeError:
                return False, None
        if type(descriptor) is MemberDescriptorType:
            try:
                return True, MemberDescriptorType.__get__(descriptor, value, owner)
            except AttributeError:
                return False, None
        return False, None
    return False, None


def _completed_callable_state(
    function: FunctionType,
    *,
    source_class_ids: frozenset[int],
    budget: list[int],
) -> _CompletedCallableState:
    """Retain native function slots and finite mutable captured state."""

    if type(function) is not FunctionType or type(function.__globals__) is not dict:
        raise CaptureError("completed_state_not_established")
    visiting: set[int] = set()
    defaults = function.__defaults__
    keyword_defaults = function.__kwdefaults__
    annotation_thunk = function.__annotate__
    attributes = function.__dict__
    closure = function.__closure__
    cells: list[tuple[CellType, bool, object, tuple[object, ...] | None]] = []
    if closure is not None and (
        type(closure) is not tuple or any(type(cell) is not CellType for cell in closure)
    ):
        raise CaptureError("completed_state_not_established")
    for cell in closure or ():
        try:
            content = cell.cell_contents
        except ValueError:
            cells.append((cell, False, None, None))
        else:
            cells.append(
                (
                    cell,
                    True,
                    content,
                    _snapshot_value(
                        content,
                        source_class_ids=source_class_ids,
                        visiting=visiting,
                        budget=budget,
                    ),
                )
            )
    metadata = (function.__module__, function.__name__, function.__qualname__, function.__doc__)
    if any(value is not None and type(value) is not str for value in metadata):
        raise CaptureError("completed_state_not_established")
    if annotation_thunk is None:
        annotation_thunk_state = None
        annotation_thunk_globals = None
    elif type(annotation_thunk) is FunctionType:
        annotation_thunk_state = _finder_callable_hold(annotation_thunk)
        annotation_thunk_globals = annotation_thunk.__globals__
        if annotation_thunk_state is None or type(annotation_thunk_globals) is not dict:
            raise CaptureError("completed_state_not_established")
    else:
        raise CaptureError("completed_state_not_established")
    return _CompletedCallableState(
        function=function,
        code=function.__code__,
        globals_namespace=function.__globals__,
        defaults=defaults,
        defaults_state=_snapshot_value(
            defaults,
            source_class_ids=source_class_ids,
            visiting=visiting,
            budget=budget,
        ),
        keyword_defaults=keyword_defaults,
        keyword_defaults_state=_snapshot_value(
            keyword_defaults,
            source_class_ids=source_class_ids,
            visiting=visiting,
            budget=budget,
        ),
        closure=closure,
        closure_cells=tuple(cells),
        annotation_thunk=annotation_thunk,
        annotation_thunk_state=annotation_thunk_state,
        annotation_thunk_globals=annotation_thunk_globals,
        attributes=attributes,
        attributes_state=_snapshot_value(
            attributes,
            source_class_ids=source_class_ids,
            visiting=visiting,
            budget=budget,
        ),
        metadata=metadata,
    )


def _completed_callable_matches(held: _CompletedCallableState) -> bool:
    """Recheck a retained function without calling it or its metadata hooks."""

    function = held.function
    if type(function) is not FunctionType:
        return False
    metadata = (function.__module__, function.__name__, function.__qualname__, function.__doc__)
    if (
        function.__code__ is not held.code
        or function.__globals__ is not held.globals_namespace
        or function.__defaults__ is not held.defaults
        or function.__kwdefaults__ is not held.keyword_defaults
        or function.__closure__ is not held.closure
        or function.__dict__ is not held.attributes
        or function.__annotate__ is not held.annotation_thunk
    ):
        return False
    if any(
        (actual is None) != (expected is None)
        or (
            actual is not None
            and (type(actual) is not str or type(expected) is not str or actual != expected)
        )
        for actual, expected in zip(metadata, held.metadata, strict=True)
    ):
        return False
    if not _snapshot_matches(function.__defaults__, held.defaults_state):
        return False
    if not _snapshot_matches(function.__kwdefaults__, held.keyword_defaults_state):
        return False
    if held.annotation_thunk is None:
        if held.annotation_thunk_state is not None or held.annotation_thunk_globals is not None:
            return False
    elif (
        type(held.annotation_thunk) is not FunctionType
        or held.annotation_thunk_state is None
        or held.annotation_thunk_globals is not held.annotation_thunk.__globals__
        or not _finder_callable_unchanged(held.annotation_thunk_state)
    ):
        return False
    if not _snapshot_matches(function.__dict__, held.attributes_state):
        return False
    cells = function.__closure__ or ()
    if len(cells) != len(held.closure_cells):
        return False
    for cell, (expected_cell, initialized, expected_value, expected_state) in zip(
        cells, held.closure_cells, strict=True
    ):
        if cell is not expected_cell:
            return False
        try:
            value = cell.cell_contents
        except ValueError:
            if initialized:
                return False
            continue
        if not initialized or value is not expected_value or expected_state is None:
            return False
        if not _snapshot_matches(value, expected_state):
            return False
    return True


def _route_table(value: object) -> dict[str, object] | None:
    """Unwrap a read-only dictionary without running a wrapped mapping."""

    if type(value) is MappingProxyType:
        refs = gc.get_referents(value)
        if len(refs) != 1:
            return None
        value = refs[0]
    return value if type(value) is dict else None


def _retained_lazy_slot_matches(
    held: _CompletedModuleState,
    name: str,
    value: object,
    capture: SourceExecutionCapture,
    dependencies: set[str],
) -> bool:
    """Walk observed re-exports to one original slot without invoking a getter."""

    seen: set[tuple[int, str]] = set()
    while True:
        key = (id(held.module), name)
        if key in seen or name in held.initialized_names:
            return False
        seen.add(key)
        observed = capture._getter_imports.get(key)
        getter = _passive_lookup(held.namespace, "__getattr__")[1]
        if (
            observed is None
            or type(getter) is not FunctionType
            or not any(k == "__getattr__" and fn is getter for k, fn in held.callable_slots)
        ):
            return False
        event, code = observed
        capture._check_import_event_anchor(event)
        if code is not getter.__code__:
            return False
        if held.literal_forward is not None:
            guard_name, public, provider = held.literal_forward
            if (
                event.importer is not held.module
                or name not in public
                or not _passive_binding_matches(held.namespace, guard_name, public)
            ):
                return False
            symbol = name
        else:
            routes = [route for route in held.lazy_routes if route[1] == name]
            if len(routes) != 1:
                return False
            slot, _, provider, symbol, same_name = routes[0]
            mapping = _route_table(_passive_lookup(held.namespace, slot)[1])
            if mapping is None:
                return False
            pair = _passive_lookup(mapping, name)[1]
            if same_name:
                if type(pair) is not str or pair != provider or symbol != name:
                    return False
            elif (
                type(pair) is not tuple
                or len(pair) != 2
                or not all(type(x) is str for x in pair)
                or pair != (provider, symbol)
            ):
                return False
        source = capture._completed_state_anchors.get(provider)
        if (
            source is None
            or source.module is held.module
            or event.provider is not source.module
            or not _passive_binding_matches(source.namespace, symbol, value)
        ):
            return False
        dependencies.update((provider, event.importer_name))
        capture.assert_retained(frozenset({provider, event.importer_name}))
        if event.importer is held.module:
            if event.caller_code is not code:
                return False
        elif not _retained_getter_helper_matches(held, capture, event, code):
            return False
        if any(k == symbol and obj is value for k, obj in source.callable_slots):
            return True
        held, name = source, symbol


def _retained_getter_helper_matches(
    held: _CompletedModuleState,
    capture: SourceExecutionCapture,
    event: ImportEvidence,
    code: CodeType,
) -> bool:
    # A one-hop helper must itself be a retained callable of both the
    # getter and its defining source. The live caller was recorded at import.
    helper = capture._completed_state_anchors.get(event.importer_name)
    return helper is not None and any(
        key in code.co_names
        and type(fn) is FunctionType
        and fn.__code__ is event.caller_code
        and fn.__globals__ is helper.namespace
        and any(original is fn for _, original in helper.callable_slots)
        for key, fn in held.callable_slots
    )


def _completed_module_state_matches(
    held: _CompletedModuleState,
    *,
    capture: SourceExecutionCapture,
    dependencies: set[str],
) -> bool:
    """Recheck retained slots and collect selected lazy providers and helpers."""

    if type(held) is not _CompletedModuleState:
        return False
    module_name = _passive_lookup(held.namespace, "__name__")[1]
    if (
        type(module_name) is not str
        or _raw_module_namespace(held.module) is not held.namespace
        or _passive_lookup(sys.modules, module_name)[1] is not held.module
    ):
        return False
    for name, expected in held.callable_slots:
        if not _passive_binding_matches(held.namespace, name, expected):
            return False
    selected_count = 0
    initial_names = frozenset(name for name, _value in held.callable_slots)
    try:
        entries = held.namespace.items()
        for name, value in entries:
            if type(name) is not str:
                continue
            if type(value) is FunctionType:
                selected = value.__globals__ is held.namespace or (
                    type(value.__module__) is str
                    and value.__module__ in capture._initial_source_names
                )
            elif _is_class_object(value):
                selected = _class_module_name(cast("type[object]", value)) in (
                    capture._initial_source_names
                )
            else:
                selected = False
            if not selected:
                continue
            if name in initial_names:
                selected_count += 1
            elif not _retained_lazy_slot_matches(held, name, value, capture, dependencies):
                return False
    except RuntimeError:
        return False
    if selected_count != len(held.callable_slots):
        return False
    if not all(_completed_callable_matches(item) for item in held.callable_states):
        return False
    if not all(_completed_class_matches(item) for item in held.class_states):
        return False
    for name, expected_value, state in held.structural_slots:
        found, actual = _passive_lookup(held.namespace, name)
        if not found or actual is not expected_value or not _snapshot_matches(actual, state):
            return False
    return True


def _completed_class_state(
    cls: type[object],
    module_name: str,
    *,
    owner_namespace: dict[str, object],
    source_code: CodeType,
    capture: SourceExecutionCapture,
    source_class_ids: frozenset[int],
    seen: set[int],
    budget: list[int],
) -> _CompletedClassState:
    """Retain one source-owned class's data and callable slots passively."""

    identity = id(cls)
    if identity in seen:
        raise CaptureError("completed_state_class_cycle")
    seen.add(identity)
    try:
        namespace = type.__getattribute__(cls, "__dict__")
        bases = type.__getattribute__(cls, "__bases__")
        class_name = type.__getattribute__(cls, "__name__")
        qualified_name = type.__getattribute__(cls, "__qualname__")
        if (
            type(namespace) is not MappingProxyType
            or type(bases) is not tuple
            or type(class_name) is not str
            or type(qualified_name) is not str
            or _class_module_name(cls) != module_name
        ):
            raise CaptureError("completed_state_not_established")
        fields: list[tuple[str, object, tuple[object, ...]]] = []
        callables: list[_CompletedCallableState] = []
        nested_classes: list[_CompletedClassState] = []
        semantic_fields = {
            "__annotations__",
            "__dataclass_fields__",
            "__match_args__",
            "__slots__",
            "model_config",
        }
        for name, value in namespace.items():
            if type(name) is not str:
                raise CaptureError("completed_state_not_established")
            descriptors = _finder_descriptor_functions(value)
            source_functions = tuple(
                function
                for function in descriptors or ()
                if function.__globals__ is owner_namespace
                and capture._code_belongs_to(source_code, function.__code__)
            )
            if source_functions:
                fields.append((name, value, ("identity", type(value), value)))
                callables.extend(
                    _completed_callable_state(
                        function,
                        source_class_ids=source_class_ids,
                        budget=budget,
                    )
                    for function in source_functions
                )
            elif name in semantic_fields:
                fields.append(
                    (
                        name,
                        value,
                        _snapshot_value(
                            value,
                            source_class_ids=source_class_ids,
                            visiting=set(),
                            budget=budget,
                        ),
                    )
                )
            if (
                _is_class_object(value)
                and _class_module_name(cast("type[object]", value)) == module_name
            ):
                nested_classes.append(
                    _completed_class_state(
                        cast("type[object]", value),
                        module_name,
                        owner_namespace=owner_namespace,
                        source_code=source_code,
                        capture=capture,
                        source_class_ids=source_class_ids,
                        seen=seen,
                        budget=budget,
                    )
                )
        return _CompletedClassState(
            cls=cls,
            module_name=module_name,
            class_name=class_name,
            qualified_name=qualified_name,
            bases=bases,
            fields=tuple(fields),
            callables=tuple(callables),
            nested_classes=tuple(nested_classes),
        )
    finally:
        seen.remove(identity)


def _completed_class_matches(
    held: _CompletedClassState,
) -> bool:
    """Recheck one retained class and its direct descriptor slots."""

    cls = held.cls
    try:
        namespace = type.__getattribute__(cls, "__dict__")
        bases = type.__getattribute__(cls, "__bases__")
        class_name = type.__getattribute__(cls, "__name__")
        qualified_name = type.__getattribute__(cls, "__qualname__")
    except (AttributeError, TypeError):
        return False
    if (
        not _is_class_object(cls)
        or type(namespace) is not MappingProxyType
        or type(bases) is not tuple
        or type(class_name) is not str
        or class_name != held.class_name
        or type(qualified_name) is not str
        or qualified_name != held.qualified_name
        or _class_module_name(cls) != held.module_name
        or len(bases) != len(held.bases)
        or any(actual is not expected for actual, expected in zip(bases, held.bases, strict=True))
    ):
        return False
    for name, expected_value, expected_state in held.fields:
        found, actual = _passive_lookup(namespace, name)
        if (
            not found
            or actual is not expected_value
            or not _snapshot_matches(actual, expected_state)
        ):
            return False
    if not all(_completed_callable_matches(item) for item in held.callables):
        return False
    return all(_completed_class_matches(item) for item in held.nested_classes)


class CaptureError(ImportError):
    """Source execution evidence could not be collected or retained."""


@dataclass(frozen=True, slots=True)
class ExpectedSource:
    """One externally selected source path and exact SHA-256 content digest."""

    relative_path: str
    sha256: str


@dataclass(frozen=True, slots=True)
class ModuleExecution:
    """A completed initializer and its retained live execution objects."""

    module_name: str
    relative_path: str
    source_sha256: str
    code: CodeType
    module: ModuleType
    loader: _CapturedSourceLoader
    spec: importlib.machinery.ModuleSpec
    origin: str
    package: str
    search_locations: tuple[str, ...] | None
    package_search_locations: tuple[str, ...] | None
    watched_exports: Mapping[str, object]


@dataclass(frozen=True, slots=True)
class NativeModuleExecution:
    """A selected extension file and module, without a mapped-code assertion."""

    module_name: str
    relative_path: str
    file_sha256: str
    module: ModuleType
    loader: object
    spec: importlib.machinery.ModuleSpec


@dataclass(frozen=True, slots=True)
class NativeExportBinding:
    """A recorded initializer import, exact live export and selected native image.

    This binds the observed objects and files, not native mutable state or the
    machine code mapped by an operating system.
    """

    importer: ModuleExecution
    importer_export: str
    provider: NativeModuleExecution
    provider_export: str


@dataclass(frozen=True, slots=True)
class ImportEvidence:
    """A successful import observed at a selected source-owned call site."""

    importer_name: str
    importer: ModuleType
    caller_code: CodeType
    caller_line: int
    provider_name: str
    provider: ModuleType
    returned: ModuleType
    requested_exports: tuple[str, ...]
    retained_exports: Mapping[str, object]
    unresolved_exports: tuple[str, ...]
    route: Literal["builtin_import", "import_module"]


@dataclass(frozen=True, slots=True)
class FailedImportEvidence:
    """A source-owned attempted import that did not return a provider."""

    importer_name: str
    importer: ModuleType
    caller_code: CodeType
    provider_name: str | None
    route: Literal["builtin_import", "import_module"]


@dataclass(frozen=True, slots=True)
class _SourceBoundClass:
    """A class bound in a selected module, with retained structure and methods."""

    cls: type[object]
    owner: ModuleType
    owner_name: str
    class_name: str
    qualified_name: str
    source_code: CodeType
    bases: tuple[type[object], ...]
    fields: tuple[tuple[str, object], ...]
    functions: tuple[tuple[object, ...], ...]


@dataclass(frozen=True, slots=True)
class _SourceOwnedFinder:
    """A finder and its source-executed method-resolution path."""

    finder: object
    finder_type: type[object]
    resolution_order: tuple[type[object], ...]
    classes: tuple[_SourceBoundClass, ...]
    method: FunctionType
    method_code: CodeType
    instance_namespace: dict[str, object]
    instance_fields: tuple[tuple[str, object], ...]


@dataclass(frozen=True, slots=True)
class _SourceBoundModuleClass:
    """A module-bound subclass with a complete retained MRO."""

    module: ModuleType
    module_type: type[object]
    resolution_order: tuple[type[object], ...]
    classes: tuple[_SourceBoundClass, ...]


@dataclass(frozen=True, slots=True)
class _CompletedCallableState:
    """Retain one live function and its source-independent mutable bindings."""

    function: FunctionType
    code: CodeType
    globals_namespace: dict[str, object]
    defaults: object
    defaults_state: tuple[object, ...]
    keyword_defaults: object
    keyword_defaults_state: tuple[object, ...]
    closure: tuple[CellType, ...] | None
    closure_cells: tuple[tuple[CellType, bool, object, tuple[object, ...] | None], ...]
    annotation_thunk: object
    annotation_thunk_state: tuple[object, ...] | None
    annotation_thunk_globals: dict[str, object] | None
    attributes: object
    attributes_state: tuple[object, ...]
    metadata: tuple[object, ...]


@dataclass(frozen=True, slots=True)
class _CompletedClassState:
    """Retain a source-owned class namespace and every direct method slot."""

    cls: type[object]
    module_name: str
    class_name: str
    qualified_name: str
    bases: tuple[type[object], ...]
    fields: tuple[tuple[str, object, tuple[object, ...]], ...]
    callables: tuple[_CompletedCallableState, ...]
    nested_classes: tuple[_CompletedClassState, ...]


@dataclass(frozen=True, slots=True)
class _CompletedModuleState:
    """Initializer-end references for selected callable, class, and model slots."""

    module: ModuleType
    namespace: dict[str, object]
    initialized_names: frozenset[str]
    callable_slots: tuple[tuple[str, object], ...]
    callable_states: tuple[_CompletedCallableState, ...]
    class_states: tuple[_CompletedClassState, ...]
    structural_slots: tuple[tuple[str, object, tuple[object, ...]], ...]
    lazy_routes: tuple[tuple[str, str, str, str, bool], ...]
    literal_forward: tuple[str, tuple[str, ...] | frozenset[str], str] | None


def _literal_forward_guard(source: bytes, getter: CodeType) -> str | None:
    """Identify the immutable membership guard from the exact initializer bytes.

    Only a leading rejection of out-of-set names qualifies. Incidental string
    collections referenced elsewhere in the getter are not routing evidence.
    """
    tree = _COMPILE(source, getter.co_filename, "exec", flags=ast.PyCF_ONLY_AST, dont_inherit=True)
    for node in tree.body:
        if not (
            isinstance(node, ast.FunctionDef)
            and node.name == "__getattr__"
            and node.lineno == getter.co_firstlineno
            and not node.decorator_list
            and getter.co_argcount == 1
        ):
            continue
        body = node.body[1:] if ast.get_docstring(node, clean=False) is not None else node.body
        if not body or not isinstance(body[0], ast.If):
            return None
        guard = body[0]
        test = guard.test
        if (
            not guard.orelse
            and len(guard.body) == 1
            and isinstance(guard.body[0], ast.Raise)
            and isinstance(test, ast.Compare)
            and isinstance(test.left, ast.Name)
            and test.left.id == getter.co_varnames[0]
            and len(test.ops) == 1
            and isinstance(test.ops[0], ast.NotIn)
            and isinstance(test.comparators[0], ast.Name)
            and test.comparators[0].id in getter.co_names
        ):
            return test.comparators[0].id
    return None


def _completed_module_state(
    record: ModuleExecution,
    capture: SourceExecutionCapture,
    source: bytes,
) -> _CompletedModuleState:
    """Hold source-owned callable slots and small semantic data at init end."""

    module_name = record.module_name
    namespace = _raw_module_namespace(record.module)
    if namespace is None:
        raise CaptureError("completed_state_not_established")
    try:
        entries = tuple(namespace.items())
    except RuntimeError as exc:
        raise CaptureError("completed_state_changed_during_observation") from exc
    source_classes = tuple(
        value
        for name, value in entries
        if type(name) is str
        and _is_class_object(value)
        and _class_module_name(cast("type[object]", value)) in capture._initial_source_names
    )
    source_class_ids = frozenset(id(cls) for cls in source_classes)
    budget = [100_000]
    callable_slots: list[tuple[str, object]] = []
    callable_states: list[_CompletedCallableState] = []
    class_states: list[_CompletedClassState] = []
    structural_slots: list[tuple[str, object, tuple[object, ...]]] = []
    for name, value in entries:
        if type(name) is not str:
            continue
        if type(value) is FunctionType and (
            value.__globals__ is namespace
            or (type(value.__module__) is str and value.__module__ in capture._initial_source_names)
        ):
            callable_slots.append((name, value))
            callable_states.append(
                _completed_callable_state(
                    value,
                    source_class_ids=source_class_ids,
                    budget=budget,
                )
            )
        elif _is_class_object(value) and _class_module_name(cast("type[object]", value)) in (
            capture._initial_source_names
        ):
            callable_slots.append((name, value))
            if _class_module_name(cast("type[object]", value)) == module_name:
                class_states.append(
                    _completed_class_state(
                        cast("type[object]", value),
                        module_name,
                        owner_namespace=namespace,
                        source_code=record.code,
                        capture=capture,
                        source_class_ids=source_class_ids,
                        seen=set(),
                        budget=budget,
                    )
                )
        if id(type(value)) in source_class_ids or _pydantic_model_instance(value):
            structural_slots.append(
                (
                    name,
                    value,
                    _snapshot_value(
                        value,
                        source_class_ids=source_class_ids,
                        visiting=set(),
                        budget=budget,
                    ),
                )
            )
    callable_slots.sort(key=lambda item: item[0])
    # Retain literal route pairs used by a source-owned module getter. A
    # matching name by itself is never enough to accept a later cache fill.
    routes: list[tuple[str, str, str, str, bool]] = []
    getter = _passive_lookup(namespace, "__getattr__")[1]
    if type(getter) is FunctionType and getter.__globals__ is namespace:
        for slot in getter.__code__.co_names:
            mapping = _route_table(_passive_lookup(namespace, slot)[1])
            if mapping is None:
                continue
            for key, pair in mapping.items():
                if (
                    type(key) is str
                    and type(pair) is tuple
                    and len(pair) == 2
                    and type(pair[0]) is str
                    and type(pair[1]) is str
                ):
                    routes.append((slot, key, pair[0], pair[1], False))
                elif (
                    type(key) is str and type(pair) is str and pair in capture._initial_source_names
                ):
                    routes.append((slot, key, pair, key, True))
    literal_forward = None
    if type(getter) is FunctionType and getter.__globals__ is namespace:
        literals = tuple(
            item
            for item in getter.__code__.co_consts
            if type(item) is str and item in capture._initial_source_names
        )
        if (
            len(literals) == 1
            and not routes
            and any(item is getter.__code__ for item in record.code.co_consts)
            and (guard := _literal_forward_guard(source, getter.__code__)) is not None
        ):
            public = _passive_lookup(namespace, guard)[1]
            if (
                (type(public) is tuple or type(public) is frozenset)
                and all(type(key) is str for key in public)
                and len(set(public)) == len(public)
            ):
                literal_forward = guard, public, literals[0]
    return _CompletedModuleState(
        lazy_routes=tuple(routes),
        literal_forward=literal_forward,
        module=record.module,
        namespace=namespace,
        initialized_names=frozenset(key for key in namespace if type(key) is str),
        callable_slots=tuple(callable_slots),
        callable_states=tuple(callable_states),
        class_states=tuple(class_states),
        structural_slots=tuple(structural_slots),
    )


@dataclass(frozen=True, slots=True)
class RelevantGraphDiagnostic:
    """A reachable event graph, without a completeness or authority claim."""

    roots: tuple[str, ...]
    reached_sources: tuple[str, ...]
    external_providers: tuple[str, ...]
    failed_imports: tuple[tuple[str, str | None], ...]
    failed_modules: tuple[tuple[str, str], ...]
    unresolved_importers: tuple[tuple[str, str], ...]
    pending_modules: tuple[str, ...]
    status: Literal["not_established"] = "not_established"


_IMPORT_EVENT_FIELDS = (
    "importer_name",
    "importer",
    "caller_code",
    "caller_line",
    "provider_name",
    "provider",
    "returned",
    "requested_exports",
    "retained_exports",
    "unresolved_exports",
    "route",
)


def _import_observation_key_matches(issued: object, observed: object) -> bool:
    """Compare a retained key against the freshly built primitive key tree."""
    if type(observed) is tuple:
        return (
            type(issued) is tuple
            and len(issued) == len(observed)
            and all(
                _import_observation_key_matches(left, right)
                for left, right in zip(issued, observed, strict=True)
            )
        )
    return type(observed) in (str, int) and type(issued) is type(observed) and issued == observed


_EXECUTION_FIELDS = (
    "module_name",
    "relative_path",
    "source_sha256",
    "code",
    "module",
    "loader",
    "spec",
    "origin",
    "package",
    "search_locations",
    "package_search_locations",
    "watched_exports",
)


@dataclass(frozen=True, slots=True)
class SourceCaptureDiagnostic:
    """Compact evidence-only report; it cannot create a live admission."""

    schema_version: Literal["policyos.runtime.confidence_ledger.source_capture_diagnostic.v1"]
    proof_schema: Literal["policyos.runtime.confidence_ledger.loaded_execution_capture.v1"]
    identity_rule: Literal["canonical-source-execution/1"]
    status: Literal["not_established"]
    phase: Literal["new", "collecting", "failed", "closed"]
    runtime_profile_id: None
    first_unestablished_premise: Literal["appointed_profile"]
    failed_premise: str | None
    failure_code: str | None
    selected_source_count: int
    completed_module_count: int
    captured_source_projection_sha256: str | None
    provider_projection_sha256: None
    capture_time_role: Literal["in_progress_or_unavailable"]
    currentness_time_role: Literal["not_evaluated"]
    unresolved_by_construction: tuple[str, ...]


class _CapturedSourceLoader(_SOURCE_LOADER):
    """Execute exactly the bytes admitted by the producer's source input."""

    def __init__(
        self,
        name: str,
        path: str,
        capture: SourceExecutionCapture,
        expected: ExpectedSource,
    ) -> None:
        super().__init__(name, path)
        self._capture = capture
        self._expected = expected

    def exec_module(self, module: ModuleType) -> None:
        attributes = object.__getattribute__(self, "__dict__")
        _, capture = _passive_lookup(attributes, "_capture")
        _, expected = _passive_lookup(attributes, "_expected")
        _, name = _passive_lookup(attributes, "name")
        _, origin = _passive_lookup(attributes, "path")
        if type(capture) is not SourceExecutionCapture:
            return _SOURCE_LOADER.exec_module(self, module)
        if type(expected) is not ExpectedSource:
            capture._fail("loader_binding_invalid")
            return _SOURCE_LOADER.exec_module(self, module)
        if type(name) is not str or type(origin) is not str:
            capture._fail("module_initialization_invalid")
            return _SOURCE_LOADER.exec_module(self, module)
        try:
            capture._begin(name, module, self)
        except CaptureError:
            capture._module_fail(name, "module_initialization_invalid")
            return _SOURCE_LOADER.exec_module(self, module)
        try:
            source = Path(origin).read_bytes()
        except OSError:
            capture._module_fail(name, "selected_source_unavailable")
            return _SOURCE_LOADER.exec_module(self, module)
        source_sha256 = hashlib.sha256(source).hexdigest()
        if type(expected.sha256) is not str or source_sha256 != expected.sha256:
            capture._module_fail(name, "selected_source_bytes_mismatch")
            return _SOURCE_LOADER.exec_module(self, module)
        try:
            code = _COMPILE(
                source,
                origin,
                "exec",
                dont_inherit=True,
                optimize=sys.flags.optimize,
            )
            capture._bind_initialization_code(name, module, code)
            _EXEC(code, module.__dict__)
        except BaseException:
            capture._module_fail(name, "module_initialization_failed")
            raise
        try:
            capture._complete(name, module, self, source_sha256, code, source)
        except Exception:
            # The initializer already ran normally. Do not run it twice or
            # turn an evidence failure into a candidate-import failure.
            capture._module_fail(name, "module_observation_incomplete")


_CAPTURED_LOADER_TYPE = _CapturedSourceLoader
_CAPTURED_LOADER_INIT = _CapturedSourceLoader.__init__
_CAPTURED_LOADER_EXEC = _CapturedSourceLoader.exec_module


class _CapturedExtensionLoader(_EXTENSION_LOADER):
    """Delegate native loading while observing the selected file and module."""

    def __init__(
        self,
        capture: SourceExecutionCapture,
        loader: importlib.machinery.ExtensionFileLoader,
        expected: ExpectedSource,
    ) -> None:
        super().__init__(loader.name, loader.path)
        self._capture = capture
        self._loader = loader
        self._expected = expected
        self._verified = False

    def create_module(self, spec: importlib.machinery.ModuleSpec) -> ModuleType | None:
        name = spec.name
        try:
            selected = self._capture._selected_path(self._expected)
            loader_name = self._loader.name
            loader_path = self._loader.path
            self._verified = bool(
                _captured_extension_loader_intact()
                and spec.loader is self
                and type(name) is str
                and type(spec.origin) is str
                and Path(spec.origin).resolve(strict=True) == selected
                and type(loader_name) is str
                and loader_name == name
                and type(loader_path) is str
                and Path(loader_path).resolve(strict=True) == selected
                and _native_file_sha256(selected) == self._expected.sha256
            )
        except (OSError, ValueError):
            self._verified = False
        if not self._verified:
            if type(name) is str:
                self._capture._module_fail(name, "native_selected_file_mismatch")
            else:
                self._capture._fail("native_selected_file_mismatch")
        try:
            return _EXTENSION_CREATE(self._loader, spec)
        except BaseException:
            if type(name) is str:
                self._capture._module_fail(name, "native_initialization_failed")
            else:
                self._capture._fail("native_initialization_failed")
            raise

    def exec_module(self, module: ModuleType) -> None:
        try:
            _EXTENSION_EXEC(self._loader, module)
        except BaseException:
            self._capture._module_fail(self._loader.name, "native_initialization_failed")
            raise
        if not self._verified:
            return
        name = self._loader.name
        try:
            selected = self._capture._selected_path(self._expected)
            if _native_file_sha256(selected) != self._expected.sha256:
                raise ValueError("native_selected_file_mismatch")
            spec = module.__spec__
            if type(spec) is not importlib.machinery.ModuleSpec or spec.loader is not self:
                raise ValueError("native_module_metadata_mismatch")
            record = NativeModuleExecution(
                name, self._expected.relative_path, self._expected.sha256, module, self, spec
            )
            self._capture._native_completed[name] = record
            self._capture._native_anchors[name] = (
                record,
                name,
                self._expected.relative_path,
                self._expected.sha256,
                module,
                self,
                spec,
                self._loader,
            )
        except (AttributeError, OSError, ValueError):
            self._capture._module_fail(name, "native_observation_incomplete")


_CAPTURED_EXTENSION_CREATE = _CapturedExtensionLoader.create_module
_CAPTURED_EXTENSION_EXEC = _CapturedExtensionLoader.exec_module
_CAPTURED_EXTENSION_CREATE_CODE = _CAPTURED_EXTENSION_CREATE.__code__
_CAPTURED_EXTENSION_EXEC_CODE = _CAPTURED_EXTENSION_EXEC.__code__


def _captured_extension_loader_intact() -> bool:
    namespace = type.__getattribute__(_CapturedExtensionLoader, "__dict__")
    standard = type.__getattribute__(_EXTENSION_LOADER, "__dict__")
    return (
        _passive_lookup(namespace, "create_module")[1] is _CAPTURED_EXTENSION_CREATE
        and _passive_lookup(namespace, "exec_module")[1] is _CAPTURED_EXTENSION_EXEC
        and _passive_lookup(standard, "create_module")[1] is _EXTENSION_CREATE
        and _passive_lookup(standard, "exec_module")[1] is _EXTENSION_EXEC
        and all(
            type(function) is FunctionType
            and function.__code__ is code
            and function.__defaults__ is None
            and function.__kwdefaults__ is None
            and function.__closure__ is None
            for function, code in (
                (_EXTENSION_CREATE, _EXTENSION_CREATE_CODE),
                (_EXTENSION_EXEC, _EXTENSION_EXEC_CODE),
                (_CAPTURED_EXTENSION_CREATE, _CAPTURED_EXTENSION_CREATE_CODE),
                (_CAPTURED_EXTENSION_EXEC, _CAPTURED_EXTENSION_EXEC_CODE),
            )
        )
    )


def _captured_loader_intact() -> bool:
    """Check the producer's retained loader implementation without invoking it."""

    return bool(
        _CapturedSourceLoader is _CAPTURED_LOADER_TYPE
        and type.__getattribute__(_CAPTURED_LOADER_TYPE, "__dict__").get("__init__")
        is _CAPTURED_LOADER_INIT
        and type.__getattribute__(_CAPTURED_LOADER_TYPE, "__dict__").get("exec_module")
        is _CAPTURED_LOADER_EXEC
    )


class _CaptureFinder(importlib.abc.MetaPathFinder):
    """Select standard source loaders while preserving Python import locking."""

    def __init__(self, capture: SourceExecutionCapture) -> None:
        self._capture = capture

    def find_spec(
        self,
        fullname: str,
        path: Sequence[str] | None = None,
        target: ModuleType | None = None,
    ) -> importlib.machinery.ModuleSpec | None:
        capture = self._capture
        if fullname.partition(".")[0] not in capture._package_roots:
            return None
        if not capture._same_process():
            capture._fail("capture_inherited_across_fork")
            return None
        if capture._phase != "collecting":
            # Candidate imports may continue, but this process can never promote
            # the failed capture into authority.
            return None
        if fullname in capture._module_failures:
            # A later import can still serve candidate work through normal
            # Python loading. Its original failure remains sticky evidence and
            # cannot be promoted by that later unrecorded execution.
            return None
        if not _captured_loader_intact():
            # Preserve the failure for this source even if the class is later
            # restored and Python removes or reimports the candidate module.
            capture._module_fail(fullname, "capture_loader_changed")
            return None
        if target is not None:
            capture._module_fail(fullname, "module_reload_not_admitted")
            return None
        expected = capture._sources.get(fullname)
        if expected is None:
            capture._module_fail(fullname, "module_source_not_selected")
            return None
        spec = _FIND_SPEC(fullname, path, target)
        if type(spec) is not importlib.machinery.ModuleSpec:
            capture._module_fail(fullname, "module_loader_not_admitted")
            return None
        spec_fields = object.__getattribute__(spec, "__dict__")
        _, spec_loader = _passive_lookup(spec_fields, "loader")
        _, spec_origin = _passive_lookup(spec_fields, "origin")
        _, spec_name = _passive_lookup(spec_fields, "name")
        if (
            type(spec_loader) is not _SOURCE_LOADER
            or type(spec_origin) is not str
            or type(spec_name) is not str
            or spec_name != fullname
        ):
            capture._module_fail(fullname, "module_loader_not_admitted")
            return None
        try:
            selected = capture._selected_path(expected)
            actual = Path(spec_origin).resolve(strict=True)
        except (OSError, RuntimeError, ValueError):
            capture._module_fail(fullname, "module_origin_not_admitted")
            return None
        if actual != selected:
            capture._module_fail(fullname, "module_origin_not_admitted")
            return None
        spec.origin = str(selected)
        spec.loader = _CapturedSourceLoader(fullname, str(selected), capture, expected)
        return spec


class _ExternalCaptureFinder(importlib.abc.MetaPathFinder):
    """Capture locked source during PathFinder's ordinary lookup."""

    def __init__(self, capture: SourceExecutionCapture) -> None:
        self._capture = capture

    def find_spec(
        self,
        fullname: str,
        path: Sequence[str] | None = None,
        target: ModuleType | None = None,
    ) -> importlib.machinery.ModuleSpec | None:
        capture = self._capture
        selector = capture._external_source_selector
        if (
            (selector is None and capture._external_native_selector is None)
            or capture._selecting_external
            or capture._phase != "collecting"
            or not capture._same_process()
            or fullname.partition(".")[0] in capture._package_roots
            or fullname in capture._module_failures
        ):
            return _FIND_SPEC(fullname, path, target)
        if target is not None:
            if (
                fullname in capture._sources
                or fullname in capture._external_native_modules
                or fullname in capture._native_completed
            ):
                capture._module_fail(fullname, "module_reload_not_admitted")
            return _FIND_SPEC(fullname, path, target)
        spec = _FIND_SPEC(fullname, path, target)
        if type(spec) is not importlib.machinery.ModuleSpec:
            return spec
        fields = object.__getattribute__(spec, "__dict__")
        loader = _passive_lookup(fields, "loader")[1]
        origin = _passive_lookup(fields, "origin")[1]
        name = _passive_lookup(fields, "name")[1]
        if (
            type(loader) is _EXTENSION_LOADER
            and type(origin) is str
            and name == fullname
            and (
                fullname in capture._external_native_modules
                or (
                    capture._external_native_profile == "locked_wheel_providers"
                    and capture._external_source_root is not None
                    and Path(origin).is_relative_to(capture._external_source_root)
                )
            )
        ):
            native_selector = capture._external_native_selector
            if native_selector is None:
                capture._module_fail(fullname, "native_source_selection_invalid")
                return spec
            capture._selecting_external = True
            try:
                selection = native_selector(fullname, origin)
            except Exception:
                capture._module_fail(fullname, "native_source_selection_failed")
                return spec
            finally:
                capture._selecting_external = False
            if (
                type(selection) is not tuple
                or len(selection) != 2
                or type(selection[0]) is not str
                or type(selection[1]) is not str
                or len(selection[1]) != 64
                or any(char not in "0123456789abcdef" for char in selection[1])
                or not _captured_extension_loader_intact()
            ):
                capture._module_fail(fullname, "native_source_selection_invalid")
                return spec
            expected = ExpectedSource(*selection)
            try:
                if capture._selected_path(expected) != Path(origin).resolve(strict=True):
                    raise ValueError("native_origin_not_admitted")
            except (OSError, RuntimeError, ValueError):
                capture._module_fail(fullname, "native_origin_not_admitted")
                return spec
            spec.loader = _CapturedExtensionLoader(capture, loader, expected)
            return spec
        if (
            selector is None
            or type(loader) is not _SOURCE_LOADER
            or type(origin) is not str
            or type(name) is not str
            or name != fullname
        ):
            return spec
        capture._selecting_external = True
        try:
            selection = selector(fullname, origin)
        except Exception:
            capture._module_fail(fullname, "external_source_selection_failed")
            return spec
        finally:
            capture._selecting_external = False
        if selection is None:
            return spec
        if (
            type(selection) is not tuple
            or len(selection) != 2
            or type(selection[0]) is not str
            or type(selection[1]) is not str
            or len(selection[1]) != 64
            or any(char not in "0123456789abcdef" for char in selection[1])
            or not _captured_loader_intact()
        ):
            capture._module_fail(fullname, "external_source_selection_invalid")
            return spec
        expected = ExpectedSource(*selection)
        try:
            selected = capture._selected_path(expected)
            actual = Path(origin).resolve(strict=True)
        except (OSError, RuntimeError, ValueError):
            capture._module_fail(fullname, "module_origin_not_admitted")
            return spec
        if actual != selected:
            capture._module_fail(fullname, "module_origin_not_admitted")
            return spec
        previous = capture._sources.get(fullname)
        if previous is not None:
            if (
                previous.relative_path != expected.relative_path
                or previous.sha256 != expected.sha256
            ):
                capture._module_fail(fullname, "module_reload_not_admitted")
                return spec
            # Spec lookup does not execute a module. Keep the captured loader
            # guard on each result, including after a completed initialization.
            expected = previous
        else:
            capture._selected_sources[fullname] = expected
        # Preserve PathFinder's logical module metadata (which may include a
        # selected venv alias) while binding its resolved file independently.
        spec.loader = _CapturedSourceLoader(fullname, origin, capture, expected)
        return spec


class SourceExecutionCapture:
    """Retain completed source executions under a caller-supplied source selection.

    Installation is valid only before any selected top-level package is loaded.
    A failed installation is process-terminal; initializer failure is sticky for
    the affected module and any reachable graph, not unrelated graphs. A live
    process slot prevents a second producer instance from restarting capture.
    The host must retain and reconcile the actual slot and producer bindings.
    This primitive does
    not authenticate the caller-supplied selection, interpreter, third-party
    providers, material state, or later mutation ownership.
    """

    def __init__(
        self,
        root: Path,
        sources: Mapping[str, ExpectedSource],
        *,
        exports: Mapping[str, set[str] | frozenset[str]] | None = None,
        external_source_selector: Callable[[str, str], tuple[str, str] | None] | None = None,
        external_native_selector: Callable[[str, str], tuple[str, str] | None] | None = None,
        external_native_modules: frozenset[str] = frozenset(),
        external_source_root: Path | None = None,
        external_native_profile: Literal["selected_modules", "locked_wheel_providers"] = (
            "selected_modules"
        ),
    ) -> None:
        self._root = root.resolve(strict=True)
        self._process_id = _GETPID()
        if (
            type(sources) not in (dict, MappingProxyType)
            or not sources
            or any(
                type(name) is not str
                or not name
                or any(not part.isidentifier() for part in name.split("."))
                for name in sources
            )
        ):
            raise ValueError("capture_source_selection_invalid")
        self._selected_sources = dict(sources)
        self._sources = MappingProxyType(self._selected_sources)
        self._initial_source_names = frozenset(sources)
        self._external_source_selector = external_source_selector
        if (
            type(external_native_modules) is not frozenset
            or any(type(name) is not str or not name for name in external_native_modules)
            or type(external_native_profile) is not str
            or external_native_profile not in {"selected_modules", "locked_wheel_providers"}
            or (
                external_native_profile == "selected_modules"
                and bool(external_native_modules) != (external_native_selector is not None)
            )
            or (
                external_native_profile == "locked_wheel_providers"
                and (external_native_selector is None or external_source_root is None)
            )
        ):
            raise ValueError("capture_native_selection_invalid")
        self._external_native_selector = external_native_selector
        self._external_native_modules = external_native_modules
        self._external_native_profile = external_native_profile
        self._native_completed: dict[str, NativeModuleExecution] = {}
        self._native_anchors: dict[str, tuple[object, ...]] = {}
        self._selecting_external = False
        self._external_source_root = (
            None if external_source_root is None else external_source_root.absolute()
        )
        if self._external_source_root is not None and (
            not self._external_source_root.is_relative_to(self._root)
            or ".." in self._external_source_root.parts
        ):
            raise ValueError("capture_external_source_root_invalid")
        self._resolved_external_source_root = (
            None
            if self._external_source_root is None
            else self._external_source_root.resolve(strict=True)
        )
        if exports is not None and (
            type(exports) not in (dict, MappingProxyType)
            or any(
                type(name) is not str
                or type(names) not in (set, frozenset)
                or any(type(export) is not str or not export.isidentifier() for export in names)
                for name, names in exports.items()
            )
        ):
            raise ValueError("capture_export_selection_invalid")
        self._exports = MappingProxyType(
            {name: frozenset(names) for name, names in (exports or {}).items()}
        )
        self._package_roots = frozenset(name.partition(".")[0] for name in self._sources)
        self._finder = _CaptureFinder(self)
        self._external_finder = (
            _ExternalCaptureFinder(self)
            if external_source_selector is not None or external_native_selector is not None
            else None
        )
        self._path_finder_descriptor: object | None = None
        self._initial_meta_path: tuple[object, ...] = ()
        self._meta_path_object: list[object] | None = None
        self._admitted_meta_path: tuple[object, ...] = ()
        self._source_owned_finders: dict[int, _SourceOwnedFinder] = {}
        self._source_owned_module_classes: dict[str, _SourceBoundModuleClass] = {}
        self._phase: Literal["new", "collecting", "failed", "closed"] = "new"
        self._closed = False
        self._failure: str | None = None
        self._pending: dict[str, ModuleType] = {}
        self._pending_codes: dict[str, CodeType] = {}
        self._completed: dict[str, ModuleExecution] = {}
        self._execution_anchors: dict[str, tuple[object, ...]] = {}
        self._completed_state_anchors: dict[str, _CompletedModuleState] = {}
        self._getter_imports: dict[tuple[int, str], tuple[ImportEvidence, CodeType]] = {}
        self._completed_state_failures: dict[str, str] = {}
        self._module_failures: dict[str, str] = {}
        self._importer_failures: dict[str, list[str]] = {}
        self._code_trees: dict[int, tuple[CodeType, ...]] = {}
        self._import_events: list[ImportEvidence] = []
        self._local_import_records: dict[
            tuple[object, ...], tuple[tuple[object, ...], ImportEvidence]
        ] = {}
        self._failed_imports: list[FailedImportEvidence] = []
        self._event_anchors: dict[int, tuple[object, ...]] = {}
        self._failed_event_anchors: dict[int, tuple[object, ...]] = {}
        self._import_hook: object | None = None
        self._import_module_hook: object | None = None
        self._prior_import: object | None = None
        self._prior_import_module: object | None = None
        if set(self._exports) - self._sources.keys():
            raise ValueError("capture_export_selection_invalid")
        for expected in self._sources.values():
            if (
                type(expected) is not ExpectedSource
                or type(expected.relative_path) is not str
                or type(expected.sha256) is not str
                or len(expected.sha256) != 64
                or any(char not in "0123456789abcdef" for char in expected.sha256)
            ):
                raise ValueError("capture_source_digest_invalid")
            relative = Path(expected.relative_path)
            if relative.is_absolute() or ".." in relative.parts:
                raise ValueError("capture_source_path_invalid")

    @property
    def failed(self) -> bool:
        """Whether this producer instance has reached its terminal failure."""

        return self._phase == "failed"

    @property
    def failure_reason(self) -> str | None:
        """Return the first producer failure without exposing exception objects."""

        return self._failure

    def diagnostic(self) -> SourceCaptureDiagnostic:
        """Describe collected evidence and its explicitly unresolved premises."""

        if not self._same_process():
            self._fail("capture_inherited_across_fork")
        rows: list[list[str]] = []
        for name, record in self._completed.items():
            if (
                type(name) is not str
                or type(record) is not ModuleExecution
                or type(record.relative_path) is not str
                or type(record.source_sha256) is not str
            ):
                self._fail("capture_record_invalid")
                rows = []
                break
            rows.append([name, record.relative_path, record.source_sha256])
        rows.sort(key=lambda row: row[0])
        source_digest = (
            hashlib.sha256(
                json.dumps(rows, ensure_ascii=True, separators=(",", ":")).encode("ascii")
            ).hexdigest()
            if rows
            else None
        )
        binding_failures = {
            "capture_finder_changed",
            "capture_path_finder_changed",
            "capture_finder_unqualified",
            "capture_finder_state_changed",
            "capture_process_owner_changed",
            "capture_import_hook_changed",
            "capture_loader_changed",
            "required_module_without_execution",
            "retained_module_changed",
            "retained_export_changed",
            "provider_export_not_recorded",
            "consumer_binding_changed",
            "capture_record_invalid",
            "importer_execution_not_recorded",
            "import_event_shape_unsupported",
            "import_event_package_unresolved",
            "import_event_provider_unresolved",
            "import_caller_code_unrecorded",
            "import_event_binding_unresolved",
            "import_event_binding_changed",
            "import_event_anchor_changed",
            "capture_inherited_across_fork",
        }
        failed_premise = (
            "complete_relevant_bindings"
            if self._failure in binding_failures
            else "appointed_profile"
            if self.failed
            and self._failure
            in {
                "selected_package_preloaded",
                "capture_preexisting_import_hooks_unsupported",
                "capture_installation_failed",
            }
            else "executed_bound_source"
            if self.failed
            else None
        )
        return SourceCaptureDiagnostic(
            schema_version="policyos.runtime.confidence_ledger.source_capture_diagnostic.v1",
            proof_schema="policyos.runtime.confidence_ledger.loaded_execution_capture.v1",
            identity_rule="canonical-source-execution/1",
            status="not_established",
            phase=self._phase,
            runtime_profile_id=None,
            first_unestablished_premise="appointed_profile",
            failed_premise=failed_premise,
            failure_code=self._failure,
            selected_source_count=len(self._sources),
            completed_module_count=len(self._completed),
            captured_source_projection_sha256=(
                f"sha256:{source_digest}" if source_digest is not None else None
            ),
            provider_projection_sha256=None,
            capture_time_role="in_progress_or_unavailable",
            currentness_time_role="not_evaluated",
            unresolved_by_construction=(
                "host_profile_appointment",
                "retained_producer_module_and_process_continuity",
                "selected_source_and_dependency_mapping",
                "relevant_graph_completeness",
                "unmediated_dynamic_code_and_uncaptured_importers",
                "direct_module_map_and_unmediated_provider_lookups",
                "owner_sealing_and_currentness",
                "material_decision_state",
                "protected_through_use",
            ),
        )

    def install(self) -> None:
        """Install the finder before a selected package has entered ``sys.modules``."""

        global _PROCESS_CAPTURE
        self._require_same_process()
        if self._phase != "new":
            raise CaptureError("capture_not_new")
        _imp.acquire_lock()
        try:
            if (
                _PROCESS_CAPTURE is not None
                or _passive_lookup(sys.__dict__, _PROCESS_OWNER_SLOT)[0]
            ):
                raise CaptureError("capture_process_already_attempted")
            # One owner for the process, including a failed first attempt. A
            # second recorder cannot retroactively adopt earlier initialization.
            _PROCESS_CAPTURE = self
            sys.__dict__[_PROCESS_OWNER_SLOT] = self
            try:
                if type(sys.modules) is not dict or any(
                    type(name) is str and name.partition(".")[0] in self._package_roots
                    for name in sys.modules
                ):
                    self._fail("selected_package_preloaded")
                    raise CaptureError("selected_package_preloaded")
                standard_meta = (
                    importlib.machinery.BuiltinImporter,
                    importlib.machinery.FrozenImporter,
                    importlib.machinery.PathFinder,
                )
                if len(sys.meta_path) != len(standard_meta) or any(
                    actual is not expected
                    for actual, expected in zip(sys.meta_path, standard_meta, strict=True)
                ):
                    self._fail("capture_preexisting_import_hooks_unsupported")
                    raise CaptureError("capture_preexisting_import_hooks_unsupported")
                self._initial_meta_path = tuple(sys.meta_path)
                sys.meta_path.insert(0, self._finder)
                self._meta_path_object = sys.meta_path
                if self._external_finder is not None:
                    if (
                        type.__getattribute__(_PATH_FINDER, "__dict__").get("find_spec")
                        is not _PATH_FINDER_DESCRIPTOR
                    ):
                        self._fail("capture_path_finder_changed")
                        raise CaptureError("capture_path_finder_changed")

                    def observed_path_find_spec(
                        cls: type[object],
                        fullname: str,
                        path: Sequence[str] | None = None,
                        target: ModuleType | None = None,
                    ) -> importlib.machinery.ModuleSpec | None:
                        if cls is _PATH_FINDER:
                            finder = self._external_finder
                            if finder is not None:
                                return finder.find_spec(fullname, path, target)
                        original_find_spec = cast(
                            "Callable[..., importlib.machinery.ModuleSpec | None]",
                            _PATH_FINDER_DESCRIPTOR.__func__,
                        )
                        return original_find_spec(cls, fullname, path, target)

                    self._path_finder_descriptor = classmethod(observed_path_find_spec)
                    type.__setattr__(_PATH_FINDER, "find_spec", self._path_finder_descriptor)
                self._admitted_meta_path = tuple(sys.meta_path)
                self._phase = "collecting"
                self._install_import_hooks()
            except BaseException:
                self._fail("capture_installation_failed")
                raise
        finally:
            _imp.release_lock()

    def assert_unexecuted(self, required_modules: frozenset[str]) -> None:
        """Require selected, never-started modules in this live capture.

        This is a point-in-time observation. A removed, pending, failed or
        previously completed initializer cannot be classified as dormant.
        Consumers must repeat this check before accepting a result.
        """

        self._require_same_process()
        if self._phase != "collecting":
            raise CaptureError("capture_incomplete")
        if (
            type(required_modules) is not frozenset
            or not required_modules
            or any(type(name) is not str for name in required_modules)
            or not required_modules.issubset(self._initial_source_names)
        ):
            raise CaptureError("capture_required_set_invalid")
        if (
            any(name in required_modules for name in sys.modules if type(name) is str)
            or any(
                required_modules.intersection(index)
                for index in (
                    self._pending,
                    self._pending_codes,
                    self._completed,
                    self._execution_anchors,
                    self._completed_state_anchors,
                    self._completed_state_failures,
                    self._module_failures,
                    self._importer_failures,
                )
            )
            or any(
                event.importer_name in required_modules or event.provider_name in required_modules
                for event in self._import_events
            )
        ):
            raise CaptureError("capture_inactive_module_observed")

    def completed(self, module_name: str) -> ModuleExecution:
        """Return a completed execution; a cyclic provisional module is refused."""

        self._require_same_process()
        if self._phase != "collecting":
            raise CaptureError("capture_not_collecting")
        try:
            return self._completed[module_name]
        except KeyError as exc:
            raise CaptureError("module_not_completed") from exc

    def completed_native(self, module_name: str) -> NativeModuleExecution:
        """Recheck one selected extension file and its retained module metadata."""
        self._require_same_process()
        if self._phase != "collecting":
            raise CaptureError("capture_incomplete")
        record = self._native_completed.get(module_name)
        anchor = self._native_anchors.get(module_name)
        if (
            type(record) is not NativeModuleExecution
            or type(anchor) is not tuple
            or len(anchor) != 8
            or anchor[0] is not record
            or module_name in self._module_failures
        ):
            raise CaptureError("native_module_not_completed")
        try:
            if any(
                object.__getattribute__(record, name) is not value
                for name, value in zip(
                    ("module_name", "relative_path", "file_sha256", "module", "loader", "spec"),
                    anchor[1:7],
                    strict=True,
                )
            ):
                raise ValueError("native_module_changed")
            if (
                type(record.loader) is not _CapturedExtensionLoader
                or type(record.loader._loader) is not _EXTENSION_LOADER
                or type(record.spec) is not importlib.machinery.ModuleSpec
            ):
                raise ValueError("native_module_changed")
            selected = self._selected_path(ExpectedSource(anchor[2], anchor[3]))
            namespace = self._module_namespace(record.module)
            module_file = _passive_lookup(namespace, "__file__")[1]
            spec_origin = record.spec.origin
            original_name = record.loader._loader.name
            original_path = record.loader._loader.path
            loader_name = record.loader.name
            loader_path = record.loader.path
            if (
                not _captured_extension_loader_intact()
                or builtins.__import__ is not self._import_hook
                or importlib.import_module is not self._import_module_hook
                or sys.meta_path is not self._meta_path_object
                or len(sys.meta_path) != len(self._admitted_meta_path)
                or any(
                    actual is not held
                    for actual, held in zip(sys.meta_path, self._admitted_meta_path, strict=True)
                )
                or _passive_lookup(sys.__dict__, _PROCESS_OWNER_SLOT)[1] is not self
                or type(record.loader) is not _CapturedExtensionLoader
                or record.loader._capture is not self
                or record.loader._loader is not anchor[7]
                or type(record.loader._loader) is not _EXTENSION_LOADER
                or type(original_name) is not str
                or original_name != module_name
                or type(original_path) is not str
                or Path(original_path).resolve(strict=True) != selected
                or type(loader_name) is not str
                or loader_name != module_name
                or type(loader_path) is not str
                or Path(loader_path).resolve(strict=True) != selected
                or type(record.loader._expected) is not ExpectedSource
                or record.loader._expected.relative_path is not anchor[2]
                or record.loader._expected.sha256 is not anchor[3]
                or _native_file_sha256(selected) != record.file_sha256
                or _passive_lookup(sys.modules, module_name)[1] is not record.module
                or namespace is None
                or _passive_lookup(namespace, "__spec__")[1] is not record.spec
                or _passive_lookup(namespace, "__loader__")[1] is not record.loader
                or type(module_file) is not str
                or Path(module_file).resolve(strict=True) != selected
                or record.spec.loader is not record.loader
                or type(spec_origin) is not str
                or Path(spec_origin).resolve(strict=True) != selected
            ):
                raise ValueError("native_module_changed")
        except (OSError, ValueError):
            self._module_fail(module_name, "native_module_changed")
            raise CaptureError("native_module_changed") from None
        return record

    def close(self) -> None:
        """End the capture generation and release live evidence after its use.

        Closing cannot grant authority or permit a second capture in this process.
        Hooks are restored only when their held identities still match; a changed
        hook remains untouched and makes the terminal capture fail closed.
        """

        self._require_same_process()
        if self._phase == "new" or self._closed:
            raise CaptureError("capture_not_collecting")
        _imp.acquire_lock()
        failure: str | None = None
        try:
            if type(self._pending) is not dict:
                raise CaptureError("capture_record_invalid")
            if self._pending:
                raise CaptureError("capture_incomplete")
            if _passive_lookup(sys.__dict__, _PROCESS_OWNER_SLOT)[1] is not self:
                failure = "capture_process_owner_changed"
                if not _passive_lookup(sys.__dict__, _PROCESS_OWNER_SLOT)[0]:
                    sys.__dict__[_PROCESS_OWNER_SLOT] = self
            if self._phase == "collecting" and (
                sys.meta_path is not self._meta_path_object
                or type(sys.meta_path) is not list
                or len(sys.meta_path) != len(self._admitted_meta_path)
                or any(
                    actual is not held
                    for actual, held in zip(sys.meta_path, self._admitted_meta_path, strict=True)
                )
            ):
                failure = failure or "capture_finder_changed"
            if self._phase == "collecting" and (
                type(self._source_owned_finders) is not dict
                or any(
                    type(ref) is not _SourceOwnedFinder or not self._source_finder_matches(ref)
                    for ref in self._source_owned_finders.values()
                )
            ):
                failure = failure or "capture_finder_state_changed"
            self._closed = True
            self._phase = "closed"
            if self._meta_path_object is not None:
                if (
                    sys.meta_path is not self._meta_path_object
                    or type(sys.meta_path) is not list
                    or sum(finder is self._finder for finder in sys.meta_path) != 1
                ):
                    failure = failure or "capture_finder_changed"
                else:
                    sys.meta_path[:] = [
                        finder for finder in sys.meta_path if finder is not self._finder
                    ]
            if self._path_finder_descriptor is not None:
                if (
                    type.__getattribute__(_PATH_FINDER, "__dict__").get("find_spec")
                    is self._path_finder_descriptor
                ):
                    type.__setattr__(_PATH_FINDER, "find_spec", _PATH_FINDER_DESCRIPTOR)
                else:
                    failure = failure or "capture_path_finder_changed"
            if self._import_hook is not None:
                if builtins.__import__ is self._import_hook and self._prior_import is not None:
                    builtins.__import__ = cast("Any", self._prior_import)
                else:
                    failure = failure or "capture_import_hook_changed"
            if self._import_module_hook is not None:
                if (
                    importlib.import_module is self._import_module_hook
                    and self._prior_import_module is not None
                ):
                    importlib.import_module = cast("Any", self._prior_import_module)
                else:
                    failure = failure or "capture_import_hook_changed"
        finally:
            _imp.release_lock()
        holders = (
            self._pending,
            self._pending_codes,
            self._completed,
            self._native_completed,
            self._native_anchors,
            self._execution_anchors,
            self._completed_state_anchors,
            self._getter_imports,
            self._completed_state_failures,
            self._module_failures,
            self._importer_failures,
            self._code_trees,
            self._import_events,
            self._local_import_records,
            self._failed_imports,
            self._event_anchors,
            self._failed_event_anchors,
            self._source_owned_finders,
            self._source_owned_module_classes,
        )
        for holder in holders:
            if type(holder) is dict:
                dict.clear(holder)
            elif type(holder) is list:
                list.clear(holder)
            else:
                failure = failure or "capture_record_invalid"
        self._initial_meta_path = ()
        self._admitted_meta_path = ()
        self._meta_path_object = None
        self._path_finder_descriptor = None
        self._external_source_selector = None
        self._external_native_selector = None
        self._external_native_modules = frozenset()
        self._external_native_profile = "selected_modules"
        self._import_hook = None
        self._import_module_hook = None
        self._prior_import = None
        self._prior_import_module = None
        gc.collect()
        if failure is not None or self._failure is not None:
            self._phase = "failed"
            self._failure = self._failure or failure
        if failure is not None:
            raise CaptureError(failure)

    def assert_retained(self, required_modules: frozenset[str]) -> None:
        """Reconcile completed anchors for a nonempty, independently derived set.

        The caller must establish the required set separately. Success does not
        seal the capture or prove that every material edge has been selected.
        """

        self._require_same_process()
        if self._phase != "collecting":
            raise CaptureError("capture_incomplete")
        if (
            type(required_modules) is not frozenset
            or not required_modules
            or any(type(name) is not str for name in required_modules)
            or not required_modules.issubset(self._sources)
        ):
            raise CaptureError("capture_required_set_invalid")
        if type(self._source_owned_module_classes) is not dict:
            self._fail("retained_module_changed")
            raise CaptureError("retained_module_changed")
        required = set(required_modules)
        pending_owners = list(required_modules)
        while pending_owners:
            name = pending_owners.pop()
            reference = self._source_owned_module_classes.get(name)
            if reference is None:
                continue
            if (
                type(reference) is not _SourceBoundModuleClass
                or type(reference.classes) is not tuple
                or any(
                    type(item) is not _SourceBoundClass
                    or type(item.owner_name) is not str
                    or item.owner_name not in self._sources
                    for item in reference.classes
                )
            ):
                self._fail("retained_module_changed")
                raise CaptureError("retained_module_changed")
            for item in reference.classes:
                if item.owner_name not in required:
                    required.add(item.owner_name)
                    pending_owners.append(item.owner_name)
        required_modules = frozenset(required)
        if any(name in self._pending for name in required_modules):
            raise CaptureError("capture_incomplete")
        if (
            sys.meta_path is not self._meta_path_object
            or len(sys.meta_path) != len(self._admitted_meta_path)
            or any(
                actual is not expected
                for actual, expected in zip(sys.meta_path, self._admitted_meta_path, strict=True)
            )
        ):
            self._fail("capture_finder_changed")
            raise CaptureError("capture_finder_changed")
        if self._path_finder_descriptor is not None and (
            type.__getattribute__(_PATH_FINDER, "__dict__").get("find_spec")
            is not self._path_finder_descriptor
        ):
            self._fail("capture_path_finder_changed")
            raise CaptureError("capture_path_finder_changed")
        if any(not self._source_finder_matches(ref) for ref in self._source_owned_finders.values()):
            self._fail("capture_finder_state_changed")
            raise CaptureError("capture_finder_state_changed")
        if _passive_lookup(sys.__dict__, _PROCESS_OWNER_SLOT)[1] is not self:
            self._fail("capture_process_owner_changed")
            raise CaptureError("capture_process_owner_changed")
        if (
            builtins.__import__ is not self._import_hook
            or importlib.import_module is not self._import_module_hook
        ):
            self._fail("capture_import_hook_changed")
            raise CaptureError("capture_import_hook_changed")
        if not _captured_loader_intact():
            self._fail("capture_loader_changed")
            raise CaptureError("capture_loader_changed")
        if required_modules.intersection(self._module_failures):
            self._fail("required_module_initialization_failed")
            raise CaptureError("required_module_initialization_failed")
        incomplete = required_modules.difference(self._completed)
        if any(_passive_lookup(sys.modules, name)[0] for name in incomplete):
            self._fail("required_module_without_execution")
            raise CaptureError("required_module_without_execution")
        if incomplete:
            raise CaptureError("capture_required_module_not_completed")
        for name in sorted(required_modules):
            record = self._completed[name]
            anchor = self._execution_anchors.get(name)
            if (
                type(record) is not ModuleExecution
                or anchor is None
                or anchor[0] is not record
                or any(
                    object.__getattribute__(record, field) is not original
                    for field, original in zip(_EXECUTION_FIELDS, anchor[1], strict=True)
                )
                or self._module_namespace(record.module) is None
                or type(record.spec) is not importlib.machinery.ModuleSpec
                or type(record.loader) is not _CapturedSourceLoader
                or type(record.watched_exports) is not MappingProxyType
            ):
                self._fail("retained_module_changed")
                raise CaptureError("retained_module_changed")
            alias = self._external_source_root
            if (
                alias is not None
                and self._resolved_external_source_root != alias
                and (self._root / record.relative_path).is_relative_to(alias)
            ):
                try:
                    same_file = Path(record.origin).resolve(strict=True) == self._selected_path(
                        self._sources[name]
                    )
                except (OSError, RuntimeError, ValueError):
                    same_file = False
                if not same_file:
                    self._fail("retained_module_changed")
                    raise CaptureError("retained_module_changed")
            if not self._metadata_matches(
                name,
                record.module,
                record.loader,
                record.spec,
                record.origin,
                record.package,
                record.search_locations,
                record.package_search_locations,
                anchor[3],
                anchor[4],
            ):
                self._fail("retained_module_changed")
                raise CaptureError("retained_module_changed")
            original_exports = anchor[2]
            if any(
                type(export) is not str
                or (observed := _passive_lookup(record.watched_exports, export))[0] is False
                or observed[1] is not value
                for export, value in original_exports
            ) or len(record.watched_exports) != len(original_exports):
                self._fail("retained_export_changed")
                raise CaptureError("retained_export_changed")

    def assert_completed_state(self, required_modules: frozenset[str]) -> None:
        """Recheck retained first-party callables and supported semantic state.

        This bounded observation checks exact function code/default/closure/global
        references, selected source-owned class method slots, and structural
        builtin or Pydantic instance data captured when each initializer ended.
        It does not inspect the whole module dictionary, external module state,
        arbitrary instance attributes, or invoke annotation thunks, getters,
        comparators, descriptors, or callbacks. A mismatch is reported to the
        caller without poisoning this producer's independent observations.
        """

        if not self._same_process():
            raise CaptureError("capture_inherited_across_fork")
        if self._phase != "collecting":
            raise CaptureError("capture_not_collecting")
        if (
            type(required_modules) is not frozenset
            or not required_modules
            or any(type(name) is not str for name in required_modules)
            or not required_modules.issubset(self._initial_source_names)
        ):
            raise CaptureError("capture_required_set_invalid")
        # A request may name just the consumer. Reconcile each provider and
        # resolver actually traversed by a cache fill, even across lazy cycles.
        checked: set[str] = set()
        batch = required_modules
        while batch:
            dependencies: set[str] = set()
            self.assert_retained(batch)
            for module_name in sorted(batch):
                record = self._completed.get(module_name)
                state = self._completed_state_anchors.get(module_name)
                if record is None:
                    raise CaptureError("capture_required_module_not_completed")
                if state is None:
                    reason = self._completed_state_failures.get(
                        module_name, "completed_state_not_available"
                    )
                    raise CaptureError(reason)
                if (
                    type(state) is not _CompletedModuleState
                    or state.module is not record.module
                    or self._execution_anchors.get(module_name, (None,))[0] is not record
                    or not _completed_module_state_matches(
                        state, capture=self, dependencies=dependencies
                    )
                ):
                    raise CaptureError("completed_state_changed", name=module_name)
            checked.update(batch)
            batch = frozenset(dependencies - checked)

    def completed_binding(self, module_name: str, name: str) -> object:
        """Reconcile a chosen actual post-initializer module binding by identity."""

        if type(module_name) is not str or type(name) is not str:
            raise CaptureError("captured_binding_invalid")
        self.assert_retained(frozenset({module_name}))
        record = self._completed[module_name]
        anchor = self._execution_anchors[module_name]
        original = next((value for key, value in anchor[2] if key == name), _MISSING)
        captured = _passive_lookup(record.watched_exports, name)
        current = _passive_lookup(self._module_namespace(record.module), name)
        if original is _MISSING:
            self._fail("provider_export_not_recorded")
            raise CaptureError("provider_export_not_recorded")
        if (
            not captured[0]
            or captured[1] is not original
            or not current[0]
            or current[1] is not original
        ):
            self._fail("retained_export_changed")
            raise CaptureError("retained_export_changed")
        return original

    def retained_module_namespace(self, module_name: str) -> Mapping[str, object]:
        """Return a passive live view of one reconciled source-owned module."""

        self.assert_retained(frozenset({module_name}))
        namespace = self._module_namespace(self._completed[module_name].module)
        if namespace is None:
            self._fail("retained_module_changed")
            raise CaptureError("retained_module_changed")
        return MappingProxyType(namespace)

    def completed_native_export_reference(self, value: object) -> NativeExportBinding:
        """Resolve an actual recorded Python re-export to its native image.

        Names nominate no object here: candidates come from retained import
        events and initializer-end exports by identity. Only direct initializer
        imports are supported. Absence is unknown, not a negative import census.
        """
        self._require_same_process()
        if self._phase != "collecting":
            raise CaptureError("capture_not_collecting")
        candidates: list[tuple[str, str, str, str, ImportEvidence]] = []
        for event in self.import_events():
            if event.route != "builtin_import" or event.provider_name not in self._native_completed:
                continue
            # An unrelated initializer may import this same native value and
            # then fail. It has no completed export and is not a candidate for
            # this reference; its failure does not erase a completed importer.
            if event.importer_name not in self._completed:
                continue
            importer = self.completed(event.importer_name)
            if event.caller_code is not importer.code:
                continue
            for exported, retained in event.retained_exports.items():
                if (
                    retained is not value
                    or exported not in event.requested_exports
                    or exported in event.unresolved_exports
                ):
                    continue
                for local, held in importer.watched_exports.items():
                    if held is value:
                        candidates.append(
                            (event.importer_name, local, event.provider_name, exported, event)
                        )
        if not candidates:
            raise CaptureError("native_export_binding_not_recorded")
        importer_name, local, provider_name, exported, event = min(
            candidates, key=lambda item: item[:4]
        )
        self.assert_import_binding(event, importer_attribute=local, provider_export=exported)
        if self.completed_binding(importer_name, local) is not value:
            raise CaptureError("native_export_binding_changed")
        return NativeExportBinding(
            importer=self.completed(importer_name),
            importer_export=local,
            provider=self.completed_native(provider_name),
            provider_export=exported,
        )

    def assert_binding(
        self,
        importer_name: str,
        importer_attribute: str,
        provider_name: str,
        provider_attribute: str,
    ) -> None:
        """Compare a consumer's actual binding to a producer-time retained export."""

        if any(
            type(value) is not str
            for value in (importer_name, importer_attribute, provider_name, provider_attribute)
        ):
            raise CaptureError("consumer_binding_invalid")
        self.assert_retained(frozenset({importer_name, provider_name}))
        importer = self.completed(importer_name)
        retained = self.completed_binding(provider_name, provider_attribute)
        namespace = self._module_namespace(importer.module)
        found, observed = _passive_lookup(namespace, importer_attribute)
        if not found or observed is not retained:
            self._fail("consumer_binding_changed")
            raise CaptureError("consumer_binding_changed")

    def import_events(self) -> tuple[ImportEvidence, ...]:
        """Return ordered observations, including repeats, without claiming completeness."""

        self._require_same_process()
        if self._phase != "collecting":
            raise CaptureError("capture_not_collecting")
        return tuple(self._import_events)

    def relevant_graph(self, roots: frozenset[str]) -> RelevantGraphDiagnostic:
        """Project actual observed edges from owner-selected roots, without sealing.

        Import hooks do not capture arbitrary provider lookups or dynamic code;
        this graph is candidate evidence, not a complete readset or certificate.
        """

        self._require_same_process()
        if self._phase != "collecting":
            raise CaptureError("capture_not_collecting")
        if (
            type(roots) is not frozenset
            or not roots
            or any(type(name) is not str or name not in self._sources for name in roots)
        ):
            raise CaptureError("capture_graph_roots_invalid")
        events_by_importer: dict[str, list[ImportEvidence]] = {}
        failed_by_importer: dict[str, list[FailedImportEvidence]] = {}
        for event in self._import_events:
            self._check_import_event_anchor(event)
            events_by_importer.setdefault(event.importer_name, []).append(event)
        for event in self._failed_imports:
            self._check_failed_import_anchor(event)
            failed_by_importer.setdefault(event.importer_name, []).append(event)
        pending = list(roots)
        reached: set[str] = set()
        external: set[str] = set()
        failed: set[tuple[str, str | None]] = set()
        unresolved: set[tuple[str, str]] = set()
        while pending:
            name = pending.pop()
            if name in reached:
                continue
            reached.add(name)
            if type(self._source_owned_module_classes) is not dict:
                self._fail("retained_module_changed")
                raise CaptureError("retained_module_changed")
            reference = self._source_owned_module_classes.get(name)
            if reference is not None:
                if (
                    type(reference) is not _SourceBoundModuleClass
                    or type(reference.classes) is not tuple
                    or any(
                        type(item) is not _SourceBoundClass or type(item.owner_name) is not str
                        for item in reference.classes
                    )
                ):
                    self._fail("retained_module_changed")
                    raise CaptureError("retained_module_changed")
                pending.extend(item.owner_name for item in reference.classes)
            parent = name.rpartition(".")[0]
            if parent in self._sources:
                pending.append(parent)
            for reason in self._importer_failures.get(name, ()):
                unresolved.add((name, reason))
            for event in events_by_importer.get(name, ()):
                if event.unresolved_exports:
                    unresolved.add((name, "import_export_unresolved"))
                if event.provider_name in self._sources:
                    pending.append(event.provider_name)
                else:
                    external.add(event.provider_name)
                for value in event.retained_exports.values():
                    if not _is_module_object(value):
                        continue
                    namespace = self._module_namespace(value)
                    if namespace is not None:
                        found, exported_name = _passive_lookup(namespace, "__name__")
                        if found and type(exported_name) is str and exported_name in self._sources:
                            pending.append(exported_name)
                    else:
                        unresolved.add((name, "imported_module_unqualified"))
            for event in failed_by_importer.get(name, ()):
                failed.add((name, event.provider_name))
                if event.provider_name in self._sources:
                    pending.append(event.provider_name)
        return RelevantGraphDiagnostic(
            roots=tuple(sorted(roots)),
            reached_sources=tuple(sorted(reached)),
            external_providers=tuple(sorted(external)),
            failed_imports=tuple(sorted(failed, key=lambda row: (row[0], row[1] or ""))),
            failed_modules=tuple(
                sorted(
                    (name, reason)
                    for name, reason in self._module_failures.items()
                    if name in reached
                )
            ),
            unresolved_importers=tuple(sorted(unresolved)),
            pending_modules=tuple(sorted(reached.intersection(self._pending))),
        )

    def _check_import_event_anchor(
        self, event: ImportEvidence, *, observation_key: tuple[object, ...] | None = None
    ) -> None:
        anchor = self._event_anchors.get(id(event))
        if (
            type(event) is not ImportEvidence
            or type(anchor) is not tuple
            or len(anchor) != 4
            or anchor[0] is not event
            or (observation_key is not None and anchor[3] is not observation_key)
            or type(anchor[1]) is not tuple
            or len(anchor[1]) != len(_IMPORT_EVENT_FIELDS)
            or any(
                object.__getattribute__(event, field) is not original
                for field, original in zip(_IMPORT_EVENT_FIELDS, anchor[1], strict=True)
            )
        ):
            self._fail("import_event_anchor_changed")
            raise CaptureError("import_event_anchor_changed")
        original_exports = anchor[2]
        if (
            type(original_exports) is not tuple
            or type(event.retained_exports) is not MappingProxyType
            or len(event.retained_exports) != len(original_exports)
            or any(
                type(item) is not tuple
                or len(item) != 2
                or type(item[0]) is not str
                or not (observed := _passive_lookup(event.retained_exports, item[0]))[0]
                or observed[1] is not item[1]
                for item in original_exports
            )
        ):
            self._fail("import_event_anchor_changed")
            raise CaptureError("import_event_anchor_changed")

    def _check_failed_import_anchor(self, event: FailedImportEvidence) -> None:
        anchor = self._failed_event_anchors.get(id(event))
        fields = ("importer_name", "importer", "caller_code", "provider_name", "route")
        if (
            type(event) is not FailedImportEvidence
            or anchor is None
            or anchor[0] is not event
            or any(
                object.__getattribute__(event, field) is not value
                for field, value in zip(fields, anchor[1], strict=True)
            )
        ):
            self._fail("import_event_anchor_changed")
            raise CaptureError("import_event_anchor_changed")

    def assert_import_binding(
        self,
        event: ImportEvidence,
        *,
        importer_attribute: str,
        provider_export: str,
    ) -> None:
        """Reconcile one observed provider value with its actual consumer binding.

        The owner must derive the import obligation independently and qualify
        external providers and material state; one matching event is not closure.
        """

        namespace, retained = self._assert_observed_provider(
            event, importer_attribute=importer_attribute, provider_export=provider_export
        )
        if not _passive_binding_matches(namespace, importer_attribute, retained):
            self._fail("import_event_binding_changed")
            raise CaptureError("import_event_binding_changed")

    def assert_initializer_only_import(
        self,
        event: ImportEvidence,
        *,
        importer_attribute: str,
        provider_export: str,
    ) -> None:
        """Reconcile a temporary import without claiming a live consumer.

        Require absence at initializer completion as well as now. The caller
        must independently derive this exact alias from the executed source.
        This is not evidence for a retained dependency or a function call.
        """

        namespace, _ = self._assert_observed_provider(
            event, importer_attribute=importer_attribute, provider_export=provider_export
        )
        state = self._completed_state_anchors.get(event.importer_name)
        if (
            state is None
            or state.namespace is not namespace
            or state.module is not event.importer
            or event.route != "builtin_import"
            or event.provider_name not in self._initial_source_names
            or event.caller_code is not self.completed(event.importer_name).code
            or provider_export not in event.requested_exports
            or provider_export in event.unresolved_exports
            or importer_attribute in state.initialized_names
            or _passive_lookup(namespace, importer_attribute)[0]
        ):
            raise CaptureError("initializer_only_import_changed")

    def _assert_observed_provider(
        self,
        event: ImportEvidence,
        *,
        importer_attribute: str,
        provider_export: str,
    ) -> tuple[Mapping[str, object], object]:
        """Verify the recorded event and live provider before classifying its consumer."""

        if (
            type(event) is not ImportEvidence
            or type(importer_attribute) is not str
            or type(provider_export) is not str
        ):
            raise CaptureError("import_event_not_recorded")
        anchor = self._event_anchors.get(id(event))
        if (
            anchor is None
            or anchor[0] is not event
            or any(
                object.__getattribute__(event, field) is not original
                for field, original in zip(_IMPORT_EVENT_FIELDS, anchor[1], strict=True)
            )
        ):
            self._fail("import_event_anchor_changed")
            raise CaptureError("import_event_anchor_changed")
        if (
            type(event.importer_name) is not str
            or type(event.provider_name) is not str
            or type(event.retained_exports) is not MappingProxyType
            or type(event.caller_code) is not CodeType
        ):
            self._fail("import_event_anchor_changed")
            raise CaptureError("import_event_anchor_changed")
        original_exports = anchor[2]
        if (
            type(original_exports) is not tuple
            or len(event.retained_exports) != len(original_exports)
            or any(
                type(name) is not str
                or not (observed := _passive_lookup(event.retained_exports, name))[0]
                or observed[1] is not value
                for name, value in original_exports
            )
        ):
            self._fail("import_event_anchor_changed")
            raise CaptureError("import_event_anchor_changed")
        required = {event.importer_name}
        if event.provider_name in self._sources:
            required.add(event.provider_name)
        self.assert_retained(frozenset(required))
        if event.provider_name in self._sources:
            self.completed_binding(event.provider_name, provider_export)
            if event.provider_name not in self._initial_source_names:
                importer = self.completed(event.importer_name)
                if (
                    self._external_source_selector is None
                    or event.route != "builtin_import"
                    or event.caller_code is not importer.code
                    or provider_export not in event.requested_exports
                    or provider_export in event.unresolved_exports
                ):
                    self._fail("import_event_binding_unresolved")
                    raise CaptureError("import_event_binding_unresolved")
        importer_namespace = self._module_namespace(event.importer)
        provider_namespace = self._module_namespace(event.provider)
        if (
            importer_namespace is None
            or provider_namespace is None
            or _passive_lookup(sys.modules, event.importer_name)[1] is not event.importer
            or _passive_lookup(sys.modules, event.provider_name)[1] is not event.provider
        ):
            self._fail("import_event_binding_unresolved")
            raise CaptureError("import_event_binding_unresolved")
        found, retained = _passive_lookup(event.retained_exports, provider_export)
        if not found:
            self._fail("import_event_binding_unresolved")
            raise CaptureError("import_event_binding_unresolved")
        provider_found, current_provider = _passive_lookup(provider_namespace, provider_export)
        if not provider_found or current_provider is not retained:
            self._fail("import_event_binding_changed")
            raise CaptureError("import_event_binding_changed")
        return importer_namespace, retained

    def assert_module_import_binding(
        self, event: ImportEvidence, *, importer_attribute: str
    ) -> None:
        """Recheck an initializer's held alias to the selected module object."""
        if type(importer_attribute) is not str:
            raise CaptureError("consumer_binding_invalid")
        self._check_import_event_anchor(event)
        returned_name = event.provider_name.partition(".")[0]
        self.assert_retained(frozenset({event.importer_name, event.provider_name, returned_name}))
        importer = self.completed(event.importer_name)
        provider = self.completed(event.provider_name)
        returned = self.completed(returned_name)
        if (
            event.route != "builtin_import"
            or event.requested_exports
            or event.unresolved_exports
            or event.caller_code is not importer.code
            or event.importer is not importer.module
            or event.provider is not provider.module
            or event.returned is not returned.module
        ):
            self._fail("import_event_binding_unresolved")
            raise CaptureError("import_event_binding_unresolved")
        if self.completed_binding(event.importer_name, importer_attribute) is not provider.module:
            self._fail("import_event_binding_changed")
            raise CaptureError("import_event_binding_changed")

    def _install_import_hooks(self) -> None:
        original_import = builtins.__import__
        original_import_module = importlib.import_module
        self._prior_import = original_import
        self._prior_import_module = original_import_module

        def observed_import(
            name: str,
            globals: dict[str, object] | None = None,
            locals: dict[str, object] | None = None,
            fromlist: tuple[str, ...] | list[str] | None = (),
            level: int = 0,
        ) -> ModuleType:
            caller = sys._getframe(1)
            if self._phase == "collecting":
                with suppress(CaptureError):
                    self._refresh_meta_path()
            try:
                result = original_import(name, globals, locals, fromlist, level)
            except BaseException:
                if self._phase == "collecting":
                    provider_name = self._absolute_import_name(caller, name, level)
                    self._record_failed_import(caller, provider_name, "builtin_import")
                raise
            if self._phase == "collecting" and not self._same_process():
                self._fail("capture_inherited_across_fork")
            if self._phase == "collecting":
                self._record_import(caller, name, fromlist, level, result, "builtin_import")
            return result

        def observed_import_module(name: str, package: str | None = None) -> ModuleType:
            caller = sys._getframe(1)
            if self._phase == "collecting":
                with suppress(CaptureError):
                    self._refresh_meta_path()
            try:
                result = original_import_module(name, package)
            except BaseException:
                if self._phase == "collecting":
                    provider_name: str | None = None
                    if type(name) is str and not name.startswith("."):
                        provider_name = name
                    elif type(name) is str and type(package) is str:
                        with suppress(ImportError, ValueError):
                            provider_name = importlib.util.resolve_name(name, package)
                    self._record_failed_import(caller, provider_name, "import_module")
                raise
            if self._phase == "collecting" and not self._same_process():
                self._fail("capture_inherited_across_fork")
            if self._phase == "collecting":
                self._record_import_module(caller, result)
            return result

        self._import_hook = observed_import
        self._import_module_hook = observed_import_module
        builtins.__import__ = observed_import
        importlib.import_module = observed_import_module

    def _source_class_reference(
        self,
        cls: type[object],
        *,
        context_module: ModuleType | None,
        visiting: set[int],
        module_class: bool,
    ) -> _SourceBoundClass | None:
        """Retain class structure bound in a selected module namespace.

        This binds owner metadata and method code to selected source. It does
        not prove which class-construction provider produced the class object.
        """

        if module_class and type(cls) is not type:
            return None
        owner_name = type.__getattribute__(cls, "__module__")
        class_name = type.__getattribute__(cls, "__name__")
        qualified_name = type.__getattribute__(cls, "__qualname__")
        fields = type.__getattribute__(cls, "__dict__")
        bases = type.__getattribute__(cls, "__bases__")
        if (
            type(owner_name) is not str
            or type(class_name) is not str
            or type(qualified_name) is not str
            or type(bases) is not tuple
            or owner_name not in self._sources
        ):
            return None
        owner = self._pending.get(owner_name)
        code = self._pending_codes.get(owner_name)
        if owner is None:
            completed = self._completed.get(owner_name)
            if completed is None:
                return None
            owner, code = completed.module, completed.code
        namespace = (
            _raw_module_namespace(owner)
            if owner is context_module
            else self._module_namespace(owner, visiting=visiting)
        )
        if (
            namespace is None
            or type(code) is not CodeType
            or _passive_lookup(sys.modules, owner_name)[1] is not owner
            or _passive_lookup(namespace, class_name)[1] is not cls
        ):
            return None
        functions: list[tuple[object, ...]] = []
        for value in fields.values():
            accessors = _finder_descriptor_functions(value)
            if accessors is None:
                if module_class and not _module_class_plain_value(value):
                    return None
                continue
            for function in accessors:
                if (
                    type(function) is not FunctionType
                    or function.__globals__ is not namespace
                    or not self._code_belongs_to(code, function.__code__)
                    or (module_class and not _module_callable_state_supported(function, cls))
                ):
                    return None
                held = _finder_callable_hold(function)
                if held is None:
                    return None
                functions.append(held)
        return _SourceBoundClass(
            cls,
            owner,
            owner_name,
            class_name,
            qualified_name,
            code,
            bases,
            tuple(fields.items()),
            tuple(functions),
        )

    def _source_class_matches(
        self,
        item: _SourceBoundClass,
        *,
        context_module: ModuleType | None,
        visiting: set[int],
    ) -> bool:
        if type(item) is not _SourceBoundClass:
            return False
        fields = type.__getattribute__(item.cls, "__dict__")
        bases = type.__getattribute__(item.cls, "__bases__")
        owner = self._pending.get(item.owner_name)
        code = self._pending_codes.get(item.owner_name)
        if owner is None:
            completed = self._completed.get(item.owner_name)
            if completed is None:
                return False
            owner, code = completed.module, completed.code
        namespace = (
            _raw_module_namespace(owner)
            if owner is context_module
            else self._module_namespace(owner, visiting=visiting)
        )
        class_name = type.__getattribute__(item.cls, "__name__")
        qualified_name = type.__getattribute__(item.cls, "__qualname__")
        return bool(
            namespace is not None
            and type(class_name) is str
            and class_name == item.class_name
            and type(qualified_name) is str
            and qualified_name == item.qualified_name
            and type(bases) is tuple
            and len(bases) == len(item.bases)
            and all(actual is held for actual, held in zip(bases, item.bases, strict=True))
            and owner is item.owner
            and code is item.source_code
            and _passive_lookup(sys.modules, item.owner_name)[1] is item.owner
            and _passive_lookup(namespace, item.class_name)[1] is item.cls
            and len(fields) == len(item.fields)
            and all(_passive_binding_matches(fields, name, value) for name, value in item.fields)
            and all(_finder_callable_unchanged(held) for held in item.functions)
        )

    def _module_namespace(
        self, module: object, *, visiting: set[int] | None = None
    ) -> dict[str, object] | None:
        """Return a passive namespace for a held module-bound class hierarchy."""

        namespace = _raw_module_namespace(module)
        if namespace is None:
            return None
        found, name = _passive_lookup(namespace, "__name__")
        if not found or type(name) is not str:
            return None
        if type(self._source_owned_module_classes) is not dict:
            return None
        reference = self._source_owned_module_classes.get(name)
        if reference is not None and type(reference) is not _SourceBoundModuleClass:
            return None
        if type(module) is ModuleType:
            return None if reference is not None and reference.module is module else namespace
        if visiting is None:
            visiting = set()
        key = id(module)
        if key in visiting:
            return None
        visiting.add(key)
        try:
            module_type = type(module)
            mro = type.__getattribute__(module_type, "__mro__")
            if reference is None:
                if self._pending.get(name) is not module:
                    return None
                classes: list[_SourceBoundClass] = []
                for cls in mro:
                    if cls is ModuleType:
                        break
                    item = self._source_class_reference(
                        cls,
                        context_module=cast("ModuleType", module),
                        visiting=visiting,
                        module_class=True,
                    )
                    if item is None:
                        return None
                    classes.append(item)
                else:
                    return None
                reference = _SourceBoundModuleClass(
                    cast("ModuleType", module), module_type, mro, tuple(classes)
                )
                self._source_owned_module_classes[name] = reference
            if (
                reference.module is not module
                or reference.module_type is not module_type
                or len(mro) != len(reference.resolution_order)
                or any(a is not b for a, b in zip(mro, reference.resolution_order, strict=True))
                or not all(
                    self._source_class_matches(
                        item, context_module=cast("ModuleType", module), visiting=visiting
                    )
                    for item in reference.classes
                )
            ):
                return None
            return namespace
        finally:
            visiting.remove(key)

    def _source_finder_reference(self, finder: object) -> _SourceOwnedFinder | None:
        """Retain the source-executed resolution path of the actual finder."""

        finder_type = type(finder)
        mro = type.__getattribute__(finder_type, "__mro__")
        if type(mro) is not tuple:
            return None
        dictionary_descriptor = next(
            (
                _passive_lookup(type.__getattribute__(cls, "__dict__"), "__dict__")[1]
                for cls in mro
                if _passive_lookup(type.__getattribute__(cls, "__dict__"), "__dict__")[0]
            ),
            None,
        )
        if type(dictionary_descriptor) is not GetSetDescriptorType:
            return None
        namespace = object.__getattribute__(finder, "__dict__")
        if type(namespace) is not dict or any(type(key) is not str for key in namespace):
            return None
        instance_fields = tuple(namespace.items())
        classes: list[_SourceBoundClass] = []
        for cls in mro:
            fields = type.__getattribute__(cls, "__dict__")
            item = self._source_class_reference(
                cls, context_module=None, visiting=set(), module_class=False
            )
            if item is None:
                return None
            classes.append(item)
            found, descriptor = _passive_lookup(fields, "find_spec")
            if not found:
                continue
            if type(descriptor) not in (FunctionType, classmethod, staticmethod):
                return None
            accessors = _finder_descriptor_functions(descriptor)
            if accessors is None or len(accessors) != 1:
                return None
            method = accessors[0]
            if (
                type(method) is not FunctionType
                or method.__globals__ is not _raw_module_namespace(item.owner)
                or not self._code_belongs_to(item.source_code, method.__code__)
            ):
                return None
            return _SourceOwnedFinder(
                finder,
                finder_type,
                mro,
                tuple(classes),
                method,
                method.__code__,
                namespace,
                instance_fields,
            )
        return None

    def _source_finder_matches(self, reference: _SourceOwnedFinder) -> bool:
        if type(reference.finder) is not reference.finder_type:
            return False
        mro = type.__getattribute__(reference.finder_type, "__mro__")
        if (
            type(mro) is not tuple
            or len(mro) != len(reference.resolution_order)
            or any(
                actual is not held
                for actual, held in zip(mro, reference.resolution_order, strict=True)
            )
            or reference.method.__code__ is not reference.method_code
        ):
            return False
        if not all(
            self._source_class_matches(item, context_module=None, visiting=set())
            for item in reference.classes
        ):
            return False
        namespace = object.__getattribute__(reference.finder, "__dict__")
        return bool(
            namespace is reference.instance_namespace
            and len(namespace) == len(reference.instance_fields)
            and all(
                _passive_binding_matches(namespace, name, value)
                for name, value in reference.instance_fields
            )
        )

    def _refresh_meta_path(self) -> None:
        """Keep the recorder first and retain newly observed source-owned finders.

        This records construction and identity only. A later authority owner must
        still qualify each finder's decision state and any external providers.
        """

        if sys.meta_path is not self._meta_path_object or type(sys.meta_path) is not list:
            self._fail("capture_finder_changed")
            raise CaptureError("capture_finder_changed")
        current = tuple(sys.meta_path)
        if sum(finder is self._finder for finder in current) != 1:
            self._fail("capture_finder_changed")
            raise CaptureError("capture_finder_changed")
        if self._path_finder_descriptor is not None and (
            type.__getattribute__(_PATH_FINDER, "__dict__").get("find_spec")
            is not self._path_finder_descriptor
        ):
            self._fail("capture_path_finder_changed")
            raise CaptureError("capture_path_finder_changed")
        baseline = tuple(
            finder
            for finder in current
            if any(finder is original for original in self._initial_meta_path)
        )
        if len(baseline) != len(self._initial_meta_path) or any(
            actual is not original
            for actual, original in zip(baseline, self._initial_meta_path, strict=True)
        ):
            self._fail("capture_finder_changed")
            raise CaptureError("capture_finder_changed")
        for finder in current:
            if finder is self._finder or any(
                finder is original for original in self._initial_meta_path
            ):
                continue
            reference = self._source_owned_finders.get(id(finder))
            if reference is None:
                reference = self._source_finder_reference(finder)
                if reference is None:
                    self._fail("capture_finder_unqualified")
                    raise CaptureError("capture_finder_unqualified")
                self._source_owned_finders[id(finder)] = reference
            if reference.finder is not finder or not self._source_finder_matches(reference):
                self._fail("capture_finder_state_changed")
                raise CaptureError("capture_finder_state_changed")
        if any(
            sum(finder is reference.finder for finder in current) != 1
            for reference in self._source_owned_finders.values()
        ):
            self._fail("capture_finder_changed")
            raise CaptureError("capture_finder_changed")
        if current[0] is not self._finder:
            sys.meta_path[:] = [
                self._finder,
                *(finder for finder in current if finder is not self._finder),
            ]
        self._admitted_meta_path = tuple(sys.meta_path)

    def _selected_importer(self, caller: FrameType) -> tuple[str, ModuleType] | None:
        namespace = caller.f_globals
        _, name = _passive_lookup(namespace, "__name__")
        if type(name) is not str or name not in self._sources:
            return None
        importer = self._pending.get(name)
        if importer is None:
            completed = self._completed.get(name)
            importer = completed.module if completed is not None else None
        if importer is None or self._module_namespace(importer) is not namespace:
            self._importer_fail(name, "importer_execution_not_recorded")
            return None
        root_code = (
            self._pending_codes.get(name) if name in self._pending else self._completed[name].code
        )
        if root_code is None or not self._code_belongs_to(root_code, caller.f_code):
            self._importer_fail(name, "import_caller_code_unrecorded")
            return None
        return name, importer

    def _code_belongs_to(self, root: CodeType, selected: CodeType) -> bool:
        """Compare actual code identities within the retained compiler tree."""

        key = id(root)
        tree = self._code_trees.get(key)
        if tree is None or tree[0] is not root:
            pending = [root]
            members: list[CodeType] = []
            while pending:
                code = pending.pop()
                members.append(code)
                pending.extend(item for item in code.co_consts if type(item) is CodeType)
            tree = tuple(members)
            self._code_trees[key] = tree
        return any(code is selected for code in tree)

    def _record_import(
        self,
        caller: FrameType,
        requested: str,
        fromlist: tuple[str, ...] | list[str] | None,
        level: int,
        returned: object,
        route: Literal["builtin_import"],
    ) -> None:
        selected = self._selected_importer(caller)
        if selected is None:
            return
        if (
            type(requested) is not str
            or type(level) is not int
            or level < 0
            or (fromlist is not None and type(fromlist) not in (tuple, list))
            or (fromlist is not None and any(type(name) is not str for name in fromlist))
            or self._module_namespace(returned) is None
        ):
            self._importer_fail(selected[0], "import_event_shape_unsupported")
            return
        provider_name = self._absolute_import_name(caller, requested, level)
        if provider_name is None:
            self._importer_fail(selected[0], "import_event_package_unresolved")
            return
        _, provider = _passive_lookup(sys.modules, provider_name)
        if self._module_namespace(provider) is None:
            self._importer_fail(selected[0], "import_event_provider_unresolved")
            return
        self._retain_import_event(
            selected,
            caller.f_code,
            caller.f_lineno,
            provider_name,
            cast("ModuleType", provider),
            cast("ModuleType", returned),
            tuple(fromlist or ()),
            route,
        )

    def _record_import_module(self, caller: FrameType, returned: object) -> None:
        selected = self._selected_importer(caller)
        if selected is None:
            return
        namespace = self._module_namespace(returned)
        if namespace is None:
            self._importer_fail(selected[0], "import_event_provider_unresolved")
            return
        _, provider_name = _passive_lookup(namespace, "__name__")
        if (
            type(provider_name) is not str
            or _passive_lookup(sys.modules, provider_name)[1] is not returned
        ):
            self._importer_fail(selected[0], "import_event_provider_unresolved")
            return
        event = self._retain_import_event(
            selected,
            caller.f_code,
            caller.f_lineno,
            provider_name,
            cast("ModuleType", returned),
            cast("ModuleType", returned),
            (),
            "import_module",
        )
        if event is None:
            return
        # Retain no frame. For delegated resolution the direct parent must be
        # the source-owned getter that requested this precise export.
        frame = caller if caller.f_code.co_name == "__getattr__" else caller.f_back
        if frame is None or frame.f_code.co_name != "__getattr__" or not frame.f_code.co_argcount:
            return
        facade = self._selected_importer(frame)
        if facade is None:
            return
        name = frame.f_locals.get(frame.f_code.co_varnames[0])
        if type(name) is str and self._phase == "collecting":
            self._getter_imports[(id(facade[1]), name)] = (event, frame.f_code)

    def _absolute_import_name(
        self, caller: FrameType, requested: object, level: object
    ) -> str | None:
        if type(requested) is not str or type(level) is not int or level < 0:
            return None
        if not level:
            return requested or None
        _, package = _passive_lookup(caller.f_globals, "__package__")
        if type(package) is not str or not package or level > len(package.split(".")):
            return None
        parent = package.rsplit(".", level - 1)[0]
        return f"{parent}.{requested}" if requested else parent

    def _record_failed_import(
        self,
        caller: FrameType,
        provider_name: str | None,
        route: Literal["builtin_import", "import_module"],
    ) -> None:
        selected = self._selected_importer(caller)
        if selected is None:
            return
        event = FailedImportEvidence(selected[0], selected[1], caller.f_code, provider_name, route)
        fields = (
            event.importer_name,
            event.importer,
            event.caller_code,
            event.provider_name,
            event.route,
        )
        self._failed_event_anchors[id(event)] = (event, fields)
        self._failed_imports.append(event)

    def _retain_import_event(
        self,
        selected: tuple[str, ModuleType],
        caller_code: CodeType,
        caller_line: int,
        provider_name: str,
        provider: ModuleType,
        returned: ModuleType,
        exports: tuple[str, ...],
        route: Literal["builtin_import", "import_module"],
    ) -> ImportEvidence | None:
        namespace = self._module_namespace(provider)
        if namespace is None:
            self._importer_fail(selected[0], "import_event_provider_unresolved")
            return None
        selected_exports: dict[str, object] = {}
        unresolved_names: list[str] = []
        for name in exports:
            found, value = _passive_lookup(namespace, name)
            if name == "*" or not found:
                unresolved_names.append(name)
            else:
                selected_exports[name] = value
        unresolved = tuple(unresolved_names)
        importer_name, importer = selected
        initializer = self._pending_codes.get(importer_name)
        if initializer is None:
            completed = self._completed.get(importer_name)
            if completed is not None:
                initializer = completed.code
        key = None
        if (
            initializer is not None
            and caller_code is not initializer
            and caller_code.co_flags & CO_OPTIMIZED
            and not unresolved
        ):
            # Use only passive scalar values and identities. Issued records
            # keep every object in the key alive until capture closes.
            key = (
                importer_name,
                id(importer),
                id(caller_code),
                caller_line,
                provider_name,
                id(provider),
                id(returned),
                exports,
                tuple((name, id(value)) for name, value in selected_exports.items()),
                route,
            )
        _imp.acquire_lock()
        try:
            # Synchronize publishing with capture close, which stops collection
            # under this lock before dropping its held evidence.
            if self._phase != "collecting":
                return None
            prior = self._local_import_records.get(key, _MISSING) if key is not None else _MISSING
            if prior is not _MISSING:
                if type(prior) is not tuple or len(prior) != 2:
                    self._fail("import_event_anchor_changed")
                    return None
                issued_key, event = prior
                if not _import_observation_key_matches(issued_key, key):
                    self._fail("import_event_anchor_changed")
                    return None
                # The import already succeeded. A damaged observation invalidates
                # its capture without changing the result seen by the importer.
                with suppress(CaptureError):
                    self._check_import_event_anchor(event, observation_key=issued_key)
                    self._import_events.append(event)
                    return event
                return None

            event = ImportEvidence(
                importer_name,
                importer,
                caller_code,
                caller_line,
                provider_name,
                provider,
                returned,
                exports,
                MappingProxyType(selected_exports),
                unresolved,
                route,
            )
            fields = tuple(object.__getattribute__(event, field) for field in _IMPORT_EVENT_FIELDS)
            self._event_anchors[id(event)] = (event, fields, tuple(selected_exports.items()), key)
            if key is not None:
                self._local_import_records[key] = (key, event)
            self._import_events.append(event)
            return event
        finally:
            _imp.release_lock()

    def _selected_path(self, expected: ExpectedSource) -> Path:
        relative = Path(expected.relative_path)
        if relative.is_absolute() or ".." in relative.parts:
            raise ValueError("capture_source_path_invalid")
        selected = self._root / relative
        if not selected.is_relative_to(self._root):
            raise ValueError("capture_source_path_invalid")
        resolved = selected.resolve(strict=True)
        alias = self._external_source_root
        external_root = self._resolved_external_source_root
        if alias is not None and external_root is not None and selected.is_relative_to(alias):
            canonical = external_root / selected.relative_to(alias)
            if canonical.resolve(strict=True) != canonical or resolved != canonical:
                raise ValueError("capture_source_path_invalid")
        elif resolved != selected:
            raise ValueError("capture_source_path_invalid")
        if not resolved.is_file():
            raise ValueError("capture_source_path_invalid")
        return resolved

    def _begin(self, name: str, module: ModuleType, loader: _CapturedSourceLoader) -> None:
        if name in self._pending or name in self._completed:
            self._module_fail(name, "module_reload_not_admitted")
            raise CaptureError("module_reload_not_admitted")
        if (
            self._phase != "collecting"
            or type(module) is not ModuleType
            or _passive_lookup(sys.modules, name)[1] is not module
            or _passive_lookup(module.__dict__, "__loader__")[1] is not loader
        ):
            self._module_fail(name, "module_initialization_invalid")
            raise CaptureError("module_initialization_invalid")
        self._pending[name] = module

    def _bind_initialization_code(self, name: str, module: ModuleType, code: CodeType) -> None:
        if (
            self._phase != "collecting"
            or self._pending.get(name) is not module
            or name in self._pending_codes
            or type(code) is not CodeType
        ):
            raise CaptureError("module_initialization_invalid")
        self._pending_codes[name] = code

    def _complete(
        self,
        name: str,
        module: ModuleType,
        loader: _CapturedSourceLoader,
        source_sha256: str,
        code: CodeType,
        source: bytes,
    ) -> None:
        if (
            self._phase != "collecting"
            or self._pending.get(name) is not module
            or self._pending_codes.get(name) is not code
        ):
            raise CaptureError("module_initialization_invalid")
        namespace = self._module_namespace(module)
        if namespace is None:
            raise CaptureError("module_initialization_invalid")
        _, spec = _passive_lookup(namespace, "__spec__")
        if type(spec) is not importlib.machinery.ModuleSpec:
            raise CaptureError("module_initialization_invalid")
        spec_fields = object.__getattribute__(spec, "__dict__")
        locations = _passive_lookup(spec_fields, "submodule_search_locations")[1]
        if locations is not None and (
            type(locations) is not list or any(type(item) is not str for item in locations)
        ):
            raise CaptureError("module_initialization_invalid")
        search_locations = None if locations is None else tuple(locations)
        package_path = _passive_lookup(namespace, "__path__")[1]
        if locations is None:
            package_search_locations = None
        elif type(package_path) is not list or any(type(item) is not str for item in package_path):
            raise CaptureError("module_initialization_invalid")
        else:
            package_search_locations = tuple(package_path)
        package = name if search_locations is not None else name.rpartition(".")[0]
        selected_origin = _passive_lookup(object.__getattribute__(loader, "__dict__"), "path")[1]
        if type(selected_origin) is not str or Path(selected_origin).resolve(
            strict=True
        ) != self._selected_path(self._sources[name]):
            raise CaptureError("module_initialization_invalid")
        if not self._metadata_matches(
            name,
            module,
            loader,
            spec,
            selected_origin,
            package,
            search_locations,
            package_search_locations,
            locations,
            package_path,
        ):
            raise CaptureError("module_initialization_invalid")
        names = self._exports.get(name, frozenset())
        if name not in self._initial_source_names:
            # A wheel provider is selected during import, after the initial
            # export census. Hold its passive initializer-end namespace so a
            # later import cannot authenticate a replaced provider value.
            names = frozenset(
                key
                for key in namespace
                if type(key) is str and key.isidentifier() and not key.startswith("__")
            )
        values: dict[str, object] = {}
        for export in names:
            found, value = _passive_lookup(namespace, export)
            # A source-derived candidate can be absent in the selected branch.
            # The owner must refuse if an actual required binding is absent.
            if found:
                values[export] = value
        retained = MappingProxyType(values)
        record = ModuleExecution(
            name,
            self._sources[name].relative_path,
            source_sha256,
            code,
            module,
            loader,
            spec,
            selected_origin,
            package,
            search_locations,
            package_search_locations,
            retained,
        )
        fields = tuple(object.__getattribute__(record, field) for field in _EXECUTION_FIELDS)
        self._execution_anchors[name] = (
            record,
            fields,
            tuple(values.items()),
            locations,
            package_path,
        )
        self._completed[name] = record
        if name in self._initial_source_names:
            try:
                self._completed_state_anchors[name] = _completed_module_state(record, self, source)
            except CaptureError as exc:
                self._completed_state_failures[name] = str(exc) or "completed_state_not_established"
        del self._pending[name]
        del self._pending_codes[name]
        self._refresh_meta_path()

    def _metadata_matches(
        self,
        name: str,
        module: ModuleType,
        loader: _CapturedSourceLoader,
        spec: importlib.machinery.ModuleSpec,
        origin: str,
        package: str,
        search_locations: tuple[str, ...] | None,
        package_search_locations: tuple[str, ...] | None,
        original_spec_locations: object,
        original_package_path: object,
    ) -> bool:
        """Inspect exact builtin representations without candidate comparisons."""

        if (
            type(spec) is not importlib.machinery.ModuleSpec
            or type(loader) is not _CapturedSourceLoader
        ):
            return False
        namespace = self._module_namespace(module)
        if namespace is None:
            return False
        spec_fields = object.__getattribute__(spec, "__dict__")
        loader_fields = object.__getattribute__(loader, "__dict__")
        fields = (
            (_passive_lookup(namespace, "__name__")[1], name),
            (_passive_lookup(namespace, "__package__")[1], package),
            (_passive_lookup(namespace, "__file__")[1], origin),
            (_passive_lookup(spec_fields, "name")[1], name),
            (_passive_lookup(spec_fields, "origin")[1], origin),
            (_passive_lookup(loader_fields, "name")[1], name),
            (_passive_lookup(loader_fields, "path")[1], origin),
        )
        if any(type(value) is not str or value != expected for value, expected in fields):
            return False
        if (
            _passive_lookup(sys.modules, name)[1] is not module
            or _passive_lookup(namespace, "__loader__")[1] is not loader
            or _passive_lookup(namespace, "__spec__")[1] is not spec
            or _passive_lookup(spec_fields, "loader")[1] is not loader
            or _passive_lookup(loader_fields, "_capture")[1] is not self
            or _passive_lookup(loader_fields, "_expected")[1] is not self._sources[name]
        ):
            return False
        locations = _passive_lookup(spec_fields, "submodule_search_locations")[1]
        if search_locations is None:
            return locations is None and not _passive_lookup(namespace, "__path__")[0]
        package_path = _passive_lookup(namespace, "__path__")[1]
        return (
            type(locations) is list
            and locations is original_spec_locations
            and all(type(item) is str for item in locations)
            and tuple(locations) == search_locations
            and type(package_path) is list
            and package_path is original_package_path
            and all(type(item) is str for item in package_path)
            and tuple(package_path) == package_search_locations
        )

    def _fail(self, reason: str) -> None:
        self._phase = "failed"
        if self._failure is None:
            self._failure = reason

    def _module_fail(self, name: str, reason: str) -> None:
        self._module_failures.setdefault(name, reason)
        self._pending.pop(name, None)
        self._pending_codes.pop(name, None)

    def _importer_fail(self, name: str, reason: str) -> None:
        self._importer_failures.setdefault(name, []).append(reason)

    def _same_process(self) -> bool:
        return _GETPID() == self._process_id

    def _require_same_process(self) -> None:
        if not self._same_process():
            self._fail("capture_inherited_across_fork")
            raise CaptureError("capture_inherited_across_fork")
