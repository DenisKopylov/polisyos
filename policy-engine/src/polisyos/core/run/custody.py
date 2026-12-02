"""Access selected run evidence through the existing Core owner."""

from __future__ import annotations

from typing import TYPE_CHECKING, Protocol

from .context import RunContext as _RunContext
from .context import (
    RunInvocationAttempt,
    TerminalRunRead,
    read_runtime_invocation_attempts,
    read_terminal_run,
)

if TYPE_CHECKING:
    from contextlib import AbstractContextManager

    from polisyos.core.artifacts import ArtifactRef, ArtifactStore, ArtifactTenantContextInfo

    from .manifest import RunManifest


class RunCustodyOwner(Protocol):
    """Describe the store, manifest and record operations used by custody callers."""

    @property
    def store(self) -> ArtifactStore:
        """Return the artifact store supplied to the run owner."""
        ...

    @property
    def run_manifest(self) -> RunManifest:
        """Return the manifest for the selected run."""
        ...

    def add_input(self, ref: ArtifactRef) -> None:
        """Record a selected input through the owner."""
        ...

    def add_output(self, ref: ArtifactRef) -> None:
        """Record a selected output through the owner."""
        ...


class RunOwnerMismatchError(ValueError):
    """The supplied owner does not match the selected store, run or active scope."""


def _require_run_owner(
    owner: RunCustodyOwner, store: ArtifactStore, *, run_id: str | None = None
) -> _RunContext:
    if (
        type(owner) is not _RunContext
        or owner.store is not store
        or (run_id is not None and owner.run_manifest.run_id != run_id)
    ):
        raise RunOwnerMismatchError("run_custody_owner_mismatch")
    return owner


def require_active_run_owner(owner: RunCustodyOwner, store: ArtifactStore) -> None:
    """Require the supplied owner to hold the durable run lease.

    Args:
        owner: The caller's selected Core run owner.
        store: The exact artifact store selected by the caller.

    Raises:
        RunOwnerMismatchError: The selected store or durable lease is unavailable.
        ValueError: The existing lease check rejects a process that inherited the lease.
    """
    run = _require_run_owner(owner, store)
    if run.trace_path is None or run._active_lease is None:
        raise RunOwnerMismatchError("run_custody_owner_not_active")
    run._require_active_lease_owner()


def read_active_run_refs(
    owner: RunCustodyOwner, store: ArtifactStore, *, run_id: str | None = None
) -> tuple[tuple[ArtifactRef, ...], tuple[ArtifactRef, ...]]:
    """Read ordered input and output refs from the active owner's verified trace.

    Args:
        owner: The caller's selected Core run owner.
        store: The exact artifact store selected by the caller.
        run_id: The expected run identity when separately selected by the caller.

    Returns:
        The ordered input refs and ordered output refs.
    """
    run = _require_run_owner(owner, store, run_id=run_id)
    return run._owner_refs_from_records(run._read_active_runtime_owner_trace())


def read_run_artifact_tenant_context(
    owner: RunCustodyOwner, store: ArtifactStore, *, run_id: str | None = None
) -> ArtifactTenantContextInfo | None:
    """Read tenant custody from the selected run owner's persisted snapshot.

    Args:
        owner: The caller's selected Core run owner.
        store: The exact artifact store selected by the caller.
        run_id: The expected run identity when separately selected by the caller.

    Returns:
        The verified tenant context, or None for an unscoped legacy run.
    """
    return _require_run_owner(owner, store, run_id=run_id).artifact_tenant_context()


def workflow_execution_scope(
    owner: RunCustodyOwner, store: ArtifactStore
) -> AbstractContextManager[None]:
    """Choose the Core execution guard for one supplied run owner.

    Args:
        owner: The caller's selected Core run owner.
        store: The exact artifact store selected by the caller.

    Returns:
        The guard that holds the owner's existing execution lock and lease pin.
    """
    return _require_run_owner(owner, store)._workflow_execution_guard()


__all__ = [
    "RunCustodyOwner",
    "RunInvocationAttempt",
    "RunOwnerMismatchError",
    "TerminalRunRead",
    "read_active_run_refs",
    "read_run_artifact_tenant_context",
    "read_runtime_invocation_attempts",
    "read_terminal_run",
    "require_active_run_owner",
    "workflow_execution_scope",
]
