from __future__ import annotations

import argparse
import importlib
import json
import os
import sys
import tempfile
from contextlib import ExitStack, asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING

import uvicorn
from pydantic_core import to_jsonable_python

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Callable, ContextManager

    from fastapi import FastAPI

    from polisyos.core.artifacts import ArtifactRef, FileSystemCAS
    from polisyos.pdc import Layer2S2DesignSearchInput


def _load_fixture_builder() -> Callable[..., dict[str, object]]:
    policy_engine_root = Path(__file__).resolve().parents[3]
    import_roots = [
        policy_engine_root / "src",
        policy_engine_root,
        policy_engine_root / "tests",
    ]
    for root in import_roots:
        root_str = str(root)
        if root_str not in sys.path:
            sys.path.insert(0, root_str)

    module = importlib.import_module("_helpers.runtime_http")
    return module.build_runtime_api_env


def _ensure_policy_engine_import_roots() -> None:
    policy_engine_root = Path(__file__).resolve().parents[3]
    for root in (
        policy_engine_root / "src",
        policy_engine_root,
        policy_engine_root / "tests",
        Path(__file__).resolve().parent / "fixture_support",
    ):
        root_str = str(root)
        if root_str not in sys.path:
            sys.path.insert(0, root_str)


def _assert_dashboard_fixture_clean(payload: object) -> None:
    _ensure_policy_engine_import_roots()
    from tools.ops_runners.runtime.quality_benchmark_authority import (
        assert_no_benchmark_contamination,
    )

    assert_no_benchmark_contamination(payload, surface="dashboard_fixture")


def _serialize_fixture_metadata(metadata: dict[str, object]) -> str:
    """Encode typed fixture metadata without stringifying nested model values."""
    return json.dumps(to_jsonable_python(metadata), indent=2)


def _build_run_paper_search_input(
    *,
    fixture_role: str | None = None,
) -> Layer2S2DesignSearchInput:
    """Build one deterministic S2 input, distinct for each governed fixture role."""
    _ensure_policy_engine_import_roots()
    from polisyos.pdc import Layer2S2DesignSearchInput

    policy_engine_root = Path(__file__).resolve().parents[3]
    proving_case = json.loads(
        (
            policy_engine_root / "architecture/policy_design_case/layer2_first_proving_case.json"
        ).read_text(encoding="utf-8")
    )
    manifest = json.loads(
        (
            policy_engine_root
            / "architecture/policy_design_case/layer2_s2_design_search_manifest.json"
        ).read_text(encoding="utf-8")
    )
    candidate_space = manifest["candidate_space"]
    base_case_id = str(proving_case["case_id"])
    case_id = (
        f"{base_case_id}__dashboard_{fixture_role}" if fixture_role is not None else base_case_id
    )
    return Layer2S2DesignSearchInput(
        case_id=case_id,
        intent_ref=("repo://architecture/policy_design_case/layer2_first_proving_case.json"),
        grammar_ref="repo://src/polisyos/policy_grammar",
        instrument_families=tuple(candidate_space["instrument_families"]),
        parameter_space={
            str(dimension): tuple(values)
            for dimension, values in candidate_space["parameter_space"].items()
        },
        actor_ref="actor://ua/ministry-of-economy",
        domain="ukrainian_msme_credit",
        objective_refs=tuple(f"objective://{item}" for item in proving_case["constructs"]),
        construct_refs=tuple(f"construct://{item}" for item in proving_case["constructs"]),
        authority_profile_ref="authority_profile.shadow",
        requested_posture="shadow",
        generated_at=datetime(2026, 5, 30, tzinfo=UTC),
    )


def _persist_run_paper_fixture_binding(
    *,
    store: FileSystemCAS,
    run_id: str,
    tenant_id: str,
    cell_id: str,
    fixture_role: str,
) -> tuple[ArtifactRef, ArtifactRef, ArtifactRef]:
    """Persist the verified S2 chain attached to one existing fixture run."""
    _ensure_policy_engine_import_roots()
    from polisyos.pdc import persist_s2_design_search_run, run_s2_shadow_design_loop

    search_run = run_s2_shadow_design_loop(_build_run_paper_search_input(fixture_role=fixture_role))
    # The ledger reader resolves nested candidates beyond the three returned refs.
    persisted = persist_s2_design_search_run(
        search_run,
        store=store.for_tenant(tenant_id, cell_id),
        run_id=run_id,
        tenant_id=tenant_id,
        cell_id=cell_id,
    )
    return (
        persisted.design_record_ref,
        persisted.search_ledger_ref,
        persisted.binding_ref,
    )


