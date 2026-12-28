"""Public audit assembler errors module API."""

from __future__ import annotations

__all__ = [
    "AuditAssemblyError",
    "IncompleteAuditError",
    "IncompleteRunError",
    "RunNotFoundError",
    "UnsignedArtifactError",
]


class AuditAssemblyError(RuntimeError):
    """Base export error."""


class RunNotFoundError(AuditAssemblyError):
    """Run manifest not found."""


class IncompleteRunError(AuditAssemblyError):
    """Run not finalized."""


class IncompleteAuditError(AuditAssemblyError):
    """Dependency closure is incomplete.

    A bounded message supports ordinary logs. Complete status and repair detail
    stays available through the explicitly requested local diagnostic payload.
    """

    _MISSING_ARTIFACT_PREVIEW_LIMIT = 10
    _REPAIRABLE_STATUSES = frozenset({"missing", "missing_blob", "missing_manifest", "corrupted"})
    _TRAVERSAL_SKIP_STATUSES = frozenset({"skipped_max_depth", "skipped_timeout"})

    def __init__(
        self,
        message: str,
        *,
        artifact_statuses: tuple[tuple[str, str, str | None], ...] = (),
    ) -> None:
        """Create a refusal with optional internal repair locators.

        Args:
            message: Bounded diagnostic text for ordinary exception handling.
            artifact_statuses: Complete local unresolved set, omitted from the message.
        """
        self._artifact_statuses = tuple(artifact_statuses)
        super().__init__(message)

    @property
    def repair_artifact_ids(self) -> tuple[str, ...]:
        """Return IDs with a missing or corrupt artifact status for local repair."""
        return tuple(
            artifact_id
            for artifact_id, status, _profile_sha256 in self._artifact_statuses
            if status in self._REPAIRABLE_STATUSES
        )

    @property
    def repair_artifacts(self) -> tuple[tuple[str, str | None], ...]:
        """Return repairable IDs and manifest profiles to an authorized local caller."""
        return tuple(
            (artifact_id, profile_sha256)
            for artifact_id, status, profile_sha256 in self._artifact_statuses
            if status in self._REPAIRABLE_STATUSES
        )

    @property
    def artifact_statuses(self) -> tuple[tuple[str, str, str | None], ...]:
        """Return all unresolved IDs and traversal statuses to an authorized local caller."""
        return self._artifact_statuses

    @classmethod
    def for_incomplete_artifacts(
        cls, artifact_statuses: tuple[tuple[str, str, str | None], ...]
    ) -> IncompleteAuditError:
        """Build a bounded diagnostic from the complete unresolved closure set."""
        total = len(artifact_statuses)
        preview = artifact_statuses[: cls._MISSING_ARTIFACT_PREVIEW_LIMIT]
        omitted = total - len(preview)
        repairable = sum(status in cls._REPAIRABLE_STATUSES for _, status, _ in artifact_statuses)
        traversal_skipped = sum(
            status in cls._TRAVERSAL_SKIP_STATUSES for _, status, _ in artifact_statuses
        )
        other_unresolved = total - repairable - traversal_skipped
        displayed = ", ".join(f"{artifact_id}[{status}]" for artifact_id, status, _ in preview)
        message = (
            "Incomplete dependency closure "
            f"(total={total}, repairable={repairable}, traversal_skipped={traversal_skipped}, "
            f"other_unresolved={other_unresolved}, "
            f"omitted={omitted}, preview={len(preview)}): {displayed}"
        )
        return cls(message, artifact_statuses=artifact_statuses)

    def to_local_diagnostic(self) -> dict[str, object]:
        """Return complete local repair data for an explicitly requested CLI JSON response.

        Callers must keep this payload on an operator-controlled local surface;
        ordinary exception text intentionally contains only a bounded preview.
        """
        if not self._artifact_statuses:
            # Invalid traces and aborted traversals have no resolved node census.
            return {"code": "audit_incomplete", "message": str(self)}
        preview = self._artifact_statuses[: self._MISSING_ARTIFACT_PREVIEW_LIMIT]
        return {
            "code": "audit_dependency_closure_incomplete",
            "message": str(self),
            "total": len(self._artifact_statuses),
            "repairable": len(self.repair_artifact_ids),
            "traversal_skipped": sum(
                status in self._TRAVERSAL_SKIP_STATUSES for _, status, _ in self._artifact_statuses
            ),
            "other_unresolved": sum(
                status not in self._REPAIRABLE_STATUSES | self._TRAVERSAL_SKIP_STATUSES
                for _, status, _ in self._artifact_statuses
            ),
            "preview_count": len(preview),
            "omitted_from_preview": len(self._artifact_statuses) - len(preview),
            "preview": [
                {
                    "artifact_id": artifact_id,
                    "status": status,
                    "manifest_profile_sha256": profile_sha256,
                }
                for artifact_id, status, profile_sha256 in preview
            ],
            "repair_artifact_ids": list(self.repair_artifact_ids),
            "repair_artifacts": [
                {
                    "artifact_id": artifact_id,
                    "manifest_profile_sha256": profile_sha256,
                }
                for artifact_id, profile_sha256 in self.repair_artifacts
            ],
            "artifact_statuses": [
                {
                    "artifact_id": artifact_id,
                    "status": status,
                    "manifest_profile_sha256": profile_sha256,
                }
                for artifact_id, status, profile_sha256 in self._artifact_statuses
            ],
        }


class UnsignedArtifactError(AuditAssemblyError):
    """Strict signing policy failure."""
