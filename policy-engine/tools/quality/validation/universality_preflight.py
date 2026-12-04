"""Fail-closed environment preflight for GY-N10 proof execution."""

from __future__ import annotations

import sys
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from tools.quality.validation.checkout_guard import assert_current_checkout

if TYPE_CHECKING:
    from collections.abc import Iterator

    from polisyos.runtime.quality.credal_reference import GroundingBackendAvailability
    from polisyos.runtime.quality.installed_depth_owner import (
        InstalledDepthOwnerInput,
        VerifiedInstalledDepthOwner,
    )
    from polisyos.runtime.quality.world_model_record import WorldModelRecord

__all__ = [
    "CgSubstrateUnavailableError",
    "WrongInterpreterResolvedError",
    "assert_repository_interpreter",
    "assert_universality_preflight",
    "installed_universality_history",
    "installed_universality_owner",
    "installed_universality_world_model",
    "resolve_universality_owner_root",
]


@dataclass(slots=True)
class _InstalledUniversalityScope:
    verified: VerifiedInstalledDepthOwner
    workspace_root: Path
    composed_world: WorldModelRecord | None = None


_INSTALLED_OWNER: ContextVar[_InstalledUniversalityScope | None] = ContextVar(
    "installed_universality_owner",
    default=None,
)


class CgSubstrateUnavailableError(RuntimeError):
    """Raised when an owner-required causal-grounding backend is unavailable."""


class WrongInterpreterResolvedError(RuntimeError):
    """Raised when proof execution does not use the repository virtual environment."""


def assert_repository_interpreter(repo_root: Path) -> Path:
    """Require proof execution to use the repository virtual environment.

    The environment prefix is authoritative because the repository ``.venv``
    may be a symlink whose interpreter binary resolves to the base Python
    executable.

    Args:
        repo_root: Policy Engine checkout root expected to own proof execution.

    Returns:
        The resolved repository virtual-environment prefix.

    Raises:
        WrongInterpreterResolvedError: If either runtime prefix differs from
            the repository virtual environment or the observed prefix is the
            base interpreter prefix.
    """

    expected_prefix = (repo_root / ".venv").resolve()
    observed_prefix = Path(sys.prefix).resolve()
    observed_exec_prefix = Path(sys.exec_prefix).resolve()
    base_prefix = Path(sys.base_prefix).resolve()
    if (
        observed_prefix != expected_prefix
        or observed_exec_prefix != expected_prefix
        or observed_prefix == base_prefix
    ):
        raise WrongInterpreterResolvedError(
            "wrong_interpreter_resolved:"
            f"observed_prefix={observed_prefix};"
            f"observed_exec_prefix={observed_exec_prefix};"
            f"expected_prefix={expected_prefix};"
            f"sys_executable={sys.executable};"
            f"base_prefix={base_prefix}"
        )
    return observed_prefix


def assert_universality_preflight(
    repo_root: Path,
) -> tuple[Path, GroundingBackendAvailability]:
    """Require the current checkout, repository interpreter, and CG substrate.

    Checkout and interpreter assertions deliberately precede the runtime-owner
    import so neither a foreign ``polisyos`` package nor a base interpreter can
    become proof authority. Backend availability is derived by the canonical
    CG0 owner; this guard does not maintain a second list of required
    dependencies.

    Args:
        repo_root: Policy Engine checkout root expected to own proof execution.

    Returns:
        The resolved package path and content-addressed backend availability record.

    Raises:
        WrongCheckoutResolvedError: If PolicyOS resolves from another checkout.
        WrongInterpreterResolvedError: If proof execution does not use the
            repository virtual environment.
        CgSubstrateUnavailableError: If the canonical owner cannot be loaded or
            reports its required grounding backend unavailable.
    """

    resolved_package_path = assert_current_checkout(repo_root)
    assert_repository_interpreter(repo_root)
    return resolved_package_path, _require_grounding_backend()


@contextmanager
def installed_universality_owner(
    inputs: InstalledDepthOwnerInput,
    *,
    worker_file: Path,
    workspace_root: Path,
) -> Iterator[VerifiedInstalledDepthOwner]:
    """Activate the signed installation for this isolated owner invocation."""
    from polisyos.runtime.quality.installed_depth_owner import (
        InstalledDepthOwnerError,
        verify_installed_depth_owner,
    )

    verified = verify_installed_depth_owner(inputs, worker_file=worker_file)
    workspace = workspace_root.resolve(strict=True)
    protected = (verified.repository_root, verified.owner_file.parents[3])
    if not workspace_root.is_absolute() or not workspace.is_dir():
        raise InstalledDepthOwnerError("installed_owner_workspace_invalid")
    if any(workspace.is_relative_to(root) or root.is_relative_to(workspace) for root in protected):
        raise InstalledDepthOwnerError("installed_owner_workspace_overlaps_input")
    token = _INSTALLED_OWNER.set(_InstalledUniversalityScope(verified, workspace))
    try:
        yield verified
    finally:
        _INSTALLED_OWNER.reset(token)


def resolve_universality_owner_root(owner_file: Path) -> Path:
    """Return the old source root or the verified installed owner's separate data root."""
    installed = _INSTALLED_OWNER.get()
    owner = owner_file.resolve()
    if installed is None:
        root = owner.parents[3]
        assert_universality_preflight(root)
        return root
    if installed.verified.owner_file != owner:
        from polisyos.runtime.quality.installed_depth_owner import InstalledDepthOwnerError

        raise InstalledDepthOwnerError("installed_owner_module_origin_mismatch")
    _require_grounding_backend()
    return installed.verified.repository_root


def _installed_scope(data_root: Path) -> _InstalledUniversalityScope | None:
    scope = _INSTALLED_OWNER.get()
    if scope is not None and scope.verified.repository_root != data_root.resolve():
        from polisyos.runtime.quality.installed_depth_owner import InstalledDepthOwnerError

        raise InstalledDepthOwnerError("installed_owner_data_root_mismatch")
    return scope


def installed_universality_world_model(data_root: Path) -> WorldModelRecord | None:
    """Build the signed-input world once in this worker's disjoint scratch."""
    scope = _installed_scope(data_root)
    if scope is None:
        return None
    if scope.composed_world is None:
        from polisyos.runtime.quality.intervention_substrate import (
            production_composed_world_model_record,
        )

        scope.composed_world = production_composed_world_model_record(
            scope.verified.repository_root,
            workspace_dir=scope.workspace_root,
            production_data_root=scope.verified.repository_root,
        )
    return scope.composed_world


def installed_universality_history(data_root: Path, commit: str, path: str) -> str | None:
    """Resolve the installed proof-head bytes from signed data, when selected."""
    scope = _installed_scope(data_root)
    return scope.verified.read_history(commit, path) if scope is not None else None


def _require_grounding_backend() -> GroundingBackendAvailability:
    try:
        from polisyos.runtime.quality.credal_reference import (
            build_grounding_backend_availability,
        )

        availability = build_grounding_backend_availability()
    except Exception as exc:
        raise CgSubstrateUnavailableError(
            f"cg_substrate_unavailable:grounding_backend_availability:{type(exc).__name__}"
        ) from exc

    if availability.required_backend_status != "available":
        solver_name = str(availability.solver.get("name") or "required_solver")
        solver_error = str(availability.solver.get("error") or "unavailable")
        raise CgSubstrateUnavailableError(f"cg_substrate_unavailable:{solver_name}:{solver_error}")
    return availability
