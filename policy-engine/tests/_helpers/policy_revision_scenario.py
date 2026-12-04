"""Round-trip an exact candidate edition through the protected editor endpoints."""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import TYPE_CHECKING

from polisyos.core.security import tenant_scope
from polisyos.runtime.http.services.control.policy_revision import (
    PolicyRevisionLocator,
    PolicyRevisionPreview,
    PolicyRevisionRead,
)
from polisyos.scientist.policy_design import read_current_policy_comparison

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping

    from fastapi.testclient import TestClient
    from httpx import Response

    from polisyos.core.artifacts import ArtifactRef, FileSystemCAS
    from polisyos.runtime.http.services.control.policy_revision import (
        PolicyRevisionDocument,
        PolicyRevisionEnrollment,
    )
    from polisyos.scientist.policy_design.current_policy import PolicyComparison


@dataclass(frozen=True)
class PolicyRevisionHistory:
    """Stored candidate reads and the deciding conflict and import outcomes."""

    original: PolicyRevisionRead
    editorial: PolicyRevisionRead
    material_preview: PolicyRevisionPreview
    material: PolicyRevisionRead
    recovered: PolicyRevisionRead
    historic: PolicyRevisionRead
    stale_code: str
    foreign_code: str
    changed_scope_code: str
    copied_citation_code: str
    unsupported_media_status: int


def _read(response: Response) -> PolicyRevisionRead:
    assert response.status_code == 200, response.text
    assert response.headers.get("cache-control") == "no-store"
    return PolicyRevisionRead.model_validate_json(response.text)


def _preview(
    client: TestClient,
    path: str,
    headers: Mapping[str, str],
    document: PolicyRevisionDocument,
    *,
    editable_file: bool = False,
) -> PolicyRevisionPreview:
    origin = "editable_document" if editable_file else "form"
    response = client.post(
        f"{path}/preview",
        json={"origin": origin, "document": document.model_dump_json(indent=2)},
        headers=headers,
    )
    assert response.status_code == 200, response.text
    assert response.headers.get("cache-control") == "no-store"
    return PolicyRevisionPreview.model_validate_json(response.text)


def _confirm(
    client: TestClient,
    path: str,
    headers: Mapping[str, str],
    preview: PolicyRevisionPreview,
) -> Response:
    return client.post(
        f"{path}/confirm",
        json=preview.preview.model_dump(mode="json"),
        headers=headers,
    )


