"""Importable spawn target for bounded-worker late-write tests."""

from __future__ import annotations

import os
import time
from typing import Any


def run_delayed_timeout_task_after_release(
    task: Any,
    authority_active: Any,
    deadline_monotonic: float,
    started: Any,
    release: Any,
    result_sender: Any,
) -> None:
    """Delay the real typed timeout worker until the parent chooses authority."""
    started.set()
    if not release.wait(timeout=10.0):
        result_sender.send(("error", "parent did not release the test worker"))
        result_sender.close()
        return
    try:
        from polisyos.scientist.orchestration.engine.runner._activity_worker import (
            run_node_task_in_timeout_worker_sync,
        )

        outcome = run_node_task_in_timeout_worker_sync(
            task,
            authority_active=authority_active,
            deadline_monotonic=deadline_monotonic,
        )
    except Exception as exc:
        result_sender.send(("error", f"{type(exc).__name__}: {exc}"))
    else:
        result_sender.send(("ok", outcome))
    finally:
        result_sender.close()


def run_held_timeout_worker_after_group_ready(
    _task: Any,
    result_channel: Any,
    group_ready: Any,
    _completion_time: Any,
    _deadline_monotonic: float,
    _authority_active: Any,
) -> None:
    """Create an owned group and remain alive until the parent reaps it."""
    result_channel.close_reader()
    os.setsid()
    group_ready.set()
    marker = os.environ.get("POLISYOS_TEST_TIMEOUT_WORKER_ENTRY")
    if marker:
        with open(marker, "w", encoding="utf-8") as handle:
            handle.write(f"{os.getpid()} {os.getppid()}")
    time.sleep(10.0)
    result_channel.close_writer()
