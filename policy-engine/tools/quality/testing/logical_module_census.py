"""Enumerate source module identities for package-level test ratchets."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True, slots=True)
class SourceModule:
    """A source module and its path-independent logical identity."""

    identity: str
    relative_module_path: Path
    source_path: Path


def iter_source_modules(
    source_root: Path,
    *,
    module_prefix: str,
    rehomed_source_module_identities: Sequence[str] = (),
) -> list[SourceModule]:
    """Return ordinary Python modules plus explicitly rehomed package modules.

    Args:
        source_root: Package source directory covered by the ratchet.
        module_prefix: Fully qualified module prefix for ``source_root``.
        rehomed_source_module_identities: Fully qualified identities whose
            implementations now live in same-name package initializers.

    Returns:
        Modules sorted by fully qualified identity. Package initializers are
        included only when their identities are declared as rehomed modules.

    Raises:
        ValueError: If a declaration is malformed, missing, ambiguous, or
            duplicates another source module identity.
    """
    _validate_prefix(module_prefix)
    if not source_root.exists():
        if rehomed_source_module_identities:
            raise ValueError(f"Missing source root for rehomed modules: {source_root}")
        return []

    if isinstance(rehomed_source_module_identities, str) or any(
        type(identity) is not str or not identity.strip()
        for identity in rehomed_source_module_identities
    ):
        raise ValueError("Rehomed source module identities must be non-empty strings")

    modules_by_identity: dict[str, SourceModule] = {}
    for source_path in sorted(source_root.rglob("*.py")):
        if source_path.name == "__init__.py" or "__pycache__" in source_path.parts:
            continue
        relative_module_path = source_path.relative_to(source_root).with_suffix("")
        _validate_module_path(relative_module_path, source_path)
        identity = _module_identity(module_prefix, relative_module_path)
        modules_by_identity[identity] = SourceModule(
            identity=identity,
            relative_module_path=relative_module_path,
            source_path=source_path,
        )

    declared_identities = tuple(rehomed_source_module_identities)
    if len(set(declared_identities)) != len(declared_identities):
        raise ValueError("Duplicate rehomed source module identity declaration")

    for identity in declared_identities:
        relative_module_path = _relative_module_path(identity, module_prefix)
        package_initializer = source_root / relative_module_path / "__init__.py"
        module_file = source_root / relative_module_path.with_suffix(".py")
        initializer_exists = package_initializer.is_file()
        module_file_exists = module_file.is_file()

        if initializer_exists and module_file_exists:
            raise ValueError(
                f"Ambiguous source module identity {identity}: both {module_file} "
                f"and {package_initializer} exist"
            )
        if not initializer_exists:
            if module_file_exists:
                raise ValueError(
                    f"Rehomed source module identity {identity} still resolves to "
                    f"a module file: {module_file}"
                )
            raise ValueError(
                f"Missing package initializer for rehomed source module "
                f"{identity}: {package_initializer}"
            )
        if identity in modules_by_identity:
            raise ValueError(f"Duplicate source module identity: {identity}")

        modules_by_identity[identity] = SourceModule(
            identity=identity,
            relative_module_path=relative_module_path,
            source_path=package_initializer,
        )

    return sorted(modules_by_identity.values(), key=lambda module: module.identity)


def _validate_prefix(module_prefix: str) -> None:
    if not module_prefix or any(not part.isidentifier() for part in module_prefix.split(".")):
        raise ValueError(f"Invalid source module prefix: {module_prefix!r}")


def _relative_module_path(identity: str, module_prefix: str) -> Path:
    prefix = f"{module_prefix}."
    if not identity.startswith(prefix):
        raise ValueError(f"Rehomed source module identity {identity!r} must start with {prefix!r}")
    suffix = identity.removeprefix(prefix)
    parts = suffix.split(".")
    if not suffix or any(not part.isidentifier() for part in parts):
        raise ValueError(f"Invalid rehomed source module identity: {identity!r}")
    return Path(*parts)


def _module_identity(module_prefix: str, relative_module_path: Path) -> str:
    return f"{module_prefix}.{'.'.join(relative_module_path.parts)}"


def _validate_module_path(relative_module_path: Path, source_path: Path) -> None:
    if any(not part.isidentifier() for part in relative_module_path.parts):
        raise ValueError(f"Source path cannot form a Python module identity: {source_path}")
