"""Verify selected local readiness through the real protected Runtime case routes."""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import timedelta
from decimal import Decimal
from typing import TYPE_CHECKING, Any

import pytest

from polisyos.core.artifacts import (
    ArtifactRef,
    FileSystemCAS,
    ReadOnlyFileSystemCAS,
    artifact_manifest_profile_sha256,
)
from polisyos.core.registry import build_default_registry_bundle
from polisyos.core.run.context import RunContext
from polisyos.core.security import tenant_scope
from polisyos.core.security.authz import AuthzDecision, AuthzResult
from polisyos.core.security.cell import CellSpec, CellTier
from polisyos.core.security.identity import PolicyOSRole
from polisyos.pdc import (
    Layer2S2DesignSearchInput,
    persist_s2_design_search_run,
    run_s2_shadow_design_loop,
)
from polisyos.runtime.http.permissions import RuntimePermission
from polisyos.runtime.http.services.run_design_workspace import (
    RUN_DESIGN_WORKSPACE_PROFILE_ENV,
    RunDesignWorkspaceProfile,
    load_run_design_workspace_profile,
)
from polisyos.runtime.quality.rollout_evaluation import (
    RolloutEvaluationRead,
    RolloutEvaluationRequest,
    RolloutEvaluationTrust,
    execute_rollout_evaluation,
    read_rollout_evaluation,
    read_rollout_revision_pair,
)
from polisyos.scientist.evidence.claims import (
    ClaimLedger,
    ClaimPublishability,
    ClaimRecord,
    ClaimSupportStatus,
    ClaimType,
    build_initial_append_only_ledger,
)
from polisyos.scientist.evidence.claims.audit import _persist_append_only_claim_ledger
from polisyos.scientist.evidence.decision_readiness import DecisionReadiness
from tests._helpers import runtime_http
from tests.unit.runtime.http.test_runtime_api_authz import (
    _AllowOPA,
    _build_secure_client,
    _claims,
    _fixture_bearer,
)
from tests.unit.runtime.quality.test_rollout_evaluation import _AS_OF, _basis, _profile

if TYPE_CHECKING:
    from pathlib import Path

runtime_api_env = runtime_http.runtime_api_env
runtime_http_cache_isolation = runtime_http.runtime_http_cache_isolation

_RUN_ID = "R_l10_district_access"
_COMPARISON = "district-access-staged-feasibility"
_COUNTEREXAMPLE = "district-access-spillover-rival"


@dataclass(frozen=True)
class DesignWorkspaceFixture:
    """The exact selected profile, manifest, and ClaimLedger for a local test run."""

    profile: RunDesignWorkspaceProfile
    manifest_ref: ArtifactRef
    claim_ledger_ref: ArtifactRef
    registry_bundle_ref: ArtifactRef


