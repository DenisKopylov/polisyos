"""Exercise deployment selection through real segmented publication and HTTP reads."""

from dataclasses import replace
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from polisyos.runtime.http.artifact_handoff import DecisionGradeSegmentBinding
from polisyos.runtime.http.execution_policy import RuntimeBootstrapError
from polisyos.scientist.publishing import OutputAudience
from tests.unit.runtime.http.test_decision_grade_segmented_delivery import (
    _build_segmented_publication,
)


def test_deployment_selects_exact_segmented_decision_before_open(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Ambiguous and unselected versions cannot be supplied by a client."""
    case, ref, _, profile, (owner, limits) = _build_segmented_publication(tmp_path, monkeypatch)
    selection = DecisionGradeSegmentBinding(
        ref=ref,
        owner_key=owner,
        packet_ref=case.packet_ref,
        audience=OutputAudience.PUBLIC,
        segmented_profile=profile,
        read_limits=limits,
    )
    unbound = ref.model_copy(update={"manifest_profile_sha256": None})
    for invalid in ((selection, selection), (replace(selection, ref=unbound),)):
        with pytest.raises(RuntimeBootstrapError, match="Invalid segmented decision selection"):
            case.make_app(decision_segment_bindings=invalid)
    # The same content id is insufficient. A different packet view cannot
    # become current via the public report's intentionally unqualified id.
    alternative = "sha256:" + "0" * 64
    assert case.packet_ref.manifest_profile_sha256 != alternative
    other_packet = case.packet_ref.model_copy(update={"manifest_profile_sha256": alternative})
    with case.client(
        decision_segment_bindings=(replace(selection, packet_ref=other_packet),)
    ) as client:
        refused = client.get(
            f"/api/v1/artifacts/{ref.artifact_id}/content",
            params={"manifest_profile_sha256": ref.manifest_profile_sha256},
            headers={"Authorization": f"Bearer {case.bearer}"},
        )
        assert refused.status_code == 403, refused.text
        assert refused.json()["code"] == "decision_grade_delivery_not_current"
        assert "current_card" not in refused.text
    app = case.make_app(decision_segment_bindings=(selection,))
    with TestClient(app, client=("127.0.0.1", 50100)) as client:
        response = client.get(
            f"/api/v1/artifacts/{ref.artifact_id}/content",
            params={"manifest_profile_sha256": ref.manifest_profile_sha256},
            headers={"Authorization": f"Bearer {case.bearer}"},
        )
        assert response.status_code == 200, response.text
        preview = response.json()["artifact"]["preview"]
        assert set(preview) == {"storage", "current_card"}
        assert preview["storage"] == "segmented" and preview["current_card"]
