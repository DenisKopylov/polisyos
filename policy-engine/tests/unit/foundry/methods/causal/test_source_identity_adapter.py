"""Verify canonical source identity adapters fail closed on origin drift."""

from __future__ import annotations

import hashlib
import sys
from importlib.machinery import ModuleSpec
from pathlib import Path
from types import ModuleType, SimpleNamespace

import pytest

from polisyos.foundry.methods.causal._source_identity import (
    SourceIdentityError,
    canonical_source_path,
    read_loaded_callable_source,
    read_loaded_module_source,
    read_source_file,
    source_identity_helper_sha256,
)


def test_loaded_module_identity_binds_exact_source_bytes() -> None:
    module = sys.modules[__name__]
    identity = read_loaded_module_source(module)

    assert identity.module_name == __name__
    assert identity.canonical_path == Path(__file__).resolve().as_posix()
    assert identity.source_bytes == Path(__file__).read_bytes()
    assert identity.source_sha256 == hashlib.sha256(identity.source_bytes).hexdigest()
    assert identity.helper_source_sha256 == source_identity_helper_sha256()


def test_loaded_callable_identity_rejects_code_from_another_file() -> None:
    helper_module = sys.modules[read_loaded_module_source(sys.modules[__name__]).module_name]
    helper_file = Path(
        sys.modules["polisyos.foundry.methods.causal._source_identity"].__file__
    ).resolve()
    unrelated = SimpleNamespace(
        __module__=__name__,
        __code__=SimpleNamespace(co_filename=str(helper_file)),
    )

    assert helper_module is sys.modules[__name__]
    with pytest.raises(SourceIdentityError, match="loaded_source_callable_origin_mismatch"):
        read_loaded_callable_source(unrelated)


def test_loaded_module_identity_rejects_disagreeing_import_origin() -> None:
    module = ModuleType("source_identity_fixture")
    module.__file__ = str(Path(__file__).resolve())
    helper_path = Path(
        sys.modules["polisyos.foundry.methods.causal._source_identity"].__file__
    ).resolve()
    module.__spec__ = ModuleSpec(module.__name__, loader=None, origin=str(helper_path))

    with pytest.raises(SourceIdentityError, match="loaded_source_module_origin_mismatch"):
        read_loaded_module_source(module)


def test_source_paths_are_confined_and_read_from_exact_files(tmp_path: Path) -> None:
    source = tmp_path / "module.py"
    source.write_bytes(b"source")

    assert read_source_file(source) == b"source"
    assert canonical_source_path(tmp_path, "module.py") == source.resolve().as_posix()
    with pytest.raises(SourceIdentityError, match="source_relative_path_invalid"):
        canonical_source_path(tmp_path, "../outside.py")