def persist_district_access_run(
    *,
    store: FileSystemCAS,
    rollout_store: FileSystemCAS | ReadOnlyFileSystemCAS,
    rollout: RolloutEvaluationRead,
    counterexample: RolloutEvaluationRead,
    trust: RolloutEvaluationTrust,
    tenant_id: str,
    cell_id: str,
    run_id: str = _RUN_ID,
) -> DesignWorkspaceFixture:
    """Persist the real S2 and ClaimLedger owners together for this declared test question."""
    owner = rollout.request.profile.policy_owner
    question = Layer2S2DesignSearchInput(
        case_id=rollout.case_id,
        intent_ref="urn:polisyos:question:district-access-rollout",
        grammar_ref="repo://src/polisyos/policy_grammar",
        instrument_families=("service_delivery", "capacity", "monitoring"),
        parameter_space={"rollout": ("staged", "adapted", "observe_no_change")},
        actor_ref="urn:polisyos:local:district-service-owner",
        domain="local_public_service_delivery",
        objective_refs=(f"objective://{rollout.request.profile.outcome_id}",),
        construct_refs=("construct://delivery-capacity", "construct://timely-access"),
        authority_profile_ref="authority_profile.shadow",
        generated_at=rollout.request.as_of,
    )
    common: dict[str, Any] = {
        "run_id": run_id,
        "normalized_subject": rollout.case_id,
        "readiness_level": DecisionReadiness.RESEARCH_ARTIFACT,
        "evidence_refs": [rollout.result_ref],
    }
    record = ClaimLedger(
        run_id=run_id,
        claims=[
            ClaimRecord(
                claim_id=_COMPARISON,
                claim_type=ClaimType.IMPLEMENTATION,
                text=(
                    f"{rollout.selected_strategy_id} is the candidate under the declared capacity. "
                    f"The plan serves {rollout.selected_arm.delivered_people} people. "
                    "The change in the outcome is a scenario assumption."
                ),
                support_status=ClaimSupportStatus.SUPPORTED,
                publishability=ClaimPublishability.INTERNAL_ONLY,
                **common,
            ),
            ClaimRecord(
                claim_id=_COUNTEREXAMPLE,
                claim_type=ClaimType.CAUSAL,
                text=(
                    "If delivery affects the comparison group, the planned study cannot identify "
                    f"the effect. The candidate then changes to {counterexample.selected_strategy_id}."
                ),
                support_status=ClaimSupportStatus.CONTESTED,
                publishability=ClaimPublishability.REVIEW_REQUIRED,
                counterevidence_refs=[counterexample.result_ref],
                blocked_reasons=["Comparison group exposure must be verified before release."],
                **common,
            ),
        ],
    )
    with tenant_scope(None, tenant_id=tenant_id, cell_id=cell_id):
        registry = build_default_registry_bundle(store, return_selected_profile=True)
        run = RunContext.start(
            store=store,
            registry_bundle=registry.bundle_ref,
            run_dir=store.root / "runs" / run_id,
            run_id=run_id,
            tenant_id=tenant_id,
            cell_id=cell_id,
        )
        design = persist_s2_design_search_run(
            run_s2_shadow_design_loop(question),
            store=store,
            run_id=run_id,
            tenant_id=tenant_id,
            cell_id=cell_id,
        )
        ledger = build_initial_append_only_ledger(
            record, actor_id=owner, reason="Local deterministic rollout and its spillover rival."
        )
        ref = _persist_append_only_claim_ledger(store, ledger)
        ledger_ref = ref.model_copy(
            update={
                "manifest_profile_sha256": artifact_manifest_profile_sha256(store.get_manifest(ref))
            }
        )
        refs = (design.design_record_ref, design.search_ledger_ref, design.binding_ref, ledger_ref)
        runtime_http._record_fixture_owner(store, *refs, tenant_id=tenant_id, cell_id=cell_id)
        for output in refs:
            run.add_output(output)
        manifest_ref = runtime_http._finalize_fixture_run(
            run, tenant_id=tenant_id, cell_id=cell_id, status="completed"
        )
    return DesignWorkspaceFixture(
        profile=RunDesignWorkspaceProfile(
            owner=owner,
            tenant_id=tenant_id,
            cell_id=cell_id,
            run_id=run_id,
            case_id=rollout.case_id,
            scope=rollout.scope,
            rollout_store=rollout_store,
            rollout_ref=rollout.result_ref,
            counterexample_ref=counterexample.result_ref,
            rollout_trust=trust,
            comparison_claim_id=_COMPARISON,
            counterexample_claim_id=_COUNTEREXAMPLE,
        ),
        manifest_ref=manifest_ref,
        claim_ledger_ref=ledger_ref,
        registry_bundle_ref=registry.bundle_ref,
    )


def write_workspace_profile(
    path: Path, profile: RunDesignWorkspaceProfile, rollout_store_root: Path
) -> None:
    """Write the test run's typed local startup selector."""
    payload = {
        "schema_version": "polisyos.runtime.run_design_workspace.local_profile.v1",
        "owner": profile.owner,
        "tenant_id": profile.tenant_id,
        "cell_id": profile.cell_id,
        "run_id": profile.run_id,
        "case_id": profile.case_id,
        "scope": profile.scope.model_dump(mode="json"),
        "rollout_store_root": str(rollout_store_root.resolve()),
        "rollout_ref": profile.rollout_ref.model_dump(mode="json"),
        "counterexample_ref": profile.counterexample_ref.model_dump(mode="json"),
        "rollout_trust": profile.rollout_trust.model_dump(mode="json"),
        "comparison_claim_id": profile.comparison_claim_id,
        "counterexample_claim_id": profile.counterexample_claim_id,
    }
    path.write_text(json.dumps(payload), encoding="utf-8")


