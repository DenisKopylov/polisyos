"""Exercise an exact editable candidate on the ordinary authorized HTTP surface."""

from __future__ import annotations

import hashlib
import json
import sqlite3
from contextlib import contextmanager
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import Encoding, NoEncryption, PrivateFormat
from fastapi.testclient import TestClient

from polisyos.core.artifacts import FileSystemCAS
from polisyos.core.registry import build_default_registry_bundle
from polisyos.core.run.context import RunContext
from polisyos.core.security import (
    CellRegistry,
    CellSpec,
    CellTier,
    PolicyOSRole,
    SPIFFEIdentityProvider,
    TenantSpec,
    tenant_scope,
)
from polisyos.runtime.http.app import create_runtime_api_app
from polisyos.runtime.http.permissions import RuntimePermission
from polisyos.runtime.http.routes import policy_revision as revision_routes
from polisyos.runtime.http.services.control import policy_revision as revision_service
from polisyos.runtime.http.services.control.policy_revision import (
    PolicyRevisionBranch,
    PolicyRevisionConfigurationError,
    PolicyRevisionEnrollment,
    PolicyRevisionLocator,
    PolicyRevisionOfflineAuthority,
    PolicyRevisionOfflineGrant,
    PolicyRevisionPreview,
    PolicyRevisionRead,
    PolicyRevisionService,
    PolicyRevisionSubmission,
)
from polisyos.runtime.http.services.organization_appointments import (
    OrganizationAppointment,
    SignedOrganizationAppointment,
)
from polisyos.runtime.http.services.organization_authority import (
    MembershipGroupBinding,
    OrganizationAuthorityLedger,
    OrganizationAuthorityUnavailable,
    OrganizationMembershipEvent,
    OrganizationMembershipSource,
    OrganizationPrincipal,
    SignedOrganizationMembership,
)
from polisyos.scientist.policy_design import compare_current_policy, read_current_policy_comparison
from tests._helpers.current_policy import persist_district_access_fixture
from tests._helpers.organization_mandates import collection_action, mandate_trust, with_delegation
from tests._helpers.runtime_http import _finalize_fixture_run
from tests.unit.runtime.http.test_temporary_artifact_grants import _LocalPolicy

if TYPE_CHECKING:
    from fastapi import FastAPI
    from httpx import Response

    from polisyos.core.artifacts import ArtifactRef

_REPO = Path(__file__).resolve().parents[4]
_RUN = "R_policy_revision_district_access"
_API = f"/api/v1/control/policy-revisions/{_RUN}"
_TENANT = "0f828d0d-8949-4993-84cf-2f75c5d08582"
_CELL = "019ad511-8a50-7ca0-8fa4-f9db4c120001"
_ISSUER = "https://local-revision.test/issuer"
_AUDIENCE = "polisyos-web"
_KEY_ID = "policy-revision-test"
_AUTHOR = "local-policy-author"
_OTHER = "independent-policy-editor"
_READER = "independent-policy-reader"


def _app(
    root: Path,
    provider: SPIFFEIdentityProvider,
    *,
    organization: OrganizationAuthorityLedger | None = None,
) -> FastAPI:
    registry = CellRegistry()
    cell = CellSpec(cell_id=_CELL, tier=CellTier.SHARED, region="us-gov-west-1")
    registry.register_cell(cell)
    registry.register_tenant(
        TenantSpec(tenant_id=_TENANT, name=_TENANT, region=cell.region), cell.cell_id
    )
    return create_runtime_api_app(
        cas_root=root / "cas",
        core_runs_root=root / "runs",
        repo_root=_REPO,
        enable_security_middlewares=True,
        identity_provider=provider,
        cell_registry=registry,
        opa_client=_LocalPolicy(),
        allow_fixture_identity=False,
        organization_authority=organization,
    )


def seed_policy_revision_case(
    root: Path,
    *,
    cas_root: Path | None = None,
    runs_root: Path | None = None,
    registry_bundle: ArtifactRef | None = None,
    tenant_id: str = _TENANT,
    cell_id: str = _CELL,
    run_id: str = _RUN,
    reader_subjects: frozenset[str] = frozenset({_AUTHOR, _OTHER, _READER}),
    editor_subjects: frozenset[str] = frozenset({_AUTHOR, _OTHER}),
) -> Path:
    """Persist an actual signed comparison and the local operator's enrollment file."""
    store = FileSystemCAS(cas_root or root / "cas", tenant_id=tenant_id, cell_id=cell_id)
    run_dir = (runs_root or root / "runs") / run_id
    with tenant_scope(None, tenant_id=tenant_id, cell_id=cell_id):
        fixture = persist_district_access_fixture(store)
        original = compare_current_policy(store, fixture.request, trust=fixture.rules.trust)
        if registry_bundle is None:
            registry_bundle = build_default_registry_bundle(
                store, return_selected_profile=True
            ).bundle_ref
        run = RunContext.start(
            store=store,
            registry_bundle=registry_bundle,
            run_dir=run_dir,
            run_id=run_id,
            tenant_id=tenant_id,
            cell_id=cell_id,
        )
        run.add_output(original)
        _finalize_fixture_run(run, tenant_id=tenant_id, cell_id=cell_id, status="completed")
    profile = PolicyRevisionEnrollment(
        run_id=run_id,
        tenant_id=tenant_id,
        cell_id=cell_id,
        case_id=fixture.request.case_id,
        variant_id="repair-intake",
        initial_comparison=PolicyRevisionLocator.selected(original),
        trust=fixture.rules.trust,
        reader_subjects=reader_subjects,
        editor_subjects=editor_subjects,
    )
    root.mkdir(parents=True, exist_ok=True)
    profile_file = root / "policy-revision-enrollment.json"
    profile_file.write_text(profile.model_dump_json(indent=2), encoding="utf-8")
    return profile_file


def _access_headers(key: Ed25519PrivateKey, subject: str) -> dict[str, str]:
    now = datetime.now(UTC)
    token = jwt.encode(
        {
            "iss": _ISSUER,
            "aud": _AUDIENCE,
            "sub": subject,
            "tenant_id": _TENANT,
            "cell_id": _CELL,
            "realm_access": {"roles": ["polisyos_admin"]},
            "amr": ["otp"],
            "jti": f"policy-revision-{subject}",
            "iat": now - timedelta(seconds=1),
            "exp": now + timedelta(hours=1),
        },
        key,
        algorithm="EdDSA",
        headers={"kid": _KEY_ID},
    )
    return {"Authorization": f"Bearer {token}", "X-Tenant-ID": _TENANT}


def _read(response: Response) -> PolicyRevisionRead:
    assert response.status_code == 200, response.text
    assert response.headers["Cache-Control"] == "no-store"
    return PolicyRevisionRead.model_validate_json(response.text)


