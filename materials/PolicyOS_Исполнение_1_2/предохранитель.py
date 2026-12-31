#!/usr/bin/env python3
"""Run one command while guarding watched POSIX filesystems against low space."""

from __future__ import annotations

import argparse
import errno
import json
import math
import os
import shutil
import signal
import stat
import subprocess
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Sequence

GIB = 1024**3
HARD_FLOOR_GIB = 3.0
TERM_GRACE_SECONDS = 2.0
KILL_GRACE_SECONDS = 2.0
PROCESS_SCAN_TIMEOUT_SECONDS = 1.0


@dataclass(frozen=True)
class _Watch:
    """A directory whose filesystem must retain its initial identity."""

    path: Path
    device: int
    inode: int


@dataclass(frozen=True)
class _Process:
    """A process row collected from the POSIX ``ps`` utility."""

    pid: int
    ppid: int
    pgid: int
    state: str
    started: str
    uid: int

    @property
    def identity(self) -> tuple[int, str]:
        """Return fields that distinguish a process from a reused PID."""
        return self.uid, self.started

    @property
    def is_zombie(self) -> bool:
        """Return whether this process has exited but has not been reaped."""
        return self.state.startswith("Z")


@dataclass
class _StopState:
    """Signal state shared with the small POSIX signal handlers."""

    signum: int | None = None


@dataclass
class _Tracker:
    """Remember process identities observed below the command process."""

    observed: dict[int, set[tuple[int, str]]] = field(default_factory=dict)

    def observe(self, root_pid: int, processes: dict[int, _Process]) -> None:
        """Record currently visible descendants of ``root_pid``."""
        parents: dict[int, list[_Process]] = {}
        for process in processes.values():
            parents.setdefault(process.ppid, []).append(process)

        pending = [root_pid]
        seen = {root_pid}
        while pending:
            parent_pid = pending.pop()
            for child in parents.get(parent_pid, ()):
                if child.pid in seen:
                    continue
                seen.add(child.pid)
                pending.append(child.pid)
                self.observed.setdefault(child.pid, set()).add(child.identity)

    def matching(self, processes: dict[int, _Process]) -> list[_Process]:
        """Return observed child processes whose original identity is present."""
        return [
            process
            for pid, process in processes.items()
            if process.identity in self.observed.get(pid, set())
        ]


class _WatchFailure(Exception):
    """A watched path could not be measured safely."""

    def __init__(self, path: Path, error: BaseException, partial: dict[str, int]):
        super().__init__(str(error))
        self.path = path
        self.error = error
        self.partial = partial


class _ProcessScanFailure(Exception):
    """The process table could not be inspected or parsed."""


def _emit(summary: dict[str, object]) -> None:
    """Write one compact JSON summary to stderr without creating a log file."""
    try:
        print(json.dumps(summary, ensure_ascii=False, separators=(",", ":")), file=sys.stderr, flush=True)
    except BrokenPipeError:
        pass


def _free_gib(measurements: dict[str, int]) -> dict[str, float]:
    """Convert byte measurements into a compact GiB mapping."""
    return {path: round(free / GIB, 2) for path, free in measurements.items()}


def _prepare_watches(raw_paths: Sequence[str]) -> tuple[list[_Watch], dict[str, int]]:
    """Resolve watch directories, capture identity, and measure initial space."""
    watches: list[_Watch] = []
    seen: set[str] = set()
    for raw_path in raw_paths:
        path = Path(raw_path).expanduser().resolve(strict=True)
        label = str(path)
        if label in seen:
            continue
        info = path.stat()
        if not stat.S_ISDIR(info.st_mode):
            raise _WatchFailure(path, ValueError("watch path is not a directory"), {})
        watches.append(_Watch(path=path, device=info.st_dev, inode=info.st_ino))
        seen.add(label)

    if not watches:
        raise ValueError("at least one --watch path is required")
    return watches, _measure_all(watches)


