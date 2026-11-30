"""Real source/forged-code controls for the public descriptive source observer."""

from __future__ import annotations

import hashlib
import importlib.util
import sys
from functools import partial
from pathlib import Path
from types import FunctionType

import pytest

from polisyos.core.components import describe_callable_source
from polisyos.core.components._provider_origin import _callable_source


def test_public_callable_source_observer_reconciles_actual_code_and_refuses_same_file_forgery(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    path = tmp_path / "fixture_callable_source.py"
    path.write_text(
        "def sample():\n    raise AssertionError('must not execute')\n", encoding="utf-8"
    )
    module_name = "fixture_callable_source"
    spec = importlib.util.spec_from_file_location(module_name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, module_name, module)
    spec.loader.exec_module(module)
    actual = module.sample
    observed = describe_callable_source(actual, expected_module=module_name)
    assert observed == {
        "basis": "recomputed",
        "module": module_name,
        "qualname": "sample",
        "module_sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
    }
    assert describe_callable_source(actual, expected_module="other_module") == {
        "basis": "not_established"
    }
    forged_module_code = compile("def sample():\n    return 'forged'\n", str(path), "exec")
    forged_function_code = next(
        code for code in forged_module_code.co_consts if hasattr(code, "co_code")
    )
    forged = FunctionType(forged_function_code, module.__dict__)
    assert forged.__module__ == actual.__module__
    assert forged.__code__.co_filename == actual.__code__.co_filename
    assert describe_callable_source(forged, expected_module=module_name) == {
        "basis": "not_established"
    }
    # Keep the original callable; change only the actual source on disk.
    path.write_text("def sample():\n    return 'changed on disk'\n", encoding="utf-8")
    assert describe_callable_source(actual, expected_module=module_name) == {
        "basis": "not_established"
    }


@pytest.mark.parametrize("value", [len, object(), None])
def test_callable_source_observer_does_not_invent_unsupported_origin(value: object) -> None:
    assert describe_callable_source(value, expected_module="builtins") == {
        "basis": "not_established"
    }


def test_passive_callable_source_observes_live_closure_method_and_partial(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    path = tmp_path / "fixture_native_callables.py"
    path.write_text(
        "def bind(label):\n"
        "    def get_label():\n"
        "        return label\n"
        "    return get_label\n"
        "class Report:\n"
        "    def title(self):\n"
        "        raise AssertionError('must not execute')\n",
        encoding="utf-8",
    )
    spec = importlib.util.spec_from_file_location(path.stem, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, path.stem, module)
    spec.loader.exec_module(module)

    direct = module.bind("budget")
    assert direct.__code__.co_freevars == ("label",)
    for function in (direct, module.Report().title, partial(direct)):
        assert _callable_source(function) == (module, path.resolve())
    assert describe_callable_source(direct, expected_module=path.stem) == {
        "basis": "recomputed",
        "module": path.stem,
        "qualname": "bind.<locals>.get_label",
        "module_sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
    }
    assert describe_callable_source(direct, expected_module="other_provider") == {
        "basis": "not_established"
    }
    source = path.read_text(encoding="utf-8")
    path.write_text(source.replace("return label", "return label.upper()"), encoding="utf-8")
    assert describe_callable_source(direct, expected_module=path.stem) == {
        "basis": "not_established"
    }
