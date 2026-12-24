"""Apply per-recipient job quotas inside the control store's existing writer transaction."""

from __future__ import annotations

import json
from collections import Counter
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

# Job leases cover an entire NL run. Individual calls still need their own
# adaptive provider, permission and spend admission at the dispatch boundary.
_MAX_WAITING = 32
_MAX_RUNNING = 8
_TENANT_WAITING = 8
_TENANT_RUNNING = 2
_WAIT = timedelta(seconds=60)
PROFILE_KEY = "nl_queue_profile_fingerprint"


def bind_profile(event: dict[str, Any], payload: Mapping[str, Any]) -> None:
    """Pin the selected profile before sealing the job creation event."""
    selected = payload.get("selected_llm_profile")
    selected_rows = payload.get("selected_llm_profiles")
    if selected is None and selected_rows is None:
        return
    if selected_rows is not None:
        raise ValueError("llm_multi_profile_comparison_not_orchestrated")
    profile = selected.get("profile_fingerprint") if isinstance(selected, Mapping) else None
    if not isinstance(profile, str) or not profile.strip():
        raise ValueError("nl_queue_profile_invalid")
    event[PROFILE_KEY] = profile


@dataclass(frozen=True, slots=True)
class QueueEntry:
    """One immutable queue identity joined to its current durable job state."""

    job_id: str
    profile: str
    tenant: str | None
    run_id: str
    running: bool
    deadline: datetime

    @classmethod
    def read(cls, row: Mapping[str, Any], created: datetime) -> QueueEntry:
        """Use the job creator's scope, never request-provided tenant or quota details."""
        event = json.loads(row["payload_json"])
        scope = event.get("execution_scope")
        tenant = scope.get("tenant_id") if isinstance(scope, dict) else None
        if (
            not isinstance(tenant, str)
            or not tenant.strip()
            or scope.get("status") != "established"
        ):
            tenant = None
        profile = event.get(PROFILE_KEY)
        if (
            not isinstance(profile, str)
            or not profile.strip()
            or not row["run_id"]
            or event.get("run_id") != row["run_id"]
            or event.get("job_id") != row["job_id"]
        ):
            raise ValueError("nl_queue_creation_binding_invalid")
        return cls(
            row["job_id"],
            profile,
            tenant,
            row["run_id"],
            row["state"] == "running",
            created + _WAIT,
        )

    def observation(self, *, status: str, reason: str | None = None) -> dict[str, Any]:
        """Expose waiting and refusal timing without including prompts or credentials."""
        return {
            "status": status,
            "deadline": self.deadline.isoformat(),
            "reason": reason,
            "retry_after_seconds": 5 if reason else None,
        }


class Occupancy:
    """Recompute capacity from durable states without retaining a second work queue."""

    def __init__(self, entries: list[QueueEntry]) -> None:
        self._running = Counter(e.profile for e in entries if e.running)
        self._active = Counter((e.profile, e.tenant) for e in entries if e.running)
        self._runs = {(e.tenant, e.run_id) for e in entries if e.running}
        self._waiting = Counter(e.profile for e in entries if not e.running)
        self._queued = Counter((e.profile, e.tenant) for e in entries if not e.running)

    def refusal(self, new: QueueEntry) -> str | None:
        """Count the new job, already inserted under the same writer lock."""
        if self._waiting[new.profile] > _MAX_WAITING:
            return "nl_profile_queue_full"
        if self._queued[new.profile, new.tenant] > _TENANT_WAITING:
            return "nl_tenant_queue_full"
        return None

    def blocked(self, entry: QueueEntry) -> bool:
        """A live or reclaimable lease already owns its slot."""
        return not entry.running and (
            self._running[entry.profile] >= _MAX_RUNNING
            or self._active[entry.profile, entry.tenant] >= _TENANT_RUNNING
            or (entry.tenant, entry.run_id) in self._runs
        )