def _measure_one(watch: _Watch) -> int:
    """Measure user-available space if the watched directory is unchanged."""
    before = watch.path.stat()
    if not stat.S_ISDIR(before.st_mode) or (before.st_dev, before.st_ino) != (
        watch.device,
        watch.inode,
    ):
        raise OSError("watched directory identity changed")
    free = shutil.disk_usage(watch.path).free
    after = watch.path.stat()
    if not stat.S_ISDIR(after.st_mode) or (after.st_dev, after.st_ino) != (
        watch.device,
        watch.inode,
    ):
        raise OSError("watched directory identity changed during measurement")
    return free


def _measure_all(watches: Sequence[_Watch]) -> dict[str, int]:
    """Measure every watch, stopping at the first measurement failure."""
    measurements: dict[str, int] = {}
    for watch in watches:
        try:
            measurements[str(watch.path)] = _measure_one(watch)
        except (OSError, ValueError) as exc:
            raise _WatchFailure(watch.path, exc, measurements) from exc
    return measurements


def _breach(measurements: dict[str, int], reserve_bytes: int) -> tuple[str, int] | None:
    """Return the first watched path below the reserve, if any."""
    for path, free in measurements.items():
        if free < reserve_bytes:
            return path, free
    return None


def _process_snapshot() -> dict[int, _Process]:
    """Read a process table using the POSIX ``ps`` utility."""
    executable = shutil.which("ps")
    if executable is None:
        raise _ProcessScanFailure("ps is unavailable")
    environment = os.environ.copy()
    environment["LC_ALL"] = "C"
    try:
        result = subprocess.run(
            [executable, "-axo", "pid=,ppid=,pgid=,stat=,lstart=,uid="],
            check=True,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=environment,
            timeout=PROCESS_SCAN_TIMEOUT_SECONDS,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise _ProcessScanFailure(f"ps failed: {type(exc).__name__}") from exc

    processes: dict[int, _Process] = {}
    try:
        for line in result.stdout.splitlines():
            fields = line.split(maxsplit=9)
            if not fields:
                continue
            if len(fields) != 10:
                raise ValueError("unexpected ps row")
            pid, ppid, pgid = (int(value) for value in fields[:3])
            uid = int(fields[9])
            process = _Process(
                pid=pid,
                ppid=ppid,
                pgid=pgid,
                state=fields[3],
                started=" ".join(fields[4:9]),
                uid=uid,
            )
            processes[pid] = process
    except (ValueError, IndexError) as exc:
        raise _ProcessScanFailure("ps returned an unparseable process row") from exc
    if not processes:
        raise _ProcessScanFailure("ps returned an empty process table")
    return processes


def _waitid_status(pid: int) -> bool:
    """Check child completion without reaping its PID or releasing its group ID."""
    flags = os.WEXITED | os.WNOHANG | os.WNOWAIT
    result = os.waitid(os.P_PID, pid, flags)
    return result is not None and result.si_pid != 0


def _has_live_work(
    root_pid: int, pgid: int, processes: dict[int, _Process], tracker: _Tracker
) -> bool:
    """Return whether an observed command process or its group still runs."""
    if any(
        process.pgid == pgid and process.pid != root_pid and not process.is_zombie
        for process in processes.values()
    ):
        return True
    return any(
        process.pid != root_pid and process.pgid != pgid and not process.is_zombie
        for process in tracker.matching(processes)
    )


def _cleanup_quiet(
    root_pid: int,
    pgid: int,
    processes: dict[int, _Process],
    tracker: _Tracker,
    root_completed: bool,
) -> bool:
    """Return whether all children are gone, allowing the unreaped root zombie."""
    if not root_completed:
        return False
    if any(process.pgid == pgid and process.pid != root_pid for process in processes.values()):
        return False
    root = processes.get(root_pid)
    if root is not None and not root.is_zombie:
        return False
    return not tracker.matching(processes)


def _signal_group(pgid: int, signum: int, errors: list[str]) -> None:
    """Signal only the process group created for the controlled command."""
    try:
        os.killpg(pgid, signum)
    except ProcessLookupError:
        pass
    except OSError as exc:
        if exc.errno != errno.ESRCH:
            errors.append(f"group_signal_{signum}:{type(exc).__name__}")


def _signal_observed_children(
    pgid: int,
    signum: int,
    processes: dict[int, _Process] | None,
    tracker: _Tracker,
    errors: list[str],
) -> None:
    """Signal only identity-matched descendants that left the owned group."""
    if processes is None:
        return
    for process in tracker.matching(processes):
        if process.pgid == pgid or process.is_zombie:
            continue
        try:
            os.kill(process.pid, signum)
        except ProcessLookupError:
            pass
        except OSError as exc:
            if exc.errno != errno.ESRCH:
                errors.append(f"child_signal_{signum}:{type(exc).__name__}")


def _wait_for_quiet(
    child: subprocess.Popen[bytes],
    pgid: int,
    tracker: _Tracker,
    interval: float,
    timeout: float,
) -> tuple[bool, dict[int, _Process] | None, list[str]]:
    """Wait a bounded time for command descendants to disappear."""
    deadline = time.monotonic() + timeout
    latest: dict[int, _Process] | None = None
    errors: list[str] = []
    while True:
        try:
            latest = _process_snapshot()
            tracker.observe(child.pid, latest)
            root_completed = _waitid_status(child.pid)
            if _cleanup_quiet(child.pid, pgid, latest, tracker, root_completed):
                return True, latest, errors
        except _ProcessScanFailure as exc:
            errors.append(str(exc))
        except (OSError, ChildProcessError) as exc:
            errors.append(f"wait failure: {type(exc).__name__}")
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return False, latest, errors
        time.sleep(min(interval, remaining))


def _terminate_group(
    child: subprocess.Popen[bytes], pgid: int, tracker: _Tracker, interval: float
) -> dict[str, object]:
    """Stop the command tree with TERM, bounded grace, KILL, and verification."""
    errors: list[str] = []
    try:
        current = _process_snapshot()
        tracker.observe(child.pid, current)
    except _ProcessScanFailure as exc:
        current = None
        errors.append(str(exc))

    # The direct child is deliberately not reaped until escalation is complete.
    # Its PID therefore continues to reserve the process-group ID.
    _signal_group(pgid, signal.SIGTERM, errors)
    _signal_observed_children(pgid, signal.SIGTERM, current, tracker, errors)
    quiet, latest, wait_errors = _wait_for_quiet(
        child, pgid, tracker, interval, TERM_GRACE_SECONDS
    )
    errors.extend(wait_errors)

    forced_kill = not quiet
    if forced_kill:
        if latest is None:
            try:
                latest = _process_snapshot()
                tracker.observe(child.pid, latest)
            except _ProcessScanFailure as exc:
                errors.append(str(exc))
                latest = None
        _signal_group(pgid, signal.SIGKILL, errors)
        _signal_observed_children(pgid, signal.SIGKILL, latest, tracker, errors)
        quiet, latest, wait_errors = _wait_for_quiet(
            child, pgid, tracker, interval, KILL_GRACE_SECONDS
        )
        errors.extend(wait_errors)

    reaped = False
    try:
        child.wait(timeout=0)
        reaped = True
    except subprocess.TimeoutExpired:
        pass

    try:
        final_processes = _process_snapshot()
        tracker.observe(child.pid, final_processes)
        group_empty = not any(process.pgid == pgid for process in final_processes.values())
        children_gone = not tracker.matching(final_processes)
    except _ProcessScanFailure as exc:
        errors.append(str(exc))
        group_empty = False
        children_gone = False

    return {
        "term_then_kill": forced_kill,
        "group_empty": group_empty,
        "observed_children_gone": children_gone,
        "command_reaped": reaped,
        "verified": group_empty and children_gone and reaped,
        "errors": errors[:4],
    }


def _install_handlers() -> tuple[_StopState, dict[int, object]]:
    """Install minimal handlers for the requested POSIX stop signals."""
    state = _StopState()
    previous: dict[int, object] = {}

    def remember(signum: int, _frame: object) -> None:
        if state.signum is None:
            state.signum = signum

    for signum in (signal.SIGINT, signal.SIGHUP, signal.SIGTERM):
        previous[signum] = signal.getsignal(signum)
        signal.signal(signum, remember)
    return state, previous


def _restore_handlers(previous: dict[int, object]) -> None:
    """Restore signal handlers installed by this invocation."""
    for signum, handler in previous.items():
        signal.signal(signum, handler)


def _stop_reason(state: _StopState, parent_pid: int) -> dict[str, object] | None:
    """Describe a received signal or the disappearance of the parent."""
    if state.signum is not None:
        return {"kind": "signal", "name": signal.Signals(state.signum).name}
    if os.getppid() != parent_pid:
        return {"kind": "parent_exit"}
    return None


def _normal_exit_code(returncode: int) -> int:
    """Map a POSIX negative signal return code to a conventional shell status."""
    if returncode < 0:
        return min(255, 128 + -returncode)
    return min(255, returncode)


def _guarded_command(
    command: Sequence[str],
    watches: Sequence[_Watch],
    reserve_gib: float,
    interval: float,
    parent_pid: int,
    state: _StopState,
    initial: dict[str, int],
) -> int:
    """Launch and monitor one command in a fresh process group."""
    reserve_bytes = int(reserve_gib * GIB)
    try:
        before_start = _measure_all(watches)
    except _WatchFailure as exc:
        _emit(
            {
                "status": "error",
                "reason": "measurement_failure",
                "path": str(exc.path),
                "error": str(exc.error)[:180],
                "free_gib": _free_gib(exc.partial),
            }
        )
        return 2
    initial.update(before_start)
    low = _breach(before_start, reserve_bytes)
    if low is not None:
        path, free = low
        _emit(
            {
                "status": "blocked",
                "reason": "below_reserve",
                "path": path,
                "free_gib": _free_gib(before_start),
                "reserve_gib": reserve_gib,
                "hard_floor_breached": free < HARD_FLOOR_GIB * GIB,
                "command_started": False,
            }
        )
        return 2

    reason = _stop_reason(state, parent_pid)
    if reason is not None:
        _emit({"status": "stopped", "reason": reason, "command_started": False})
        return 2

    try:
        child = subprocess.Popen(command, start_new_session=True)
    except OSError as exc:
        _emit(
            {
                "status": "error",
                "reason": "command_start_failure",
                "error": f"{type(exc).__name__}: {exc}"[:180],
                "free_gib": _free_gib(initial),
            }
        )
        return 2

    tracker = _Tracker()
    pgid = child.pid
    latest = initial
    stop: dict[str, object] | None = None
    while True:
        stop = _stop_reason(state, parent_pid)
        if stop is not None:
            break

        try:
            latest = _measure_all(watches)
        except _WatchFailure as exc:
            stop = {
                "kind": "measurement_failure",
                "path": str(exc.path),
                "error": str(exc.error)[:180],
            }
            latest = exc.partial or latest
            break

        low = _breach(latest, reserve_bytes)
        if low is not None:
            path, free = low
            stop = {
                "kind": "below_reserve",
                "path": path,
                "free_gib": round(free / GIB, 2),
                "hard_floor_breached": free < HARD_FLOOR_GIB * GIB,
            }
            break

        try:
            processes = _process_snapshot()
        except _ProcessScanFailure as exc:
            stop = {"kind": "process_inspection_failure", "error": str(exc)[:180]}
            break
        tracker.observe(child.pid, processes)

        try:
            completed = _waitid_status(child.pid)
        except (OSError, ChildProcessError) as exc:
            stop = {"kind": "wait_failure", "error": type(exc).__name__}
            break

        if completed and not _has_live_work(child.pid, pgid, processes, tracker):
            try:
                returncode = child.wait(timeout=0)
            except subprocess.TimeoutExpired:
                time.sleep(interval)
                continue
            code = _normal_exit_code(returncode)
            _emit(
                {
                    "status": "ok" if code == 0 else "command_failed",
                    "free_gib": _free_gib(latest),
                    "reserve_gib": reserve_gib,
                    "command_exit": code,
                }
            )
            return code

        time.sleep(interval)

    cleanup = _terminate_group(child, pgid, tracker, interval)
    result: dict[str, object] = {
        "status": "stopped",
        "reason": stop,
        "free_gib": _free_gib(latest),
        "reserve_gib": reserve_gib,
        "cleanup": cleanup,
    }
    _emit(result)
    if not cleanup["verified"]:
        return 3
    if stop and stop.get("kind") == "signal" and state.signum is not None:
        return min(255, 128 + state.signum)
    return 2


def _parser() -> argparse.ArgumentParser:
    """Build the command-line interface."""
    parser = argparse.ArgumentParser(
        description="Run one command while monitoring free space on watched volumes.",
        allow_abbrev=False,
    )
    parser.add_argument("--watch", action="append", required=True, metavar="PATH")
    parser.add_argument("--check-only", action="store_true")
    parser.add_argument("--reserve-gib", type=float, default=3.5, metavar="GIB")
    parser.add_argument("--interval", type=float, default=0.5, metavar="SECONDS")
    parser.add_argument("command", nargs=argparse.REMAINDER)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """Validate options, check volumes, and optionally supervise one command."""
    parser = _parser()
    arguments = parser.parse_args(argv)
    command = list(arguments.command)
    if command[:1] == ["--"]:
        command = command[1:]

    if not math.isfinite(arguments.reserve_gib) or arguments.reserve_gib < HARD_FLOOR_GIB:
        parser.error("--reserve-gib must be finite and at least 3")
    if not math.isfinite(arguments.interval) or not 0.2 <= arguments.interval <= 2.0:
        parser.error("--interval must be between 0.2 and 2 seconds")
    if arguments.check_only and command:
        parser.error("--check-only does not accept a command")
    if not arguments.check_only and not command:
        parser.error("provide -- COMMAND args, or use --check-only")
    if not arguments.check_only and os.name != "posix":
        parser.error("controlled process groups require POSIX")
    if not arguments.check_only and not all(
        hasattr(os, name) for name in ("waitid", "P_PID", "WEXITED", "WNOHANG", "WNOWAIT")
    ):
        parser.error("this POSIX platform lacks non-reaping child status checks")

    try:
        state, previous_handlers = _install_handlers()
    except (OSError, ValueError) as exc:
        _emit({"status": "error", "reason": "signal_setup_failure", "error": type(exc).__name__})
        return 2
    parent_pid = os.getppid()
    try:
        try:
            watches, measurements = _prepare_watches(arguments.watch)
        except _WatchFailure as exc:
            _emit(
                {
                    "status": "error",
                    "reason": "measurement_failure",
                    "path": str(exc.path),
                    "error": str(exc.error)[:180],
                    "free_gib": _free_gib(exc.partial),
                }
            )
            return 2
        except (OSError, ValueError) as exc:
            _emit(
                {
                    "status": "error",
                    "reason": "watch_path_failure",
                    "error": f"{type(exc).__name__}: {exc}"[:180],
                }
            )
            return 2

        reserve_bytes = int(arguments.reserve_gib * GIB)
        low = _breach(measurements, reserve_bytes)
        if low is not None:
            path, free = low
            _emit(
                {
                    "status": "blocked",
                    "reason": "below_reserve",
                    "path": path,
                    "free_gib": _free_gib(measurements),
                    "reserve_gib": arguments.reserve_gib,
                    "hard_floor_breached": free < HARD_FLOOR_GIB * GIB,
                    "command_started": False,
                }
            )
            return 2

        if arguments.check_only:
            _emit(
                {
                    "status": "ok",
                    "mode": "check_only",
                    "free_gib": _free_gib(measurements),
                    "reserve_gib": arguments.reserve_gib,
                }
            )
            return 0

        try:
            _process_snapshot()
        except _ProcessScanFailure as exc:
            _emit({"status": "error", "reason": "process_inspection_failure", "error": str(exc)})
            return 2

        return _guarded_command(
            command,
            watches,
            arguments.reserve_gib,
            arguments.interval,
            parent_pid,
            state,
            measurements,
        )
    finally:
        _restore_handlers(previous_handlers)


if __name__ == "__main__":
    raise SystemExit(main())