def _preview(
    client: TestClient,
    selected: PolicyRevisionRead,
    *,
    editable_file: Path | None = None,
    headers: dict[str, str] | None = None,
) -> PolicyRevisionPreview:
    if editable_file is not None:
        command = PolicyRevisionSubmission(
            origin="editable_document", document=editable_file.read_text(encoding="utf-8")
        )
    else:
        command = PolicyRevisionSubmission(
            origin="form",
            document=selected.document.model_copy(
                update={"title": "Open district-access review"}
            ).model_dump_json(),
        )
    response = client.post(f"{_API}/preview", json=command.model_dump(mode="json"), headers=headers)
    assert response.status_code == 200, response.text
    assert response.headers["Cache-Control"] == "no-store"
    return PolicyRevisionPreview.model_validate_json(response.text)


def _comparison_ids(root: Path) -> set[str]:
    return {
        data["artifact_id"]
        for manifest in (root / "cas" / "artifacts" / "sha256").glob("*/*/*.manifest.json")
        if (data := json.loads(manifest.read_bytes()))["kind"]
        == "scientist.current_policy_comparison"
    }


def test_revision_configuration_is_explicit_and_fails_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = FileSystemCAS(tmp_path / "cas")
    monkeypatch.delenv("POLISYOS_POLICY_REVISION_PROFILE_FILE", raising=False)
    monkeypatch.delenv("POLISYOS_POLICY_REVISION_SQLITE_PATH", raising=False)
    assert PolicyRevisionService.from_environment(store=store) is None
    path = tmp_path / "editor.sqlite3"
    monkeypatch.setenv("POLISYOS_POLICY_REVISION_SQLITE_PATH", str(path))
    with pytest.raises(PolicyRevisionConfigurationError, match="Select both"):
        PolicyRevisionService.from_environment(store=store)
    profile = tmp_path / "profile.json"
    profile.write_text('{"run_id":"bad","run_id":"duplicate"}', encoding="utf-8")
    monkeypatch.setenv("POLISYOS_POLICY_REVISION_PROFILE_FILE", str(profile))
    with pytest.raises(PolicyRevisionConfigurationError, match="could not be opened"):
        PolicyRevisionService.from_environment(store=store)
    assert not path.exists()


