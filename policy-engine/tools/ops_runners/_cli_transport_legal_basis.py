"""Read the exact local legal action basis for one indexed transport run."""

from __future__ import annotations

import json
import sys
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from polisyos.core.artifacts import ArtifactRef, FileSystemCAS
from polisyos.runtime.quality.legal_action_applicability import LegalActionTrust
from polisyos.runtime.quality.transport_legal_basis import (
    RuntimeTransportLegalBasisRead,
    RuntimeTransportRunSelection,
    read_runtime_transport_legal_basis,
)


class _RootedReadOnlyArtifactReader:
    """Expose the existing root to the run index without exposing CAS writes."""

    __slots__ = ("_reader", "root")

    def __init__(self, reader: Any, root: Path) -> None:
        self._reader = reader
        self.root = root

    def get_manifest_bytes(self, artifact_id: object) -> bytes:
        """Expose exact profile bytes through the read-only CAS facade."""
        if isinstance(artifact_id, Mapping):
            artifact_id = ArtifactRef.model_validate(artifact_id)
        return self._reader.get_raw_manifest_bytes(artifact_id)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._reader, name)


def run_transport_legal_basis_review(args: Any) -> int:
    """Reopen the indexed candidate run and one current trusted legal assessment."""
    from contextlib import redirect_stdout

    from polisyos.runtime.http.routes.runs import _conditional_transport_candidate_for_indexed_run
    from polisyos.runtime.http.services.run_index import RunIndexService

    with redirect_stdout(sys.stderr):
        try:
            store_reader = FileSystemCAS.open_existing_read_only_for_tenant(
                Path(args.cas_root),
                tenant_id=args.tenant_id,
                cell_id=args.cell_id,
            )
            scoped_store = _RootedReadOnlyArtifactReader(store_reader, Path(args.cas_root))
            trust = LegalActionTrust.model_validate_json(args.trust.read_bytes())
            assessment_ref = ArtifactRef.model_validate_json(args.assessment.read_bytes())
            run_index = RunIndexService(
                store=scoped_store,
                core_runs_root=Path(args.runs_dir),
            )
            indexed = run_index.get_run(args.run_id)
        except (OSError, TypeError, ValueError, KeyError, RuntimeError) as exc:
            print(f"ERROR: cannot select trusted inputs: {exc}", file=sys.stderr)
            return 2

        details = indexed.details
        if (
            details.manifest_ref is None
            or indexed.experiment_state_ref is None
            or details.finished_at is None
            or details.tenant_id is None
            or details.cell_id is None
            or details.tenant_id != args.tenant_id
            or details.cell_id != args.cell_id
        ):
            print("ERROR: the indexed run has no complete terminal scoped state.", file=sys.stderr)
            return 1

        run = RuntimeTransportRunSelection(
            run_id=indexed.run_id,
            tenant_id=details.tenant_id,
            cell_id=details.cell_id,
            status=details.status,
            finished_at=details.finished_at,
            manifest_ref=details.manifest_ref,
            final_state_ref=indexed.experiment_state_ref,
            root_artifacts=tuple(details.root_artifacts),
        )
        # Keep the existing Runtime consumer in the path. The quality reader
        # below then reopens and joins the exact refs; this coarse projection
        # alone never produces a positive legal basis.
        try:
            route_projection = _conditional_transport_candidate_for_indexed_run(
                indexed, store=scoped_store
            )
            if route_projection is None:
                result = RuntimeTransportLegalBasisRead(
                    status="blocked",
                    reason_code="indexed_run_candidate_reverification_failed",
                    run_id=indexed.run_id,
                    assessment_ref=assessment_ref,
                    run_manifest_ref=details.manifest_ref,
                    final_state_ref=indexed.experiment_state_ref,
                )
            else:
                result = read_runtime_transport_legal_basis(
                    scoped_store,
                    run=run,
                    assessment_ref=assessment_ref,
                    trust=trust,
                )
        except (OSError, TypeError, ValueError, KeyError, RuntimeError):
            result = RuntimeTransportLegalBasisRead(
                status="blocked",
                reason_code="runtime_transport_legal_basis_reverification_failed",
                run_id=indexed.run_id,
                assessment_ref=assessment_ref,
                run_manifest_ref=details.manifest_ref,
                final_state_ref=indexed.experiment_state_ref,
            )

    print(json.dumps(result.model_dump(mode="json"), ensure_ascii=True, indent=2, sort_keys=True))
    return 0 if result.status == "limited" else 1


__all__ = ["run_transport_legal_basis_review"]
