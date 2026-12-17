"""Load-bearing execution and selected-session compatibility boundaries."""

from __future__ import annotations

import sys

import pytest
from pydantic import ValidationError

from polisyos.core.artifacts import ArtifactRef
from polisyos.core.contracts.control import IngestRequest
from polisyos.core.contracts.fabric import EvidenceBundle, IngestionExecutionContext


def _selected_ref() -> ArtifactRef:
    return ArtifactRef(
        artifact_id="sha256:" + "a" * 64,
        kind="fabric.record_session",
        media_type="application/json",
        manifest_profile_sha256="sha256:" + "b" * 64,
    )


def test_selected_replay_context_and_request_require_bound_views() -> None:
    selected = _selected_ref()
    context = IngestionExecutionContext(
        mode="replay", capture_session_id="session", selected_record_session_ref=selected
    )
    assert IngestionExecutionContext.model_validate_json(context.model_dump_json()) == context
    with pytest.raises(ValidationError, match="selected_record_session"):
        IngestionExecutionContext(mode="replay", capture_session_id="session")
    with pytest.raises(ValidationError, match="completed_session"):
        IngestionExecutionContext(
            mode="record", capture_session_id="session", selected_record_session_ref=selected
        )

    request_inputs = {"datasets": [{"connector_id": "source", "dataset_id": "rows"}]}
    admitted = IngestRequest(**request_inputs, replay_selected_ref=selected)
    assert admitted.replay_selected_ref == selected
    with pytest.raises(
        ValidationError, match="replay_selected_ref_requires_record_session_profile"
    ):
        IngestRequest(
            **request_inputs,
            replay_selected_ref=selected.model_copy(update={"manifest_profile_sha256": None}),
        )
    with pytest.raises(
        ValidationError, match="replay_selected_ref_requires_record_session_profile"
    ):
        IngestRequest(
            **request_inputs,
            replay_selected_ref=selected.model_copy(update={"kind": "fabric.other"}),
        )
    with pytest.raises(ValidationError, match="replay_ref"):
        IngestRequest(**request_inputs, replay_ref=str(selected.artifact_id))


def test_ordinary_wire_omits_optional_execution_and_replay_selector_fields() -> None:
    request = IngestRequest(datasets=[{"connector_id": "source", "dataset_id": "rows"}])
    payload = request.model_dump(mode="json")
    assert "replay_ref" not in payload
    assert "replay_selected_ref" not in payload
    assert "execution_context" not in EvidenceBundle().model_dump(mode="json")


@pytest.mark.integration
def test_retained_ingest_uses_the_bound_artifact_ref_class() -> None:
    """Reopen the request's selected canonical artifact type under the host launcher."""
    host = sys.modules.get("_polisyos_early_host")
    if host is None:
        pytest.skip("requires the selected early authority launcher")
    host.handoff_if_ready()
    control = sys.modules[IngestRequest.__module__]
    manifest = sys.modules[ArtifactRef.__module__]
    assert control.ArtifactRef is manifest.ArtifactRef is ArtifactRef

    selected = _selected_ref()
    request = IngestRequest(
        datasets=[{"connector_id": "source", "dataset_id": "rows"}],
        replay_selected_ref=selected,
    )
    assert request.replay_selected_ref is selected
    with pytest.raises(ValidationError, match="replay_ref"):
        IngestRequest(
            datasets=[{"connector_id": "source", "dataset_id": "rows"}],
            replay_ref=str(selected.artifact_id),
        )
