"""Load-bearing execution and selected-session compatibility boundaries."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest
from pydantic import ValidationError

from polisyos.core.artifacts import ArtifactRef
from polisyos.core.contracts.control import IngestRequest
from polisyos.core.contracts.fabric import EvidenceBundle, IngestionExecutionContext


def test_selected_replay_context_and_request_refuse_unbound_or_conflicting_views() -> None:
    selected = ArtifactRef(
        artifact_id="sha256:" + "a" * 64,
        kind="fabric.record_session",
        media_type="application/json",
        manifest_profile_sha256="sha256:" + "b" * 64,
    )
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
    admitted = IngestRequest(
        **request_inputs,
        replay_ref=str(selected.artifact_id),
        replay_selected_ref=selected,
    )
    assert admitted.replay_selected_ref == selected
    assert (
        IngestRequest(
            **request_inputs,
            replay_ref="sha256:" + "A" * 64,
            replay_selected_ref=selected,
        ).replay_selected_ref
        == selected
    )
    with pytest.raises(ValidationError, match="conflict"):
        IngestRequest(
            **request_inputs,
            replay_ref="sha256:" + "c" * 64,
            replay_selected_ref=selected,
        )
    with pytest.raises(
        ValidationError, match="replay_selected_ref_requires_record_session_profile"
    ):
        IngestRequest(
            **request_inputs,
            replay_ref="malformed",
            replay_selected_ref=selected.model_copy(update={"manifest_profile_sha256": None}),
        )
    with pytest.raises(ValidationError, match="ArtifactID must start with sha256"):
        IngestRequest(
            **request_inputs,
            replay_ref="malformed",
            replay_selected_ref=selected,
        )


def test_ordinary_legacy_wire_omits_new_optional_execution_and_selector_fields() -> None:
    request = IngestRequest(
        datasets=[{"connector_id": "source", "dataset_id": "rows"}], replay_ref="legacy-token"
    )
    payload = request.model_dump(mode="json")
    assert payload["replay_ref"] == "legacy-token"
    assert "replay_selected_ref" not in payload
    assert "execution_context" not in EvidenceBundle().model_dump(mode="json")


@pytest.mark.integration
def test_retained_ingest_uses_the_bound_artifact_id(monkeypatch: pytest.MonkeyPatch) -> None:
    """Reopen the actual request validator's selected canonical import."""
    host = sys.modules.get("_polisyos_early_host")
    if host is None:
        pytest.skip("requires the selected early authority launcher")
    from polisyos.runtime.quality import confidence_ledger as ledger

    host.handoff_if_ready()
    control = sys.modules[IngestRequest.__module__]
    ids = sys.modules["polisyos.core.artifacts.ids"]
    manifest = sys.modules[ArtifactRef.__module__]
    assert control._ArtifactID is manifest.ArtifactID is ids.ArtifactID
    assert "_ArtifactID" not in control.__all__
    assert "ArtifactID" not in vars(control)

    selected = ArtifactRef(
        artifact_id="sha256:" + "a" * 64,
        kind="fabric.record_session",
        media_type="application/json",
        manifest_profile_sha256="sha256:" + "b" * 64,
    )
    request = IngestRequest(
        datasets=[{"connector_id": "source", "dataset_id": "rows"}],
        replay_ref="sha256:" + "A" * 64,
        replay_selected_ref=selected,
    )
    assert request.replay_selected_ref is selected

    root = ledger._loaded_policy_engine_root()
    analysis = ledger._IntegrityAnalysisContext()
    token = ledger._ACTIVE_INTEGRITY_ANALYSIS.set(analysis)
    try:
        observed = ledger._n5_locked_optional_imports(root, analysis)
        assert observed is not None
        capture = observed.capture
        events = observed.events[(control.__name__, ids.__name__)]
        [event] = [item for item in events if item.requested_exports == ("ArtifactID",)]
        assert event.caller_code is capture.completed(control.__name__).code
        capture.assert_import_binding(
            event, provider_export="ArtifactID", importer_attribute="_ArtifactID"
        )
        closure = tuple(
            (module.__name__, Path(module.__file__).relative_to(root).as_posix())
            for module in (control, ids)
        )

        def project() -> str:
            value, _ = ledger._source_facade_runtime_projection(
                root, closure, n5_recorded_optional_imports=observed
            )
            return value

        expected = project()
        [binding] = [
            row
            for row in json.loads(expected)["bindings"]
            if row["facade"] == control.__name__ and row["export"] == "_ArtifactID"
        ]
        assert binding["provider"] == ids.__name__ and binding["attribute"] == "ArtifactID"
        assert binding["selected"] == "true"
        assert any(row["scope"] == "module_value" for row in binding["importers"])

        with monkeypatch.context() as mutation:
            mutation.setitem(vars(control), "_ArtifactID", object())
            with pytest.raises(ledger.ConfidenceLedgerError) as failure:
                project()
            assert failure.value.code == "canonical_loaded_runtime_mismatch"
            assert failure.value.detail == (
                "selected importer binding differs: polisyos.core.contracts.control._ArtifactID"
            ), failure.value.detail
        assert project() == expected
        assert capture.diagnostic().phase == "collecting"
        analysis.assert_sources_unchanged()
    finally:
        ledger._ACTIVE_INTEGRITY_ANALYSIS.reset(token)