class _SelectiveReviewPolicy(_AllowOPA):
    deny_workspace = False

    async def check(self, authz_input):
        if (
            self.deny_workspace
            and authz_input.request_path.endswith("/design-workspace")
            and getattr(authz_input, "action_permission", None) == RuntimePermission.RUNS_REVIEW
        ):
            return AuthzResult(
                decision=AuthzDecision.DENY,
                policy="polisyos/authz/decision",
                reasons=("SELECTED_WORKSPACE_REVIEW_WITHHELD",),
            )
        return await super().check(authz_input)


def test_selected_route_reads_missing_mixed_and_complete_from_one_profile(
    runtime_api_env: dict[str, Any], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tenant = runtime_api_env["tenant_a"]
    cell = CellSpec(tier=CellTier.SHARED, region="us-gov-west-1", max_tenants=50)
    rollout_store, trajectory, trust = _basis(tmp_path / "rollout-basis")
    request = RolloutEvaluationRequest(trajectory_ref=trajectory, as_of=_AS_OF, profile=_profile())
    rollout = read_rollout_evaluation(
        rollout_store, execute_rollout_evaluation(rollout_store, request, trust=trust), trust=trust
    )
    changed = request.model_copy(
        update={
            "as_of": _AS_OF + timedelta(hours=1),
            "previous_ref": rollout.result_ref,
            "profile": request.profile.model_copy(
                update={"intergroup_spillover_fraction": Decimal("0.25")}
            ),
        }
    )
    counterexample = read_rollout_evaluation(
        rollout_store, execute_rollout_evaluation(rollout_store, changed, trust=trust), trust=trust
    )
    wrong_prior = rollout.result_ref.model_copy(
        update={"manifest_profile_sha256": "sha256:" + "0" * 64}
    )
    with pytest.raises(ValueError, match="rollout_selected_adjacent_edition_changed"):
        read_rollout_revision_pair(
            rollout_store, counterexample.result_ref, previous_ref=wrong_prior, trust=trust
        )
    store = FileSystemCAS(runtime_api_env["cas_root"])
    selected = persist_district_access_run(
        store=store,
        rollout_store=rollout_store,
        rollout=rollout,
        counterexample=counterexample,
        trust=trust,
        tenant_id=tenant,
        cell_id=cell.cell_id,
    )
    profile_path = tmp_path / "design-workspace.json"
    write_workspace_profile(profile_path, selected.profile, rollout_store.root)
    configured = load_run_design_workspace_profile(profile_path)
    assert isinstance(configured.rollout_store, ReadOnlyFileSystemCAS)
    profile_body = json.loads(profile_path.read_text())
    profile_path.write_text(json.dumps({**profile_body, "grant_release": True}), encoding="utf-8")
    with pytest.raises(ValueError, match="grant_release"):
        load_run_design_workspace_profile(profile_path)
    profile_path.write_text(json.dumps(profile_body), encoding="utf-8")
    monkeypatch.setenv(RUN_DESIGN_WORKSPACE_PROFILE_ENV, str(profile_path))
    policy = _SelectiveReviewPolicy()
    client, _, identities = _build_secure_client(
        runtime_api_env,
        opa_client=policy,
        claims_by_token={},
        cell_spec=cell,
    )
    headers = {}
    for role in (PolicyOSRole.ADMIN, PolicyOSRole.ANALYST, PolicyOSRole.VIEWER):
        bearer = _fixture_bearer(f"design-workspace-{role.value}")
        claim = _claims(
            tenant_id=tenant, cell_id=cell.cell_id, jti=role.value, roles=frozenset({role})
        )
        identities.put_claim(bearer, claim.model_copy(update={"sub": role.value}))
        headers[role] = {"Authorization": f"Bearer {bearer}", "X-Tenant-ID": tenant}

    root = f"/api/v1/runs/{_RUN_ID}"

    def read(role=PolicyOSRole.ANALYST):
        response = client.get(f"{root}/design-workspace", headers=headers[role])
        assert response.status_code == 200, response.text
        assert response.headers["Cache-Control"] == "no-store"
        return response.json()

    # Hide only the selected payloads, keeping run status, IDs and manifest unchanged.
    claim_blob, _ = store._paths(selected.claim_ledger_ref.artifact_id)
    rollout_blob, _ = rollout_store._paths(rollout.result_ref.artifact_id)
    backup_claim = claim_blob.with_suffix(".offline")
    backup_rollout = rollout_blob.with_suffix(".offline")
    claim_blob.rename(backup_claim)
    try:
        rollout_blob.rename(backup_rollout)
        missing = read()
        backup_rollout.rename(rollout_blob)
        mixed = read()
    finally:
        if backup_rollout.exists():
            backup_rollout.rename(rollout_blob)
        backup_claim.rename(claim_blob)

    complete = read()
    assert [missing["status"], mixed["status"], complete["status"]] == [
        "missing",
        "mixed",
        "complete",
    ]
    assert missing["missing_inputs"] == ["rollout", "comparison_claim", "counterexample_claim"]
    assert mixed["missing_inputs"] == ["comparison_claim", "counterexample_claim"]
    assert complete["missing_inputs"] == []
    for edition in (missing, mixed, complete):
        assert edition["run_manifest_ref"] == complete["run_manifest_ref"]
        assert edition["rule_version"] == "run-design-workspace.v1"
        assert edition["release_status"] == "held_for_authorized_review"
    assert len(mixed["alternatives"]) == len(complete["alternatives"]) == 5
    assert complete["candidate_strategy_id"] == "staged"
    assert complete["counterexample_candidate_strategy_id"] == "observe_no_change"
    assert complete["comparison_claim"]["claim_id"] == _COMPARISON
    assert complete["counterexample_claim"]["support_status"] == "contested"
    assert complete["counterexample_claim"]["counterevidence_refs"] == [
        counterexample.result_ref.model_dump(mode="json")
    ]
    assert read(PolicyOSRole.ADMIN) == complete
    viewer = client.get(f"{root}/design-workspace", headers=headers[PolicyOSRole.VIEWER])
    assert viewer.status_code == 403, viewer.text
    generic = client.get(f"{root}/authority-values", headers=headers[PolicyOSRole.VIEWER])
    assert generic.status_code == 200, generic.text
    assert "design_workspace" not in generic.json()
    assert (
        next(v for v in generic.json()["values"] if v["value_id"] == "readiness.composite_verdict")[
            "refusal_code"
        ]
        == "no_runtime_composition_rule"
    )

    paper = client.get(f"{root}/case-inspection", headers=headers[PolicyOSRole.ANALYST])
    assert paper.status_code == 200, paper.text
    assert paper.json()["case_record"]["case_id"] == complete["case_id"]
    assert paper.json()["source"]["manifest_ref"] == complete["run_manifest_ref"]
    assert complete["claim_ledger_ref"] in [
        link["artifact_ref"] for link in paper.json()["artifact_links"]
    ]
    replay = client.get(
        f"{root}/case-inspection",
        params=paper.json()["replay_pins"],
        headers=headers[PolicyOSRole.ANALYST],
    )
    assert replay.content == paper.content
    assert (
        client.get(f"{root}/case-inspection", headers=headers[PolicyOSRole.VIEWER]).status_code
        == 403
    )
    policy.deny_workspace = True
    denied = client.get(f"{root}/design-workspace", headers=headers[PolicyOSRole.ANALYST])
    assert denied.status_code == 403, denied.text
    assert "alternatives" not in denied.json()
    assert (
        client.get(f"{root}/case-inspection", headers=headers[PolicyOSRole.ANALYST]).status_code
        == 200
    )
