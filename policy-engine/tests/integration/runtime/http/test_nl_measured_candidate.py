"""Exercise the measured capacity candidate through framing and the NL worker."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from fastapi.testclient import TestClient

from polisyos.core.artifacts import (
    ArtifactRef,
    FileSystemCAS,
    artifact_ref_identity_key,
    ensure_ir_artifact_store,
    input_ref_from_artifact_ref,
)
from polisyos.core.security import (
    AccessScope,
    CellRegistry,
    CellSpec,
    CellTier,
    PIIAccessLevel,
    PolicyOSRole,
    SPIFFEIdentityProvider,
    TenantSpec,
    tenant_scope,
)
from polisyos.data_forge.read_api.catalog import build_slice0_fixture_catalog_graph
from polisyos.fabric.ingestion.source_rights import SourceHolder, SourceRightsJournal
from polisyos.ir import NCMSpec, persist_ncm_spec
from polisyos.ir.analytics.ncm import ExogenousSpec, StructuralEquation
from polisyos.runtime.http.app import create_runtime_api_app
from polisyos.runtime.http.services.adapters.core_run import load_terminal_core_run_source
from polisyos.runtime.http.services.control_plane_store import ControlJobRecord
from polisyos.runtime.http.services.source_retirement import SourceRetirementService
from polisyos.runtime.quality import capacity_candidate_handoff
from polisyos.runtime.quality.capacity_candidate_handoff import (
    CAPACITY_CANDIDATE_HANDOFF_KIND,
    read_capacity_candidate_handoff,
)
from polisyos.runtime.quality.problem_framing import (
    CAPACITY_CANDIDATE_CONTEXT_KEY,
    FRAMING_CONTEXT_KEY,
    ProblemFramingReadback,
    ProblemFramingSelectionRequest,
)
from polisyos.runtime.quality.search_scale import (
    read_search_scale,
    read_search_scale_request,
)
from polisyos.runtime.quality.substrate_registry import CatalogServingSourceSelection
from tests._helpers.control_worker import dispatch_one_control_job
from tests.integration.core_runtime import test_fabric_search_scale_observations as measured_fixture
from tests.integration.core_runtime import test_fabric_semantic_model_input as fabric_fixture
from tests.integration.runtime.http.test_control_job_status_audience import _CanonicalPolicy
from tests.integration.runtime.http.test_nl_reviewed_source_claims import (
    _ISSUER,
    _SUBJECT,
    _TENANT,
    _headers,
)
from tests.integration.runtime.http.test_source_retirement import _issue, _signed_revocation

_INTAKE = "/api/v1/control/runs/nl/framing"
_LAUNCH = "/api/v1/control/runs/nl"
_SEARCH_KIND = "runtime.quality.search_scale.selection"
_WORLD_SCOPE = "fictional treasury balance"
_KNOWN_AT = datetime(2099, 1, 1, tzinfo=UTC)
_EXCERPT = (
    "For this fictional treasury, compare a transfer of one unit with a transfer of two units "
    "across North and South, with a protected cohort spanning both districts."
)
_QUESTION = (
    f"{_EXCERPT} The selected frame evaluates the two-unit transfer against the annual opening "
    "balance."
)


def _population_ncm(
    store: FileSystemCAS,
    snapshot_ref: ArtifactRef,
    *,
    framing_ref: ArtifactRef | None = None,
    ports_ref: ArtifactRef | None = None,
) -> ArtifactRef:
    """Persist a small assumed model with aggregate, protected, and district outputs."""
    nodes = (
        "balance",
        "transfer",
        "overall_capacity",
        "protected_floor",
        "north_capacity",
        "south_capacity",
    )
    equations = {
        "balance": ([], {}, 0.0),
        "transfer": ([], {}, 0.0),
        "overall_capacity": (["balance", "transfer"], {"balance": 1.0, "transfer": 1.0}, 0.0),
        "protected_floor": (["balance"], {"balance": 1.0}, 0.0),
        "north_capacity": (["transfer"], {"transfer": 1.0}, 9.0),
        "south_capacity": (["transfer"], {"transfer": 1.0}, 4.0),
    }
    selected = persist_ncm_spec(
        ensure_ir_artifact_store(store),
        NCMSpec(
            endogenous_vars=list(nodes),
            exogenous_specs=[
                ExogenousSpec(variable=f"u_{node}", associated_endogenous=node) for node in nodes
            ],
            structural_equations=[
                StructuralEquation(
                    variable=node,
                    parents=parents,
                    exogenous=f"u_{node}",
                    equation_type="linear",
                    equation_params={"coefficients": coefficients, "intercept": intercept},
                )
                for node, (parents, coefficients, intercept) in equations.items()
            ],
            independence_model="dag_markov",
            fit_method="symbolic_controlled_local",
        ),
        inputs=[
            input_ref_from_artifact_ref(snapshot_ref, role="fabric_stock_snapshot"),
            *(
                [input_ref_from_artifact_ref(framing_ref, role="frame_0")]
                if framing_ref is not None
                else []
            ),
            *(
                [input_ref_from_artifact_ref(ports_ref, role="model_input_ports")]
                if ports_ref is not None
                else []
            ),
        ],
    )
    return ArtifactRef.model_validate(selected.model_dump(mode="python"))


def _frame_payload(
    model_id: str, occurrence_ref: ArtifactRef, ports_ref: ArtifactRef | None = None
) -> dict[str, object]:
    """Declare overall, protected-cohort, and two district outputs from the selected cell."""
    return {
        "question": _QUESTION,
        "language": "en",
        "frames": [
            {
                "frame_id": "treasury_balance",
                "source_excerpt": _EXCERPT,
                "problem_statement": "Compare two candidate transfers against the recorded opening balance.",
                "domain": "fictional_treasury",
                "objectives": [
                    {
                        "objective_id": "overall_capacity",
                        "description": "Maintain overall capacity across the framed districts",
                        "metric_id": "overall_capacity",
                        "direction": "maximize",
                    }
                ],
                "target_population": [
                    {
                        "population_id": "north",
                        "name": "North",
                        "eligibility": (
                            "North district capacity; the protected cohort spans North and South"
                        ),
                    },
                    {
                        "population_id": "south",
                        "name": "South",
                        "eligibility": (
                            "South district capacity; the protected cohort spans North and South"
                        ),
                    },
                ],
                "jurisdiction_time": {
                    "region": "fictional treasury",
                    "valid_time": "2022-01-01 through 2022-12-31",
                    "as_of": _KNOWN_AT.isoformat(),
                    "policy_time": "2099-01-01",
                    "data_time": "2022 annual opening balance",
                },
                "outcome": {
                    "target_variable": "overall_capacity",
                    "metric_id": "overall_capacity",
                    "estimand": "Overall capacity after the declared candidate transfer",
                    "direction": "maximize",
                },
                "measurement_version": "annual_opening_treasury_balance_v1",
                "candidate_lever_space": {
                    "allowed_operator_kinds": ["treasury_transfer"],
                    "candidate_levers": [
                        {
                            "lever_id": "transfer",
                            "operator_kind": "treasury_transfer",
                            "instrument": "one-time treasury transfer",
                            "target_slot": "transfer",
                        }
                    ],
                },
                "capacity_parameters": {"transfer": "2"},
                "capacity_profile": {
                    "model_artifact_id": model_id,
                    "world_scope": _WORLD_SCOPE,
                    "known_at": _KNOWN_AT.isoformat(),
                    "protected_minimum": "9",
                    "evidence": {
                        "transfer": "0",
                        "overall_capacity": "17.25",
                        "protected_floor": "17.25",
                        "north_capacity": "9",
                        "south_capacity": "4",
                    },
                    "observed_inputs": {"balance": occurrence_ref.model_dump(mode="json")},
                    **(
                        {"input_ports_ref": ports_ref.model_dump(mode="json")}
                        if ports_ref is not None
                        else {}
                    ),
                    "outcome_path": [[1, "overall_capacity", "protected_floor"]],
                    "population_outcomes": [
                        {"period": 1, "metric_id": "north_capacity", "population_id": "north"},
                        {"period": 1, "metric_id": "south_capacity", "population_id": "south"},
                    ],
                },
            }
        ],
    }


def _candidate_context(model_ref: ArtifactRef, *, changed: bool = False) -> dict[str, object]:
    """Request preparation from the exact model and its two bounded interventions."""
    second = 3 if changed else 2
    return {
        "mode": "prepare_measured_v1",
        "model_ref": model_ref.model_dump(mode="json"),
        "proposals": [
            {"label": "one", "do": {"transfer": 1}, "resource_units": 1},
            {"label": "two", "do": {"transfer": second}, "resource_units": second},
        ],
        "seed": 23,
        "wall_seconds": 60,
        "tariff_microcredits_per_attempt": 1,
    }


def _search_selection_ids(store: FileSystemCAS) -> set[str]:
    """Return only persisted search selection identities from the scoped CAS."""
    return {
        str(artifact_id)
        for artifact_id in store.iter_artifact_ids()
        if store.get_manifest(artifact_id).kind == _SEARCH_KIND
    }


def _launch(
    client: Any,
    service: Any,
    *,
    headers: dict[str, str],
    question: str,
    snapshot_ref: ArtifactRef,
    framing: ProblemFramingSelectionRequest,
    model_ref: ArtifactRef,
    explicit_profile: bool = False,
    changed_parameters: bool = False,
    candidate_context: dict[str, object] | None = None,
    before_dispatch: Callable[[], None] | None = None,
) -> Any:
    """Queue one candidate-only worker run and dispatch it through the real handler."""
    profile_fields = {}
    if explicit_profile:
        profile = service._registry_providers.model_profiles.get("qwen3_235b_gonka")
        assert profile is not None
        profile_fields = {
            "llm_model": profile.model_id,
            "llm_models": [profile.model_id],
            "llm_profile_ids": [profile.profile_id],
        }
    response = client.post(
        _LAUNCH,
        headers=headers,
        json={
            "request": question,
            "execution_profile": "dev",
            "llm_model": "Qwen/Qwen3-235B-A22B-Instruct-2507-FP8",
            **profile_fields,
            "max_iterations": 1,
            "data_source": {"data_snapshot_ref": snapshot_ref.model_dump(mode="json")},
            "context": {
                FRAMING_CONTEXT_KEY: {
                    "revision_ref": framing.revision_ref.model_dump(mode="json"),
                    "frame_id": framing.frame_id,
                    "frame_scope_ref": framing.frame_scope_ref,
                },
                CAPACITY_CANDIDATE_CONTEXT_KEY: (
                    _candidate_context(model_ref, changed=changed_parameters)
                    if candidate_context is None
                    else candidate_context
                ),
            },
        },
    )
    assert response.status_code == 200, response.text
    job_id = str(response.json()["job_id"])
    if before_dispatch is not None:
        before_dispatch()
    return _dispatch_launch(service, job_id)


def _dispatch_launch(service: Any, job_id: str) -> ControlJobRecord:
    dispatch_one_control_job(
        store=service._control_store,
        handler=service._process_control_job,
        expected_job_id=job_id,
    )
    job = service._control_store.get_job(job_id)
    assert job is not None
    return job


@pytest.mark.integration
@pytest.mark.parametrize(
    "source_use", ["derived", "port_bound", "profile_port_bound", "derive_only", "private_original"]
)
def test_measured_capacity_candidate_runs_only_after_exact_http_frame_and_source_bindings(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, source_use: str
) -> None:
    """Prepare from Fabric in /nl, keep the measured ref out of compiler context, then reopen."""
    exercise_measured_capacity_candidate(tmp_path, monkeypatch, source_use)


def exercise_measured_capacity_candidate(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    source_use: str,
    *,
    submit_replay: Callable[
        [Any, dict[str, str], str, dict[str, str], Callable[[str], ControlJobRecord]],
        ControlJobRecord,
    ]
    | None = None,
) -> None:
    """Run the same worker and receipt checks for test-client or live browser submission."""
    explicit_profile = source_use == "profile_port_bound"
    if explicit_profile:
        source_use = "port_bound"
    monkeypatch.setenv("POLISYOS_EXECUTION_PROFILE", "dev")
    monkeypatch.setenv("POLISYOS_CONTROL_WORKER_BACKEND", "external")
    monkeypatch.setenv("POLISYOS_CONTROL_STATE_STORE_BACKEND", "sqlite")
    monkeypatch.setenv("POLISYOS_CONTROL_SQLITE_PATH", str(tmp_path / "control.sqlite3"))
    monkeypatch.setenv("POLISYOS_LLM_SIMULATION_MODE", "1")
    monkeypatch.setenv("POLISYOS_CACHE_HOME", str(tmp_path / "cache"))

    cell = CellSpec(tier=CellTier.SHARED, region="us-gov-west-1", max_tenants=20)
    cells = CellRegistry()
    cells.register_cell(cell)
    cells.register_tenant(
        TenantSpec(tenant_id=_TENANT, name="Fixture treasury", region=cell.region), cell.cell_id
    )
    signing_key = Ed25519PrivateKey.generate()
    identity = SPIFFEIdentityProvider(
        keycloak_issuer_url=_ISSUER,
        keycloak_jwks_uri=f"{_ISSUER}/jwks",
        expected_audience="polisyos-web",
        allowed_jwt_kids=frozenset({"local-test-key"}),
    )
    picked = SimpleNamespace(key=signing_key.public_key())
    jwks = SimpleNamespace(get_signing_key_from_jwt=lambda _: picked)
    monkeypatch.setattr(identity, "_get_jwks_client", lambda _: jwks)
    scope_owner = AccessScope(
        tenant_id=_TENANT,
        cell_id=cell.cell_id,
        principal_type="user",
        user_sub=_SUBJECT,
        roles=frozenset({PolicyOSRole.ANALYST}),
        max_pii_tier=PIIAccessLevel.NONE,
        mfa_verified=True,
    )
    tenant = _TENANT
    cell = scope_owner.cell_id
    assert cell is not None
    cas_root = tmp_path / ".polisyos"
    catalog_root = tmp_path / "catalog"
    build_slice0_fixture_catalog_graph(catalog_root)
    signer = Ed25519PrivateKey.generate()
    holder = SourceHolder(issuer_id="fixture-treasury", tenant_id="holder", cell_id="holder-cell")
    rights = SourceRightsJournal(
        tmp_path / "local-rights.sqlite3",
        holder_keys={holder: signer.public_key().public_bytes_raw()},
    )
    policy = SourceRetirementService(
        cas=FileSystemCAS(tmp_path / ".polisyos"),
        rights=rights,
        served_scopes=frozenset({(tenant, cell)}),
        use_purpose="research_review",
        use_audience="local_organization",
    )
    app = create_runtime_api_app(
        cas_root=cas_root,
        core_runs_root=tmp_path / "runs",
        repo_root=tmp_path,
        enable_security_middlewares=True,
        allow_fixture_identity=False,
        cell_registry=cells,
        identity_provider=identity,
        opa_client=_CanonicalPolicy(),
        source_retirement=policy,
        catalog_source_selection=CatalogServingSourceSelection(
            snapshot_root=catalog_root,
            source_owner_root=catalog_root,
            database_relative_path=Path("catalog.duckdb"),
            catalog_run_profile="prod_full",
        ),
    )
    with TestClient(app) as client:
        service = app.state._control_service
        with tenant_scope(None, tenant_id=tenant, cell_id=cell):
            store = FileSystemCAS(cas_root, tenant_id=tenant, cell_id=cell)
            with monkeypatch.context() as source_scope:
                source_scope.setattr(fabric_fixture, "TENANT", tenant)
                source_scope.setattr(fabric_fixture, "CELL", cell)
                snapshot_ref, port, occurrence_ref, occurrence, _registry = (
                    measured_fixture._capture(tmp_path, store, source_scope, opening_balance=17.25)
                )
            assert occurrence.source_selection.snapshot_ref.artifact_id == snapshot_ref.artifact_id
            assert occurrence.source_selection.source_scope == port.scope
            assert occurrence.canonical_value == "17.25"
            # Batch snapshots can record ownership only in the scoped CAS index.
            assert store.has_scoped_read_owner(tenant_id=tenant, cell_id=cell)
            assert not store.has_scoped_read_owner(tenant_id=tenant, cell_id="other-cell")
            scope = store.get_manifest(snapshot_ref).tenant_context
            assert scope is None or (scope.tenant_id, scope.cell_id) == (tenant, cell)
            origin = occurrence.source_selection.payload_ref
            granted_ref = snapshot_ref if source_use == "private_original" else origin
            grant, event = _issue(
                rights,
                signer=signer,
                holder=holder,
                user=scope_owner,
                grant_id="treasury-fixture-17",
                source_id="fabric-fixture-opening-stock-17",
                original=store.get_bytes(granted_ref),
                with_model=source_use != "derive_only",
            )
            rights.bind_artifacts(scope_owner, grant, (granted_ref,))
            assert policy.dependencies_for(snapshot_ref, scope=scope_owner) == (grant.grant_id,)
            assert (policy.original_source_use(snapshot_ref, scope=scope_owner) is not None) == (
                source_use == "private_original"
            )
            base_model_ref = _population_ncm(store, snapshot_ref)
            ports_ref = (
                measured_fixture._scale_ports(store, port) if source_use == "port_bound" else None
            )

        payload = _frame_payload(str(base_model_ref.artifact_id), occurrence_ref, ports_ref)
        frame_response = client.post(
            _INTAKE,
            headers=_headers(signing_key, cell),
            json=payload,
        )
        assert frame_response.status_code == 200, frame_response.text
        frame = ProblemFramingReadback.model_validate(frame_response.json())
        framing = ProblemFramingSelectionRequest(
            revision_ref=frame.revision_ref,
            frame_id="treasury_balance",
            frame_scope_ref=frame.frame_scope_refs["treasury_balance"],
        )
        with tenant_scope(None, tenant_id=tenant, cell_id=cell):
            model_ref = _population_ncm(
                store, snapshot_ref, framing_ref=frame.revision_ref, ports_ref=ports_ref
            )
            model_manifest = store.get_manifest(model_ref)
            assert model_ref.artifact_id == base_model_ref.artifact_id
            assert model_ref.manifest_profile_sha256 != base_model_ref.manifest_profile_sha256
            assert model_manifest.inputs == [
                input_ref_from_artifact_ref(snapshot_ref, role="fabric_stock_snapshot"),
                input_ref_from_artifact_ref(frame.revision_ref, role="frame_0"),
                *(
                    [input_ref_from_artifact_ref(ports_ref, role="model_input_ports")]
                    if ports_ref is not None
                    else []
                ),
            ]
            baseline_searches = _search_selection_ids(store)
            assert baseline_searches == set()

        searches: list[object] = []
        execute_search = capacity_candidate_handoff.execute_search_scale

        def record_search(store: Any, request: Any) -> ArtifactRef:
            searches.append(request)
            return execute_search(store, request)

        monkeypatch.setattr(capacity_candidate_handoff, "execute_search_scale", record_search)
        compiler_contexts: list[Mapping[str, object]] = []
        trusted_contexts: list[Mapping[str, object]] = []
        original_compile = service.compile_and_run_recursive_generation_cycle

        async def capture_compiler_context(**kwargs: Any) -> Any:
            context = kwargs["context"]
            assert isinstance(context, Mapping)
            compiler_contexts.append(dict(context))
            trusted = kwargs.get("trusted_source_context")
            if isinstance(trusted, Mapping):
                trusted_contexts.append(dict(trusted))
            return await original_compile(**kwargs)

        monkeypatch.setattr(
            service, "compile_and_run_recursive_generation_cycle", capture_compiler_context
        )

        with tenant_scope(None, tenant_id=tenant, cell_id=cell):
            if source_use not in {"derived", "port_bound"}:
                refused = _launch(
                    client,
                    service,
                    headers=_headers(signing_key, cell),
                    question=_QUESTION,
                    snapshot_ref=snapshot_ref,
                    framing=framing,
                    model_ref=model_ref,
                )
                assert _search_selection_ids(store) == baseline_searches
                assert searches == []
                assert compiler_contexts == []
                assert refused.state == "failed", refused.error_message
                assert (refused.error_message or "").startswith("nl_source_use_refused:")
                assert "capacity_candidate_handoff_ref" not in refused.progress
                return

            with monkeypatch.context() as source_scope:
                source_scope.setattr(fabric_fixture, "TENANT", tenant)
                source_scope.setattr(fabric_fixture, "CELL", cell)
                foreign_snapshot, _foreign_port, _foreign_occurrence_ref, _foreign_occurrence, _ = (
                    measured_fixture._capture(tmp_path, store, source_scope, opening_balance=18.25)
                )
            assert foreign_snapshot.artifact_id != snapshot_ref.artifact_id
            foreign = _launch(
                client,
                service,
                headers=_headers(signing_key, cell),
                question=_QUESTION,
                snapshot_ref=foreign_snapshot,
                framing=framing,
                model_ref=model_ref,
            )
            assert foreign.state == "failed", foreign.error_message
            assert (foreign.error_message or "").startswith("nl_capacity_candidate_not_admitted:")
            assert "capacity_candidate_handoff_ref" not in foreign.progress
            assert _search_selection_ids(store) == baseline_searches

            changed = _launch(
                client,
                service,
                headers=_headers(signing_key, cell),
                question=_QUESTION,
                snapshot_ref=snapshot_ref,
                framing=framing,
                model_ref=model_ref,
                changed_parameters=True,
            )
            assert changed.state == "failed", changed.error_message
            assert (changed.error_message or "").startswith("nl_capacity_candidate_not_admitted:")
            assert "capacity_candidate_handoff_ref" not in changed.progress
            assert _search_selection_ids(store) == baseline_searches
            assert compiler_contexts == []
            assert searches == []

            if ports_ref is not None:
                for other in (
                    None,
                    measured_fixture._scale_ports(store, port, variable="transfer"),
                ):
                    wrong_model = _population_ncm(
                        store, snapshot_ref, framing_ref=frame.revision_ref, ports_ref=other
                    )
                    assert wrong_model.artifact_id == model_ref.artifact_id
                    assert wrong_model.manifest_profile_sha256 != model_ref.manifest_profile_sha256
                    refused = _launch(
                        client,
                        service,
                        headers=_headers(signing_key, cell),
                        question=_QUESTION,
                        snapshot_ref=snapshot_ref,
                        framing=framing,
                        model_ref=wrong_model,
                    )
                    assert refused.state == "failed", refused.error_message
                    assert (refused.error_message or "").startswith(
                        "nl_capacity_candidate_not_admitted:"
                    )
                    assert "capacity_candidate_handoff_ref" not in refused.progress
                    assert not searches and not compiler_contexts
                    assert _search_selection_ids(store) == baseline_searches

            completed = _launch(
                client,
                service,
                headers=_headers(signing_key, cell),
                question=_QUESTION,
                snapshot_ref=snapshot_ref,
                framing=framing,
                model_ref=model_ref,
                explicit_profile=explicit_profile,
            )
            assert completed.state == "completed", completed.error_message
            assert "capacity_candidate_handoff_ref" in completed.progress
            assert len(compiler_contexts) == 1
            assert len(searches) == 1
            compiler_dump = repr(compiler_contexts[0])
            trusted_dump = repr(trusted_contexts[0])
            assert CAPACITY_CANDIDATE_CONTEXT_KEY not in compiler_dump
            assert "observed_inputs" not in compiler_dump
            assert str(occurrence_ref.artifact_id) not in compiler_dump
            assert occurrence.canonical_value not in compiler_dump
            assert str(occurrence_ref.artifact_id) not in trusted_dump
            assert occurrence.canonical_value not in trusted_dump
            assert len(_search_selection_ids(store)) == 1

            fresh = FileSystemCAS(cas_root, tenant_id=tenant, cell_id=cell)
            terminal = load_terminal_core_run_source(
                store=fresh,
                core_runs_root=service._core_runs_root,
                run_id=completed.progress["core_run_id"],
            )
            handoff_ref = ArtifactRef.model_validate(
                completed.progress["capacity_candidate_handoff_ref"]
            )
            assert handoff_ref.kind == CAPACITY_CANDIDATE_HANDOFF_KIND
            assert handoff_ref.manifest_profile_sha256 is not None
            handoff = read_capacity_candidate_handoff(fresh, terminal, handoff_ref)
            assert handoff.authority_purpose == "candidate_only"
            assert artifact_ref_identity_key(
                handoff.data_snapshot_ref
            ) == artifact_ref_identity_key(snapshot_ref)
            assert handoff.search_ref.kind == _SEARCH_KIND
            search = read_search_scale(fresh, handoff.search_ref)
            request = read_search_scale_request(fresh, handoff.search_ref)
            assert search.status == "complete"
            assert search.authority == "candidate_only"
            assert search.profile is not None
            assert artifact_ref_identity_key(
                search.profile.observations[0].occurrence_ref
            ) == artifact_ref_identity_key(occurrence_ref)
            assert search.profile.evidence["balance"] == 17.25
            assert artifact_ref_identity_key(
                request.profile.model_ref
            ) == artifact_ref_identity_key(model_ref)
            assert request.profile.evidence["transfer"] == 0.0
            (point,) = request.profile.outcome_path
            assert (point.period, point.overall, point.protected) == (
                1,
                "overall_capacity",
                "protected_floor",
            )
            assert tuple(
                (item.metric_id, item.population_id) for item in point.population_outcomes
            ) == (("north_capacity", "north"), ("south_capacity", "south"))
            assert handoff.comparison.selected.do == {"transfer": 2.0}
            assert handoff.comparison.selected.values == ((19.25, 17.25),)
            assert handoff.comparison.selected.population_values == ({"north": 11, "south": 6},)
            assert len(handoff.comparison.alternatives) == 1
            assert "snapshot_derivation_not_established" in handoff.comparison.limits
            assert "no_causal_effect" in handoff.comparison.limits
            assert "no_implementation_cost" in handoff.comparison.limits
            assert "no_decision_or_publication_authority" in handoff.comparison.limits

            if ports_ref is None:
                # A prior author assignment proves only a candidate mapping.
                # Reopening needs a selected declaration that confirms the
                # measured inputs match the saved model's input ports.
                assignment_only = _launch(
                    client,
                    service,
                    headers=_headers(signing_key, cell),
                    question=_QUESTION,
                    snapshot_ref=snapshot_ref,
                    framing=framing,
                    model_ref=model_ref,
                    candidate_context={
                        "mode": "reopen_measured_v1",
                        "run_id": completed.progress["core_run_id"],
                        "handoff_ref": handoff_ref.model_dump(mode="json"),
                    },
                )
                assert assignment_only.state == "failed", assignment_only.error_message
                assert (assignment_only.error_message or "").startswith(
                    "nl_capacity_candidate_not_admitted:"
                )
                assert "capacity_candidate_handoff_ref" not in assignment_only.progress
                assert len(compiler_contexts) == 1
                assert len(searches) == 1
                assert _search_selection_ids(store) == baseline_searches | {
                    str(handoff.search_ref.artifact_id)
                }

            # Reopen the prior measured handoff through the same HTTP and worker
            # route. The browser supplies only the prior run and selected receipt.
            # Runtime must resolve the full handoff, then bind the new receipt to
            # the new authenticated attempt.
            if ports_ref is not None:
                previous_context = {
                    "mode": "reopen_measured_v1",
                    "run_id": completed.progress["core_run_id"],
                    "handoff_ref": handoff_ref.model_dump(mode="json"),
                }
                if submit_replay is None:
                    reopened = _launch(
                        client,
                        service,
                        headers=_headers(signing_key, cell),
                        question=_QUESTION,
                        snapshot_ref=snapshot_ref,
                        framing=framing,
                        model_ref=model_ref,
                        candidate_context=previous_context,
                        explicit_profile=explicit_profile,
                    )
                else:
                    run_id = str(completed.progress["core_run_id"])
                    headers = _headers(signing_key, cell)
                    paper = client.get(f"/api/v1/runs/{run_id}/paper", headers=headers)
                    assert paper.status_code == 200, paper.text
                    pins = paper.json()["replay_pins"]
                    reopened = submit_replay(
                        app, headers, run_id, pins, lambda job_id: _dispatch_launch(service, job_id)
                    )
                assert reopened.state == "completed", reopened.error_message
                assert len(searches) == 1
                assert len(compiler_contexts) == 2
                assert _search_selection_ids(store) == baseline_searches | {
                    str(handoff.search_ref.artifact_id)
                }
                new_ref = ArtifactRef.model_validate(
                    reopened.progress["capacity_candidate_handoff_ref"]
                )
                assert new_ref.kind == CAPACITY_CANDIDATE_HANDOFF_KIND
                assert new_ref != handoff_ref
                new_terminal = load_terminal_core_run_source(
                    store=fresh,
                    core_runs_root=service._core_runs_root,
                    run_id=reopened.progress["core_run_id"],
                )
                assert new_terminal.run_id != terminal.run_id
                assert any(
                    artifact_ref_identity_key(ref) == artifact_ref_identity_key(handoff_ref)
                    for ref in new_terminal.manifest.inputs
                )
                new_handoff = read_capacity_candidate_handoff(fresh, new_terminal, new_ref)
                assert new_handoff.run_id == new_terminal.run_id
                assert new_handoff.control_job_id == reopened.job_id
                assert new_handoff.control_job_id != handoff.control_job_id
                assert new_handoff.control_job_attempt >= 1
                assert artifact_ref_identity_key(
                    new_handoff.search_ref
                ) == artifact_ref_identity_key(handoff.search_ref)
                assert new_handoff.selected_program_id == handoff.selected_program_id
                assert new_handoff.comparison == handoff.comparison
                assert new_handoff.comparison.limits == handoff.comparison.limits
                reopened_paper = client.get(
                    f"/api/v1/runs/{new_terminal.run_id}/paper",
                    headers=_headers(signing_key, cell),
                )
                assert reopened_paper.status_code == 200, reopened_paper.text
                assert reopened_paper.headers["Cache-Control"] == "no-store"
                reopened_case = reopened_paper.json()["case_record"]
                assert reopened_case["availability"] == "candidate_capacity"
                assert reopened_case["authority_purpose"] == "candidate_only"
                assert reopened_case["comparison"] == new_handoff.comparison.model_dump(mode="json")
                assert reopened_case["measurement_basis"] == {
                    "mode": "declared_inputs_matched",
                    "measured_input_count": 1,
                    "assumed_input_count": 5,
                    "equation_derivation": "not_established",
                    "source_currentness": "not_established",
                }
                assert reopened_case["capacity_handoff_ref"] == new_ref.model_dump(mode="json")
                assert str(handoff_ref.artifact_id) not in reopened_paper.text
                if explicit_profile or submit_replay is not None:
                    assert "_policyos_selected_llm_profile" in compiler_contexts[-1]
                assert len(trusted_contexts) == len(compiler_contexts)
                for captured in (*compiler_contexts, *trusted_contexts):
                    assert CAPACITY_CANDIDATE_CONTEXT_KEY not in repr(captured)
                    assert str(handoff_ref.artifact_id) not in repr(captured)
                    assert handoff_ref.manifest_profile_sha256 not in repr(captured)

                refusal_inputs = (
                    {**previous_context, "run_id": "changed-prior-run"},
                    {
                        **previous_context,
                        "handoff_ref": {
                            **handoff_ref.model_dump(mode="json"),
                            "manifest_profile_sha256": "sha256:" + "0" * 64,
                        },
                    },
                    {**previous_context, "actor_subject": "untrusted-caller"},
                )
                for rejected_context in refusal_inputs:
                    refused = _launch(
                        client,
                        service,
                        headers=_headers(signing_key, cell),
                        question=_QUESTION,
                        snapshot_ref=snapshot_ref,
                        framing=framing,
                        model_ref=model_ref,
                        candidate_context=rejected_context,
                    )
                    assert refused.state == "failed", refused.error_message
                    assert (refused.error_message or "").startswith(
                        "nl_capacity_candidate_not_admitted:"
                    )
                    assert "capacity_candidate_handoff_ref" not in refused.progress
                assert len(compiler_contexts) == 2
                assert len(searches) == 1
                assert _search_selection_ids(store) == baseline_searches | {
                    str(handoff.search_ref.artifact_id)
                }

            assert policy.dependencies_for(handoff_ref, scope=scope_owner) == (grant.grant_id,)
            backed_refs = (origin, snapshot_ref, occurrence_ref, handoff.search_ref, handoff_ref)
            saved_bytes = tuple(fresh.get_bytes(ref) for ref in backed_refs)

        access = f"/api/v1/runs/{completed.progress['core_run_id']}"
        endpoints = (f"{access}/paper", f"{access}/case-inspection")
        pins = None
        for endpoint in endpoints:
            served = client.get(endpoint, headers=_headers(signing_key, cell), params=pins)
            assert served.status_code == 200, served.text
            assert served.headers["Cache-Control"] == "no-store"
            packet = served.json()
            case = packet["case_record"]
            assert case["availability"] == "candidate_capacity"
            assert case["authority_purpose"] == "candidate_only"
            assert case["comparison"] == handoff.comparison.model_dump(mode="json")
            assert case["measurement_basis"] == {
                "mode": "declared_inputs_matched" if ports_ref is not None else "author_assignment",
                "measured_input_count": 1,
                "assumed_input_count": 5,
                "equation_derivation": "not_established",
                "source_currentness": "not_established",
            }
            assert str(occurrence_ref.artifact_id) not in served.text
            assert case["capacity_handoff_ref"] == handoff_ref.model_dump(mode="json")
            if pins is not None:
                assert packet["replay_pins"] == pins
            pins = packet["replay_pins"]

        def revoke() -> None:
            rights.revoke(_signed_revocation(signer, grant, event))

        if ports_ref is not None:
            with tenant_scope(None, tenant_id=tenant, cell_id=cell):
                expired = _launch(
                    client,
                    service,
                    headers=_headers(signing_key, cell),
                    question=_QUESTION,
                    snapshot_ref=snapshot_ref,
                    framing=framing,
                    model_ref=model_ref,
                    candidate_context=previous_context,
                    before_dispatch=revoke,
                )
            assert expired.state == "failed", expired.error_message
            assert "capacity_candidate_handoff_ref" not in expired.progress
            assert len(searches) == 1 and len(compiler_contexts) == 2
        else:
            revoke()
        assert rights.current_head(grant.grant_id).status == "revoked"
        for endpoint in endpoints:
            denied = client.get(endpoint, headers=_headers(signing_key, cell), params=pins)
            assert denied.status_code == 403, denied.text
            assert denied.json()["code"] == "artifact_source_delivery_refused"
            assert "case_record" not in denied.json()
        with tenant_scope(None, tenant_id=tenant, cell_id=cell):
            assert tuple(fresh.get_bytes(ref) for ref in backed_refs) == saved_bytes
