"""ReplayStore — CAS-backed persistence for record/replay sessions.

Bridges the APISimulator (test-level HTTP record/replay) with the CAS
storage layer for ingestion-level record/replay.

Record mode: APISimulator captures HTTP responses as SimulatorFixture
objects on disk → ReplayStore collects them into a RecordSession and
persists the session to CAS.

Replay mode: ReplayStore loads a RecordSession from CAS → writes
SimulatorFixture files to a temp directory → APISimulator serves them
in REPLAY mode (no network).
"""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from polisyos.common.logger import get_logger
from polisyos.core.artifacts import (
    artifact_manifest_profile_sha256,
    artifact_ref_for_manifest,
    load_core_json_artifact,
)
from polisyos.core.artifacts.manifest import ArtifactManifest, ArtifactRef, SchemaInfo
from polisyos.core.canon import CanonSpec

if TYPE_CHECKING:
    from pathlib import Path

    from polisyos.core.artifacts.protocol import ArtifactStore

logger = get_logger(__name__)


_SESSION_WIRE_KEYS = frozenset({"session_id", "fixtures", "connector_datasets", "recorded_at"})


def _require_nonempty_text(value: object, field: str) -> str:
    if type(value) is not str or not value.strip():
        raise ValueError(f"record_session_{field}_invalid")
    return value


def _require_aware_timestamp(value: object, field: str) -> None:
    if type(value) is not str or not value.strip():
        raise ValueError(f"record_session_{field}_invalid")
    normalized = value[:-1] + "+00:00" if value.endswith("Z") else value
    try:
        parsed = datetime.fromisoformat(normalized)
    except ValueError as exc:
        raise ValueError(f"record_session_{field}_invalid") from exc
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise ValueError(f"record_session_{field}_must_be_aware")


def _validate_current_record_session_payload(data: object) -> None:
    """Require the exact v2 session envelope and request-bound fixture bytes."""
    if type(data) is not dict or set(data) != _SESSION_WIRE_KEYS:
        raise ValueError("record_session_payload_invalid")
    _require_nonempty_text(data["session_id"], "session_id")
    _require_aware_timestamp(data["recorded_at"], "recorded_at")

    connector_datasets = data["connector_datasets"]
    if type(connector_datasets) is not list:
        raise ValueError("record_session_connector_datasets_invalid")
    declared: set[tuple[str, str]] = set()
    for entry in connector_datasets:
        if type(entry) is not dict or set(entry) != {"connector_id", "dataset_id"}:
            raise ValueError("record_session_connector_dataset_shape_invalid")
        namespace = (
            _require_nonempty_text(entry["connector_id"], "connector_id"),
            _require_nonempty_text(entry["dataset_id"], "dataset_id"),
        )
        if namespace in declared:
            raise ValueError("record_session_connector_dataset_duplicate")
        declared.add(namespace)

    fixtures = data["fixtures"]
    if type(fixtures) is not list:
        raise ValueError("record_session_fixtures_invalid")
    from polisyos.fabric.connectors.testing.simulator import SimulatorFixture

    request_keys: set[tuple[str, str, str]] = set()
    for item in fixtures:
        if type(item) is not dict:
            raise ValueError("record_session_fixture_v2_shape_mismatch")
        try:
            fixture = SimulatorFixture.from_dict(item)
        except ValueError as exc:
            if str(exc) == "replay_fixture_schema_unsupported":
                raise ValueError("record_session_fixture_v2_shape_mismatch") from exc
            raise ValueError("record_session_request_identity_invalid") from exc
        except (KeyError, TypeError) as exc:
            raise ValueError("record_session_request_identity_invalid") from exc
        namespace = (fixture.connector_id, fixture.dataset_id)
        key = (*namespace, fixture.request_hash)
        if key in request_keys:
            raise ValueError("record_session_request_hash_ambiguous")
        request_keys.add(key)
        if declared and namespace not in declared:
            raise ValueError("record_session_fixture_namespace_undeclared")


