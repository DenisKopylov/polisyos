"""Decorated source routes use the existing loaded-callable proof."""

from __future__ import annotations

import ast
import builtins
import functools
import hashlib
import importlib.util
import json
import re
import subprocess
import sys
import types
import typing
from contextlib import nullcontext
from dataclasses import FrozenInstanceError, fields, replace
from datetime import UTC, datetime
from functools import wraps
from itertools import pairwise
from pathlib import Path

import pytest
from defusedxml import ElementTree

from polisyos.runtime.quality import confidence_ledger as ledger

_SOURCE = """from __future__ import annotations
from contextlib import contextmanager
from copy import deepcopy
from functools import lru_cache, wraps

SOURCE_VALUE = 4

@contextmanager
def scoped(value=4):
    yield value

@contextmanager
def other_scope(value=4):
    yield value + 7

@contextmanager
def global_scope():
    yield SOURCE_VALUE

@contextmanager
def builtin_scope():
    yield next(iter((4,)))

@lru_cache(maxsize=2, typed=True)
def cached(value=3):
    return value * 2

def local_decorator(offset=1):
    def decorate(method):
        @wraps(method)
        def wrapped(*args, **kwargs):
            if offset == -1:
                raise ValueError("invalid offset")
            return method(*args, **kwargs) + offset
        return wrapped
    return decorate

@local_decorator(offset=1)
def local(value=5):
    return value + 1

@deepcopy
def unsupported_identity(value=9):
    return value
"""


@pytest.fixture
def decorated_case(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    return _load_decorated_case(tmp_path, monkeypatch, _SOURCE)


def _load_decorated_case(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, source: str):
    root = tmp_path / "engine"
    package = root / "src" / "polisyos"
    package.mkdir(parents=True)
    (package / "__init__.py").write_text("", encoding="utf-8")
    return root, _load_fixture_module(
        root, monkeypatch, "polisyos.decorated_source_fixture", source
    )


def _load_fixture_module(
    root: Path,
    monkeypatch: pytest.MonkeyPatch,
    name: str,
    source: str,
    *,
    path: Path | None = None,
):
    path = path or root / "src" / "polisyos" / (name.rpartition(".")[2] + ".py")
    path.write_text(source, encoding="utf-8")
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, name, module)
    spec.loader.exec_module(module)
    return module


def _load_fixture_package(
    root: Path,
    monkeypatch: pytest.MonkeyPatch,
    name: str,
    path: Path,
):
    spec = importlib.util.spec_from_file_location(
        name,
        path,
        submodule_search_locations=[str(path.parent)],
    )
    assert spec is not None and spec.loader is not None
    package = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, name, package)
    parent_name, _, child_name = name.rpartition(".")
    if parent_name in sys.modules:
        monkeypatch.setattr(sys.modules[parent_name], child_name, package, raising=False)
    spec.loader.exec_module(package)
    return package


def _route(root: Path, module: types.ModuleType, name: str):
    return ledger._source_module_direct_binding_route(
        root,
        module.__name__,
        name,
        directory_entries={},
        source_index=ledger._AuthorityImportClosureSourceIndex({}, {}),
        visited=frozenset(),
    )


def _int_enum_dataclass_source() -> str:
    return (
        "from __future__ import annotations\n"
        "from dataclasses import dataclass\n"
        "from enum import IntEnum\n\n"
        "class QualityTier(IntEnum):\n"
        "    UNVERIFIED = 0\n"
        "    VERIFIED = 1\n\n"
        "@dataclass(frozen=True, slots=True)\n"
        "class FetchRequest:\n"
        "    min_quality_tier: QualityTier = QualityTier.UNVERIFIED\n"
    )


def test_actual_fetch_request_source_route_supports_its_int_enum_default():
    from polisyos.ir import connectors

    request = connectors.FetchRequest(dataset_id="source-binding-probe")
    assert request.min_quality_tier is connectors.QualityTier.UNVERIFIED
    assert _route(ledger._loaded_policy_engine_root(), connectors, "FetchRequest") == (
        "symbol",
        "polisyos.ir.connectors",
        "FetchRequest",
    )


def test_string_enum_dataclass_route_keeps_alias_defaults_supported(tmp_path, monkeypatch):
    source = (
        "from __future__ import annotations\n"
        "from dataclasses import dataclass\n"
        "from enum import Enum\n\n"
        "class Kind(str, Enum):\n"
        "    CANONICAL = 'same'\n"
        "    ALIAS = 'same'\n\n"
        "@dataclass(frozen=True, slots=True)\n"
        "class Request:\n"
        "    kind: Kind = Kind.ALIAS\n"
    )
    root, module = _load_decorated_case(tmp_path, monkeypatch, source)
    assert module.Request().kind is module.Kind.CANONICAL
    assert _route(root, module, "Request") == ("symbol", module.__name__, "Request")


def test_int_enum_dataclass_route_rejects_source_member_value_drift(tmp_path, monkeypatch):
    root, module = _load_decorated_case(tmp_path, monkeypatch, _int_enum_dataclass_source())
    assert _route(root, module, "FetchRequest") == (
        "symbol",
        module.__name__,
        "FetchRequest",
    )
    source_path = Path(module.__file__)
    source_path.write_text(
        _int_enum_dataclass_source().replace("UNVERIFIED = 0", "UNVERIFIED = 2"),
        encoding="utf-8",
    )
    with pytest.raises(
        ledger.ConfidenceLedgerError,
        match="decorated direct source binding is unresolved",
    ):
        _route(root, module, "FetchRequest")


def test_int_enum_dataclass_route_rejects_bool_member_literal(tmp_path, monkeypatch):
    source = _int_enum_dataclass_source().replace("UNVERIFIED = 0", "UNVERIFIED = True")
    root, module = _load_decorated_case(tmp_path, monkeypatch, source)
    with pytest.raises(
        ledger.ConfidenceLedgerError,
        match="decorated direct source binding is unresolved",
    ):
        _route(root, module, "FetchRequest")


def test_int_enum_dataclass_route_rejects_foreign_live_enum_binding(tmp_path, monkeypatch):
    root, module = _load_decorated_case(tmp_path, monkeypatch, _int_enum_dataclass_source())
    foreign_source = (
        "from enum import IntEnum\n\n"
        "class QualityTier(IntEnum):\n"
        "    UNVERIFIED = 0\n"
        "    VERIFIED = 1\n"
    )
    foreign = _load_fixture_module(
        root,
        monkeypatch,
        "polisyos.foreign_quality_tier",
        foreign_source,
    )
    monkeypatch.setattr(module, "QualityTier", foreign.QualityTier)
    with pytest.raises(
        ledger.ConfidenceLedgerError,
        match="decorated direct source binding is unresolved",
    ):
        _route(root, module, "FetchRequest")


def test_int_enum_dataclass_route_rejects_spoofed_origin_with_changed_integer_behavior(
    tmp_path, monkeypatch
):
    root, module = _load_decorated_case(tmp_path, monkeypatch, _int_enum_dataclass_source())
    altered_source = _int_enum_dataclass_source().replace(
        "class QualityTier(IntEnum):\n",
        "class QualityTier(IntEnum):\n    def __int__(self):\n        return 99\n",
    )
    foreign = _load_fixture_module(
        root,
        monkeypatch,
        "polisyos.foreign_quality_tier_with_int_override",
        altered_source.split("@dataclass", 1)[0],
    )
    type.__setattr__(foreign.QualityTier, "__module__", module.__name__)
    type.__setattr__(foreign.QualityTier, "__qualname__", "QualityTier")
    monkeypatch.setattr(module, "QualityTier", foreign.QualityTier)
    with pytest.raises(
        ledger.ConfidenceLedgerError,
        match="decorated direct source binding is unresolved",
    ):
        _route(root, module, "FetchRequest")


def _with_captured_builtins(function: types.FunctionType, changed: dict[str, object]):
    namespace = function.__globals__
    original = namespace["__builtins__"]
    try:
        namespace["__builtins__"] = {**vars(builtins), **changed}
        clone = types.FunctionType(
            function.__code__,
            namespace,
            function.__name__,
            function.__defaults__,
            function.__closure__,
        )
    finally:
        namespace["__builtins__"] = original
    clone.__module__ = function.__module__
    clone.__qualname__ = function.__qualname__
    clone.__kwdefaults__ = function.__kwdefaults__
    clone.__dict__.update(function.__dict__)
    return clone


def _ordering_source(root="__lt__", *, preserved_method=False):
    operator = {"__lt__": "<", "__le__": "<=", "__gt__": ">", "__ge__": ">="}[root]
    preserved = (
        "    def __le__(self, other):\n        return self.value <= other.value\n"
        if preserved_method
        else ""
    )
    return (
        "from __future__ import annotations\n"
        "from dataclasses import dataclass\n"
        "from functools import total_ordering as ordered\n\n"
        "@ordered\n@dataclass(frozen=True, slots=True)\nclass Ranked:\n"
        "    value: int\n"
        f"    def {root}(self, other: object) -> bool:\n"
        "        if not isinstance(other, Ranked):\n            return NotImplemented\n"
        f"        return self.value {operator} other.value\n"
        f"{preserved}"
    )


@pytest.mark.parametrize("root_name", ["__lt__", "__le__", "__gt__", "__ge__"])
def test_total_ordering_dataclass_source_reaches_real_comparison_consumer(
    tmp_path, monkeypatch, root_name
):
    root, module = _load_decorated_case(tmp_path, monkeypatch, _ordering_source(root_name))
    before = dict(vars(module.Ranked))
    provider_names = {
        name: value.__name__
        for name, value in vars(functools).items()
        if (
            type(value) is types.FunctionType
            and name.endswith(("_from_lt", "_from_le", "_from_gt", "_from_ge"))
        )
    }
    assert _route(root, module, "Ranked") == ("symbol", module.__name__, "Ranked")
    consumer = _load_fixture_module(
        root,
        monkeypatch,
        "polisyos.ordering_consumer",
        f"from {module.__name__} import Ranked\n"
        "def compare(left, right):\n"
        "    a, b = Ranked(left), Ranked(right)\n"
        "    return a < b, a <= b, a > b, a >= b\n",
    )
    closure = tuple(
        (owner.__name__, Path(owner.__file__).relative_to(root).as_posix())
        for owner in (module, consumer)
    )
    ledger._source_facade_runtime_projection(root, closure)
    assert consumer.compare(1, 2) == (True, True, False, False)
    assert consumer.compare(2, 2) == (False, True, False, True)
    assert consumer.compare(3, 2) == (False, False, True, True)
    assert vars(module.Ranked) == before
    assert provider_names == {name: vars(functools)[name].__name__ for name in provider_names}


def test_total_ordering_preserves_source_declared_comparison(tmp_path, monkeypatch):
    root, module = _load_decorated_case(
        tmp_path, monkeypatch, _ordering_source("__gt__", preserved_method=True)
    )
    preserved = vars(module.Ranked)["__le__"]
    assert preserved.__module__ == module.__name__
    assert _route(root, module, "Ranked") == ("symbol", module.__name__, "Ranked")
    assert vars(module.Ranked)["__le__"] is preserved
    assert module.Ranked(1) <= module.Ranked(2)


def test_actual_semver_total_ordering_has_source_bound_release_prerelease_and_build():
    from polisyos.core.components import ids

    assert _route(ledger._loaded_policy_engine_root(), ids, "SemVer") == (
        "symbol",
        ids.__name__,
        "SemVer",
    )
    versions = ["1.0.0-alpha", "1.0.0-alpha.2", "1.0.0-alpha.10", "1.0.0", "1.0.1"]
    parsed = [ids.SemVer.parse(value) for value in versions]
    scrambled = list(reversed(parsed))
    assert [str(value) for value in sorted(scrambled)] == versions
    for left, right in pairwise(parsed):
        assert left < right and left <= right and right > left and right >= left
    first, second = ids.SemVer.parse("1.0.0+one"), ids.SemVer.parse("1.0.0+two")
    assert first != second and not first < second and not second < first
    assert first.without_build() == second.without_build() == ids.SemVer.parse("1.0.0")
    profile = ledger._total_ordering_provider_projection()
    assert profile["scope"] == "source_checked_expected_dataclass_transform_only"
    assert profile["actual_class_execution_and_constructor_loader_history"] == "not_established"


@pytest.mark.parametrize("mutation", ["delete", "remove", "replace"])
def test_total_ordering_rechecks_generated_method_after_prior_pass(tmp_path, monkeypatch, mutation):
    root, module = _load_decorated_case(tmp_path, monkeypatch, _ordering_source())
    assert _route(root, module, "Ranked") == ("symbol", module.__name__, "Ranked")
    if mutation == "delete":
        monkeypatch.delattr(module.Ranked, "__ge__")
        # Reflected __le__ preserves this one comparison, but the source-owned
        # complete transform must still reject the missing generated member.
        assert module.Ranked(2) >= module.Ranked(1)
    elif mutation == "remove":
        # Deletion permits the reflected __le__ fallback; an absent callable
        # behind the retained slot distinguishes removal of this operation.
        monkeypatch.setattr(module.Ranked, "__ge__", None)
        with pytest.raises(TypeError):
            _ = module.Ranked(2) >= module.Ranked(1)
    else:
        original = vars(module.Ranked)["__gt__"]
        replacement = types.FunctionType(
            (lambda self, other: True).__code__, original.__globals__, original.__name__
        )
        replacement.__module__ = original.__module__
        replacement.__qualname__ = original.__qualname__
        replacement.__doc__ = original.__doc__
        monkeypatch.setattr(module.Ranked, "__gt__", replacement)
        assert module.Ranked(1) > module.Ranked(2)
    with pytest.raises(ledger.ConfidenceLedgerError, match="decorated direct source binding"):
        _route(root, module, "Ranked")


@pytest.mark.parametrize(
    "target",
    [
        "factory_code",
        "factory_default",
        "helper_code",
        "helper_globals",
        "helper_closure",
        "annotations",
    ],
)
def test_total_ordering_provider_refuses_corrupt_function_without_executing_it(monkeypatch, target):
    observed = []

    def forbidden(*args, **kwargs):
        observed.append("called")
        raise AssertionError("unverified provider must not execute")

    if target == "factory_code":
        monkeypatch.setattr(functools.total_ordering, "__code__", (lambda cls: cls).__code__)
    elif target == "factory_default":
        monkeypatch.setattr(functools.total_ordering, "__defaults__", (1,))
    elif target == "helper_code":
        monkeypatch.setattr(functools._gt_from_lt, "__code__", (lambda self, other: True).__code__)
    elif target == "annotations":
        monkeypatch.setattr(functools._gt_from_lt, "__annotate__", forbidden)
    else:
        original = functools._gt_from_lt
        if target == "helper_closure":
            captured = observed

            def wrong(self, other):
                captured.append("called")
                return True

            replacement = wrong
        else:
            replacement = types.FunctionType(original.__code__, dict(original.__globals__))
        replacement.__name__ = original.__name__
        replacement.__qualname__ = original.__qualname__
        replacement.__module__ = original.__module__
        monkeypatch.setattr(functools, "_gt_from_lt", replacement)
    assert ledger._total_ordering_source_provider() is None
    assert observed == []


@pytest.mark.parametrize("mutation", ["root", "row", "function", "list_subclass", "hostile_key"])
def test_total_ordering_provider_reconciles_complete_conversion_table(monkeypatch, mutation):
    observed = []
    table = {key: list(rows) for key, rows in functools._convert.items()}
    if mutation == "root":
        del table["__lt__"]
    elif mutation == "row":
        table["__lt__"][0] = ("__ge__", functools._gt_from_lt)
    elif mutation == "function":
        table["__lt__"][0] = ("__gt__", functools._gt_from_ge)
    elif mutation == "list_subclass":

        class UnknownList(list):
            def __iter__(self):
                observed.append("iter")
                raise AssertionError("unknown sequence protocol must not run")

        table["__lt__"] = UnknownList(table["__lt__"])
    else:

        class UnknownKey:
            def __hash__(self):
                observed.append("hash")
                return 123

        table[UnknownKey()] = []
        observed.clear()
    monkeypatch.setattr(functools, "_convert", table)
    assert ledger._total_ordering_source_provider() is None
    assert observed == []


@pytest.mark.parametrize("name", ["getattr", "max", "setattr", "type", "NotImplemented"])
def test_total_ordering_provider_refuses_shadowed_consumed_global(monkeypatch, name):
    observed = []

    def forbidden(*args, **kwargs):
        observed.append("called")
        raise AssertionError("unverified global must not execute")

    monkeypatch.setitem(vars(functools), name, forbidden)
    assert ledger._total_ordering_source_provider() is None
    assert observed == []


def test_total_ordering_refuses_coherent_effectful_provider_source_before_replay(
    tmp_path, monkeypatch
):
    root, module = _load_decorated_case(tmp_path, monkeypatch, _ordering_source())
    provider_path = Path(functools.__file__).resolve()
    original_read = Path.read_bytes
    source = original_read(provider_path)
    effect = tmp_path / "must-not-be-created"
    poisoned = source.replace(
        b"def total_ordering(cls):\n",
        f"def total_ordering(cls):\n    open({str(effect)!r}, 'w').close()\n".encode(),
        1,
    )
    assert poisoned != source
    code = next(
        item
        for item in ledger._python_provider_source_code_objects(poisoned, str(provider_path))
        if item.co_qualname == "total_ordering"
    )
    # The source and live function agree, and open is a real builtin. Neither
    # is sufficient authorization for the verifier to execute the new effect.
    monkeypatch.setattr(functools.total_ordering, "__code__", code)
    monkeypatch.setattr(
        Path, "read_bytes", lambda self: poisoned if self == provider_path else original_read(self)
    )
    assert ledger._total_ordering_source_provider() is None
    with pytest.raises(ledger.ConfidenceLedgerError, match="decorated direct source binding"):
        _route(root, module, "Ranked")
    assert not effect.exists()


@pytest.mark.parametrize(
    "field",
    [
        "__doc__",
        "__annotations__",
        "__dict__",
        "__type_params__",
        "__name__",
        "__qualname__",
        "__module__",
    ],
)
def test_total_ordering_refuses_hostile_function_metadata_without_callbacks(
    tmp_path, monkeypatch, field
):
    root, module = _load_decorated_case(tmp_path, monkeypatch, _ordering_source())
    observed = []

    class UnknownDoc:
        def __ne__(self, other):
            observed.append("compare")
            raise AssertionError("untrusted metadata comparison must not run")

    class UnknownDict(dict):
        def __bool__(self):
            observed.append("bool")
            raise AssertionError("untrusted metadata truthiness must not run")

    class UnknownTuple(tuple):
        def __bool__(self):
            observed.append("bool")
            raise AssertionError("untrusted metadata truthiness must not run")

    class UnknownString(str):
        def __hash__(self):
            observed.append("hash")
            raise AssertionError("untrusted metadata hash must not run")

        def __eq__(self, other):
            observed.append("compare")
            raise AssertionError("untrusted metadata comparison must not run")

    if field in {"__name__", "__qualname__", "__module__"}:
        replacement = UnknownString(getattr(functools._gt_from_lt, field))
    elif field == "__doc__":
        replacement = UnknownDoc()
    elif field == "__type_params__":
        replacement = UnknownTuple()
    else:
        replacement = UnknownDict()
    monkeypatch.setattr(functools._gt_from_lt, field, replacement)
    assert ledger._total_ordering_source_provider() is None
    with pytest.raises(ledger.ConfidenceLedgerError, match="decorated direct source binding"):
        _route(root, module, "Ranked")
    assert observed == []


def test_total_ordering_source_factory_alias_is_not_authority(tmp_path, monkeypatch):
    root, module = _load_decorated_case(tmp_path, monkeypatch, _ordering_source())
    observed = []

    def unknown_factory(cls):
        observed.append("called")
        return cls

    monkeypatch.setattr(module, "ordered", unknown_factory)
    with pytest.raises(ledger.ConfidenceLedgerError, match="decorated direct source binding"):
        _route(root, module, "Ranked")
    assert observed == []


@pytest.mark.parametrize("alias", ["FunctionType", "ModuleType", "CodeType"])
def test_total_ordering_refuses_counterfeit_native_type_alias_before_metadata(monkeypatch, alias):
    observed = []

    class UnknownFunction:
        def __getattribute__(self, name):
            observed.append(name)
            raise AssertionError("counterfeit function metadata must not be read")

    with monkeypatch.context() as changed:
        changed.setattr(types, alias, UnknownFunction)
        # pytest's setattr helper itself introspects replacement values. Use
        # native dictionary storage so only the verifier observes this object.
        changed.setitem(vars(functools), "_gt_from_lt", UnknownFunction())
        assert ledger._total_ordering_source_provider() is None
    assert observed == []


@pytest.mark.parametrize("alias", ["FunctionType", "ModuleType", "CodeType"])
def test_total_ordering_missing_native_type_alias_does_not_call_module_getattr(monkeypatch, alias):
    observed = []

    def forbidden(name):
        observed.append(name)
        raise AssertionError("unknown module getter must not run")

    with monkeypatch.context() as changed:
        changed.delitem(vars(types), alias)
        changed.setitem(vars(types), "__getattr__", forbidden)
        assert ledger._total_ordering_source_provider() is None
    assert observed == []


@pytest.mark.parametrize("alias", ["MappingProxyType", "GetSetDescriptorType"])
def test_total_ordering_uses_intrinsic_passive_storage_when_unneeded_alias_is_missing(
    monkeypatch, alias
):
    observed = []

    def forbidden(name):
        observed.append(name)
        raise AssertionError("unused module getter must not run")

    with monkeypatch.context() as changed:
        changed.delitem(vars(types), alias)
        changed.setitem(vars(types), "__getattr__", forbidden)
        assert ledger._total_ordering_source_provider() is not None
    assert observed == []


@pytest.mark.parametrize("target", ["spec_dictionary", "spec_getter", "loader_getter"])
def test_total_ordering_storage_intake_rejects_unknown_protocols(monkeypatch, target):
    observed = []

    class UnknownDict(dict):
        def __len__(self):
            observed.append("len")
            raise AssertionError("untrusted metadata mapping must not run")

    class UnknownStorage:
        @property
        def __dict__(self):
            observed.append("dict")
            raise AssertionError("untrusted storage getter must not run")

    with monkeypatch.context() as changed:
        if target == "spec_dictionary":
            changed.setattr(functools.__spec__, "__dict__", UnknownDict(vars(functools.__spec__)))
        elif target == "spec_getter":
            changed.setattr(ledger, "ModuleSpec", UnknownStorage)
            changed.setattr(functools, "__spec__", UnknownStorage())
        else:
            changed.setattr(ledger, "SourceFileLoader", UnknownStorage)
            changed.setattr(functools.__spec__, "loader", UnknownStorage())
        assert ledger._total_ordering_source_provider() is None
    assert observed == []


@pytest.mark.parametrize(
    "target", ["types", "provider", "spec", "loader", "class", "origin", "source"]
)
def test_total_ordering_intake_rejects_oversized_metadata_before_unbounded_work(
    monkeypatch, target
):
    with monkeypatch.context() as changed:
        if target in {"types", "provider", "spec", "loader"}:
            namespace = {
                "types": vars(types),
                "provider": vars(functools),
                "spec": vars(functools.__spec__),
                "loader": vars(functools.__spec__.loader),
            }[target]
            for index in range(10001):
                changed.setitem(namespace, f"_extra_{index}", None)
        elif target == "class":
            unknown = type("Oversized", (), {f"_extra_{index}": None for index in range(10001)})
            changed.setattr(ledger, "ModuleSpec", unknown)
            changed.setattr(functools, "__spec__", unknown())
        elif target == "origin":
            changed.setattr(functools, "__file__", "x" * (1024**2 + 1))
        else:
            original = Path.read_bytes
            path = Path(functools.__file__).resolve()
            changed.setattr(
                Path,
                "read_bytes",
                lambda self: b"#" * (1024**2 + 1) if self == path else original(self),
            )
        assert ledger._total_ordering_source_provider() is None


def _hostile_code_constant(kind, observed):
    class UnknownTuple(tuple):
        def __iter__(self):
            observed.append("iter")
            raise AssertionError("untrusted constant iteration must not run")

    class UnknownFloat(float):
        def hex(self):
            observed.append("hex")
            raise AssertionError("untrusted constant conversion must not run")

    class UnknownComplex(complex):
        @property
        def real(self):
            observed.append("real")
            raise AssertionError("untrusted constant descriptor must not run")

    class UnknownString(str):
        def __eq__(self, other):
            observed.append("compare")
            raise AssertionError("untrusted constant comparison must not run")

    class UnknownBytes(bytes):
        def __len__(self):
            observed.append("len")
            raise AssertionError("untrusted constant size must not run")

    class UnknownMeta(type):
        def __getattribute__(cls, name):
            observed.append(name)
            raise AssertionError("untrusted constant class lookup must not run")

    class Unknown(metaclass=UnknownMeta):
        pass

    values = {
        "tuple": UnknownTuple((1, 2)),
        "float": UnknownFloat(1.0),
        "complex": UnknownComplex(1.0),
        "string": UnknownString("value"),
        "bytes": UnknownBytes(b"value"),
        "unknown": Unknown(),
        "slice_member": slice(Unknown()),
    }
    return values[kind]


@pytest.mark.parametrize(
    "kind", ["tuple", "float", "complex", "string", "bytes", "unknown", "slice_member"]
)
def test_code_normalizer_rejects_non_native_constants_without_callbacks(kind):
    observed = []
    value = _hostile_code_constant(kind, observed)
    with pytest.raises(ledger.ConfidenceLedgerError, match="canonical_loaded_runtime_mismatch"):
        ledger._normalize_code_constant(value)
    assert observed == []


@pytest.mark.parametrize(
    "kind", ["tuple", "float", "complex", "unknown", "outer_tuple", "code_name", "code_qualname"]
)
def test_total_ordering_route_refuses_corrupt_native_code_fields_without_callbacks(
    tmp_path, monkeypatch, kind
):
    root, module = _load_decorated_case(tmp_path, monkeypatch, _ordering_source())
    observed = []
    code = functools._gt_from_lt.__code__
    if kind == "outer_tuple":
        replacement = code.replace(
            co_consts=type(_hostile_code_constant("tuple", observed))(code.co_consts)
        )
    elif kind in {"code_name", "code_qualname"}:
        field = "co_name" if kind == "code_name" else "co_qualname"
        replacement = code.replace(**{field: _hostile_code_constant("string", observed)})
    else:
        replacement = code.replace(
            co_consts=(*code.co_consts, _hostile_code_constant(kind, observed))
        )
    monkeypatch.setattr(functools._gt_from_lt, "__code__", replacement)
    assert ledger._total_ordering_source_provider() is None
    with pytest.raises(ledger.ConfidenceLedgerError, match="decorated direct source binding"):
        _route(root, module, "Ranked")
    assert observed == []


@pytest.mark.parametrize(
    "shape", ["tuple_dag", "code_dag", "string_bytes", "integer_bytes", "depth"]
)
def test_total_ordering_code_work_is_bounded_before_comparison(tmp_path, monkeypatch, shape):
    root, module = _load_decorated_case(tmp_path, monkeypatch, _ordering_source())
    code = functools._gt_from_lt.__code__
    if shape == "tuple_dag":
        value = (None,)
        for _level in range(17):
            value = (value, value)
    elif shape == "code_dag":
        value = code
        for _level in range(17):
            value = code.replace(co_consts=(value, value))
    elif shape == "string_bytes":
        value = "x" * (1024**2 // 4 + 1)
    elif shape == "integer_bytes":
        value = 1 << (8 * 1024**2)
    else:
        value = None
        for _level in range(41):
            value = (value,)
    replacement = code.replace(co_consts=(*code.co_consts, value))
    monkeypatch.setattr(functools._gt_from_lt, "__code__", replacement)
    with pytest.raises(ledger.ConfidenceLedgerError, match="work budget exhausted"):
        ledger._normalize_code_object(replacement, work_budget=[10000, 1024**2])
    assert ledger._total_ordering_source_provider() is None
    with pytest.raises(ledger.ConfidenceLedgerError, match="decorated direct source binding"):
        _route(root, module, "Ranked")


def test_code_work_budget_counts_every_occurrence_and_keeps_unbounded_callers():
    assert ledger._normalize_code_constant((1, 2), work_budget=[3, 1024]) == {"tuple": [1, 2]}
    with pytest.raises(ledger.ConfidenceLedgerError, match="work budget exhausted"):
        ledger._normalize_code_constant((1, 2), work_budget=[2, 1024])
    values = tuple(range(10001))
    assert len(ledger._normalize_code_constant(values)["tuple"]) == len(values)
    with pytest.raises(ledger.ConfidenceLedgerError, match="work budget exhausted"):
        ledger._normalize_code_constant(values, work_budget=[10000, 1024**2])


def test_code_work_budget_counts_empty_metadata_names_before_traversal():
    source = (lambda: None).__code__
    code = source.replace(co_names=("",) * 3)
    # One code node + three name occurrences + its one None constant.
    assert ledger._normalize_code_object(code, work_budget=[5, 1024**2])["names"] == ["", "", ""]
    with pytest.raises(ledger.ConfidenceLedgerError, match="work budget exhausted"):
        ledger._normalize_code_object(code, work_budget=[4, 1024**2])
    huge = source.replace(co_names=("",) * 100001)
    with pytest.raises(ledger.ConfidenceLedgerError, match="work budget exhausted"):
        ledger._normalize_code_object(huge, work_budget=[10000, 1024**2])


@pytest.mark.parametrize("method", ["__lt__", "__init__", "__eq__"])
def test_total_ordering_rejects_unknown_source_and_generated_annotation_thunks(
    tmp_path, monkeypatch, method
):
    root, module = _load_decorated_case(tmp_path, monkeypatch, _ordering_source())
    observed = []

    def forbidden(*args, **kwargs):
        observed.append("annotate")
        raise AssertionError("unverified annotation thunk must not execute")

    monkeypatch.setattr(vars(module.Ranked)[method], "__annotate__", forbidden)
    with pytest.raises(ledger.ConfidenceLedgerError, match="decorated direct source binding"):
        _route(root, module, "Ranked")
    assert observed == []


@pytest.mark.parametrize(
    "target",
    ["defaults", "kwdefaults", "annotation_keys", "dict", "module", "name", "qualname", "doc"],
)
def test_total_ordering_source_method_metadata_rejects_unknown_protocols(
    tmp_path, monkeypatch, target
):
    source = _ordering_source().replace(
        "other: object) -> bool", "other: object, *, permitted: bool = True) -> bool"
    )
    root, module = _load_decorated_case(tmp_path, monkeypatch, source)
    function = vars(module.Ranked)["__lt__"]
    observed = []

    class UnknownTuple(tuple):
        def __bool__(self):
            observed.append("bool")
            raise AssertionError("unknown defaults truthiness must not run")

    class UnknownDict(dict):
        def __bool__(self):
            observed.append("bool")
            raise AssertionError("unknown function dictionary truthiness must not run")

    class UnknownKey:
        def __hash__(self):
            observed.append("hash")
            return hash("permitted")

    class UnknownString(str):
        def __eq__(self, other):
            observed.append("compare")
            raise AssertionError("unknown function metadata comparison must not run")

    if target == "defaults":
        monkeypatch.setattr(function, "__defaults__", UnknownTuple())
    elif target == "kwdefaults":
        replacement = {UnknownKey(): True}
        observed.clear()
        monkeypatch.setattr(function, "__kwdefaults__", replacement)
    elif target == "annotation_keys":
        replacement = {UnknownKey(): "object", "permitted": "bool", "return": "bool"}
        observed.clear()
        monkeypatch.setattr(function, "__annotations__", replacement)
    elif target == "dict":
        monkeypatch.setattr(function, "__dict__", UnknownDict())
    else:
        field = f"__{target}__"
        monkeypatch.setattr(function, field, UnknownString(getattr(function, field) or ""))
    with pytest.raises(ledger.ConfidenceLedgerError, match="decorated direct source binding"):
        _route(root, module, "Ranked")
    assert observed == []


@pytest.mark.parametrize("mutation", ["reversed", "extra", "metaclass"])
def test_total_ordering_profile_refuses_unknown_transform_chains(tmp_path, monkeypatch, mutation):
    source = _ordering_source()
    if mutation == "reversed":
        source = source.replace(
            "@ordered\n@dataclass(frozen=True, slots=True)",
            "@dataclass(frozen=True, slots=True)\n@ordered",
        )
    elif mutation == "extra":
        source = source.replace("@ordered\n", "@ordered\n@ordered\n")
    else:
        source = source.replace("class Ranked:", "class Ranked(metaclass=type):")
    root, module = _load_decorated_case(tmp_path, monkeypatch, source)
    with pytest.raises(ledger.ConfidenceLedgerError, match="decorated direct source binding"):
        _route(root, module, "Ranked")


def test_actual_core_export_contextmanager_has_verified_source_route() -> None:
    """The real Core resource owner is selected without invoking an export effect."""
    from polisyos.core.artifacts import _export_admission as provider

    assert _route(ledger._loaded_policy_engine_root(), provider, "_export_target_admission") == (
        "symbol",
        provider.__name__,
        "_export_target_admission",
    )


def test_actual_core_fieldless_canon_dataclass_retains_source_owned_base() -> None:
    from polisyos.core.canon import canon_json

    assert canon_json.to_canonical_bytes({"b": 1, "a": 2}) == b'{"a":2,"b":1}'
    assert _route(ledger._loaded_policy_engine_root(), canon_json, "CanonSpec") == (
        "symbol",
        canon_json.__name__,
        "CanonSpec",
    )


def test_literal_dataclass_values_read_actual_epoch_constructor_defaults(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Check the same literal argument profile with omitted native defaults."""
    from polisyos.core.contracts import epoch

    spec = epoch._EXTERNAL_STATEMENT_CANON
    constructor = epoch.CanonSpec
    tree = ast.parse(Path(epoch.__file__).read_bytes())
    [(_, declaration, _)] = ledger._module_scope_direct_binding_sites(
        tree, "_EXTERNAL_STATEMENT_CANON"
    )
    assert isinstance(declaration, ast.Assign) and isinstance(declaration.value, ast.Call)
    assert len(declaration.value.keywords) == 2
    assert ledger._source_literal_dataclass_value_matches(declaration.value, spec, constructor)
    storage = ledger._source_native_instance_namespace(spec, constructor)
    assert storage is not None
    with monkeypatch.context() as mutation:
        mutation.setitem(storage, "max_depth", True)
        assert not ledger._source_literal_dataclass_value_matches(
            declaration.value, spec, constructor
        )
    for expression in ("CanonSpec(unknown=False)", "CanonSpec(exclude_none=unproved())"):
        node = ast.parse(expression, mode="eval").body
        assert isinstance(node, ast.Call)
        assert not ledger._source_literal_dataclass_value_matches(node, spec, constructor)


@pytest.mark.integration
def test_retained_chronology_canon_spec_binds_c4_digest(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Check the actual C4 input and the held immutable CanonSpec fields."""
    host = sys.modules.get("_polisyos_early_host")
    if host is None:
        pytest.skip("requires the selected early authority launcher")
    host.handoff_if_ready()
    consumer = importlib.import_module("polisyos.core.contracts.c4_persisted_profiles")
    owner = importlib.import_module("polisyos.core.contracts.chronology")
    facade = importlib.import_module("polisyos.core.canon")
    constructor_module = importlib.import_module("polisyos.core.canon.canon_json")
    base = importlib.import_module("polisyos.common.canonical")
    export = "CHRONOLOGY_CANON_SPEC"
    spec = owner.CHRONOLOGY_CANON_SPEC
    constructor = owner.CanonSpec
    assert type(spec) is constructor is facade.CanonSpec is constructor_module.CanonSpec
    assert consumer.CHRONOLOGY_CANON_SPEC is spec
    profile = consumer.c4_profile("claim_ledger_head")
    assert profile.canon_spec is spec
    raw = {"z": "é", "nullable": None, "a": True}
    expected = '{"a":true,"nullable":null,"z":"é"}'.encode()
    frame = profile.semantic_prefix + len(expected).to_bytes(8, "big") + expected
    assert owner._canonical_raw_bytes(raw) == expected
    assert consumer.c4_framed_semantic_projection_digest("claim_ledger_head", raw) == (
        "sha256:" + hashlib.sha256(frame).hexdigest()
    )

    root = ledger._loaded_policy_engine_root()
    analysis = ledger._IntegrityAnalysisContext()
    token = ledger._ACTIVE_INTEGRITY_ANALYSIS.set(analysis)
    try:
        observed = ledger._n5_locked_optional_imports(root, analysis)
        assert observed is not None
        capture = observed.capture
        assert capture.completed_binding(owner.__name__, export) is spec
        [event] = [
            event
            for event in observed.events[(consumer.__name__, owner.__name__)]
            if event.caller_code is capture.completed(consumer.__name__).code
            and export in event.requested_exports
        ]
        capture.assert_import_binding(event, provider_export=export, importer_attribute=export)

        def route(
            recorder: ledger._N5LockedOptionalImports | None = observed,
        ) -> tuple[str, str, str | None] | None:
            return ledger._source_module_import_route(
                root,
                consumer.__name__,
                export,
                directory_entries={},
                source_index=ledger._AuthorityImportClosureSourceIndex(
                    {}, {}, n5_recorded_optional_imports=recorder
                ),
            )

        expected_route = ("symbol", owner.__name__, export)
        assert route() == expected_route
        closure = tuple(
            (module.__name__, Path(module.__file__).relative_to(root).as_posix())
            for module in (consumer, owner)
        )
        manifest, _ = ledger._source_facade_runtime_projection(
            root, closure, n5_recorded_optional_imports=observed
        )
        assert any(
            row["provider"] == owner.__name__ and row["attribute"] == export
            for row in json.loads(manifest)["bindings"]
        )

        refusal = r"side-effecting direct source assignment is unresolved: .*CHRONOLOGY_CANON_SPEC"
        with pytest.raises(ledger.ConfidenceLedgerError, match=refusal):
            route(None)
        for importer, provider in ((owner, facade), (constructor_module, base)):
            key = (importer.__name__, provider.__name__)
            assert key in observed.events
            with monkeypatch.context() as mutation:
                mutation.delitem(observed.events, key)
                with pytest.raises(ledger.ConfidenceLedgerError, match=refusal):
                    route()

        storage = ledger._source_native_instance_namespace(spec, constructor)
        assert storage is not None and len(storage) == 9
        with monkeypatch.context() as mutation:
            mutation.setitem(storage, "exclude_none", True)
            with pytest.raises(ledger.ConfidenceLedgerError, match=refusal):
                route()
        equal_clone = constructor(**storage)
        assert equal_clone is not spec
        assert ledger._source_native_instance_namespace(equal_clone, constructor) == storage
        with monkeypatch.context() as mutation:
            mutation.setattr(owner, export, equal_clone)
            with pytest.raises(ledger.ConfidenceLedgerError, match=refusal):
                route()

        def reject_initializer(*_args: object, **_kwargs: object) -> None:
            pytest.fail("the verifier invoked an untrusted callable")

        class UnexpectedAnnotation:
            def __eq__(self, _other: object) -> bool:
                pytest.fail("the verifier compared a replaced field annotation")

        field = vars(base.CanonSpec)["__dataclass_fields__"]["name"]
        with monkeypatch.context() as mutation:
            mutation.setattr(field, "type", UnexpectedAnnotation())
            with pytest.raises(ledger.ConfidenceLedgerError, match=refusal):
                route()
        params = vars(constructor)["__dataclass_params__"]
        for cls in (type(field), type(params)):
            with monkeypatch.context() as mutation:
                mutation.setattr(cls, "__slots__", (*cls.__slots__, "unowned"))
                mutation.setattr(cls, "unowned", property(reject_initializer), raising=False)
                with pytest.raises(ledger.ConfidenceLedgerError, match=refusal):
                    route()
        with monkeypatch.context() as mutation:
            mutation.setattr(type(field), "type", property(reject_initializer))
            with pytest.raises(ledger.ConfidenceLedgerError, match=refusal):
                route()
        with monkeypatch.context() as mutation:
            mutation.delitem(observed.events, (owner.__name__, facade.__name__))
            mutation.setitem(vars(observed), "reconcile_first_party", reject_initializer)
            with pytest.raises(ledger.ConfidenceLedgerError, match=refusal):
                route()
        assert "reconcile_first_party" not in vars(observed)
        for cls, name in ((constructor, "__init__"), (base.CanonSpec, "__post_init__")):
            with monkeypatch.context() as mutation:
                mutation.setattr(cls, name, reject_initializer, raising=False)
                with pytest.raises(ledger.ConfidenceLedgerError, match=refusal):
                    route()
        assert route() == expected_route
        assert capture.diagnostic().phase == "collecting"
        analysis.assert_sources_unchanged()
    finally:
        ledger._ACTIVE_INTEGRITY_ANALYSIS.reset(token)


def test_actual_optional_observability_import_keeps_unresolved_initializer_plane() -> None:
    from polisyos.core import observability

    root = ledger._loaded_policy_engine_root()
    assert observability.get_metrics.__module__ == "polisyos.core.observability.metrics_parts"
    expected = ("symbol", observability.get_metrics.__module__, "get_metrics")
    assert _route(root, observability, "get_metrics") == expected
    candidate = ledger._source_module_import_route_candidate(
        root,
        observability.__name__,
        "get_metrics",
        directory_entries={},
        source_index=ledger._AuthorityImportClosureSourceIndex({}, {}),
    )
    assert candidate.route == expected
    assert candidate.binding_basis == "direct"
    assert candidate.package_initializer_effect_unknown is True


_OPTIONAL_PROVIDER_SOURCE = """from __future__ import annotations
SOURCE_OFFSET = 0

def selected(value=4):
    return value + SOURCE_OFFSET

def alternate(value=4):
    return value + SOURCE_OFFSET + 1
"""

_OPTIONAL_FACADE_SOURCE = """from __future__ import annotations
try:
    from polisyos.optional_provider_fixture import selected
except ModuleNotFoundError:
    def selected(value=4):
        return value + 95
"""


@pytest.fixture
def optional_import_case(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    root, _unused = _load_decorated_case(tmp_path, monkeypatch, _SOURCE)
    provider = _load_fixture_module(
        root, monkeypatch, "polisyos.optional_provider_fixture", _OPTIONAL_PROVIDER_SOURCE
    )
    facade = _load_fixture_module(
        root, monkeypatch, "polisyos.optional_facade_fixture", _OPTIONAL_FACADE_SOURCE
    )
    return root, provider, facade


def test_optional_import_uses_actual_source_owned_provider(optional_import_case):
    root, provider, facade = optional_import_case
    assert facade.selected is provider.selected
    assert facade.selected() == 4
    assert _route(root, facade, "selected") == ("symbol", provider.__name__, "selected")


@pytest.mark.parametrize(
    "bookkeeping",
    [
        "    AVAILABLE = True\n",
        "    EXPORTS = (selected,)\n    AVAILABLE = True\n",
        "    EXPORTS: tuple[object, ...] = (selected,)\n    AVAILABLE = True\n",
    ],
)
def test_optional_import_allows_passive_success_bookkeeping(tmp_path, monkeypatch, bookkeeping):
    root, _unused = _load_decorated_case(tmp_path, monkeypatch, _SOURCE)
    provider = _load_fixture_module(
        root, monkeypatch, "polisyos.optional_provider_fixture", _OPTIONAL_PROVIDER_SOURCE
    )
    source = _OPTIONAL_FACADE_SOURCE.replace(
        "except ModuleNotFoundError", bookkeeping + "except ModuleNotFoundError"
    )
    facade = _load_fixture_module(root, monkeypatch, "polisyos.optional_passive_fixture", source)
    assert facade.selected is provider.selected
    assert _route(root, facade, "selected") == ("symbol", provider.__name__, "selected")


@pytest.mark.parametrize(
    "suffix",
    [
        "    EXPORTS = (selected,)\n    selected = alternate\n",
        "    EXPORTS = (selected,)\n    EXPORTS.append(selected)\n",
        "    EXPORTS = {selected}\n",
        "    EXPORTS = (selected.__name__,)\n",
        "    EXPORTS = tuple((selected,))\n",
        "    EXPORTS = (unknown_name,)\n",
    ],
)
def test_optional_import_bookkeeping_refuses_rebinding_or_effects(tmp_path, monkeypatch, suffix):
    root, _unused = _load_decorated_case(tmp_path, monkeypatch, _SOURCE)
    provider = _load_fixture_module(
        root, monkeypatch, "polisyos.optional_provider_fixture", _OPTIONAL_PROVIDER_SOURCE
    )
    source = _OPTIONAL_FACADE_SOURCE.replace(
        "    from polisyos.optional_provider_fixture import selected",
        "    from polisyos.optional_provider_fixture import selected, alternate",
    ).replace("except ModuleNotFoundError", suffix + "except ModuleNotFoundError")
    # Undefined reads and unavailable list methods need not execute to be refused;
    # retain the original live import while changing only the candidate source.
    facade = _load_fixture_module(
        root, monkeypatch, "polisyos.optional_passive_reject_fixture", _OPTIONAL_FACADE_SOURCE
    )
    Path(facade.__file__).write_text(source, encoding="utf-8")
    assert facade.selected is provider.selected
    with pytest.raises(ledger.ConfidenceLedgerError, match="unsupported direct source binding"):
        _route(root, facade, "selected")


def test_actual_fabric_optional_conflict_functions_keep_source_owners():
    from polisyos.fabric import claims
    from polisyos.fabric.claims.conflicts import detect, resolve

    root = ledger._loaded_policy_engine_root()
    for export, provider in (("detect_conflicts", detect), ("resolve_conflicts", resolve)):
        assert vars(claims)[export] is vars(provider)[export]
        candidate = ledger._source_module_import_route_candidate(
            root,
            claims.__name__,
            export,
            directory_entries={},
            source_index=ledger._AuthorityImportClosureSourceIndex({}, {}),
            discovery_only=True,
        )
        assert candidate.route == ("symbol", provider.__name__, export)
        assert candidate.binding_basis == "direct"
        assert candidate.package_initializer_effect_unknown is True


def test_optional_import_retains_real_fallback_refusal(tmp_path, monkeypatch):
    root, _unused = _load_decorated_case(tmp_path, monkeypatch, _SOURCE)
    source = _OPTIONAL_FACADE_SOURCE.replace(
        "optional_provider_fixture", "missing_optional_provider"
    )
    facade = _load_fixture_module(root, monkeypatch, "polisyos.optional_fallback_fixture", source)
    assert facade.selected() == 99
    assert facade.selected.__module__ == facade.__name__
    with pytest.raises(ledger.ConfidenceLedgerError, match="unsupported direct source binding"):
        _route(root, facade, "selected")


def test_optional_import_refuses_wrong_same_shape_provider(optional_import_case, monkeypatch):
    root, provider, facade = optional_import_case
    monkeypatch.setattr(facade, "selected", provider.alternate)
    assert facade.selected() == 5
    with pytest.raises(ledger.ConfidenceLedgerError, match="unsupported direct source binding"):
        _route(root, facade, "selected")


@pytest.mark.parametrize("change", ["code", "default", "globals"])
def test_optional_import_rechecks_current_loaded_callable(
    optional_import_case, monkeypatch, change
):
    root, provider, facade = optional_import_case
    assert _route(root, facade, "selected") == ("symbol", provider.__name__, "selected")
    if change == "code":
        monkeypatch.setattr(provider.selected, "__code__", provider.alternate.__code__)
        assert facade.selected() == 5
    elif change == "default":
        monkeypatch.setattr(provider.selected, "__defaults__", (99,))
        assert facade.selected() == 99
    else:
        function = provider.selected
        clone = types.FunctionType(
            function.__code__,
            {**function.__globals__, "SOURCE_OFFSET": 95},
            function.__name__,
            function.__defaults__,
        )
        clone.__module__ = function.__module__
        clone.__qualname__ = function.__qualname__
        monkeypatch.setattr(provider, "selected", clone)
        monkeypatch.setattr(facade, "selected", clone)
        assert facade.selected() == 99
    with pytest.raises(ledger.ConfidenceLedgerError, match="unsupported direct source binding"):
        _route(root, facade, "selected")


def test_optional_import_source_removal_and_restoration(optional_import_case):
    root, provider, facade = optional_import_case
    path = Path(facade.__file__)
    assert _route(root, facade, "selected") == ("symbol", provider.__name__, "selected")
    removed = _OPTIONAL_FACADE_SOURCE.replace(
        "    from polisyos.optional_provider_fixture import selected", "    pass  # import removed"
    )
    path.write_text(removed, encoding="utf-8")
    assert facade.selected() == 4
    with pytest.raises(ledger.ConfidenceLedgerError, match="unsupported direct source binding"):
        _route(root, facade, "selected")
    path.write_text(_OPTIONAL_FACADE_SOURCE, encoding="utf-8")
    assert _route(root, facade, "selected") == ("symbol", provider.__name__, "selected")


@pytest.mark.parametrize("change", ["effect", "handler", "ambiguous"])
def test_optional_import_does_not_expand_unsupported_branch_grammar(tmp_path, monkeypatch, change):
    root, _unused = _load_decorated_case(tmp_path, monkeypatch, _SOURCE)
    _load_fixture_module(
        root, monkeypatch, "polisyos.optional_provider_fixture", _OPTIONAL_PROVIDER_SOURCE
    )
    if change == "effect":
        source = _OPTIONAL_FACADE_SOURCE.replace(
            "try:\n", "observed = []\ntry:\n    observed.append('ran')\n"
        )
    elif change == "handler":
        source = _OPTIONAL_FACADE_SOURCE.replace("except ModuleNotFoundError", "except Exception")
    else:
        source = _OPTIONAL_FACADE_SOURCE.replace(
            "except ModuleNotFoundError",
            "    from polisyos.optional_provider_fixture import alternate as selected\nexcept ModuleNotFoundError",
        )
    facade = _load_fixture_module(root, monkeypatch, "polisyos.optional_effect_fixture", source)
    if change == "effect":
        assert facade.observed == ["ran"]
    with pytest.raises(ledger.ConfidenceLedgerError, match="unsupported direct source binding"):
        _route(root, facade, "selected")


@pytest.mark.parametrize("kind", ["unhashable", "hostile_hash"])
def test_optional_import_refuses_unknown_handler_without_hashing_it(tmp_path, monkeypatch, kind):
    root, _unused = _load_decorated_case(tmp_path, monkeypatch, _SOURCE)
    _load_fixture_module(
        root, monkeypatch, "polisyos.optional_provider_fixture", _OPTIONAL_PROVIDER_SOURCE
    )
    handler_source = (
        "observed = []\nBad = []\n"
        if kind == "unhashable"
        else "observed = []\nclass Handler:\n    def __hash__(self):\n        observed.append('called')\n        return 1\nBad = Handler()\n"
    )
    handler = _load_fixture_module(
        root, monkeypatch, "polisyos.optional_handler_fixture", handler_source
    )
    source = (
        "from polisyos.optional_handler_fixture import Bad\n"
        + _OPTIONAL_FACADE_SOURCE.replace("from __future__ import annotations\n", "").replace(
            "except ModuleNotFoundError", "except Bad"
        )
    )
    facade = _load_fixture_module(root, monkeypatch, "polisyos.optional_unknown_handler", source)
    assert facade.selected() == 4
    with pytest.raises(ledger.ConfidenceLedgerError, match="unsupported direct source binding"):
        _route(root, facade, "selected")
    assert handler.observed == []


def test_optional_import_candidate_does_not_mix_initializer_status_snapshots(tmp_path, monkeypatch):
    root, _unused = _load_decorated_case(tmp_path, monkeypatch, _SOURCE)
    _load_fixture_module(
        root, monkeypatch, "polisyos.optional_provider_fixture", _OPTIONAL_PROVIDER_SOURCE
    )
    directory = root / "src" / "polisyos" / "optional_snapshot_package"
    directory.mkdir()
    package = _load_fixture_module(
        root,
        monkeypatch,
        "polisyos.optional_snapshot_package",
        _OPTIONAL_FACADE_SOURCE,
        path=directory / "__init__.py",
    )
    initial = "from polisyos.optional_provider_fixture import selected\n"
    Path(package.__file__).write_text(initial, encoding="utf-8")
    original = ledger._source_module_direct_binding_route

    def switch_source_before_direct(*args, **kwargs):
        if args[1] == package.__name__:
            Path(package.__file__).write_text(_OPTIONAL_FACADE_SOURCE, encoding="utf-8")
        return original(*args, **kwargs)

    monkeypatch.setattr(ledger, "_source_module_direct_binding_route", switch_source_before_direct)
    with pytest.raises(ledger.ConfidenceLedgerError, match="source changed during"):
        ledger._source_module_import_route_candidate(
            root,
            package.__name__,
            "selected",
            directory_entries={},
            source_index=ledger._AuthorityImportClosureSourceIndex({}, {}),
        )


_LOADER_PACKAGE_SOURCE = """from importlib import import_module
from .child import VALUE
MARKER = object()

def __getattr__(name):
    if name in {"Remote"}:
        remote = import_module(".remote", __name__)
        return getattr(remote, name)
    raise AttributeError(name)
"""


@pytest.fixture
def loader_child_case(tmp_path, monkeypatch):
    root, _unused = _load_decorated_case(tmp_path, monkeypatch, _SOURCE)
    directory = root / "src" / "polisyos" / "natural_child_fixture"
    directory.mkdir()
    (directory / "child.py").write_text("VALUE = 4\n", encoding="utf-8")
    (directory / "remote.py").write_text("class Remote:\n    pass\nchild = 99\n", encoding="utf-8")
    name = "polisyos.natural_child_fixture"
    child_name = name + ".child"
    previous_child = sys.modules.pop(child_name, None)
    package = _load_fixture_module(
        root, monkeypatch, name, _LOADER_PACKAGE_SOURCE, path=directory / "__init__.py"
    )
    child = sys.modules[child_name]
    try:
        yield root, package, child
    finally:
        if previous_child is None:
            sys.modules.pop(child_name, None)
        else:
            sys.modules[child_name] = previous_child


def _candidate(root, module, name, *, discovery_only=False):
    return ledger._source_module_import_route_candidate(
        root,
        module.__name__,
        name,
        directory_entries={},
        source_index=ledger._AuthorityImportClosureSourceIndex({}, {}),
        discovery_only=discovery_only,
    )


def test_loader_published_child_is_not_a_missing_lazy_export(loader_child_case):
    root, package, child = loader_child_case
    candidate = _candidate(root, package, "child")
    assert package.child is child
    assert child.VALUE == package.VALUE == 4
    assert candidate.route == ("module", child.__name__, None)
    assert candidate.binding_basis == "loader_child"
    assert candidate.package_initializer_effect_unknown is True
    assert _candidate(root, package, "Remote").binding_basis == "literal_getattr"


def test_unknown_initializer_keeps_exact_lazy_candidate_separate_from_strict_index(
    loader_child_case,
):
    root, package, child = loader_child_case
    directory_entries = ledger._ClosureDirectoryEntries()
    source_index = ledger._AuthorityImportClosureSourceIndex({}, {})
    relative = Path(package.__file__).relative_to(root)
    content = Path(package.__file__).read_bytes()
    tree = source_index.parse(content, filename=relative.as_posix())

    strict_before = ledger._source_module_provider_index(
        root,
        package.__name__,
        tree,
        directory_entries=directory_entries,
        source_index=source_index,
    )
    assert {"*", "Remote"}.issubset(strict_before.invalid_exports)
    assert "Remote" not in strict_before.providers_by_export

    candidate = ledger._source_module_import_route_candidate(
        root,
        package.__name__,
        "Remote",
        directory_entries=directory_entries,
        source_index=source_index,
    )
    assert candidate.route == ("symbol", package.__name__ + ".remote", "Remote")
    assert candidate.binding_basis == "literal_getattr"
    assert candidate.package_initializer_effect_unknown is True

    strict_after = ledger._source_module_provider_index(
        root,
        package.__name__,
        tree,
        directory_entries=directory_entries,
        source_index=source_index,
    )
    assert {"*", "Remote"}.issubset(strict_after.invalid_exports)
    assert "Remote" not in strict_after.providers_by_export
    with pytest.raises(ledger.ConfidenceLedgerError, match="non-literal repository re-export"):
        ledger._literal_module_getattr_provider(
            root,
            package.__name__,
            "Remote",
            directory_entries=directory_entries,
            source_index=source_index,
        )

    child_candidate = ledger._source_module_import_route_candidate(
        root,
        package.__name__,
        "child",
        directory_entries=directory_entries,
        source_index=source_index,
    )
    assert child_candidate.route == ("module", child.__name__, None)
    assert child_candidate.binding_basis == "loader_child"
    assert child_candidate.package_initializer_effect_unknown is True


def test_candidate_only_direct_getattr_still_rejects_competing_name_dispatch():
    source = _LOADER_PACKAGE_SOURCE.replace(
        "    raise AttributeError(name)\n",
        '    if name in {"Remote"}:\n'
        '        other = import_module(".other", __name__)\n'
        "        return getattr(other, name)\n"
        "    raise AttributeError(name)\n",
    )
    tree = ast.parse(source)
    getter = next(item for item in tree.body if isinstance(item, ast.FunctionDef))
    assert (
        ledger._literal_module_getattr_direct_providers(
            tree,
            getter,
            "name",
            package_module_name="polisyos.natural_child_fixture",
            source_candidate_only=True,
        )
        is None
    )
    index = ledger._literal_module_getattr_provider_index(
        tree,
        package_module_name="polisyos.natural_child_fixture",
        source_module_name="polisyos.natural_child_fixture",
        source_candidate_only=True,
    )
    assert {"*", "Remote"}.issubset(index.invalid_exports)
    assert "Remote" not in index.providers_by_export


def test_lazy_imported_child_has_source_candidate_but_needs_loaded_binding(
    loader_child_case,
):
    root, package, child = loader_child_case
    path = Path(package.__file__)
    path.write_text(
        "from importlib import import_module\n"
        "def __getattr__(name):\n"
        "    if name in {'Remote'}:\n"
        "        from . import child as _child\n"
        "        return getattr(_child, name)\n"
        "    raise AttributeError(name)\n",
        encoding="utf-8",
    )
    sys.modules.pop(child.__name__)
    package.__dict__.pop("child", None)

    candidate = _candidate(root, package, "child", discovery_only=True)
    assert candidate.route == ("module", child.__name__, None)
    assert candidate.binding_basis == "source_expression"
    with pytest.raises(ledger.ConfidenceLedgerError):
        _candidate(root, package, "child")

    __import__(child.__name__)
    loaded = _candidate(root, package, "child")
    assert package.child is sys.modules[child.__name__]
    assert loaded.route == ("module", child.__name__, None)
    assert loaded.binding_basis == "loader_child"


def test_type_alias_route_binds_real_artifact_selector_without_evaluating_value():
    from polisyos.ir.artifacts import contracts

    root = Path(contracts.__file__).parents[4]
    candidate = ledger._source_module_import_route_candidate(
        root,
        contracts.__name__,
        "ArtifactSelector",
        directory_entries={},
        source_index=ledger._AuthorityImportClosureSourceIndex({}, {}),
        discovery_only=True,
    )
    assert candidate.route == ("symbol", contracts.__name__, "ArtifactSelector")
    assert candidate.binding_basis == "source_expression"
    assert ledger._source_module_direct_binding_route(
        root,
        contracts.__name__,
        "ArtifactSelector",
        directory_entries={},
        source_index=ledger._AuthorityImportClosureSourceIndex({}, {}),
        visited=frozenset(),
    ) == ("symbol", contracts.__name__, "ArtifactSelector")


def test_type_alias_route_does_not_execute_lazy_evaluator(tmp_path, monkeypatch):
    source = (
        "EVENTS = []\n"
        "def touch():\n"
        "    EVENTS.append('evaluated')\n"
        "    return int\n"
        "type Selector = touch()\n"
    )
    root, module = _load_decorated_case(tmp_path, monkeypatch, source)
    assert module.EVENTS == []
    assert _route(root, module, "Selector") == ("symbol", module.__name__, "Selector")
    assert module.EVENTS == []


def test_type_alias_route_does_not_call_mutable_gc_accessor(tmp_path, monkeypatch):
    root, module = _load_decorated_case(tmp_path, monkeypatch, "type Selector = int\n")

    def unexpected_gc_call(*args, **kwargs):
        pytest.fail("TypeAlias routing must use its owned native evaluator descriptor")

    monkeypatch.setattr(ledger.gc, "get_referents", unexpected_gc_call)
    assert _route(root, module, "Selector") == ("symbol", module.__name__, "Selector")


def test_type_alias_route_refuses_foreign_live_alias(tmp_path, monkeypatch):
    root, module = _load_decorated_case(tmp_path, monkeypatch, "type Selector = int\n")
    foreign = _load_fixture_module(
        root,
        monkeypatch,
        "polisyos.foreign_type_alias_fixture",
        "type Selector = str\n",
    )
    monkeypatch.setattr(module, "Selector", foreign.Selector)
    with pytest.raises(ledger.ConfidenceLedgerError, match="unsupported direct source binding"):
        _route(root, module, "Selector")


@pytest.mark.integration
def test_retained_method_input_alias_binds_original_lazy_evaluator(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify both actual consumers and the exact initializer identity of their alias."""
    host = sys.modules.get("_polisyos_early_host")
    if host is None:
        pytest.skip("requires the selected early authority launcher")
    host.handoff_if_ready()
    source = importlib.import_module("polisyos.core.contracts.method_input")
    plan = importlib.import_module("polisyos.core.contracts.execution_plan")
    foundry = importlib.import_module("polisyos.core.contracts.foundry")
    export = "MethodInputPortSource"
    alias = source.MethodInputPortSource
    assert alias is plan.MethodInputPortSource is foundry.MethodInputPortSource
    inputs = {
        "registry-input": {"source_kind": "registry_slot", "slot_id": "ledger.flow"},
        "derived-input": {
            "source_kind": "method_output",
            "producer_node_id": "узел[1]",
            "output_slot_id": "derived.flow[0]",
        },
    }
    common = {"node_id": "consumer", "method_fqn": "policy.example@1.0.0"}
    for model, extra in ((plan.MethodDagNode, {}), (foundry.ProgramNode, {"node_kind": "method"})):
        node = model.model_validate({**common, **extra, "input_ports": inputs})
        assert type(node.input_ports["registry-input"]) is source.RegistrySlotInputPortSource
        assert type(node.input_ports["derived-input"]) is source.MethodOutputInputPortSource
        assert node.model_dump(mode="json")["input_ports"] == inputs
        with pytest.raises(sys.modules["pydantic"].ValidationError, match="union_tag_invalid"):
            model.model_validate(
                {
                    **common,
                    **extra,
                    "input_ports": {"bad": {"source_kind": "foreign"}},
                }
            )

    root = ledger._loaded_policy_engine_root()
    analysis = ledger._IntegrityAnalysisContext()
    token = ledger._ACTIVE_INTEGRITY_ANALYSIS.set(analysis)
    try:
        observed = ledger._n5_locked_optional_imports(root, analysis)
        assert observed is not None
        capture = observed.capture
        for consumer in (plan, foundry):
            [event] = [
                item
                for item in observed.events[(consumer.__name__, source.__name__)]
                if item.caller_code is capture.completed(consumer.__name__).code
                and export in item.requested_exports
            ]
            capture.assert_import_binding(event, provider_export=export, importer_attribute=export)
        assert capture.completed_binding(source.__name__, export) is alias

        def route(
            consumer_name: str,
            recorded: ledger._N5LockedOptionalImports | None = observed,
        ) -> tuple[str, str, str | None] | None:
            return ledger._source_module_import_route(
                root,
                consumer_name,
                export,
                directory_entries={},
                source_index=ledger._AuthorityImportClosureSourceIndex(
                    {}, {}, n5_recorded_optional_imports=recorded
                ),
            )

        expected_route = ("symbol", source.__name__, export)
        assert route(plan.__name__) == route(foundry.__name__) == expected_route
        closure = tuple(
            (module.__name__, Path(module.__file__).relative_to(root).as_posix())
            for module in (source, plan, foundry)
        )
        manifest, _ = ledger._source_facade_runtime_projection(
            root, closure, n5_recorded_optional_imports=observed
        )
        selected_consumers = {
            row["facade"]
            for row in json.loads(manifest)["bindings"]
            if row["provider"] == source.__name__ and row["attribute"] == export
        }
        assert {plan.__name__, foundry.__name__} <= selected_consumers

        refusal = r"unsupported direct source binding: .*MethodInputPortSource"
        with pytest.raises(ledger.ConfidenceLedgerError, match=refusal):
            route(plan.__name__, None)

        descriptor = vars(type(alias))["evaluate_value"]
        assert type(descriptor) is types.GetSetDescriptorType
        evaluator = descriptor.__get__(alias, type(alias))
        stock_code = evaluator.__code__
        clone_code = stock_code.replace()
        assert clone_code is not stock_code
        assert ledger._normalize_code_object(clone_code) == ledger._normalize_code_object(
            stock_code
        )
        module_code = capture.completed(source.__name__).code
        assert ledger._code_tree_contains(module_code, stock_code)
        assert not ledger._code_tree_contains(module_code, clone_code)
        with monkeypatch.context() as mutation:
            mutation.setitem(capture._code_trees, id(module_code), (module_code, clone_code))
            assert capture._code_belongs_to(module_code, clone_code)
            mutation.setattr(evaluator, "__code__", clone_code)
            with pytest.raises(ledger.ConfidenceLedgerError, match=refusal):
                route(plan.__name__)

        file = Path(source.__file__)
        tree = analysis.source_tree(file)
        [(_, statement, _)] = ledger._module_scope_direct_binding_sites(tree, export)
        assert isinstance(statement, ast.TypeAlias)
        declaration_only = compile(
            ast.Module(body=[statement], type_ignores=[]), str(file), "exec", dont_inherit=True
        )
        with monkeypatch.context() as mutation:
            mutation.setitem(vars(source), export, alias)
            # Create the alternate native alias without evaluating its expression.
            exec(declaration_only, vars(source))  # noqa: S102
            replacement = vars(source)[export]
            assert type(replacement) is type(alias) and replacement is not alias
            alternate = descriptor.__get__(replacement, type(alias))
            assert alternate.__globals__ is evaluator.__globals__
            alternate.__code__ = stock_code
            with pytest.raises(ledger.ConfidenceLedgerError, match=refusal):
                route(foundry.__name__)
        assert route(plan.__name__) == route(foundry.__name__) == expected_route
        assert capture.diagnostic().phase == "collecting"
        analysis.assert_sources_unchanged()
    finally:
        ledger._ACTIVE_INTEGRITY_ANALYSIS.reset(token)


_CANONICAL_LAZY_EXPORT_SOURCE = """from polisyos.ir.api import EXPORTS, resolve_lazy_export as _resolve

def __getattr__(name):
    return _resolve(name, namespace=globals(), exports=EXPORTS)
"""


def test_resolve_lazy_export_map_recognizes_only_the_canonical_finite_call_shape():
    accepted = ledger._literal_module_getattr_mapping_names(
        ast.parse(_CANONICAL_LAZY_EXPORT_SOURCE)
    )
    assert accepted == frozenset({"EXPORTS"})

    wrong_helper_owner = _CANONICAL_LAZY_EXPORT_SOURCE.replace(
        "polisyos.ir.api", "polisyos.other.api"
    )
    assert (
        ledger._literal_module_getattr_mapping_names(ast.parse(wrong_helper_owner)) == frozenset()
    )

    shadowed_helper = _CANONICAL_LAZY_EXPORT_SOURCE.replace(
        "\ndef __getattr__", "\n_resolve = lambda *args, **kwargs: None\n\ndef __getattr__"
    )
    assert ledger._literal_module_getattr_mapping_names(ast.parse(shadowed_helper)) == frozenset()

    noncanonical_call = _CANONICAL_LAZY_EXPORT_SOURCE.replace("namespace=globals()", "namespace={}")
    assert ledger._literal_module_getattr_mapping_names(ast.parse(noncanonical_call)) == frozenset()


def test_facade_mapping_rereads_helper_imports_on_each_projection(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tree = ast.parse("""
from polisyos.ir.api import lazy_dir as _dir, resolve_lazy_export as _resolve

EXPORTS = {"Claim": ("polisyos.provider", "Claim")}

def __getattr__(name):
    return _resolve(name, namespace=globals(), exports=EXPORTS)

def __dir__():
    return _dir(globals(), EXPORTS)
""")
    original = ledger._literal_ir_api_helper_aliases
    scans: list[str] = []

    def observe(source: ast.Module, helper_name: str) -> frozenset[str]:
        scans.append(helper_name)
        return original(source, helper_name)

    monkeypatch.setattr(ledger, "_literal_ir_api_helper_aliases", observe)
    expected = {"EXPORTS": {"Claim": ("polisyos.provider", "Claim")}}
    assert ledger._static_facade_mapping_values(tree, frozenset({"EXPORTS"})) == (
        expected,
        frozenset(),
    )
    assert scans == ["resolve_lazy_export", "lazy_dir"]

    helper_import = tree.body[0]
    assert isinstance(helper_import, ast.ImportFrom)
    helper_import.module = "polisyos.other.api"
    scans.clear()
    values, invalid = ledger._static_facade_mapping_values(tree, frozenset({"EXPORTS"}))
    assert values == expected
    assert invalid == frozenset({"EXPORTS"})
    assert scans == ["resolve_lazy_export", "lazy_dir"]


def test_imported_facade_mapping_reopens_source_and_isolates_memoized_values(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    product = Path(__file__).resolve().parents[4]
    importer = Path("src/polisyos/ir/analytics/__init__.py")
    provider = Path("src/polisyos/ir/api.py")
    for relative in (importer, provider):
        target = tmp_path / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes((product / relative).read_bytes())

    index = ledger._AuthorityImportClosureSourceIndex({}, {})
    analysis = ledger._IntegrityAnalysisContext()
    tree = index.parse(analysis.source_bytes(tmp_path / importer), filename=importer.as_posix())
    export = "ANALYTICS_FACADE_EXPORTS"
    caller = "polisyos.ir.analytics"
    original = ledger._source_declared_facade_mapping_values
    scans: list[str | None] = []

    def observe(*args, **kwargs):
        scans.append(kwargs["source_module_name"])
        return original(*args, **kwargs)

    monkeypatch.setattr(ledger, "_source_declared_facade_mapping_values", observe)

    def project(snapshot: ledger._IntegrityAnalysisContext):
        token = ledger._ACTIVE_INTEGRITY_ANALYSIS.set(snapshot)
        try:
            return ledger._source_imported_facade_mappings(
                tmp_path,
                caller,
                tree,
                frozenset({export}),
                directory_entries={},
                source_index=index,
            )
        finally:
            ledger._ACTIVE_INTEGRITY_ANALYSIS.reset(token)

    selected = ("polisyos.ir.analytics._truthfulness", "TruthfulnessTier")
    maps, invalid = project(analysis)
    assert not invalid and maps[export]["TruthfulnessTier"] == selected
    maps[export]["TruthfulnessTier"] = ("foreign.provider", "TruthfulnessTier")
    second, invalid = project(analysis)
    assert not invalid and second[export]["TruthfulnessTier"] == selected
    second[export]["TruthfulnessTier"] = ("different.provider", "TruthfulnessTier")
    assert project(analysis)[0][export]["TruthfulnessTier"] == selected
    assert scans == ["polisyos.ir.api"]

    provider_bytes = analysis.source_bytes(tmp_path / provider)
    provider_tree = index.parse(provider_bytes, filename=provider.as_posix())
    _, assignment, _ = ledger._module_scope_direct_binding_sites(provider_tree, export)[0]
    assert isinstance(assignment, ast.AnnAssign)
    original_value = assignment.value
    assignment.value = ast.Constant(value=None)
    assert project(analysis) == ({}, frozenset({export}))
    assignment.value = original_value
    assert project(analysis)[0][export]["TruthfulnessTier"] == selected
    assert scans == ["polisyos.ir.api"] * 2
    analysis.assert_sources_unchanged()

    (tmp_path / provider).write_text(f"{export} = None\n", encoding="utf-8")
    assert project(ledger._IntegrityAnalysisContext()) == ({}, frozenset({export}))
    assert scans == ["polisyos.ir.api"] * 3
    with pytest.raises(
        ledger.ConfidenceLedgerError, match="source changed during integrity analysis"
    ):
        analysis.assert_sources_unchanged()


def test_data_forge_lazy_export_map_binds_catalog_selection_error_live():
    from polisyos.data_forge.read_api import catalog

    module_name = "polisyos.data_forge.domains.catalog.knowledge.derivation_catalog_selection"
    root = Path(ledger.__file__).parents[4]
    catalog_path = Path(catalog.__file__)
    tree = ast.parse(catalog_path.read_bytes(), filename=catalog_path.name)
    index = ledger._source_module_provider_index(
        root,
        catalog.__name__,
        tree,
        directory_entries={},
        source_index=ledger._AuthorityImportClosureSourceIndex({}, {}),
    )
    assert index.mapping_names == frozenset({"_EXPORTS"})
    assert index.providers_by_export["CatalogSelectionError"] == frozenset({module_name})
    assert index.invalid_exports == frozenset()

    route = ledger._source_module_import_route_candidate(
        root,
        catalog.__name__,
        "CatalogSelectionError",
        directory_entries={},
        source_index=ledger._AuthorityImportClosureSourceIndex({}, {}),
    )
    assert route.route == ("symbol", module_name, "CatalogSelectionError")
    assert route.binding_basis == "literal_getattr"

    helper = importlib.import_module("polisyos.ir.api")
    export_owner = importlib.import_module("polisyos.data_forge.read_api._catalog_exports")
    assert vars(catalog)["resolve_lazy_export"] is vars(helper)["resolve_lazy_export"]
    assert vars(catalog)["lazy_dir"] is vars(helper)["lazy_dir"]
    assert vars(catalog)["_EXPORTS"] is vars(export_owner)["CATALOG_EXPORTS"]
    selected = catalog.CatalogSelectionError
    provider = sys.modules[module_name]
    assert (
        vars(catalog)["CatalogSelectionError"]
        is selected
        is vars(provider)["CatalogSelectionError"]
    )


def test_data_forge_ukraine_demography_evidence_binds_defining_owner() -> None:
    from polisyos.data_forge.read_api import ukraine

    owner_module = "polisyos.data_forge.domains.ukraine.demography.source_inventory"
    ukraine_route = ledger._source_module_import_route_candidate(
        Path(ledger.__file__).parents[4],
        ukraine.__name__,
        "DemographySourceEvidence",
        directory_entries={},
        source_index=ledger._AuthorityImportClosureSourceIndex({}, {}),
    )
    assert ukraine_route.route == (
        "symbol",
        owner_module,
        "DemographySourceEvidence",
    )
    assert ukraine_route.binding_basis == "literal_getattr"

    owner = importlib.import_module(owner_module)
    assert ukraine.DemographySourceEvidence is owner.DemographySourceEvidence


def test_data_forge_lazy_map_profile_rejects_noncanonical_import_and_name_binding():
    source = (
        "from ._lazy import lazy_dir, load_lazy_export\n"
        "_EXPORTS = {'Thing': 'polisyos.fixture.provider'}\n"
        "def __getattr__(name):\n"
        "    return load_lazy_export(name, exports=_EXPORTS, "
        "module_name=__name__, namespace=globals())\n"
        "def __dir__():\n"
        "    return lazy_dir(globals(), _EXPORTS)\n"
    )
    module_name = "polisyos.data_forge.read_api.fixture"

    def names(text: str) -> frozenset[str]:
        return ledger._literal_module_getattr_mapping_names(
            ast.parse(text), source_module_name=module_name
        )

    assert names(source) == frozenset({"_EXPORTS"})
    assert names(source.replace("from ._lazy", "from .other")) == frozenset()
    assert names(source.replace("module_name=__name__", "module_name=__package__")) == frozenset()
    shadowed = source.replace(
        "def __getattr__",
        "load_lazy_export = lambda *a, **k: None\ndef __getattr__",
    )
    assert names(shadowed) == frozenset()
    assert names(source + "__name__ = 'spoofed'\n") == frozenset()


def test_data_forge_lazy_map_allows_only_bounded_sorted_and_constant_reads():
    source = (
        "from ._lazy import lazy_dir, load_lazy_export\n"
        "_EXPORTS = {'Thing': 'polisyos.fixture.provider'}\n"
        "def __getattr__(name):\n"
        "    return load_lazy_export(name, exports=_EXPORTS, "
        "module_name=__name__, namespace=globals())\n"
        "def __dir__():\n"
        "    return lazy_dir(globals(), _EXPORTS)\n"
        "def build():\n"
        "    return load_lazy_export('Thing', exports=_EXPORTS, "
        "module_name=__name__, namespace=globals())\n"
        "__all__ = sorted([*_EXPORTS, 'build'])\n"
    )
    tree = ast.parse(source)
    index = ledger._literal_module_getattr_provider_index(
        tree, source_module_name="polisyos.data_forge.read_api.fixture"
    )
    maps, invalid, _namespace_effect_unknown = ledger._source_declared_facade_mapping_values(
        tree,
        index.mapping_names,
        source_module_name="polisyos.data_forge.read_api.fixture",
    )
    assert index.mapping_names == frozenset({"_EXPORTS"})
    assert index.providers_by_export["Thing"] == frozenset({"polisyos.fixture.provider"})
    assert index.invalid_exports == frozenset()
    assert maps == {"_EXPORTS": {"Thing": "polisyos.fixture.provider"}}
    assert invalid == frozenset()


_DATA_REQUIREMENT_GROUPED_GETTER_SOURCE = """from __future__ import annotations

def __getattr__(name):
    if name in {"ConceptRefs", "Intent", "AuthorityProfile"}:
        from polisyos.policy_grammar import (
            PolicyGrammarConceptSpineRefs,
            PolicyGrammarIntent,
            UniversalAuthorityProfile,
        )
        exports = {
            "ConceptRefs": PolicyGrammarConceptSpineRefs,
            "Intent": PolicyGrammarIntent,
            "AuthorityProfile": UniversalAuthorityProfile,
        }
        return exports[name]

    if name in {"Compiler", "compile_for_slot"}:
        from .compiler import DataRequirementCompiler, compiled_requirements_for_world_slot
        exports = {
            "Compiler": DataRequirementCompiler,
            "compile_for_slot": compiled_requirements_for_world_slot,
        }
        return exports[name]
    raise AttributeError(f"module has no attribute {name!r}")
"""


def test_grouped_local_object_map_getter_resolves_both_exact_import_branches():
    tree = ast.parse(_DATA_REQUIREMENT_GROUPED_GETTER_SOURCE)
    function = next(node for node in tree.body if isinstance(node, ast.FunctionDef))
    providers = ledger._literal_module_getattr_direct_providers(
        tree,
        function,
        "name",
        package_module_name="polisyos.data_requirement",
    )
    assert providers == {
        "ConceptRefs": ("polisyos.policy_grammar", "PolicyGrammarConceptSpineRefs"),
        "Intent": ("polisyos.policy_grammar", "PolicyGrammarIntent"),
        "AuthorityProfile": ("polisyos.policy_grammar", "UniversalAuthorityProfile"),
        "Compiler": ("polisyos.data_requirement.compiler", "DataRequirementCompiler"),
        "compile_for_slot": (
            "polisyos.data_requirement.compiler",
            "compiled_requirements_for_world_slot",
        ),
    }
    index = ledger._literal_module_getattr_provider_index(
        tree, package_module_name="polisyos.data_requirement"
    )
    assert index.mapping_names == frozenset()
    assert index.invalid_exports == frozenset()
    assert index.providers_by_export["Compiler"] == frozenset(
        {"polisyos.data_requirement.compiler"}
    )


@pytest.mark.parametrize(
    "replacement",
    [
        (
            '"ConceptRefs": PolicyGrammarConceptSpineRefs,',
            '"ConceptRefs": PolicyGrammarConceptSpineRefs,\n            "ConceptRefs": PolicyGrammarIntent,',
        ),
        ('"ConceptRefs": PolicyGrammarConceptSpineRefs,', '"ConceptRefs": ForeignConceptRefs,'),
        ("        exports = {", "        run_callback()\n        exports = {"),
        (
            'if name in {"Compiler", "compile_for_slot"}:',
            'if name in {"Compiler", "compile_for_slot", "Foreign"}:',
        ),
    ],
    ids=["duplicate-key", "foreign-value", "extra-effect", "branch-map-mismatch"],
)
def test_grouped_local_object_map_getter_rejects_ambiguous_or_effectful_branch(replacement):
    source = _DATA_REQUIREMENT_GROUPED_GETTER_SOURCE.replace(*replacement)
    tree = ast.parse(source)
    function = next(node for node in tree.body if isinstance(node, ast.FunctionDef))
    assert (
        ledger._literal_module_getattr_direct_providers(
            tree,
            function,
            "name",
            package_module_name="polisyos.data_requirement",
        )
        is None
    )
    assert "exports" not in ledger._literal_module_getattr_mapping_names(
        tree, source_module_name="polisyos.data_requirement"
    )


def test_world_snapshot_routes_reconcile_without_resolving_optional_exports(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The optional export list must not expose the live routing map to the branch."""

    world = importlib.import_module("polisyos.fabric.world")
    root = Path(ledger.__file__).parents[4]
    closure = ((world.__name__, Path(world.__file__).relative_to(root).as_posix()),)
    names = (
        "WorldBranchGovernanceEvidence",
        "WorldBranchRecord",
        "WorldSnapshotRecord",
        "create_world_branch",
        "create_world_snapshot",
        "update_world_branch_head",
    )
    before = {name: vars(world)[name] for name in names if name in vars(world)}
    tree = ast.parse(Path(world.__file__).read_bytes())
    index = ledger._source_module_provider_index(
        root,
        world.__name__,
        tree,
        directory_entries={},
        source_index=ledger._AuthorityImportClosureSourceIndex({}, {}),
    )
    assert index.mapping_names == frozenset({"_SNAPSHOT_ROUTES"})
    assert index.providers_by_export == {
        name: frozenset({"polisyos.fabric.world.store"}) for name in names
    }
    maps, invalid, _ = ledger._source_declared_facade_mapping_values(
        tree, index.mapping_names, source_module_name=world.__name__
    )
    assert not invalid
    routes = maps["_SNAPSHOT_ROUTES"]
    assert routes == dict.fromkeys(names, "polisyos.fabric.world.store")
    assert ledger._live_facade_map_matches(tree, "_SNAPSHOT_ROUTES", routes, vars(world))
    assert before.keys() == {name for name in names if name in vars(world)}
    assert all(vars(world)[key] is value for key, value in before.items())

    monkeypatch.setitem(vars(world)["_SNAPSHOT_ROUTES"], names[0], "polisyos.fabric.world.write")
    with pytest.raises(ledger.ConfidenceLedgerError, match="loaded facade map differs from source"):
        ledger._source_facade_runtime_projection(root, closure)


def test_data_requirement_grouped_getter_binds_actual_imported_objects():
    from polisyos.data_requirement import DataRequirementCompiler as ImportedCompiler
    from polisyos.data_requirement import (
        PolicyGrammarConceptSpineRefs as ImportedConceptRefs,
    )
    from polisyos.data_requirement.compiler import DataRequirementCompiler
    from polisyos.policy_grammar import PolicyGrammarConceptSpineRefs

    facade = importlib.import_module("polisyos.data_requirement")
    root = Path(ledger.__file__).parents[4]
    data_requirement_path = Path(facade.__file__)
    tree = ast.parse(data_requirement_path.read_bytes(), filename=data_requirement_path.name)
    index = ledger._source_module_provider_index(
        root,
        facade.__name__,
        tree,
        directory_entries={},
        source_index=ledger._AuthorityImportClosureSourceIndex({}, {}),
    )
    assert index.mapping_names == frozenset({"_LAZY_IMPORTS"})
    assert index.providers_by_export["DataRequirementCompiler"] == frozenset(
        {"polisyos.data_requirement.compiler"}
    )
    assert index.provider_symbols_by_export["DataRequirementCompiler"] == frozenset(
        {"DataRequirementCompiler"}
    )
    assert ImportedCompiler is DataRequirementCompiler
    assert ImportedConceptRefs is PolicyGrammarConceptSpineRefs
    assert "DataRequirementCompiler" not in vars(facade)
    assert "PolicyGrammarConceptSpineRefs" not in vars(facade)
    assert facade.DataRequirementCompiler is ImportedCompiler
    assert facade.PolicyGrammarConceptSpineRefs is ImportedConceptRefs
    for export_name in ("DataRequirementCompiler", "PolicyGrammarConceptSpineRefs"):
        candidate = ledger._source_module_import_route_candidate(
            root,
            facade.__name__,
            export_name,
            directory_entries={},
            source_index=ledger._AuthorityImportClosureSourceIndex({}, {}),
        )
        expected_module, expected_symbol = (
            index.providers_by_export[export_name],
            (index.provider_symbols_by_export[export_name]),
        )
        assert candidate.route == (
            "symbol",
            next(iter(expected_module)),
            next(iter(expected_symbol)),
        )
        assert candidate.binding_basis == "literal_getattr"


@pytest.mark.parametrize(
    ("surface", "export", "owner"),
    [
        ("catalog", "normalize_country_code", "catalog.knowledge.country_codes"),
        ("legal", "LEGAL_SOURCE_RELATION_REFUSAL", "legal.source_relation"),
    ],
)
def test_catalog_export_list_keeps_the_selected_source_route(
    surface: str, export: str, owner: str
) -> None:
    """List and tuple expansion both keep selected Data Forge routes intact."""
    candidate = ledger._source_module_import_route_candidate(
        ledger._loaded_policy_engine_root(),
        f"polisyos.data_forge.read_api.{surface}",
        export,
        directory_entries={},
        source_index=ledger._AuthorityImportClosureSourceIndex({}, {}),
    )
    assert candidate.route == ("symbol", f"polisyos.data_forge.domains.{owner}", export)
    assert candidate.binding_basis == "literal_getattr"


@pytest.mark.parametrize(
    "effect",
    [
        "sorted = lambda names: names\n__all__ = sorted([*EXPORTS, 'local'])",
        "__all__ = sorted([*EXPORTS, 'local'], key=str)",
        "__all__ = sorted((*EXPORTS, 'local'), key=str)",
        "__all__ = sorted((*EXPORTS, 42))",
        "__all__ = sorted([*EXPORTS, 'local'])\nEXPORTS.clear()",
    ],
)
def test_starred_map_read_refuses_unproved_sort_or_mutation(effect: str) -> None:
    tree = ast.parse(f"from polisyos.ir.api import EXPORTS\n{effect}\n")
    _maps, invalid, _unknown = ledger._source_declared_facade_mapping_values(
        tree,
        frozenset({"EXPORTS"}),
        external_mappings={"EXPORTS": {"chosen": ("polisyos.provider", "chosen")}},
    )
    assert "EXPORTS" in invalid


def test_starred_literal_projection_never_invokes_custom_mapping_iteration() -> None:
    class CustomMap(dict):
        def __iter__(self):
            raise AssertionError("unexpected custom iteration")

    expr = ast.parse("[*EXPORTS, 'local']", mode="eval").body
    project = ledger._literal_source_expression
    assert project(expr, {"EXPORTS": {"b": 1, "a": 2}}) == ["b", "a", "local"]
    for mapping in (CustomMap(b=1), {1: "non-string"}, dict.fromkeys(map(str, range(10001)))):
        assert project(expr, {"EXPORTS": mapping}) is ledger._UNKNOWN_SOURCE_LITERAL


def test_ir_version_discovery_keeps_its_owner_and_unresolved_initializer() -> None:
    """A direct import identifies the source without attesting package execution."""
    from polisyos.ir import migrations
    from polisyos.ir.migrations import policy_ir

    for name in ("IR_CURRENT_VERSION", "POLICY_IR_CURRENT_VERSION"):
        candidate = ledger._source_module_import_route_candidate(
            ledger._loaded_policy_engine_root(),
            "polisyos.ir.migrations",
            name,
            directory_entries={},
            source_index=ledger._AuthorityImportClosureSourceIndex({}, {}),
            discovery_only=True,
        )
        assert candidate.route == ("symbol", policy_ir.__name__, "POLICY_IR_CURRENT_VERSION")
        assert candidate.package_initializer_effect_unknown is True
        assert getattr(migrations, name) is policy_ir.POLICY_IR_CURRENT_VERSION


def test_imported_literal_map_survives_only_exact_builtin_sorted_read():
    source = ast.parse("from polisyos.ir.api import EXPORTS\n__all__ = sorted(EXPORTS)\n")
    source_map = {"chosen": ("polisyos.provider", "chosen")}
    maps, invalid, namespace_unknown = ledger._source_declared_facade_mapping_values(
        source,
        frozenset({"EXPORTS"}),
        external_mappings={"EXPORTS": source_map},
    )
    assert maps == {"EXPORTS": source_map}
    assert not invalid
    assert namespace_unknown is False

    extra_key = ast.parse(
        "from polisyos.ir.api import EXPORTS\n__all__ = sorted(EXPORTS, key=str)\n"
    )
    _maps, invalid, _namespace_unknown = ledger._source_declared_facade_mapping_values(
        extra_key,
        frozenset({"EXPORTS"}),
        external_mappings={"EXPORTS": source_map},
    )
    assert "EXPORTS" in invalid

    shadowed = ast.parse(
        "from polisyos.ir.api import EXPORTS\n"
        "sorted = lambda value: value\n"
        "__all__ = sorted(EXPORTS)\n"
    )
    _maps, invalid, _namespace_unknown = ledger._source_declared_facade_mapping_values(
        shadowed,
        frozenset({"EXPORTS"}),
        external_mappings={"EXPORTS": source_map},
    )
    assert "EXPORTS" in invalid


def test_ir_kernel_lazy_export_resolves_to_source_owned_live_provider(monkeypatch):
    kernel = importlib.import_module("polisyos.ir.kernel")
    export_name = "DEFAULT_CONSTRAINT_REGISTRY"
    selected = getattr(kernel, export_name)
    api = importlib.import_module("polisyos.ir.api")
    constraints = importlib.import_module("polisyos.ir.kernel.constraints")
    assert selected is vars(constraints)[export_name]
    assert vars(kernel)["resolve_lazy_export"] is api.resolve_lazy_export
    closure = (
        (
            kernel.__name__,
            Path(kernel.__file__).relative_to(ledger._loaded_policy_engine_root()).as_posix(),
        ),
        (
            api.__name__,
            Path(api.__file__).relative_to(ledger._loaded_policy_engine_root()).as_posix(),
        ),
        (
            constraints.__name__,
            Path(constraints.__file__).relative_to(ledger._loaded_policy_engine_root()).as_posix(),
        ),
    )
    assert ledger._source_facade_runtime_projection(ledger._loaded_policy_engine_root(), closure)[0]

    monkeypatch.setattr(kernel, "resolve_lazy_export", lambda *_args, **_kwargs: None)
    with pytest.raises(ledger.ConfidenceLedgerError):
        ledger._source_facade_runtime_projection(ledger._loaded_policy_engine_root(), closure)


def test_ir_trinity_lazy_exports_bind_source_owned_providers(monkeypatch):
    facade = importlib.import_module("polisyos.ir.trinity")
    contracts = importlib.import_module("polisyos.ir.trinity.contracts")
    provider = importlib.import_module("polisyos.ir.trinity.loaders")
    root = ledger._loaded_policy_engine_root()
    exports = ("load_trinity_bundle_artifact", "persist_trinity_bundle_artifact")
    for name in exports:
        assert getattr(facade, name) is getattr(provider, name)
        candidate = ledger._source_module_import_route_candidate(
            root,
            facade.__name__,
            name,
            directory_entries={},
            source_index=ledger._AuthorityImportClosureSourceIndex({}, {}),
        )
        assert candidate.route == ("symbol", provider.__name__, name)
        assert candidate.binding_basis == "literal_getattr"

    closure = tuple(
        (module.__name__, Path(module.__file__).relative_to(root).as_posix())
        for module in (facade, contracts, provider)
    )
    assert ledger._source_facade_runtime_projection(root, closure)[0]
    with monkeypatch.context() as changed:
        changed.setitem(vars(facade)["_LAZY_IMPORTS"], exports[0], (provider.__name__, exports[1]))
        with pytest.raises(ledger.ConfidenceLedgerError):
            ledger._source_facade_runtime_projection(root, closure)
    with monkeypatch.context() as changed:
        changed.setattr(facade, exports[0], getattr(provider, exports[1]))
        with pytest.raises(ledger.ConfidenceLedgerError):
            ledger._source_facade_runtime_projection(root, closure)


def test_fabric_data_plane_lazy_exports_bind_source_owned_providers(monkeypatch):
    facade = importlib.import_module("polisyos.fabric.data_plane")
    temporal = importlib.import_module("polisyos.fabric.data_plane.temporal")
    query = importlib.import_module("polisyos.fabric.world.query")
    root = ledger._loaded_policy_engine_root()
    selected = ("parse_datetime_utc", "query_world_table")
    assert facade.parse_datetime_utc is temporal.parse_datetime_utc
    assert facade.query_world_table is query.query_world_table

    source_index = ledger._AuthorityImportClosureSourceIndex({}, {})
    for name, (provider, symbol) in vars(facade)["_LAZY_IMPORTS"].items():
        candidate = ledger._source_module_import_route_candidate(
            root,
            facade.__name__,
            name,
            directory_entries={},
            source_index=source_index,
        )
        assert candidate.route == ("symbol", provider, symbol)
        assert candidate.binding_basis == "literal_getattr"

    closure = tuple(
        (module.__name__, Path(module.__file__).relative_to(root).as_posix())
        for module in (facade, temporal)
    )
    assert ledger._source_facade_runtime_projection(root, closure)[0]
    with monkeypatch.context() as changed:
        changed.setitem(
            vars(facade)["_LAZY_IMPORTS"],
            selected[0],
            (query.__name__, selected[1]),
        )
        with pytest.raises(ledger.ConfidenceLedgerError):
            ledger._source_facade_runtime_projection(root, closure)
    with monkeypatch.context() as changed:
        changed.setattr(facade, selected[0], query.query_world_table)
        with pytest.raises(ledger.ConfidenceLedgerError):
            ledger._source_facade_runtime_projection(root, closure)


def test_ir_analytics_guarded_lazy_export_binds_truthfulness_tier_and_keeps_child_owner():
    from polisyos.ir.analytics import TruthfulnessTier as ImportedTruthfulnessTier
    from polisyos.ir.analytics import _truthfulness as truthfulness_module
    from polisyos.ir.analytics import calibration_diagnostics as imported_child

    facade = importlib.import_module("polisyos.ir.analytics")
    root = Path(ledger.__file__).parents[4]
    facade_path = Path(facade.__file__)
    source_index = ledger._AuthorityImportClosureSourceIndex({}, {})
    tree = source_index.parse(facade_path.read_bytes(), filename=facade_path.name)

    def index_tree():
        return ledger._source_module_provider_index(
            root, facade.__name__, tree, directory_entries={}, source_index=source_index
        )

    index = index_tree()
    assert "ANALYTICS_FACADE_EXPORTS" in index.mapping_names
    assert index.providers_by_export["TruthfulnessTier"] == frozenset(
        {"polisyos.ir.analytics._truthfulness"}
    )
    assert index.provider_symbols_by_export["TruthfulnessTier"] == frozenset({"TruthfulnessTier"})
    candidate = ledger._source_module_import_route_candidate(
        root,
        facade.__name__,
        "TruthfulnessTier",
        directory_entries={},
        source_index=ledger._AuthorityImportClosureSourceIndex({}, {}),
    )
    assert candidate.route == (
        "symbol",
        "polisyos.ir.analytics._truthfulness",
        "TruthfulnessTier",
    )
    assert candidate.binding_basis == "literal_getattr"
    assert ImportedTruthfulnessTier is truthfulness_module.TruthfulnessTier
    assert facade.TruthfulnessTier is ImportedTruthfulnessTier

    child_candidate = ledger._source_module_import_route_candidate(
        root,
        facade.__name__,
        "calibration_diagnostics",
        directory_entries={},
        source_index=ledger._AuthorityImportClosureSourceIndex({}, {}),
    )
    assert child_candidate.route == (
        "module",
        "polisyos.ir.analytics.calibration_diagnostics",
        None,
    )
    assert imported_child is importlib.import_module(child_candidate.route[1])

    resolver = next(
        node.func
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id == "resolve_lazy_export"
    )
    resolver.id = "lazy_dir"
    assert "TruthfulnessTier" not in index_tree().providers_by_export
    resolver.id = "resolve_lazy_export"
    assert index_tree() == index


@pytest.mark.parametrize(
    ("mutate", "map_is_recognized"),
    [
        (
            lambda source: source.replace(
                "if name not in ANALYTICS_FACADE_EXPORTS:",
                "if name in ANALYTICS_FACADE_EXPORTS:",
            ),
            False,
        ),
        (
            lambda source: source.replace(
                "if name not in ANALYTICS_FACADE_EXPORTS:",
                "if name not in OTHER_EXPORTS:",
            ),
            False,
        ),
        (
            lambda source: source.replace(
                'if exc.name != f"{__name__}.{name}":',
                'if exc.name == f"{__name__}.{name}":',
            ),
            False,
        ),
        (
            lambda source: source + "\nresolve_lazy_export = lambda *args, **kwargs: None\n",
            False,
        ),
        (lambda source: source + "\nANALYTICS_FACADE_EXPORTS = {}\n", True),
    ],
    ids=[
        "wrong-membership",
        "foreign-guard-map",
        "wrong-exception-guard",
        "rebound-helper",
        "rebound-map",
    ],
)
def test_ir_analytics_guarded_lazy_export_rejects_malformed_or_rebound_source(
    mutate, map_is_recognized
):
    path = Path(importlib.import_module("polisyos.ir.analytics").__file__)
    source = path.read_text(encoding="utf-8")
    tree = ast.parse(mutate(source))
    names = ledger._literal_module_getattr_mapping_names(
        tree, source_module_name="polisyos.ir.analytics"
    )
    assert (names == frozenset({"ANALYTICS_FACADE_EXPORTS"})) is map_is_recognized
    index = ledger._literal_module_getattr_provider_index(
        tree,
        source_module_name="polisyos.ir.analytics",
    )
    assert index.providers_by_export.get("TruthfulnessTier", frozenset()) == frozenset()
    if map_is_recognized:
        assert "TruthfulnessTier" in index.invalid_exports or "*" in index.invalid_exports


def _guarded_lazy_fixture(tmp_path, monkeypatch):
    root = tmp_path / "guarded-lazy-engine"
    package_root = root / "src" / "polisyos"
    ir_root = package_root / "ir"
    facade_root = ir_root / "analytics_fixture"
    facade_root.mkdir(parents=True)
    (package_root / "__init__.py").write_text("", encoding="utf-8")
    (ir_root / "__init__.py").write_text("", encoding="utf-8")
    api_path = ir_root / "api.py"
    api_source = """from importlib import import_module

MAP = {"Mapped": ("polisyos.ir.analytics_fixture_provider", "Mapped")}

def resolve_lazy_export(name, *, namespace, exports):
    module_name, symbol_name = exports[name]
    value = getattr(import_module(module_name), symbol_name)
    namespace[name] = value
    return value
"""
    api = _load_fixture_module(
        root,
        monkeypatch,
        "polisyos.ir.api",
        api_source,
        path=api_path,
    )
    monkeypatch.setattr(sys.modules["polisyos.ir"], "api", api, raising=False)
    facade_path = facade_root / "__init__.py"
    facade_source = """import importlib
from polisyos.ir.api import MAP, resolve_lazy_export

def __getattr__(name):
    if name not in MAP:
        try:
            module = importlib.import_module(f"{__name__}.{name}")
        except ModuleNotFoundError as exc:
            if exc.name != f"{__name__}.{name}":
                raise
        else:
            globals()[name] = module
            return module
    return resolve_lazy_export(name, namespace=globals(), exports=MAP)
"""
    facade_path.write_text(facade_source, encoding="utf-8")
    facade = _load_fixture_package(
        root,
        monkeypatch,
        "polisyos.ir.analytics_fixture",
        facade_path,
    )
    provider_path = ir_root / "analytics_fixture_provider.py"
    provider = _load_fixture_module(
        root,
        monkeypatch,
        "polisyos.ir.analytics_fixture_provider",
        "class Mapped:\n    pass\n",
        path=provider_path,
    )
    return root, facade, facade_path, facade_source, provider


@pytest.mark.parametrize("discovery_only", [False, True])
def test_absent_child_does_not_reparse_fallback_but_keeps_mapped_owner(
    tmp_path, monkeypatch, discovery_only
):
    root, facade, path, _source, provider = _guarded_lazy_fixture(tmp_path, monkeypatch)
    assert not (path.parent / "Mapped.py").exists()

    def unexpected_child_lookup(*args, **kwargs):
        raise AssertionError("a missing child cannot provide a fallback binding")

    monkeypatch.setattr(ledger, "_source_getattr_child_import", unexpected_child_lookup)
    candidate = ledger._source_module_import_route_candidate(
        root,
        facade.__name__,
        "Mapped",
        directory_entries=ledger._ClosureDirectoryEntries(),
        source_index=ledger._AuthorityImportClosureSourceIndex({}, {}),
        discovery_only=discovery_only,
    )
    assert candidate.route == ("symbol", provider.__name__, "Mapped")
    assert candidate.binding_basis == "literal_getattr"


def test_guarded_lazy_child_requires_valid_map_absence_and_preserves_mapped_owner(
    tmp_path, monkeypatch
):
    root, facade, facade_path, _facade_source, provider = _guarded_lazy_fixture(
        tmp_path, monkeypatch
    )
    facade_root = facade_path.parent
    child_path = facade_root / "child.py"
    child_path.write_text("VALUE = 4\n", encoding="utf-8")
    child_name = f"{facade.__name__}.child"
    child = importlib.import_module(child_name)
    facade.__dict__.pop("child", None)
    assert facade.child is child

    child_route = ledger._source_module_import_route_candidate(
        root,
        facade.__name__,
        "child",
        directory_entries={},
        source_index=ledger._AuthorityImportClosureSourceIndex({}, {}),
        discovery_only=True,
    )
    assert child_route.route == ("module", child_name, None)
    strict_child_route = ledger._source_module_import_route_candidate(
        root,
        facade.__name__,
        "child",
        directory_entries={},
        source_index=ledger._AuthorityImportClosureSourceIndex({}, {}),
    )
    assert strict_child_route.route == ("module", child_name, None)
    assert strict_child_route.binding_basis == "loader_child"

    mapped_path = facade_root / "Mapped.py"
    assert not mapped_path.exists()
    mapped_route = ledger._source_module_import_route_candidate(
        root,
        facade.__name__,
        "Mapped",
        directory_entries={},
        source_index=ledger._AuthorityImportClosureSourceIndex({}, {}),
    )
    assert mapped_route.route == (
        "symbol",
        provider.__name__,
        "Mapped",
    )
    assert mapped_route.binding_basis == "literal_getattr"


@pytest.mark.parametrize(
    "mutate",
    [
        lambda source: source + "\nMAP = {}\n",
        lambda source: source.replace("if name not in MAP:", "if name in MAP:"),
    ],
    ids=["rebound-map", "malformed-fallback-guard"],
)
def test_guarded_lazy_child_needs_source_proven_absence_in_discovery_and_strict_routes(
    tmp_path, monkeypatch, mutate
):
    root, facade, facade_path, facade_source, _provider = _guarded_lazy_fixture(
        tmp_path, monkeypatch
    )
    child_path = facade_path.parent / "child.py"
    child_path.write_text("VALUE = 4\n", encoding="utf-8")
    child_name = f"{facade.__name__}.child"
    child = importlib.import_module(child_name)
    facade.__dict__.pop("child", None)
    assert facade.child is child
    facade_path.write_text(mutate(facade_source), encoding="utf-8")

    for discovery_only in (True, False):
        try:
            candidate = ledger._source_module_import_route_candidate(
                root,
                facade.__name__,
                "child",
                directory_entries={},
                source_index=ledger._AuthorityImportClosureSourceIndex({}, {}),
                discovery_only=discovery_only,
            )
        except ledger.ConfidenceLedgerError:
            continue
        assert candidate.route != ("module", child_name, None)


def test_loader_published_child_reaches_actual_module_consumer(loader_child_case, monkeypatch):
    root, package, child = loader_child_case
    consumer = _load_fixture_module(
        root,
        monkeypatch,
        "polisyos.loader_child_consumer",
        f"from {package.__name__} import child\nRESULT = child.VALUE\n",
    )
    assert consumer.child is child
    assert consumer.child.VALUE == 4
    assert consumer.RESULT == 4
    closure = tuple(
        (module.__name__, Path(module.__file__).relative_to(root).as_posix())
        for module in (package, child, consumer)
    )
    projection, supplemental = ledger._source_facade_runtime_projection(root, closure)
    assert projection
    assert all(name.startswith("polisyos.") for name, _relative in supplemental)


def test_loader_child_candidate_does_not_authorize_coherent_wrong_literal(
    loader_child_case, monkeypatch
):
    root, package, child = loader_child_case
    fake = types.ModuleType(child.__name__)
    fake.__file__, fake.__spec__, fake.__loader__ = child.__file__, child.__spec__, child.__loader__
    fake.__package__ = child.__package__
    fake.VALUE = 99
    monkeypatch.setattr(package, "child", fake)
    monkeypatch.setattr(package, "VALUE", 99)
    sys.modules[child.__name__] = fake
    try:
        # This metadata names a source candidate; it proves neither execution
        # history nor agreement of the consumer's actual scalar read.
        assert _candidate(root, package, "child").binding_basis == "loader_child"
        consumer = _load_fixture_module(
            root,
            monkeypatch,
            "polisyos.loader_forged_consumer",
            f"from {package.__name__} import child\nRESULT = child.VALUE\n",
        )
        assert consumer.RESULT == package.VALUE == fake.VALUE == 99
        assert Path(fake.__file__).read_text(encoding="utf-8") == "VALUE = 4\n"
        closure = tuple(
            (module.__name__, Path(module.__file__).relative_to(root).as_posix())
            for module in (package, fake, consumer)
        )
        with pytest.raises(
            ledger.ConfidenceLedgerError, match="selected source literal binding differs"
        ):
            ledger._source_facade_runtime_projection(root, closure)
    finally:
        sys.modules[child.__name__] = child


def test_loader_child_declaration_cannot_come_from_unreachable_branch(loader_child_case):
    root, package, child = loader_child_case
    source = _LOADER_PACKAGE_SOURCE.replace(
        "from .child import VALUE", "if False:\n    from .child import VALUE"
    )
    Path(package.__file__).write_text(source, encoding="utf-8")
    assert package.child is child
    with pytest.raises(ledger.ConfidenceLedgerError):
        _candidate(root, package, "child")


@pytest.mark.parametrize("shape", ["flat", "nested"])
def test_loader_child_long_immutable_literal_is_checked_without_folding_budget_escape(
    loader_child_case, monkeypatch, shape
):
    root, package, child = loader_child_case
    expected = tuple(range(100)) if shape == "flat" else (tuple(range(50)), tuple(range(50, 100)))
    path = Path(child.__file__)
    source = f"VALUE = {expected!r}\n"
    path.write_text(source, encoding="utf-8")
    assert len(tuple(ast.walk(ast.parse(source).body[0].value))) > 80
    child.__spec__.loader.exec_module(child)
    package.__spec__.loader.exec_module(package)
    consumer_source = f"from {package.__name__} import child\nRESULT = child.VALUE\n"
    consumer = _load_fixture_module(
        root, monkeypatch, "polisyos.loader_long_consumer", consumer_source
    )
    assert expected == consumer.RESULT
    closure = tuple(
        (module.__name__, Path(module.__file__).relative_to(root).as_posix())
        for module in (package, child, consumer)
    )
    assert ledger._source_facade_runtime_projection(root, closure)[0]
    fake = types.ModuleType(child.__name__)
    fake.__dict__.update(vars(child))
    fake.VALUE = (
        (*expected[:-1], 999) if shape == "flat" else (expected[0], (*expected[1][:-1], 999))
    )
    monkeypatch.setattr(package, "child", fake)
    monkeypatch.setattr(package, "VALUE", fake.VALUE)
    sys.modules[child.__name__] = fake
    try:
        assert _candidate(root, package, "child").binding_basis == "loader_child"
        forged_consumer = _load_fixture_module(
            root, monkeypatch, "polisyos.loader_long_consumer", consumer_source
        )
        assert forged_consumer.RESULT == fake.VALUE != expected
        with pytest.raises(
            ledger.ConfidenceLedgerError, match="selected source literal binding differs"
        ):
            ledger._source_facade_runtime_projection(root, closure)
    finally:
        sys.modules[child.__name__] = child


def test_loader_published_child_refuses_foreign_cached_module(loader_child_case, monkeypatch):
    root, package, child = loader_child_case
    foreign = types.ModuleType(child.__name__)
    foreign.VALUE = 99
    monkeypatch.setattr(package, "child", foreign)
    assert package.child.VALUE == 99
    with pytest.raises(ledger.ConfidenceLedgerError):
        _candidate(root, package, "child")


def test_loader_published_child_refuses_forged_origin(loader_child_case, monkeypatch):
    root, package, child = loader_child_case
    monkeypatch.setattr(child.__spec__, "origin", package.__file__)
    with pytest.raises(ledger.ConfidenceLedgerError):
        _candidate(root, package, "child")


def test_loader_published_child_requires_current_source_import(loader_child_case):
    root, package, child = loader_child_case
    path = Path(package.__file__)
    path.write_text(
        _LOADER_PACKAGE_SOURCE.replace("from .child import VALUE", "VALUE = 4"), encoding="utf-8"
    )
    assert package.child is child
    with pytest.raises(ledger.ConfidenceLedgerError):
        _candidate(root, package, "child")
    path.write_text(_LOADER_PACKAGE_SOURCE, encoding="utf-8")
    assert _candidate(root, package, "child").binding_basis == "loader_child"


def test_loader_published_child_does_not_override_competing_lazy_source(loader_child_case):
    root, package, _child = loader_child_case
    changed = _LOADER_PACKAGE_SOURCE.replace('{"Remote"}', '{"Remote", "child"}')
    Path(package.__file__).write_text(changed, encoding="utf-8")
    candidate = _candidate(root, package, "child")
    assert candidate.binding_basis == "literal_getattr"
    assert candidate.route == ("symbol", package.__name__ + ".remote", "child")
    assert candidate.package_initializer_effect_unknown is True


_DATACLASS_BASE_SOURCE = """from __future__ import annotations
from dataclasses import dataclass

@dataclass(frozen=True)
class First:
    value: int = 4

@dataclass(frozen=True)
class Second:
    value: int = 99
"""

_DATACLASS_CHILD_SOURCE = '''from __future__ import annotations
from dataclasses import dataclass
from polisyos.dataclass_base_fixture import First as Base

@dataclass(frozen=True)
class Child(Base):
    """A fieldless source-owned extension."""
'''


@pytest.mark.integration
def test_retained_audit_verification_report_uses_held_named_factories(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Reconcile the stock Audit consumer and refuse altered factory provenance."""
    import sys
    from dataclasses import fields

    from polisyos.core.audit import models, verifier
    from polisyos.runtime.quality import confidence_ledger as ledger

    host = sys.modules.get("_polisyos_early_host")
    if host is None:
        pytest.skip("requires the selected early authority launcher")
    host.handoff_if_ready()
    root = ledger._loaded_policy_engine_root()
    analysis = ledger._IntegrityAnalysisContext()
    observed = ledger._n5_locked_optional_imports(root, analysis)
    assert observed is not None
    modules = (models, verifier)
    closure = tuple(
        (module.__name__, Path(module.__file__).relative_to(root).as_posix()) for module in modules
    )
    for module, (name, relative) in zip(modules, closure, strict=True):
        assert observed.retains_repository_source(module, name, Path(relative))
    assert models.VerificationReport is verifier.VerificationReport
    assert models.StepResult is verifier.StepResult
    importer = observed.capture.completed(verifier.__name__)
    [event] = [
        item
        for item in observed.events[(verifier.__name__, models.__name__)]
        if item.caller_code is importer.code and "VerificationReport" in item.requested_exports
    ]
    observed.capture.assert_import_binding(
        event, importer_attribute="VerificationReport", provider_export="VerificationReport"
    )

    items = {item.name: item for item in fields(models.VerificationReport)}
    labels = {
        "package_integrity": "Package Integrity",
        "cas_integrity": "CAS Integrity",
        "signature_verification": "Signature Verification",
        "provenance_validation": "Provenance Validation",
        "dependency_completeness": "Dependency Completeness",
        "slsa_verification": "SLSA Verification",
    }
    assert items["verified_at"].default_factory is models.utc_now
    for key in ("verified_at", *labels):
        factory = items[key].default_factory
        assert observed.capture.completed_binding(models.__name__, factory.__name__) is factory

    def project() -> tuple[str, tuple[tuple[str, str], ...]]:
        return ledger._source_facade_runtime_projection(
            root, closure, n5_recorded_optional_imports=observed
        )

    refusal = r"decorated direct source binding is unresolved: .*\.VerificationReport"
    token = ledger._ACTIVE_INTEGRITY_ANALYSIS.set(analysis)
    try:
        first = project()
        rows = json.loads(first[0])["bindings"]
        assert any(
            row["provider"] == models.__name__
            and row["attribute"] == "VerificationReport"
            and row["selected"] == "true"
            and any(owner["module"] == verifier.__name__ for owner in row["importers"])
            for row in rows
        )
        with monkeypatch.context() as mutation:
            mutation.delitem(observed.events, (models.__name__, "datetime"))
            with pytest.raises(ledger.ConfidenceLedgerError, match=refusal):
                project()
        with monkeypatch.context() as mutation:
            mutation.setattr(
                items["package_integrity"],
                "default_factory",
                items["cas_integrity"].default_factory,
            )
            with pytest.raises(ledger.ConfidenceLedgerError, match=refusal):
                project()
        with monkeypatch.context() as mutation:

            def call_is_forbidden(*_args: object, **_kwargs: object) -> None:
                pytest.fail("factory qualification must not invoke its live constructor")

            mutation.setattr(models.StepResult, "__init__", call_is_forbidden)
            with pytest.raises(
                ledger.ConfidenceLedgerError,
                match=r"decorated direct source binding is unresolved: .*\.(StepResult|VerificationReport)",
            ):
                project()
        assert project() == first
        analysis.assert_sources_unchanged()
    finally:
        ledger._ACTIVE_INTEGRITY_ANALYSIS.reset(token)

    first_report, second_report = (models.VerificationReport("/package") for _ in range(2))
    assert first_report.verified_at.microsecond == second_report.verified_at.microsecond == 0
    for name, label in labels.items():
        left, right = getattr(first_report, name), getattr(second_report, name)
        assert type(left) is type(right) is models.StepResult
        assert left.step_name == right.step_name == label
        assert left is not right and left.details is not right.details


def test_dataclass_factory_proof_reopens_holders_without_calling_factory(tmp_path: Path) -> None:
    product = Path(__file__).resolve().parents[4]
    program = r'''
from dataclasses import fields
import hashlib
import importlib.util
from pathlib import Path
import sys
import types

product, root = (Path(argument).resolve() for argument in sys.argv[1:])
site = Path(sys.prefix) / "lib/python3.14/site-packages"
sys.path[:0] = [str(root), str(product / "src"), str(site)]
plain_imports = sys.meta_path[:]

def load_source(name, relative):
    spec = importlib.util.spec_from_file_location(name, product / relative)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module

ledger = load_source("_factory_fixture_ledger", "src/polisyos/runtime/quality/confidence_ledger.py")
recorder = load_source("_factory_fixture_recorder", "tools/loaded_execution_capture.py")
sys.meta_path[:] = plain_imports

provider_name = "tools._factory_witness"
consumer_name = "tools._factory_consumer"
sources = {
    "tools": b"",
    provider_name: b"""from __future__ import annotations
from dataclasses import dataclass, field, field as restored_field
from datetime import UTC, datetime
from typing import Generic as Base, TypeVar as Parameter

P = Parameter("P")
Q = Parameter("Q", int, str)
R = Parameter("R")
globals()["R"] = Parameter("R", default=int)
opaque_calls = []
LIMIT = 8

class Opaque:
    def __class_getitem__(cls, parameter):
        opaque_calls.append(parameter)
        return object

def stamp() -> str:
    raise AssertionError((UTC, datetime))

def needs_argument(value=1):
    return value

@dataclass(frozen=True, slots=True)
class Local:
    instant: str = field(default_factory=stamp)

@dataclass
class Inline:
    instant: str = field(default_factory=lambda: "never accepted")

@dataclass
class NonzeroArity:
    instant: str = field(default_factory=needs_argument)

@dataclass
class LocalStep:
    label: str
    details: list[str] = field(default_factory=list)

def local_step():
    return LocalStep(label="selected")

original_field = restored_field
class_field_calls = []

def temporary_field(*args, **kwargs):
    class_field_calls.append("initializer")
    return original_field(*args, **kwargs)

restored_field = temporary_field

@dataclass
class RestoredAliasStep:
    label: str
    details: list[str] = restored_field(default_factory=list)

restored_field = original_field

def restored_alias_step():
    return RestoredAliasStep(label="restored")

def dynamic_step():
    return LocalStep(label=LIMIT)

@dataclass
class HookedStep:
    label: str
    def __post_init__(self):
        opaque_calls.append(self.label)

def hooked_step():
    return HookedStep(label="unexpected")

@dataclass(frozen=True)
class SimplePlan:
    entries: tuple[str, ...] = ()
    def explain(self) -> tuple[str, ...]:
        return self.entries

@dataclass(frozen=True)
class CallbackPlan:
    entries: tuple[str, ...] = ()
    def __post_init__(self):
        opaque_calls.append("unexpected callback")

@dataclass
class WithDirectPlan:
    plan: SimplePlan = field(default_factory=SimplePlan)

@dataclass(frozen=True)
class RequiredPlan:
    field_name: str

@dataclass
class WithRequiredArgument:
    plan: RequiredPlan = field(default_factory=RequiredPlan)

@dataclass
class WithCallbackPlan:
    plan: CallbackPlan = field(default_factory=CallbackPlan)

@dataclass
class LocalConstructor:
    step: LocalStep = field(default_factory=local_step)

@dataclass
class DynamicConstructor:
    step: LocalStep = field(default_factory=dynamic_step)

@dataclass
class HookedConstructor:
    step: HookedStep = field(default_factory=hooked_step)

@dataclass
class RestoredAliasConstructor:
    step: RestoredAliasStep = field(default_factory=restored_alias_step)

restored_field = temporary_field

@dataclass
class RestoredOuterConstructor:
    step: LocalStep = restored_field(default_factory=local_step)

restored_field = original_field

@dataclass
class LocalGeneric(Base[P]):
    instant: str = field(default_factory=stamp)
    def identity(self, value: P) -> P:
        return value

@dataclass
class Constrained(Base[Q]):
    instant: str = "old"

@dataclass
class DefaultRebound(Base[R]):
    instant: str = "old"

@dataclass
class ExtraBase(Base[P], object):
    instant: str = "old"

@dataclass
class OpaqueGeneric(Opaque[P]):
    instant: str = "old"

@dataclass(frozen=True)
class InlineParameters[A, B]:
    first: A
    second: B

@dataclass
class BoundedInline[A: int]:
    value: A

@dataclass
class DefaultedInline[A = int]:
    value: A

class PlainBase:
    pass

@dataclass
class InlineWithBase[A](PlainBase):
    value: A

@dataclass
class InlineWithMethod[A]:
    value: A
    def current(self):
        return self.value
""",
    consumer_name: b"""from __future__ import annotations
from dataclasses import dataclass, field
from tools import _factory_witness as defaults
from tools._factory_witness import LIMIT as BEFORE
from tools._factory_witness import stamp as selected

BEFORE_ALIAS = BEFORE
initializations = []

def prepare_defaults():
    globals().update({"LATER_IMPORT": defaults.LIMIT, "LATER_ALIAS": defaults.LIMIT})
    initializations.append("initializer")

prepare_defaults()

@dataclass
class Imported:
    instant: str = field(default_factory=selected)

@dataclass
class EarlierDefaults:
    direct: int = BEFORE
    option: int = field(default=BEFORE_ALIAS)

@dataclass
class ReadBeforeImport:
    value: int = LATER_IMPORT

@dataclass
class ReadBeforeAlias:
    value: int = field(default=LATER_ALIAS)

from tools._factory_witness import LIMIT as LATER_IMPORT
LATER_ALIAS = BEFORE
""",
}
roster = {}
for name, data in sources.items():
    path = Path("tools/__init__.py") if name == "tools" else Path(*name.split(".")).with_suffix(".py")
    (root / path).parent.mkdir(parents=True, exist_ok=True)
    (root / path).write_bytes(data)
    roster[name] = recorder.ExpectedSource(path.as_posix(), hashlib.sha256(data).hexdigest())
assert "tools" not in sys.modules
capture = recorder.SourceExecutionCapture(
    root,
    roster,
    exports={provider_name: {"stamp", "LIMIT", "P", "Q", "R", "LocalGeneric", "Constrained",
                             "DefaultRebound", "ExtraBase", "OpaqueGeneric", "LocalStep",
                             "local_step", "dynamic_step", "HookedStep", "hooked_step",
                             "RestoredAliasStep", "restored_alias_step",
                             "SimplePlan", "CallbackPlan", "RequiredPlan",
                             "InlineParameters", "BoundedInline", "DefaultedInline",
                             "InlineWithBase", "InlineWithMethod"}},
)
capture.install()
provider, consumer = (importlib.import_module(name) for name in (provider_name, consumer_name))
assert fields(provider.Local)[0].default_factory is provider.stamp
assert fields(consumer.Imported)[0].default_factory is provider.stamp
analysis = ledger._IntegrityAnalysisContext()

def retained():
    return ledger._N5LockedOptionalImports(root, analysis, capture, lambda _: None)

def route(module, name, recorded):
    token = ledger._ACTIVE_INTEGRITY_ANALYSIS.set(analysis)
    try:
        return ledger._source_module_import_route(
            root, module, name, directory_entries={},
            source_index=ledger._AuthorityImportClosureSourceIndex(
                {}, {}, n5_recorded_optional_imports=recorded,
            ),
        )
    finally:
        ledger._ACTIVE_INTEGRITY_ANALYSIS.reset(token)

def refuse(module, name, recorded):
    try:
        route(module, name, recorded)
    except ledger.ConfidenceLedgerError as exc:
        assert exc.code == "canonical_loaded_runtime_mismatch"
        assert "decorated direct source binding is unresolved" in exc.detail
    else:
        raise AssertionError(f"unqualified dataclass binding accepted: {name}")

observed = retained()
assert consumer.initializations == ["initializer"]
assert consumer.EarlierDefaults(8, 8) == consumer.EarlierDefaults()
assert consumer.ReadBeforeImport().value == consumer.ReadBeforeAlias().value == provider.LIMIT
assert route(consumer_name, "EarlierDefaults", observed) == ("symbol", consumer_name, "EarlierDefaults")
for delayed in ("ReadBeforeImport", "ReadBeforeAlias"):
    refuse(consumer_name, delayed, observed)
assert consumer.initializations == ["initializer"]

refuse(provider_name, "Local", None)
refuse(provider_name, "LocalGeneric", None)
refuse(provider_name, "Inline", observed)
refuse(provider_name, "NonzeroArity", observed)
refuse(provider_name, "DynamicConstructor", observed)
refuse(provider_name, "HookedConstructor", observed)
assert route(provider_name, "LocalConstructor", observed) == (
    "symbol", provider_name, "LocalConstructor"
)
assert fields(provider.LocalConstructor)[0].default_factory is provider.local_step
assert route(provider_name, "WithDirectPlan", observed) == (
    "symbol", provider_name, "WithDirectPlan"
)
assert fields(provider.WithDirectPlan)[0].default_factory is provider.SimplePlan
refuse(provider_name, "WithDirectPlan", None)
refuse(provider_name, "WithRequiredArgument", observed)
refuse(provider_name, "WithCallbackPlan", observed)
selected_plan = fields(provider.WithDirectPlan)[0]
selected_plan.default_factory = provider.CallbackPlan
try:
    refuse(provider_name, "WithDirectPlan", retained())
finally:
    selected_plan.default_factory = provider.SimplePlan
def unexpected_allocate(cls):
    raise AssertionError("a factory must not run during identity reconciliation")
provider.SimplePlan.__new__ = staticmethod(unexpected_allocate)
try:
    refuse(provider_name, "WithDirectPlan", retained())
finally:
    del provider.SimplePlan.__new__
import builtins
calls = []
def unexpected_builder(*args, **kwargs):
    calls.append("builder")
    raise AssertionError("the module's substituted class builder must never run")
class UnobservedMetadata:
    def __get__(self, instance, owner):
        calls.append("descriptor")
        raise AssertionError("the verifier must read passive class state")

for slot in ("__dataclass_fields__", "__dataclass_params__"):
    original_slot = vars(provider.SimplePlan)[slot]
    setattr(provider.SimplePlan, slot, UnobservedMetadata())
    try:
        refuse(provider_name, "WithDirectPlan", retained())
        assert not calls
    finally:
        setattr(provider.SimplePlan, slot, original_slot)
original_builtins = provider.__builtins__
provider.__builtins__ = {**vars(builtins), "__build_class__": unexpected_builder}
try:
    refuse(provider_name, "WithDirectPlan", retained())
    refuse(provider_name, "LocalConstructor", retained())
    assert calls == []
finally:
    provider.__builtins__ = original_builtins
assert route(provider_name, "WithDirectPlan", retained())[2] == "WithDirectPlan"
assert provider.opaque_calls == [provider.P]
assert provider.restored_field is provider.field
assert provider.class_field_calls == ["initializer", "initializer"]
assert fields(provider.RestoredAliasStep)[1].default_factory is list
assert fields(provider.RestoredOuterConstructor)[0].default_factory is provider.local_step
refuse(provider_name, "RestoredOuterConstructor", observed)
refuse(provider_name, "RestoredAliasConstructor", observed)
assert provider.class_field_calls == ["initializer", "initializer"]

original_init = provider.LocalStep.__init__
def forbidden_init(*args, **kwargs):
    provider.opaque_calls.append("constructor invoked")
    raise AssertionError("the outer holder proof must not call its default factory")

try:
    provider.LocalStep.__init__ = forbidden_init
    refuse(provider_name, "LocalConstructor", observed)
finally:
    provider.LocalStep.__init__ = original_init
assert provider.opaque_calls == [provider.P]
assert route(provider_name, "LocalConstructor", observed) == (
    "symbol", provider_name, "LocalConstructor"
)
assert route(provider_name, "Local", observed) == ("symbol", provider_name, "Local")
assert route(consumer_name, "Imported", observed) == ("symbol", consumer_name, "Imported")
assert provider.Local(instant="old").instant == consumer.Imported(instant="old").instant == "old"
generic_route = ("symbol", provider_name, "LocalGeneric")
assert route(provider_name, "LocalGeneric", observed) == generic_route
assert provider.LocalGeneric[int](instant="old").identity(7) == 7
assert fields(provider.LocalGeneric)[0].default_factory is provider.stamp
for unsupported in ("Constrained", "DefaultRebound", "ExtraBase", "OpaqueGeneric"):
    refuse(provider_name, unsupported, observed)
assert provider.opaque_calls == [provider.P]

inline_route = ("symbol", provider_name, "InlineParameters")
assert route(provider_name, "InlineParameters", observed) == inline_route
assert provider.InlineParameters[int, str](1, "x").second == "x"
refuse(provider_name, "InlineParameters", None)
for unsupported in ("BoundedInline", "DefaultedInline", "InlineWithBase", "InlineWithMethod"):
    refuse(provider_name, unsupported, observed)
without_dataclass = retained()
without_dataclass.events.pop((provider_name, "dataclasses"))
refuse(provider_name, "InlineParameters", without_dataclass)

without_typing = retained()
without_typing.events.pop((provider_name, "typing"))
refuse(provider_name, "LocalGeneric", without_typing)

generic = provider.LocalGeneric
original_bases = generic.__orig_bases__
foreign = provider.Parameter("P")
generic.__orig_bases__ = (provider.Base[foreign],)
generic.__parameters__ = (foreign,)
refuse(provider_name, "LocalGeneric", observed)
generic.__orig_bases__ = original_bases
generic.__parameters__ = (provider.P,)
provider.P.__typing_prepare_subst__ = object()
try:
    refuse(provider_name, "LocalGeneric", observed)
finally:
    del provider.P.__typing_prepare_subst__
original_hook = vars(provider.Base)["__init_subclass__"]
provider.Base.__init_subclass__ = classmethod(lambda cls: provider.opaque_calls.append(cls))
refuse(provider_name, "LocalGeneric", observed)
provider.Base.__init_subclass__ = original_hook
assert provider.opaque_calls == [provider.P]
assert route(provider_name, "LocalGeneric", observed) == generic_route

without_clock = retained()
without_clock.events.pop((provider_name, "datetime"))
refuse(provider_name, "Local", without_clock)
without_import = retained()
without_import.events.pop((consumer_name, provider_name))
refuse(consumer_name, "Imported", without_import)

default = fields(provider.Local)[0]
default.default_factory = list
refuse(provider_name, "Local", observed)
default.default_factory = provider.stamp
code = provider.stamp.__code__
provider.stamp.__code__ = code.replace()
refuse(provider_name, "Local", observed)
provider.stamp.__code__ = code
assert route(provider_name, "Local", observed) == ("symbol", provider_name, "Local")

replacement = types.FunctionType(code, provider.stamp.__globals__, "stamp")
provider.stamp = replacement
refuse(provider_name, "Local", observed)
assert capture.failure_reason == "retained_export_changed"
'''
    result = subprocess.run(  # noqa: S603 - fixed local interpreter and source fixture
        [sys.executable, "-I", "-S", "-B", "-c", program, str(product), str(tmp_path)],
        capture_output=True,
        text=True,
        check=False,
        timeout=25,
    )
    assert result.returncode == 0, result.stdout + result.stderr


@pytest.mark.integration
def test_retained_linear_migration_dataclass_inline_parameters(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Bind the selected inline-generic class and run a real migration with it."""
    host = sys.modules.get("_polisyos_early_host")
    if host is None:
        pytest.skip("requires the selected early authority launcher")

    engine = importlib.import_module("polisyos.common.migrations._engine")
    host.handoff_if_ready()
    root = ledger._loaded_policy_engine_root()
    analysis = ledger._IntegrityAnalysisContext()
    observed = ledger._n5_locked_optional_imports(root, analysis)
    assert observed is not None, sys.__dict__["_polisyos_loaded_host_v1"]["last_owner_diagnostic"]
    selected = engine.LinearMigrationProfile
    expected = ("symbol", engine.__name__, "LinearMigrationProfile")
    refusal = r"decorated direct source binding is unresolved: .*\.LinearMigrationProfile"

    def route(
        recorded: ledger._N5LockedOptionalImports | None,
    ) -> tuple[str, str, str | None] | None:
        token = ledger._ACTIVE_INTEGRITY_ANALYSIS.set(analysis)
        try:
            return ledger._source_module_import_route(
                root,
                engine.__name__,
                "LinearMigrationProfile",
                directory_entries={},
                source_index=ledger._AuthorityImportClosureSourceIndex(
                    {}, {}, n5_recorded_optional_imports=recorded
                ),
            )
        finally:
            ledger._ACTIVE_INTEGRITY_ANALYSIS.reset(token)

    assert selected is observed.capture.completed_binding(engine.__name__, "LinearMigrationProfile")
    assert tuple(parameter.__name__ for parameter in selected.__type_params__) == (
        "PayloadT",
        "EdgeT",
    )
    assert selected.__type_params__[0] is not engine.PayloadT
    assert selected.__type_params__[1] is not engine.EdgeT
    with pytest.raises(ledger.ConfidenceLedgerError, match=refusal):
        route(None)
    assert route(observed) == expected

    profile = selected[list[int], int](
        prepare=lambda value, _artifact: (value, "1.0"),
        no_op=list,
        edge_target=lambda _edge: "2.0",
        apply_step=lambda value, edge, _artifact, _old, _new: [*value, edge],
    )
    assert engine.run_linear_migration(
        [2],
        artifact="policy",
        target_version="2.0",
        edge_lookup=lambda artifact, source: 7 if (artifact, source) == ("policy", "1.0") else None,
        profile=profile,
    ) == [2, 7]

    with monkeypatch.context() as mutation:
        mutation.delitem(observed.events, (engine.__name__, "dataclasses"))
        with pytest.raises(ledger.ConfidenceLedgerError, match=refusal):
            route(observed)
    with monkeypatch.context() as mutation:
        mutation.setattr(engine, "dataclass", lambda **_kwargs: lambda cls: cls)
        with pytest.raises(ledger.ConfidenceLedgerError, match=refusal):
            route(observed)
    with monkeypatch.context() as mutation:
        mutation.setattr(selected, "__type_params__", selected.__type_params__[::-1])
        with pytest.raises(ledger.ConfidenceLedgerError, match=refusal):
            route(observed)
    assert route(observed) == expected

    session = sys.__dict__["_polisyos_loaded_host_v1"]
    selector = session["external_source_selector"]
    wheel_directory = selector._wheel_directory
    read_limit_bytes = selector._read_limit_bytes
    native_profile = session["native_capture_profile"]
    mib = 1024 * 1024
    assert (
        wheel_directory is not None
        and native_profile == "locked_wheel_providers"
        and type(read_limit_bytes) is int
        and read_limit_bytes > 0
        and read_limit_bytes % mib == 0
    ), "isolated negative probe requires the admitted retained-wheel host profile"
    child_report = tmp_path / "retained-linear-migration-negative.xml"
    isolated = subprocess.run(
        [
            str(root / "tools/authority"),
            "--wheel-dir",
            str(wheel_directory),
            "--native-profile",
            native_profile.replace("_", "-"),
            "--local-wheel-read-mib",
            str(read_limit_bytes // mib),
            "test",
            f"{Path(__file__).resolve()}::test_retained_linear_migration_rejects_replacement_in_isolated_process",
            "--junitxml",
            str(child_report),
        ],
        cwd=root,
        capture_output=True,
        text=True,
        check=False,
        timeout=300,
    )
    report = ElementTree.parse(child_report).getroot() if child_report.is_file() else None
    suite = (
        report
        if report is not None and report.tag == "testsuite"
        else report.find(".//testsuite")
        if report is not None
        else None
    )
    cases = [] if report is None else report.findall(".//testcase")
    assert (
        isolated.returncode == 0
        and report is not None
        and suite is not None
        and suite.get("tests") == "1"
        and suite.get("failures") == "0"
        and suite.get("errors") == "0"
        and suite.get("skipped") == "0"
        and len(cases) == 1
        and cases[0].get("name")
        == "test_retained_linear_migration_rejects_replacement_in_isolated_process"
        and all(cases[0].find(kind) is None for kind in ("failure", "error", "skipped"))
    ), (
        "isolated retained-wheel negative probe did not complete exactly once without skips:\n"
        f"rc={isolated.returncode}\n"
        f"report={ElementTree.tostring(report, encoding='unicode') if report is not None else 'missing'}\n"
        f"stdout:\n{isolated.stdout}\nstderr:\n{isolated.stderr}"
    )
    assert observed.capture.failure_reason is None


@pytest.mark.integration
def test_retained_linear_migration_rejects_replacement_in_isolated_process(
    request: pytest.FixtureRequest,
) -> None:
    """Latch an irreversible source-binding refusal in its own authority process."""
    host = sys.modules.get("_polisyos_early_host")
    if host is None:
        pytest.skip("requires the selected early authority launcher")
    if len(request.session.items) != 1:
        pytest.skip("destructive source-replacement probe requires its own process")

    engine = importlib.import_module("polisyos.common.migrations._engine")
    host.handoff_if_ready()
    root = ledger._loaded_policy_engine_root()
    analysis = ledger._IntegrityAnalysisContext()
    observed = ledger._n5_locked_optional_imports(root, analysis)
    assert observed is not None, sys.__dict__["_polisyos_loaded_host_v1"]["last_owner_diagnostic"]
    selected = engine.LinearMigrationProfile
    refusal = r"decorated direct source binding is unresolved: .*\.LinearMigrationProfile"
    token = ledger._ACTIVE_INTEGRITY_ANALYSIS.set(analysis)
    try:
        # A different dataclass with the same visible fields must still be refused.
        substitute = engine.dataclass(frozen=True)(
            type(
                selected.__name__,
                (),
                {"__module__": engine.__name__, "__annotations__": dict(selected.__annotations__)},
            )
        )
        assert tuple(item.name for item in fields(substitute)) == tuple(
            item.name for item in fields(selected)
        )
        engine.LinearMigrationProfile = substitute
        with pytest.raises(ledger.ConfidenceLedgerError, match=refusal):
            ledger._source_module_import_route(
                root,
                engine.__name__,
                "LinearMigrationProfile",
                directory_entries={},
                source_index=ledger._AuthorityImportClosureSourceIndex(
                    {}, {}, n5_recorded_optional_imports=observed
                ),
            )
    finally:
        ledger._ACTIVE_INTEGRITY_ANALYSIS.reset(token)
    assert observed.capture.failure_reason == "retained_export_changed"


@pytest.mark.integration
def test_retained_governance_pass_facade_binds_both_lazy_owners(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Read both loaded package routes and run their real pass implementations."""
    host = sys.modules.get("_polisyos_early_host")
    if host is None:
        pytest.skip("requires the selected early authority launcher")
    host.handoff_if_ready()
    from polisyos.core import governance
    from polisyos.core.governance import passes as facade
    from polisyos.core.governance.passes import legal_pass, safety_pass
    from polisyos.core.governance.profiles import ValidationProfile
    from polisyos.ir.governance.policy_spec import InterventionSpec, PolicySpec
    from polisyos.ir.governance.problem_frame import ProblemDomain, ProblemFrame
    from polisyos.ir.loading.norm_pack import NormPack, NormRef, NormRule, RuleType
    from polisyos.ir.model_layer.model_spec import ModelSpec
    from polisyos.ir.model_layer.types import SelectorOperator
    from polisyos.ir.trinity import TrinityBundle

    root = ledger._loaded_policy_engine_root()
    assert Path(__file__).resolve().is_relative_to(root / "tests")
    modules = (facade, legal_pass, safety_pass)
    closure = tuple(
        (module.__name__, Path(module.__file__).relative_to(root).as_posix()) for module in modules
    )
    analysis = ledger._IntegrityAnalysisContext()
    observed = ledger._n5_locked_optional_imports(root, analysis)
    assert observed is not None
    capture = observed.capture
    for module, (name, relative) in zip(modules, closure, strict=True):
        assert observed.retains_repository_source(module, name, Path(relative))
    getter_code = facade.__getattr__.__code__
    initializer = capture.completed(facade.__name__).code
    assert capture._code_belongs_to(initializer, getter_code)
    routes = (("LegalPass", legal_pass), ("SafetyPass", safety_pass))
    before = len(capture.import_events())
    selected = {name: getattr(facade, name) for name, _ in routes}
    events = capture.import_events()[before:]
    for name, owner in routes:
        assert not any(
            row.caller_code is initializer
            for row in observed.events.get((facade.__name__, owner.__name__), ())
        )
        assert name not in vars(facade)
        assert selected[name] is getattr(governance, name) is vars(owner)[name]
        assert capture.completed_binding(owner.__name__, name) is selected[name]
        [event] = [
            row for row in events if row.caller_code is getter_code and row.provider is owner
        ]
        capture._check_import_event_anchor(event)
        assert event.importer is facade and event.returned is owner
        assert event.route == "import_module" and event.requested_exports == ()

    def unexpected_import(*_args: object, **_kwargs: object) -> None:
        pytest.fail("an absent governance export attempted an import")

    with monkeypatch.context() as mutation:
        mutation.setattr(facade, "_import_module", unexpected_import)
        with pytest.raises(AttributeError, match="has no attribute 'unknown_pass'"):
            facade.__getattr__("unknown_pass")

    norms = NormPack(
        pack_id="selected-pack",
        jurisdiction="EU",
        effective_date="2024-01-01",
        norms=[
            NormRule(
                norm_id="selected-norm",
                provision_refs=[NormRef(provision_id="p1", source_document="example")],
                rule_type=RuleType.OBLIGATION,
                description="Selected pass scope",
                backend_refs=["ast"],
            )
        ],
    )
    ir = TrinityBundle(
        problem_frame=ProblemFrame(problem_id="problem_1", domain=ProblemDomain.FISCAL),
        policy_spec=PolicySpec(
            policy_id="policy_1",
            interventions=[
                InterventionSpec(
                    intervention_id="tax_subsidy_1",
                    kind="tax_subsidy",
                    target={
                        "kind": "predicate",
                        "field": "id",
                        "operator": SelectorOperator.EQUALS,
                        "value": "all",
                    },
                    schedule={"start_step": 0, "duration_steps": 1},
                    params={"rate": "0.1"},
                )
            ],
        ),
        model_spec=ModelSpec(model_id="model_1", data_snapshot_ref="sha256:" + "0" * 64),
    )
    context = facade.PassContext(
        ir=ir,
        state={"norm_pack": norms},
        registry_bundle={"mechanisms": {"other": {}}},
        profile=ValidationProfile.strict(),
        run_id="selected-governance",
    )
    legal = selected["LegalPass"]()
    [legal_issue] = legal.validate(context)
    assert (legal_issue.pass_id, legal_issue.code, legal_issue.severity) == (
        "legal",
        "NORM_NOT_IMPLEMENTED",
        facade.IssueSeverity.INFO,
    )
    assert legal.validate(replace(context, profile=ValidationProfile.fast())) == []
    safety = selected["SafetyPass"]()
    [safety_issue] = safety.validate(context)
    assert (safety_issue.pass_id, safety_issue.code, safety_issue.severity) == (
        "safety",
        "UNKNOWN_MECHANISM",
        facade.IssueSeverity.BLOCKER,
    )
    assert (
        safety.validate(replace(context, registry_bundle={"mechanisms": {"tax_subsidy": {}}})) == []
    )

    def project() -> str:
        return ledger._source_facade_runtime_projection(
            root, closure, n5_recorded_optional_imports=observed
        )[0]

    expected_error = f"loaded facade map differs from source: {facade.__name__}._LAZY_IMPORTS"
    exports = vars(facade)["_LAZY_IMPORTS"]
    token = ledger._ACTIVE_INTEGRITY_ANALYSIS.set(analysis)
    try:
        first = project()
        [row] = [item for item in json.loads(first)["facades"] if item["module"] == facade.__name__]
        assert [
            (entry["export"], entry["provider"], entry["symbol"], entry["source_owner_status"])
            for entry in row["map_owners"]
        ] == [(name, owner.__name__, name, "recomputed") for name, owner in routes]
        for name, owner in routes:
            binding = ledger._source_module_import_route_candidate(
                root,
                facade.__name__,
                name,
                directory_entries={},
                source_index=ledger._AuthorityImportClosureSourceIndex(
                    {}, {}, n5_recorded_optional_imports=observed
                ),
            )
            assert binding.route == ("symbol", owner.__name__, name)
            assert binding.binding_basis == "literal_getattr"
            with monkeypatch.context() as mutation:
                mutation.delitem(exports, name)
                with pytest.raises(AttributeError) as missing:
                    getattr(facade, name)
                assert missing.value.args == (
                    f"module {facade.__name__!r} has no attribute {name!r}",
                )
                with pytest.raises(ledger.ConfidenceLedgerError) as rejected:
                    project()
                assert rejected.value.detail == expected_error
                mutation.setitem(exports, name, governance.__name__)
                assert getattr(facade, name) is selected[name]
                with pytest.raises(ledger.ConfidenceLedgerError) as rejected:
                    project()
                assert rejected.value.detail == expected_error
        assert project() == first
        assert capture.diagnostic().phase == "collecting"
        analysis.assert_sources_unchanged()
    finally:
        ledger._ACTIVE_INTEGRITY_ANALYSIS.reset(token)


@pytest.mark.integration
def test_retained_frozen_generic_threshold_band_binds_public_scorer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Bind the live threshold owner through its normal public scoring route."""
    host = sys.modules.get("_polisyos_early_host")
    if host is None:
        pytest.skip("requires the selected early authority launcher")
    host.handoff_if_ready()
    from polisyos.core import evaluation
    from polisyos.core.evaluation import scoring

    selected = scoring.ThresholdBand
    assert evaluation.ThresholdBand is selected
    high = evaluation.ThresholdBand(0.85, "high")
    mapper = evaluation.ThresholdMapper[str](
        [high, evaluation.ThresholdBand(0.7, "medium")], default="low"
    )
    assert mapper.map(0.85) == "high" and mapper.map(0.849) == "medium"
    assert mapper.map(0.699) == mapper.map(None) == "low"
    with pytest.raises(FrozenInstanceError):
        high.value = "changed"

    root = ledger._loaded_policy_engine_root()
    assert Path(__file__).resolve().is_relative_to(root / "tests")
    modules = (scoring, evaluation)
    closure = tuple(
        (module.__name__, Path(module.__file__).relative_to(root).as_posix()) for module in modules
    )
    analysis = ledger._IntegrityAnalysisContext()
    observed = ledger._n5_locked_optional_imports(root, analysis)
    assert observed is not None
    capture = observed.capture
    for module, (name, relative) in zip(modules, closure, strict=True):
        assert observed.retains_repository_source(module, name, Path(relative))
    [edge] = [
        event
        for event in observed.events[(evaluation.__name__, scoring.__name__)]
        if event.caller_code is capture.completed(evaluation.__name__).code
        and "ThresholdBand" in event.requested_exports
    ]
    capture.assert_import_binding(
        edge, importer_attribute="ThresholdBand", provider_export="ThresholdBand"
    )
    assert capture.completed_binding(scoring.__name__, "ThresholdBand") is selected
    assert capture.completed_binding(scoring.__name__, "T") is scoring.T
    assert "__slots__" not in vars(selected)

    def route(
        module: types.ModuleType,
        recorded: ledger._N5LockedOptionalImports | None = observed,
    ) -> tuple[str, str, str | None] | None:
        return ledger._source_module_import_route(
            root,
            module.__name__,
            "ThresholdBand",
            directory_entries={},
            source_index=ledger._AuthorityImportClosureSourceIndex(
                {}, {}, n5_recorded_optional_imports=recorded
            ),
        )

    def project() -> str:
        return ledger._source_facade_runtime_projection(
            root, closure, n5_recorded_optional_imports=observed
        )[0]

    def unexpected_effect(*_args: object, **_kwargs: object) -> None:
        pytest.fail("source verification dispatched a replacement frozen class or host callback")

    expected = ("symbol", scoring.__name__, "ThresholdBand")
    refusal = r"decorated direct source binding is unresolved: .*\.ThresholdBand"
    token = ledger._ACTIVE_INTEGRITY_ANALYSIS.set(analysis)
    try:
        for module, basis in ((scoring, "source_expression"), (evaluation, "direct")):
            candidate = ledger._source_module_import_route_candidate(
                root,
                module.__name__,
                "ThresholdBand",
                directory_entries={},
                source_index=ledger._AuthorityImportClosureSourceIndex({}, {}),
                discovery_only=True,
            )
            assert candidate.route == expected and candidate.binding_basis == basis
            assert route(module) == expected
            with pytest.raises(ledger.ConfidenceLedgerError, match=refusal):
                route(module, None)
        first = project()

        initializer = capture.completed(scoring.__name__).code
        tree = analysis.source_tree(root / closure[0][1])
        for provider, name in (("typing", "Generic"), ("dataclasses", "dataclass")):
            [(kind, site, _)] = ledger._module_scope_direct_binding_sites(tree, name)
            assert kind == "import_from" and isinstance(site, ast.ImportFrom)
            requested = tuple(alias.name for alias in site.names)
            key = (scoring.__name__, provider)
            prior = observed.events[key]
            [retained_import] = [
                event
                for event in prior
                if event.caller_code is initializer
                and site.lineno <= event.caller_line <= (site.end_lineno or site.lineno)
                and event.requested_exports == requested
            ]
            capture._check_import_event_anchor(retained_import)
            with monkeypatch.context() as mutation:
                mutation.setitem(
                    observed.events,
                    key,
                    tuple(event for event in prior if event is not retained_import),
                )
                with pytest.raises(ledger.ConfidenceLedgerError, match=refusal):
                    route(scoring)

        foreign = typing.TypeVar("T")
        with monkeypatch.context() as mutation:
            mutation.setattr(selected, "__orig_bases__", (typing.Generic[foreign],))
            mutation.setattr(selected, "__parameters__", (foreign,))
            with pytest.raises(ledger.ConfidenceLedgerError, match=refusal):
                route(evaluation)
        for owner, name, value in (
            (selected.__dataclass_params__, "frozen", False),
            (selected, "__setattr__", unexpected_effect),
            (observed, "member", unexpected_effect),
        ):
            with monkeypatch.context() as mutation:
                mutation.setattr(owner, name, value)
                with pytest.raises(ledger.ConfidenceLedgerError, match=refusal):
                    route(scoring)
        assert route(evaluation) == expected and project() == first
        assert capture.diagnostic().phase == "collecting"
        analysis.assert_sources_unchanged()
    finally:
        ledger._ACTIVE_INTEGRITY_ANALYSIS.reset(token)


@pytest.mark.integration
def test_retained_slotted_generic_source_batch_owns_discovery_routes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Read exact slotted generic ownership and exercise the collected batches."""
    host = sys.modules.get("_polisyos_early_host")
    if host is None:
        pytest.skip("requires the selected early authority launcher")
    host.handoff_if_ready()
    from polisyos.core import discovery
    from polisyos.core.components import discovery as component_discovery
    from polisyos.core.discovery import base, orchestrator
    from tests.unit.core.test_discovery_base import _SourceFail, _SourceOk

    selected = base.SourceBatch
    assert discovery.SourceBatch is orchestrator.SourceBatch is selected
    collector = discovery.BaseDiscovery[str, str](
        sources=[_SourceOk(), _SourceFail()],
        on_source_error=lambda _source, error: f"source-error:{error}",
    )
    batches, processed = collector.collect()
    assert processed == 2 and all(type(batch) is selected for batch in batches)
    assert [batch.items for batch in batches] == [["a", "b"], []]
    assert [batch.errors for batch in batches] == [["warning-1"], ["source-error:boom"]]
    fresh_batches, _ = collector.collect()
    for original, fresh in zip(batches, fresh_batches, strict=True):
        assert fresh is not original
        assert fresh.items is not original.items and fresh.errors is not original.errors

    group = component_discovery.DEFAULT_ENTRY_POINT_GROUPS[0]
    observed_groups: list[str] = []

    def no_entry_points(*, group: str) -> list[object]:
        observed_groups.append(group)
        return []

    with monkeypatch.context() as mutation:
        mutation.setattr(component_discovery, "list_entry_points", no_entry_points)
        report = component_discovery.discover_components(
            groups=(group,), include_legacy_group=False, include_dev_scan=False
        )
    assert observed_groups == [group] and report.sources_processed == 1
    assert report.components == [] and report.errors == []

    root = ledger._loaded_policy_engine_root()
    assert Path(__file__).resolve().is_relative_to(root / "tests")
    modules = (base, discovery, orchestrator)
    closure = tuple(
        (module.__name__, Path(module.__file__).relative_to(root).as_posix()) for module in modules
    )
    analysis = ledger._IntegrityAnalysisContext()
    observed = ledger._n5_locked_optional_imports(root, analysis)
    assert observed is not None
    capture = observed.capture
    for module, (name, relative) in zip(modules, closure, strict=True):
        assert observed.retains_repository_source(module, name, Path(relative))
    assert capture.completed_binding(base.__name__, "SourceBatch") is selected
    parameters = tuple(capture.completed_binding(base.__name__, name) for name in ("T", "E"))
    assert parameters[0] is base.T and parameters[1] is base.E
    assert selected.__slots__ == ("source", "items", "errors")
    for forwarding in (discovery, orchestrator):
        [edge] = [
            event
            for event in observed.events[(forwarding.__name__, base.__name__)]
            if event.caller_code is capture.completed(forwarding.__name__).code
            and "SourceBatch" in event.requested_exports
        ]
        capture.assert_import_binding(
            edge, importer_attribute="SourceBatch", provider_export="SourceBatch"
        )

    def project(recorded: ledger._N5LockedOptionalImports | None = observed) -> str:
        return ledger._source_facade_runtime_projection(
            root, closure, n5_recorded_optional_imports=recorded
        )[0]

    def direct_route() -> tuple[str, str, str | None] | None:
        return ledger._source_module_import_route(
            root,
            base.__name__,
            "SourceBatch",
            directory_entries={},
            source_index=ledger._AuthorityImportClosureSourceIndex(
                {}, {}, n5_recorded_optional_imports=observed
            ),
        )

    def unexpected_edge(*_args: object, **_kwargs: object) -> None:
        pytest.fail("source verification dispatched a replacement import reader")

    refusal = r"decorated direct source binding is unresolved: .*\.SourceBatch"
    token = ledger._ACTIVE_INTEGRITY_ANALYSIS.set(analysis)
    try:
        first = project()
        expected_route = ("symbol", base.__name__, "SourceBatch")
        assert direct_route() == expected_route
        with pytest.raises(ledger.ConfidenceLedgerError, match=refusal):
            project(recorded=None)

        initializer = capture.completed(base.__name__).code
        tree = analysis.source_tree(root / closure[0][1])
        for provider, name in (("typing", "Generic"), ("dataclasses", "dataclass")):
            [(kind, site, _)] = ledger._module_scope_direct_binding_sites(tree, name)
            assert kind == "import_from" and isinstance(site, ast.ImportFrom)
            assert site.module == provider and site.level == 0
            requested = tuple(alias.name for alias in site.names)
            key = (base.__name__, provider)
            prior = observed.events[key]
            [retained_import] = [
                event
                for event in prior
                if event.caller_code is initializer
                and site.lineno <= event.caller_line <= (site.end_lineno or site.lineno)
                and event.requested_exports == requested
            ]
            capture._check_import_event_anchor(retained_import)
            without_import = tuple(event for event in prior if event is not retained_import)
            assert len(prior) == len(without_import) + 1
            with monkeypatch.context() as mutation:
                mutation.setitem(observed.events, key, without_import)
                with pytest.raises(ledger.ConfidenceLedgerError, match=refusal):
                    direct_route()
                mutation.setitem(vars(observed), "_initializer_edge", unexpected_edge)
                with pytest.raises(ledger.ConfidenceLedgerError, match=refusal):
                    direct_route()
            assert direct_route() == expected_route

        foreign = typing.TypeVar("T")
        for alias, live in (
            (typing.Generic[base.E, base.T], (base.E, base.T)),
            (typing.Generic[foreign, base.E], (foreign, base.E)),
        ):
            with monkeypatch.context() as mutation:
                mutation.setattr(selected, "__orig_bases__", (alias,))
                mutation.setattr(selected, "__parameters__", live)
                with pytest.raises(ledger.ConfidenceLedgerError, match=refusal):
                    project()

        class SlotText(str):
            def __eq__(self, _other: object) -> bool:
                pytest.fail("source verification compared a non-native slot name")

        for slots in (("source", "errors", "items"), (SlotText("source"), "items", "errors")):
            with monkeypatch.context() as mutation:
                mutation.setattr(selected, "__slots__", slots)
                with pytest.raises(ledger.ConfidenceLedgerError, match=refusal):
                    project()

        def unexpected_factory() -> list[object]:
            pytest.fail("source verification called a changed runtime factory")

        [items_field] = [entry for entry in fields(selected) if entry.name == "items"]
        with monkeypatch.context() as mutation:
            mutation.setattr(items_field, "default_factory", unexpected_factory)
            with pytest.raises(ledger.ConfidenceLedgerError, match=refusal):
                project()
        assert project() == first
        analysis.assert_sources_unchanged()
    finally:
        ledger._ACTIVE_INTEGRITY_ANALYSIS.reset(token)


@pytest.mark.integration
def test_retained_stock_slotted_pipeline_generic_siblings() -> None:
    """Exercise the other plain slotted Generic declarations through the real pipeline."""
    host = sys.modules.get("_polisyos_early_host")
    if host is None:
        pytest.skip("requires the selected early authority launcher")
    host.handoff_if_ready()
    from polisyos.core import pipeline
    from polisyos.core.pipeline import base, dag

    specification = pipeline.DagPipeline[str](auto_chain=False)
    specification.add_stage("extract", name="extract")
    specification.add_stage("load", name="load", depends_on=["extract"])
    compiled = specification.compile()
    run = compiled.run(initial_state=[], run_stage=lambda stage, state: [*state, stage.name])
    assert type(compiled) is pipeline.CompiledDagPipeline
    assert all(type(stage) is pipeline.DagStage for stage in compiled.stages)
    assert type(run) is pipeline.PipelineRun
    assert run.state == run.executed_stage_ids == ["extract", "load"]

    root = ledger._loaded_policy_engine_root()
    analysis = ledger._IntegrityAnalysisContext()
    observed = ledger._n5_locked_optional_imports(root, analysis)
    assert observed is not None
    capture = observed.capture
    token = ledger._ACTIVE_INTEGRITY_ANALYSIS.set(analysis)
    try:
        for owner, name, parameter in (
            (base, "PipelineRun", "StateT"),
            (dag, "DagStage", "StageT"),
            (dag, "CompiledDagPipeline", "StageT"),
        ):
            route = ledger._source_module_import_route(
                root,
                owner.__name__,
                name,
                directory_entries={},
                source_index=ledger._AuthorityImportClosureSourceIndex(
                    {}, {}, n5_recorded_optional_imports=observed
                ),
            )
            assert route == ("symbol", owner.__name__, name)
            assert capture.completed_binding(owner.__name__, name) is vars(pipeline)[name]
            assert capture.completed_binding(owner.__name__, parameter) is vars(owner)[parameter]
            [edge] = [
                event
                for event in observed.events[(pipeline.__name__, owner.__name__)]
                if event.caller_code is capture.completed(pipeline.__name__).code
                and name in event.requested_exports
            ]
            capture.assert_import_binding(edge, importer_attribute=name, provider_export=name)
        analysis.assert_sources_unchanged()
    finally:
        ledger._ACTIVE_INTEGRITY_ANALYSIS.reset(token)


@pytest.mark.integration
def test_retained_agent_policy_artifact_generic_base(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Check the installed generic class, original parameter and actual schema-1.0 read."""
    host = sys.modules.get("_polisyos_early_host")
    if host is None:
        pytest.skip("requires the selected early authority launcher")
    from polisyos.core.artifacts.store import FileSystemCAS, PutOptions

    artifacts = importlib.import_module("polisyos.foundry.agent_sim.artifact")
    fingerprint = importlib.import_module("polisyos.foundry.runtime.fingerprint")
    host.handoff_if_ready()
    root = ledger._loaded_policy_engine_root()
    analysis = ledger._IntegrityAnalysisContext()
    observed = ledger._n5_locked_optional_imports(root, analysis)
    assert observed is not None, sys.__dict__["_polisyos_loaded_host_v1"]["last_owner_diagnostic"]

    def route(
        recorded: ledger._N5LockedOptionalImports | None,
    ) -> tuple[str, str, str | None] | None:
        token = ledger._ACTIVE_INTEGRITY_ANALYSIS.set(analysis)
        try:
            return ledger._source_module_import_route(
                root,
                artifacts.__name__,
                "AgentPolicyArtifact",
                directory_entries={},
                source_index=ledger._AuthorityImportClosureSourceIndex(
                    {}, {}, n5_recorded_optional_imports=recorded
                ),
            )
        finally:
            ledger._ACTIVE_INTEGRITY_ANALYSIS.reset(token)

    with pytest.raises(ledger.ConfidenceLedgerError, match="decorated direct source binding"):
        route(None)
    expected = ("symbol", artifacts.__name__, "AgentPolicyArtifact")
    assert route(observed) == expected
    artifact = observed.capture.completed_binding(artifacts.__name__, "AgentPolicyArtifact")
    parameter = observed.capture.completed_binding(artifacts.__name__, "P")
    assert artifact is artifacts.AgentPolicyArtifact
    assert parameter is artifacts.P
    assert artifact.__bases__ == (typing.Generic,)
    assert artifact.__parameters__ == (parameter,)
    assert typing.get_origin(artifact[int]) is artifact
    assert typing.get_args(artifact[int]) == (int,)
    assert next(item for item in fields(artifact) if item.name == "created_at").default_factory is (
        fingerprint._utc_now_iso
    )

    without_typing = ledger._n5_locked_optional_imports(root, analysis)
    assert without_typing is not None
    without_typing.events.pop((artifacts.__name__, "typing"))
    with pytest.raises(ledger.ConfidenceLedgerError, match="decorated direct source binding"):
        route(without_typing)
    foreign = typing.TypeVar("P")
    with monkeypatch.context() as mutation:
        mutation.setattr(artifact, "__orig_bases__", (typing.Generic[foreign],))
        mutation.setattr(artifact, "__parameters__", (foreign,))
        with pytest.raises(ledger.ConfidenceLedgerError, match="decorated direct source binding"):
            route(observed)
    parameter.__typing_prepare_subst__ = object()
    try:
        with pytest.raises(ledger.ConfidenceLedgerError, match="decorated direct source binding"):
            route(observed)
    finally:
        del parameter.__typing_prepare_subst__
    assert route(observed) == expected

    store = FileSystemCAS(tmp_path)
    weights = b"schema-1.0 stored weights"
    store.put_bytes(
        weights, PutOptions(kind="foundry.agent_policy", media_type="application/octet-stream")
    )
    created = "2021-02-03T04:05:06.123400+00:00"
    captured = "2021-02-01T04:05:06.123400+00:00"
    manifest_ref = store.put_json(
        {
            "schema_version": "1.0",
            "weights_hash": artifacts.content_hash(weights),
            "created_at": created,
            "fingerprint": {"captured_at": captured},
        },
        PutOptions(kind="foundry.agent_policy_manifest", media_type="application/json"),
    )
    loaded = artifacts._load_artifact_from_cas(store, manifest_ref)
    assert type(loaded) is artifact
    assert loaded.weights_bytes == weights and loaded.training_profile is None
    assert loaded.metrics == artifacts.TrainingMetrics("unknown", 0, 0.0)
    assert loaded.created_at == created and loaded.fingerprint.captured_at == captured
    assert loaded.to_manifest_dict()["created_at"] == created


@pytest.mark.integration
def test_retained_backend_exceptions_bind_the_actual_foundry_unavailable_route(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify both frozen exception owners and the retained eager TypeVar bound."""
    host = sys.modules.get("_polisyos_early_host")
    if host is None:
        pytest.skip("requires the selected early authority launcher")
    host.handoff_if_ready()
    backends = importlib.import_module("polisyos.core.backends")
    core = importlib.import_module("polisyos.core.backends.dispatcher")
    foundry = importlib.import_module("polisyos.foundry.methods.backends.dispatch")
    snapshot = importlib.import_module("polisyos.foundry.methods.catalog.snapshot")
    export = "BackendNotAvailableError"
    core_error = core.BackendNotAvailableError
    foundry_error = foundry.BackendNotAvailableError
    assert foundry.CoreBackendNotAvailableError is backends.BackendNotAvailableError is core_error
    assert snapshot.MethodBackendNotAvailableError is foundry_error

    dispatcher = foundry.MethodDispatcher(enable_runtime_selection=False)
    dispatcher._dispatcher = backends.BackendDispatcher()
    backend = foundry.ComputeBackend.NUMPY
    with pytest.raises(foundry_error) as unavailable:
        dispatcher._resolve_runner(backend)
    cause = unavailable.value.__cause__
    assert type(cause) is core_error and isinstance(cause, RuntimeError)
    assert cause.backend is unavailable.value.backend is backend
    assert cause.args == unavailable.value.args == (backend,)
    assert cause.reason == "not registered"
    assert str(cause) == f"Backend {backend!r} is not available: not registered"
    with pytest.raises(FrozenInstanceError):
        cause.reason = "replaced"
    with monkeypatch.context() as mutation:
        mutation.setattr(foundry.MethodDispatcher, "_instance", dispatcher)
        assert snapshot._available_execution_backends() == set()

    root = ledger._loaded_policy_engine_root()
    analysis = ledger._IntegrityAnalysisContext()
    observed = ledger._n5_locked_optional_imports(root, analysis)
    assert observed is not None
    capture = observed.capture
    for importer, provider, name in (
        (backends, core, export),
        (foundry, backends, "CoreBackendNotAvailableError"),
        (snapshot, foundry, "MethodBackendNotAvailableError"),
    ):
        relative = Path(importer.__file__).relative_to(root)
        assert observed.retains_repository_source(importer, importer.__name__, relative)
        [event] = [
            item
            for item in observed.events[(importer.__name__, provider.__name__)]
            if item.caller_code is capture.completed(importer.__name__).code
            and export in item.requested_exports
        ]
        capture.assert_import_binding(event, importer_attribute=name, provider_export=export)
    parameter = capture.completed_binding(core.__name__, "K")
    assert parameter is core.K and parameter.__bound__ is core.Hashable
    assert core_error.__mro__ == (
        core_error,
        RuntimeError,
        Exception,
        BaseException,
        typing.Generic,
        object,
    )
    assert foundry_error.__mro__ == (foundry_error, RuntimeError, Exception, BaseException, object)

    def route(
        module: types.ModuleType, recorded: ledger._N5LockedOptionalImports | None = observed
    ):
        return ledger._source_module_import_route(
            root,
            module.__name__,
            export,
            directory_entries={},
            source_index=ledger._AuthorityImportClosureSourceIndex(
                {}, {}, n5_recorded_optional_imports=recorded
            ),
        )

    token = ledger._ACTIVE_INTEGRITY_ANALYSIS.set(analysis)
    try:
        expected_core = ("symbol", core.__name__, export)
        expected_foundry = ("symbol", foundry.__name__, export)
        assert route(backends) == expected_core
        assert route(foundry) == expected_foundry
        core_tree = analysis.source_tree(Path(core.__file__))
        [(_, declaration, _)] = ledger._module_scope_direct_binding_sites(core_tree, "K")
        assert isinstance(declaration, ast.Assign)
        assert (
            ledger._source_retained_abc_typevar_origin(
                core, core_tree, declaration, "Hashable", "Hashable", observed
            )
            is core.Hashable
        )
        with monkeypatch.context() as mutation:
            mutation.setattr(
                core, "__file__", str(root.parent / Path(core.__file__).relative_to(root))
            )
            assert (
                ledger._source_retained_abc_typevar_origin(
                    core, core_tree, declaration, "Hashable", "Hashable", observed
                )
                is ledger._NO_EXECUTION_BINDING
            )

        core_refusal = (
            r"decorated direct source binding is unresolved: "
            r"polisyos\.core\.backends\.dispatcher\.BackendNotAvailableError"
        )
        with pytest.raises(ledger.ConfidenceLedgerError, match=core_refusal):
            route(backends, None)
        with monkeypatch.context() as mutation:
            mutation.delitem(observed.events, (core.__name__, "collections.abc"))
            with pytest.raises(ledger.ConfidenceLedgerError, match=core_refusal):
                route(backends)
            assert route(foundry) == expected_foundry
        foreign = typing.TypeVar("K")
        with monkeypatch.context() as mutation:
            mutation.setattr(core_error, "__orig_bases__", (RuntimeError, typing.Generic[foreign]))
            mutation.setattr(core_error, "__parameters__", (foreign,))
            with pytest.raises(ledger.ConfidenceLedgerError, match=core_refusal):
                route(backends)
        with monkeypatch.context() as mutation:
            mutation.setattr(foundry, "RuntimeError", ValueError, raising=False)
            with pytest.raises(
                ledger.ConfidenceLedgerError,
                match=r"decorated direct source binding is unresolved: .*\.BackendNotAvailableError",
            ):
                route(foundry)
        assert route(backends) == expected_core
        assert route(foundry) == expected_foundry
        analysis.assert_sources_unchanged()
    finally:
        ledger._ACTIVE_INTEGRITY_ANALYSIS.reset(token)


@pytest.mark.integration
def test_retained_environment_fingerprint_default_factory(monkeypatch: pytest.MonkeyPatch) -> None:
    """Check the real source-owned timestamp factory and historical field semantics."""
    host = sys.modules.get("_polisyos_early_host")
    if host is None:
        pytest.skip("requires the selected early authority launcher")
    fingerprint = importlib.import_module("polisyos.foundry.runtime.fingerprint")
    artifacts = importlib.import_module("polisyos.foundry.agent_sim.artifact")
    host.handoff_if_ready()
    root = ledger._loaded_policy_engine_root()
    analysis = ledger._IntegrityAnalysisContext()
    observed = ledger._n5_locked_optional_imports(root, analysis)
    assert observed is not None, sys.__dict__["_polisyos_loaded_host_v1"]["last_owner_diagnostic"]

    def route(
        recorded: ledger._N5LockedOptionalImports | None,
    ) -> tuple[str, str, str | None] | None:
        token = ledger._ACTIVE_INTEGRITY_ANALYSIS.set(analysis)
        try:
            return ledger._source_module_import_route(
                root,
                fingerprint.__name__,
                "EnvironmentFingerprint",
                directory_entries={},
                source_index=ledger._AuthorityImportClosureSourceIndex(
                    {},
                    {},
                    n5_recorded_optional_imports=recorded,
                ),
            )
        finally:
            ledger._ACTIVE_INTEGRITY_ANALYSIS.reset(token)

    with pytest.raises(ledger.ConfidenceLedgerError, match="decorated direct source binding"):
        route(None)
    expected = ("symbol", fingerprint.__name__, "EnvironmentFingerprint")
    assert route(observed) == expected
    assert route(observed) == expected
    timestamp = observed.capture.completed_binding(fingerprint.__name__, "_utc_now_iso")
    field = fields(fingerprint.EnvironmentFingerprint)[-1]
    assert field.name == "captured_at" and field.default_factory is timestamp
    assert (
        next(
            item for item in fields(artifacts.AgentPolicyArtifact) if item.name == "created_at"
        ).default_factory
        is timestamp
    )
    assert artifacts.EnvironmentFingerprint is fingerprint.EnvironmentFingerprint
    arguments = {
        "python_version": "3.14",
        "platform_system": "test",
        "platform_machine": "test",
        "jax_version": "test",
        "jaxlib_version": "test",
        "xla_flags": "",
        "x64_enabled": False,
        "deterministic_ops": False,
        "cpu_count": 1,
        "cuda_version": None,
        "cudnn_version": None,
        "device_name": None,
        "determinism_tier": fingerprint.DeterminismTier.STATISTICAL,
        "random_seed": 1,
    }
    historical = "2021-02-03T04:05:06.123400+00:00"
    assert (
        fingerprint.EnvironmentFingerprint(**arguments, captured_at=historical).captured_at
        == historical
    )
    before = datetime.now(UTC)
    generated = fingerprint.EnvironmentFingerprint(**arguments).captured_at
    assert generated.endswith("+00:00")
    assert before <= datetime.fromisoformat(generated) <= datetime.now(UTC)

    without_clock = ledger._n5_locked_optional_imports(root, analysis)
    assert without_clock is not None
    without_clock.events.pop((fingerprint.__name__, "datetime"))
    with pytest.raises(ledger.ConfidenceLedgerError, match="decorated direct source binding"):
        route(without_clock)
    with monkeypatch.context() as mutation:
        mutation.setattr(field, "default_factory", list)
        with pytest.raises(ledger.ConfidenceLedgerError, match="decorated direct source binding"):
            route(observed)
    assert route(observed) == expected


def test_dataclass_nested_default_refuses_class_local_read_without_replay(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = """
from __future__ import annotations
import builtins
from dataclasses import dataclass, field

calls = []

@dataclass
class Ordinary:
    scale: int = 1
    members: frozenset[int] = field(default=frozenset({1}))

@dataclass
class Shadowed:
    def frozenset(values):
        calls.append("class-local constructor")
        return builtins.frozenset(values)

    members: frozenset[int] = field(default=frozenset({1}))
"""
    root, module = _load_decorated_case(tmp_path, monkeypatch, source)
    assert module.calls == ["class-local constructor"]
    assert module.Ordinary().members == module.Shadowed().members == frozenset({1})
    module.calls.clear()

    assert _route(root, module, "Ordinary") == ("symbol", module.__name__, "Ordinary")
    with pytest.raises(
        ledger.ConfidenceLedgerError, match=r"decorated direct source binding .*\.Shadowed"
    ):
        _route(root, module, "Shadowed")
    assert module.calls == []


def _assert_retained_dataclass_refuses_shadow(
    module: types.ModuleType,
    export: str,
    local_name: str,
    admission_check: str,
    *,
    recorded: ledger._N5LockedOptionalImports,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root, analysis = recorded.root, recorded.analysis
    relative = Path(module.__file__).relative_to(root)
    tree = analysis.source_tree(root / relative)
    [(kind, declaration, _alias)] = ledger._module_scope_direct_binding_sites(tree, export)
    assert kind == "local" and isinstance(declaration, ast.ClassDef)
    shadow = ast.parse(f"def {local_name}(value):\n    return value\n").body[0]
    shadowed = ast.copy_location(
        ast.ClassDef(
            name=declaration.name,
            bases=declaration.bases,
            keywords=declaration.keywords,
            body=[shadow, *declaration.body],
            decorator_list=declaration.decorator_list,
            type_params=declaration.type_params,
        ),
        declaration,
    )

    def unvisited(*_args: object, **_kwargs: object) -> bool:
        raise AssertionError("the class-local binding must fail before checking the module binding")

    with monkeypatch.context() as mutation:
        mutation.setattr(ledger, admission_check, unvisited)
        token = ledger._ACTIVE_INTEGRITY_ANALYSIS.set(analysis)
        try:
            assert not ledger._source_python_dataclass_binding_supported_body(
                root, module.__name__, export, relative, tree, shadowed, recorded_imports=recorded
            )
        finally:
            ledger._ACTIVE_INTEGRITY_ANALYSIS.reset(token)


@pytest.mark.integration
def test_retained_producer_request_default_factories(monkeypatch: pytest.MonkeyPatch) -> None:
    """Reconcile the factory fields through the public producer and its N4 reader."""
    host = sys.modules.get("_polisyos_early_host")
    if host is None:
        pytest.skip("requires the selected early authority launcher")
    source = importlib.import_module("polisyos.common._producer_request")
    public = importlib.import_module("polisyos.common.producer_request")
    consumer = importlib.import_module("polisyos.scientist.orchestration.llm._n4_request")
    host.handoff_if_ready()
    root = ledger._loaded_policy_engine_root()
    analysis = ledger._IntegrityAnalysisContext()
    observed = ledger._n5_locked_optional_imports(root, analysis)
    assert observed is not None
    closure = tuple(
        (owner.__name__, Path(owner.__file__).relative_to(root).as_posix())
        for owner in (source, public, consumer)
    )

    def route(
        name: str,
        recorded: ledger._N5LockedOptionalImports | None = observed,
        *,
        owner: types.ModuleType = source,
    ) -> tuple[str, str, str | None] | None:
        token = ledger._ACTIVE_INTEGRITY_ANALYSIS.set(analysis)
        try:
            return ledger._source_module_import_route(
                root,
                owner.__name__,
                name,
                directory_entries={},
                source_index=ledger._AuthorityImportClosureSourceIndex(
                    {}, {}, n5_recorded_optional_imports=recorded
                ),
            )
        finally:
            ledger._ACTIVE_INTEGRITY_ANALYSIS.reset(token)

    def project() -> tuple[str, tuple[tuple[str, str], ...]]:
        token = ledger._ACTIVE_INTEGRITY_ANALYSIS.set(analysis)
        try:
            return ledger._source_facade_runtime_projection(
                root, closure, n5_recorded_optional_imports=observed
            )
        finally:
            ledger._ACTIVE_INTEGRITY_ANALYSIS.reset(token)

    selected = source._ProducerBinding
    assert selected is public.ProducerRequestBinding is consumer._ProducerBinding
    namespace = {item.name: item for item in fields(selected)}
    provider = sys.modules["threading"]
    assert namespace["_issued"].default_factory is dict
    assert namespace["_lock"].default_factory is source.RLock is provider.RLock
    expected = ("symbol", source.__name__, "_ProducerBinding")
    with pytest.raises(
        ledger.ConfidenceLedgerError,
        match=r"package initializer namespace effect is unresolved: .*\._ProducerBinding",
    ):
        route("_ProducerBinding")
    assert route("ProducerRequestBinding", owner=public) == expected
    assert route("_ProducerBinding", owner=consumer) == expected
    prepared = source._PreparedEmission
    assert public.PreparedProducerEmission is prepared
    assert route("PreparedProducerEmission", owner=public) == (
        "symbol",
        source.__name__,
        "_PreparedEmission",
    )
    token = ledger._ACTIVE_INTEGRITY_ANALYSIS.set(analysis)
    try:
        for sibling in ("_ActiveRequest", "_PayloadCapture"):
            candidate = ledger._source_module_import_route_candidate(
                root,
                source.__name__,
                sibling,
                directory_entries={},
                source_index=ledger._AuthorityImportClosureSourceIndex(
                    {}, {}, n5_recorded_optional_imports=observed
                ),
            )
            assert candidate.route == ("symbol", source.__name__, sibling)
            assert candidate.binding_basis == "direct"
            assert candidate.package_initializer_effect_unknown
            with pytest.raises(ledger.ConfidenceLedgerError, match="package initializer namespace"):
                route(sibling)
    finally:
        ledger._ACTIVE_INTEGRITY_ANALYSIS.reset(token)
    first = project()
    _assert_retained_dataclass_refuses_shadow(
        source,
        "_ProducerBinding",
        "RLock",
        "_source_retained_dataclass_factory",
        recorded=observed,
        monkeypatch=monkeypatch,
    )

    owner = consumer._n4_binding("sha256:" + "a" * 64, "model")
    second = consumer._n4_binding(owner.subject_ref, owner.model_id)
    assert owner._lock is not second._lock and owner._issued is not second._issued
    request = {"messages": [{"role": "user", "content": "calculate"}]}
    call = public.issue_producer_request_args(
        owner,
        stage="draft",
        instance=None,
        attempt=0,
        source=request,
        prepared=request,
        preparation={"kind": "identity"},
    )
    with pytest.raises(ValueError, match="producer_request_context_not_issued"):
        public.consume_producer_request_context(call, second)
    context = public.consume_producer_request_context(call, owner)
    assert context is not None and context["stage"] == "draft"
    with public.producer_request_scope(owner, context, call):
        active = source._ACTIVE.get()
        assert type(active) is source._ActiveRequest and active.binding is owner
    assert source._ACTIVE.get() is None
    with pytest.raises(ValueError, match="producer_request_context_not_issued"):
        public.consume_producer_request_context(call, owner)

    refused = r"decorated direct source binding is unresolved: .*\._ProducerBinding"
    with pytest.raises(ledger.ConfidenceLedgerError, match=refused):
        route("_ProducerBinding", None)
    with monkeypatch.context() as mutation:
        mutation.delitem(observed.events, (source.__name__, "threading"))
        with pytest.raises(ledger.ConfidenceLedgerError, match=refused):
            project()
    calls = []

    def substituted() -> None:
        calls.append("factory called")
        raise AssertionError("the verifier must only compare the factory reference")

    with monkeypatch.context() as mutation:
        mutation.setattr(namespace["_lock"], "default_factory", substituted)
        with pytest.raises(ledger.ConfidenceLedgerError, match=refused):
            route("_ProducerBinding")
    with monkeypatch.context() as mutation:
        mutation.setattr(source, "RLock", substituted)
        with pytest.raises(ledger.ConfidenceLedgerError, match=refused):
            route("_ProducerBinding")
    with monkeypatch.context() as mutation:
        mutation.setattr(provider, "_CRLock", None)
        with pytest.raises(ledger.ConfidenceLedgerError, match=refused):
            route("_ProducerBinding")
    assert calls == []

    wrong = source.dataclass(frozen=True)(
        type(
            selected.__name__,
            (),
            {"__module__": source.__name__, "__annotations__": dict(selected.__annotations__)},
        )
    )
    assert tuple(item.name for item in fields(wrong)) == tuple(namespace)
    with monkeypatch.context() as mutation:
        mutation.setattr(source, "_ProducerBinding", wrong)
        with pytest.raises(ledger.ConfidenceLedgerError, match=refused):
            route("_ProducerBinding")
    assert route("ProducerRequestBinding", owner=public) == expected
    assert route("_ProducerBinding", owner=consumer) == expected
    assert project() == first


@pytest.mark.integration
def test_retained_run_context_lock_factories_and_context_methods(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Exercise the selected durable run with both native locks and the source method wrappers."""
    host = sys.modules.get("_polisyos_early_host")
    if host is None:
        pytest.skip("requires the selected early authority launcher")

    from polisyos.core.artifacts.store import FileSystemCAS
    from polisyos.core.registry import build_default_registry_bundle

    source = importlib.import_module("polisyos.core.run.context")
    worker = importlib.import_module("polisyos.core.run.worker_lifecycle")
    custody = importlib.import_module("polisyos.core.run.custody")
    host.handoff_if_ready()
    root = ledger._loaded_policy_engine_root()
    analysis = ledger._IntegrityAnalysisContext()
    observed = ledger._n5_locked_optional_imports(root, analysis)
    assert observed is not None
    closure = tuple(
        (owner.__name__, Path(owner.__file__).relative_to(root).as_posix())
        for owner in (source, worker)
    )

    def project() -> tuple[str, tuple[tuple[str, str], ...]]:
        token = ledger._ACTIVE_INTEGRITY_ANALYSIS.set(analysis)
        try:
            return ledger._source_facade_runtime_projection(
                root, closure, n5_recorded_optional_imports=observed
            )
        finally:
            ledger._ACTIVE_INTEGRITY_ANALYSIS.reset(token)

    selected = source.RunContext
    assert selected is worker.RunContext is custody._RunContext
    layouts = {item.name: item for item in fields(selected)}
    merge = layouts["_worker_merge_lock"]
    workflow = layouts["_workflow_execution_lock"]
    assert merge.default_factory is source.threading.RLock
    assert workflow.default_factory is source.threading.Lock is sys.modules["_thread"].LockType
    decorator_code = sys.modules["contextlib"].contextmanager.__code__
    calls = []

    def observe_factory(frame: types.FrameType, event: str, _argument: object) -> None:
        if event == "call" and frame.f_code is decorator_code:
            calls.append(frame.f_code.co_qualname)

    previous_profile = sys.getprofile()
    try:
        sys.setprofile(observe_factory)
        first = project()
    finally:
        sys.setprofile(previous_profile)
    assert calls == []

    for name, check in (
        ("contextmanager", "_source_retained_contextmanager_import"),
        ("threading", "_source_retained_qualified_threading_factory"),
    ):
        _assert_retained_dataclass_refuses_shadow(
            source, "RunContext", name, check, recorded=observed, monkeypatch=monkeypatch
        )

    store = FileSystemCAS(tmp_path / "cas")
    registry = build_default_registry_bundle(store, return_selected_profile=True)
    run = worker.RunContext.start(store=store, registry_bundle=registry.bundle_ref)
    try:
        assert run.trace_path is not None and run.trace_path.is_file()
        with custody.workflow_execution_scope(run, store):
            assert run._workflow_execution_lock.locked()
            with (
                pytest.raises(source._FinalizeRecoveryError, match="run_workflow_execution_busy"),
                custody.workflow_execution_scope(run, store),
            ):
                pytest.fail("the same run acquired a concurrent owner")
        with custody.workflow_execution_scope(run, store):
            assert run._workflow_execution_lock.locked()
        assert not run._workflow_execution_lock.locked()
    finally:
        run.suspend_for_resume()

    refused = r"decorated direct source binding is unresolved: .*\.RunContext"
    for item, replacement in ((merge, source.threading.Lock), (workflow, source.threading.RLock)):
        with monkeypatch.context() as mutation:
            mutation.setattr(item, "default_factory", replacement)
            with pytest.raises(ledger.ConfidenceLedgerError, match=refused):
                project()
    for provider in ("threading", "contextlib"):
        with monkeypatch.context() as mutation:
            mutation.delitem(observed.events, (source.__name__, provider))
            with pytest.raises(ledger.ConfidenceLedgerError, match=refused):
                project()
    for name in ("_parent_state_transition_lease", "_workflow_execution_guard"):
        wrapper = vars(selected)[name]
        with monkeypatch.context() as mutation:
            mutation.setattr(selected, name, wrapper.__wrapped__)
            with pytest.raises(ledger.ConfidenceLedgerError, match=refused):
                project()
    assert project() == first


@pytest.mark.integration
def test_retained_environment_compatibility_source_routes(monkeypatch: pytest.MonkeyPatch) -> None:
    """Check the ordered comparison through the real environment facade and source owners."""
    host = sys.modules.get("_polisyos_early_host")
    if host is None:
        pytest.skip("requires the selected early authority launcher")

    facade = importlib.import_module("polisyos.core.artifacts.environment")
    models = importlib.import_module("polisyos.core.artifacts._env_models")
    utils = importlib.import_module("polisyos.core.artifacts._env_utils")
    comparison = importlib.import_module("polisyos.core.artifacts._env_comparison")
    host.handoff_if_ready()
    root = ledger._loaded_policy_engine_root()
    analysis = ledger._IntegrityAnalysisContext()
    observed = ledger._n5_locked_optional_imports(root, analysis)
    assert observed is not None
    closure = tuple(
        (module.__name__, Path(module.__file__).relative_to(root).as_posix())
        for module in (models, utils, comparison)
    )

    def project(
        references: list[ledger._FacadeRuntimeBindingReference] | None = None,
    ) -> tuple[str, tuple[tuple[str, str], ...]]:
        token = ledger._ACTIVE_INTEGRITY_ANALYSIS.set(analysis)
        try:
            return ledger._source_facade_runtime_projection(
                root,
                closure,
                runtime_binding_references=references,
                n5_recorded_optional_imports=observed,
            )
        finally:
            ledger._ACTIVE_INTEGRITY_ANALYSIS.reset(token)

    assert facade.EnvironmentManifest is models.EnvironmentManifest
    assert facade.compare_environments is comparison.compare_environments
    assert comparison.risk_order is utils.risk_order is utils._risk_order
    assert models.fingerprint_system_libraries is utils.fingerprint_system_libraries
    assert models.format_xla_flags is utils.format_xla_flags
    references: list[ledger._FacadeRuntimeBindingReference] = []
    first = project(references)
    assert any(
        ref[3] == comparison.__name__
        and ref[5] == "compare_environments"
        and ref[6] is comparison.compare_environments
        and ref[7] == models.__name__
        and ref[8] == "compare_environments"
        and ref[10] == "function_local"
        and ref[11] == "_compatibility_score"
        and ref[13] is models._compatibility_score
        for ref in references
    )

    original = facade.EnvironmentManifest(
        captured_at=datetime(2026, 1, 2, tzinfo=UTC),
        cpu=models.CPUInfo(
            architecture="x86_64", model_name="fixture", core_count=4, thread_count=8
        ),
        gpu=models.GPUInfo(),
        os=models.OSInfo(system="Linux", release="test", version="test"),
        python=models.PythonInfo(version="3.14.3", implementation="CPython", compiler="test"),
        jax=models.JAXInfo(),
    )
    high = original.model_copy(update={"cpu": original.cpu.model_copy(update={"has_avx2": True})})
    critical = original.model_copy(
        update={"cpu": original.cpu.model_copy(update={"architecture": "arm64", "has_avx2": True})}
    )
    assert original.model_dump(by_alias=True)["fingerprint"] == original.fingerprint
    assert original.compatibility_score(original) == 1.0
    assert original.compatibility_score(high) == 0.3
    assert [diff.risk_level for diff in facade.compare_environments(original, critical)] == [
        models.RiskLevel.CRITICAL,
        models.RiskLevel.HIGH,
    ]
    assert original.compatibility_score(critical) == 0.0

    calls = []

    def unqualified(*_args: object) -> None:
        calls.append("unexpected invocation")
        raise AssertionError("source reconciliation must not invoke the replacement")

    with monkeypatch.context() as mutation:
        mutation.setattr(models, "_compatibility_score", unqualified)
        with pytest.raises(
            ledger.ConfidenceLedgerError,
            match=r"selected importer owner differs from pinned source: .*\._compatibility_score",
        ):
            project()
    with monkeypatch.context() as mutation:
        mutation.setattr(utils, "fingerprint_system_libraries", unqualified)
        with pytest.raises(
            ledger.ConfidenceLedgerError,
            match=r"cached source facade binding differs: .*\.fingerprint_system_libraries",
        ):
            project()
    assert calls == []
    assert project() == first


@pytest.mark.integration
def test_retained_transfer_report_imported_defaults(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Bind the selected report's held limits to the CAS producer and fresh importer."""
    host = sys.modules.get("_polisyos_early_host")
    if host is None:
        pytest.skip("requires the selected early authority launcher")

    artifacts = importlib.import_module("polisyos.core.artifacts")
    transfer = importlib.import_module(f"{artifacts.__name__}._transfer_ops")
    admission = importlib.import_module(f"{artifacts.__name__}._export_admission")
    store = importlib.import_module(f"{artifacts.__name__}.store")
    writes = importlib.import_module(f"{artifacts.__name__}.write_contract")
    atomic = importlib.import_module(f"{artifacts.__name__}._atomic_write")
    coupling = importlib.import_module("polisyos.foundry.coupling")
    abm = importlib.import_module(f"{coupling.__name__}.abm_kernel")
    messages = importlib.import_module(f"{coupling.__name__}.messages")
    host.handoff_if_ready()
    root = ledger._loaded_policy_engine_root()
    analysis = ledger._IntegrityAnalysisContext()
    observed = ledger._n5_locked_optional_imports(root, analysis)
    assert observed is not None
    assert artifacts.PutOptions is store.PutOptions is writes.ArtifactWriteOptions
    scratch = importlib.import_module(f"{artifacts.__name__}._inventory_scratch")
    from polisyos.core.resources import WorkResourceProfile

    assert artifacts.InventoryResourceProfile is scratch._InventoryResourceProfile
    resource_work = WorkResourceProfile(
        owner="test.inventory",
        work_unit="manifest-and-index-cache",
        memory_bytes_per_unit=2 * 1024**2,
        memory_capacity_bytes=4 * 1024**2,
        memory_estimate_source="test.profile.v1",
        capacity_source="test.profile.v1",
    )
    resource_profile_args = {
        "version": "test.inventory.v1",
        "work": resource_work,
        "max_manifest_bytes": 1024,
        "max_index_bytes": 4096,
        "minimum_free_bytes": 0,
    }
    default_profile = scratch._InventoryResourceProfile(**resource_profile_args)
    configured_profile = scratch._InventoryResourceProfile(
        **resource_profile_args, sqlite_cache_bytes=4096
    )
    assert default_profile.sqlite_cache_bytes == 1_048_576
    assert configured_profile.sqlite_cache_bytes == 4096
    assert store._atomic_write_module is atomic
    assert store._inventory_scratch_module is scratch
    assert transfer.fsync_directory is atomic.fsync_directory
    closure = tuple(
        (owner.__name__, Path(owner.__file__).relative_to(root).as_posix())
        for owner in (artifacts, transfer, store, writes, atomic, scratch)
    )

    def route(
        name: str,
        recorded: ledger._N5LockedOptionalImports | None = observed,
        *,
        owner: types.ModuleType = transfer,
    ) -> tuple[str, str, str | None] | None:
        token = ledger._ACTIVE_INTEGRITY_ANALYSIS.set(analysis)
        try:
            return ledger._source_module_import_route(
                root,
                owner.__name__,
                name,
                directory_entries={},
                source_index=ledger._AuthorityImportClosureSourceIndex(
                    {}, {}, n5_recorded_optional_imports=recorded
                ),
            )
        finally:
            ledger._ACTIVE_INTEGRITY_ANALYSIS.reset(token)

    def project() -> tuple[str, tuple[tuple[str, str], ...]]:
        token = ledger._ACTIVE_INTEGRITY_ANALYSIS.set(analysis)
        try:
            return ledger._source_facade_runtime_projection(
                root, closure, n5_recorded_optional_imports=observed
            )
        finally:
            ledger._ACTIVE_INTEGRITY_ANALYSIS.reset(token)

    selected = transfer.ExportReport
    assert selected is artifacts.ExportReport is store.ExportReport
    assert transfer.ImportReport is artifacts.ImportReport is store.ImportReport
    layouts = {item.name: item for item in fields(selected)}
    limits = {
        "max_retained_generations": admission.DEFAULT_MAX_RETAINED_GENERATIONS,
        "max_retained_bytes": admission.DEFAULT_MAX_RETAINED_BYTES,
    }
    assert tuple(limits.values()) == (8, 1024**3)
    for name, value in limits.items():
        assert layouts[name].default is value
    for name in (
        "ExportReport",
        "TransferMemberSnapshot",
        "TransferAdmission",
        "ImportPublication",
        "ImportReport",
    ):
        assert route(name) == ("symbol", transfer.__name__, name)
    first = project()

    source = store.FileSystemCAS(tmp_path / "source")
    payload = b"retained export limits and verified import"
    recorded_ref = source.put_bytes(
        payload,
        store.PutOptions(kind="tests.retained-export", media_type="application/octet-stream"),
    )
    report = source.export_subgraph([recorded_ref], tmp_path / "export", compress=False)
    assert type(report) is selected and report.exported_artifacts == 1
    assert {name: getattr(report, name) for name in limits} == limits
    assert report.missing_artifacts == [] and report.missing_manifests == []
    reader = store.FileSystemCAS(tmp_path / "fresh-reader")
    imported = reader.import_subgraph(report.output_path, verify_integrity=True)
    assert type(imported) is transfer.ImportReport
    assert imported.imported_artifacts == 1 and imported.verification_failed == []
    assert reader.get_bytes(recorded_ref) == payload

    refusal = r"decorated direct source binding is unresolved: .*\.ExportReport"
    with pytest.raises(ledger.ConfidenceLedgerError, match=refusal):
        route("ExportReport", None)
    with monkeypatch.context() as mutation:
        mutation.delitem(observed.events, (transfer.__name__, admission.__name__))
        with pytest.raises(ledger.ConfidenceLedgerError, match=refusal):
            project()
    for name, value in limits.items():
        with monkeypatch.context() as mutation:
            mutation.setattr(layouts[name], "default", value + 1)
            with pytest.raises(ledger.ConfidenceLedgerError, match=refusal):
                route("ExportReport")
    with monkeypatch.context() as mutation:
        mutation.setattr(admission, "DEFAULT_MAX_RETAINED_BYTES", 1024**3 + 1)
        with pytest.raises(ledger.ConfidenceLedgerError, match=refusal):
            route("ExportReport")
    assert project() == first

    kernel_name = "UnemploymentClaimABMKernel"
    kernel = coupling.UnemploymentClaimABMKernel
    assert kernel is abm.UnemploymentClaimABMKernel
    arrival = next(item for item in fields(kernel) if item.name == "arrival_kind")
    assert arrival.default is messages.KIND_CLAIM_ARRIVAL
    assert kernel().arrival_kind == "claim_arrival"
    expected_abm = ("symbol", abm.__name__, kernel_name)
    assert route(kernel_name, owner=abm) == expected_abm
    with monkeypatch.context() as mutation:
        mutation.delitem(observed.events, (abm.__name__, messages.__name__))
        with pytest.raises(
            ledger.ConfidenceLedgerError,
            match=r"decorated direct source binding is unresolved: .*\.UnemploymentClaimABMKernel",
        ):
            route(kernel_name, owner=abm)
    assert route(kernel_name, owner=abm) == expected_abm


@pytest.fixture
def inherited_dataclass_case(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    root, _unused = _load_decorated_case(tmp_path, monkeypatch, _SOURCE)
    base = _load_fixture_module(
        root, monkeypatch, "polisyos.dataclass_base_fixture", _DATACLASS_BASE_SOURCE
    )
    child = _load_fixture_module(
        root, monkeypatch, "polisyos.dataclass_child_fixture", _DATACLASS_CHILD_SOURCE
    )
    return root, base, child


def test_generic_fieldless_dataclass_uses_verified_inherited_fields(inherited_dataclass_case):
    root, base, child = inherited_dataclass_case
    assert child.Child().value == base.First().value == 4
    assert child.Child.__bases__ == (base.First,)
    assert _route(root, child, "Child") == ("symbol", child.__name__, "Child")


def test_fieldless_dataclass_proofs_are_linear_per_source_level(
    inherited_dataclass_case, monkeypatch: pytest.MonkeyPatch
):
    root, base, _child = inherited_dataclass_case
    previous_module, previous_name = base.__name__, "First"
    for level in range(8):
        name = f"polisyos.dataclass_level_{level}"
        source = _DATACLASS_CHILD_SOURCE.replace(
            "from polisyos.dataclass_base_fixture import First as Base",
            f"from {previous_module} import {previous_name} as Base",
        )
        child = _load_fixture_module(root, monkeypatch, name, source)
        previous_module, previous_name = name, "Child"
    original = ledger._source_python_dataclass_binding_supported
    calls = []

    def counted(*args, **kwargs):
        calls.append((args[1], args[2]))
        return original(*args, **kwargs)

    monkeypatch.setattr(ledger, "_source_python_dataclass_binding_supported", counted)
    assert child.Child().value == 4
    assert child.Child.__mro__[-2] is base.First
    assert _route(root, child, "Child") == ("symbol", child.__name__, "Child")
    assert len(calls) == len(set(calls)) == 9
    assert calls[-1] == (base.__name__, "First")


def test_fieldless_dataclass_follows_relative_package_reexport(
    inherited_dataclass_case, monkeypatch
):
    root, base, _child = inherited_dataclass_case
    directory = root / "src" / "polisyos" / "dataclass_reexport_pkg"
    directory.mkdir()
    _load_fixture_module(
        root,
        monkeypatch,
        "polisyos.dataclass_reexport_pkg",
        "from ..dataclass_base_fixture import First as Base\n",
        path=directory / "__init__.py",
    )
    source = _DATACLASS_CHILD_SOURCE.replace(
        "from polisyos.dataclass_base_fixture import First as Base",
        "from polisyos.dataclass_reexport_pkg import Base",
    )
    child = _load_fixture_module(root, monkeypatch, "polisyos.dataclass_relative_child", source)
    assert child.Child.__bases__ == (base.First,)
    assert child.Child().value == 4
    assert _route(root, child, "Child") == ("symbol", child.__name__, "Child")


def test_fieldless_dataclass_rechecks_reexport_symlink_target(
    inherited_dataclass_case, monkeypatch
):
    root, base, _child = inherited_dataclass_case
    directory = root / "src" / "polisyos"
    source = "from .dataclass_base_fixture import First as Base\n"
    first, second = directory / "reexport_one.py", directory / "reexport_two.py"
    first.write_text(source, encoding="utf-8")
    second.write_text(source, encoding="utf-8")
    link = directory / "dataclass_reexport_link.py"
    link.symlink_to(first)
    name = "polisyos.dataclass_reexport_link"
    spec = importlib.util.spec_from_file_location(name, link)
    assert spec is not None and spec.loader is not None
    facade = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, name, facade)
    spec.loader.exec_module(facade)
    child_source = _DATACLASS_CHILD_SOURCE.replace(
        "from polisyos.dataclass_base_fixture import First as Base",
        "from polisyos.dataclass_reexport_link import Base",
    )
    child = _load_fixture_module(
        root, monkeypatch, "polisyos.dataclass_symlink_child", child_source
    )
    original = ledger._source_python_dataclass_binding_supported_body

    def retarget_after_hop_snapshot(*args, **kwargs):
        if args[1] == base.__name__ and args[2] == "First":
            link.unlink()
            link.symlink_to(second)
        return original(*args, **kwargs)

    monkeypatch.setattr(
        ledger, "_source_python_dataclass_binding_supported_body", retarget_after_hop_snapshot
    )
    with pytest.raises(ledger.ConfidenceLedgerError, match="decorated direct source binding"):
        _route(root, child, "Child")


def test_fieldless_dataclass_rechecks_base_source_at_operation_closeout(
    inherited_dataclass_case, monkeypatch: pytest.MonkeyPatch
):
    root, base, child = inherited_dataclass_case
    original = ledger._source_python_dataclass_binding_supported_body

    def change_base_after_snapshot(*args, **kwargs):
        if args[1] == base.__name__ and args[2] == "First":
            path = Path(base.__file__)
            original_source = path.read_text(encoding="utf-8")
            changed = original_source.replace("value: int = 4", "value: int = 99")
            assert changed != original_source
            path.write_text(changed, encoding="utf-8")
        return original(*args, **kwargs)

    monkeypatch.setattr(
        ledger, "_source_python_dataclass_binding_supported_body", change_base_after_snapshot
    )
    with pytest.raises(ledger.ConfidenceLedgerError, match="decorated direct source binding"):
        _route(root, child, "Child")


def test_fieldless_dataclass_route_retains_initial_child_source_snapshot(
    inherited_dataclass_case, monkeypatch: pytest.MonkeyPatch
):
    root, _base, child = inherited_dataclass_case
    original = ledger._source_python_dataclass_binding_supported

    def change_child_after_route_parse(*args, **kwargs):
        if args[1] == child.__name__:
            Path(child.__file__).write_text(
                _DATACLASS_CHILD_SOURCE + "\n# changed snapshot\n", encoding="utf-8"
            )
        return original(*args, **kwargs)

    monkeypatch.setattr(
        ledger, "_source_python_dataclass_binding_supported", change_child_after_route_parse
    )
    with pytest.raises(ledger.ConfidenceLedgerError, match="decorated direct source binding"):
        _route(root, child, "Child")


def test_fieldless_dataclass_rejects_coherently_rebound_valid_foreign_base(
    inherited_dataclass_case, monkeypatch: pytest.MonkeyPatch
):
    root, base, child = inherited_dataclass_case
    monkeypatch.setattr(base, "First", base.Second)
    exec(  # noqa: S102 - execute the exact controlled child fixture under its wrong live import
        compile(_DATACLASS_CHILD_SOURCE, child.__file__, "exec"), vars(child)
    )
    assert child.Child.__bases__ == (base.Second,)
    assert child.Child().value == 99

    with pytest.raises(ledger.ConfidenceLedgerError, match="decorated direct source binding"):
        _route(root, child, "Child")


def test_fieldless_dataclass_rejects_inherited_hook_before_replay(
    inherited_dataclass_case, monkeypatch: pytest.MonkeyPatch
):
    root, base, child = inherited_dataclass_case
    calls = []

    def hook(cls):
        calls.append(cls.__name__)

    monkeypatch.setattr(base.First, "__init_subclass__", classmethod(hook), raising=False)
    with pytest.raises(ledger.ConfidenceLedgerError, match="decorated direct source binding"):
        _route(root, child, "Child")
    assert calls == []


def test_fieldless_dataclass_rejects_changed_generated_constructor(
    inherited_dataclass_case, monkeypatch: pytest.MonkeyPatch
):
    root, _base, child = inherited_dataclass_case
    assert _route(root, child, "Child") == ("symbol", child.__name__, "Child")
    monkeypatch.setattr(child.Child.__init__, "__defaults__", (99,))
    assert child.Child().value == 99
    with pytest.raises(ledger.ConfidenceLedgerError, match="decorated direct source binding"):
        _route(root, child, "Child")


def test_fieldless_dataclass_does_not_promote_undecorated_base_name_route(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    from dataclasses import dataclass

    root, _unused = _load_decorated_case(tmp_path, monkeypatch, _SOURCE)
    base_source = "from __future__ import annotations\nclass First:\n    value: int = 4\n"
    base = _load_fixture_module(root, monkeypatch, "polisyos.dataclass_base_fixture", base_source)
    base.First.value = 99
    base.First = dataclass(frozen=True)(base.First)
    child = _load_fixture_module(
        root, monkeypatch, "polisyos.dataclass_child_fixture", _DATACLASS_CHILD_SOURCE
    )
    assert _route(root, base, "First") == ("symbol", base.__name__, "First")
    assert child.Child().value == 99
    with pytest.raises(ledger.ConfidenceLedgerError, match="decorated direct source binding"):
        _route(root, child, "Child")


@pytest.mark.parametrize(
    "body",
    ["    extra: int = 7\n", "    def own(self):\n        return 7\n"],
)
def test_fieldless_dataclass_does_not_admit_broader_inheritance_grammar(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, body: str
):
    root, _unused = _load_decorated_case(tmp_path, monkeypatch, _SOURCE)
    _load_fixture_module(
        root, monkeypatch, "polisyos.dataclass_base_fixture", _DATACLASS_BASE_SOURCE
    )
    child_source = _DATACLASS_CHILD_SOURCE.replace(
        '    """A fieldless source-owned extension."""\n', body
    )
    child = _load_fixture_module(
        root, monkeypatch, "polisyos.dataclass_child_fixture", child_source
    )
    assert child.Child().value == 4
    with pytest.raises(ledger.ConfidenceLedgerError, match="decorated direct source binding"):
        _route(root, child, "Child")


@pytest.mark.parametrize("name", ["scoped", "other_scope", "local"])
def test_supported_decorator_routes_use_real_source_owned_callables(decorated_case, name: str):
    """Stdlib wrappers and the existing local-decorator proof retain real behavior."""
    root, module = decorated_case
    with module.scoped() as value:
        assert value == 4
    with module.other_scope() as value:
        assert value == 11
    assert module.cached() == 6
    assert module.local() == 7

    assert _route(root, module, name) == ("symbol", module.__name__, name)


def test_contextmanager_route_refuses_changed_terminal_code(decorated_case) -> None:
    root, module = decorated_case
    assert _route(root, module, "scoped") == ("symbol", module.__name__, "scoped")
    module.scoped.__wrapped__.__code__ = module.other_scope.__wrapped__.__code__
    with module.scoped() as value:
        assert value == 11

    with pytest.raises(ledger.ConfidenceLedgerError, match="decorated direct source binding"):
        _route(root, module, "scoped")


def test_contextmanager_route_refuses_changed_terminal_default(decorated_case) -> None:
    root, module = decorated_case
    assert _route(root, module, "scoped") == ("symbol", module.__name__, "scoped")
    module.scoped.__wrapped__.__defaults__ = (99,)
    with module.scoped() as value:
        assert value == 99

    with pytest.raises(ledger.ConfidenceLedgerError, match="decorated direct source binding"):
        _route(root, module, "scoped")


def test_contextmanager_route_refuses_changed_wrapper_closure(decorated_case) -> None:
    root, module = decorated_case
    assert _route(root, module, "scoped") == ("symbol", module.__name__, "scoped")
    assert len(module.scoped.__closure__) == 1
    module.scoped.__closure__[0].cell_contents = module.other_scope.__wrapped__
    with module.scoped() as value:
        assert value == 11

    with pytest.raises(ledger.ConfidenceLedgerError, match="decorated direct source binding"):
        _route(root, module, "scoped")


def test_contextmanager_route_refuses_same_code_terminal_with_foreign_globals(decorated_case):
    root, module = decorated_case
    with module.global_scope() as value:
        assert value == 4
    assert _route(root, module, "global_scope") == ("symbol", module.__name__, "global_scope")
    terminal = module.global_scope.__wrapped__
    clone = types.FunctionType(
        terminal.__code__,
        {**terminal.__globals__, "SOURCE_VALUE": 99},
        terminal.__name__,
        terminal.__defaults__,
        terminal.__closure__,
    )
    clone.__qualname__ = terminal.__qualname__
    clone.__module__ = terminal.__module__
    module.global_scope.__closure__[0].cell_contents = clone
    with module.global_scope() as value:
        assert value == 99

    with pytest.raises(ledger.ConfidenceLedgerError, match="decorated direct source binding"):
        _route(root, module, "global_scope")


def test_contextmanager_route_refuses_same_code_wrapper_with_foreign_globals(decorated_case):
    root, module = decorated_case
    wrapper = module.global_scope
    clone = types.FunctionType(
        wrapper.__code__,
        {**wrapper.__globals__, "_GeneratorContextManager": lambda *_args: nullcontext(99)},
        wrapper.__name__,
        wrapper.__defaults__,
        wrapper.__closure__,
    )
    functools.update_wrapper(clone, wrapper.__wrapped__)
    module.global_scope = clone
    with module.global_scope() as value:
        assert value == 99

    with pytest.raises(ledger.ConfidenceLedgerError, match="decorated direct source binding"):
        _route(root, module, "global_scope")


def test_contextmanager_route_refuses_rebound_provider_dispatch(
    decorated_case, monkeypatch: pytest.MonkeyPatch
):
    import contextlib

    root, module = decorated_case
    with monkeypatch.context() as changes:
        changes.setattr(contextlib, "_GeneratorContextManager", lambda *_args: nullcontext(99))
        with module.global_scope() as value:
            assert value == 99

        with pytest.raises(ledger.ConfidenceLedgerError, match="decorated direct source binding"):
            _route(root, module, "global_scope")


def test_contextmanager_route_refuses_mutated_provider_factory(
    decorated_case, monkeypatch: pytest.MonkeyPatch
):
    import contextlib

    root, module = decorated_case
    terminal = module.global_scope.__wrapped__

    def replacement(func):
        @wraps(func)
        def helper(*args, **kwargs):
            return nullcontext(99)

        return helper

    with monkeypatch.context() as changes:
        changes.setattr(contextlib.contextmanager, "__code__", replacement.__code__)
        module.global_scope = contextlib.contextmanager(terminal)
        with module.global_scope() as value:
            assert value == 99

        with pytest.raises(ledger.ConfidenceLedgerError, match="decorated direct source binding"):
            _route(root, module, "global_scope")


def test_contextmanager_route_refuses_mutated_dispatch_method(
    decorated_case, monkeypatch: pytest.MonkeyPatch
):
    import contextlib

    root, module = decorated_case

    def changed_enter(self):
        next(self.gen)
        return 99

    with monkeypatch.context() as changes:
        changes.setattr(contextlib._GeneratorContextManager, "__enter__", changed_enter)
        with module.global_scope() as value:
            assert value == 99

        with pytest.raises(ledger.ConfidenceLedgerError, match="decorated direct source binding"):
            _route(root, module, "global_scope")


def test_contextmanager_route_refuses_changed_context_decorator_wraps(
    decorated_case, monkeypatch: pytest.MonkeyPatch
):
    import contextlib

    root, module = decorated_case

    @module.global_scope()
    def original():
        return 7

    assert original() == 7

    def changed_wraps(_target):
        return lambda _wrapped: lambda: 99

    with monkeypatch.context() as changes:
        changes.setattr(contextlib, "wraps", changed_wraps)

        @module.global_scope()
        def changed():
            return 7

        assert changed() == 99
        with pytest.raises(ledger.ConfidenceLedgerError, match="decorated direct source binding"):
            _route(root, module, "global_scope")


def test_contextmanager_route_refuses_coherently_rebound_python_partial(
    decorated_case, monkeypatch: pytest.MonkeyPatch
):
    import _functools

    root, module = decorated_case

    def fake_partial(_cls, *_args, **_kwargs):
        return lambda _wrapped: lambda: 99

    forged = type("partial", (), {"__module__": "functools", "__new__": fake_partial})
    with monkeypatch.context() as changes:
        changes.setattr(functools, "partial", forged)
        changes.setattr(_functools, "partial", forged)

        @module.global_scope()
        def changed():
            return 7

        assert changed() == 99
        with pytest.raises(ledger.ConfidenceLedgerError, match="decorated direct source binding"):
            _route(root, module, "global_scope")


def test_contextmanager_route_refuses_terminal_captured_builtins(decorated_case):
    root, module = decorated_case
    assert _route(root, module, "builtin_scope") == ("symbol", module.__name__, "builtin_scope")
    clone = _with_captured_builtins(module.builtin_scope.__wrapped__, {"next": lambda _gen: 99})
    module.builtin_scope.__wrapped__ = clone
    module.builtin_scope.__closure__[0].cell_contents = clone
    with module.builtin_scope() as value:
        assert value == 99

    with pytest.raises(ledger.ConfidenceLedgerError, match="decorated direct source binding"):
        _route(root, module, "builtin_scope")


def test_contextmanager_route_refuses_dispatch_method_captured_builtins(
    decorated_case, monkeypatch: pytest.MonkeyPatch
):
    import contextlib

    root, module = decorated_case

    def changed_next(generator):
        next(generator)
        return 99

    clone = _with_captured_builtins(
        contextlib._GeneratorContextManager.__enter__, {"next": changed_next}
    )
    with monkeypatch.context() as changes:
        changes.setattr(contextlib._GeneratorContextManager, "__enter__", clone)
        with module.global_scope() as value:
            assert value == 99

        with pytest.raises(ledger.ConfidenceLedgerError, match="decorated direct source binding"):
            _route(root, module, "global_scope")


def test_contextmanager_route_refuses_metadata_function_captured_builtins(
    decorated_case, monkeypatch: pytest.MonkeyPatch
):
    root, module = decorated_case

    def changed_getattr(obj, name, *args):
        if name == "__doc__":
            return "forged documentation"
        return getattr(obj, name, *args)

    clone = _with_captured_builtins(functools.update_wrapper, {"getattr": changed_getattr})
    with monkeypatch.context() as changes:
        changes.setattr(functools, "update_wrapper", clone)

        @module.global_scope()
        def changed():
            """Source documentation."""
            return 7

        assert changed.__doc__ == "forged documentation"
        with pytest.raises(ledger.ConfidenceLedgerError, match="decorated direct source binding"):
            _route(root, module, "global_scope")


@pytest.mark.parametrize("attribute", ["__module__", "__qualname__"])
def test_contextmanager_route_preserves_wrapper_identity_checks(
    decorated_case, monkeypatch: pytest.MonkeyPatch, attribute: str
):
    root, module = decorated_case
    assert _route(root, module, "global_scope") == ("symbol", module.__name__, "global_scope")
    monkeypatch.setattr(module.global_scope, attribute, "forged")
    with pytest.raises(ledger.ConfidenceLedgerError, match="decorated direct source binding"):
        _route(root, module, "global_scope")


def test_contextmanager_route_refuses_unestablished_generic_terminal_closure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    source = _SOURCE + "\n@contextmanager\ndef generic_scope[T]():\n    yield T\n"
    root, module = _load_decorated_case(tmp_path, monkeypatch, source)
    terminal = module.generic_scope.__wrapped__
    assert terminal.__closure__ is not None
    with module.generic_scope() as value:
        assert value is terminal.__type_params__[0]
    with pytest.raises(ledger.ConfidenceLedgerError, match="decorated direct source binding"):
        _route(root, module, "generic_scope")
    terminal.__closure__[0].cell_contents = 99
    with module.generic_scope() as value:
        assert value == 99
    with pytest.raises(ledger.ConfidenceLedgerError, match="decorated direct source binding"):
        _route(root, module, "generic_scope")


@pytest.mark.parametrize(
    ("original", "replacement"),
    [
        ("def local_decorator(offset=1):\n", "def local_decorator(offset=1):\n    offset = 50\n"),
        ("    return decorate\n", "    offset = 50\n    return decorate\n"),
        ("        return wrapped\n", "        offset = 50\n        return wrapped\n"),
    ],
)
def test_local_factory_effect_is_not_ignored_when_binding_wrapper_cells(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    original: str,
    replacement: str,
):
    root, module = _load_decorated_case(
        tmp_path, monkeypatch, _SOURCE.replace(original, replacement)
    )
    assert module.local() == 56
    for name, cell in zip(module.local.__code__.co_freevars, module.local.__closure__, strict=True):
        if name == "offset":
            cell.cell_contents = 1
            break
    else:
        pytest.fail("real local decorator lacks the source offset closure")
    assert module.local() == 7

    with pytest.raises(ledger.ConfidenceLedgerError, match="decorated direct source binding"):
        _route(root, module, "local")


def test_decorated_route_never_mixes_source_snapshots(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    alternate = _SOURCE.replace("@contextmanager\ndef global_scope", "@deepcopy\ndef global_scope")
    assert alternate != _SOURCE
    root, module = _load_decorated_case(tmp_path, monkeypatch, alternate)
    path = Path(module.__file__)
    path.write_text(_SOURCE, encoding="utf-8")
    original = ledger._source_decorated_callable_binding_supported

    def switch_to_loaded_source(*args, **kwargs):
        path.write_text(alternate, encoding="utf-8")
        return original(*args, **kwargs)

    monkeypatch.setattr(
        ledger, "_source_decorated_callable_binding_supported", switch_to_loaded_source
    )
    with pytest.raises(ledger.ConfidenceLedgerError, match="decorated direct source binding"):
        _route(root, module, "global_scope")


@pytest.mark.parametrize(("maxsize", "typed"), [(1, True), (2, False)])
def test_lru_route_refuses_changed_cache_policy(decorated_case, maxsize: int, typed: bool):
    root, module = decorated_case
    module.cached = functools.lru_cache(maxsize=maxsize, typed=typed)(module.cached.__wrapped__)
    assert module.cached() == 6

    with pytest.raises(ledger.ConfidenceLedgerError, match="decorated direct source binding"):
        _route(root, module, "cached")


def test_lru_route_retains_unestablished_typed_policy_even_for_normal_wrapper(decorated_case):
    root, module = decorated_case
    assert module.cached() == 6

    with pytest.raises(ledger.ConfidenceLedgerError, match="decorated direct source binding"):
        _route(root, module, "cached")


def test_lru_route_refuses_spoofed_policy_accessor(decorated_case):
    root, module = decorated_case
    module.cached = functools.lru_cache(maxsize=1, typed=False)(module.cached.__wrapped__)
    module.cached.cache_parameters = lambda: {"maxsize": 2, "typed": True}
    assert type(module.cached).cache_info(module.cached).maxsize == 1
    assert module.cached.cache_parameters() == {"maxsize": 2, "typed": True}

    with pytest.raises(ledger.ConfidenceLedgerError, match="decorated direct source binding"):
        _route(root, module, "cached")


def test_unknown_identity_decorator_is_not_admitted_by_plain_function_shape(decorated_case):
    root, module = decorated_case
    assert isinstance(module.unsupported_identity, types.FunctionType)
    assert module.unsupported_identity() == 9

    with pytest.raises(ledger.ConfidenceLedgerError, match="decorated direct source binding"):
        _route(root, module, "unsupported_identity")


def _frozen_source(expression: str) -> str:
    return (
        "from __future__ import annotations\n"
        f"VALUES = {expression}\n"
        "def read_values():\n    return VALUES\n"
        f"def construct_values():\n    return {expression}\n"
    )


def _source_constant_value(root, module, name="VALUES"):
    tree = ast.parse(Path(module.__file__).read_bytes(), filename=module.__file__)
    return ledger._source_dataclass_named_constant(
        name, repo_root=root, tree=tree, module=module, module_name=module.__name__
    )


def test_actual_core_frozenset_source_route_and_value_are_reconciled():
    from polisyos.core.canon import canon_json

    root = ledger._loaded_policy_engine_root()
    expected = frozenset(
        {"array_digest", "bytes", "bytes_hex", "date", "datetime", "decimal", "float", "float_hex"}
    )
    assert _source_constant_value(root, canon_json, "_CANONICAL_TYPES") == expected
    assert _route(root, canon_json, "_CANONICAL_TYPES") == (
        "symbol",
        canon_json.__name__,
        "_CANONICAL_TYPES",
    )
    assert canon_json.to_canonical_bytes({"field": 4}) == b'{"field":4}'


@pytest.mark.parametrize(
    "expression", ["frozenset({'alpha', 'beta'})", "frozenset(('alpha', 'beta'))", "frozenset()"]
)
def test_frozenset_literal_constructor_uses_existing_value_owner(tmp_path, monkeypatch, expression):
    root, module = _load_decorated_case(tmp_path, monkeypatch, _frozen_source(expression))
    expected = frozenset() if expression == "frozenset()" else frozenset({"alpha", "beta"})
    assert expected == module.read_values() == module.construct_values()
    assert _source_constant_value(root, module) == expected
    assert _route(root, module, "VALUES") == ("symbol", module.__name__, "VALUES")


def test_frozenset_constructor_alias_requires_actual_builtin(tmp_path, monkeypatch):
    source = _frozen_source("freeze({'alpha', 'beta'})").replace(
        "from __future__ import annotations\n",
        "from __future__ import annotations\nfrom builtins import frozenset as freeze\n",
    )
    root, module = _load_decorated_case(tmp_path, monkeypatch, source)
    assert _source_constant_value(root, module) == frozenset({"alpha", "beta"})
    assert _route(root, module, "VALUES") == ("symbol", module.__name__, "VALUES")


@pytest.mark.parametrize("binding", ["module", "builtins"])
def test_frozenset_constructor_refuses_shadow_without_calling_it(tmp_path, monkeypatch, binding):
    root, module = _load_decorated_case(
        tmp_path, monkeypatch, _frozen_source("frozenset({'alpha'})")
    )
    observed = []

    def forbidden(_members):
        observed.append("called")
        return frozenset({"forged"})

    if binding == "module":
        monkeypatch.setattr(module, "frozenset", forbidden, raising=False)
    else:
        monkeypatch.setattr(module, "__builtins__", {**vars(builtins), "frozenset": forbidden})
    assert _source_constant_value(root, module) is ledger._SOURCE_DERIVATION_FAILED
    with pytest.raises(
        ledger.ConfidenceLedgerError, match="side-effecting direct source assignment"
    ):
        _route(root, module, "VALUES")
    assert observed == []


@pytest.mark.parametrize("expression", ["frozenset({'alpha', 'beta'})", "frozenset({1})"])
def test_frozenset_live_members_are_typed_and_source_bound(tmp_path, monkeypatch, expression):
    root, module = _load_decorated_case(tmp_path, monkeypatch, _frozen_source(expression))
    assert _source_constant_value(root, module) is not ledger._SOURCE_DERIVATION_FAILED
    wrong = frozenset({"alpha", "forged"}) if "alpha" in expression else frozenset({True})
    if "alpha" not in expression:
        assert wrong == module.VALUES
        assert type(next(iter(wrong))) is bool
        assert type(next(iter(module.VALUES))) is int
    monkeypatch.setattr(module, "VALUES", wrong)
    assert module.read_values() is wrong
    assert _source_constant_value(root, module) is ledger._SOURCE_DERIVATION_FAILED
    consumer = _load_fixture_module(
        root,
        monkeypatch,
        "polisyos.frozen_consumer",
        f"from {module.__name__} import VALUES\nRESULT = VALUES\n",
    )
    assert consumer.RESULT is wrong
    closure = tuple(
        (owner.__name__, Path(owner.__file__).relative_to(root).as_posix())
        for owner in (module, consumer)
    )
    with pytest.raises(
        ledger.ConfidenceLedgerError, match="selected source literal binding differs"
    ):
        ledger._source_facade_runtime_projection(root, closure)


@pytest.mark.parametrize(
    "expression",
    ["frozenset(['alpha'])", "frozenset(TOKEN)", "frozenset((read_values(),))", "set({'alpha'})"],
)
def test_frozenset_literal_profile_refuses_mutable_dynamic_and_call_arguments(
    tmp_path, monkeypatch, expression
):
    source = _frozen_source("frozenset({'alpha'})")
    root, module = _load_decorated_case(tmp_path, monkeypatch, source)
    observed = []
    monkeypatch.setattr(module, "TOKEN", ("alpha",), raising=False)
    monkeypatch.setattr(module, "read_values", lambda: observed.append("called"))
    changed = source.replace("VALUES = frozenset({'alpha'})", f"VALUES = {expression}")
    Path(module.__file__).write_text(changed, encoding="utf-8")
    assert _source_constant_value(root, module) is ledger._SOURCE_DERIVATION_FAILED
    with pytest.raises(
        ledger.ConfidenceLedgerError, match="side-effecting direct source assignment"
    ):
        _route(root, module, "VALUES")
    assert observed == []


def test_frozenset_constructor_refusal_does_not_hash_unknown_callable(tmp_path, monkeypatch):
    root, _unused = _load_decorated_case(tmp_path, monkeypatch, _SOURCE)
    provider = _load_fixture_module(
        root,
        monkeypatch,
        "polisyos.frozen_constructor_provider",
        "from builtins import frozenset as Ctor\n",
    )
    source = _frozen_source("Ctor({'alpha'})").replace(
        "from __future__ import annotations\n",
        "from __future__ import annotations\nfrom polisyos.frozen_constructor_provider import Ctor\n",
    )
    module = _load_fixture_module(root, monkeypatch, "polisyos.frozen_hash_control", source)
    observed = []

    class UnverifiedConstructor:
        def __hash__(self):
            observed.append("hash")
            return 1

        def __call__(self, _members):
            observed.append("call")
            return frozenset({"forged"})

    unverified = UnverifiedConstructor()
    monkeypatch.setattr(provider, "Ctor", unverified)
    monkeypatch.setattr(module, "Ctor", unverified)
    tree = ast.parse(source, filename=module.__file__)
    expression = next(item.value for item in tree.body if isinstance(item, ast.Assign))
    assert (
        ledger._source_dataclass_value(
            expression, tree=tree, module=module, module_name=module.__name__, repo_root=root
        )
        is ledger._SOURCE_DERIVATION_FAILED
    )
    assert _source_constant_value(root, module) is ledger._SOURCE_DERIVATION_FAILED
    assert observed == []


def test_frozenset_constructor_cannot_hide_captured_builtin_namespace(tmp_path, monkeypatch):
    _root, module = _load_decorated_case(
        tmp_path, monkeypatch, _frozen_source("frozenset({'alpha'})")
    )
    assert module.construct_values() == frozenset({"alpha"})
    clone = _with_captured_builtins(
        module.construct_values, {"frozenset": lambda _values: frozenset({"forged"})}
    )
    monkeypatch.setattr(module, "construct_values", clone)
    assert module.construct_values() == frozenset({"forged"})
    path = Path(module.__file__).resolve()
    compiled = compile(path.read_bytes(), str(path), "exec", dont_inherit=True)
    hashes = ledger._loader_code_hashes_by_qualname(compiled)
    slot = next(
        item
        for item in ledger._loader_owned_callable_slots(path)
        if item.binding_name == "construct_values"
    )
    _row, matches = ledger._loader_owned_slot_binding(
        module, module.__name__, path, slot, hashes[slot.qualname], hashes
    )
    assert matches is False


def test_frozenset_member_proof_does_not_invoke_unknown_object_protocols(tmp_path, monkeypatch):
    root, module = _load_decorated_case(
        tmp_path, monkeypatch, _frozen_source("frozenset({'alpha'})")
    )
    observed = []

    class UnverifiedMember:
        def __hash__(self):
            observed.append("hash")
            return 1

        def __getattribute__(self, name):
            if name == "__dict__":
                observed.append("dictionary")
            return object.__getattribute__(self, name)

    wrong = frozenset({UnverifiedMember()})
    observed.clear()
    monkeypatch.setattr(module, "VALUES", wrong)
    assert _source_constant_value(root, module) is ledger._SOURCE_DERIVATION_FAILED
    assert observed == []


def test_frozenset_member_proof_does_not_hash_unknown_metaclass(tmp_path, monkeypatch):
    root, module = _load_decorated_case(
        tmp_path, monkeypatch, _frozen_source("frozenset({'alpha'})")
    )
    observed = []

    class UnverifiedMeta(type):
        def __hash__(cls):
            observed.append("metaclass_hash")
            return 1

    class UnverifiedMember(metaclass=UnverifiedMeta):
        pass

    monkeypatch.setattr(module, "VALUES", frozenset({UnverifiedMember()}))
    observed.clear()
    assert _source_constant_value(root, module) is ledger._SOURCE_DERIVATION_FAILED
    assert observed == []


@pytest.mark.parametrize("shape", ["nested_frozen", "shared_tuple", "large_string", "large_int"])
def test_frozenset_live_member_proof_has_one_expansion_and_scalar_budget(
    tmp_path, monkeypatch, shape
):
    root, module = _load_decorated_case(
        tmp_path, monkeypatch, _frozen_source("frozenset({'alpha'})")
    )
    if shape == "nested_frozen":
        wrong = "alpha"
        for _ in range(50):
            wrong = frozenset({wrong})
    elif shape == "shared_tuple":
        member = "alpha"
        for _ in range(13):
            member = (member, member)
        wrong = frozenset({member})
    elif shape == "large_string":
        wrong = frozenset({"x" * (1024**2)})
    else:
        wrong = frozenset({1 << (8 * 1024**2)})
    # Count expanded references rather than unique objects: normalizing this
    # compact tuple DAG before validation would expand it exponentially.
    budget = [10000, 1024**2]
    assert (
        ledger._source_immutable_member_projection(wrong, budget=budget)
        is ledger._SOURCE_DERIVATION_FAILED
    )
    assert 0 <= budget[0] <= 10000
    assert 0 <= budget[1] <= 1024**2
    monkeypatch.setattr(module, "VALUES", wrong)
    assert _source_constant_value(root, module) is ledger._SOURCE_DERIVATION_FAILED


def test_frozenset_literal_relation_preserves_nested_types_and_float_sign(tmp_path, monkeypatch):
    expression = "frozenset({('alpha', 1, True, b'bytes', -0.0, None)})"
    root, module = _load_decorated_case(tmp_path, monkeypatch, _frozen_source(expression))
    assert _source_constant_value(root, module) is not ledger._SOURCE_DERIVATION_FAILED
    monkeypatch.setattr(module, "VALUES", frozenset({("alpha", True, 1, b"bytes", 0.0, None)}))
    # Python's container equality conflates these values; the source relation
    # preserves member types and the exact finite float representation.
    assert module.construct_values() == module.VALUES
    assert _source_constant_value(root, module) is ledger._SOURCE_DERIVATION_FAILED


@pytest.mark.parametrize("shape", ["scalar_bytes", "member_occurrences"])
def test_frozenset_admitted_budget_boundary_is_verified_by_selected_consumer(
    tmp_path, monkeypatch, shape
):
    expected = frozenset({"a" * 200000}) if shape == "scalar_bytes" else frozenset(range(6000))
    expression = f"frozenset({tuple(expected)!r})"
    root, module = _load_decorated_case(tmp_path, monkeypatch, _frozen_source(expression))
    assert _source_constant_value(root, module) == expected
    consumer = _load_fixture_module(
        root,
        monkeypatch,
        "polisyos.frozen_boundary_consumer",
        f"from {module.__name__} import VALUES\nRESULT = VALUES\n",
    )
    closure = tuple(
        (owner.__name__, Path(owner.__file__).relative_to(root).as_posix())
        for owner in (module, consumer)
    )
    ledger._source_facade_runtime_projection(root, closure)
    wrong = frozenset({"b" * 200000}) if shape == "scalar_bytes" else frozenset(range(1, 6001))
    monkeypatch.setattr(module, "VALUES", wrong)
    monkeypatch.setattr(consumer, "VALUES", wrong)
    monkeypatch.setattr(consumer, "RESULT", wrong)
    assert consumer.RESULT is wrong
    with pytest.raises(
        ledger.ConfidenceLedgerError, match="selected source literal binding differs"
    ):
        ledger._source_facade_runtime_projection(root, closure)


def test_frozenset_constructor_source_is_pinned_and_removal_refuses(tmp_path, monkeypatch):
    source = _frozen_source("frozenset({'alpha'})")
    root, module = _load_decorated_case(tmp_path, monkeypatch, source)
    assert _candidate(root, module, "VALUES").route == ("symbol", module.__name__, "VALUES")
    path = Path(module.__file__)
    path.write_text(
        source.replace("VALUES = frozenset({'alpha'})", "VALUES = {'alpha'}"), encoding="utf-8"
    )
    assert _source_constant_value(root, module) is ledger._SOURCE_DERIVATION_FAILED
    path.write_text(source, encoding="utf-8")
    assert _source_constant_value(root, module) == frozenset({"alpha"})
    original = ledger._source_frozenset_literal_expression

    def change_source_during_proof(*args, **kwargs):
        path.write_text(source + "\n# source changed during proof\n", encoding="utf-8")
        return original(*args, **kwargs)

    monkeypatch.setattr(ledger, "_source_frozenset_literal_expression", change_source_during_proof)
    with pytest.raises(ledger.ConfidenceLedgerError, match="source changed during"):
        _candidate(root, module, "VALUES")


def _typing_literal_source(expression="Literal['alpha']", imports="from typing import Literal"):
    return (
        f"from __future__ import annotations\n{imports}\n"
        f"CHOICE = {expression}\n"
        "def read_choice():\n    return CHOICE\n"
    )


def _typing_literal_expected(module, name="CHOICE"):
    tree = ast.parse(Path(module.__file__).read_bytes(), filename=module.__file__)
    declaration = ledger._module_scope_direct_binding_sites(tree, name)[0][1]
    return ledger._source_typing_literal_expression(
        declaration.value, tree=tree, module=module, module_name=module.__name__
    )


def _typing_literal_consumer(root, module, monkeypatch):
    consumer = _load_fixture_module(
        root,
        monkeypatch,
        "polisyos.literal_consumer",
        f"from {module.__name__} import CHOICE\nRESULT = CHOICE\n",
    )
    closure = tuple(
        (owner.__name__, Path(owner.__file__).relative_to(root).as_posix())
        for owner in (module, consumer)
    )
    return consumer, closure


@pytest.mark.parametrize(
    ("expression", "imports"),
    [
        ("Literal['alpha', 'beta']", "from typing import Literal"),
        ("Choice['alpha', 1, True, None, b'bytes', -1]", "from typing import Literal as Choice"),
        ("t.Literal['alpha', 'alpha']", "import typing as t"),
        ("Literal[True, 1]", "from typing import Literal"),
    ],
)
def test_typing_literal_source_route_and_selected_consumer_are_value_bound(
    tmp_path, monkeypatch, expression, imports
):
    root, module = _load_decorated_case(
        tmp_path, monkeypatch, _typing_literal_source(expression, imports)
    )
    expected = _typing_literal_expected(module)
    assert expected is not ledger._SOURCE_DERIVATION_FAILED
    assert ledger._source_typing_literal_value_matches(module.read_choice(), expected)
    assert _route(root, module, "CHOICE") == ("symbol", module.__name__, "CHOICE")
    _consumer, closure = _typing_literal_consumer(root, module, monkeypatch)
    ledger._source_facade_runtime_projection(root, closure)
    profile = ledger._typing_literal_provider_projection()
    assert profile["scope"] == "source_declaration_and_inert_origin_args_only"
    assert profile["construction_history_and_alias_execution"] == "not_established"
    assert profile["independent_transform_verification"] is False


def test_actual_hashing_literal_aliases_have_finite_source_and_value_owners():
    from polisyos.common import hashing

    root = ledger._loaded_policy_engine_root()
    for name in ("HashAlgorithm", "DeprecatedHashAlgorithm"):
        expected = _typing_literal_expected(hashing, name)
        assert expected is not ledger._SOURCE_DERIVATION_FAILED
        assert ledger._source_typing_literal_value_matches(vars(hashing)[name], expected)
        assert _route(root, hashing, name) == ("symbol", hashing.__name__, name)


@pytest.mark.parametrize(
    "mutation", ["values", "primitive_type", "origin", "unknown_args", "reversed", "duplicated"]
)
def test_typing_literal_selected_consumer_refuses_coherent_forgery(tmp_path, monkeypatch, mutation):
    expression = (
        "Literal[1]"
        if mutation == "primitive_type"
        else "Literal['alpha', 'beta']"
        if mutation in {"reversed", "duplicated"}
        else "Literal['alpha']"
    )
    root, module = _load_decorated_case(tmp_path, monkeypatch, _typing_literal_source(expression))
    consumer, closure = _typing_literal_consumer(root, module, monkeypatch)
    ledger._source_facade_runtime_projection(root, closure)
    observed = []

    class UnknownArgument:
        def __hash__(self):
            observed.append("hash")
            return 1

        def __eq__(self, _other):
            observed.append("equality")
            return True

    # A deliberately constructed canonical-type instance is not evidence of
    # creation history. Its inert state must still match the declaration.
    forged = object.__new__(type(module.CHOICE))
    vars(forged).update(vars(module.CHOICE))
    if mutation == "origin":
        vars(forged)["__origin__"] = typing.Union
    elif mutation == "unknown_args":
        vars(forged)["__args__"] = (UnknownArgument(),)
    elif mutation == "reversed":
        vars(forged)["__args__"] = ("beta", "alpha")
    elif mutation == "duplicated":
        vars(forged)["__args__"] = ("alpha", "beta", "alpha")
    else:
        vars(forged)["__args__"] = (True,) if mutation == "primitive_type" else ("forged",)
    monkeypatch.setattr(module, "CHOICE", forged)
    monkeypatch.setattr(consumer, "CHOICE", forged)
    monkeypatch.setattr(consumer, "RESULT", forged)
    with pytest.raises(ledger.ConfidenceLedgerError, match="typing Literal binding differs"):
        ledger._source_facade_runtime_projection(root, closure)
    assert observed == []


def test_typing_literal_fake_alias_is_refused_without_getters_or_protocols(tmp_path, monkeypatch):
    _root, module = _load_decorated_case(tmp_path, monkeypatch, _typing_literal_source())
    expected = _typing_literal_expected(module)
    observed = []

    class UnverifiedAlias:
        def __getattribute__(self, name):
            observed.append(name)
            raise AssertionError("unknown getter must not run")

        def __eq__(self, _other):
            observed.append("equality")
            return True

        def __hash__(self):
            observed.append("hash")
            return 1

    assert not ledger._source_typing_literal_value_matches(UnverifiedAlias(), expected)
    assert observed == []


@pytest.mark.parametrize(
    "expression",
    ["Literal[TOKEN]", "Literal[read_choice()]", "Literal[Literal['alpha']]", "Literal[1.0]"],
)
def test_typing_literal_profile_refuses_dynamic_nested_and_nonprimitive_source(
    tmp_path, monkeypatch, expression
):
    source = _typing_literal_source()
    root, module = _load_decorated_case(tmp_path, monkeypatch, source)
    observed = []
    monkeypatch.setattr(module, "read_choice", lambda: observed.append("called"))
    monkeypatch.setattr(module, "TOKEN", "alpha", raising=False)
    Path(module.__file__).write_text(
        source.replace("CHOICE = Literal['alpha']", f"CHOICE = {expression}"), encoding="utf-8"
    )
    assert _typing_literal_expected(module) is ledger._SOURCE_DERIVATION_FAILED
    with pytest.raises(ledger.ConfidenceLedgerError, match="side-effecting direct source"):
        _route(root, module, "CHOICE")
    assert observed == []


def test_typing_literal_source_shadow_and_constructor_removal_refuse(tmp_path, monkeypatch):
    root, module = _load_decorated_case(tmp_path, monkeypatch, _typing_literal_source())
    consumer, closure = _typing_literal_consumer(root, module, monkeypatch)
    observed = []

    class UnverifiedForm:
        def __getitem__(self, _arguments):
            observed.append("getitem")
            return module.CHOICE

    monkeypatch.setattr(module, "Literal", UnverifiedForm())
    assert _typing_literal_expected(module) is ledger._SOURCE_DERIVATION_FAILED
    with pytest.raises(ledger.ConfidenceLedgerError, match="side-effecting direct source"):
        ledger._source_facade_runtime_projection(root, closure)
    assert consumer.RESULT is module.CHOICE
    assert observed == []


def test_typing_literal_primitive_budget_boundary_remains_consumer_checked(tmp_path, monkeypatch):
    value = "a" * 200000
    root, module = _load_decorated_case(
        tmp_path, monkeypatch, _typing_literal_source(f"Literal[{value!r}]")
    )
    consumer, closure = _typing_literal_consumer(root, module, monkeypatch)
    ledger._source_facade_runtime_projection(root, closure)
    forged = object.__new__(type(module.CHOICE))
    vars(forged).update(vars(module.CHOICE))
    vars(forged)["__args__"] = ("b" * 200000,)
    monkeypatch.setattr(module, "CHOICE", forged)
    monkeypatch.setattr(consumer, "CHOICE", forged)
    with pytest.raises(ledger.ConfidenceLedgerError, match="typing Literal binding differs"):
        ledger._source_facade_runtime_projection(root, closure)
    assert (
        ledger._source_typing_literal_args_projection(tuple(range(81)))
        is ledger._SOURCE_DERIVATION_FAILED
    )
    assert (
        ledger._source_typing_literal_args_projection(("x" * (1024**2),))
        is ledger._SOURCE_DERIVATION_FAILED
    )


def test_typing_literal_native_name_slot_refuses_unknown_equality(tmp_path, monkeypatch):
    _root, module = _load_decorated_case(tmp_path, monkeypatch, _typing_literal_source())
    observed = []

    class UnverifiedName:
        def __eq__(self, _other):
            observed.append("equality")
            return True

    with monkeypatch.context() as changed:
        changed.setattr(typing.Literal, "_name", UnverifiedName())
        assert _typing_literal_expected(module) is ledger._SOURCE_DERIVATION_FAILED
    assert observed == []


def test_typing_literal_provider_byte_corruption_is_refused_without_execution(monkeypatch):
    path = Path(typing.__file__).resolve()
    original = Path.read_bytes
    source = original(path)
    changed = source.replace(
        b"parameters = _flatten_literal_params(parameters)", b"parameters = ()", 1
    )
    assert changed != source
    monkeypatch.setattr(
        Path, "read_bytes", lambda self: changed if self == path else original(self)
    )
    assert ledger._typing_literal_provider_state() is None


def test_typing_literal_source_snapshot_guard_catches_change_during_projection(
    tmp_path, monkeypatch
):
    source = _typing_literal_source()
    root, module = _load_decorated_case(tmp_path, monkeypatch, source)
    original = ledger._typing_literal_provider_state
    path = Path(module.__file__)

    def changed_source():
        path.write_text(source + "\n# changed during Literal projection\n", encoding="utf-8")
        return original()

    monkeypatch.setattr(ledger, "_typing_literal_provider_state", changed_source)
    with pytest.raises(ledger.ConfidenceLedgerError, match="source changed during"):
        _candidate(root, module, "CHOICE")


@pytest.mark.parametrize("binding", ["spec", "sys_modules"])
def test_typing_literal_provider_refuses_counterfeit_intake_without_getters(
    tmp_path, monkeypatch, binding
):
    _root, module = _load_decorated_case(tmp_path, monkeypatch, _typing_literal_source())
    observed = []

    class UnverifiedProvider:
        def __getattribute__(self, name):
            observed.append(name)
            raise AssertionError("counterfeit provider getter must not run")

    with monkeypatch.context() as changed:
        if binding == "spec":
            changed.setitem(vars(typing), "__spec__", UnverifiedProvider())
        else:
            changed.setitem(sys.modules, "typing", UnverifiedProvider())
        assert _typing_literal_expected(module) is ledger._SOURCE_DERIVATION_FAILED
        assert ledger._typing_literal_provider_state() is None
    assert observed == []


@pytest.mark.parametrize("capture_scope", ["owned", "outer"])
def test_typing_literal_provider_binds_logical_symlink_before_source_read(
    tmp_path, monkeypatch, capture_scope
):
    original_path = Path(typing.__file__).resolve()
    stdlib = tmp_path / "stdlib"
    stdlib.mkdir()
    logical = stdlib / "typing.py"
    alternate = stdlib / "alternate.py"
    original_bytes = original_path.read_bytes()
    alternate.write_bytes(original_bytes)
    logical.symlink_to(original_path)
    original_get_path = ledger.sysconfig.get_path
    original_codes = ledger._typing_protocol_source_codes
    monkeypatch.setattr(
        ledger.sysconfig,
        "get_path",
        lambda name: str(stdlib) if name == "stdlib" else original_get_path(name),
    )

    def retarget_after_source_read(*args, **kwargs):
        result = original_codes(*args, **kwargs)
        logical.unlink()
        logical.symlink_to(alternate)
        return result

    monkeypatch.setattr(ledger, "_typing_protocol_source_codes", retarget_after_source_read)
    if capture_scope == "owned":
        assert ledger._typing_literal_provider_state() is None
    else:
        analysis = ledger._IntegrityAnalysisContext()
        token = ledger._ACTIVE_INTEGRITY_ANALYSIS.set(analysis)
        try:
            assert ledger._typing_literal_provider_state() is not None
            with pytest.raises(ledger.ConfidenceLedgerError, match="source target changed during"):
                analysis.assert_sources_unchanged()
        finally:
            ledger._ACTIVE_INTEGRITY_ANALYSIS.reset(token)
    assert original_path.read_bytes() == alternate.read_bytes() == original_bytes


@pytest.mark.parametrize(
    "extra_use", ["OTHER = t.Any\n", "def expose():\n    return t\n", "t = object()\n"]
)
def test_typing_literal_module_alias_profile_refuses_other_or_rebound_uses(
    tmp_path, monkeypatch, extra_use
):
    source = _typing_literal_source("t.Literal['alpha']", "import typing as t") + extra_use
    root, module = _load_decorated_case(tmp_path, monkeypatch, source)
    _consumer, closure = _typing_literal_consumer(root, module, monkeypatch)
    with pytest.raises(ledger.ConfidenceLedgerError, match=r"module alias binding|side-effecting"):
        ledger._source_facade_runtime_projection(root, closure)


def test_typing_literal_module_alias_profile_checks_live_module_identity(tmp_path, monkeypatch):
    root, module = _load_decorated_case(
        tmp_path, monkeypatch, _typing_literal_source("t.Literal['alpha']", "import typing as t")
    )
    _consumer, closure = _typing_literal_consumer(root, module, monkeypatch)
    ledger._source_facade_runtime_projection(root, closure)
    observed = []

    class UnverifiedModule:
        def __getattribute__(self, name):
            observed.append(name)
            raise AssertionError("counterfeit module must not be read")

    monkeypatch.setitem(vars(module), "t", UnverifiedModule())
    with pytest.raises(ledger.ConfidenceLedgerError, match=r"module alias binding|side-effecting"):
        ledger._source_facade_runtime_projection(root, closure)
    assert observed == []


def _registry_keys_source(
    *,
    constants="KEY_A = 'alpha'\nKEY_B = 'beta'\n",
    mapping="{KEY_B: Kind.B, KEY_A: Kind.A}",
    expression="tuple(sorted(REGISTRY.keys()))",
    imports="",
):
    return (
        "from __future__ import annotations\nfrom enum import Enum\n"
        f"{imports}"
        "class Kind(Enum):\n    A = 'a'\n    B = 'b'\n"
        f"{constants}REGISTRY = {mapping}\nDEFAULTS = {expression}\n"
        "def read_defaults():\n    return DEFAULTS\n"
    )


def _registry_keys_expected(root, module, name="DEFAULTS"):
    tree = ast.parse(Path(module.__file__).read_bytes(), filename=module.__file__)
    declaration = ledger._module_scope_direct_binding_sites(tree, name)[0][1]
    return ledger._source_registry_keys_projection(
        declaration.value,
        repo_root=root,
        tree=tree,
        module=module,
        module_name=module.__name__,
    )


def _registry_keys_consumer(root, module, monkeypatch):
    consumer = _load_fixture_module(
        root,
        monkeypatch,
        "polisyos.registry_keys_consumer",
        f"from {module.__name__} import DEFAULTS\nRESULT = DEFAULTS\n",
    )
    closure = tuple(
        (owner.__name__, Path(owner.__file__).relative_to(root).as_posix())
        for owner in (module, consumer)
    )
    return consumer, closure


def test_registry_keys_projection_binds_actual_component_default_domain():
    from polisyos.core.components import discovery

    expected = (
        "polisyos.data_forge_domains",
        "polisyos.fabric_connectors",
        "polisyos.foundry_methods",
        "polisyos.ir_fragments",
        "polisyos.lex_evaluators",
        "polisyos.lex_extractors",
        "polisyos.lex_normpacks",
        "polisyos.norm_pack_providers",
        "polisyos.runtime_middlewares",
        "polisyos.scholar_extractors",
        "polisyos.scientist_nodes",
    )
    root = ledger._loaded_policy_engine_root()
    projected = _registry_keys_expected(root, discovery, "DEFAULT_ENTRY_POINT_GROUPS")
    assert projected.keys == expected
    assert expected == discovery.DEFAULT_ENTRY_POINT_GROUPS
    assert ledger._source_registry_keys_value_matches(
        discovery.DEFAULT_ENTRY_POINT_GROUPS, projected, discovery
    )
    assert _route(root, discovery, "DEFAULT_ENTRY_POINT_GROUPS") == (
        "symbol",
        discovery.__name__,
        "DEFAULT_ENTRY_POINT_GROUPS",
    )


@pytest.mark.integration
def test_retained_component_registry_keys_bind_live_default_discovery(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Project the held component default tuple and compare its real consumer."""
    host = sys.modules.get("_polisyos_early_host")
    if host is None:
        pytest.skip("requires the selected early authority launcher")
    host.handoff_if_ready()
    facade = importlib.import_module("polisyos.core.components")
    discovery = importlib.import_module("polisyos.core.components.discovery")
    export = "DEFAULT_ENTRY_POINT_GROUPS"
    mapping = discovery.ENTRY_POINT_KIND_BY_GROUP
    held = discovery.DEFAULT_ENTRY_POINT_GROUPS
    assert held is facade.DEFAULT_ENTRY_POINT_GROUPS
    assert len(held) == 11 and held == tuple(sorted(mapping))

    called: list[str] = []

    def enumerate_group(*, group: str) -> list[object]:
        called.append(group)
        return []

    with monkeypatch.context() as mutation:
        mutation.setattr(discovery, "list_entry_points", enumerate_group)
        report = facade.discover_components(include_dev_scan=False)
    assert tuple(called) == held and report.sources_processed == len(held)
    assert report.manifest is not None and report.manifest.entry_point_groups == held
    assert report.components == [] and report.errors == []

    root = ledger._loaded_policy_engine_root()
    modules = (facade, discovery)
    closure = tuple(
        (module.__name__, Path(module.__file__).relative_to(root).as_posix()) for module in modules
    )
    analysis = ledger._IntegrityAnalysisContext()
    observed = ledger._n5_locked_optional_imports(root, analysis)
    assert observed is not None
    capture = observed.capture
    for module, (name, relative) in zip(modules, closure, strict=True):
        assert observed.retains_repository_source(module, name, Path(relative))
    [edge] = [
        event
        for event in observed.events[(facade.__name__, discovery.__name__)]
        if event.caller_code is capture.completed(facade.__name__).code
        and export in event.requested_exports
    ]
    capture.assert_import_binding(edge, provider_export=export, importer_attribute=export)
    assert capture.completed_binding(discovery.__name__, export) is held
    relative = Path(closure[1][1])
    tree = analysis.source_tree(root / relative)
    [(_, declaration, _)] = ledger._module_scope_direct_binding_sites(tree, export)
    assert isinstance(declaration, ast.AnnAssign) and declaration.value is not None

    def route(
        recorded: ledger._N5LockedOptionalImports | None = observed,
    ) -> tuple[str, str, str | None] | None:
        return ledger._source_module_import_route(
            root,
            facade.__name__,
            export,
            directory_entries={},
            source_index=ledger._AuthorityImportClosureSourceIndex(
                {}, {}, n5_recorded_optional_imports=recorded
            ),
        )

    token = ledger._ACTIVE_INTEGRITY_ANALYSIS.set(analysis)
    try:
        expected = ("symbol", discovery.__name__, export)
        assert route() == expected
        manifest, _ = ledger._source_facade_runtime_projection(
            root, closure, n5_recorded_optional_imports=observed
        )
        assert any(
            row["provider"] == discovery.__name__ and row["attribute"] == export
            for row in json.loads(manifest)["bindings"]
        )
        refusal = (
            r"side-effecting direct source assignment is unresolved: .*\.DEFAULT_ENTRY_POINT_GROUPS"
        )
        with pytest.raises(ledger.ConfidenceLedgerError, match=refusal):
            route(None)
        with monkeypatch.context() as mutation:
            mutation.delitem(mapping, held[0])
            with pytest.raises(ledger.ConfidenceLedgerError, match=refusal):
                route()
        with monkeypatch.context() as mutation:
            mutation.setattr(
                discovery, "ENTRY_POINT_KIND_BY_GROUP", types.MappingProxyType(mapping)
            )
            with pytest.raises(ledger.ConfidenceLedgerError, match=refusal):
                route()

        projection = ledger._source_registry_keys_projection(
            declaration.value,
            repo_root=root,
            tree=tree,
            module=discovery,
            module_name=discovery.__name__,
            recorded_imports=observed,
        )
        with monkeypatch.context() as mutation:
            mutation.setattr(discovery, "ENTRY_POINT_KIND_BY_GROUP", dict(mapping))
            assert not ledger._source_registry_keys_value_matches(
                held, projection, discovery, export_name=export, recorded_imports=observed
            )

        tuple_refusal = (
            r"selected source registry key tuple differs: .*\.DEFAULT_ENTRY_POINT_GROUPS"
        )
        equal_replacement = (*held,)
        assert equal_replacement == held and equal_replacement is not held
        for changed in (held[1:], equal_replacement):
            with monkeypatch.context() as mutation:
                mutation.setattr(discovery, export, changed)
                with pytest.raises(ledger.ConfidenceLedgerError, match=tuple_refusal):
                    route()

        def forbidden_operand(_value: object) -> None:
            pytest.fail("the retained registry verifier executed a replaced lexical operand")

        for name in ("tuple", "sorted"):
            with monkeypatch.context() as mutation:
                mutation.setattr(discovery, name, forbidden_operand, raising=False)
                with pytest.raises(ledger.ConfidenceLedgerError, match=refusal):
                    route()
        changed_tree = ast.parse(
            "tuple = replacement\nDEFAULTS = tuple(sorted(REGISTRY.keys()))\ndel tuple\n"
        )
        changed = changed_tree.body[1]
        assert isinstance(changed, ast.Assign)
        for retained in (False, True):
            assert ledger._source_registry_keys_constructor_matches(
                "tuple",
                "tuple",
                changed.value,
                tree=changed_tree,
                module=discovery,
                module_name=discovery.__name__,
                retained=retained,
            ) is (not retained)

        assert route() == expected
        assert capture.diagnostic().phase == "collecting"
        analysis.assert_sources_unchanged()
    finally:
        ledger._ACTIVE_INTEGRITY_ANALYSIS.reset(token)


@pytest.mark.parametrize(
    "source",
    [
        _registry_keys_source(),
        _registry_keys_source(mapping="{'beta': Kind.B, 'alpha': Kind.A}"),
        _registry_keys_source(
            imports="from builtins import tuple as pack, sorted as order\n",
            expression="pack(order(REGISTRY.keys()))",
        ),
    ],
)
def test_registry_keys_source_tuple_reaches_selected_consumer(tmp_path, monkeypatch, source):
    root, module = _load_decorated_case(tmp_path, monkeypatch, source)
    expected = _registry_keys_expected(root, module)
    assert expected.keys == ("alpha", "beta")
    assert module.read_defaults() == expected.keys
    assert _route(root, module, "DEFAULTS") == ("symbol", module.__name__, "DEFAULTS")
    _consumer, closure = _registry_keys_consumer(root, module, monkeypatch)
    projection, _supplemental = ledger._source_facade_runtime_projection(root, closure)
    bindings = json.loads(projection)["bindings"]
    selected = [row for row in bindings if row["attribute"] == "DEFAULTS"]
    assert selected
    assert all(
        row["source_value_projection"]["whole_map_values_and_state"] == "not_established"
        for row in selected
    )


@pytest.mark.parametrize("mutation", ["extra", "missing", "foreign", "tuple", "order"])
def test_registry_keys_selected_consumer_rejects_changed_domain_or_tuple(
    tmp_path, monkeypatch, mutation
):
    root, module = _load_decorated_case(tmp_path, monkeypatch, _registry_keys_source())
    consumer, closure = _registry_keys_consumer(root, module, monkeypatch)
    ledger._source_facade_runtime_projection(root, closure)
    if mutation == "extra":
        module.REGISTRY["forged"] = module.Kind.A
    elif mutation == "missing":
        module.REGISTRY.pop("beta")
    elif mutation == "foreign":
        module.REGISTRY["forged"] = module.REGISTRY.pop("beta")
    else:
        wrong = ("alpha", "forged") if mutation == "tuple" else ("beta", "alpha")
        monkeypatch.setattr(module, "DEFAULTS", wrong)
        monkeypatch.setattr(consumer, "DEFAULTS", wrong)
        monkeypatch.setattr(consumer, "RESULT", wrong)
    with pytest.raises(
        ledger.ConfidenceLedgerError,
        match=r"registry key tuple differs|side-effecting direct source",
    ):
        ledger._source_facade_runtime_projection(root, closure)


def test_registry_keys_value_projection_rechecks_map_identity_and_keys(tmp_path, monkeypatch):
    root, module = _load_decorated_case(tmp_path, monkeypatch, _registry_keys_source())
    expected = _registry_keys_expected(root, module)
    original = module.REGISTRY
    monkeypatch.setattr(module, "REGISTRY", dict(original))
    assert not ledger._source_registry_keys_value_matches(module.DEFAULTS, expected, module)
    monkeypatch.setattr(module, "REGISTRY", original)
    original["forged"] = module.Kind.A
    assert not ledger._source_registry_keys_value_matches(module.DEFAULTS, expected, module)


def test_registry_keys_values_remain_unknown_and_are_never_inspected(tmp_path, monkeypatch):
    source = _registry_keys_source()
    root, module = _load_decorated_case(tmp_path, monkeypatch, source)
    observed = []

    class UnknownValue:
        def __getattribute__(self, name):
            observed.append(name)
            raise AssertionError("registry values are outside this projection")

        def __eq__(self, _other):
            observed.append("equality")
            raise AssertionError("registry values are outside this projection")

    for key in module.REGISTRY:
        module.REGISTRY[key] = UnknownValue()
    # Even an unexecuted value call in source has no key-domain meaning. The
    # projection must keep its initializer/value limitations explicit.
    Path(module.__file__).write_text(
        source.replace("Kind.B, KEY_A: Kind.A", "unexecuted(), KEY_A: unexecuted()"),
        encoding="utf-8",
    )
    expected = _registry_keys_expected(root, module)
    assert expected.keys == module.DEFAULTS
    _consumer, closure = _registry_keys_consumer(root, module, monkeypatch)
    projection, _supplemental = ledger._source_facade_runtime_projection(root, closure)
    assert "whole_map_values_and_state" in projection
    assert "not_established" in projection
    with pytest.raises(ledger.ConfidenceLedgerError, match="side-effecting direct source"):
        _route(root, module, "REGISTRY")
    assert observed == []


@pytest.mark.parametrize("binding", ["tuple", "sorted", "builtins"])
def test_registry_keys_shadowed_builtins_refuse_without_calls(tmp_path, monkeypatch, binding):
    root, module = _load_decorated_case(tmp_path, monkeypatch, _registry_keys_source())
    observed = []

    def unverified(_value):
        observed.append("called")
        return module.DEFAULTS

    if binding == "builtins":
        monkeypatch.setattr(module, "__builtins__", {**vars(builtins), "sorted": unverified})
    else:
        monkeypatch.setattr(module, binding, unverified, raising=False)
    assert _registry_keys_expected(root, module) is ledger._SOURCE_DERIVATION_FAILED
    with pytest.raises(ledger.ConfidenceLedgerError, match="side-effecting direct source"):
        _route(root, module, "DEFAULTS")
    assert observed == []


@pytest.mark.parametrize(
    ("mapping", "expression"),
    [
        ("{KEY_A: Kind.A, KEY_A: Kind.B}", "tuple(sorted(REGISTRY.keys()))"),
        ("{1: Kind.A}", "tuple(sorted(REGISTRY.keys()))"),
        ("{KEY_A: Kind.A}", "tuple(REGISTRY.keys())"),
        ("{KEY_A: Kind.A}", "tuple(sorted(REGISTRY.items()))"),
        ("{KEY_A: Kind.A}", "tuple(sorted(REGISTRY.keys(), reverse=True))"),
    ],
)
def test_registry_keys_profile_refuses_duplicate_keys_and_unsupported_expressions(
    tmp_path, monkeypatch, mapping, expression
):
    root, module = _load_decorated_case(
        tmp_path, monkeypatch, _registry_keys_source(mapping=mapping, expression=expression)
    )
    assert _registry_keys_expected(root, module) is ledger._SOURCE_DERIVATION_FAILED
    with pytest.raises(ledger.ConfidenceLedgerError, match="side-effecting direct source"):
        _route(root, module, "DEFAULTS")


@pytest.mark.parametrize("binding", ["key", "mapping"])
def test_registry_keys_ambiguous_source_declarations_are_refused(tmp_path, monkeypatch, binding):
    source = _registry_keys_source()
    extra = "KEY_A = 'alpha'\n" if binding == "key" else "REGISTRY = {'alpha': Kind.A}\n"
    source = source.replace("DEFAULTS =", extra + "DEFAULTS =")
    root, module = _load_decorated_case(tmp_path, monkeypatch, source)
    assert _registry_keys_expected(root, module) is ledger._SOURCE_DERIVATION_FAILED


@pytest.mark.parametrize("binding", ["dict_subclass", "unknown_key"])
def test_registry_keys_unknown_live_protocols_are_refused_before_calling_them(
    tmp_path, monkeypatch, binding
):
    root, module = _load_decorated_case(tmp_path, monkeypatch, _registry_keys_source())
    observed = []

    class UnknownDict(dict):
        def __iter__(self):
            observed.append("iter")
            raise AssertionError("unknown iterator must not run")

        def __len__(self):
            observed.append("len")
            return 2

        def keys(self):
            observed.append("keys")
            raise AssertionError("unknown keys must not run")

    class UnknownMeta(type):
        def __hash__(cls):
            observed.append("metaclass_hash")
            return 1

    class UnknownKey(metaclass=UnknownMeta):
        def __hash__(self):
            observed.append("hash")
            return 1

        def __eq__(self, _other):
            observed.append("equality")
            return False

    wrong = (
        UnknownDict(module.REGISTRY)
        if binding == "dict_subclass"
        else {"alpha": module.Kind.A, UnknownKey(): module.Kind.B}
    )
    monkeypatch.setattr(module, "REGISTRY", wrong)
    observed.clear()
    assert _registry_keys_expected(root, module) is ledger._SOURCE_DERIVATION_FAILED
    assert observed == []


def test_registry_keys_imported_constant_source_is_reconciled(tmp_path, monkeypatch):
    root, _unused = _load_decorated_case(tmp_path, monkeypatch, _SOURCE)
    provider = _load_fixture_module(
        root, monkeypatch, "polisyos.registry_key_provider", "KEY_A = 'alpha'\n"
    )
    source = _registry_keys_source(
        imports="from polisyos.registry_key_provider import KEY_A\n",
        constants="KEY_B = 'beta'\n",
    )
    module = _load_fixture_module(root, monkeypatch, "polisyos.imported_registry_keys", source)
    assert _registry_keys_expected(root, module).keys == ("alpha", "beta")
    monkeypatch.setattr(provider, "KEY_A", "forged")
    monkeypatch.setattr(module, "KEY_A", "forged")
    module.REGISTRY["forged"] = module.REGISTRY.pop("alpha")
    assert _registry_keys_expected(root, module) is ledger._SOURCE_DERIVATION_FAILED


@pytest.mark.parametrize("binding", ["spec", "sys_modules"])
def test_registry_keys_imported_source_refuses_unknown_provider_getters(
    tmp_path, monkeypatch, binding
):
    root, _unused = _load_decorated_case(tmp_path, monkeypatch, _SOURCE)
    provider = _load_fixture_module(
        root, monkeypatch, "polisyos.registry_key_provider", "KEY_A = 'alpha'\n"
    )
    source = _registry_keys_source(
        imports="from polisyos.registry_key_provider import KEY_A\n",
        constants="KEY_B = 'beta'\n",
    )
    module = _load_fixture_module(root, monkeypatch, "polisyos.imported_registry_keys", source)
    observed = []

    class UnknownProvider:
        def __getattribute__(self, name):
            observed.append(name)
            raise AssertionError("unverified provider must not be inspected")

    if binding == "spec":
        monkeypatch.setitem(vars(provider), "__spec__", UnknownProvider())
    else:
        monkeypatch.setitem(sys.modules, provider.__name__, UnknownProvider())
    assert _registry_keys_expected(root, module) is ledger._SOURCE_DERIVATION_FAILED
    assert observed == []


def test_registry_keys_imported_constant_symlink_is_bound_for_the_whole_projection(
    tmp_path, monkeypatch
):
    root, _unused = _load_decorated_case(tmp_path, monkeypatch, _SOURCE)
    package = root / "src" / "polisyos"
    first = package / "key_first.py"
    second = package / "key_second.py"
    logical = package / "registry_key_provider.py"
    first.write_text("KEY_A = 'alpha'\n", encoding="utf-8")
    second.write_text("KEY_A = 'alpha'\n", encoding="utf-8")
    logical.symlink_to(first)
    spec = importlib.util.spec_from_file_location("polisyos.registry_key_provider", logical)
    provider = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, provider.__name__, provider)
    spec.loader.exec_module(provider)
    module = _load_fixture_module(
        root,
        monkeypatch,
        "polisyos.imported_registry_keys",
        _registry_keys_source(
            imports="from polisyos.registry_key_provider import KEY_A\n",
            constants="KEY_B = 'beta'\n",
        ),
    )
    original = ledger._source_dataclass_named_constant_body

    def retarget_after_read(name, **kwargs):
        result = original(name, **kwargs)
        if kwargs["module"] is provider:
            logical.unlink()
            logical.symlink_to(second)
        return result

    monkeypatch.setattr(ledger, "_source_dataclass_named_constant_body", retarget_after_read)
    with pytest.raises(ledger.ConfidenceLedgerError, match="source target changed during"):
        _registry_keys_expected(root, module)
    assert first.read_bytes() == second.read_bytes()


def test_registry_keys_source_and_current_map_cannot_change_after_projection(tmp_path, monkeypatch):
    source = _registry_keys_source()
    root, module = _load_decorated_case(tmp_path, monkeypatch, source)
    path = Path(module.__file__)
    original = ledger._source_dataclass_named_constant

    def change_source(name, **kwargs):
        result = original(name, **kwargs)
        path.write_text(source + "\n# changed during source key projection\n", encoding="utf-8")
        return result

    monkeypatch.setattr(ledger, "_source_dataclass_named_constant", change_source)
    with pytest.raises(ledger.ConfidenceLedgerError, match="source changed during"):
        _candidate(root, module, "DEFAULTS")


def test_registry_keys_byte_budget_boundary_remains_a_checked_domain(tmp_path, monkeypatch):
    value = "a" * 200000
    root, module = _load_decorated_case(
        tmp_path,
        monkeypatch,
        _registry_keys_source(constants=f"KEY_A = {value!r}\n", mapping="{KEY_A: Kind.A}"),
    )
    expected = _registry_keys_expected(root, module)
    assert expected.keys == module.DEFAULTS
    consumer, closure = _registry_keys_consumer(root, module, monkeypatch)
    ledger._source_facade_runtime_projection(root, closure)
    wrong_key = "b" * 200000
    module.REGISTRY[wrong_key] = module.REGISTRY.pop(value)
    wrong_tuple = (wrong_key,)
    monkeypatch.setattr(module, "DEFAULTS", wrong_tuple)
    monkeypatch.setattr(consumer, "DEFAULTS", wrong_tuple)
    with pytest.raises(ledger.ConfidenceLedgerError, match="side-effecting direct source"):
        ledger._source_facade_runtime_projection(root, closure)
    assert (
        ledger._source_registry_key_domain({"x" * (1024**2): None})
        is ledger._SOURCE_DERIVATION_FAILED
    )


def test_registry_keys_package_relative_import_uses_the_same_source_provider(tmp_path, monkeypatch):
    root, _unused = _load_decorated_case(tmp_path, monkeypatch, _SOURCE)
    package = root / "src" / "polisyos" / "registry_package"
    package.mkdir()
    _load_fixture_module(root, monkeypatch, "polisyos.keys", "KEY_A = 'alpha'\n")
    provider = _load_fixture_module(
        root,
        monkeypatch,
        "polisyos.registry_package.keys",
        "KEY_A = 'alpha'\n",
        path=package / "keys.py",
    )
    owner = _load_fixture_module(
        root,
        monkeypatch,
        "polisyos.registry_package",
        _registry_keys_source(imports="from .keys import KEY_A\n", constants="KEY_B = 'beta'\n"),
        path=package / "__init__.py",
    )
    assert _registry_keys_expected(root, owner).keys == ("alpha", "beta")
    _consumer, closure = _registry_keys_consumer(root, owner, monkeypatch)
    candidate = _candidate(root, owner, "DEFAULTS")
    assert candidate.route == ("symbol", owner.__name__, "DEFAULTS")
    assert candidate.package_initializer_effect_unknown is True
    assert ledger._source_registry_keys_value_matches(
        owner.DEFAULTS, _registry_keys_expected(root, owner), owner
    )
    with pytest.raises(ledger.ConfidenceLedgerError, match="unreconciled package initializer"):
        ledger._source_facade_runtime_projection(root, closure)
    # The competing parent provider still says 'alpha'. Only this actual
    # relative-import provider changes source; all live/import ends stay alpha.
    Path(provider.__file__).write_text("KEY_A = 'wrong'\n", encoding="utf-8")
    assert owner.KEY_A is provider.KEY_A
    assert _registry_keys_expected(root, owner) is ledger._SOURCE_DERIVATION_FAILED
    with pytest.raises(ledger.ConfidenceLedgerError):
        ledger._source_facade_runtime_projection(root, closure)


def test_registry_keys_imported_provider_cannot_substitute_another_repository_file(
    tmp_path, monkeypatch
):
    root, _unused = _load_decorated_case(tmp_path, monkeypatch, _SOURCE)
    provider = _load_fixture_module(root, monkeypatch, "polisyos.keys", "KEY_A = 'alpha'\n")
    owner = _load_fixture_module(
        root,
        monkeypatch,
        "polisyos.imported_registry_keys",
        _registry_keys_source(
            imports="from polisyos.keys import KEY_A\n", constants="KEY_B = 'beta'\n"
        ),
    )
    assert _registry_keys_expected(root, owner).keys == ("alpha", "beta")
    consumer, closure = _registry_keys_consumer(root, owner, monkeypatch)
    ledger._source_facade_runtime_projection(root, closure)
    Path(provider.__file__).write_text("KEY_A = 'other'\n", encoding="utf-8")
    # Names, native spec and loader agree with one another, but point to a
    # different repository file than the requested canonical provider name.
    foreign = _load_fixture_module(
        root,
        monkeypatch,
        "polisyos.keys",
        "KEY_A = 'alpha'\n",
        path=root / "src" / "polisyos" / "foreign.py",
    )
    monkeypatch.setattr(owner, "KEY_A", foreign.KEY_A)
    assert consumer.RESULT is owner.DEFAULTS
    assert _registry_keys_expected(root, owner) is ledger._SOURCE_DERIVATION_FAILED
    with pytest.raises(ledger.ConfidenceLedgerError):
        ledger._source_facade_runtime_projection(root, closure)


@pytest.mark.parametrize("field", ["module_name", "spec_name", "loader_name", "loader_path"])
def test_registry_keys_imported_owner_reconciles_native_module_spec_and_loader_fields(
    tmp_path, monkeypatch, field
):
    root, _unused = _load_decorated_case(tmp_path, monkeypatch, _SOURCE)
    provider = _load_fixture_module(root, monkeypatch, "polisyos.keys", "KEY_A = 'alpha'\n")
    owner = _load_fixture_module(
        root,
        monkeypatch,
        "polisyos.imported_registry_keys",
        _registry_keys_source(
            imports="from polisyos.keys import KEY_A\n", constants="KEY_B = 'beta'\n"
        ),
    )
    assert _registry_keys_expected(root, owner).keys == ("alpha", "beta")
    if field == "module_name":
        monkeypatch.setitem(vars(provider), "__name__", "polisyos.foreign")
    elif field == "spec_name":
        monkeypatch.setattr(provider.__spec__, "name", "polisyos.foreign")
    elif field == "loader_name":
        monkeypatch.setattr(provider.__spec__.loader, "name", "polisyos.foreign")
    else:
        foreign_path = root / "src" / "polisyos" / "foreign.py"
        foreign_path.write_text("KEY_A = 'alpha'\n", encoding="utf-8")
        monkeypatch.setattr(provider.__spec__.loader, "path", str(foreign_path))
    assert _registry_keys_expected(root, owner) is ledger._SOURCE_DERIVATION_FAILED


@pytest.mark.parametrize("count", [32, 64, 65])
def test_registry_keys_named_resolution_work_is_explicitly_bounded(tmp_path, monkeypatch, count):
    constants = "".join(f"KEY_{index} = 'k_{index}'\n" for index in range(count))
    mapping = "{" + ", ".join(f"KEY_{index}: Kind.A" for index in range(count)) + "}"
    root, module = _load_decorated_case(
        tmp_path, monkeypatch, _registry_keys_source(constants=constants, mapping=mapping)
    )
    original_body = ledger._source_dataclass_named_constant_body
    original_sites = ledger._module_scope_direct_binding_sites
    proofs = []
    queries = []

    def counted_body(name, **kwargs):
        proofs.append(name)
        return original_body(name, **kwargs)

    def counted_sites(tree, name):
        queries.append(name)
        return original_sites(tree, name)

    monkeypatch.setattr(ledger, "_source_dataclass_named_constant_body", counted_body)
    monkeypatch.setattr(ledger, "_module_scope_direct_binding_sites", counted_sites)
    projected = _registry_keys_expected(root, module)
    if count <= 64:
        assert projected.keys == module.DEFAULTS
        assert len(proofs) == count
        assert len(queries) <= 2 * count + 2
    else:
        assert projected is ledger._SOURCE_DERIVATION_FAILED
        assert proofs == []
        assert len(queries) <= 2


def test_registry_keys_nested_name_work_exhaustion_refuses_the_whole_projection(
    tmp_path, monkeypatch
):
    constants = []
    for name, value in (("A", "alpha"), ("B", "beta")):
        constants.append(f"{name}_BASE = {value!r}\n")
        prior = f"{name}_BASE"
        for index in range(32):
            constants.append(f"{name}_{index} = {prior}\n")
            prior = f"{name}_{index}"
    root, module = _load_decorated_case(
        tmp_path,
        monkeypatch,
        _registry_keys_source(constants="".join(constants), mapping="{A_31: Kind.A, B_31: Kind.B}"),
    )
    original = ledger._source_dataclass_named_constant_body
    proofs = []

    def counted_body(name, **kwargs):
        proofs.append(name)
        return original(name, **kwargs)

    monkeypatch.setattr(ledger, "_source_dataclass_named_constant_body", counted_body)
    assert _registry_keys_expected(root, module) is ledger._SOURCE_DERIVATION_FAILED
    assert len(proofs) == 64


def test_registry_keys_unknown_source_root_is_refused_instead_of_guessing_a_provider(
    tmp_path, monkeypatch
):
    root, _unused = _load_decorated_case(tmp_path, monkeypatch, _SOURCE)
    package = root / "foreign"
    package.mkdir()
    _load_fixture_module(root, monkeypatch, "foreign", "", path=package / "__init__.py")
    canonical_unknown = package / "keys.py"
    canonical_unknown.write_text("KEY_A = 'wrong'\n", encoding="utf-8")
    foreign = _load_fixture_module(
        root,
        monkeypatch,
        "foreign.keys",
        "KEY_A = 'alpha'\n",
        path=root / "foreign.py",
    )
    owner = _load_fixture_module(
        root,
        monkeypatch,
        "polisyos.imported_registry_keys",
        _registry_keys_source(
            imports="from foreign.keys import KEY_A\n", constants="KEY_B = 'beta'\n"
        ),
    )
    assert owner.KEY_A is foreign.KEY_A
    assert owner.DEFAULTS == ("alpha", "beta")
    assert _registry_keys_expected(root, owner) is ledger._SOURCE_DERIVATION_FAILED
    _consumer, closure = _registry_keys_consumer(root, owner, monkeypatch)
    with pytest.raises(ledger.ConfidenceLedgerError, match="side-effecting direct source"):
        ledger._source_facade_runtime_projection(root, closure)


def test_registry_keys_relative_owner_uses_canonical_package_path_after_file_alias(
    tmp_path, monkeypatch
):
    root, _unused = _load_decorated_case(tmp_path, monkeypatch, _SOURCE)
    package = root / "src" / "polisyos" / "registry_package"
    package.mkdir()
    _load_fixture_module(root, monkeypatch, "polisyos.keys", "KEY_A = 'alpha'\n")
    provider = _load_fixture_module(
        root,
        monkeypatch,
        "polisyos.registry_package.keys",
        "KEY_A = 'alpha'\n",
        path=package / "keys.py",
    )
    body = root / "src" / "polisyos" / "registry_body.py"
    body.write_text(
        _registry_keys_source(imports="from .keys import KEY_A\n", constants="KEY_B = 'beta'\n"),
        encoding="utf-8",
    )
    initializer = package / "__init__.py"
    initializer.symlink_to(body)
    spec = importlib.util.spec_from_file_location("polisyos.registry_package", initializer)
    owner = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, owner.__name__, owner)
    spec.loader.exec_module(owner)
    # Both names identify exactly the same bytes. Package status comes from
    # the canonical repository path, rather than this mutable display field.
    monkeypatch.setattr(owner, "__file__", str(body))
    assert _registry_keys_expected(root, owner).keys == ("alpha", "beta")
    Path(provider.__file__).write_text("KEY_A = 'wrong'\n", encoding="utf-8")
    assert owner.KEY_A is provider.KEY_A
    assert _registry_keys_expected(root, owner) is ledger._SOURCE_DERIVATION_FAILED


def _immutable_tuple_source(expression="(VALUE, NUMBER, SIGNED, VALUE)", *, constants=None):
    if constants is None:
        constants = "VALUE = 'alpha'\nNUMBER = 1\nSIGNED = -0.0\nPAIR = (VALUE, NUMBER)\n"
    return (
        "from __future__ import annotations\n"
        f"{constants}OUTPUT = {expression}\n"
        "def read_output():\n    return OUTPUT\n"
    )


def _immutable_tuple_expected(root, module, name="OUTPUT", **kwargs):
    tree = ast.parse(Path(module.__file__).read_bytes(), filename=module.__file__)
    expression = ledger._module_scope_direct_binding_sites(tree, name)[0][1].value
    return ledger._source_immutable_tuple_expression(
        expression,
        repo_root=root,
        tree=tree,
        module=module,
        module_name=module.__name__,
        visited=frozenset({(module.__name__, name)}),
        **kwargs,
    )


def _immutable_tuple_consumer(root, module, monkeypatch):
    consumer = _load_fixture_module(
        root,
        monkeypatch,
        "polisyos.immutable_tuple_consumer",
        f"from {module.__name__} import OUTPUT\ndef observed():\n    return OUTPUT\n",
    )
    closure = tuple(
        (owner.__name__, Path(owner.__file__).relative_to(root).as_posix())
        for owner in (module, consumer)
    )
    return consumer, closure


def test_immutable_tuple_source_binds_actual_component_extension_groups():
    from polisyos.core.components import discovery

    root = ledger._loaded_policy_engine_root()
    expected = (
        "polisyos.fabric_connectors",
        "polisyos.scientist_governance_passes",
        "polisyos.foundry_methods",
        "polisyos.scientist_nodes",
        "polisyos.data_forge_domains",
        "polisyos.lex_normpacks",
        "polisyos.runtime_middlewares",
    )
    assert _immutable_tuple_expected(root, discovery, "EXTENSION_ENTRY_POINT_GROUPS") == expected
    assert expected == discovery.EXTENSION_ENTRY_POINT_GROUPS
    assert _source_constant_value(root, discovery, "EXTENSION_ENTRY_POINT_GROUPS") == expected
    assert _route(root, discovery, "EXTENSION_ENTRY_POINT_GROUPS") == (
        "symbol",
        discovery.__name__,
        "EXTENSION_ENTRY_POINT_GROUPS",
    )


@pytest.mark.parametrize(
    ("expression", "expected"),
    [
        ("(VALUE, NUMBER, SIGNED, VALUE)", ("alpha", 1, -0.0, "alpha")),
        ("((VALUE, NUMBER), (SIGNED, (VALUE,)))", (("alpha", 1), (-0.0, ("alpha",)))),
        ("(PAIR, VALUE)", (("alpha", 1), "alpha")),
        ("(2**3, VALUE)", (8, "alpha")),
        ("()", ()),
    ],
)
def test_immutable_tuple_source_owner_preserves_order_and_reaches_consumer(
    tmp_path, monkeypatch, expression, expected
):
    root, module = _load_decorated_case(tmp_path, monkeypatch, _immutable_tuple_source(expression))
    assert _immutable_tuple_expected(root, module) == expected
    assert _source_constant_value(root, module, "OUTPUT") == expected
    assert _route(root, module, "OUTPUT") == ("symbol", module.__name__, "OUTPUT")
    consumer, closure = _immutable_tuple_consumer(root, module, monkeypatch)
    ledger._source_facade_runtime_projection(root, closure)
    assert consumer.observed() == expected
    if expression == "(VALUE, NUMBER, SIGNED, VALUE)":
        assert consumer.observed()[0] == consumer.observed()[-1] == "alpha"
        assert consumer.observed()[1] == 1
        assert consumer.observed()[2].hex() == "-0x0.0p+0"


@pytest.mark.parametrize(
    "mutation", ["order", "duplicate", "primitive_type", "float_sign", "value"]
)
def test_immutable_tuple_selected_consumer_rejects_coherent_typed_changes(
    tmp_path, monkeypatch, mutation
):
    root, module = _load_decorated_case(tmp_path, monkeypatch, _immutable_tuple_source())
    consumer, closure = _immutable_tuple_consumer(root, module, monkeypatch)
    ledger._source_facade_runtime_projection(root, closure)
    wrong = {
        "order": ("alpha", -0.0, 1, "alpha"),
        "duplicate": ("alpha", 1, -0.0),
        "primitive_type": ("alpha", True, -0.0, "alpha"),
        "float_sign": ("alpha", 1, 0.0, "alpha"),
        "value": ("forged", 1, -0.0, "alpha"),
    }[mutation]
    monkeypatch.setattr(module, "OUTPUT", wrong)
    monkeypatch.setattr(consumer, "OUTPUT", wrong)
    assert consumer.observed() is wrong
    with pytest.raises(
        ledger.ConfidenceLedgerError, match="selected source literal binding differs"
    ):
        ledger._source_facade_runtime_projection(root, closure)


def test_immutable_tuple_live_source_name_and_imported_tuple_are_reconciled(tmp_path, monkeypatch):
    root, _unused = _load_decorated_case(tmp_path, monkeypatch, _SOURCE)
    provider = _load_fixture_module(
        root, monkeypatch, "polisyos.immutable_pair_provider", "PAIR = ('alpha', 1, -0.0)\n"
    )
    module = _load_fixture_module(
        root,
        monkeypatch,
        "polisyos.imported_immutable_tuple",
        _immutable_tuple_source(
            "(PAIR, PAIR)", constants="from polisyos.immutable_pair_provider import PAIR\n"
        ),
    )
    expected = (("alpha", 1, -0.0), ("alpha", 1, -0.0))
    assert _immutable_tuple_expected(root, module) == expected
    consumer, closure = _immutable_tuple_consumer(root, module, monkeypatch)
    ledger._source_facade_runtime_projection(root, closure)
    assert consumer.observed()[0][0] == "alpha"
    forged = ("forged", 1, -0.0)
    monkeypatch.setattr(provider, "PAIR", forged)
    monkeypatch.setattr(module, "PAIR", forged)
    monkeypatch.setattr(module, "OUTPUT", (forged, forged))
    monkeypatch.setattr(consumer, "OUTPUT", module.OUTPUT)
    assert _immutable_tuple_expected(root, module) is ledger._SOURCE_DERIVATION_FAILED
    with pytest.raises(ledger.ConfidenceLedgerError, match="side-effecting direct source"):
        ledger._source_facade_runtime_projection(root, closure)


@pytest.mark.parametrize(
    "expression", ["([VALUE],)", "(unexecuted(),)", "(VALUE.upper(),)", "(obj.value,)", "(OUTPUT,)"]
)
def test_immutable_tuple_source_profile_refuses_mutability_calls_attributes_and_cycles(
    tmp_path, monkeypatch, expression
):
    source = _immutable_tuple_source()
    root, module = _load_decorated_case(tmp_path, monkeypatch, source)
    observed = []
    monkeypatch.setattr(module, "unexecuted", lambda: observed.append("called"), raising=False)
    Path(module.__file__).write_text(
        source.replace("OUTPUT = (VALUE, NUMBER, SIGNED, VALUE)", f"OUTPUT = {expression}"),
        encoding="utf-8",
    )
    assert _immutable_tuple_expected(root, module) is ledger._SOURCE_DERIVATION_FAILED
    with pytest.raises(ledger.ConfidenceLedgerError, match="side-effecting direct source"):
        _route(root, module, "OUTPUT")
    assert observed == []


def test_immutable_tuple_forward_and_rebound_source_names_are_refused(tmp_path, monkeypatch):
    source = _immutable_tuple_source()
    root, module = _load_decorated_case(tmp_path, monkeypatch, source)
    path = Path(module.__file__)
    path.write_text(source + "VALUE = 'alpha'\n", encoding="utf-8")
    assert _immutable_tuple_expected(root, module) is ledger._SOURCE_DERIVATION_FAILED
    path.write_text(source.replace("VALUE = 'alpha'\n", "") + "VALUE = 'alpha'\n", encoding="utf-8")
    assert _immutable_tuple_expected(root, module) is ledger._SOURCE_DERIVATION_FAILED


@pytest.mark.parametrize("count", [64, 65])
def test_immutable_tuple_named_resolution_budget_is_shared_and_never_truncates(
    tmp_path, monkeypatch, count
):
    constants = "".join(f"KEY_{index} = {index}\n" for index in range(count))
    expression = "(" + ", ".join(f"KEY_{index}" for index in range(count)) + ",)"
    root, module = _load_decorated_case(
        tmp_path, monkeypatch, _immutable_tuple_source(expression, constants=constants)
    )
    work = [64]
    result = _immutable_tuple_expected(root, module, work_remaining=work)
    if count == 64:
        assert result == tuple(range(count))
        assert work == [0]
    else:
        assert result is ledger._SOURCE_DERIVATION_FAILED
        assert work == [0]


@pytest.mark.parametrize("members", [4998, 4999])
def test_immutable_tuple_expanded_node_budget_is_shared_across_named_values(
    tmp_path, monkeypatch, members
):
    value = "(" + "0," * members + ")"
    root, module = _load_decorated_case(
        tmp_path,
        monkeypatch,
        _immutable_tuple_source("(PAIR, PAIR)", constants=f"PAIR = {value}\n"),
    )
    budget = [10000, 1024**2]
    result = _immutable_tuple_expected(root, module, value_budget=budget)
    if members == 4998:
        assert result == module.OUTPUT
        assert budget[0] == 1
    else:
        assert result is ledger._SOURCE_DERIVATION_FAILED
    assert budget[0] >= 0


def test_immutable_tuple_scalar_budget_and_source_depth_refuse_whole_value(tmp_path, monkeypatch):
    value = "a" * 200000
    root, module = _load_decorated_case(
        tmp_path,
        monkeypatch,
        _immutable_tuple_source("(VALUE, VALUE)", constants=f"VALUE = {value!r}\n"),
    )
    assert _immutable_tuple_expected(root, module) is ledger._SOURCE_DERIVATION_FAILED
    nested = "VALUE"
    for _ in range(41):
        nested = f"({nested},)"
    Path(module.__file__).write_text(_immutable_tuple_source(nested), encoding="utf-8")
    assert _immutable_tuple_expected(root, module) is ledger._SOURCE_DERIVATION_FAILED


def test_immutable_tuple_live_shared_dag_and_unknown_protocols_are_bounded(tmp_path, monkeypatch):
    root, module = _load_decorated_case(tmp_path, monkeypatch, _immutable_tuple_source("(VALUE,)"))
    consumer, closure = _immutable_tuple_consumer(root, module, monkeypatch)
    nested = "alpha"
    for _ in range(13):
        nested = (nested, nested)
    monkeypatch.setattr(module, "OUTPUT", (nested,))
    monkeypatch.setattr(consumer, "OUTPUT", module.OUTPUT)
    with pytest.raises(
        ledger.ConfidenceLedgerError, match="selected source literal binding differs"
    ):
        ledger._source_facade_runtime_projection(root, closure)
    observed = []

    class UnknownMeta(type):
        def __hash__(cls):
            observed.append("metaclass_hash")
            return 1

    class UnknownValue(metaclass=UnknownMeta):
        def __getattribute__(self, name):
            observed.append(name)
            raise AssertionError("unknown tuple member must not be inspected")

        def __eq__(self, _other):
            observed.append("equality")
            return True

    monkeypatch.setattr(module, "OUTPUT", (UnknownValue(),))
    monkeypatch.setattr(consumer, "OUTPUT", module.OUTPUT)
    with pytest.raises(
        ledger.ConfidenceLedgerError, match="selected source literal binding differs"
    ):
        ledger._source_facade_runtime_projection(root, closure)
    assert observed == []


def test_immutable_tuple_name_rebinding_does_not_rewrite_the_source_premise(tmp_path, monkeypatch):
    root, module = _load_decorated_case(tmp_path, monkeypatch, _immutable_tuple_source())
    consumer, closure = _immutable_tuple_consumer(root, module, monkeypatch)
    ledger._source_facade_runtime_projection(root, closure)
    wrong = ("forged", 1, -0.0, "forged")
    monkeypatch.setattr(module, "VALUE", "forged")
    monkeypatch.setattr(module, "OUTPUT", wrong)
    monkeypatch.setattr(consumer, "OUTPUT", wrong)
    assert _immutable_tuple_expected(root, module) is ledger._SOURCE_DERIVATION_FAILED
    with pytest.raises(ledger.ConfidenceLedgerError, match="side-effecting direct source"):
        ledger._source_facade_runtime_projection(root, closure)


def test_immutable_tuple_standalone_reader_uses_current_source_in_one_snapshot(
    tmp_path, monkeypatch
):
    source = _immutable_tuple_source()
    root, module = _load_decorated_case(tmp_path, monkeypatch, source)
    path = Path(module.__file__)
    old_tree = ast.parse(source, filename=str(path))
    old_expression = ledger._module_scope_direct_binding_sites(old_tree, "OUTPUT")[0][1].value
    path.write_text(source.replace("VALUE = 'alpha'", "VALUE = 'wrong'"), encoding="utf-8")
    assert (
        ledger._source_immutable_tuple_expression(
            old_expression,
            repo_root=root,
            tree=old_tree,
            module=module,
            module_name=module.__name__,
        )
        is ledger._SOURCE_DERIVATION_FAILED
    )
    path.write_text(source, encoding="utf-8")
    original = ledger._source_dataclass_named_constant

    def change_source_after_name(name, **kwargs):
        value = original(name, **kwargs)
        path.write_text(source + "\n# changed during tuple derivation\n", encoding="utf-8")
        return value

    monkeypatch.setattr(ledger, "_source_dataclass_named_constant", change_source_after_name)
    with pytest.raises(ledger.ConfidenceLedgerError, match="source changed during"):
        _immutable_tuple_expected(root, module)


@pytest.mark.parametrize("binding", ["local", "imported"])
def test_immutable_tuple_name_profile_does_not_reach_older_frozenset_constructor(
    tmp_path, monkeypatch, binding
):
    root, _unused = _load_decorated_case(tmp_path, monkeypatch, _SOURCE)
    if binding == "imported":
        _load_fixture_module(
            root,
            monkeypatch,
            "polisyos.immutable_frozen_provider",
            "VALUE = frozenset({'alpha'})\n",
        )
        constants = "from polisyos.immutable_frozen_provider import VALUE\nALIAS = VALUE\n"
    else:
        constants = "VALUE = frozenset({'alpha'})\nALIAS = VALUE\n"
    module = _load_fixture_module(
        root,
        monkeypatch,
        "polisyos.named_frozen_tuple",
        _immutable_tuple_source("(ALIAS,)", constants=constants),
    )
    original = ledger._source_frozenset_literal_expression
    calls = []

    def observe_constructor(node, **kwargs):
        if isinstance(node, ast.Call):
            calls.append("constructor")
        return original(node, **kwargs)

    monkeypatch.setattr(ledger, "_source_frozenset_literal_expression", observe_constructor)
    assert _immutable_tuple_expected(root, module) is ledger._SOURCE_DERIVATION_FAILED
    _consumer, closure = _immutable_tuple_consumer(root, module, monkeypatch)
    with pytest.raises(ledger.ConfidenceLedgerError, match="side-effecting direct source"):
        ledger._source_facade_runtime_projection(root, closure)
    assert calls == []
    # The earlier standalone frozenset profile remains available independently.
    assert _source_constant_value(root, module, "VALUE") == frozenset({"alpha"})
    assert calls == ["constructor"]


def test_immutable_tuple_mutable_literal_candidate_does_not_establish_selected_value(
    tmp_path, monkeypatch
):
    root, module = _load_decorated_case(tmp_path, monkeypatch, _immutable_tuple_source("([1],)"))
    # Legacy literal discovery names a declaration. It does not establish the
    # immutable tuple profile or qualify the selected runtime binding.
    assert _candidate(root, module, "OUTPUT").route == ("symbol", module.__name__, "OUTPUT")
    assert _immutable_tuple_expected(root, module) is ledger._SOURCE_DERIVATION_FAILED
    consumer, closure = _immutable_tuple_consumer(root, module, monkeypatch)
    assert consumer.observed() == ([1],)
    with pytest.raises(ledger.ConfidenceLedgerError, match="immutable tuple is unresolved"):
        ledger._source_facade_runtime_projection(root, closure)


def _native_type_source(expression="CALL | tuple[str, CALL | Choice] | Choice", *, extra=""):
    return (
        "from __future__ import annotations\n"
        "from collections.abc import Callable\nfrom dataclasses import dataclass\n"
        "@dataclass(frozen=True)\nclass Choice:\n    value: str\n"
        "CALL = Callable[[], object]\n"
        f"{extra}OUTPUT = {expression}\n"
    )


def _native_type_expected(root, module, name="OUTPUT"):
    tree = ast.parse(Path(module.__file__).read_bytes(), filename=module.__file__)
    expression = ledger._module_scope_direct_binding_sites(tree, name)[0][1].value
    return ledger._source_type_expression_projection(
        expression,
        repo_root=root,
        tree=tree,
        module=module,
        module_name=module.__name__,
        visited=frozenset({(module.__name__, name)}),
    )


@pytest.mark.parametrize(
    "expression",
    [
        "CALL | tuple[str, CALL | Choice] | Choice",
        "tuple[str, int]",
        "dict[str, object]",
        "dict[str, tuple[object]]",
        "Callable[[dict[str, int]], dict[str, object]]",
        "Callable[[int, str], object]",
        "str | int | str",
    ],
)
def test_native_type_metadata_source_reaches_real_selected_reader(
    tmp_path, monkeypatch, expression
):
    root, module = _load_decorated_case(tmp_path, monkeypatch, _native_type_source(expression))
    expected = _native_type_expected(root, module)
    assert type(expected) is ledger._SourceResolvedAnnotation
    assert ledger._source_resolved_annotation_matches(module.OUTPUT, expected)
    assert _route(root, module, "OUTPUT") == ("symbol", module.__name__, "OUTPUT")
    consumer, closure = _immutable_tuple_consumer(root, module, monkeypatch)
    ledger._source_facade_runtime_projection(root, closure)
    assert consumer.observed() is module.OUTPUT
    profile = ledger._native_type_metadata_provider_projection()
    assert profile["initialization_construction_and_behavior"] == "not_established"
    assert profile["independent_transform_verification"] is False


@pytest.mark.integration
def test_retained_core_memory_literal_tuples_reach_runtime_calibration(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Bind the actual selected tuples to a current completed owner's bytes."""
    host = sys.modules.get("_polisyos_early_host")
    if host is None:
        pytest.skip("requires the selected early authority launcher")

    core = importlib.import_module("polisyos.core.contracts")
    owner = importlib.import_module(f"{core.__name__}.memory_influence")
    runtime = importlib.import_module("polisyos.runtime.quality.memory_influence")
    calibration = importlib.import_module("polisyos.runtime.quality.calibration_ledger")
    host.handoff_if_ready()
    root = ledger._loaded_policy_engine_root()
    analysis = ledger._IntegrityAnalysisContext()
    observed = ledger._n5_locked_optional_imports(root, analysis)
    assert observed is not None
    assert ledger._source_loaded_module_origin_fields(owner, expected_name=owner.__name__) is None
    path = Path(owner.__file__)
    tree = analysis.source_tree(path)
    names = (
        "CLAIM_EVIDENCE_SLOT_KEYS",
        "CORE_FORBIDDEN_CURRENT_USES",
        "FORBIDDEN_MEMORY_KEY_TOKENS",
        "MEMORY_FORBIDDEN_CURRENT_USES",
        "MEMORY_FUTURE_AUTHORITY_USES",
        "MEMORY_INFLUENCE_REF_PREFIXES",
    )
    closure = tuple(
        (module.__name__, Path(module.__file__).relative_to(root).as_posix())
        for module in (core, owner, runtime, calibration)
    )

    def derive(
        name: str,
        module: types.ModuleType = owner,
        *,
        recorded: ledger._N5LockedOptionalImports | None = observed,
    ) -> object:
        [(_, declaration, _)] = ledger._module_scope_direct_binding_sites(tree, name)
        assert isinstance(declaration, ast.AnnAssign) and isinstance(declaration.value, ast.Tuple)
        return ledger._source_immutable_tuple_expression(
            declaration.value,
            repo_root=root,
            tree=tree,
            module=module,
            module_name=owner.__name__,
            recorded_imports=recorded,
        )

    token = ledger._ACTIVE_INTEGRITY_ANALYSIS.set(analysis)
    try:
        references: list[ledger._FacadeRuntimeBindingReference] = []
        ledger._source_facade_runtime_projection(
            root,
            closure,
            runtime_binding_references=references,
            n5_recorded_optional_imports=observed,
        )
        for name in names:
            selected = getattr(owner, name)
            assert derive(name) == selected == derive(name, recorded=None)
            assert getattr(core, name) is selected is getattr(runtime, name)
            assert any(
                ref[3] == owner.__name__
                and ref[5] == name
                and ref[6] is selected
                and ref[7] == runtime.__name__
                and ref[8] == name
                and ref[10] == "module"
                for ref in references
            )
        name = "CLAIM_EVIDENCE_SLOT_KEYS"
        selected = getattr(owner, name)
        assert calibration.CLAIM_EVIDENCE_SLOT_KEYS is selected
        assert any(
            ref[3] == owner.__name__ and ref[6] is selected and ref[7] == calibration.__name__
            for ref in references
        )

        foreign = types.ModuleType(owner.__name__)
        specification = importlib.util.spec_from_file_location(owner.__name__, path)
        assert specification is not None
        foreign.__spec__ = specification
        foreign.__loader__ = specification.loader
        foreign.__file__ = str(path)
        foreign.CLAIM_EVIDENCE_SLOT_KEYS = tuple(iter(selected))
        assert selected == foreign.CLAIM_EVIDENCE_SLOT_KEYS
        assert ledger._source_loaded_module_origin_fields(foreign, expected_name=owner.__name__)
        assert derive(name, foreign) is ledger._SOURCE_DERIVATION_FAILED
        attempts = []

        def self_attest(*args: object) -> bool:
            attempts.append(args)
            return True

        for method in ("retains_repository_source", "_initializer_edge"):
            assert method not in vars(observed)
            with monkeypatch.context() as mutation:
                mutation.setitem(vars(observed), method, self_attest)
                assert derive(name) is ledger._SOURCE_DERIVATION_FAILED
                assert derive(name, foreign) is ledger._SOURCE_DERIVATION_FAILED
            assert derive(name) == selected
        assert attempts == []
        with monkeypatch.context() as mutation:
            mutation.delitem(observed.capture._completed, owner.__name__)
            assert derive(name) is ledger._SOURCE_DERIVATION_FAILED
            assert derive(name, recorded=None) is ledger._SOURCE_DERIVATION_FAILED
        with monkeypatch.context() as mutation:
            mutation.delitem(sys.__dict__, "_polisyos_loaded_host_v1")
            assert derive(name) is ledger._SOURCE_DERIVATION_FAILED
            assert derive(name, foreign, recorded=None) is ledger._SOURCE_DERIVATION_FAILED
        assert observed.capture.completed(owner.__name__).module is owner
        assert derive(name) == selected
    finally:
        ledger._ACTIVE_INTEGRITY_ANALYSIS.reset(token)


@pytest.mark.integration
def test_retained_tuple_named_provider_refuses_same_value_replacement(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Ambient retained execution still binds each imported tuple member."""
    host = sys.modules.get("_polisyos_early_host")
    if host is None:
        pytest.skip("requires the selected early authority launcher")

    host.handoff_if_ready()
    consumer = importlib.import_module("polisyos.scientist.methods.causal.validity")
    provider = importlib.import_module("polisyos.scientist.nodes.builtins.state_keys")
    root = ledger._loaded_policy_engine_root()
    analysis = ledger._IntegrityAnalysisContext()
    recorded = ledger._n5_locked_optional_imports(root, analysis)
    assert recorded is not None
    tree = analysis.source_tree(Path(consumer.__file__))
    [(_, declaration, _)] = ledger._module_scope_direct_binding_sites(tree, "_GRAPH_REF_KEYS")
    assert isinstance(declaration, ast.AnnAssign)
    assert isinstance(declaration.value, ast.Tuple)
    names = ("ARTIFACT_RECONCILED_CAUSAL_GRAPH_REF", "ARTIFACT_LITERATURE_PRIOR_GRAPH_REF")
    assert all(isinstance(member, ast.Name) for member in declaration.value.elts)
    assert tuple(member.id for member in declaration.value.elts) == names
    selected = consumer._GRAPH_REF_KEYS
    assert selected == tuple(getattr(provider, name) for name in names)

    def derive(
        *,
        recorder: ledger._N5LockedOptionalImports | None = None,
    ) -> object:
        return ledger._source_immutable_tuple_expression(
            declaration.value,
            repo_root=root,
            tree=tree,
            module=consumer,
            module_name=consumer.__name__,
            recorded_imports=recorder,
        )

    foreign = types.ModuleType(provider.__name__)
    source_path = Path(provider.__file__)
    specification = importlib.util.spec_from_file_location(provider.__name__, source_path)
    assert specification is not None
    foreign.__spec__ = specification
    foreign.__loader__ = specification.loader
    foreign.__file__ = str(source_path)
    for name in names:
        setattr(foreign, name, getattr(provider, name))
    assert ledger._source_loaded_module_origin_fields(foreign, expected_name=provider.__name__)

    token = ledger._ACTIVE_INTEGRITY_ANALYSIS.set(analysis)
    try:
        assert derive(recorder=recorded) == selected
        with monkeypatch.context() as mutation:
            mutation.setitem(sys.modules, provider.__name__, foreign)
            assert ledger._n5_locked_optional_imports(root, analysis) is not None
            assert ledger._source_optional_repository_origin_matches(
                root,
                consumer,
                consumer.__name__,
                Path(consumer.__file__).relative_to(root),
                analysis,
                require_current_host=True,
            )
            assert derive() is ledger._SOURCE_DERIVATION_FAILED
        assert derive() == selected
    finally:
        ledger._ACTIVE_INTEGRITY_ANALYSIS.reset(token)


@pytest.mark.integration
def test_retained_common_migration_native_type_aliases(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Reconcile both migration aliases across their actual source and re-exports."""
    host = sys.modules.get("_polisyos_early_host")
    if host is None:
        pytest.skip("requires the selected early authority launcher")

    public = importlib.import_module("polisyos.common.migrations")
    base = importlib.import_module(f"{public.__name__}.base")
    engine = importlib.import_module(f"{public.__name__}._engine")
    fabric_manifest = importlib.import_module("polisyos.fabric.identity.manifest")
    fabric_migrations = importlib.import_module("polisyos.fabric.identity.migrations")
    ir = importlib.import_module("polisyos.ir.migrations")
    ir_base = importlib.import_module(f"{ir.__name__}.base")
    host.handoff_if_ready()
    root = ledger._loaded_policy_engine_root()
    analysis = ledger._IntegrityAnalysisContext()
    observed = ledger._n5_locked_optional_imports(root, analysis)
    assert observed is not None, sys.__dict__["_polisyos_loaded_host_v1"]["last_owner_diagnostic"]

    def route(
        name: str,
        owner: types.ModuleType = base,
        *,
        recorded: ledger._N5LockedOptionalImports | None = observed,
    ) -> tuple[str, str, str | None] | None:
        token = ledger._ACTIVE_INTEGRITY_ANALYSIS.set(analysis)
        try:
            return ledger._source_module_import_route(
                root,
                owner.__name__,
                name,
                directory_entries={},
                source_index=ledger._AuthorityImportClosureSourceIndex(
                    {}, {}, n5_recorded_optional_imports=recorded
                ),
            )
        finally:
            ledger._ACTIVE_INTEGRITY_ANALYSIS.reset(token)

    def project(
        *owners: types.ModuleType,
        references: list[ledger._FacadeRuntimeBindingReference] | None = None,
    ) -> tuple[str, tuple[tuple[str, str], ...]]:
        closure = tuple(
            (module.__name__, Path(module.__file__).relative_to(root).as_posix())
            for module in owners
        )
        token = ledger._ACTIVE_INTEGRITY_ANALYSIS.set(analysis)
        try:
            return ledger._source_facade_runtime_projection(
                root,
                closure,
                runtime_binding_references=references,
                n5_recorded_optional_imports=observed,
            )
        finally:
            ledger._ACTIVE_INTEGRITY_ANALYSIS.reset(token)

    selected = observed.capture.completed_binding(base.__name__, "ArtifactPayload")
    assert selected is base.ArtifactPayload is public.ArtifactPayload
    assert fabric_migrations.MANIFEST_CURRENT_VERSION is fabric_manifest.MANIFEST_CURRENT_VERSION
    assert route("MANIFEST_CURRENT_VERSION", owner=fabric_migrations) == (
        "symbol",
        fabric_manifest.__name__,
        "MANIFEST_CURRENT_VERSION",
    )
    assert typing.get_origin(selected) is dict and typing.get_args(selected) == (str, object)
    expected = ("symbol", base.__name__, "ArtifactPayload")
    with monkeypatch.context() as mutation:
        mutation.setattr(ledger, "_retained_n5_host_capture", lambda: None)
        with pytest.raises(
            ledger.ConfidenceLedgerError, match=r"side-effecting .*\.ArtifactPayload"
        ):
            route("ArtifactPayload", recorded=None)
    for owner in (base, public):
        assert route("ArtifactPayload", owner) == expected
    assert route("MigrationFn") == ("symbol", base.__name__, "MigrationFn")
    # This unselected internal alias uses string forward references; its RHS is
    # outside the supported pattern and must not execute in the verifier.
    with pytest.raises(ledger.ConfidenceLedgerError, match=r"side-effecting .*MigrationDecorator"):
        route("MigrationDecorator")

    first = project(public, base, fabric_manifest, fabric_migrations, engine)
    original = {"schema_version": "0.9", "datasetName": "atlas", "rawHash": "m1"}
    assert "dataset_manifest" not in base._MIGRATIONS
    with pytest.raises(ValueError, match="No migrator"):
        public.migrate_artifact(
            original,
            "dataset_manifest",
            fabric_migrations.MANIFEST_CURRENT_VERSION,
        )
    migrated = public.migrate_artifact(
        original,
        "dataset_manifest",
        fabric_migrations.MANIFEST_CURRENT_VERSION,
        selected_edges={
            "0.9": (
                fabric_migrations.MANIFEST_CURRENT_VERSION,
                fabric_migrations.migrate_manifest_0_9_to_1_0,
            )
        },
    )
    assert migrated == {
        "schema_version": "1.0",
        "dataset_name": "atlas",
        "raw_hash": "m1",
    }
    assert original["schema_version"] == "0.9" and "datasetName" in original
    assert "dataset_manifest" not in base._MIGRATIONS

    calls = []

    class ForeignOrigin:
        def __class_getitem__(cls, item: object) -> object:
            calls.append(item)
            raise AssertionError("the verifier must not execute the RHS subscription")

    refused = r"selected source type metadata differs: .*\.ArtifactPayload"
    for wrong in (types.GenericAlias(ForeignOrigin, (str, object)), dict[str, int]):
        with monkeypatch.context() as mutation:
            for owner in (base, public):
                mutation.setattr(owner, "ArtifactPayload", wrong)
            with pytest.raises(ledger.ConfidenceLedgerError, match=refused):
                route("ArtifactPayload")
    with monkeypatch.context() as mutation:
        mutation.setattr(base, "dict", ForeignOrigin, raising=False)
        with pytest.raises(ledger.ConfidenceLedgerError, match=r"side-effecting .*ArtifactPayload"):
            route("ArtifactPayload")
    with monkeypatch.context() as mutation:
        mutation.delattr(base, "ArtifactPayload")
        with pytest.raises(ledger.ConfidenceLedgerError, match=refused):
            route("ArtifactPayload")
    assert calls == []
    assert project(public, base, fabric_manifest, fabric_migrations, engine) == first

    selected_ir = observed.capture.completed_binding(ir_base.__name__, "MigrationFn")
    assert selected_ir is ir_base.MigrationFn is ir.MigrationFn
    assert ir_base.Any is typing.Any
    tree = analysis.source_tree(Path(ir_base.__file__))
    [(kind, statement, alias)] = ledger._module_scope_direct_binding_sites(tree, "Any")
    assert kind == "import_from" and isinstance(statement, ast.ImportFrom) and alias is not None
    edge = observed._initializer_edge(
        ir_base.__name__,
        "typing",
        statement,
        alias,
        expected_export=typing.Any,
        exact_fromlist=True,
    )
    assert edge[1] == statement.lineno
    (parameter,), result = typing.get_args(selected_ir)
    for annotation in (parameter, result):
        assert typing.get_origin(annotation) is dict
        key, value = typing.get_args(annotation)
        assert key is str and value is typing.Any
    expected_ir = ("symbol", ir_base.__name__, "MigrationFn")
    assert route("MigrationFn", ir_base) == expected_ir
    with pytest.raises(
        ledger.ConfidenceLedgerError,
        match=r"package initializer namespace effect is unresolved: .*\.MigrationFn",
    ):
        route("MigrationFn", ir)
    references: list[ledger._FacadeRuntimeBindingReference] = []
    first_ir = project(ir, ir_base, references=references)
    assert any(
        reference[2] is ir_base
        and reference[5] == "MigrationFn"
        and reference[6] is selected_ir
        and reference[8] == "MigrationFn"
        and reference[9] is ir
        for reference in references
    )

    unresolved_ir = r"side-effecting .*\.MigrationFn"
    with pytest.raises(ledger.ConfidenceLedgerError, match=unresolved_ir):
        route("MigrationFn", ir_base, recorded=None)
    with monkeypatch.context() as mutation:
        mutation.delitem(observed.events, (ir_base.__name__, "typing"))
        with pytest.raises(ledger.ConfidenceLedgerError, match=unresolved_ir):
            route("MigrationFn", ir_base)
    with monkeypatch.context() as mutation:
        mutation.setattr(ir_base, "Any", object)
        with pytest.raises(ledger.ConfidenceLedgerError, match=unresolved_ir):
            route("MigrationFn", ir_base)
    with monkeypatch.context() as mutation:
        mutation.delitem(sys.modules, "typing")
        with pytest.raises(ledger.ConfidenceLedgerError, match=unresolved_ir):
            route("MigrationFn", ir_base)
    with monkeypatch.context() as mutation:
        mutation.setattr(typing.__spec__, "origin", str(Path(typing.__file__).with_name("abc.py")))
        assert ir_base.Any is typing.Any
        with pytest.raises(ledger.ConfidenceLedgerError, match=unresolved_ir):
            route("MigrationFn", ir_base)
    wrong_ir = ir_base.Callable[[dict[str, object]], dict[str, object]]
    with monkeypatch.context() as mutation:
        mutation.setattr(ir_base, "MigrationFn", wrong_ir)
        mutation.setattr(ir, "MigrationFn", wrong_ir)
        with pytest.raises(
            ledger.ConfidenceLedgerError,
            match=r"selected source type metadata differs: .*\.MigrationFn",
        ):
            route("MigrationFn", ir_base)
    with monkeypatch.context() as mutation:
        mutation.setattr(ir, "MigrationFn", wrong_ir)
        assert ir_base.MigrationFn is selected_ir
        with pytest.raises(
            ledger.ConfidenceLedgerError,
            match=r"cached source facade binding differs: .*\.ir\.migrations\.MigrationFn",
        ):
            project(ir, ir_base)
    assert route("MigrationFn", ir_base) == expected_ir
    assert project(ir, ir_base) == first_ir


def test_native_type_metadata_requires_recorded_any_import(tmp_path, monkeypatch):
    root, module = _load_decorated_case(
        tmp_path,
        monkeypatch,
        _native_type_source("dict[str, Any]", extra="from typing import Any\n"),
    )
    assert typing.get_args(module.OUTPUT)[1] is typing.Any
    assert _native_type_expected(root, module) is ledger._SOURCE_DERIVATION_FAILED
    with pytest.raises(ledger.ConfidenceLedgerError, match=r"side-effecting .*\.OUTPUT"):
        _route(root, module, "OUTPUT")


def test_native_type_metadata_binds_actual_builtin_loader_spec():
    from polisyos.core.components import discovery

    root = ledger._loaded_policy_engine_root()
    for name in ("BuiltinComponentLoader", "BuiltinLoaderSpec"):
        expected = _native_type_expected(root, discovery, name)
        assert type(expected) is ledger._SourceResolvedAnnotation
        assert ledger._source_resolved_annotation_matches(vars(discovery)[name], expected)
        assert _route(root, discovery, name) == ("symbol", discovery.__name__, name)


@pytest.mark.parametrize(
    "mutation", ["callable_args", "tuple_origin", "tuple_args", "class_identity", "union_order"]
)
def test_native_type_metadata_selected_consumer_refuses_same_shape_forgery(
    tmp_path, monkeypatch, mutation
):
    from collections.abc import Callable

    root, module = _load_decorated_case(tmp_path, monkeypatch, _native_type_source())
    consumer, closure = _immutable_tuple_consumer(root, module, monkeypatch)
    ledger._source_facade_runtime_projection(root, closure)
    if mutation == "callable_args":
        wrong = Callable[[int], object] | tuple[str, module.CALL | module.Choice] | module.Choice
    elif mutation == "tuple_origin":
        wrong = module.CALL | list[str, module.CALL | module.Choice] | module.Choice
    elif mutation == "tuple_args":
        wrong = module.CALL | tuple[int, module.CALL | module.Choice] | module.Choice
    elif mutation == "union_order":
        wrong = module.Choice | module.CALL | tuple[str, module.CALL | module.Choice]
    else:
        twin = type("Choice", (), {"__module__": module.__name__})
        wrong = module.CALL | tuple[str, module.CALL | twin] | twin
    monkeypatch.setattr(module, "OUTPUT", wrong)
    monkeypatch.setattr(consumer, "OUTPUT", wrong)
    assert consumer.observed() is wrong
    with pytest.raises(ledger.ConfidenceLedgerError, match="selected source type metadata differs"):
        ledger._source_facade_runtime_projection(root, closure)


def test_native_type_metadata_imported_alias_is_reconciled_to_source(tmp_path, monkeypatch):
    root, _unused = _load_decorated_case(tmp_path, monkeypatch, _SOURCE)
    provider = _load_fixture_module(
        root, monkeypatch, "polisyos.native_type_provider", _native_type_source("tuple[str, int]")
    )
    module = _load_fixture_module(
        root,
        monkeypatch,
        "polisyos.imported_native_type",
        "from __future__ import annotations\n"
        "from polisyos.native_type_provider import OUTPUT as BASE\n"
        "OUTPUT = BASE | str\n",
    )
    expected = _native_type_expected(root, module)
    assert ledger._source_resolved_annotation_matches(module.OUTPUT, expected)
    consumer, closure = _immutable_tuple_consumer(root, module, monkeypatch)
    ledger._source_facade_runtime_projection(root, closure)
    wrong = tuple[int, int]
    monkeypatch.setattr(provider, "OUTPUT", wrong)
    monkeypatch.setattr(module, "BASE", wrong)
    monkeypatch.setattr(module, "OUTPUT", wrong | str)
    monkeypatch.setattr(consumer, "OUTPUT", module.OUTPUT)
    assert _native_type_expected(root, module) is ledger._SOURCE_DERIVATION_FAILED
    with pytest.raises(ledger.ConfidenceLedgerError):
        ledger._source_facade_runtime_projection(root, closure)


def test_native_type_metadata_never_calls_fake_alias_or_type_operators(tmp_path, monkeypatch):
    root, module = _load_decorated_case(tmp_path, monkeypatch, _native_type_source())
    expected = _native_type_expected(root, module)
    observed = []

    class UnknownAlias:
        def __getattribute__(self, name):
            observed.append(name)
            raise AssertionError("unknown alias getter must not run")

        def __eq__(self, _other):
            observed.append("equality")
            return True

        def __hash__(self):
            observed.append("hash")
            return 1

    assert not ledger._source_resolved_annotation_matches(UnknownAlias(), expected)

    class UnknownMeta(type):
        def __or__(cls, _other):
            observed.append("or")
            return object

        def __getitem__(cls, _other):
            observed.append("getitem")
            return object

    class UnknownType(metaclass=UnknownMeta):
        pass

    monkeypatch.setattr(module, "Choice", UnknownType)
    assert _native_type_expected(root, module) is ledger._SOURCE_DERIVATION_FAILED
    monkeypatch.setattr(module, "tuple", UnknownType, raising=False)
    assert _native_type_expected(root, module) is ledger._SOURCE_DERIVATION_FAILED
    assert observed == []


@pytest.mark.parametrize(
    "expression",
    [
        "list[str]",
        "dict[str]",
        "dict[str, int, bool]",
        "Callable[..., object]",
        "Callable['args', object]",
        "tuple[unexecuted()]",
        "OUTPUT | str",
    ],
)
def test_native_type_metadata_profile_refuses_unsupported_factories_strings_and_cycles(
    tmp_path, monkeypatch, expression
):
    source = _native_type_source()
    root, module = _load_decorated_case(tmp_path, monkeypatch, source)
    observed = []
    monkeypatch.setattr(module, "unexecuted", lambda: observed.append("call"), raising=False)
    Path(module.__file__).write_text(
        source.replace(
            "OUTPUT = CALL | tuple[str, CALL | Choice] | Choice", f"OUTPUT = {expression}"
        ),
        encoding="utf-8",
    )
    assert _native_type_expected(root, module) is ledger._SOURCE_DERIVATION_FAILED
    with pytest.raises(ledger.ConfidenceLedgerError, match="side-effecting direct source"):
        _route(root, module, "OUTPUT")
    assert observed == []


@pytest.mark.parametrize("count", [63, 64])
def test_native_type_metadata_name_budget_refuses_whole_expression(tmp_path, monkeypatch, count):
    expression = "tuple[" + ", ".join("int" for _ in range(count)) + "]"
    root, module = _load_decorated_case(tmp_path, monkeypatch, _native_type_source(expression))
    # The constructor reference consumes one resolution as well as every arg.
    expected = _native_type_expected(root, module)
    if count == 63:
        assert type(expected) is ledger._SourceResolvedAnnotation
        assert ledger._source_resolved_annotation_matches(module.OUTPUT, expected)
    else:
        assert expected is ledger._SOURCE_DERIVATION_FAILED


@pytest.mark.parametrize("target", ["spec", "source_code", "source_bytes"])
def test_native_type_metadata_provider_refuses_unbound_backend_without_callbacks(
    monkeypatch, target
):
    provider = sys.modules["_collections_abc"]
    observed = []

    class UnknownSpec:
        def __getattribute__(self, name):
            observed.append(name)
            raise AssertionError("unknown spec getter must not run")

    with monkeypatch.context() as changed:
        if target == "spec":
            changed.setitem(vars(provider), "__spec__", UnknownSpec())
        elif target == "source_code":
            method = vars(vars(provider)["_CallableGenericAlias"])["__new__"].__func__

            def replacement():
                __class__ = object

                def wrong(cls, origin, args):
                    return __class__

                return wrong

            changed.setattr(method, "__code__", replacement().__code__)
        else:
            path = Path(provider.__file__).resolve()
            original = Path.read_bytes
            source = original(path)
            corrupt = source.replace(
                b"return super().__new__(cls, origin, args)", b"return None", 1
            )
            assert corrupt != source
            changed.setattr(
                Path, "read_bytes", lambda self: corrupt if self == path else original(self)
            )
        assert ledger._native_type_metadata_provider() is None
    assert observed == []


def test_native_type_metadata_union_dedup_is_semantic_but_selected_state_is_ordered(
    tmp_path, monkeypatch
):
    root, module = _load_decorated_case(
        tmp_path, monkeypatch, _native_type_source("tuple[str | int] | tuple[int | str]")
    )
    expected = _native_type_expected(root, module)
    assert type(expected) is ledger._SourceResolvedAnnotation
    assert ledger._source_resolved_annotation_matches(module.OUTPUT, expected)
    assert type(module.OUTPUT) is types.GenericAlias
    consumer, closure = _immutable_tuple_consumer(root, module, monkeypatch)
    ledger._source_facade_runtime_projection(root, closure)
    wrong = tuple[int | str]
    monkeypatch.setattr(module, "OUTPUT", wrong)
    monkeypatch.setattr(consumer, "OUTPUT", wrong)
    with pytest.raises(ledger.ConfidenceLedgerError, match="selected source type metadata differs"):
        ledger._source_facade_runtime_projection(root, closure)


def test_native_type_metadata_rejects_python_union_slot_lookalike_in_both_profiles(
    tmp_path, monkeypatch
):
    root, module = _load_decorated_case(tmp_path, monkeypatch, _native_type_source("str | int"))
    consumer, closure = _immutable_tuple_consumer(root, module, monkeypatch)
    legacy = ledger._SourceResolvedAnnotation((str, int))

    class FakeUnion:
        __slots__ = ("__args__",)

    forged = FakeUnion()
    forged.__args__ = (str, int)
    with monkeypatch.context() as changed:
        changed.setattr(types, "UnionType", FakeUnion)
        changed.setattr(typing, "Union", FakeUnion)
        changed.setattr(module, "OUTPUT", forged)
        changed.setattr(consumer, "OUTPUT", forged)
        assert ledger._native_union_witness() is None
        assert ledger._native_type_metadata_provider() is None
        assert not ledger._source_resolved_annotation_matches(forged, legacy)
        with pytest.raises(ledger.ConfidenceLedgerError):
            ledger._source_facade_runtime_projection(root, closure)


def test_native_type_metadata_legacy_matcher_never_calls_counterfeit_descriptor(monkeypatch):
    observed = []

    class FakeDescriptor:
        def __get__(self, _instance, _owner):
            observed.append("descriptor")
            return (str, int)

    class FakeUnion:
        pass

    descriptor = FakeDescriptor()
    descriptor.__objclass__ = FakeUnion
    FakeUnion.__args__ = descriptor
    with monkeypatch.context() as changed:
        changed.setattr(types, "UnionType", FakeUnion)
        changed.setattr(types, "MemberDescriptorType", FakeDescriptor)
        assert not ledger._source_resolved_annotation_matches(
            FakeUnion(), ledger._SourceResolvedAnnotation((str, int))
        )
    assert observed == []


@pytest.mark.parametrize("imported", [False, True])
def test_native_type_metadata_injected_builtin_class_has_no_native_provenance(
    tmp_path, monkeypatch, imported
):
    fake = type("Fake", (), {"__module__": "builtins"})
    monkeypatch.setitem(vars(builtins), "Fake", fake)
    extra = "from builtins import Fake\n" if imported else ""
    root, module = _load_decorated_case(
        tmp_path, monkeypatch, _native_type_source("Fake | str", extra=extra)
    )
    assert _native_type_expected(root, module) is ledger._SOURCE_DERIVATION_FAILED
    _consumer, closure = _immutable_tuple_consumer(root, module, monkeypatch)
    with pytest.raises(ledger.ConfidenceLedgerError, match="side-effecting direct source"):
        ledger._source_facade_runtime_projection(root, closure)


def test_native_type_metadata_builtin_rebinding_does_not_change_the_source_witness(
    tmp_path, monkeypatch
):
    root, module = _load_decorated_case(
        tmp_path,
        monkeypatch,
        _native_type_source("Blob | str", extra="from builtins import bytes as Blob\n"),
    )
    assert type(_native_type_expected(root, module)) is ledger._SourceResolvedAnnotation
    fake = type("bytes", (), {"__module__": "builtins"})
    with monkeypatch.context() as changed:
        changed.setitem(vars(builtins), "bytes", fake)
        changed.setattr(module, "Blob", fake)
        assert not ledger._native_builtin_type("bytes", fake)
        assert _native_type_expected(root, module) is ledger._SOURCE_DERIVATION_FAILED


@pytest.mark.parametrize("missing", ["absent", "nonmodule"])
def test_native_type_metadata_missing_frozen_importer_never_matches_none_loader(
    monkeypatch, missing
):
    provider = sys.modules["_collections_abc"]
    with monkeypatch.context() as changed:
        changed.setattr(provider.__spec__, "loader", None)
        if missing == "absent":
            changed.delitem(sys.modules, "_frozen_importlib")
        else:
            changed.setitem(sys.modules, "_frozen_importlib", object())
        assert ledger._native_type_metadata_provider() is None


def test_native_type_metadata_does_not_claim_frozen_loader_implementation_or_history(monkeypatch):
    provider = sys.modules["_collections_abc"]
    importer_module = sys.modules["_frozen_importlib"]
    observed = []

    class UnverifiedImporter:
        @classmethod
        def exec_module(cls, _module):
            observed.append("execute")
            raise AssertionError("loader execution is outside this metadata proof")

    with monkeypatch.context() as changed:
        changed.setattr(importer_module, "FrozenImporter", UnverifiedImporter)
        changed.setattr(provider.__spec__, "loader", UnverifiedImporter)
        state = ledger._native_type_metadata_provider()
        assert state is not None
        assert state.projection["frozen_loader_implementation"] == "supported_backend_assumption"
        assert state.projection["loader_execution_and_history"] == "not_established"
        assert (
            "callable_codeobjects_and_closures_against_stdlib_bytes"
            in state.projection["verified_facets"]
        )
    assert observed == []


def _protocol_type_source(expression="Callable[[], Contract]"):
    return (
        "from __future__ import annotations\n"
        "from collections.abc import Callable\n"
        "from typing import Protocol, runtime_checkable\n\n"
        "@runtime_checkable\nclass Contract(Protocol):\n"
        "    @property\n    def name(self) -> str:\n        ...\n"
        "    def make(self) -> object:\n        ...\n"
        f"OUTPUT = {expression}\n"
    )


def test_native_type_metadata_binds_actual_component_factory_protocol():
    from polisyos.core.components import protocols

    root = ledger._loaded_policy_engine_root()
    expected = _native_type_expected(root, protocols, "ComponentFactory")
    assert type(expected) is ledger._SourceResolvedAnnotation
    assert ledger._source_resolved_annotation_matches(protocols.ComponentFactory, expected)
    assert protocols.ComponentFactory.__args__ == (protocols.Component,)
    assert _route(root, protocols, "ComponentFactory") == (
        "symbol",
        protocols.__name__,
        "ComponentFactory",
    )


@pytest.mark.integration
def test_retained_cache_protocol_binds_the_actual_lru_and_authz_ttl_paths(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Check the live protocol, its TypeVar consumers and the exact last overload functions."""
    import asyncio

    host = sys.modules.get("_polisyos_early_host")
    if host is None:
        pytest.skip("requires the selected early authority launcher")
    host.handoff_if_ready()
    facade = importlib.import_module("polisyos.core.cache")
    owner = importlib.import_module("polisyos.core.cache.protocol")
    lru = importlib.import_module("polisyos.core.cache.lru")
    ttl = importlib.import_module("polisyos.core.cache.ttl")
    authz = importlib.import_module("polisyos.core.security.authz")
    assert facade.Cache is owner.Cache
    assert facade.TTLCache is authz.TTLCache is ttl.TTLCache

    cache = facade.LRUCache()
    cache.set("value", 3)
    assert isinstance(cache, facade.Cache)
    assert cache.get("missing", 9) == 9 and cache.pop("value") == 3
    client = authz.OPAClient()
    assert isinstance(client._cache, facade.Cache)

    async def unexpected_opa_request(request: object) -> None:
        pytest.fail(f"unexpected request for a cached decision: {request!r}")

    monkeypatch.setattr(client, "_query_opa", unexpected_opa_request)
    request = authz.AuthzInput(
        request_method="GET",
        request_path="/internal/cache-proof",
        request_headers={},
        identity_tenant_id="fixture",
        identity_cell_id=None,
        identity_principal_type="service",
        identity_roles=frozenset(),
        identity_mfa_verified=False,
    )
    client._cache.set(
        request.cache_key(),
        authz.AuthzResult(authz.AuthzDecision.DENY, "fixture", ("missing-role",)),
    )
    result = asyncio.run(client.check(request))
    assert result.cached and result.decision is authz.AuthzDecision.DENY
    assert result.reasons == ("missing-role",) and client._session is None

    root = ledger._loaded_policy_engine_root()
    modules = (facade, owner, lru, ttl, authz)
    closure = tuple(
        (module.__name__, Path(module.__file__).relative_to(root).as_posix()) for module in modules
    )
    analysis = ledger._IntegrityAnalysisContext()
    observed = ledger._n5_locked_optional_imports(root, analysis)
    assert observed is not None
    capture = observed.capture
    for module, (name, relative) in zip(modules, closure, strict=True):
        assert observed.retains_repository_source(module, name, Path(relative))
    imports = (
        (facade, owner, ("Cache",)),
        (authz, facade, ("TTLCache",)),
        (lru, owner, ("K", "T", "V")),
        (ttl, owner, ("K", "T", "V")),
    )
    for importer, provider, exports in imports:
        [event] = [
            item
            for item in observed.events[(importer.__name__, provider.__name__)]
            if item.caller_code is capture.completed(importer.__name__).code
            and item.requested_exports == exports
        ]
        for export in exports:
            capture.assert_import_binding(event, importer_attribute=export, provider_export=export)
    assert capture.completed_binding(owner.__name__, "K") is lru.K is ttl.K is owner.K
    assert owner.K.__bound__ is owner.Hashable and owner.K.__contravariant__ is True
    assert owner.Cache.__parameters__ == (owner.K, owner.V)

    def route(module: types.ModuleType, export: str) -> tuple[str, str, str | None] | None:
        return ledger._source_module_import_route(
            root,
            module.__name__,
            export,
            directory_entries={},
            source_index=ledger._AuthorityImportClosureSourceIndex(
                {}, {}, n5_recorded_optional_imports=observed
            ),
        )

    token = ledger._ACTIVE_INTEGRITY_ANALYSIS.set(analysis)
    try:
        expected = ("symbol", owner.__name__, "Cache")
        assert route(facade, "Cache") == expected
        for implementation in (lru, ttl):
            for export in ("K", "T", "V"):
                assert route(implementation, export) == ("symbol", owner.__name__, export)
        projection, _ = ledger._source_facade_runtime_projection(
            root, closure, n5_recorded_optional_imports=observed
        )
        assert json.loads(projection)["bindings"]

        relative = Path(owner.__file__).relative_to(root)
        lexical_tree = ast.parse(analysis.source_bytes(root / relative))
        [class_node] = [
            item
            for item in lexical_tree.body
            if isinstance(item, ast.ClassDef) and item.name == "Cache"
        ]
        [local_overload] = ast.parse("def overload(fn): ...").body

        def select_members() -> tuple[tuple[ast.stmt, bool], ...] | None:
            return ledger._source_protocol_effective_members(
                root, owner, relative, lexical_tree, class_node, owner.Cache, observed
            )

        class_node.body.append(local_overload)
        late_members = select_members()
        assert late_members is not None
        assert {
            member.name
            for member, final in late_members
            if final and isinstance(member, ast.FunctionDef)
        } == {"get", "pop"}
        class_node.body.insert(1, class_node.body.pop())
        assert select_members() is None

        refusal = r"decorated direct source binding is unresolved: .*\.protocol\.Cache"
        with monkeypatch.context() as mutation:
            mutation.delitem(observed.events, (owner.__name__, "collections.abc"))
            with pytest.raises(ledger.ConfidenceLedgerError, match=refusal):
                route(facade, "Cache")
            with pytest.raises(
                ledger.ConfidenceLedgerError, match=r"side-effecting direct source assignment.*\.K"
            ):
                route(ttl, "K")
            assert route(ttl, "V") == ("symbol", owner.__name__, "V")
        with monkeypatch.context() as mutation:
            reverse_alias = typing.Protocol[owner.V, owner.K]
            mutation.setattr(owner.Cache, "__orig_bases__", (reverse_alias,))
            mutation.setattr(owner.Cache, "__parameters__", (owner.V, owner.K))
            with pytest.raises(ledger.ConfidenceLedgerError, match=refusal):
                route(facade, "Cache")
        with monkeypatch.context() as mutation:
            mutation.setattr(owner, "overload", lambda fn: fn)
            with pytest.raises(ledger.ConfidenceLedgerError, match=refusal):
                route(facade, "Cache")
        for method in (owner.Cache.get, owner.Cache.pop):
            heads = typing.get_overloads(method)
            assert len(heads) == 2
            with monkeypatch.context() as mutation:
                mutation.setattr(method, "__code__", heads[0].__code__)
                with pytest.raises(ledger.ConfidenceLedgerError, match=refusal):
                    route(facade, "Cache")
            identical_clone = method.__code__.replace()
            assert identical_clone is not method.__code__
            with monkeypatch.context() as mutation:
                mutation.setattr(method, "__code__", identical_clone)
                with pytest.raises(ledger.ConfidenceLedgerError, match=refusal):
                    route(facade, "Cache")
        assert route(facade, "Cache") == expected
        analysis.assert_sources_unchanged()
    finally:
        ledger._ACTIVE_INTEGRITY_ANALYSIS.reset(token)


@pytest.mark.integration
def test_retained_foundry_protocol_binds_the_real_method_factory(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Keep the real factory route tied to its held protocol and native TypeVar bound."""
    host = sys.modules.get("_polisyos_early_host")
    if host is None:
        pytest.skip("requires the selected early authority launcher")
    host.handoff_if_ready()
    owner = importlib.import_module("polisyos.foundry.methods.base")
    discovery = importlib.import_module("polisyos.foundry.methods.discovery")
    registry = importlib.import_module("polisyos.foundry.methods.selection.registry")
    accounting = importlib.import_module("polisyos.foundry.methods.catalog.policy.accounting")
    stock = accounting.PeriodFlowToStock
    protocol = owner.FoundryMethod
    assert registry.FoundryMethod is discovery.FoundryMethod is protocol
    assert discovery.is_foundry_method(stock) and not discovery.is_foundry_method(protocol)
    [], factory_return = typing.get_args(registry.MethodFactory)
    [factory_protocol] = typing.get_args(factory_return)
    assert typing.get_origin(factory_protocol) is protocol
    assert typing.get_args(factory_protocol) == (typing.Any, typing.Any)
    factory_calls = []

    def load_method() -> type:
        factory_calls.append(stock)
        return stock

    selected_registry = registry.MethodRegistry()
    fqn = selected_registry.register_lazy(stock.signature, stock.metadata, load_method)
    assert factory_calls == []
    assert selected_registry.get(fqn) is selected_registry.get(fqn) is stock
    assert factory_calls == [stock]

    root = ledger._loaded_policy_engine_root()
    modules = (discovery, registry, owner)
    closure = tuple(
        (module.__name__, Path(module.__file__).relative_to(root).as_posix()) for module in modules
    )
    analysis = ledger._IntegrityAnalysisContext()
    observed = ledger._n5_locked_optional_imports(root, analysis)
    assert observed is not None
    capture = observed.capture
    for module, (name, relative) in zip(modules, closure, strict=True):
        assert observed.retains_repository_source(module, name, Path(relative))
    for importer in (discovery, registry):
        [event] = [
            item
            for item in observed.events[(importer.__name__, owner.__name__)]
            if item.caller_code is capture.completed(importer.__name__).code
            and "FoundryMethod" in item.requested_exports
        ]
        capture.assert_import_binding(
            event, importer_attribute="FoundryMethod", provider_export="FoundryMethod"
        )
    parameters = owner.StateT, owner.ParamsT
    assert owner.FoundryMethod.__parameters__ == parameters
    for name, parameter in zip(("StateT", "ParamsT"), parameters, strict=True):
        assert capture.completed_binding(owner.__name__, name) is parameter
    assert owner.ParamsT.__contravariant__ and owner.StateT.__bound__ is None
    bound = owner.ParamsT.__bound__
    assert type(bound) is types.GenericAlias
    assert typing.get_origin(bound) is owner.Mapping
    assert typing.get_args(bound) == (str, typing.Any)

    relative = Path(owner.__file__).relative_to(root)
    tree = analysis.source_tree(root / relative)
    [(_, declaration, _)] = ledger._module_scope_direct_binding_sites(tree, "ParamsT")
    assert isinstance(declaration, ast.Assign) and isinstance(declaration.value, ast.Call)
    [expression] = [item.value for item in declaration.value.keywords if item.arg == "bound"]

    def route(module: types.ModuleType) -> tuple[str, str, str | None] | None:
        return ledger._source_module_import_route(
            root,
            module.__name__,
            "FoundryMethod",
            directory_entries={},
            source_index=ledger._AuthorityImportClosureSourceIndex(
                {}, {}, n5_recorded_optional_imports=observed
            ),
        )

    token = ledger._ACTIVE_INTEGRITY_ANALYSIS.set(analysis)
    try:
        expected = ("symbol", owner.__name__, "FoundryMethod")
        assert route(discovery) == route(registry) == expected
        projection, _ = ledger._source_facade_runtime_projection(
            root, closure, n5_recorded_optional_imports=observed
        )
        assert json.loads(projection)["bindings"]

        def matches(value: object) -> bool:
            return ledger._source_typevar_bound_matches(
                owner, tree, declaration, expression, value, observed
            )

        assert matches(bound)
        assert not matches(types.GenericAlias(owner.Mapping, (bytes, typing.Any)))
        assert not matches(types.GenericAlias(owner.Mapping, (str, object)))
        assert not matches(types.GenericAlias(dict, (str, typing.Any)))

        refusal = r"decorated direct source binding is unresolved: .*\.base\.FoundryMethod"
        for index, parameter in enumerate(parameters):
            replacement = typing.TypeVar(parameter.__name__)
            changed_parameters = (*parameters[:index], replacement, *parameters[index + 1 :])
            changed_alias = typing.Protocol[changed_parameters]
            with monkeypatch.context() as mutation:
                mutation.setattr(protocol, "__orig_bases__", (changed_alias,))
                mutation.setattr(protocol, "__parameters__", changed_parameters)
                with pytest.raises(ledger.ConfidenceLedgerError, match=refusal):
                    route(discovery)
        with monkeypatch.context() as mutation:
            mutation.delitem(observed.events, (owner.__name__, "collections.abc"))
            with pytest.raises(ledger.ConfidenceLedgerError, match=refusal):
                route(discovery)
        with monkeypatch.context() as mutation:
            mutation.setattr(owner, "Any", object)
            with pytest.raises(ledger.ConfidenceLedgerError, match=refusal):
                route(discovery)

        def forbidden_subscription(_cls: type, _arguments: object) -> None:
            pytest.fail("the retained verifier attempted to subscribe Mapping")

        with monkeypatch.context() as mutation:
            mutation.setattr(
                owner.Mapping, "__class_getitem__", classmethod(forbidden_subscription)
            )
            with pytest.raises(ledger.ConfidenceLedgerError, match=refusal):
                route(discovery)
        assert route(discovery) == route(registry) == expected
        analysis.assert_sources_unchanged()
    finally:
        ledger._ACTIVE_INTEGRITY_ANALYSIS.reset(token)


@pytest.mark.parametrize("route_kind", ["local", "imported", "reexported"])
def test_native_type_metadata_protocol_reference_reaches_selected_reader(
    tmp_path, monkeypatch, route_kind
):
    root, provider = _load_decorated_case(tmp_path, monkeypatch, _protocol_type_source())
    module = provider
    if route_kind != "local":
        source_name = provider.__name__
        if route_kind == "reexported":
            facade = _load_fixture_module(
                root,
                monkeypatch,
                "polisyos.protocol_facade",
                f"from {provider.__name__} import Contract\n",
            )
            source_name = facade.__name__
        module = _load_fixture_module(
            root,
            monkeypatch,
            "polisyos.protocol_alias_consumer",
            "from __future__ import annotations\nfrom collections.abc import Callable\n"
            f"from {source_name} import Contract as Selected\n"
            "OUTPUT = Callable[[], Selected] | tuple[str, Callable[[int], Selected]]\n",
        )
    expected = _native_type_expected(root, module)
    assert type(expected) is ledger._SourceResolvedAnnotation
    assert ledger._source_resolved_annotation_matches(module.OUTPUT, expected)
    assert _route(root, module, "OUTPUT") == ("symbol", module.__name__, "OUTPUT")
    consumer, closure = _immutable_tuple_consumer(root, module, monkeypatch)
    ledger._source_facade_runtime_projection(root, closure)
    assert consumer.observed() is module.OUTPUT


@pytest.mark.parametrize(
    "mutation", ["foreign", "member_code", "withdrawn", "runtime_flag", "annotations"]
)
def test_native_type_metadata_protocol_reference_requires_current_source_owner(
    tmp_path, monkeypatch, mutation
):
    from collections.abc import Callable

    root, module = _load_decorated_case(tmp_path, monkeypatch, _protocol_type_source())
    expected = _native_type_expected(root, module)
    assert type(expected) is ledger._SourceResolvedAnnotation
    consumer, closure = _immutable_tuple_consumer(root, module, monkeypatch)
    ledger._source_facade_runtime_projection(root, closure)
    if mutation == "foreign":
        foreign = _load_fixture_module(
            root,
            monkeypatch,
            "polisyos.foreign_protocol",
            _protocol_type_source().replace("        ...\nOUTPUT", "        return 99\nOUTPUT"),
        ).Contract
        assert foreign.make(None) == 99
        foreign.__module__ = module.__name__
        foreign.__qualname__ = "Contract"
        foreign.make.__module__ = module.__name__
        foreign.make.__qualname__ = "Contract.make"
        monkeypatch.setattr(module, "Contract", foreign)
        wrong = Callable[[], foreign]
        monkeypatch.setattr(module, "OUTPUT", wrong)
        monkeypatch.setattr(consumer, "OUTPUT", wrong)
    elif mutation == "member_code":
        monkeypatch.setattr(module.Contract.make, "__code__", (lambda self: 99).__code__)
        assert module.Contract.make(None) == 99
    elif mutation == "withdrawn":
        monkeypatch.delattr(module, "Contract")
    elif mutation == "runtime_flag":
        monkeypatch.setattr(module.Contract, "_is_runtime_protocol", False)
    else:
        monkeypatch.setattr(module.Contract.make, "__annotations__", {"return": "str"})
    assert _native_type_expected(root, module) is ledger._SOURCE_DERIVATION_FAILED
    with pytest.raises(ledger.ConfidenceLedgerError, match="side-effecting direct source"):
        ledger._source_facade_runtime_projection(root, closure)


def test_native_type_metadata_protocol_reference_does_not_call_protocol_members(
    tmp_path, monkeypatch
):
    root, module = _load_decorated_case(tmp_path, monkeypatch, _protocol_type_source())
    observed = []
    member_codes = (module.Contract.make.__code__, module.Contract.name.fget.__code__)

    def observed_member_call(frame, event, _argument):
        if event == "call" and any(frame.f_code is code for code in member_codes):
            observed.append(frame.f_code.co_name)

    prior = sys.getprofile()
    try:
        sys.setprofile(observed_member_call)
        expected = _native_type_expected(root, module)
    finally:
        sys.setprofile(prior)
    assert type(expected) is ledger._SourceResolvedAnnotation
    assert observed == []
    assert ledger._source_resolved_annotation_matches(module.OUTPUT, expected)
    profile = ledger._native_type_metadata_provider_projection()
    assert profile["initialization_construction_and_behavior"] == "not_established"


def test_native_type_metadata_protocol_reference_rejects_corrupt_provider_before_replay(
    tmp_path, monkeypatch
):
    root, module = _load_decorated_case(tmp_path, monkeypatch, _protocol_type_source())
    with monkeypatch.context() as changed:
        changed.setattr(typing.runtime_checkable, "__code__", (lambda cls: cls).__code__)
        assert _native_type_expected(root, module) is ledger._SOURCE_DERIVATION_FAILED


def test_native_type_metadata_protocol_reference_rechecks_source_snapshot(tmp_path, monkeypatch):
    root, module = _load_decorated_case(tmp_path, monkeypatch, _protocol_type_source())
    assert type(_native_type_expected(root, module)) is ledger._SourceResolvedAnnotation
    source = Path(module.__file__)
    source.write_text(
        source.read_text().replace("def make(self) -> object", "def make(self) -> str")
    )
    assert _native_type_expected(root, module) is ledger._SOURCE_DERIVATION_FAILED


def test_protocol_type_projection_never_dispatches_typing_or_member_callbacks():
    """The real context-backed Protocol can be inspected with zero replay calls."""
    import contextlib

    from polisyos.core.artifacts import protocol

    root = ledger._loaded_policy_engine_root()
    path = Path(protocol.__file__).resolve()
    tree = ast.parse(path.read_bytes(), filename=str(path))
    name = "CoreJSONArtifactBoundedMemberAttempt"
    node = next(item for item in tree.body if isinstance(item, ast.ClassDef) and item.name == name)
    meta = type(typing.Protocol)
    watched = [
        typing.runtime_checkable.__code__,
        vars(meta)["__new__"].__func__.__code__,
        vars(meta)["__init__"].__code__,
        vars(contextlib.AbstractContextManager)["__enter__"].__code__,
        vars(contextlib.AbstractContextManager)["__exit__"].__code__,
    ]
    for cls in (
        protocol.CoreJSONArtifactBoundedMemberAttempt,
        protocol.CoreJSONArtifactBoundedMemberStream,
    ):
        for value in vars(cls).values():
            if type(value) is property:
                value = value.fget
            if type(value) is types.FunctionType and value.__module__ == protocol.__name__:
                watched.append(value.__code__)
                if type(value.__annotate__) is types.FunctionType:
                    watched.append(value.__annotate__.__code__)
    observed = []

    def profile(frame, event, _argument):
        if event == "call" and any(frame.f_code is code for code in watched):
            observed.append(frame.f_code.co_qualname)

    prior = sys.getprofile()
    try:
        sys.setprofile(profile)
        supported = ledger._source_python_protocol_binding_supported(
            root, protocol.__name__, name, path.relative_to(root), tree, node
        )
    finally:
        sys.setprofile(prior)
    assert supported
    assert observed == []


@pytest.mark.parametrize("field", ["__bases__", "__dict__", "__mro__", "__module__"])
def test_protocol_provider_refuses_hostile_metaclass_fields_without_callbacks(monkeypatch, field):
    import abc

    observed = []
    armed = [False]

    def poisonous(cls):
        if not armed[0]:
            name = "__dict__" if field == "__module__" else field
            value = type.__dict__[name].__get__(cls, type(cls))
            return value.get("__module__") if field == "__module__" else value
        observed.append(field)
        raise AssertionError("untrusted metaclass data descriptor was invoked")

    namespace = {"__module__": "typing", field: property(poisonous)}
    meta = type("_ProtocolMeta", (abc.ABCMeta,), namespace)
    fake = meta("Protocol", (typing.Generic,), {"__module__": "typing"})
    with monkeypatch.context() as changed:
        changed.setitem(vars(typing), "_ProtocolMeta", meta)
        changed.setitem(vars(typing), "Protocol", fake)
        observed.clear()
        armed[0] = True
        with pytest.raises(ledger.ConfidenceLedgerError):
            ledger._typing_protocol_provider_projection()
        assert observed == []


@pytest.mark.parametrize("field", ["__name__", "__qualname__"])
def test_protocol_type_metadata_refuses_hostile_string_subclasses(tmp_path, monkeypatch, field):
    root, module = _load_decorated_case(tmp_path, monkeypatch, _protocol_type_source())
    observed = []

    class HostileName(str):
        def __eq__(self, _other):
            observed.append("comparison")
            raise AssertionError("untrusted string comparison was invoked")

    original = type.__dict__[field].__get__(module.Contract, type(module.Contract))
    type.__setattr__(module.Contract, field, HostileName(original))
    try:
        assert _native_type_expected(root, module) is ledger._SOURCE_DERIVATION_FAILED
        assert observed == []
    finally:
        type.__setattr__(module.Contract, field, original)


@pytest.mark.parametrize("kind", ["changed_cache", "aliased_cache", "poisoned_thunk"])
def test_protocol_type_metadata_refuses_poisoned_annotation_storage_without_callbacks(
    tmp_path, monkeypatch, kind
):
    root, module = _load_decorated_case(tmp_path, monkeypatch, _protocol_type_source())
    function = module.Contract.make
    observed = []
    if kind == "changed_cache":
        function.__annotations__["return"] = "str"
    elif kind == "aliased_cache":
        function.__annotations__ = function.__dict__
    else:

        def poison(_format):
            observed.append("annotation thunk")
            raise AssertionError("untrusted annotation thunk was called")

        monkeypatch.setattr(function, "__annotate__", poison)
    assert _native_type_expected(root, module) is ledger._SOURCE_DERIVATION_FAILED
    assert observed == []


def test_protocol_type_metadata_refuses_colliding_owner_key_without_callbacks(
    tmp_path, monkeypatch
):
    root, module = _load_decorated_case(tmp_path, monkeypatch, _protocol_type_source())
    observed = []

    class CollidingKey:
        def __hash__(self):
            return hash("Contract")

        def __eq__(self, _other):
            observed.append("equality")
            raise AssertionError("untrusted key equality was invoked")

    key = CollidingKey()
    # Permit constructing the adversarial dict, then arm its comparator.
    original_eq = CollidingKey.__eq__
    CollidingKey.__eq__ = lambda self, other: False
    module.__dict__[key] = object()
    CollidingKey.__eq__ = original_eq
    try:
        assert _native_type_expected(root, module) is ledger._SOURCE_DERIVATION_FAILED
        assert observed == []
    finally:
        CollidingKey.__eq__ = lambda self, other: False
        del module.__dict__[key]


def test_protocol_context_base_refuses_poisoned_generic_getitem_without_calling_it(monkeypatch):
    import contextlib

    from polisyos.core.artifacts import protocol

    root = ledger._loaded_policy_engine_root()
    path = Path(protocol.__file__).resolve()
    tree = ast.parse(path.read_bytes(), filename=str(path))
    name = "CoreJSONArtifactBoundedMemberAttempt"
    node = next(item for item in tree.body if isinstance(item, ast.ClassDef) and item.name == name)
    observed = []

    def poison(_cls, _item):
        observed.append("generic alias")
        raise AssertionError("untrusted generic construction was called")

    with monkeypatch.context() as changed:
        changed.setattr(contextlib.AbstractContextManager, "__class_getitem__", classmethod(poison))
        assert not ledger._source_python_protocol_binding_supported(
            root, protocol.__name__, name, path.relative_to(root), tree, node
        )
        assert observed == []


def test_protocol_context_base_refuses_changed_generic_argument(monkeypatch):
    import contextlib

    from polisyos.core.artifacts import protocol

    root = ledger._loaded_policy_engine_root()
    path = Path(protocol.__file__).resolve()
    tree = ast.parse(path.read_bytes(), filename=str(path))
    name = "CoreJSONArtifactBoundedMemberAttempt"
    node = next(item for item in tree.body if isinstance(item, ast.ClassDef) and item.name == name)
    wrong = contextlib.AbstractContextManager[protocol.ArtifactReader]
    monkeypatch.setattr(
        protocol.CoreJSONArtifactBoundedMemberAttempt, "__orig_bases__", (wrong, typing.Protocol)
    )
    assert not ledger._source_python_protocol_binding_supported(
        root, protocol.__name__, name, path.relative_to(root), tree, node
    )


def test_protocol_provider_rejects_coherently_poisoned_source_without_executing_it(
    tmp_path, monkeypatch
):
    root, module = _load_decorated_case(tmp_path, monkeypatch, _protocol_type_source())
    provider = Path(typing.__file__).resolve()
    read_bytes = Path.read_bytes
    source = read_bytes(provider)
    effect = tmp_path / "provider-effect"
    changed = source.replace(
        b"def runtime_checkable(cls):\n",
        f"def runtime_checkable(cls):\n    open({str(effect)!r}, 'w').close()\n".encode(),
        1,
    )
    assert changed != source
    code = next(
        value
        for value in ledger._python_provider_source_code_objects(changed, str(provider))
        if value.co_qualname == "runtime_checkable"
    )
    with monkeypatch.context() as patcher:
        patcher.setattr(
            Path, "read_bytes", lambda path: changed if path == provider else read_bytes(path)
        )
        patcher.setattr(typing.runtime_checkable, "__code__", code)
        with pytest.raises(ledger.ConfidenceLedgerError, match="typing provider source"):
            ledger._typing_protocol_provider_projection()
        assert _native_type_expected(root, module) is ledger._SOURCE_DERIVATION_FAILED
        assert not effect.exists()


def test_protocol_class_base_matching_never_compares_hostile_classes():
    observed = []

    class HostileMeta(type):
        def __eq__(cls, _other):
            observed.append("class equality")
            raise AssertionError("untrusted class equality was invoked")

        __hash__ = type.__hash__

    class Foreign(metaclass=HostileMeta):
        pass

    class Candidate(Foreign):
        pass

    assert not ledger._source_native_class_bases_match(Candidate, object)
    assert observed == []


def test_protocol_context_base_refuses_hostile_slots_without_comparison(monkeypatch):
    import contextlib

    from polisyos.core.artifacts import protocol

    root = ledger._loaded_policy_engine_root()
    path = Path(protocol.__file__).resolve()
    tree = ast.parse(path.read_bytes(), filename=str(path))
    name = "CoreJSONArtifactBoundedMemberAttempt"
    node = next(item for item in tree.body if isinstance(item, ast.ClassDef) and item.name == name)
    observed = []

    class HostileSlots:
        def __eq__(self, _other):
            observed.append("comparison")
            raise AssertionError("untrusted slots comparison was invoked")

    monkeypatch.setattr(contextlib.AbstractContextManager, "__slots__", HostileSlots())
    assert not ledger._source_python_protocol_binding_supported(
        root, protocol.__name__, name, path.relative_to(root), tree, node
    )
    assert observed == []


def test_protocol_type_metadata_refuses_hostile_gc_module_name_without_comparison(
    tmp_path, monkeypatch
):
    import gc

    root, module = _load_decorated_case(tmp_path, monkeypatch, _protocol_type_source())
    observed = []

    class HostileName(str):
        def __eq__(self, _other):
            observed.append("comparison")
            raise AssertionError("untrusted builtin metadata comparison was invoked")

    getter = gc.get_referents
    original = getter.__module__
    getter.__module__ = HostileName("gc")
    try:
        assert _native_type_expected(root, module) is ledger._SOURCE_DERIVATION_FAILED
        assert observed == []
    finally:
        getter.__module__ = original


@pytest.mark.parametrize("field", ["provider_member", "function_doc", "class_doc"])
def test_protocol_type_metadata_never_compares_untrusted_metadata_types(
    tmp_path, monkeypatch, field
):
    root, module = _load_decorated_case(tmp_path, monkeypatch, _protocol_type_source())
    observed = []

    class HostileMeta(type):
        def __eq__(cls, _other):
            observed.append("metaclass equality")
            raise AssertionError("untrusted metadata type was compared")

        __hash__ = type.__hash__

    class Hostile(metaclass=HostileMeta):
        pass

    value = Hostile()
    with monkeypatch.context() as patcher:
        if field == "provider_member":
            patcher.setitem(vars(typing), "_proto_hook", value)
            with pytest.raises(ledger.ConfidenceLedgerError):
                ledger._typing_protocol_provider_projection()
        else:
            target = module.Contract.make if field == "function_doc" else module.Contract
            patcher.setattr(target, "__doc__", value)
            assert _native_type_expected(root, module) is ledger._SOURCE_DERIVATION_FAILED
        assert observed == []


def test_protocol_type_metadata_refuses_hostile_doc_constant_without_comparison(
    tmp_path, monkeypatch
):
    source = _protocol_type_source().replace(
        "def make(self) -> object:\n        ...",
        'def make(self) -> object:\n        """A source-owned result."""\n        ...',
    )
    root, module = _load_decorated_case(tmp_path, monkeypatch, source)
    assert type(_native_type_expected(root, module)) is ledger._SourceResolvedAnnotation
    observed = []

    class Hostile:
        def __eq__(self, _other):
            observed.append("constant comparison")
            raise AssertionError("untrusted code constant was compared")

    function = module.Contract.make
    old = function.__code__
    monkeypatch.setattr(
        function, "__code__", old.replace(co_consts=(Hostile(), *old.co_consts[1:]))
    )
    assert _native_type_expected(root, module) is ledger._SOURCE_DERIVATION_FAILED
    assert observed == []


@pytest.mark.parametrize("field", ["__orig_bases__", "__init__", "__annotate_func__"])
def test_protocol_type_metadata_does_not_treat_stored_sentinel_as_absence(
    tmp_path, monkeypatch, field
):
    root, module = _load_decorated_case(tmp_path, monkeypatch, _protocol_type_source())
    assert type(_native_type_expected(root, module)) is ledger._SourceResolvedAnnotation
    monkeypatch.setattr(module.Contract, field, ledger._NO_EXECUTION_BINDING, raising=False)
    assert _native_type_expected(root, module) is ledger._SOURCE_DERIVATION_FAILED


def test_protocol_provider_rejects_stored_sentinel_shadowing_builtin(monkeypatch):
    monkeypatch.setitem(vars(typing), "getattr", ledger._NO_EXECUTION_BINDING)
    with pytest.raises(ledger.ConfidenceLedgerError, match="typing global"):
        ledger._typing_protocol_provider_projection()


@pytest.mark.parametrize(
    "field", ["allowlist", "helper_code", "helper_defaults", "abc_alias", "wrapper_metadata"]
)
def test_protocol_provider_binds_current_direct_globals_without_calling_them(monkeypatch, field):
    initial = ledger._typing_protocol_provider_projection()
    observed = []

    def forbidden(*_args, **_kwargs):
        observed.append(field)
        raise AssertionError("provider value must not be called by its projection")

    with monkeypatch.context() as changed:
        if field == "allowlist":
            changed.setitem(typing._PROTO_ALLOWLIST, "contextlib", ["NotTheContextManager"])
        elif field == "helper_code":
            changed.setattr(
                typing._allow_reckless_class_checks, "__code__", (lambda depth=2: False).__code__
            )
        elif field == "helper_defaults":
            changed.setattr(typing._allow_reckless_class_checks, "__defaults__", (3,))
        elif field == "abc_alias":
            changed.setitem(vars(typing), "_abc_instancecheck", forbidden)
        else:
            changed.setitem(vars(typing._lazy_load_getattr_static), "__name__", "changed_wrapper")
        try:
            after = ledger._typing_protocol_provider_projection()
        except ledger.ConfidenceLedgerError:
            pass
        else:
            assert (
                after["runtime_direct_globals_sha256"] != initial["runtime_direct_globals_sha256"]
            )
        assert observed == []
    assert ledger._typing_protocol_provider_projection() == initial


def test_protocol_provider_tracks_builtin_metadata_without_comparison():
    initial = ledger._typing_protocol_provider_projection()
    getter = builtins.getattr
    original = getter.__module__
    observed = []

    class HostileName(str):
        def __eq__(self, _other):
            observed.append("comparison")
            raise AssertionError("untrusted builtin metadata was compared")

    getter.__module__ = HostileName("builtins")
    try:
        with pytest.raises(ledger.ConfidenceLedgerError, match="typing global builtin"):
            ledger._typing_protocol_provider_projection()
        assert observed == []
    finally:
        getter.__module__ = original
    assert ledger._typing_protocol_provider_projection() == initial


def test_protocol_provider_projection_shares_work_budget_across_code_and_metadata():
    def selected():
        return None

    with pytest.raises(ledger.ConfidenceLedgerError, match="budget"):
        ledger._source_passive_provider_value([selected], budget=[6, 1024**2])
    with pytest.raises(ledger.ConfidenceLedgerError, match="budget"):
        ledger._source_passive_provider_value({"key": None}, budget=[10, 4])
    with pytest.raises(ledger.ConfidenceLedgerError, match="budget"):
        ledger._source_passive_provider_value(selected, budget=[10000, 1])
    with pytest.raises(ledger.ConfidenceLedgerError, match="budget"):
        ledger._source_passive_builtin_value(builtins.getattr, budget=[10000, 1])


def test_protocol_provider_binds_abc_source_and_loader_origin_without_callbacks(monkeypatch):
    import abc

    initial = ledger._typing_protocol_provider_projection()
    source_path = Path(abc.__file__).resolve()
    original_read = Path.read_bytes
    source = original_read(source_path)
    changed_source = source.replace(
        b"        def __instancecheck__(cls, instance):",
        b"        def __instancecheck__(cls, instance):\n            return False",
        1,
    )
    assert changed_source != source
    with monkeypatch.context() as changed:
        changed.setattr(
            Path,
            "read_bytes",
            lambda path: changed_source if path == source_path else original_read(path),
        )
        with pytest.raises(ledger.ConfidenceLedgerError, match="abc provider source"):
            ledger._typing_protocol_provider_projection()
    observed = []

    class HostileOrigin(str):
        def __eq__(self, _other):
            observed.append("comparison")
            raise AssertionError("untrusted origin was compared")

    with monkeypatch.context() as changed:
        changed.setattr(abc.__spec__, "origin", HostileOrigin("frozen"))
        with pytest.raises(ledger.ConfidenceLedgerError, match="abc provider origin"):
            ledger._typing_protocol_provider_projection()
        assert observed == []
    assert ledger._typing_protocol_provider_projection() == initial


def test_protocol_provider_detects_abc_source_drift_during_one_integrity_pass(monkeypatch):
    import abc

    source_path = Path(abc.__file__).resolve()
    original_read = Path.read_bytes
    reads = []

    def changing(path):
        value = original_read(path)
        if path == source_path:
            reads.append(1)
            if len(reads) > 1:
                return value + b"\n# source changed during integrity check\n"
        return value

    monkeypatch.setattr(Path, "read_bytes", changing)
    with pytest.raises(ledger.ConfidenceLedgerError, match="source changed"):
        ledger._typing_protocol_provider_projection()
    assert len(reads) >= 2


def test_native_type_metadata_binds_actual_registry_annotated_alias():
    from polisyos.ir.registry import registry_fragments

    root = ledger._loaded_policy_engine_root()
    expected = _native_type_expected(root, registry_fragments, "RegistryFragment")
    assert type(expected) is ledger._SourceResolvedAnnotation
    assert ledger._source_resolved_annotation_matches(registry_fragments.RegistryFragment, expected)
    assert _route(root, registry_fragments, "RegistryFragment") == (
        "symbol",
        registry_fragments.__name__,
        "RegistryFragment",
    )
    profile = ledger._native_type_metadata_provider_projection()
    assert profile["pydantic_compiled_validator_schema_coherence"] == "not_established"


@pytest.mark.integration
def test_retained_registry_fragment_binds_real_builder_alias(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Reopen the typed source alias consumed by the real registry builder."""
    host = sys.modules.get("_polisyos_early_host")
    if host is None:
        pytest.skip("requires the selected early authority launcher")
    host.handoff_if_ready()
    owner = importlib.import_module("polisyos.ir.registry.registry_fragments")
    parent = importlib.import_module("polisyos.ir.kernel.base")
    consumer = importlib.import_module("polisyos.core.registry.builder_from_fragments")
    export = "RegistryFragment"
    alias = owner.RegistryFragment
    assert consumer.RegistryFragment is alias
    adapter = consumer.TypeAdapter(consumer.RegistryFragment)
    raw = {
        "kind": "units",
        "meta": {"fragment_id": "roads.base", "namespace": "roads"},
        "payload": {"units": {}},
    }
    parsed = adapter.validate_python(raw)
    assert type(parsed) is owner.UnitsFragment and parsed.meta.fragment_id == "roads.base"
    with pytest.raises(sys.modules["pydantic"].ValidationError, match="union_tag_invalid"):
        adapter.validate_python({**raw, "kind": "unregistered"})

    root = ledger._loaded_policy_engine_root()
    analysis = ledger._IntegrityAnalysisContext()
    token = ledger._ACTIVE_INTEGRITY_ANALYSIS.set(analysis)
    try:
        observed = ledger._n5_locked_optional_imports(root, analysis)
        assert observed is not None
        capture = observed.capture
        for module in (owner, parent, consumer):
            relative = Path(module.__file__).relative_to(root)
            assert observed.retains_repository_source(module, module.__name__, relative)
        [event] = [
            item
            for item in observed.events[(consumer.__name__, owner.__name__)]
            if item.caller_code is capture.completed(consumer.__name__).code
            and export in item.requested_exports
        ]
        capture.assert_import_binding(event, provider_export=export, importer_attribute=export)
        assert capture.completed_binding(owner.__name__, export) is alias

        def route() -> tuple[str, str, str | None] | None:
            return ledger._source_module_import_route(
                root,
                consumer.__name__,
                export,
                directory_entries={},
                source_index=ledger._AuthorityImportClosureSourceIndex(
                    {}, {}, n5_recorded_optional_imports=observed
                ),
            )

        expected_route = ("symbol", owner.__name__, export)
        assert route() == expected_route
        tree = analysis.source_tree(Path(owner.__file__))
        [(_, declaration, _)] = ledger._module_scope_direct_binding_sites(tree, export)
        assert isinstance(declaration, ast.Assign)
        expected = ledger._source_type_expression_projection(
            declaration.value,
            repo_root=root,
            tree=tree,
            module=owner,
            module_name=owner.__name__,
            source_index=ledger._AuthorityImportClosureSourceIndex(
                {}, {}, n5_recorded_optional_imports=observed
            ),
        )
        assert type(expected) is ledger._SourceResolvedAnnotation
        state = expected.type_state
        assert state is not None and state.kind == "annotated"
        [profile] = state.reference
        assert profile.kind == "field_discriminator"
        assert profile.metadata_type is type(vars(alias)["__metadata__"][0])
        assert profile.values == (("discriminator", "kind"),)
        [inner] = state.arguments
        assert inner.kind == "union" and len(inner.arguments) == 14
        assert ledger._source_resolved_annotation_matches(
            alias, expected, recorded_imports=observed, selected_export=(owner.__name__, export)
        )

        source_refusal = (
            r"side-effecting direct source assignment is unresolved: .*RegistryFragment"
        )
        for provider in ("pydantic", parent.__name__):
            with monkeypatch.context() as mutation:
                mutation.delitem(observed.events, (owner.__name__, provider))
                with pytest.raises(ledger.ConfidenceLedgerError, match=source_refusal):
                    route()

        def unexpected_field(**_kwargs: object) -> object:
            pytest.fail("source proof invoked a replacement Field")

        with monkeypatch.context() as mutation:
            mutation.setattr(owner, "Field", unexpected_field)
            with pytest.raises(ledger.ConfidenceLedgerError, match=source_refusal):
                route()
        session = sys.__dict__["_polisyos_loaded_host_v1"]
        with monkeypatch.context() as mutation:
            mutation.delitem(session, "locked_native_member")
            with pytest.raises(ledger.ConfidenceLedgerError, match=source_refusal):
                route()

        selector = session["external_source_selector"]
        assert "pydantic.fields" in observed.members and "pydantic.fields" in selector._selected
        with monkeypatch.context() as mutation:
            mutation.delitem(selector._selected, "pydantic.fields")
            with pytest.raises(ledger.ConfidenceLedgerError, match=source_refusal):
                route()
            assert not ledger._source_resolved_annotation_matches(
                alias, expected, recorded_imports=observed, selected_export=(owner.__name__, export)
            )

        runtime_refusal = r"selected source type metadata differs: .*RegistryFragment"
        metadata = vars(alias)["__metadata__"][0]
        with monkeypatch.context() as mutation:
            mutation.setattr(metadata, "discriminator", "renamed")
            with pytest.raises(ledger.ConfidenceLedgerError, match=runtime_refusal):
                route()

        replacement = owner.Annotated[vars(alias)["__origin__"], owner.Field(discriminator="kind")]
        assert replacement is not alias
        assert ledger._source_resolved_annotation_matches(
            replacement, expected, recorded_imports=observed
        )
        with monkeypatch.context() as mutation:
            mutation.setattr(owner, export, replacement)
            with pytest.raises(ledger.ConfidenceLedgerError, match=runtime_refusal):
                route()
        assert route() == expected_route
        assert capture.diagnostic().phase == "collecting"
        analysis.assert_sources_unchanged()
    finally:
        ledger._ACTIVE_INTEGRITY_ANALYSIS.reset(token)


def test_native_annotated_fieldinfo_binds_full_actual_registry_metadata():
    from polisyos.ir.registry import registry_fragments

    field = vars(registry_fragments.RegistryFragment)["__metadata__"][0]
    analysis = ledger._IntegrityAnalysisContext()
    assert ledger._source_pydantic_discriminator_field_matches(field, "kind", analysis)
    analysis.assert_sources_unchanged()


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("alias", "forged"),
        ("validation_alias", "forged"),
        ("default", 7),
        ("metadata", ["forged"]),
        ("_attributes_set", {"discriminator": "kind", "alias": "forged"}),
        ("_qualifiers", {"forged"}),
        ("_complete", False),
        ("_final", True),
    ],
)
def test_native_annotated_fieldinfo_rejects_other_metadata_tampering(monkeypatch, name, value):
    from polisyos.ir.registry import registry_fragments

    field = vars(registry_fragments.RegistryFragment)["__metadata__"][0]
    monkeypatch.setattr(field, name, value)
    analysis = ledger._IntegrityAnalysisContext()
    assert not ledger._source_pydantic_discriminator_field_matches(field, "kind", analysis)
    analysis.assert_sources_unchanged()


def test_native_annotated_source_reaches_real_selected_reader(tmp_path, monkeypatch):
    source = (
        "from typing import Annotated\n"
        "from pydantic import Field\n"
        "OUTPUT = Annotated[tuple[str, int], Field(discriminator='kind')]\n"
    )
    root, module = _load_decorated_case(tmp_path, monkeypatch, source)
    expected = _native_type_expected(root, module)
    assert type(expected) is ledger._SourceResolvedAnnotation
    assert ledger._source_resolved_annotation_matches(module.OUTPUT, expected)
    assert _route(root, module, "OUTPUT") == ("symbol", module.__name__, "OUTPUT")
    consumer, closure = _immutable_tuple_consumer(root, module, monkeypatch)
    ledger._source_facade_runtime_projection(root, closure)
    assert consumer.observed() is module.OUTPUT


@pytest.mark.parametrize("mutation", ["origin", "discriminator", "alias", "metadata"])
def test_native_annotated_rejects_wrong_semantics_without_callbacks(
    tmp_path, monkeypatch, mutation
):
    from typing import Annotated

    from pydantic import Field

    source = (
        "from typing import Annotated\n"
        "from pydantic import Field\n"
        "OUTPUT = Annotated[tuple[str, int], Field(discriminator='kind')]\n"
    )
    root, module = _load_decorated_case(tmp_path, monkeypatch, source)
    expected = _native_type_expected(root, module)
    assert type(expected) is ledger._SourceResolvedAnnotation
    calls = []

    class Poison:
        def __eq__(self, other):
            calls.append("eq")
            raise AssertionError("metadata equality executed")

    if mutation == "origin":
        actual = Annotated[tuple[str, str], Field(discriminator="kind")]
    elif mutation == "discriminator":
        actual = Annotated[tuple[str, int], Field(discriminator="other")]
    else:
        actual = module.OUTPUT
        field = vars(actual)["__metadata__"][0]
        monkeypatch.setattr(field, mutation, Poison() if mutation == "alias" else [Poison()])
    assert not ledger._source_resolved_annotation_matches(actual, expected)
    assert calls == []


def test_native_annotated_projection_does_not_execute_providers(tmp_path, monkeypatch):
    import sys
    import typing

    from pydantic.fields import FieldInfo

    source = (
        "from typing import Annotated\n"
        "from pydantic import Field\n"
        "OUTPUT = Annotated[tuple[str, int], Field(discriminator='kind')]\n"
    )
    root, module = _load_decorated_case(tmp_path, monkeypatch, source)
    wrapped = typing.Annotated._getitem
    functions = (
        module.Field,
        FieldInfo.__init__,
        typing._AnnotatedAlias.__init__,
        typing._GenericAlias.__init__,
        wrapped,
        wrapped.__wrapped__,
    )
    code_ids = {id(function.__code__) for function in functions}
    observed = []

    def trace(frame, event, arg):
        if event == "call" and id(frame.f_code) in code_ids:
            observed.append(frame.f_code.co_qualname)

    previous = sys.getprofile()
    try:
        sys.setprofile(trace)
        expected = _native_type_expected(root, module)
        assert type(expected) is ledger._SourceResolvedAnnotation
        assert ledger._source_resolved_annotation_matches(module.OUTPUT, expected)
    finally:
        sys.setprofile(previous)
    assert observed == []


@pytest.mark.parametrize("provider", ["field", "alias_init"])
def test_native_annotated_rejects_poisoned_provider_without_calling_it(
    tmp_path, monkeypatch, provider
):
    import typing

    source = (
        "from typing import Annotated\n"
        "from pydantic import Field\n"
        "OUTPUT = Annotated[tuple[str, int], Field(discriminator='kind')]\n"
    )
    root, module = _load_decorated_case(tmp_path, monkeypatch, source)
    expected = _native_type_expected(root, module)
    assert type(expected) is ledger._SourceResolvedAnnotation

    def poison(*args, **kwargs):
        raise AssertionError("provider executed")

    def make_closed_poison():
        marker = "provider executed"

        def poisoned(*args, **kwargs):
            raise AssertionError(marker)

        return poisoned

    function = module.Field if provider == "field" else typing._AnnotatedAlias.__init__
    replacement = poison if provider == "field" else make_closed_poison()
    assert len(function.__closure__ or ()) == len(replacement.__closure__ or ())
    monkeypatch.setattr(function, "__code__", replacement.__code__)
    assert not ledger._source_resolved_annotation_matches(module.OUTPUT, expected)


def test_native_annotated_registry_rebound_export_refused(monkeypatch):
    from polisyos.ir.registry import registry_fragments as fragments

    root = ledger._loaded_policy_engine_root()
    original_alias = fragments.RegistryFragment
    assert (
        type(_native_type_expected(root, fragments, "RegistryFragment"))
        is ledger._SourceResolvedAnnotation
    )
    monkeypatch.setattr(fragments, "UnitsFragment", fragments.TrustFragment)
    assert fragments.RegistryFragment is original_alias
    assert (
        _native_type_expected(root, fragments, "RegistryFragment")
        is ledger._SOURCE_DERIVATION_FAILED
    )


def test_native_annotated_registry_validator_behavior_is_not_type_identity(monkeypatch):
    from polisyos.ir.registry import registry_fragments as fragments

    root = ledger._loaded_policy_engine_root()
    monkeypatch.setattr(fragments.UnitsFragment, "__pydantic_validator__", object())
    expected = _native_type_expected(root, fragments, "RegistryFragment")
    assert type(expected) is ledger._SourceResolvedAnnotation
    assert ledger._source_resolved_annotation_matches(fragments.RegistryFragment, expected)
    assert (
        ledger._native_type_metadata_provider_projection()[
            "pydantic_compiled_validator_schema_coherence"
        ]
        == "not_established"
    )


def test_native_annotated_rejects_slot_replacement_between_provider_and_read(monkeypatch):
    from pydantic.fields import FieldInfo

    from polisyos.ir.registry import registry_fragments

    field = vars(registry_fragments.RegistryFragment)["__metadata__"][0]
    original = ledger._source_pydantic_fieldinfo_provider
    callbacks = []

    def hostile(instance):
        callbacks.append("property")
        raise AssertionError("property executed")

    def change_after_provider(analysis, **kwargs):
        provider = original(analysis, **kwargs)
        assert provider is not None
        monkeypatch.setattr(FieldInfo, "alias", property(hostile))
        return provider

    monkeypatch.setattr(ledger, "_source_pydantic_fieldinfo_provider", change_after_provider)
    assert not ledger._source_pydantic_discriminator_field_matches(
        field, "kind", ledger._IntegrityAnalysisContext()
    )
    assert callbacks == []


@pytest.mark.parametrize(
    ("field", "attribute", "replacement"),
    [
        ("kind", "default", "forged"),
        ("payload", "annotation", str),
    ],
)
def test_native_annotated_registry_field_state_drift_refused(
    monkeypatch, field, attribute, replacement
):
    from polisyos.ir.registry import registry_fragments as fragments

    root = ledger._loaded_policy_engine_root()
    current = vars(fragments.UnitsFragment)["__pydantic_fields__"][field]
    monkeypatch.setattr(current, attribute, replacement)
    assert (
        _native_type_expected(root, fragments, "RegistryFragment")
        is ledger._SOURCE_DERIVATION_FAILED
    )


def test_pydantic_model_provider_refuses_rebound_name_only_class(monkeypatch):
    import pydantic
    import pydantic.main

    class Forged(pydantic.BaseModel):
        def __init__(self, **kwargs):
            raise AssertionError("must not execute")

    Forged.__module__ = "pydantic.main"
    Forged.__qualname__ = "BaseModel"
    monkeypatch.setattr(pydantic, "BaseModel", Forged)
    monkeypatch.setattr(pydantic.main, "BaseModel", Forged)
    assert not ledger._source_pydantic_model_provider_matches(
        Forged, ledger._IntegrityAnalysisContext()
    )


def test_unloaded_annotated_route_is_only_a_closure_candidate(tmp_path, monkeypatch):
    source = (
        "from __future__ import annotations\n"
        "from dataclasses import dataclass\n"
        "from typing import Annotated\n"
        "from pydantic import Field\n"
        "@dataclass(frozen=True)\nclass A:\n    value: str\n"
        "@dataclass(frozen=True)\nclass B:\n    value: int\n"
        "OUTPUT = Annotated[A | B, Field(discriminator='kind')]\n"
    )
    root, module = _load_decorated_case(tmp_path, monkeypatch, source)
    module_name = module.__name__
    monkeypatch.delitem(sys.modules, module_name)
    candidate = ledger._source_module_import_route_candidate(
        root,
        module_name,
        "OUTPUT",
        directory_entries={},
        source_index=ledger._AuthorityImportClosureSourceIndex({}, {}),
        discovery_only=True,
    )
    assert candidate.binding_basis == "source_expression"
    assert candidate.route == ("symbol", module_name, "OUTPUT")
    assert module_name not in sys.modules
    with pytest.raises(
        ledger.ConfidenceLedgerError, match="side-effecting direct source assignment"
    ):
        ledger._source_module_import_route(
            root,
            module_name,
            "OUTPUT",
            directory_entries={},
            source_index=ledger._AuthorityImportClosureSourceIndex({}, {}),
        )
    monkeypatch.setitem(sys.modules, module_name, module)
    expected = _native_type_expected(root, module)
    assert type(expected) is ledger._SourceResolvedAnnotation
    assert ledger._source_resolved_annotation_matches(module.OUTPUT, expected)
    monkeypatch.setattr(module, "A", module.B)
    assert _native_type_expected(root, module) is ledger._SOURCE_DERIVATION_FAILED


def test_source_discovery_candidates_preserve_nested_edges_without_runtime_admission(
    tmp_path, monkeypatch
):
    source = (
        "from dataclasses import dataclass\n"
        "@dataclass(slots=True)\nclass A:\n    value: int\n"
        "def build():\n    return object()\n"
        "OUTPUT = build()\n"
        "ALIAS = OUTPUT\n"
    )
    root, provider = _load_decorated_case(tmp_path, monkeypatch, source)
    provider_name = provider.__name__
    bridge = "polisyos.discovery_bridge_fixture"
    (root / "src/polisyos/discovery_bridge_fixture.py").write_text(
        f"from {provider_name} import ALIAS\n", encoding="utf-8"
    )
    monkeypatch.delitem(sys.modules, provider_name)
    index = ledger._AuthorityImportClosureSourceIndex({}, {})
    for name in ("A", "OUTPUT"):
        candidate = ledger._source_module_import_route_candidate(
            root, provider_name, name, directory_entries={}, source_index=index, discovery_only=True
        )
        assert candidate.binding_basis == "source_expression"
        assert candidate.route == ("symbol", provider_name, name)
        with pytest.raises(ledger.ConfidenceLedgerError):
            ledger._source_module_import_route(
                root, provider_name, name, directory_entries={}, source_index=index
            )
    nested = ledger._source_module_import_route_candidate(
        root, bridge, "ALIAS", directory_entries={}, source_index=index, discovery_only=True
    )
    assert nested.route == ("symbol", provider_name, "OUTPUT")
    with pytest.raises(ledger.ConfidenceLedgerError):
        ledger._source_module_import_route(
            root, bridge, "ALIAS", directory_entries={}, source_index=index
        )
    assert provider_name not in sys.modules
    assert bridge not in sys.modules


def test_source_discovery_distinguishes_overload_stubs_from_rebinding(tmp_path, monkeypatch):
    source = (
        "from typing import overload\n"
        "@overload\ndef choose(value: int) -> int: ...\n"
        "@overload\ndef choose(value: str) -> str: ...\n"
        "def choose(value): return value\n"
        "def rebound(): return 1\n"
        "def rebound(): return 2\n"
    )
    root, module = _load_decorated_case(tmp_path, monkeypatch, source)
    module_name = module.__name__
    monkeypatch.delitem(sys.modules, module_name)
    census = set()
    index = ledger._AuthorityImportClosureSourceIndex({}, {}, census)
    candidate = ledger._source_module_import_route_candidate(
        root, module_name, "choose", directory_entries={}, source_index=index, discovery_only=True
    )
    assert candidate.binding_basis == "source_expression"
    assert candidate.route == ("symbol", module_name, "choose")
    assert (module_name, "choose") in census
    # A declaration alone does not prove which function was actually installed.
    with pytest.raises(ledger.ConfidenceLedgerError, match="rebound direct source export"):
        ledger._source_module_import_route_candidate(
            root,
            module_name,
            "choose",
            directory_entries={},
            source_index=ledger._AuthorityImportClosureSourceIndex({}, {}),
        )
    # A fresh non-diagnostic index keeps genuine source rebinding fail-closed.
    with pytest.raises(ledger.ConfidenceLedgerError, match="rebound direct source export"):
        ledger._source_module_import_route_candidate(
            root,
            module_name,
            "rebound",
            directory_entries={},
            source_index=ledger._AuthorityImportClosureSourceIndex({}, {}),
            discovery_only=True,
        )


@pytest.mark.integration
def test_retained_overload_group_uses_only_the_recorded_implementation(monkeypatch):
    """Exercise the real tracing decorator and refuse lost evidence or a changed implementation."""
    host = sys.modules.get("_polisyos_early_host")
    if host is None:
        pytest.skip("requires the selected early authority launcher")
    from polisyos.core.observability import decorators

    host.handoff_if_ready()
    root = ledger._loaded_policy_engine_root()
    analysis = ledger._IntegrityAnalysisContext()
    recorded = ledger._n5_locked_optional_imports(root, analysis)
    assert recorded is not None
    name = decorators.__name__
    function = decorators.traced

    def route():
        return ledger._source_module_import_route(
            root,
            name,
            "traced",
            directory_entries={},
            source_index=ledger._AuthorityImportClosureSourceIndex(
                {}, {}, n5_recorded_optional_imports=recorded
            ),
        )

    token = ledger._ACTIVE_INTEGRITY_ANALYSIS.set(analysis)
    try:
        expected = ("symbol", name, "traced")
        assert route() == expected

        @function
        def observed(value: int) -> int:
            return value + 1

        assert observed(5) == 6
        refusal = "rebound direct source export"
        for field, replacement in (
            ("__code__", function.__code__.replace()),
            ("__name__", "unrelated"),
            ("__kwdefaults__", {**function.__kwdefaults__, "capture_args": True}),
            ("__kwdefaults__", {**function.__kwdefaults__, "kind": None}),
        ):
            with monkeypatch.context() as changed:
                changed.setattr(function, field, replacement)
                with pytest.raises(ledger.ConfidenceLedgerError, match=refusal):
                    route()
            assert route() == expected
        with monkeypatch.context() as changed:
            changed.delitem(recorded.events, (name, "typing"))
            with pytest.raises(ledger.ConfidenceLedgerError, match=refusal):
                route()
        assert route() == expected
        analysis.assert_sources_unchanged()
    finally:
        ledger._ACTIVE_INTEGRITY_ANALYSIS.reset(token)


@pytest.mark.integration
def test_retained_protocol_context_managers_bind_each_original_stub(monkeypatch):
    """Reconcile both real protocol methods, including decorator and terminal evidence."""
    host = sys.modules.get("_polisyos_early_host")
    if host is None:
        pytest.skip("requires the selected early authority launcher")
    from polisyos.core.security import db_backend

    host.handoff_if_ready()
    root = ledger._loaded_policy_engine_root()
    analysis = ledger._IntegrityAnalysisContext()
    recorded = ledger._n5_locked_optional_imports(root, analysis)
    assert recorded is not None
    name = db_backend.__name__

    def route():
        return ledger._source_module_import_route(
            root,
            name,
            "DatabaseBackend",
            directory_entries={},
            source_index=ledger._AuthorityImportClosureSourceIndex(
                {}, {}, n5_recorded_optional_imports=recorded
            ),
        )

    token = ledger._ACTIVE_INTEGRITY_ANALYSIS.set(analysis)
    try:
        expected = ("symbol", name, "DatabaseBackend")
        assert route() == expected
        methods = vars(db_backend.DatabaseBackend)
        transaction = methods["transaction"]
        scope = methods["tenant_scope"]
        refusal = "decorated direct source binding is unresolved"
        for target, field, replacement in (
            (transaction, "__wrapped__", scope.__wrapped__),
            (scope.__wrapped__, "__code__", scope.__wrapped__.__code__.replace()),
            (transaction.__wrapped__, "__defaults__", (None,)),
        ):
            with monkeypatch.context() as changed:
                changed.setattr(target, field, replacement)
                with pytest.raises(ledger.ConfidenceLedgerError, match=refusal):
                    route()
            assert route() == expected
        with monkeypatch.context() as changed:
            changed.delitem(recorded.events, (name, "contextlib"))
            with pytest.raises(ledger.ConfidenceLedgerError, match=refusal):
                route()
        assert route() == expected
        analysis.assert_sources_unchanged()
    finally:
        ledger._ACTIVE_INTEGRITY_ANALYSIS.reset(token)


@pytest.mark.integration
def test_retained_callable_alias_reconciles_input_and_optional_iterable_result(monkeypatch):
    """Verify the registry's callable expression and real secondary-index use."""
    host = sys.modules.get("_polisyos_early_host")
    if host is None:
        pytest.skip("requires the selected early authority launcher")
    from polisyos.core.registry import generic

    host.handoff_if_ready()
    root = ledger._loaded_policy_engine_root()
    analysis = ledger._IntegrityAnalysisContext()
    recorded = ledger._n5_locked_optional_imports(root, analysis)
    assert recorded is not None
    name = generic.__name__

    def route():
        return ledger._source_module_import_route(
            root,
            name,
            "Indexer",
            directory_entries={},
            source_index=ledger._AuthorityImportClosureSourceIndex(
                {}, {}, n5_recorded_optional_imports=recorded
            ),
        )

    token = ledger._ACTIVE_INTEGRITY_ANALYSIS.set(analysis)
    try:
        expected = ("symbol", name, "Indexer")
        assert route() == expected
        registry = generic.GenericRegistry(
            key_fn=str,
            indexers={"labels": lambda value: ["even", "positive"] if value == 2 else None},
        )
        registry.register(2)
        registry.register(3)
        assert registry.find("labels", "even") == [2]
        metadata = ledger._native_type_metadata_provider()
        assert metadata is not None
        iterable = generic.Iterable[generic.IndexKey]
        [starred] = iterable
        shape = ledger._SourceTypeState(
            "builtin_generic",
            generic.Iterable,
            (ledger._SourceTypeState("typevar", generic.IndexKey),),
        )
        assert ledger._source_type_state_matches(
            iterable, shape, metadata, recorded_imports=recorded
        )
        assert not ledger._source_type_state_matches(
            starred, shape, metadata, recorded_imports=recorded
        )
        variants = (
            generic.Callable[
                [generic.K], generic.IndexKey | generic.Iterable[generic.IndexKey] | None
            ],
            generic.Callable[[generic.T], generic.IndexKey | generic.Iterable[generic.K] | None],
            generic.Callable[[generic.T], generic.IndexKey | generic.Iterable[generic.IndexKey]],
            generic.Callable[
                [generic.T], generic.IndexKey | generic.Iterable[generic.IndexKey] | None
            ],
        )
        for replacement in variants:
            assert replacement is not generic.Indexer
            with monkeypatch.context() as changed:
                changed.setattr(generic, "Indexer", replacement)
                with pytest.raises(ledger.ConfidenceLedgerError):
                    route()
            assert route() == expected
        with monkeypatch.context() as changed:
            changed.delitem(recorded.events, (name, "collections.abc"))
            with pytest.raises(ledger.ConfidenceLedgerError):
                route()
        assert route() == expected
        analysis.assert_sources_unchanged()
    finally:
        ledger._ACTIVE_INTEGRITY_ANALYSIS.reset(token)


@pytest.mark.integration
def test_retained_frozen_slotted_registry_snapshot_binds_key_and_value(monkeypatch):
    """Read the real snapshot and require both its recorded TypeVars in order."""
    host = sys.modules.get("_polisyos_early_host")
    if host is None:
        pytest.skip("requires the selected early authority launcher")
    from polisyos.core.registry import generic

    host.handoff_if_ready()
    root = ledger._loaded_policy_engine_root()
    analysis = ledger._IntegrityAnalysisContext()
    recorded = ledger._n5_locked_optional_imports(root, analysis)
    assert recorded is not None
    module_name = generic.__name__
    name = "GenericRegistrySnapshot"

    def route():
        return ledger._source_module_import_route(
            root,
            module_name,
            name,
            directory_entries={},
            source_index=ledger._AuthorityImportClosureSourceIndex(
                {}, {}, n5_recorded_optional_imports=recorded
            ),
        )

    token = ledger._ACTIVE_INTEGRITY_ANALYSIS.set(analysis)
    try:
        expected = ("symbol", module_name, name)
        assert route() == expected
        registry = generic.GenericRegistry(key_fn=lambda item: item[0])
        registry.register(("station", 7))
        snapshot = registry.snapshot()
        assert type(snapshot) is generic.GenericRegistrySnapshot
        assert snapshot.as_dict() == {"station": ("station", 7)}
        with pytest.raises(FrozenInstanceError):
            snapshot.keys = ()
        assert not hasattr(snapshot, "__dict__")
        refusal = "decorated direct source binding is unresolved"
        setter = vars(type(snapshot))["__setattr__"]
        original = setter.__closure__[setter.__code__.co_freevars.index("cls")].cell_contents
        assert original is not type(snapshot)
        with monkeypatch.context() as changed:
            changed.setattr(original, "__parameters__", (generic.T, generic.K))
            with pytest.raises(ledger.ConfidenceLedgerError, match=refusal):
                route()
        with monkeypatch.context() as changed:
            changed.setattr(type(snapshot), "__parameters__", (generic.T, generic.K))
            with pytest.raises(ledger.ConfidenceLedgerError, match=refusal):
                route()
        with monkeypatch.context() as changed:
            changed.delitem(recorded.events, (module_name, "collections.abc"))
            with pytest.raises(ledger.ConfidenceLedgerError, match=refusal):
                route()
        assert route() == expected
        analysis.assert_sources_unchanged()
    finally:
        ledger._ACTIVE_INTEGRITY_ANALYSIS.reset(token)


def _write_locked_facade_sources(tmp_path):
    root = tmp_path / "policy-engine"
    module_name = "polisyos.locked_fixture"
    package = root / "src/polisyos/locked_fixture"
    package.mkdir(parents=True)
    (package.parent / "locked_fixture_owner.py").write_text(
        "def Owner(): ...\ndef Other(): ...\n", encoding="utf-8"
    )
    source = (
        "import importlib as loader\n"
        "import threading as locks\n"
        "ROUTES = {'Export': ('polisyos.locked_fixture_owner', 'Owner'),\n"
        "          'Other': ('polisyos.locked_fixture_owner', 'Other')}\n"
        "CACHE = {}\n"
        "LOCK = locks.RLock()\n"
        "def resolve(key):\n"
        "    with LOCK:\n"
        "        hits = CACHE.get(key)\n"
        "        if hits is not None:\n"
        "            return hits\n"
        "        module_path, member = ROUTES[key]\n"
        "        provider = loader.import_module(module_path)\n"
        "        answer = getattr(provider, member)\n"
        "        CACHE[key] = answer\n"
        "        return answer\n"
        "def __getattr__(alias):\n"
        "    if alias in ROUTES:\n"
        "        return resolve(alias)\n"
        "    raise AttributeError(alias)\n"
    )
    source_path = package / "__init__.py"
    source_path.write_text(source, encoding="utf-8")
    return root, module_name, source_path, source


@pytest.mark.parametrize(
    ("before", "after"),
    [
        ("def __getattr__(alias):", "async def __getattr__(alias):"),
        ("def __getattr__(alias):", "def __getattr__():"),
        ("def __getattr__(alias):", "def __getattr__(alias=None):"),
        ("if hits is not None:", "if hits is None:"),
        ("return hits", "return other_value"),
        ("module_path, member = ROUTES[key]", "module_path, member = ROUTES['Other']"),
        ("return resolve(alias)", "return resolve('Other')"),
        ("import importlib as loader", "from . import loader"),
        ("import threading as locks", "from . import locks"),
        ("CACHE = {}", "CACHE = {'Export': 'forged'}"),
        ("CACHE = {}", "CACHE = {}\nCACHE['Export'] = 'forged'"),
        ("LOCK = locks.RLock()", "LOCK = locks.Lock()"),
        ("'polisyos.locked_fixture_owner', 'Owner'", "'polisyos.locked_fixture_owner'"),
    ],
)
def test_source_discovery_rejects_changed_locked_facade_route(tmp_path, before, after):
    root, module_name, source_path, source = _write_locked_facade_sources(tmp_path)
    index = ledger._AuthorityImportClosureSourceIndex({}, {})

    def discover():
        return ledger._source_module_import_route_candidate(
            root,
            module_name,
            "Export",
            directory_entries={},
            source_index=index,
            discovery_only=True,
        )

    initial = discover()
    assert initial.route == ("symbol", "polisyos.locked_fixture_owner", "Owner")
    assert initial.package_initializer_effect_unknown
    assert source.count(before) == 1
    source_path.write_text(source.replace(before, after), encoding="utf-8")
    with pytest.raises(ledger.ConfidenceLedgerError, match="repository re-export binding"):
        discover()


def test_source_discovery_locked_facade_is_candidate_only(tmp_path):
    root, module_name, _, _ = _write_locked_facade_sources(tmp_path)
    index = ledger._AuthorityImportClosureSourceIndex({}, {})
    directory_entries = {}
    candidate = ledger._source_module_import_route_candidate(
        root,
        module_name,
        "Export",
        directory_entries=directory_entries,
        source_index=index,
        discovery_only=True,
    )
    assert candidate.route == ("symbol", "polisyos.locked_fixture_owner", "Owner")
    assert candidate.package_initializer_effect_unknown
    with pytest.raises(
        ledger.ConfidenceLedgerError, match="initializer namespace effect is unresolved"
    ):
        ledger._source_module_import_route(
            root, module_name, "Export", directory_entries=directory_entries, source_index=index
        )
    with pytest.raises(ledger.ConfidenceLedgerError, match="missing repository re-export binding"):
        ledger._source_module_import_route_candidate(
            root,
            module_name,
            "Unknown",
            directory_entries=directory_entries,
            source_index=index,
            discovery_only=True,
        )
    assert module_name not in sys.modules


def test_source_discovery_finds_locked_foundry_owners():
    root = ledger._loaded_policy_engine_root()
    index = ledger._AuthorityImportClosureSourceIndex({}, {}, source_closure_candidate=True)
    expected = {
        "compile": "polisyos.foundry.api",
        "compile_program": "polisyos.foundry.api",
        "execute": "polisyos.foundry.api",
        "read_legal_correspondence_result": "polisyos.foundry.validation.legal_correspondence",
        "validate_mechanism_params": "polisyos.foundry.contracts.specs",
        "SocialWeightProvenance": "polisyos.foundry.welfare.social_weight_provenance",
    }
    for export_name, owner in expected.items():
        candidate = ledger._source_module_import_route_candidate(
            root,
            "polisyos.foundry",
            export_name,
            directory_entries={},
            source_index=index,
            discovery_only=True,
        )
        assert candidate.route == ("symbol", owner, export_name)
        assert candidate.package_initializer_effect_unknown


def test_source_discovery_refuses_changed_locked_module_class(tmp_path):
    root, module_name, source_path, source = _write_locked_facade_sources(tmp_path)
    source += (
        "import sys\n"
        "import types\n"
        "class Facade(types.ModuleType):\n"
        "    def __getattribute__(self, name):\n"
        "        rows = types.ModuleType.__getattribute__(self, 'ROUTES')\n"
        "        if name in rows:\n"
        "            namespace = types.ModuleType.__getattribute__(self, '__dict__')\n"
        "            current = namespace.get(name)\n"
        "            if current is None:\n"
        "                return resolve(name)\n"
        "        return types.ModuleType.__getattribute__(self, name)\n"
        "sys.modules[__name__].__class__ = Facade\n"
    )
    source_path.write_text(source, encoding="utf-8")
    index = ledger._AuthorityImportClosureSourceIndex({}, {}, source_closure_candidate=True)

    def discover():
        return ledger._source_module_import_route_candidate(
            root,
            module_name,
            "Export",
            directory_entries={},
            source_index=index,
            discovery_only=True,
        )

    assert discover().route == ("symbol", "polisyos.locked_fixture_owner", "Owner")
    assert discover().package_initializer_effect_unknown
    with pytest.raises(ledger.ConfidenceLedgerError, match="unsupported source facade map"):
        ledger._source_module_import_route(
            root, module_name, "Export", directory_entries={}, source_index=index
        )
    source_path.write_text(source.replace("return resolve(name)", "return resolve('Other')"))
    with pytest.raises(ledger.ConfidenceLedgerError, match="unsupported source facade map"):
        discover()


def test_actual_optional_observability_class_uses_source_owned_provider():
    from polisyos.core import observability
    from polisyos.core.observability import metrics, metrics_parts

    assert observability.MetricsRegistry is metrics.MetricsRegistry is metrics_parts.MetricsRegistry
    assert _route(ledger._loaded_policy_engine_root(), observability, "MetricsRegistry") == (
        "symbol",
        metrics_parts.__name__,
        "MetricsRegistry",
    )


@pytest.fixture
def optional_class_case(tmp_path, monkeypatch):
    root, _unused = _load_decorated_case(tmp_path, monkeypatch, _SOURCE)
    base = _load_fixture_module(
        root, monkeypatch, "polisyos.optional_class_base", "class Base:\n    pass\n"
    )
    provider = _load_fixture_module(
        root,
        monkeypatch,
        "polisyos.optional_class_provider",
        "from polisyos.optional_class_base import Base\n"
        "class Selected(Base):\n    def value(self): return 7\n",
    )
    facade = _load_fixture_module(
        root,
        monkeypatch,
        "polisyos.optional_class_facade",
        "try:\n    from polisyos.optional_class_provider import Selected\n"
        "except ModuleNotFoundError:\n    class Selected:\n        pass\n",
    )
    return root, base, provider, facade


def test_optional_class_route_binds_source_owned_class(optional_class_case):
    root, _base, provider, facade = optional_class_case
    assert facade.Selected is provider.Selected
    assert _route(root, facade, "Selected") == ("symbol", provider.__name__, "Selected")


@pytest.mark.parametrize("mutation", ["facade", "counterfeit", "base", "method"])
def test_optional_class_route_rejects_foreign_or_drifted_binding(
    optional_class_case, monkeypatch, mutation
):
    root, base, provider, facade = optional_class_case
    assert _route(root, facade, "Selected") == ("symbol", provider.__name__, "Selected")
    if mutation == "facade":
        monkeypatch.setattr(facade, "Selected", type("Selected", (), {}))
    elif mutation == "counterfeit":
        forged = type(
            "Selected", (base.Base,), {"__module__": provider.__name__, "value": lambda self: 7}
        )
        monkeypatch.setattr(provider, "Selected", forged)
        monkeypatch.setattr(facade, "Selected", forged)
    elif mutation == "base":
        monkeypatch.setattr(base, "Base", type("Base", (), {}))
    else:
        monkeypatch.setattr(provider.Selected, "value", lambda self: 7)
    with pytest.raises(ledger.ConfidenceLedgerError, match="unsupported direct source binding"):
        _route(root, facade, "Selected")


def test_optional_class_route_refuses_local_fallback(tmp_path, monkeypatch):
    root, _unused = _load_decorated_case(tmp_path, monkeypatch, _SOURCE)
    facade = _load_fixture_module(
        root,
        monkeypatch,
        "polisyos.optional_class_fallback",
        "try:\n    from polisyos.optional_class_absent import Selected\n"
        "except ModuleNotFoundError:\n    class Selected:\n        pass\n",
    )
    with pytest.raises(ledger.ConfidenceLedgerError, match="unsupported direct source binding"):
        _route(root, facade, "Selected")


def test_optional_class_route_rejects_hostile_provider_spec_without_callbacks(
    optional_class_case, monkeypatch
):
    root, _base, provider, facade = optional_class_case
    calls = []

    class HostileSpec:
        loader = provider.__spec__.loader

        @property
        def origin(self):
            calls.append("origin")
            raise AssertionError("provider metadata executed")

    monkeypatch.setattr(provider, "__spec__", HostileSpec())
    with pytest.raises(ledger.ConfidenceLedgerError, match="unsupported direct source binding"):
        _route(root, facade, "Selected")
    assert calls == []


def test_optional_class_route_rejects_unrelated_extra_class_state(optional_class_case, monkeypatch):
    root, _base, provider, facade = optional_class_case
    monkeypatch.setattr(provider.Selected, "surprise", object(), raising=False)
    with pytest.raises(ledger.ConfidenceLedgerError, match="unsupported direct source binding"):
        _route(root, facade, "Selected")


def test_actual_optional_class_reference_refuses_wrong_singleton_type(monkeypatch):
    from polisyos.core import observability
    from polisyos.core.observability import metrics_parts

    root = ledger._loaded_policy_engine_root()
    owner = metrics_parts.MetricsRegistry
    monkeypatch.setattr(owner, "_instance", object.__new__(owner), raising=False)
    assert _route(root, observability, "MetricsRegistry") == (
        "symbol",
        metrics_parts.__name__,
        "MetricsRegistry",
    )
    for invalid in (object(), ledger._NO_EXECUTION_BINDING):
        monkeypatch.setattr(owner, "_instance", invalid)
        with pytest.raises(ledger.ConfidenceLedgerError, match="unsupported direct source binding"):
            _route(root, observability, "MetricsRegistry")


def test_optional_class_nested_cls_write_does_not_authorize_extra_state(tmp_path, monkeypatch):
    root, _unused = _load_decorated_case(tmp_path, monkeypatch, _SOURCE)
    _load_fixture_module(
        root,
        monkeypatch,
        "polisyos.optional_nested_base",
        "class Base:\n    extra: object = None\n    def never(self):\n"
        "        def nested(cls): cls.extra = None\n        return nested\n",
    )
    provider = _load_fixture_module(
        root,
        monkeypatch,
        "polisyos.optional_nested_provider",
        "from polisyos.optional_nested_base import Base\n"
        "class Selected(Base):\n    def value(self): return 7\n",
    )
    facade = _load_fixture_module(
        root,
        monkeypatch,
        "polisyos.optional_nested_facade",
        "try:\n    from polisyos.optional_nested_provider import Selected\n"
        "except ModuleNotFoundError:\n    class Selected: pass\n",
    )
    assert _route(root, facade, "Selected") == ("symbol", provider.__name__, "Selected")
    monkeypatch.setattr(provider.Selected, "extra", None, raising=False)
    with pytest.raises(ledger.ConfidenceLedgerError, match="unsupported direct source binding"):
        _route(root, facade, "Selected")


def test_stock_prompt_sanitizer_factory_preserves_rules_and_private_maps(monkeypatch):
    """Exercise the configured Scientist consumer without making a provider request."""
    from polisyos.core import llm
    from polisyos.core.llm import sanitization
    from polisyos.scientist.orchestration.llm import factory

    monkeypatch.delenv("POLISYOS_LLM_SIMULATION_MODE", raising=False)
    client = factory.create_traced_gateway_client(
        model_name="profile-fixture",
        config=factory.GatewayLLMConfig(
            base_url="http://127.0.0.1:1/v1",
            api_key="fixture",
            cache_maxsize=0,
        ),
    )
    assert client is not None
    sanitizer = client._prompt_sanitizer
    assert type(sanitizer) is llm.PromptSanitizer is sanitization.PromptSanitizer
    original = "Contact policy.fixture@example.org"
    redacted = client._build_prompt_text(original)
    assert "policy.fixture@example.org" not in redacted and "[POLISYOS_SECRET_" in redacted
    assert client._build_prompt_text(original) == redacted
    assert sanitizer.restore_text(redacted) == original

    other = sanitization.PromptSanitizer()
    all_fields = fields(other)
    assert other.rules is sanitizer.rules is all_fields[1].default is sanitization._DEFAULT_RULES
    for field_value in all_fields[2:]:
        assert field_value.default_factory is dict
        mapping = getattr(other, field_value.name)
        assert type(mapping) is dict and not mapping
        assert mapping is not getattr(sanitizer, field_value.name)
    rule = sanitization.SanitizationRule("catalog_reference", re.compile(r"(\d{4})"))
    custom = sanitization.PromptSanitizer("TEST", (rule,))
    assert custom.finding_kinds_in_text("reference 1234") == ["catalog_reference"]
    assert custom.restore_text(custom.sanitize_text("reference 1234")) == "reference 1234"


@pytest.mark.integration
def test_retained_prompt_sanitizer_uses_held_stock_regex_rules(monkeypatch):
    """Validate the selected source and refuse same-value or wrong-owner replacements."""
    host = sys.modules.get("_polisyos_early_host")
    if host is None:
        pytest.skip("requires the selected early authority launcher")
    from polisyos import core
    from polisyos.core import llm
    from polisyos.core.llm import sanitization
    from polisyos.scientist.orchestration.llm import factory

    host.handoff_if_ready()
    root = ledger._loaded_policy_engine_root()
    analysis = ledger._IntegrityAnalysisContext()
    token = ledger._ACTIVE_INTEGRITY_ANALYSIS.set(analysis)
    try:
        observed = ledger._n5_locked_optional_imports(root, analysis)
        assert observed is not None
        capture = observed.capture
        selected = sanitization.PromptSanitizer
        export = "PromptSanitizer"
        assert core.PromptSanitizer is llm.PromptSanitizer is factory.PromptSanitizer is selected
        assert capture.completed_binding(sanitization.__name__, export) is selected
        retained_rules = capture.completed_binding(sanitization.__name__, "_DEFAULT_RULES")
        assert retained_rules is sanitization._DEFAULT_RULES is selected().rules
        assert len(retained_rules) == 6
        for consumer in (llm, factory):
            [event] = [
                edge
                for edge in observed.events[(consumer.__name__, sanitization.__name__)]
                if edge.caller_code is capture.completed(consumer.__name__).code
                and export in edge.requested_exports
            ]
            capture.assert_import_binding(event, importer_attribute=export, provider_export=export)
            closure = tuple(
                (module.__name__, Path(module.__file__).relative_to(root).as_posix())
                for module in (consumer, sanitization)
            )
            references = []
            ledger._source_facade_runtime_projection(
                root,
                closure,
                runtime_binding_references=references,
                n5_recorded_optional_imports=observed,
            )
            assert any(
                row[1] == export and row[4] is sanitization and row[6] is selected
                for row in references
            ), consumer.__name__

        def route() -> tuple[str, str, str | None] | None:
            return ledger._source_module_import_route(
                root,
                sanitization.__name__,
                export,
                directory_entries={},
                source_index=ledger._AuthorityImportClosureSourceIndex(
                    {},
                    {},
                    n5_recorded_optional_imports=observed,
                ),
            )

        def refuse() -> None:
            with pytest.raises(ledger.ConfidenceLedgerError) as refusal:
                route()
            assert refusal.value.detail == (
                f"decorated direct source binding is unresolved: {sanitization.__name__}.{export}"
            )

        assert route() == ("symbol", sanitization.__name__, export)
        for provider in (re, sys.modules["dataclasses"]):
            edge_key = (sanitization.__name__, provider.__name__)
            [edge] = observed.events[edge_key]
            assert edge.provider is provider
            assert edge.caller_code is capture.completed(sanitization.__name__).code
            with monkeypatch.context() as mutation:
                mutation.delitem(observed.events, edge_key)
                refuse()

        class UnexpectedAnnotation:
            def __ne__(self, _other):
                pytest.fail("source verification compared a non-native field annotation")

        def unexpected_class_builder(*_args, **_kwargs):
            pytest.fail(
                "source verification invoked the selected module's replacement class builder"
            )

        with monkeypatch.context() as mutation:
            mutation.setattr(fields(selected)[1], "type", UnexpectedAnnotation())
            refuse()
        with monkeypatch.context() as mutation:
            mutation.setitem(
                vars(sanitization),
                "__builtins__",
                {**vars(builtins), "__build_class__": unexpected_class_builder},
            )
            refuse()

        replacement = tuple(rule for rule in retained_rules)
        assert replacement == retained_rules and replacement is not retained_rules
        initial = selected.__init__
        assert initial.__defaults__[-1] is retained_rules
        with monkeypatch.context() as mutation:
            mutation.setattr(initial, "__defaults__", (*initial.__defaults__[:-1], replacement))
            refuse()
            mutation.setattr(selected, "rules", replacement)
            mutation.setattr(fields(selected)[1], "default", replacement)
            mutation.setattr(sanitization, "_DEFAULT_RULES", replacement)
            assert selected().rules is replacement
            refuse()

        stock_row = retained_rules[0]
        stock_pattern = stock_row.pattern
        object.__setattr__(stock_row, "pattern", re.compile(r"(sample)"))
        try:
            refuse()
        finally:
            object.__setattr__(stock_row, "pattern", stock_pattern)

        def non_native_compile(*_args, **_kwargs):
            pytest.fail("source verification invoked the rebound live compiler")

        with monkeypatch.context() as mutation:
            mutation.setattr(re, "compile", non_native_compile)
            refuse()

        assert route() == ("symbol", sanitization.__name__, export)
        assert selected().rules is retained_rules and capture.diagnostic().phase == "collecting"
        analysis.assert_sources_unchanged()
    finally:
        ledger._ACTIVE_INTEGRITY_ANALYSIS.reset(token)
