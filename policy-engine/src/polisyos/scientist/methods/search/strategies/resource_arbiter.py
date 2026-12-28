"""Measure resident memory and arbitrate between numerical backends."""

from __future__ import annotations

import gc
import os
import resource
import shutil
import subprocess
import sys
import threading
from collections import defaultdict, deque
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from enum import Enum
from pathlib import Path

from polisyos.common.logger import get_logger
from polisyos.core.contracts import next_window
from polisyos.core.resources import (
    ResourceReservationError,
    WorkReservation,
    WorkResourceProfile,
)
from polisyos.core.resources import (
    reserve_work as reserve_shared_work,
)
from polisyos.scientist.methods.search.strategies._deps import torch
from polisyos.scientist.methods.search.strategies.errors import StrategyAttemptLimitError

logger = get_logger(__name__)


class ResourceMode(str, Enum):
    """Arbitration mode between runtime backends."""

    DISABLED = "disabled"
    SEQUENTIAL_LOCK = "sequential_lock"


@dataclass(frozen=True, slots=True)
class ProcessMemoryMeasurement:
    """Current process-tree RSS and the root process's lifetime peak, in bytes."""

    process_tree_rss_bytes: int
    process_peak_rss_bytes: int | None
    process_count: int
    sampler: str

    def __post_init__(self) -> None:
        if type(self.process_tree_rss_bytes) is not int or self.process_tree_rss_bytes < 0:
            raise ValueError("process_tree_rss_bytes must be a non-negative integer")
        if self.process_peak_rss_bytes is not None and (
            type(self.process_peak_rss_bytes) is not int or self.process_peak_rss_bytes < 0
        ):
            raise ValueError("process_peak_rss_bytes must be None or a non-negative integer")
        if type(self.process_count) is not int or self.process_count < 1:
            raise ValueError("process_count must be a positive integer")
        if not isinstance(self.sampler, str) or not self.sampler.strip():
            raise ValueError("sampler must be a non-empty string")


@dataclass(frozen=True, slots=True)
class ResourcePolicy:
    """Configurable RSS thresholds and pressure hysteresis."""

    mode: ResourceMode = ResourceMode.SEQUENTIAL_LOCK
    soft_rss_mb: int = 11_000
    hard_rss_mb: int = 13_000
    stable_samples_before_growth: int = 3
    memory_estimate_multiplier: int = 2
    enable_cleanup: bool = True

    def __post_init__(self) -> None:
        if not isinstance(self.mode, ResourceMode):
            raise ValueError("mode must be a ResourceMode")
        for name in ("soft_rss_mb", "hard_rss_mb"):
            value = getattr(self, name)
            if type(value) is not int or value < 0:
                raise ValueError(f"{name} must be a non-negative integer")
        if self.soft_rss_mb > self.hard_rss_mb:
            raise ValueError("soft_rss_mb must not exceed hard_rss_mb")
        if (
            type(self.stable_samples_before_growth) is not int
            or self.stable_samples_before_growth < 1
        ):
            raise ValueError("stable_samples_before_growth must be a positive integer")
        if type(self.memory_estimate_multiplier) is not int or self.memory_estimate_multiplier < 1:
            raise ValueError("memory_estimate_multiplier must be a positive integer")
        if type(self.enable_cleanup) is not bool:
            raise ValueError("enable_cleanup must be a boolean")