def exercise_policy_revision_history(
    client_factory: Callable[[], TestClient],
    *,
    run_id: str,
    comparison: ArtifactRef,
    writer: Mapping[str, str],
    concurrent_writer: Mapping[str, str],
    reader: Mapping[str, str],
) -> PolicyRevisionHistory:
    """Reopen the selected district-access baseline and prove its edit history.

    The factory provisions separate Runtime clients with the same on-disk
    enrollment. The comparison comes from the producer's terminal run rather
    than being created as test preparation for the editor.
    """
    path = f"/api/v1/control/policy-revisions/{run_id}"
    with client_factory() as client:
        original = _read(client.get(path, headers=writer))
        assert original.document.run_id == run_id
        assert original.comparison == PolicyRevisionLocator.selected(comparison)
        assert original.document.base_edition == 1
        assert original.document.maximum_wait_days == 2
        assert original.authority_purpose == "local_candidate_design"
        assert original.can_edit

        whitespace = _preview(client, path, writer, original.document, editable_file=True)
        assert whitespace.effect == "unchanged"
        assert _read(_confirm(client, path, writer, whitespace)) == original

        titled = original.document.model_copy(update={"title": "District access working review"})
        presentation = _preview(client, path, writer, titled)
        assert presentation.effect == "editorial"
        editorial = _read(_confirm(client, path, writer, presentation))
        assert editorial.document.base_edition == 2
        assert editorial.document.title == titled.title
        assert editorial.comparison == original.comparison
        assert editorial.outcome == original.outcome

        edit = editorial.document.model_copy(update={"maximum_wait_days": 20})
        material_preview = _preview(client, path, writer, edit, editable_file=True)
        assert material_preview.effect == "recalculation"
        assert material_preview.affected_readers == ("case_reviewer", "decision_reader")
        assert material_preview.before == editorial.document
        assert _read(client.get(path, headers=writer)) == editorial

    with client_factory() as client:
        conflicting = editorial.document.model_copy(update={"maximum_wait_days": 12})
        delayed = _preview(client, path, concurrent_writer, conflicting)
        foreign = _confirm(client, path, concurrent_writer, material_preview)
        assert foreign.status_code == 403
        assert foreign.json()["code"] == "policy_revision_preview_actor_mismatch"

    with client_factory() as client:
        material = _read(_confirm(client, path, writer, material_preview))
        assert material.document.base_edition == 3
        assert material.predecessor_edition == 2
        assert material.document.maximum_wait_days == 20
        assert material.comparison != editorial.comparison
        assert material.outcome.selected_cases == editorial.outcome.selected_cases
        assert material.outcome.completed_cases < editorial.outcome.completed_cases
        assert material.outcome.next_action
        assert (
            "candidate_timing_requires_process_owner_confirmation" in material.outcome.limitations
        )
        assert _read(_confirm(client, path, writer, material_preview)) == material

    with client_factory() as client:
        stale = _confirm(client, path, concurrent_writer, delayed)
        assert stale.status_code == 409
        assert stale.json()["code"] == "policy_revision_stale_base"
        current_base = _read(client.get(path, headers=concurrent_writer)).document.base
        assert current_base == material.document.base

        corrected = material.document.model_copy(update={"maximum_wait_days": 12})
        repaired = _preview(client, path, concurrent_writer, corrected)
        recovered = _read(_confirm(client, path, concurrent_writer, repaired))
        assert recovered.document.base_edition == 4
        assert recovered.predecessor_edition == 3
        assert recovered.document.maximum_wait_days == 12
        assert recovered.comparison != material.comparison
        assert recovered.outcome.completed_cases > material.outcome.completed_cases

        foreign_scope = recovered.document.model_copy(update={"district": "south"})
        shifted = client.post(
            f"{path}/preview",
            json={"origin": "editable_document", "document": foreign_scope.model_dump_json()},
            headers=concurrent_writer,
        )
        assert shifted.status_code == 409
        assert shifted.json()["code"] == "policy_revision_base_or_target_mismatch"
        borrowed = {
            **recovered.document.model_dump(mode="json"),
            "copied_citation": original.comparison.model_dump(mode="json"),
            "maximum_wait_days": 15,
        }
        refused = client.post(
            f"{path}/preview",
            json={"origin": "editable_document", "document": json.dumps(borrowed)},
            headers=concurrent_writer,
        )
        assert refused.status_code == 409
        unsupported = client.post(
            f"{path}/preview",
            json={
                "origin": "editable_document",
                "document": "{}",
                "media_type": "application/vnd.ms-word.document.macroEnabled.12",
            },
            headers=concurrent_writer,
        )
        assert unsupported.status_code == 422

    with client_factory() as cold:
        historic = _read(cold.get(path, headers=reader, params={"revision": 1}))
        assert historic.document == original.document
        assert historic.comparison == original.comparison
        assert historic.outcome == original.outcome
        assert historic.current_edition == 4
        assert not historic.can_edit
        assert _read(cold.get(path, headers=reader, params={"revision": 3})).comparison == (
            material.comparison
        )
        current = _read(cold.get(path, headers=reader))
        assert current.document == recovered.document
        assert current.comparison == recovered.comparison
        assert current.outcome == recovered.outcome
        assert not current.can_edit

    return PolicyRevisionHistory(
        original=original,
        editorial=editorial,
        material_preview=material_preview,
        material=material,
        recovered=recovered,
        historic=historic,
        stale_code=stale.json()["code"],
        foreign_code=foreign.json()["code"],
        changed_scope_code=shifted.json()["code"],
        copied_citation_code=refused.json()["code"],
        unsupported_media_status=unsupported.status_code,
    )


def reconcile_policy_revision_effects(
    history: PolicyRevisionHistory,
    *,
    store: FileSystemCAS,
    enrollment: PolicyRevisionEnrollment,
) -> tuple[str, ...]:
    """Recompute both comparisons and return the unaffected variant IDs."""

    def open_comparison(locator: PolicyRevisionLocator) -> PolicyComparison:
        comparison = read_current_policy_comparison(
            store,
            locator.ref("scientist.current_policy_comparison"),
            trust=enrollment.trust,
        ).comparison
        assert comparison is not None
        assert comparison.request.case_id == enrollment.case_id
        return comparison

    with tenant_scope(None, tenant_id=enrollment.tenant_id, cell_id=enrollment.cell_id):
        old = open_comparison(history.original.comparison)
        changed = open_comparison(history.material.comparison)
        recovered = open_comparison(history.recovered.comparison)
    variant = enrollment.variant_id
    left = {scenario.variant_id: scenario for scenario in old.scenarios}
    right = {scenario.variant_id: scenario for scenario in changed.scenarios}
    final = {scenario.variant_id: scenario for scenario in recovered.scenarios}
    assert left.keys() == right.keys() == final.keys()
    unaffected = tuple(sorted(set(left) - {variant}))
    assert all(left[key] == right[key] == final[key] for key in unaffected)

    before_scope = history.original.document
    for comparison, served, expected in (
        (old, history.original, 2),
        (changed, history.material, 20),
        (recovered, history.recovered, 12),
    ):
        selected = next(item for item in comparison.scenarios if item.variant_id == variant)
        stage = selected.stage_change
        assert stage is not None and stage.maximum_wait_days == expected
        assert (stage.district, stage.group, stage.channel) == (
            before_scope.district,
            before_scope.group,
            before_scope.channel,
        )
        assert all(stage.applies(row.scope) for row in selected.altered_cases)
        assert selected.next_action == served.outcome.next_action
        assert set(comparison.findings) <= set(served.outcome.limitations)
        outcomes = [row.outcome for row in selected.scoped_outcomes if stage.applies(row.scope)]
        assert sum(row.completed for row in outcomes) == served.outcome.completed_cases
    return unaffected