# ---------------------------------------------------------------------------
# Data objects
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class RecordSession:
    """All captured HTTP fixtures from a single ingestion run."""

    session_id: str
    fixtures: list[dict[str, Any]] = field(default_factory=list)
    connector_datasets: list[dict[str, str]] = field(default_factory=list)
    recorded_at: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> RecordSession:
        """Decode only a complete request-bound session."""
        _validate_current_record_session_payload(data)
        return cls(**data)


# ---------------------------------------------------------------------------
# ReplayStore
# ---------------------------------------------------------------------------


class ReplayStore:
    """Persistence layer for record/replay sessions in CAS."""

    def __init__(self, store: ArtifactStore) -> None:
        self._store = store

    def validate_record_session_evidence(
        self, session_id: str, evidence_ref: ArtifactRef | None
    ) -> None:
        """Resolve exact evidence bytes and require them to bind the recorded capture."""
        from polisyos.fabric.ingestion._source_evidence_schema import load_source_evidence_bundle

        if evidence_ref is None:
            return
        if (
            evidence_ref.kind != "fabric.evidence_bundle"
            or evidence_ref.media_type != "application/json"
            or evidence_ref.manifest_profile_sha256 is None
        ):
            raise ValueError("record_session_requires_selected_evidence")
        try:
            evidence_manifest = self._store.get_manifest(evidence_ref)
        except FileNotFoundError as exc:
            raise ValueError("record_session_selected_evidence_unavailable") from exc
        if (
            evidence_manifest.artifact_id != evidence_ref.artifact_id
            or evidence_manifest.kind != evidence_ref.kind
            or evidence_manifest.media_type != evidence_ref.media_type
            or artifact_manifest_profile_sha256(evidence_manifest)
            != evidence_ref.manifest_profile_sha256
            or not self._store.verify(evidence_ref).ok
        ):
            raise ValueError("record_session_selected_evidence_integrity_failed")
        evidence, _ = load_source_evidence_bundle(
            self._store, evidence_ref, require_selected_profile=True
        )
        if (
            evidence.execution_context is None
            or evidence.execution_context.mode != "record"
            or evidence.execution_context.capture_session_id != session_id
        ):
            raise ValueError("record_session_capture_evidence_mismatch")

    def save_record_session(
        self, session: RecordSession, *, evidence_ref: ArtifactRef | None = None
    ) -> ArtifactRef:
        """Persist a RecordSession to CAS as a JSON artifact."""
        from polisyos.core.artifacts import input_ref_from_artifact_ref
        from polisyos.core.artifacts.write_contract import ArtifactWriteOptions

        _validate_current_record_session_payload(session.to_dict())
        self.validate_record_session_evidence(session.session_id, evidence_ref)

        expected_inputs = (
            [input_ref_from_artifact_ref(evidence_ref, role="fabric.ingestion.evidence")]
            if evidence_ref is not None
            else []
        )
        ref = self._store.put_json(
            session.to_dict(),
            ArtifactWriteOptions(
                kind="fabric.record_session",
                media_type="application/json",
                schema=SchemaInfo(
                    name="polisyos.fabric.RecordSession",
                    version="2.0",
                ),
                inputs=expected_inputs or None,
            ),
            canon_spec=CanonSpec(forbid_floats=False),
            return_selected_profile=True,
        )
        manifest = self._store.get_manifest(ref)
        if list(manifest.inputs or []) != expected_inputs:
            raise ValueError("record_session_lineage_write_mismatch")
        if self.load_record_session(ref) != session:
            raise ValueError("record_session_selected_payload_mismatch")
        return ref

    def resolve_record_session_ref(self, selector: ArtifactRef) -> ArtifactRef:
        """Resolve only an explicit selected v2 manifest profile."""
        if (
            not isinstance(selector, ArtifactRef)
            or selector.kind != "fabric.record_session"
            or selector.media_type != "application/json"
            or selector.manifest_profile_sha256 is None
        ):
            raise ValueError("record_session_selection_required")
        try:
            manifest = self._store.get_manifest(selector)
        except FileNotFoundError as exc:
            raise ValueError("record_session_selected_profile_mismatch") from exc
        profile = artifact_manifest_profile_sha256(manifest)
        if profile != selector.manifest_profile_sha256:
            raise ValueError("record_session_selected_profile_mismatch")
        if (
            manifest.artifact_id != selector.artifact_id
            or manifest.kind != selector.kind
            or manifest.media_type != selector.media_type
        ):
            raise ValueError("record_session_selected_identity_mismatch")
        schema = manifest.artifact_schema
        if (
            schema is None
            or schema.name != "polisyos.fabric.RecordSession"
            or schema.version != "2.0"
        ):
            raise ValueError("record_session_schema_unsupported")
        if not self._store.verify(selector).ok:
            raise ValueError("record_session_integrity_failed")
        return artifact_ref_for_manifest(manifest)

    def _validate_record_session_lineage(self, manifest: ArtifactManifest, session_id: str) -> None:
        """Verify any evidence edge against its exact selected manifest profile."""
        inputs = list(manifest.inputs or [])
        if not inputs:
            return
        if (
            len(inputs) != 1
            or inputs[0].role != "fabric.ingestion.evidence"
            or inputs[0].manifest_profile_sha256 is None
        ):
            raise ValueError("record_session_lineage_invalid")
        edge = inputs[0]
        self.validate_record_session_evidence(
            session_id,
            ArtifactRef(
                artifact_id=edge.artifact_id,
                kind="fabric.evidence_bundle",
                media_type="application/json",
                manifest_profile_sha256=edge.manifest_profile_sha256,
            ),
        )

    def load_record_session(self, selector: ArtifactRef) -> RecordSession:
        """Load a selected v2 session after byte, profile, payload, and lineage checks."""
        selected = self.resolve_record_session_ref(selector)
        manifest = self._store.get_manifest(selected)
        data = load_core_json_artifact(self._store, selected)
        session = RecordSession.from_dict(data)
        self._validate_record_session_lineage(manifest, session.session_id)
        return session

    def build_replay_fixture_dir(
        self,
        session: RecordSession,
        target: Path,
    ) -> Path:
        """Write SimulatorFixture files to target dir in APISimulator layout.

        Layout: target/<connector_id>/<dataset_id>/<request_hash>.json
        """
        from polisyos.fabric.connectors.testing.simulator import (
            SimulatorFixture,
            _fixture_path_for_namespace,
        )

        paths: list[Path] = []
        for row in session.fixtures:
            paths.append(
                _fixture_path_for_namespace(
                    target, row["connector_id"], row["dataset_id"], row["request_hash"]
                )
            )
        _validate_current_record_session_payload(session.to_dict())
        for row, fixture_path in zip(session.fixtures, paths, strict=True):
            SimulatorFixture.from_dict(row).write(fixture_path)

        return target