def _install_bound_run_paper_fixture(env: dict[str, object]) -> str:
    """Create one producer-bound run-paper fixture for the positive deck path."""
    _ensure_policy_engine_import_roots()
    from polisyos.core.contracts.decision_validity import (
        DecisionValidityEnvelope,
        DecisionValidityEvaluation,
        DecisionValidityStatus,
    )
    from polisyos.core.run.context import RunContext
    from polisyos.core.security import tenant_scope
    from polisyos.runtime.http.services.run_paper_projection import RunPaperProjectionService
    from polisyos.scientist.governance.continuous.lifecycle_bridge import (
        build_epoch_claim_lifecycle_bridge,
    )
    from tests.unit.scientist.evidence.claims.test_head_index import (
        _build_packet_bound_owner_case,
    )

    runtime_http = importlib.import_module("_helpers.runtime_http")
    app = env["app"]
    container = app.state.runtime_container
    context = container.runtime_api_context
    tenant_id = str(env["tenant_a"])
    cell_id = str(env["cell_a"])
    run_id = "packet-snapshot"
    owner_store = context.store

    with tenant_scope(None, tenant_id=tenant_id, cell_id=cell_id):
        # Reuse the repository's synthetic-root producer so this fixture gets a
        # real registered packet and owner ledger without claiming publish authority.
        claim_owner, _prepared, packet_ref, _initial = _build_packet_bound_owner_case(
            store=owner_store,
            head_index_root=Path(env["cas_root"]) / "claim-heads",
            completed_batches=container.decision_validity_service,
            selected_packet=True,
        )
        envelope = DecisionValidityEnvelope(
            decision_lineage_key="fixture-lineage",
            policy_fingerprint="fixture-lineage",
        )
        registered = container.decision_validity_service.register_decision_packet(
            packet_ref=str(packet_ref.artifact_id),
            envelope=envelope,
            baseline=DecisionValidityEvaluation(
                decision_lineage_key=envelope.decision_lineage_key,
                status=DecisionValidityStatus.ACTIVE,
            ),
            selected_packet_ref=packet_ref,
        )
        if not registered.is_current_for_use():
            raise RuntimeError("fixture_decision_packet_registration_not_current")

        s2_refs = _persist_run_paper_fixture_binding(
            store=context.store,
            run_id=run_id,
            tenant_id=tenant_id,
            cell_id=cell_id,
            fixture_role="run-deck-positive",
        )
        registry_ref = env["registry_bundle_ref"]
        run = RunContext.start(
            store=context.store,
            registry_bundle=registry_ref,
            run_id=run_id,
            tenant_id=tenant_id,
            cell_id=cell_id,
        )
        for artifact_ref in (*s2_refs, packet_ref):
            run.add_output(artifact_ref)
        runtime_http._finalize_fixture_run(
            run,
            tenant_id=tenant_id,
            cell_id=cell_id,
            status="completed",
        )

    bridge = build_epoch_claim_lifecycle_bridge(
        completed_batches=container.decision_validity_service,
        claim_owner=claim_owner,
        artifacts=owner_store,
    )
    container.claim_ledger_owner = claim_owner
    container.epoch_claim_lifecycle_bridge = bridge
    control_service = container.control_service
    if control_service is None:
        raise RuntimeError("fixture_control_service_not_materialized")
    control_service._epoch_claim_lifecycle_bridge = bridge

    context.run_index.refresh(force=True)
    with tenant_scope(None, tenant_id=tenant_id, cell_id=cell_id):
        readback = RunPaperProjectionService(
            store=owner_store,
            core_runs_root=context.core_runs_root,
            tenant_id=tenant_id,
            decision_validity_reader=container.decision_validity_service,
            claim_ledger_owner=claim_owner,
        ).get(run_id)
    binding = readback.basis_binding
    if binding is None:
        raise RuntimeError("fixture_run_paper_positive_binding_readback_failed:binding_missing")
    binding_checks = {
        "run_id": binding.run_id == run_id,
        "tenant_id": binding.tenant_id == tenant_id,
        "cell_id": binding.cell_id == cell_id,
        "authority_purpose": binding.authority_purpose == "decision_packet_claim_head_linkage",
        "decision_packet_ref": binding.decision_packet_ref == packet_ref,
        "binding_status": binding.binding_status == "current",
        "predicate_class": binding.predicate_class == "recomputed",
        "decision_validity_status": binding.decision_validity_status == "active",
        "decision_validity_review_required": binding.decision_validity_review_required is False,
        "decision_validity_evaluated_at": binding.decision_validity_evaluated_at is not None,
        "claim_currentness": binding.claim_currentness == "current",
        "claim_bridge_pending": binding.claim_bridge_pending is False,
        "completed_batch_denominator_established": binding.completed_batch_denominator_established
        is True,
        "claim_predicate_class": binding.claim_predicate_class == "independently_reconciled",
        "claim_head_generation": binding.claim_head_generation is not None,
        "claim_head_ref": binding.claim_head_ref is not None,
        "claim_ledger_ref": binding.claim_ledger_ref is not None,
        "claim_lifecycle_limitations": not binding.claim_lifecycle_limitations,
        "may_authorize": binding.may_authorize is False,
        "issues": not binding.issues,
    }
    failed_binding_checks = tuple(name for name, passed in binding_checks.items() if not passed)
    if failed_binding_checks:
        raise RuntimeError(
            "fixture_run_paper_positive_binding_readback_failed:"
            + ",".join(failed_binding_checks)
            + ":issues="
            + ",".join(str(issue) for issue in binding.issues)
        )
    env["run_paper_decision_packet_artifact_id"] = str(packet_ref.artifact_id)
    env["run_paper_positive_binding_status"] = binding.binding_status
    return run_id