def _process_tree_rss_bytes(pid: int | None = None) -> tuple[int, int]:
    """Read process and descendant RSS; `ps` reports KiB on Linux and macOS."""
    root_pid = os.getpid() if pid is None else pid
    if type(root_pid) is not int or root_pid < 1:
        raise ValueError("pid must be a positive integer")
    executable = shutil.which("ps")
    if executable is None:
        raise FileNotFoundError("ps process-table reader is unavailable")
    # `ps` is resolved to its executable path; arguments are fixed and never use a shell.
    reader = subprocess.Popen(  # noqa: S603
        [executable, "-axo", "pid=,ppid=,rss="],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        stdout, stderr = reader.communicate(timeout=2.0)
    except subprocess.TimeoutExpired:
        reader.kill()
        reader.communicate()
        raise
    if reader.returncode != 0:
        raise subprocess.CalledProcessError(reader.returncode, reader.args, stderr=stderr)
    children: dict[int, list[int]] = defaultdict(list)
    rss_by_pid: dict[int, int] = {}
    for line in stdout.splitlines():
        columns = line.split()
        if len(columns) != 3:
            raise ValueError("process_table_row_invalid")
        child_pid, parent_pid, rss_kib = map(int, columns)
        if child_pid == reader.pid:
            continue
        if child_pid < 1 or parent_pid < 0 or rss_kib < 0:
            raise ValueError("process_table_measurement_invalid")
        children[parent_pid].append(child_pid)
        rss_by_pid[child_pid] = rss_kib
    pending = deque([root_pid])
    visited: set[int] = set()
    total_kib = 0
    while pending:
        current = pending.popleft()
        if current in visited:
            continue
        visited.add(current)
        if current not in rss_by_pid:
            raise ProcessLookupError("measured process was absent from process table")
        total_kib += rss_by_pid[current]
        pending.extend(children.get(current, ()))
    if not visited or total_kib <= 0:
        raise ValueError("process_tree_rss_not_established")
    return total_kib * 1024, len(visited)


def _process_peak_rss_bytes() -> int | None:
    """Return this process's lifetime RSS high-water mark in bytes if available."""
    try:
        value = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    except (AttributeError, OSError, ValueError):
        return None
    if type(value) not in (int, float) or value < 0:
        return None
    return int(value if sys.platform == "darwin" else value * 1024)


def measure_process_tree_memory(pid: int | None = None) -> ProcessMemoryMeasurement:
    """Collect current process-tree RSS and the root process's peak RSS."""
    rss_bytes, process_count = _process_tree_rss_bytes(pid)
    return ProcessMemoryMeasurement(
        rss_bytes,
        _process_peak_rss_bytes() if pid is None else None,
        process_count,
        "ps-process-table-rss-kib-v1",
    )


def memory_cleanup() -> None:
    """Best-effort memory cleanup between JAX/Torch phases."""
    gc.collect()
    if torch is not None:  # pragma: no branch
        try:
            if getattr(torch.backends, "mps", None) and torch.backends.mps.is_available():
                torch.mps.empty_cache()
        except Exception as exc:
            logger.debug("Ignored exception: %s", exc)


def is_memory_exhaustion(exc: Exception) -> bool:
    """Recognize process and numerical-backend allocation failures."""
    name = type(exc).__name__.lower()
    message = str(exc).lower()
    return (
        isinstance(exc, MemoryError)
        or any(token in name for token in ("outofmemory", "resourceexhausted", "badalloc"))
        or any(
            token in message
            for token in (
                "out of memory",
                "resource_exhausted",
                "resource exhausted",
                "cannot allocate memory",
                "failed to allocate",
            )
        )
    )


class ResourceArbiter:
    """Cooperatively serialize backends and gate on measured resident memory."""

    def __init__(
        self,
        policy: ResourcePolicy | None = None,
        *,
        measurement_provider: Callable[[], ProcessMemoryMeasurement] | None = None,
        reservation_dir: Path | None = None,
    ):
        self._policy = policy or ResourcePolicy()
        self._measurement_provider = measurement_provider or measure_process_tree_memory
        self._reservation_dir = reservation_dir
        self._lock = threading.RLock()
        self._owner: str | None = None
        self._soft_pressure_active = False
        self._sample_pressured = False
        self._stable_samples = 0
        self._last_measurement: ProcessMemoryMeasurement | None = None
        self._work_window: int | None = None

    @property
    def policy(self) -> ResourcePolicy:
        return self._policy

    @contextmanager
    def acquire(self, owner: str) -> Iterator[None]:
        if self._policy.mode == ResourceMode.DISABLED:
            yield
            return
        with self._lock:
            self._owner = owner
            try:
                if self._policy.enable_cleanup:
                    memory_cleanup()
                yield
            finally:
                self._owner = None
                if self._policy.enable_cleanup:
                    memory_cleanup()

    def current_owner(self) -> str | None:
        return self._owner

    @property
    def last_measurement(self) -> ProcessMemoryMeasurement | None:
        return self._last_measurement

    @property
    def soft_pressure_active(self) -> bool:
        """Whether the latest measured sample is in or recovering from soft pressure."""
        return self._soft_pressure_active

    def memory_status(self) -> dict[str, int | float | str | None | bool]:
        """Return measured RSS, limits and status in bytes and legacy MiB fields."""
        soft_limit_bytes = self._policy.soft_rss_mb * 1024 * 1024
        hard_limit_bytes = self._policy.hard_rss_mb * 1024 * 1024
        try:
            measurement = self._measurement_provider()
            if not isinstance(measurement, ProcessMemoryMeasurement):
                raise TypeError("RSS provider returned no typed measurement")
        except Exception as exc:
            self._last_measurement = None
            return {
                "measurement_status": "unknown",
                "measurement_reason": type(exc).__name__,
                "process_tree_rss_bytes": None,
                "process_peak_rss_bytes": None,
                "process_count": None,
                "sampler": None,
                "soft_rss_limit_bytes": soft_limit_bytes,
                "hard_rss_limit_bytes": hard_limit_bytes,
                "memory_estimate_multiplier": self._policy.memory_estimate_multiplier,
                "rss_mb": None,
                "soft_rss_mb": self._policy.soft_rss_mb,
                "hard_rss_mb": self._policy.hard_rss_mb,
                "soft_pressure_active": self._soft_pressure_active,
            }
        self._last_measurement = measurement
        rss_mb = measurement.process_tree_rss_bytes / (1024 * 1024)
        return {
            "measurement_status": "measured",
            "measurement_reason": None,
            "process_tree_rss_bytes": measurement.process_tree_rss_bytes,
            "process_peak_rss_bytes": measurement.process_peak_rss_bytes,
            "process_count": measurement.process_count,
            "sampler": measurement.sampler,
            "soft_rss_limit_bytes": soft_limit_bytes,
            "hard_rss_limit_bytes": hard_limit_bytes,
            "memory_estimate_multiplier": self._policy.memory_estimate_multiplier,
            "rss_mb": rss_mb,
            "soft_rss_mb": self._policy.soft_rss_mb,
            "hard_rss_mb": self._policy.hard_rss_mb,
            "soft_pressure_active": self._soft_pressure_active,
        }

    def enforce_limits(self) -> tuple[bool, bool]:
        """Return latched soft and current hard pressure from a live sample.

        Unknown memory raises an attempt-limit outcome; it is never zero usage.
        """
        try:
            measurement = self._measurement_provider()
            if not isinstance(measurement, ProcessMemoryMeasurement):
                raise TypeError("RSS provider returned no typed measurement")
        except Exception as exc:
            self._last_measurement = None
            self._stable_samples = 0
            logger.warning("ResourceArbiter RSS sample unavailable: {}", type(exc).__name__)
            raise StrategyAttemptLimitError("resource_measurement_unavailable") from exc
        self._last_measurement = measurement
        rss = measurement.process_tree_rss_bytes
        soft_limit = self._policy.soft_rss_mb * 1024 * 1024
        hard_limit = self._policy.hard_rss_mb * 1024 * 1024
        hard = rss >= hard_limit
        pressured = rss >= soft_limit
        self._sample_pressured = pressured
        if hard:
            logger.error(
                "ResourceArbiter hard RSS limit reached: {} bytes (limit={} bytes)", rss, hard_limit
            )
        if pressured:
            self._soft_pressure_active = True
            self._stable_samples = 0
            logger.warning(
                "ResourceArbiter soft RSS limit reached: {} bytes (limit={} bytes)", rss, soft_limit
            )
        elif self._soft_pressure_active:
            self._stable_samples += 1
            if self._stable_samples >= self._policy.stable_samples_before_growth:
                self._soft_pressure_active = False
        return self._soft_pressure_active, hard

    def work_window(self, requested: int) -> int:
        """Adapt the optimizer's sample count, shrinking promptly and growing slowly."""
        if type(requested) is not int or requested < 1:
            raise ValueError("requested work window must be a positive integer")
        if self._last_measurement is None:
            raise StrategyAttemptLimitError("resource_measurement_unavailable")
        current = requested if self._work_window is None else min(requested, self._work_window)
        selected = next_window(
            current=current,
            capacity=requested,
            stable_samples=self._stable_samples,
            grow_after=self._policy.stable_samples_before_growth,
            pressured=self._sample_pressured,
        )
        selected = max(1, min(requested, selected))
        self._work_window = selected
        return selected

    @contextmanager
    def reserve_work(
        self,
        owner: str,
        *,
        requested_units: int,
        dimension: int,
        batch_size: int = 1,
        objective_count: int = 1,
        work_unit: str,
    ) -> Iterator[WorkReservation]:
        """Measure, adapt, and atomically reserve a work window across processes.

        The per-unit estimate scales the observed process-tree/root-peak footprint by
        candidate tensor shape. It remains an estimate, while current RSS, process
        count, and the post-work pressure sample are measured values.
        """
        for name, value in (
            ("requested_units", requested_units),
            ("dimension", dimension),
            ("batch_size", batch_size),
            ("objective_count", objective_count),
        ):
            if type(value) is not int or value < 1:
                raise ValueError(f"{name} must be a positive integer")
        with self.acquire(owner):
            _, hard = self.enforce_limits()
            if hard:
                raise StrategyAttemptLimitError("resource_hard_limit_reached")
            adjusted_units = self.work_window(requested_units)
            measurement = self._last_measurement
            if measurement is None:
                raise StrategyAttemptLimitError("resource_measurement_unavailable")
            capacity_bytes = (
                self._policy.hard_rss_mb * 1024 * 1024 - measurement.process_tree_rss_bytes
            )
            if capacity_bytes < 1:
                raise StrategyAttemptLimitError("resource_memory_capacity_exhausted")
            observed_bytes = max(
                measurement.process_tree_rss_bytes,
                measurement.process_peak_rss_bytes or 0,
            )
            shape_multiplier = dimension * batch_size * objective_count
            estimated_working_bytes = (
                observed_bytes * shape_multiplier * self._policy.memory_estimate_multiplier
            )
            memory_bytes_per_unit = max(
                1,
                (estimated_working_bytes + requested_units - 1) // requested_units,
            )
            profile = WorkResourceProfile(
                owner=owner,
                work_unit=work_unit,
                memory_bytes_per_unit=memory_bytes_per_unit,
                memory_capacity_bytes=capacity_bytes,
                memory_estimate_source=(
                    "measured_process_tree_and_root_peak_times_candidate_shape.v1"
                ),
                capacity_source="measured_process_tree_rss_hard_limit_headroom.v1",
            )
            try:
                reservation = reserve_shared_work(
                    profile=profile,
                    requested_units=adjusted_units,
                    reservation_dir=self._reservation_dir,
                )
            except ResourceReservationError as exc:
                raise StrategyAttemptLimitError(exc.reason) from exc
            self._work_window = min(
                self._work_window or reservation.effective_units, reservation.effective_units
            )
            try:
                yield reservation
            finally:
                try:
                    self.enforce_limits()
                    self.work_window(requested_units)
                except StrategyAttemptLimitError:
                    # Unknown post-work measurements never authorize growth. The next
                    # invocation still fails closed if the measurement remains absent.
                    self._stable_samples = 0
                    self._sample_pressured = True
                    if self._work_window is not None:
                        self._work_window = max(
                            1, min(self._work_window, reservation.effective_units)
                        )
                finally:
                    reservation.release()

    @classmethod
    def from_env(cls) -> ResourceArbiter:
        mode_raw = os.getenv("SCIENTIST_RESOURCE_MODE", ResourceMode.SEQUENTIAL_LOCK.value)
        try:
            mode = ResourceMode(mode_raw)
        except ValueError:
            logger.warning("Unknown SCIENTIST_RESOURCE_MODE; using sequential_lock")
            mode = ResourceMode.SEQUENTIAL_LOCK
        return cls(
            ResourcePolicy(
                mode=mode,
                soft_rss_mb=int(os.getenv("SCIENTIST_SOFT_RSS_MB", "11000")),
                hard_rss_mb=int(os.getenv("SCIENTIST_HARD_RSS_MB", "13000")),
                stable_samples_before_growth=int(
                    os.getenv("SCIENTIST_RESOURCE_STABLE_SAMPLES", "3")
                ),
                memory_estimate_multiplier=int(
                    os.getenv("SCIENTIST_RESOURCE_MEMORY_ESTIMATE_MULTIPLIER", "2")
                ),
                enable_cleanup=os.getenv("SCIENTIST_ENABLE_MEMORY_CLEANUP", "1") != "0",
            )
        )
