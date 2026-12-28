"""Runner backend configuration and factory.

Follows the same pattern as ``locks/config.py``: declarative Pydantic model
with ``from_env()`` classmethod and a ``build_workflow_runner()`` factory.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Literal, Self

from pydantic import BaseModel, ConfigDict, Field, model_validator

from polisyos.core.resources import WorkResourceProfile
from polisyos.scientist.orchestration.engine.runner.protocol import WorkflowRunnerBackend

MergeConflictPolicyName = Literal["error", "last_write_wins", "first_write_wins"]


class WorkflowRunnerConfig(BaseModel):
    """Declarative workflow-runner backend configuration.

    A selected resource profile declares an estimated per-node cost and a
    caller-selected memory ceiling. The shared owner independently probes
    currently available host memory and accounts for cooperating leases; the
    declared ceiling is not a measurement or a hard physical memory limit.
    The relative operation timeout applies to this runner invocation; the
    absolute Unix deadline limits the whole operation across resumptions and
    must be reused unchanged when reattaching to a durable resource request.
    """

    model_config = ConfigDict(extra="forbid")

    backend: Literal["local", "temporal", "ray"] = "local"

    # --- Temporal ---
    temporal_namespace: str | None = None
    temporal_task_queue: str | None = None
    temporal_server_url: str | None = None

    # --- Ray ---
    ray_address: str | None = None
    ray_namespace: str | None = None

    # --- Shared ---
    max_parallelism: int = Field(default=4, ge=1)
    merge_conflict_policy: MergeConflictPolicyName = "error"
    resource_profile: WorkResourceProfile | None = None
    reservation_dir: Path | None = None
    operation_timeout_s: float | None = Field(default=None, gt=0, allow_inf_nan=False, strict=True)
    resource_deadline_ns: int | None = Field(default=None, gt=0, strict=True)

    # --- Fallback ---
    fallback_to_local: bool = True

    @model_validator(mode="after")
    def _validate_resource_profile(self) -> Self:
        if self.reservation_dir is not None and self.resource_profile is None:
            raise ValueError("reservation_dir requires a resource_profile")
        if self.resource_profile is not None and self.backend != "local":
            raise ValueError("resource_profile_requires_local_backend")
        if self.operation_timeout_s is not None and self.backend != "local":
            raise ValueError("operation_timeout_requires_local_backend")
        if self.resource_profile is not None and self.operation_timeout_s is None:
            raise ValueError("resource_execution_timeout_required")
        if self.resource_profile is not None and self.resource_deadline_ns is None:
            raise ValueError("resource_absolute_deadline_required")
        if self.resource_profile is None and self.resource_deadline_ns is not None:
            raise ValueError("resource_absolute_deadline_requires_profile")
        return self

    @classmethod
    def from_env(cls) -> WorkflowRunnerConfig:
        """Build config from environment variables."""
        max_par_raw = os.environ.get("POLISYOS_RUNNER_MAX_PARALLELISM", "4")
        return cls(
            backend=os.environ.get("POLISYOS_RUNNER_BACKEND", "local"),  # type: ignore[arg-type]
            temporal_namespace=os.environ.get("POLISYOS_TEMPORAL_NAMESPACE"),
            temporal_task_queue=os.environ.get("POLISYOS_TEMPORAL_TASK_QUEUE"),
            temporal_server_url=os.environ.get("POLISYOS_TEMPORAL_SERVER_URL"),
            ray_address=os.environ.get("POLISYOS_RAY_ADDRESS"),
            ray_namespace=os.environ.get("POLISYOS_RAY_NAMESPACE"),
            max_parallelism=int(max_par_raw),
            merge_conflict_policy=os.environ.get(
                "POLISYOS_RUNNER_MERGE_CONFLICT_POLICY",
                "error",
            ),  # type: ignore[arg-type]
        )


def _maybe_wrap_fallback(
    runner: WorkflowRunnerBackend,
    config: WorkflowRunnerConfig,
) -> WorkflowRunnerBackend:
    """Wrap a distributed runner with fallback-to-local if configured."""
    if not config.fallback_to_local:
        return runner
    from polisyos.scientist.orchestration.engine.runner.fallback_runner import (
        FallbackWorkflowRunner,
    )
    from polisyos.scientist.orchestration.engine.state_merge import MergeConflictPolicy

    # Concrete remote runners expose only a private, probe-bound witness.  Do
    # not add it to WorkflowRunnerConfig or RunnerHealth: it is an internal
    # authority hand-off, not a user-configurable claim.
    health_sample_provider = getattr(runner, "_get_health_sample", None)
    return FallbackWorkflowRunner(
        runner,
        max_parallelism=config.max_parallelism,
        merge_conflict_policy=MergeConflictPolicy(config.merge_conflict_policy),
        _health_sample_provider=(
            health_sample_provider if callable(health_sample_provider) else None
        ),
    )


def build_workflow_runner(config: WorkflowRunnerConfig) -> WorkflowRunnerBackend:
    """Construct a ``WorkflowRunnerBackend`` from declarative config."""
    if config.backend == "local":
        from polisyos.scientist.orchestration.engine.runner.local_runner import LocalWorkflowRunner
        from polisyos.scientist.orchestration.engine.state_merge import MergeConflictPolicy

        return LocalWorkflowRunner(
            max_parallelism=config.max_parallelism,
            merge_conflict_policy=MergeConflictPolicy(config.merge_conflict_policy),
            resource_profile=config.resource_profile,
            reservation_dir=config.reservation_dir,
            operation_timeout_s=config.operation_timeout_s,
            resource_deadline_ns=config.resource_deadline_ns,
        )

    if config.backend == "temporal":
        from polisyos.scientist.orchestration.engine.runner.temporal_runner import (
            TemporalWorkflowRunner,
        )
        from polisyos.scientist.orchestration.engine.state_merge import MergeConflictPolicy

        if not config.temporal_server_url:
            raise ValueError(
                "WorkflowRunnerConfig.temporal_server_url is required for temporal backend"
            )
        runner = TemporalWorkflowRunner(
            server_url=config.temporal_server_url,
            namespace=config.temporal_namespace or "default",
            task_queue=config.temporal_task_queue or "scientist-nodes",
            max_parallelism=config.max_parallelism,
            merge_conflict_policy=MergeConflictPolicy(config.merge_conflict_policy),
        )
        return _maybe_wrap_fallback(runner, config)

    if config.backend == "ray":
        from polisyos.scientist.orchestration.engine.runner.ray_runner import RayWorkflowRunner
        from polisyos.scientist.orchestration.engine.state_merge import MergeConflictPolicy

        runner = RayWorkflowRunner(
            address=config.ray_address or "auto",
            namespace=config.ray_namespace or "polisyos",
            max_parallelism=config.max_parallelism,
            merge_conflict_policy=MergeConflictPolicy(config.merge_conflict_policy),
        )
        return _maybe_wrap_fallback(runner, config)

    raise ValueError(f"Unknown runner backend: {config.backend!r}")