def _build_dashboard_fixture_env(
    tmp_root: Path,
    *,
    include_run_paper_fixtures: bool,
    include_bound_run_paper_fixture: bool,
    include_test_client: bool,
    include_verified_clerk_session: bool = False,
) -> dict[str, object]:
    """Build dashboard fixtures over an isolated published Catalog owner."""
    _ensure_policy_engine_import_roots()
    import pytest

    runtime_http = importlib.import_module("_helpers.runtime_http")
    monkeypatch = pytest.MonkeyPatch()
    env: dict[str, object] | None = None
    try:
        env = runtime_http.build_runtime_api_env_with_fixture_catalog(
            tmp_root,
            app_kwargs={"repo_root": Path(__file__).resolve().parents[3]},
            monkeypatch=monkeypatch,
            include_test_client=include_test_client,
            include_run_paper_fixtures=include_run_paper_fixtures,
            run_paper_binding_factory=(
                _persist_run_paper_fixture_binding if include_run_paper_fixtures else None
            ),
        )
        env["_dashboard_fixture_monkeypatch"] = monkeypatch
        if include_verified_clerk_session:
            session = importlib.import_module("verified_clerk_session")
            session.install_verified_clerk_session(env["app"], monkeypatch)
        if include_bound_run_paper_fixture:
            env["run_paper_bound_run_id"] = _install_bound_run_paper_fixture(env)
        return env
    except BaseException:
        if env is not None:
            _close_dashboard_fixture_env(env)
        else:
            monkeypatch.undo()
        raise


def _close_dashboard_fixture_env(env: dict[str, object]) -> None:
    """Close fixture services and restore process-local fixture patches."""
    _ensure_policy_engine_import_roots()
    runtime_http = importlib.import_module("_helpers.runtime_http")
    monkeypatch = env.pop("_dashboard_fixture_monkeypatch", None)
    try:
        runtime_http.close_runtime_api_env(env)
    finally:
        undo = getattr(monkeypatch, "undo", None)
        if callable(undo):
            undo()