def test_candidate_edit_preserves_history_and_recomputes_only_the_selected_group(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    profile_path = seed_policy_revision_case(tmp_path)
    for name, value in {
        "POLISYOS_EXECUTION_PROFILE": "dev",
        "POLISYOS_CONTROL_WORKER_BACKEND": "external",
        "POLISYOS_CONTROL_STATE_STORE_BACKEND": "sqlite",
        "POLISYOS_CONTROL_SQLITE_PATH": str(tmp_path / "control.sqlite3"),
        "POLISYOS_RESEARCH_ALLOW_LOCAL_CONTROL_PLANE": "1",
        "POLISYOS_CACHE_HOME": str(tmp_path / "cache"),
        "POLISYOS_LLM_SIMULATION_MODE": "1",
        "POLISYOS_LLM_GATEWAY_BASE_URL": "http://127.0.0.1:1/v1",
        "POLISYOS_LLM_GATEWAY_API_KEY": "revision-test-local",
        "POLISYOS_POLICY_REVISION_PROFILE_FILE": str(profile_path),
        "POLISYOS_POLICY_REVISION_SQLITE_PATH": str(tmp_path / "editor.sqlite3"),
    }.items():
        monkeypatch.setenv(name, value)

    key = Ed25519PrivateKey.generate()
    provider = SPIFFEIdentityProvider(
        keycloak_issuer_url=_ISSUER,
        keycloak_jwks_uri=f"{_ISSUER}/jwks",
        expected_audience=_AUDIENCE,
        allowed_jwt_kids=frozenset({_KEY_ID}),
    )
    public_key = SimpleNamespace(key=key.public_key())
    keys = SimpleNamespace(get_signing_key_from_jwt=lambda _: public_key)
    monkeypatch.setattr(provider, "_get_jwks_client", lambda _: keys)
    author_headers = _access_headers(key, _AUTHOR)
    other_headers = _access_headers(key, _OTHER)
    reader_headers = _access_headers(key, _READER)
    store = FileSystemCAS(tmp_path / "cas", tenant_id=_TENANT, cell_id=_CELL)
    profile = PolicyRevisionEnrollment.model_validate_json(profile_path.read_bytes())
    initial_ids = _comparison_ids(tmp_path)
    assert initial_ids == {profile.initial_comparison.artifact_id}
    replay_headers = {"X-Idempotency-Key": "same-tenant-legacy-replay"}
    with TestClient(_app(tmp_path, provider), headers=author_headers) as client:
        first = _read(client.get(_API))
        assert first.document.maximum_wait_days == 2
        assert first.outcome.selected_cases == 250
        assert first.authority_purpose == "local_candidate_design"
        first_payload = first.model_dump(mode="json")
        assert "comparison_basis" in first_payload
        assert first_payload["comparison_basis"] is not None
        unchanged = PolicyRevisionSubmission(
            origin="form", document=first.document.model_dump_json()
        )
        unchanged_response = client.post(f"{_API}/preview", json=unchanged.model_dump(mode="json"))
        assert unchanged_response.status_code == 200, unchanged_response.text
        no_change = PolicyRevisionPreview.model_validate_json(unchanged_response.text)
        assert no_change.effect == "unchanged"
        replay = client.post(f"{_API}/confirm", json=no_change.preview.model_dump(mode="json"))
        assert _read(replay) == first
        assert _comparison_ids(tmp_path) == initial_ids

        editorial = _preview(client, first)
        assert editorial.effect == "editorial"
        assert _read(client.get(_API)) == first
        second = _read(
            client.post(f"{_API}/confirm", json=editorial.preview.model_dump(mode="json"))
        )
        assert second.document.base_edition == 2
        assert second.selected_by == _AUTHOR
        assert second.comparison == first.comparison
        assert second.outcome == first.outcome
        assert _comparison_ids(tmp_path) == initial_ids

        # Keep every exported selection marker and change the deciding field.
        before_file = tmp_path / "policy-revision-input-before.json"
        edited_file = tmp_path / "policy-revision-input-edited.json"
        before_file.write_text(second.document.model_dump_json(indent=2), encoding="utf-8")
        edit = json.loads(before_file.read_bytes())
        edit["maximum_wait_days"] = 20
        edited_file.write_text(json.dumps(edit, indent=2), encoding="utf-8")
        material = _preview(client, second, editable_file=edited_file, headers=replay_headers)
        assert material.effect == "recalculation"
        assert material.before.base == material.after.base == second.document.base
        assert material.selected_cases == 250
        assert material.affected_readers == ("case_reviewer", "decision_reader")
        assert _read(client.get(_API)) == second
        assert _comparison_ids(tmp_path) == initial_ids
        second_author = _preview(
            client, second, editable_file=edited_file, headers={**other_headers, **replay_headers}
        )
        assert second_author.preview != material.preview
        rejected = client.post(
            f"{_API}/confirm",
            json=material.preview.model_dump(mode="json"),
            headers={**other_headers, **replay_headers},
        )
        assert rejected.status_code == 403
        assert rejected.json()["code"] == "policy_revision_preview_actor_mismatch"
        issued = _read(
            client.post(
                f"{_API}/confirm",
                json=material.preview.model_dump(mode="json"),
                headers=replay_headers,
            )
        )
        assert issued.document.base_edition == 3
        assert issued.document.maximum_wait_days == 20
        assert issued.predecessor_edition == 2
        assert issued.comparison != second.comparison
        assert issued.outcome.completed_cases == 180
        assert second.outcome.completed_cases == 250
        assert issued.outcome.selected_cases == second.outcome.selected_cases == 250
        assert issued.outcome.limitations == second.outcome.limitations
        assert _comparison_ids(tmp_path) - initial_ids == {issued.comparison.artifact_id}
        basis = issued.model_dump(mode="json")["comparison_basis"]
        with tenant_scope(None, tenant_id=_TENANT, cell_id=_CELL):
            exact = store.get_manifest(issued.comparison.ref("scientist.current_policy_comparison"))
        visible_roles = {
            "enactment_catalog",
            "current_rule",
            "described_process",
            "source_population",
            "delivery_journal",
            "measurement_definition",
        }
        assert basis == {
            "case_id": "district-access",
            "comparison_version": "current-policy-comparison.v1",
            "rule_title": "District Access Rule",
            "rule_revision": "v1",
            "rule_text": (
                "Residents qualify after registration. The standard funding share is one quarter."
            ),
            "measurement_version": "completion-v1",
            "measurement_unit": "case",
            "numerator": "completed_cases",
            "denominator": "source_population",
            "effective_on": "2026-01-25",
            "known_on": "2026-01-26",
            "observed_through": "2026-01-25",
            "horizon_on": "2026-01-25",
            "previous_stage_planned_days": 2,
            "sources": [
                edge.model_dump(mode="json") for edge in exact.inputs if edge.role in visible_roles
            ],
        }
        assert {source["role"] for source in basis["sources"]} == visible_roles

        after_own = client.post(
            f"{_API}/confirm",
            json=second_author.preview.model_dump(mode="json"),
            headers=other_headers,
        )
        assert after_own.status_code == 409
        assert after_own.json()["code"] == "policy_revision_stale_base"
        after_first = client.post(
            f"{_API}/confirm",
            json=material.preview.model_dump(mode="json"),
            headers={**other_headers, **replay_headers},
        )
        assert after_first.status_code == 403
        assert after_first.json()["code"] == "policy_revision_preview_actor_mismatch"

        response = client.post(
            f"{_API}/preview",
            json={"origin": "editable_document", "document": material.after.model_dump_json()},
            headers={**reader_headers, **replay_headers},
        )
        assert response.status_code == 403
        duplicated = client.post(
            f"{_API}/confirm",
            json=material.preview.model_dump(mode="json"),
            headers=replay_headers,
        )
        assert _read(duplicated) == issued
        for malformed in (
            '{"run_id":"one","run_id":"two"}',
            issued.document.model_copy(
                update={"variant_id": "widen-eligibility"}
            ).model_dump_json(),
            issued.document.model_dump_json().replace(
                '"maximum_wait_days":20', '"maximum_wait_days":"20"'
            ),
            json.dumps({**edit, "copied_citation": first.comparison.model_dump(mode="json")}),
            issued.document.model_copy(update={"base": first.document.base}).model_dump_json(),
        ):
            response = client.post(
                f"{_API}/preview", json={"origin": "editable_document", "document": malformed}
            )
            assert response.status_code == 409
        refused_office = client.post(
            f"{_API}/preview",
            json={
                "origin": "editable_document",
                "media_type": "application/vnd.ms-word.document.macroEnabled.12",
                "document": "not a supported editable document",
            },
        )
        assert refused_office.status_code == 422

    with TestClient(_app(tmp_path, provider), headers=reader_headers) as fresh:
        assert _read(fresh.get(_API)) == issued.model_copy(update={"can_edit": False})
        old = _read(fresh.get(_API, params={"revision": 1}))
        assert old.document == first.document
        assert old.outcome == first.outcome
        assert old.current_edition == 3
        assert old.can_edit is False
        edited = _read(fresh.get(_API, params={"revision": 2}))
        assert edited.comparison == old.comparison
        assert old.model_dump(mode="json")["comparison_basis"] == first_payload["comparison_basis"]
        outsider = fresh.get(
            _API,
            params={"revision": 3},
            headers=_access_headers(key, "non-enrolled-policy-reader"),
        )
        assert outsider.status_code == 403
        assert outsider.json()["code"] == "policy_revision_reader_unavailable"
        assert "comparison_basis" not in outsider.json()

    def _read_comparison(locator: PolicyRevisionLocator):
        return read_current_policy_comparison(
            store, locator.ref("scientist.current_policy_comparison"), trust=profile.trust
        ).comparison

    with tenant_scope(None, tenant_id=_TENANT, cell_id=_CELL):
        before_native = _read_comparison(first.comparison)
        after_native = _read_comparison(issued.comparison)
        assert before_native is not None
        assert after_native is not None
        left = {scenario.variant_id: scenario for scenario in before_native.scenarios}
        right = {scenario.variant_id: scenario for scenario in after_native.scenarios}
        assert left["widen-eligibility"] == right["widen-eligibility"]
        assert left["continue_practice"] == right["continue_practice"]
        left_target = left["repair-intake"]
        right_target = right["repair-intake"]
        assert left_target != right_target
        assert all(
            (row.scope.district, row.scope.group, row.scope.channel)
            == ("north", "resident", "counter")
            for row in right_target.altered_cases
        )
        assert right_target.stage_change is not None
        assert right_target.stage_change.maximum_wait_days == 20
        assert all(
            row.after.completed_on is None or row.after.completed_on <= date(2026, 1, 25)
            for row in right_target.altered_cases
        )
    (tmp_path / "policy-revision-http-evidence.json").write_text(
        json.dumps(
            {
                "initial": first.model_dump(mode="json"),
                "editorial": second.model_dump(mode="json"),
                "preview": material.model_dump(mode="json"),
                "recomputed": issued.model_dump(mode="json"),
                "historical": old.model_dump(mode="json"),
                "new_comparison_ids": sorted(_comparison_ids(tmp_path) - initial_ids),
                "stale_second_editor": after_own.json()["code"],
                "same_tenant_replay": after_first.json()["code"],
                "file_changed_fields": ["maximum_wait_days"],
                "independent_unchanged_scenarios": ["continue_practice", "widen-eligibility"],
            },
            indent=2,
        )
    )


def test_scoped_branch_survives_restart_and_binds_explicit_resolution(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    profile_path = seed_policy_revision_case(tmp_path)
    for name, value in {
        "POLISYOS_EXECUTION_PROFILE": "dev",
        "POLISYOS_CONTROL_WORKER_BACKEND": "external",
        "POLISYOS_CONTROL_STATE_STORE_BACKEND": "sqlite",
        "POLISYOS_CONTROL_SQLITE_PATH": str(tmp_path / "control.sqlite3"),
        "POLISYOS_RESEARCH_ALLOW_LOCAL_CONTROL_PLANE": "1",
        "POLISYOS_CACHE_HOME": str(tmp_path / "cache"),
        "POLISYOS_LLM_SIMULATION_MODE": "1",
        "POLISYOS_LLM_GATEWAY_BASE_URL": "http://127.0.0.1:1/v1",
        "POLISYOS_LLM_GATEWAY_API_KEY": "branch-test-local",
        "POLISYOS_POLICY_REVISION_PROFILE_FILE": str(profile_path),
        "POLISYOS_POLICY_REVISION_SQLITE_PATH": str(tmp_path / "editor.sqlite3"),
    }.items():
        monkeypatch.setenv(name, value)
    key = Ed25519PrivateKey.generate()
    provider = SPIFFEIdentityProvider(
        keycloak_issuer_url=_ISSUER,
        keycloak_jwks_uri=f"{_ISSUER}/jwks",
        expected_audience=_AUDIENCE,
        allowed_jwt_kids=frozenset({_KEY_ID}),
    )
    public_key = SimpleNamespace(key=key.public_key())
    monkeypatch.setattr(
        provider,
        "_get_jwks_client",
        lambda _: SimpleNamespace(get_signing_key_from_jwt=lambda _: public_key),
    )
    manager = _access_headers(key, _AUTHOR)
    author = _access_headers(key, _OTHER)
    reader = _access_headers(key, _READER)
    outsider = _access_headers(key, "outside-enrollment")

    with TestClient(_app(tmp_path, provider)) as client:
        first = _read(client.get(_API, headers=reader))
        local = first.document.model_copy(update={"maximum_wait_days": 9})
        manager_document = first.document.model_copy(
            update={"title": "Current manager title", "maximum_wait_days": 15}
        )
        manager_preview = client.post(
            f"{_API}/preview",
            json={"origin": "form", "document": manager_document.model_dump_json()},
            headers=manager,
        )
        assert manager_preview.status_code == 200, manager_preview.text
        selected = PolicyRevisionPreview.model_validate_json(manager_preview.text).preview
        current = _read(
            client.post(f"{_API}/confirm", json=selected.model_dump(mode="json"), headers=manager)
        )
        assert current.document.base_edition == 2

        submission = {"origin": "editable_document", "document": local.model_dump_json()}
        stale = client.post(f"{_API}/preview", json=submission, headers=author)
        assert stale.status_code == 409
        assert stale.json()["code"] == "policy_revision_stale_base"
        response = client.post(f"{_API}/branches", json=submission, headers=author)
        assert response.status_code == 200, response.text
        assert response.headers["Cache-Control"] == "no-store"
        branch = PolicyRevisionBranch.model_validate_json(response.text)
        assert branch.author == _OTHER
        assert branch.before == first.document
        assert branch.after == local
        assert branch.current_edition == 2
        assert branch.resolved_editions == ()
        retry = client.post(f"{_API}/branches", json=submission, headers=author)
        assert PolicyRevisionBranch.model_validate_json(retry.text) == branch
        other_author = client.post(f"{_API}/branches", json=submission, headers=manager)
        assert other_author.status_code == 200
        assert PolicyRevisionBranch.model_validate_json(other_author.text).branch != branch.branch
        denied = client.post(f"{_API}/branches", json=submission, headers=reader)
        assert denied.status_code == 403
        foreign = local.model_copy(update={"group": "different-group"})
        rejected = client.post(
            f"{_API}/branches",
            json={"origin": "editable_document", "document": foreign.model_dump_json()},
            headers=author,
        )
        assert rejected.status_code == 409
        assert rejected.json()["code"] == "policy_revision_base_or_target_mismatch"
        params = branch.branch.model_dump(mode="json")
        reopened = client.get(f"{_API}/branches", params=params, headers=reader)
        assert reopened.status_code == 200, reopened.text
        assert PolicyRevisionBranch.model_validate_json(reopened.text) == branch
        assert client.get(f"{_API}/branches", params=params, headers=outsider).status_code == 403
        wrong = {**params, "manifest_profile_sha256": "sha256:" + "f" * 64}
        assert client.get(f"{_API}/branches", params=wrong, headers=reader).status_code == 404

        bad_resolution = current.document.model_copy(
            update={"title": "Injected title", "maximum_wait_days": 9}
        )
        bad = client.post(
            f"{_API}/preview",
            json={
                "origin": "form",
                "document": bad_resolution.model_dump_json(),
                "source_branch": params,
            },
            headers=author,
        )
        assert bad.status_code == 409
        assert bad.json()["code"] == "policy_revision_branch_resolution_mismatch"
        resolved = current.document.model_copy(update={"maximum_wait_days": 9})
        preview_response = client.post(
            f"{_API}/preview",
            json={
                "origin": "form",
                "document": resolved.model_dump_json(),
                "source_branch": params,
            },
            headers=author,
        )
        assert preview_response.status_code == 200, preview_response.text
        resolution_preview = PolicyRevisionPreview.model_validate_json(
            preview_response.text
        ).preview
        confirmed = _read(
            client.post(
                f"{_API}/confirm", json=resolution_preview.model_dump(mode="json"), headers=author
            )
        )
        assert confirmed.document.base_edition == 3
        assert confirmed.document.title == "Current manager title"
        assert confirmed.document.maximum_wait_days == 9
        assert confirmed.selected_by == _OTHER
        assert (
            _read(
                client.post(
                    f"{_API}/confirm",
                    json=resolution_preview.model_dump(mode="json"),
                    headers=author,
                )
            )
            == confirmed
        )
        resolved_branch = PolicyRevisionBranch.model_validate_json(
            client.get(f"{_API}/branches", params=params, headers=reader).text
        )
        assert resolved_branch.resolved_editions == (3,)

        # An older delivery stays idempotent even after a different later edition.
        later_document = confirmed.document.model_copy(update={"title": "Later independent title"})
        later_preview_response = client.post(
            f"{_API}/preview",
            json={"origin": "form", "document": later_document.model_dump_json()},
            headers=manager,
        )
        assert later_preview_response.status_code == 200, later_preview_response.text
        later_preview = PolicyRevisionPreview.model_validate_json(later_preview_response.text)
        later = _read(
            client.post(
                f"{_API}/confirm",
                json=later_preview.preview.model_dump(mode="json"),
                headers=manager,
            )
        )
        assert later.document.base_edition == 4
        old_replay = _read(
            client.post(
                f"{_API}/confirm", json=resolution_preview.model_dump(mode="json"), headers=author
            )
        )
        assert old_replay.document == confirmed.document
        assert old_replay.current_edition == 4
        assert _read(client.get(_API, headers=reader)).document == later.document
        resolved_branch = PolicyRevisionBranch.model_validate_json(
            client.get(f"{_API}/branches", params=params, headers=reader).text
        )
        assert resolved_branch.resolved_editions == (3,)
        assert resolved_branch.current_edition == 4

    with TestClient(_app(tmp_path, provider)) as fresh:
        fresh_branch = fresh.get(f"{_API}/branches", params=params, headers=reader)
        assert fresh_branch.status_code == 200, fresh_branch.text
        assert PolicyRevisionBranch.model_validate_json(fresh_branch.text) == resolved_branch
        assert _read(fresh.get(_API, headers=reader)).document == later.document
        assert (
            _read(fresh.get(_API, params={"revision": 2}, headers=reader)).document
            == current.document
        )

    profile = PolicyRevisionEnrollment.model_validate_json(profile_path.read_bytes())
    profile_path.write_text(
        profile.model_copy(update={"editor_subjects": frozenset({_AUTHOR})}).model_dump_json(),
        encoding="utf-8",
    )
    with TestClient(_app(tmp_path, provider)) as revoked:
        assert revoked.get(f"{_API}/branches", params=params, headers=author).status_code == 200
        assert revoked.post(f"{_API}/branches", json=submission, headers=author).status_code == 403
        assert (
            revoked.post(
                f"{_API}/confirm", json=resolution_preview.model_dump(mode="json"), headers=author
            ).status_code
            == 403
        )
        assert _read(revoked.get(_API, headers=reader)).document == later.document
    (tmp_path / "policy-revision-branch-evidence.json").write_text(
        json.dumps(
            {
                "initial": first.model_dump(mode="json"),
                "server": current.model_dump(mode="json"),
                "branch": branch.model_dump(mode="json"),
                "resolution": confirmed.model_dump(mode="json"),
                "later_independent_edition": later.model_dump(mode="json"),
                "old_replay_after_later_edition": old_replay.model_dump(mode="json"),
                "resolved_branch": resolved_branch.model_dump(mode="json"),
                "preview": resolution_preview.model_dump(mode="json"),
            },
            indent=2,
        ),
        encoding="utf-8",
    )


@pytest.mark.parametrize("run_id", [_RUN, f"{_RUN}_second"])
def test_signed_offline_grant_and_keep_decision_survive_independent_reconnect(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, run_id: str
) -> None:
    api = f"/api/v1/control/policy-revisions/{run_id}"
    profile_path = seed_policy_revision_case(tmp_path, run_id=run_id)
    profile = PolicyRevisionEnrollment.model_validate_json(profile_path.read_bytes())
    key = Ed25519PrivateKey.generate()
    key_path = tmp_path / "revision-operator.pem"
    key_path.write_bytes(key.private_bytes(Encoding.PEM, PrivateFormat.PKCS8, NoEncryption()))
    key_path.chmod(0o600)
    authority = PolicyRevisionOfflineAuthority(
        public_key_hex=key.public_key().public_bytes_raw().hex(),
        subjects=frozenset({_AUTHOR, _OTHER}),
    )
    profile = profile.model_copy(update={"offline_authority": authority})
    profile_path.write_text(profile.model_dump_json(), encoding="utf-8")
    for name, value in {
        "POLISYOS_EXECUTION_PROFILE": "dev",
        "POLISYOS_CONTROL_WORKER_BACKEND": "external",
        "POLISYOS_CONTROL_STATE_STORE_BACKEND": "sqlite",
        "POLISYOS_CONTROL_SQLITE_PATH": str(tmp_path / "control.sqlite3"),
        "POLISYOS_RESEARCH_ALLOW_LOCAL_CONTROL_PLANE": "1",
        "POLISYOS_CACHE_HOME": str(tmp_path / "cache"),
        "POLISYOS_LLM_SIMULATION_MODE": "1",
        "POLISYOS_LLM_GATEWAY_BASE_URL": "http://127.0.0.1:1/v1",
        "POLISYOS_LLM_GATEWAY_API_KEY": "offline-test-local",
        "POLISYOS_POLICY_REVISION_PROFILE_FILE": str(profile_path),
        "POLISYOS_POLICY_REVISION_SQLITE_PATH": str(tmp_path / "editor.sqlite3"),
        "POLISYOS_POLICY_REVISION_OFFLINE_KEY_FILE": str(key_path),
    }.items():
        monkeypatch.setenv(name, value)
    jwt_key = Ed25519PrivateKey.generate()
    provider = SPIFFEIdentityProvider(
        keycloak_issuer_url=_ISSUER,
        keycloak_jwks_uri=f"{_ISSUER}/jwks",
        expected_audience=_AUDIENCE,
        allowed_jwt_kids=frozenset({_KEY_ID}),
    )
    public_key = SimpleNamespace(key=jwt_key.public_key())
    monkeypatch.setattr(
        provider,
        "_get_jwks_client",
        lambda _: SimpleNamespace(get_signing_key_from_jwt=lambda _: public_key),
    )
    manager = _access_headers(jwt_key, _AUTHOR)
    author = _access_headers(jwt_key, _OTHER)
    reader = _access_headers(jwt_key, _READER)

    with TestClient(_app(tmp_path, provider)) as client:
        first = _read(client.get(api, headers=author))
        assert first.can_prepare_offline
        first_base = first.document.base.model_dump(mode="json")
        assert (
            client.post(f"{api}/offline-grants", json=first_base, headers=reader).status_code == 403
        )
        issued = client.post(f"{api}/offline-grants", json=first_base, headers=author)
        assert issued.status_code == 200, issued.text
        grant = PolicyRevisionOfflineGrant.model_validate_json(issued.text)
        assert grant.base == first.document.base
        assert grant.expires_at - grant.issued_at == timedelta(hours=1)

        service = client.app.state.runtime_container.policy_revision_service
        with tenant_scope(None, tenant_id=profile.tenant_id, cell_id=profile.cell_id):
            kind = revision_service._OFFLINE_GRANT
            record = service._open(grant.grant, kind, revision_service._OfflineGrantRecord)
            missing_operation = record.model_dump(mode="json", exclude={"operation"})
            incomplete = PolicyRevisionLocator.selected(
                service._store.put_json(
                    missing_operation,
                    revision_service.PutOptions(
                        kind=kind,
                        schema=revision_service.SchemaInfo(name=kind, version="1.0"),
                        media_type="application/json",
                        producer=revision_service._PRODUCER,
                        inputs=service._inputs(record),
                        tenant_context=service._tenant,
                    ),
                    return_selected_profile=True,
                )
            )
            service._store.sign_artifact(
                incomplete.ref(kind),
                service._offline_signer,
                signer_identity=revision_service._OFFLINE_SIGNER,
            )
            assert service._store.verify_signature(
                incomplete.ref(kind), revision_service._offline_verifier(authority.public_key_hex)
            ).ok
        incomplete_response = client.post(
            f"{api}/branches",
            json={
                "origin": "offline_reconnect",
                "document": first.document.model_copy(
                    update={"maximum_wait_days": 8}
                ).model_dump_json(),
                "offline_grant": incomplete.model_dump(mode="json"),
            },
            headers=author,
        )
        assert incomplete_response.status_code == 403, incomplete_response.text
        assert incomplete_response.json()["code"] == "policy_revision_offline_grant_unverified"
        with sqlite3.connect(tmp_path / "editor.sqlite3") as conn:
            assert conn.execute("SELECT COUNT(*) FROM policy_revision_branches").fetchone() == (0,)

        # Reusing the same signing key and base in another enrollment must not
        # authorize a branch under that enrollment's distinct identity.
        replay_profile = profile.model_copy(
            update={
                "trust": profile.trust.model_copy(
                    update={"public_key_pem": profile.trust.public_key_pem + "\n"}
                )
            }
        )
        replay_profile_path = tmp_path / "policy-revision-replay-enrollment.json"
        replay_profile_path.write_text(replay_profile.model_dump_json(), encoding="utf-8")
        replay_document = first.document.model_copy(update={"maximum_wait_days": 8})
        replay_submission = {
            "origin": "offline_reconnect",
            "document": replay_document.model_dump_json(),
            "offline_grant": grant.grant.model_dump(mode="json"),
        }
        with monkeypatch.context() as alternate:
            alternate.setenv("POLISYOS_POLICY_REVISION_PROFILE_FILE", str(replay_profile_path))
            with TestClient(_app(tmp_path, provider)) as replay_client:
                original_identity = (
                    client.app.state.runtime_container.policy_revision_service._identity
                )
                replay_identity = (
                    replay_client.app.state.runtime_container.policy_revision_service._identity
                )
                assert replay_identity != original_identity
                replayed = replay_client.post(
                    f"{api}/branches", json=replay_submission, headers=author
                )
                assert replayed.status_code == 403, replayed.text
                # The shared snapshot reader rejects the wrong enrollment before subject binding.
                assert replayed.json()["code"] == "policy_revision_offline_grant_unverified"
                with sqlite3.connect(tmp_path / "editor.sqlite3") as conn:
                    assert conn.execute(
                        "SELECT count(*) FROM policy_revision_branches"
                    ).fetchone() == (0,)
        manager_edit = first.document.model_copy(update={"maximum_wait_days": 15})
        reviewed = client.post(
            f"{api}/preview",
            json={"origin": "form", "document": manager_edit.model_dump_json()},
            headers=manager,
        )
        assert reviewed.status_code == 200, reviewed.text
        preview = PolicyRevisionPreview.model_validate_json(reviewed.text)
        current = _read(
            client.post(
                f"{api}/confirm", json=preview.preview.model_dump(mode="json"), headers=manager
            )
        )
        assert current.document.base_edition == 2
        assert (
            client.post(f"{api}/offline-grants", json=first_base, headers=author).status_code == 409
        )

    local_edit = first.document.model_copy(update={"maximum_wait_days": 9})
    locator = grant.grant.model_dump(mode="json")
    submission = {"origin": "offline_reconnect", "document": local_edit.model_dump_json()}
    offline_submission = {**submission, "offline_grant": locator}
    with TestClient(_app(tmp_path, provider)) as restored:
        denied = restored.post(f"{api}/branches", json=submission, headers=author)
        assert (
            denied.status_code == 403
            and denied.json()["code"] == "policy_revision_offline_grant_required"
        )
        denied = restored.post(f"{api}/branches", json=offline_submission, headers=manager)
        assert (
            denied.status_code == 403
            and denied.json()["code"] == "policy_revision_offline_scope_mismatch"
        )
        wrong = current.document.model_copy(update={"maximum_wait_days": 9})
        denied = restored.post(
            f"{api}/branches",
            json={**offline_submission, "document": wrong.model_dump_json()},
            headers=author,
        )
        assert (
            denied.status_code == 403
            and denied.json()["code"] == "policy_revision_offline_scope_mismatch"
        )
        forged_locator = {**locator, "manifest_profile_sha256": "sha256:" + "f" * 64}
        denied = restored.post(
            f"{api}/branches", json={**submission, "offline_grant": forged_locator}, headers=author
        )
        assert denied.status_code == 403
        assert denied.json()["code"] == "policy_revision_offline_grant_unverified"

        class ExpiredGrantTime(datetime):
            @classmethod
            def now(cls, tz: object = None) -> datetime:
                del tz
                return grant.expires_at + timedelta(seconds=1)

        with monkeypatch.context() as controlled:
            controlled.setattr(revision_service, "datetime", ExpiredGrantTime)
            denied = restored.post(f"{api}/branches", json=offline_submission, headers=author)
        assert (
            denied.status_code == 403
            and denied.json()["code"] == "policy_revision_offline_window_closed"
        )

        class ExpiryInstant(datetime):
            @classmethod
            def now(cls, tz: object = None) -> datetime:
                del tz
                return grant.expires_at

        with monkeypatch.context() as controlled:
            controlled.setattr(revision_service, "datetime", ExpiryInstant)
            exact_expiry = restored.post(f"{api}/branches", json=offline_submission, headers=author)
        assert exact_expiry.status_code == 403
        assert exact_expiry.json()["code"] == "policy_revision_offline_window_closed"

        class LastAllowedGrantSecond(datetime):
            @classmethod
            def now(cls, tz: object = None) -> datetime:
                del tz
                return grant.expires_at - timedelta(seconds=1)

        with monkeypatch.context() as controlled:
            controlled.setattr(revision_service, "datetime", LastAllowedGrantSecond)
            response = restored.post(f"{api}/branches", json=offline_submission, headers=author)
        assert response.status_code == 200, response.text
        branch = PolicyRevisionBranch.model_validate_json(response.text)
        assert branch.offline_grant == grant.grant and branch.before == first.document
        assert branch.after == local_edit and branch.current_edition == 2
        retry = restored.post(f"{api}/branches", json=offline_submission, headers=author)
        assert PolicyRevisionBranch.model_validate_json(retry.text) == branch
        with monkeypatch.context() as controlled:
            controlled.setattr(revision_service, "datetime", ExpiredGrantTime)
            expired_retry = restored.post(
                f"{api}/branches", json=offline_submission, headers=author
            )
            expired_new = restored.post(
                f"{api}/branches",
                json={
                    **offline_submission,
                    "document": local_edit.model_copy(
                        update={"maximum_wait_days": 10}
                    ).model_dump_json(),
                },
                headers=author,
            )
        assert PolicyRevisionBranch.model_validate_json(expired_retry.text) == branch
        assert expired_new.status_code == 403
        assert expired_new.json()["code"] == "policy_revision_offline_window_closed"
        params = branch.branch.model_dump(mode="json")
        reviewed = restored.post(
            f"{api}/preview",
            json={
                "origin": "form",
                "document": current.document.model_dump_json(),
                "source_branch": params,
            },
            headers=author,
        )
        assert reviewed.status_code == 200, reviewed.text
        preview = PolicyRevisionPreview.model_validate_json(reviewed.text)
        assert preview.effect == "unchanged"
        confirm = preview.preview.model_dump(mode="json")
        assert (
            _read(restored.post(f"{api}/confirm", json=confirm, headers=author)).document
            == current.document
        )
        assert (
            _read(restored.post(f"{api}/confirm", json=confirm, headers=author)).document
            == current.document
        )
        original_enrollment_identity = (
            restored.app.state.runtime_container.policy_revision_service._identity
        )

    # Withdraw only offline authority and preserve online edit access and historical read.
    revoked = authority.model_copy(update={"subjects": frozenset({_AUTHOR})})
    profile_path.write_text(
        profile.model_copy(update={"offline_authority": revoked}).model_dump_json(),
        encoding="utf-8",
    )
    with TestClient(_app(tmp_path, provider)) as fresh:
        assert (
            fresh.app.state.runtime_container.policy_revision_service._identity
            == original_enrollment_identity
        )
        kept_read = fresh.get(f"{api}/branches", params=params, headers=reader)
        assert kept_read.status_code == 200, kept_read.text
        kept = PolicyRevisionBranch.model_validate_json(kept_read.text)
        assert kept.current_edition == 2 and kept.resolved_editions == ()
        assert kept.offline_grant == grant.grant and len(kept.keep_decisions) == 1
        assert kept.keep_decisions[0].base == current.document.base
        assert kept.keep_decisions[0].edition == 2 and kept.keep_decisions[0].selected_by == _OTHER
        author_view = _read(fresh.get(api, headers=author))
        assert author_view.can_edit and not author_view.can_prepare_offline
        assert author_view.document == current.document
        denied = fresh.post(
            f"{api}/branches",
            json={
                **offline_submission,
                "document": local_edit.model_copy(
                    update={"maximum_wait_days": 10}
                ).model_dump_json(),
            },
            headers=author,
        )
        assert (
            denied.status_code == 403
            and denied.json()["code"] == "policy_revision_offline_not_permitted"
        )
        denied = fresh.post(
            f"{api}/offline-grants",
            json=current.document.base.model_dump(mode="json"),
            headers=author,
        )
        assert (
            denied.status_code == 403
            and denied.json()["code"] == "policy_revision_offline_not_permitted"
        )

    with sqlite3.connect(tmp_path / "editor.sqlite3") as conn:
        # Each independently initialized enrollment has its own first edition.
        editions = conn.execute(
            "SELECT enrollment, number FROM policy_revision_editions ORDER BY enrollment, number"
        ).fetchall()
        assert editions == sorted(
            [(original_identity, 1), (original_identity, 2), (replay_identity, 1)]
        )
        assert conn.execute("SELECT COUNT(*) FROM policy_revision_branches").fetchone() == (1,)
        assert conn.execute("SELECT COUNT(*) FROM policy_revision_keep_decisions").fetchone() == (
            1,
        )
    # A cold read re-verifies the signature anchored by the historical branch selection.
    signature_paths = list((tmp_path / "cas").rglob(f"{grant.grant.artifact_id[7:]}*.sig"))
    assert len(signature_paths) == 1
    signature_path = signature_paths[0]
    original_signature = signature_path.read_bytes()
    tampered = json.loads(original_signature)
    tampered["signature_hex"] = "0" * 128
    try:
        signature_path.write_text(json.dumps(tampered), encoding="utf-8")
        with TestClient(_app(tmp_path, provider)) as altered:
            denied = altered.get(f"{api}/branches", params=params, headers=reader)
            assert denied.status_code == 403
            assert denied.json()["code"] == "policy_revision_offline_grant_unverified"
    finally:
        signature_path.write_bytes(original_signature)
    (tmp_path / "policy-revision-offline-evidence.json").write_text(
        json.dumps(
            {
                "initial": first.model_dump(mode="json"),
                "current": current.model_dump(mode="json"),
                "grant": grant.model_dump(mode="json"),
                "reconnected_branch": branch.model_dump(mode="json"),
                "fresh_keep_history": kept.model_dump(mode="json"),
            },
            indent=2,
        ),
        encoding="utf-8",
    )


def test_signed_revocation_after_route_admission_blocks_branch_and_confirmation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An independently verified cancellation wins between route admission and effect."""
    actor = OrganizationPrincipal(
        issuer=_ISSUER, audience=_AUDIENCE, subject=_OTHER, tenant_id=_TENANT, cell_id=_CELL
    )
    subjects = frozenset({actor.effective_subject})
    profile_path = seed_policy_revision_case(
        tmp_path, reader_subjects=subjects, editor_subjects=subjects
    )
    offline_key = Ed25519PrivateKey.generate()
    offline_key_path = tmp_path / "revision-offline-operator.pem"
    offline_key_path.write_bytes(
        offline_key.private_bytes(Encoding.PEM, PrivateFormat.PKCS8, NoEncryption())
    )
    offline_key_path.chmod(0o600)
    enrollment = PolicyRevisionEnrollment.model_validate_json(profile_path.read_bytes())
    enrollment = enrollment.model_copy(
        update={
            "offline_authority": PolicyRevisionOfflineAuthority(
                public_key_hex=offline_key.public_key().public_bytes_raw().hex(),
                subjects=subjects,
            )
        }
    )
    profile_path.write_text(enrollment.model_dump_json(), encoding="utf-8")
    for name, value in {
        "POLISYOS_EXECUTION_PROFILE": "dev",
        "POLISYOS_CONTROL_WORKER_BACKEND": "external",
        "POLISYOS_CONTROL_STATE_STORE_BACKEND": "sqlite",
        "POLISYOS_CONTROL_SQLITE_PATH": str(tmp_path / "control.sqlite3"),
        "POLISYOS_RESEARCH_ALLOW_LOCAL_CONTROL_PLANE": "1",
        "POLISYOS_CACHE_HOME": str(tmp_path / "cache"),
        "POLISYOS_LLM_SIMULATION_MODE": "1",
        "POLISYOS_LLM_GATEWAY_BASE_URL": "http://127.0.0.1:1/v1",
        "POLISYOS_LLM_GATEWAY_API_KEY": "branch-revocation-local",
        "POLISYOS_POLICY_REVISION_PROFILE_FILE": str(profile_path),
        "POLISYOS_POLICY_REVISION_SQLITE_PATH": str(tmp_path / "editor.sqlite3"),
        "POLISYOS_POLICY_REVISION_OFFLINE_KEY_FILE": str(offline_key_path),
    }.items():
        monkeypatch.setenv(name, value)
    login_key, membership_key, issuer_key, verifier_key = (
        Ed25519PrivateKey.generate() for _ in range(4)
    )
    source = OrganizationMembershipSource(
        tenant_id=_TENANT,
        cell_id=_CELL,
        issuer=_ISSUER,
        audience=_AUDIENCE,
        verification_key=membership_key.public_key().public_bytes_raw().hex(),
        group_bindings=(MembershipGroupBinding(group_id="editors", role=PolicyOSRole.ADMIN),),
    )
    path = tmp_path / "organization.sqlite3"
    directory = OrganizationAuthorityLedger(path, membership_sources=(source,))
    event = OrganizationMembershipEvent(
        principal=actor,
        revision=1,
        state="active",
        group_ids=frozenset({"editors"}),
        event_at=datetime.now(UTC),
    )
    directory.apply_membership(
        SignedOrganizationMembership(
            event=event, signature=membership_key.sign(event.signature_payload()).hex()
        )
    )

    provider = SPIFFEIdentityProvider(
        keycloak_issuer_url=_ISSUER,
        keycloak_jwks_uri=f"{_ISSUER}/jwks",
        expected_audience=_AUDIENCE,
        allowed_jwt_kids=frozenset({_KEY_ID}),
    )
    public_key = SimpleNamespace(key=login_key.public_key())
    monkeypatch.setattr(
        provider,
        "_get_jwks_client",
        lambda _: SimpleNamespace(get_signing_key_from_jwt=lambda _: public_key),
    )
    headers = _access_headers(login_key, _OTHER)
    original_fence = revision_routes._current_authority
    revision = 0

    def post(
        endpoint: str,
        payload: dict[str, object],
        *,
        revoke: bool = False,
        unavailable: bool = False,
    ) -> Response:
        nonlocal directory, revision
        # The next request includes newly issued, non-predictable references. Pin
        # its exact content in the local test issuer before starting the reader.
        body = json.dumps(
            payload, ensure_ascii=False, separators=(",", ":"), allow_nan=False
        ).encode()
        action = collection_action(
            permission=RuntimePermission.RUNS_LAUNCH,
            tenant_id=_TENANT,
            resource_kind="runtime.policy_revision.edit",
            body=body,
        )
        trust = mandate_trust(
            tenant_id=_TENANT,
            cell_id=_CELL,
            institutional_issuer="local-revision-issuer",
            issuer_key=issuer_key.public_key().public_bytes_raw().hex(),
            independent_verifier="independent-revision-verifier",
            verifier_key=verifier_key.public_key().public_bytes_raw().hex(),
            actions=(action,),
        )
        directory = OrganizationAuthorityLedger(
            path, membership_sources=(source,), mandate_trust=(trust,)
        )

        def appoint(*, cancelled: bool) -> None:
            nonlocal revision
            revision += 1
            now = datetime.now(UTC)
            document = f"Local policy revision appointment.\n{endpoint} {action.resource_id} cancelled={cancelled}\n"
            order = OrganizationAppointment(
                schema_version="polisyos.organization.appointment.v2",
                source_id="policy-revision-order",
                appointment_id="local-policy-revision",
                revision=revision,
                institutional_issuer=trust.institutional_issuer,
                principal=actor,
                source_document_sha256=hashlib.sha256(document.encode()).hexdigest(),
                first_line=2,
                last_line=2,
                selected_fragment=document.splitlines()[1],
                actions=(action,),
                issued_at=now - timedelta(minutes=2),
                effective_at=now - timedelta(minutes=1),
                expires_at=now + timedelta(hours=1),
                cancelled=cancelled,
            )
            order = with_delegation(directory, trust, issuer_key, verifier_key, order)
            signed = SignedOrganizationAppointment(
                appointment=order,
                issuer_signature=issuer_key.sign(order.signature_payload()).hex(),
                verification_signature=verifier_key.sign(
                    order.verification_payload(trust.independent_verifier)
                ).hex(),
            )
            assert (
                directory.appointments.record(signed, source_document=document).outcome
                == "verified"
            )

        appoint(cancelled=False)
        intercepted = []

        @contextmanager
        def revoke_after_admission(request, scope, permission):
            assert request.url.path == f"{_API}/{endpoint}"
            intercepted.append(request.url.path)
            appoint(cancelled=True)
            with original_fence(request, scope, permission) as check:
                yield check

        def hold_unavailable(*_args, **_kwargs):
            raise OrganizationAuthorityUnavailable("organization_authority_unavailable")

        with monkeypatch.context() as injection:
            if revoke:
                injection.setattr(revision_routes, "_current_authority", revoke_after_admission)
            if unavailable:
                injection.setattr(directory, "hold_active_subject", hold_unavailable)
            with TestClient(_app(tmp_path, provider, organization=directory)) as writer:
                result = writer.post(
                    f"{_API}/{endpoint}",
                    content=body,
                    headers={**headers, "Content-Type": "application/json"},
                )
            assert intercepted == ([f"{_API}/{endpoint}"] if revoke else [])
            return result

    def read_current() -> PolicyRevisionRead:
        with TestClient(_app(tmp_path, provider, organization=directory)) as reader:
            return _read(reader.get(_API, headers=headers))

    current = read_current()
    grant_response = post("offline-grants", current.document.base.model_dump(mode="json"))
    assert grant_response.status_code == 200, grant_response.text
    grant = PolicyRevisionOfflineGrant.model_validate_json(grant_response.text)
    local = current.document.model_copy(update={"maximum_wait_days": 9})
    response = post(
        "branches", {"origin": "editable_document", "document": local.model_dump_json()}
    )
    assert response.status_code == 200, response.text
    branch = PolicyRevisionBranch.model_validate_json(response.text)
    preview = post(
        "preview",
        {
            "origin": "form",
            "document": local.model_dump_json(),
            "source_branch": branch.branch.model_dump(mode="json"),
        },
    )
    assert preview.status_code == 200, preview.text
    locator = PolicyRevisionPreview.model_validate_json(preview.text).preview
    denied = post("confirm", locator.model_dump(mode="json"), revoke=True)
    assert denied.status_code == 403, denied.text
    assert read_current().document == current.document
    with TestClient(_app(tmp_path, provider, organization=directory)) as reader:
        retained = reader.get(
            f"{_API}/branches", params=branch.branch.model_dump(mode="json"), headers=headers
        )
    assert retained.status_code == 200, retained.text
    assert PolicyRevisionBranch.model_validate_json(retained.text).resolved_editions == ()
    new_local = local.model_copy(update={"maximum_wait_days": 10})
    offline_submission: dict[str, object] = {
        "origin": "offline_reconnect",
        "document": new_local.model_dump_json(),
        "offline_grant": grant.grant.model_dump(mode="json"),
    }
    denied_branch = post("branches", offline_submission, revoke=True)
    assert denied_branch.status_code == 403, denied_branch.text
    assert read_current().document == current.document
    with sqlite3.connect(tmp_path / "editor.sqlite3") as conn:
        assert conn.execute("SELECT count(*) FROM policy_revision_branches").fetchone() == (1,)
        assert conn.execute("SELECT count(*) FROM policy_revision_editions").fetchone() == (1,)

    # Retry the identical bytes with a renewed grant but no usable authority owner.
    unavailable_response = post("branches", offline_submission, unavailable=True)
    assert unavailable_response.status_code == 503, unavailable_response.text
    assert unavailable_response.json()["code"] == "organization_authority_unavailable"
    assert read_current().document == current.document
    with sqlite3.connect(tmp_path / "editor.sqlite3") as conn:
        assert conn.execute("SELECT count(*) FROM policy_revision_branches").fetchone() == (1,)
        assert conn.execute("SELECT count(*) FROM policy_revision_editions").fetchone() == (1,)