def collect_fixtures_from_dir(fixture_root: Path) -> list[dict[str, Any]]:
    """Collect all SimulatorFixture JSON files from a fixture directory tree.

    Scans the APISimulator layout: fixture_root/<connector_id>/<dataset_id>/<hash>.json
    Returns a list of fixture dicts suitable for RecordSession.fixtures.
    """
    from polisyos.fabric.connectors.testing.simulator import SimulatorFixture

    fixtures: list[dict[str, Any]] = []
    if not fixture_root.exists():
        return fixtures

    for json_file in sorted(fixture_root.rglob("*.json")):
        try:
            fixture = SimulatorFixture.read(json_file)
            fixtures.append(fixture.to_dict())
        except (json.JSONDecodeError, KeyError) as exc:
            logger.warning("Skipping invalid fixture %s: %s", json_file, exc)

    return fixtures


def make_record_session(
    *,
    session_id: str,
    fixture_root: Path,
    connector_datasets: list[dict[str, str]] | None = None,
) -> RecordSession:
    """Build a RecordSession from collected fixtures on disk."""
    fixtures = collect_fixtures_from_dir(fixture_root)
    return RecordSession(
        session_id=session_id,
        fixtures=fixtures,
        connector_datasets=connector_datasets or [],
        recorded_at=datetime.now(UTC).isoformat(),
    )


__all__ = [
    "RecordSession",
    "ReplayStore",
    "collect_fixtures_from_dir",
    "make_record_session",
]