def _install_dashboard_fixture_lifespan_cleanup(app: FastAPI, env: dict[str, object]) -> None:
    """Close fixture-owned resources before Uvicorn re-raises shutdown signals."""
    original_lifespan = app.router.lifespan_context

    @asynccontextmanager
    async def fixture_lifespan(application: FastAPI) -> AsyncIterator[None]:
        try:
            async with original_lifespan(application):
                yield
        finally:
            _close_dashboard_fixture_env(env)

    app.router.lifespan_context = fixture_lifespan


def _build_source_bound_catalog_profile_fixture(
    tmp_root: Path,
) -> ContextManager[dict[str, object]]:
    """Build the opt-in configured candidate fixture used by one browser witness."""
    _ensure_policy_engine_import_roots()
    fixture_module = importlib.import_module("catalog_profile_source_fixture")
    return fixture_module.source_bound_catalog_profile_fixture(tmp_root)


def _install_source_bound_legal_search_fixture(
    env: dict[str, object],
    tmp_root: Path,
) -> None:
    """Add a controlled Legal producer snapshot to the browser fixture runtime."""
    _ensure_policy_engine_import_roots()
    fixture_module = importlib.import_module("_helpers.runtime_api.legal_search_profile_fixture")
    fixture = fixture_module.build_legal_search_profile_fixture(tmp_root / "legal-search-profile")

    from polisyos.runtime.http.container import LegalQueryEncoderProvider

    container = env["app"].state.runtime_container
    provider = LegalQueryEncoderProvider(fixture.encoder)
    container.legal_query_encoder_provider = provider
    if container.control_service is not None:
        container.control_service.bind_legal_query_encoder_provider(provider)
    env["legal_search_output_dir"] = str(fixture.output_dir)
    env["legal_search_fixture_boundary"] = (
        "controlled Legal producer fixture; selected snapshot only; "
        "no authority or currentness claim"
    )


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Serve fixture-backed runtime API for frontend e2e."
    )
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8000)
    parser.add_argument("--metadata-file", default=None)
    parser.add_argument("--include-run-paper-fixtures", action="store_true")
    parser.add_argument("--include-bound-run-paper-fixture", action="store_true")
    parser.add_argument("--include-verified-clerk-session", action="store_true")
    args = parser.parse_args()

    source_bound_catalog_fixture = (
        os.environ.get("POLISYOS_DASHBOARD_SOURCE_BOUND_PROFILE_FIXTURE") == "1"
    )
    if args.include_verified_clerk_session and (
        args.host != "127.0.0.1" or source_bound_catalog_fixture
    ):
        parser.error("The verified Clerk fixture requires the standard fixture on 127.0.0.1.")
    tmp_root = Path(tempfile.mkdtemp(prefix="runtime-dashboard-e2e-"))
    with ExitStack() as fixture_stack:
        if source_bound_catalog_fixture:
            env = fixture_stack.enter_context(_build_source_bound_catalog_profile_fixture(tmp_root))
        else:
            env = _build_dashboard_fixture_env(
                tmp_root,
                include_run_paper_fixtures=args.include_run_paper_fixtures,
                include_bound_run_paper_fixture=args.include_bound_run_paper_fixture,
                include_test_client=False,
                include_verified_clerk_session=args.include_verified_clerk_session,
            )
            _install_dashboard_fixture_lifespan_cleanup(env["app"], env)
            fixture_stack.callback(_close_dashboard_fixture_env, env)
        if source_bound_catalog_fixture:
            _install_source_bound_legal_search_fixture(env, tmp_root)
        app = env["app"]

        if args.metadata_file:
            metadata_path = Path(args.metadata_file)
            metadata_path.parent.mkdir(parents=True, exist_ok=True)
            metadata = {
                key: value
                for key, value in env.items()
                if key
                not in {
                    "app",
                    "client",
                    "cas_root",
                    "_runtime_http_catalog_fixture",
                    "_dashboard_fixture_monkeypatch",
                }
            }
            _assert_dashboard_fixture_clean(metadata)
            metadata_path.write_text(_serialize_fixture_metadata(metadata), encoding="utf-8")

        uvicorn.run(app, host=args.host, port=args.port, log_level="warning")


if __name__ == "__main__":
    main()
