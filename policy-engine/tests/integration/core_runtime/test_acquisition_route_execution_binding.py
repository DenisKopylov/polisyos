"""End-to-end route binding through the concrete production acquisition port."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from polisyos.core import canon
from polisyos.core.artifacts.store import FileSystemCAS
from polisyos.core.security.tenant_context import tenant_scope
from polisyos.data_forge.read_api import catalog as catalog_read_api
from polisyos.fabric.connectors.base import FetchRequest, FetchResult
from polisyos.fabric.connectors.cache import ConnectorCacheStore, TTLPolicy
from polisyos.ir.connectors import DataVersion, QualityTier, VersionStrategy
from polisyos.runtime.http.services import (
    acquisition_surface_execution as acquisition_surface_execution_module,
)
from polisyos.runtime.http.services.acquisition_action_service import (
    AcquisitionActionService,
    AcquisitionActionServiceError,
    AcquisitionOwnerExecutionResult,
    AcquisitionRouteMutationRequest,
    AcquisitionRouteReplayPins,
    _ValidatedAcquisitionMutation,
)
from polisyos.runtime.http.services.acquisition_surface_execution import (
    WorldBankWDIAcquisitionExecutionPort,
    build_production_world_bank_wdi_execution_port,
)
from polisyos.runtime.http.services.control.run_lifecycle import ControlPlaneService
from polisyos.runtime.quality import acquisition_executor as acquisition_executor_module
from polisyos.runtime.quality.acquisition_executor import (
    LiveAcquisitionExecutionError,
    LiveSourceExecutionEvidence,
)
from polisyos.runtime.quality.acquisition_world_growth import (
    AcquisitionWorldGrowthBridge,
    AcquisitionWorldGrowthConfig,
)
from polisyos.runtime.quality.open_world_risk import PromotionRuntime
from tests._helpers.acquisition_production import (
    _ATTEMPT_ID,
    _TENANT_WDI,
    _entry,
    _family_receipt,
    _resolver,
    _write_family_receipt,
    intercepted_wdi_transport,
)
from tests.unit.runtime.quality.test_live_acquisition_executor import (
    _route_closure as _base_route_closure,
)


class _ExecutorObserver:
    """Record the trusted executor boundary without touching a connector provider."""

    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    def __call__(self, **kwargs: Any) -> object:
        self.calls.append(dict(kwargs))
        return SimpleNamespace(
            raw_artifact_id="sha256:" + "a" * 64,
            evidence_bundle_ref=SimpleNamespace(artifact_id="sha256:" + "b" * 64),
            data_snapshot_ref=SimpleNamespace(artifact_id="sha256:" + "c" * 64),
            normalized_data_artifact_id="sha256:" + "d" * 64,
        )


class _CostBasis:
    def model_dump(self, *, mode: str) -> dict[str, object]:
        assert mode == "json"
        return {"record_content_hash": "sha256:" + "6" * 64}


class _FixturePort:
    def execute(self, _closure: object) -> object:
        return object()

    def reenter(self, _closure: object, _result: object) -> str:
        return "fixture-reentry"

    def resume_reentry(self, _closure: object, _owner_receipt_refs: object) -> str:
        return "fixture-resume"


def _route_closure(
    *,
    variable_id: str = "government.balance",
    region: str = "UKR",
    data_time: str = "2024",
) -> object:
    """Extend the base fixture with the closure's current optional fields."""
    route = _base_route_closure(
        variable_id=variable_id,
        region=region,
        data_time=data_time,
    )
    return SimpleNamespace(
        **vars(route),
        native_derivation_leaf_scope=None,
        ordinary_offer=None,
        prior_paid_input_admission=None,
    )


def _projection_closure(
    *,
    variable_id: str = "government.balance",
    region: str = "UKR",
    data_time: str = "2024",
) -> object:
    route = _route_closure(
        variable_id=variable_id,
        region=region,
        data_time=data_time,
    )
    return SimpleNamespace(
        tenant_id=route.tenant_id,
        cell_id=route.cell_id,
        run_id=route.run_id,
        route_id=route.route_id,
        current_projection_hash=route.route_id,
        design_problem=route.design_problem,
        design_problem_basis=route.design_problem_basis,
        native_derivation_leaf_scope=route.native_derivation_leaf_scope,
        ordinary_offer=route.ordinary_offer,
        prior_paid_input_admission=route.prior_paid_input_admission,
        planner_report={"run_id": "planner-run"},
        planner_record=SimpleNamespace(
            **{
                **vars(route.planner_record),
                "acquisition_id": "acquisition-government-balance",
                "recommended_strategy": SimpleNamespace(value="production_snapshot_build"),
            }
        ),
        cost_basis_record=_CostBasis(),
        source_job_id="job-source",
        source_cycle=SimpleNamespace(cycle_index=1),
        compiled_ref="sha256:" + "2" * 64,
        compiled_content_hash="sha256:" + "3" * 64,
        terminal_event_id="event-terminal",
        design_problem_ref="sha256:" + "4" * 64,
        cost_basis_hash="sha256:" + "5" * 64,
    )


def _port_fixture(
    tmp_path: Path,
    *,
    with_attempt: bool = True,
    use_default_executor: bool = False,
    artifact_store: FileSystemCAS | None = None,
) -> tuple[WorldBankWDIAcquisitionExecutionPort, _ExecutorObserver, Path]:
    repo_root = tmp_path / "repo"
    entry = _entry()
    receipt_provisions: tuple[dict[str, str], ...] = ()
    if with_attempt:
        receipt_provisions = (
            _write_family_receipt(
                repo_root,
                entry_id=entry.entry_id,
                attempt_id=_ATTEMPT_ID,
                receipt=_family_receipt(),
            ),
        )
    authority, _ = _resolver(
        repo_root,
        authority_entry=entry,
        live_harness_receipts=receipt_provisions,
    )
    registry = catalog_read_api.AcquisitionAuthorityRegistry.model_validate_json(
        authority.registry_path.read_bytes()
    )
    if artifact_store is None:
        runtime_state_root = tmp_path / "runtime-state"
        artifact_store = FileSystemCAS(runtime_state_root / "cas")
    else:
        runtime_state_root = Path(artifact_store.root)
    observer = _ExecutorObserver()
    port_kwargs: dict[str, object] = {}
    if not use_default_executor:
        port_kwargs["executor"] = observer
    return (
        WorldBankWDIAcquisitionExecutionPort(
            authority=authority,
            registry=registry,
            provision=authority.provision,
            provision_content_sha256=authority.provision_content_sha256,
            runtime_state_root=runtime_state_root,
            artifact_store=artifact_store,
            **port_kwargs,
        ),
        observer,
        runtime_state_root,
    )


def test_concrete_port_default_calls_the_production_executor_symbol(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    observer = _ExecutorObserver()
    monkeypatch.setattr(
        acquisition_surface_execution_module,
        "execute_live_catalog_acquisition",
        observer,
    )
    monkeypatch.setattr(
        acquisition_executor_module,
        "run_orchestrated_ingestion",
        lambda **_kwargs: pytest.fail("captured default bypassed the production executor symbol"),
    )
    port, _, _ = _port_fixture(tmp_path, use_default_executor=True)

    result = port.execute(_route_closure())

    assert result.disposition == "quarantined_no_growth"
    assert len(observer.calls) == 1


def test_production_factory_owns_authority_files_runtime_root_and_executor(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo_root = tmp_path / "repo"
    entry = _entry()
    receipt_provisions = (
        _write_family_receipt(
            repo_root,
            entry_id=entry.entry_id,
            attempt_id=_ATTEMPT_ID,
            receipt=_family_receipt(),
        ),
    )
    _resolver(
        repo_root,
        authority_entry=entry,
        live_harness_receipts=receipt_provisions,
    )
    runtime_state_root = tmp_path / "runtime-state"
    artifact_store = FileSystemCAS(runtime_state_root)
    observer = _ExecutorObserver()
    monkeypatch.setattr(
        acquisition_surface_execution_module,
        "__file__",
        str(repo_root / "src/polisyos/runtime/http/services/acquisition_surface_execution.py"),
    )
    monkeypatch.setattr(
        acquisition_surface_execution_module,
        "execute_live_catalog_acquisition",
        observer,
    )
    control_service = SimpleNamespace(
        _policy_resolver=SimpleNamespace(default_profile="production"),
        _cas_root=runtime_state_root,
        _artifact_store=artifact_store,
    )

    port = build_production_world_bank_wdi_execution_port(control_service=control_service)

    assert type(port) is WorldBankWDIAcquisitionExecutionPort
    assert port is not None
    binding = port.reserve_route_binding(_route_closure())
    expected_cache_namespace = acquisition_surface_execution_module._connector_cache_namespace(
        binding
    )
    result = port.execute(_route_closure())
    assert result.disposition == "quarantined_no_growth"
    assert len(observer.calls) == 1
    assert observer.calls[0]["journal_path"].is_relative_to(runtime_state_root)
    assert observer.calls[0]["cas_root"].is_relative_to(runtime_state_root)
    assert observer.calls[0]["artifact_store"] is artifact_store
    assert observer.calls[0]["cas_root"] == artifact_store.root
    assert observer.calls[0]["cache_namespace"] == expected_cache_namespace
    assert expected_cache_namespace.startswith("connector_cache/routes/")
    route_token = expected_cache_namespace.removeprefix("connector_cache/routes/")
    assert len(route_token) == 64 and all(char in "0123456789abcdef" for char in route_token)
    foreign_binding = binding.model_copy(
        update={"tenant_id": "tenant-other", "cell_id": "cell-other"}
    )
    assert (
        acquisition_surface_execution_module._connector_cache_namespace(foreign_binding)
        != expected_cache_namespace
    )


def _validated_mutation_result(closure: Any) -> _ValidatedAcquisitionMutation:
    """Return the actual owner result shape while a test targets a later refusal."""
    return _ValidatedAcquisitionMutation(closure=closure, job_id="test-acquisition-job")


def _projection_request(
    closure: Any,
    *,
    idempotency_key: str,
) -> AcquisitionRouteMutationRequest:
    """Build a typed mutation request for projection-only refusal tests."""
    from polisyos.runtime.quality.agent_action_authority import agent_action_content_hash

    return AcquisitionRouteMutationRequest(
        route_projection_hash=closure.route_id,
        planner_report_hash=agent_action_content_hash(closure.planner_report),
        replay_pins=AcquisitionRouteReplayPins(
            source_job_id=closure.source_job_id,
            compiled_ref=closure.compiled_ref,
            compiled_content_hash=closure.compiled_content_hash,
            terminal_event_id=closure.terminal_event_id,
            design_problem_ref=closure.design_problem_ref,
            cost_basis_hash=closure.cost_basis_hash,
        ),
        idempotency_key=idempotency_key,
    )


def _production_factory_context(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    foreign_promotion_store: bool = False,
) -> tuple[ControlPlaneService, FileSystemCAS, PromotionRuntime]:
    from tests._helpers.runtime_http import _build_control_service

    repo_root = tmp_path / "repo"
    entry = _entry()
    receipt_provisions = (
        _write_family_receipt(
            repo_root,
            entry_id=entry.entry_id,
            attempt_id=_ATTEMPT_ID,
            receipt=_family_receipt(),
        ),
    )
    _resolver(
        repo_root,
        authority_entry=entry,
        live_harness_receipts=receipt_provisions,
    )
    runtime_state_root = tmp_path / ".polisyos"
    artifact_store = FileSystemCAS(runtime_state_root)
    control_service = _build_control_service(
        tmp_path,
        artifact_store=artifact_store,
        repo_root=repo_root,
    )
    # Keep the production-only factory branch while retaining real service owners.
    control_service._policy_resolver = SimpleNamespace(default_profile="production")
    promotion_store = (
        FileSystemCAS(tmp_path / "foreign-promotion-cas")
        if foreign_promotion_store
        else artifact_store
    )
    promotion_runtime = PromotionRuntime(store=promotion_store)
    control_service._promotion_runtime = promotion_runtime
    monkeypatch.setattr(
        acquisition_surface_execution_module,
        "__file__",
        str(repo_root / "src/polisyos/runtime/http/services/acquisition_surface_execution.py"),
    )
    return control_service, artifact_store, promotion_runtime


@pytest.mark.parametrize("foreign_promotion_store", [False, True])
def test_production_factory_binds_world_growth_promotion_store(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    foreign_promotion_store: bool,
) -> None:
    control_service, artifact_store, promotion_runtime = _production_factory_context(
        tmp_path,
        monkeypatch,
        foreign_promotion_store=foreign_promotion_store,
    )

    if foreign_promotion_store:
        with pytest.raises(
            ValueError,
            match="acquisition_world_growth_promotion_runtime_store_mismatch",
        ):
            build_production_world_bank_wdi_execution_port(
                control_service=control_service,
                world_growth_config=AcquisitionWorldGrowthConfig(),
            )
        return

    port = build_production_world_bank_wdi_execution_port(
        control_service=control_service,
        world_growth_config=AcquisitionWorldGrowthConfig(),
    )

    assert type(port) is WorldBankWDIAcquisitionExecutionPort
    assert port._world_growth_bridge is not None
    assert port._world_growth_bridge.artifact_store is artifact_store
    assert port._world_growth_bridge.promotion_runtime is promotion_runtime
    assert promotion_runtime.store is artifact_store
    assert port._world_growth_bridge.control_store is control_service._control_store
    assert port._world_growth_bridge.action_head_sink is control_service.acquisition_route_sink


def test_bridge_resume_rechecks_mutated_promotion_store_before_reentry_effects(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    control_service, artifact_store, promotion_runtime = _production_factory_context(
        tmp_path,
        monkeypatch,
    )
    port = build_production_world_bank_wdi_execution_port(
        control_service=control_service,
        world_growth_config=AcquisitionWorldGrowthConfig(),
    )

    assert type(port) is WorldBankWDIAcquisitionExecutionPort
    bridge = port._world_growth_bridge
    assert bridge is not None
    assert bridge.artifact_store is artifact_store
    assert promotion_runtime.store is artifact_store
    assert bridge.control_store is control_service._control_store
    assert bridge.action_head_sink is control_service.acquisition_route_sink

    promotion_runtime.store = FileSystemCAS(tmp_path / "foreign-after-composition-cas")
    store_reads: list[str] = []
    n6_calls: list[str] = []

    def record_store_read(ref: str) -> SimpleNamespace:
        store_reads.append(ref)
        return SimpleNamespace(kind="runtime_quality.acquisition_world_growth_receipt")

    async def record_n6_reentry(_controller: object, **_kwargs: object) -> object:
        n6_calls.append("reentry")
        raise AssertionError("N6 re-entry must not start with a foreign runtime store")

    from polisyos.runtime.quality.generation_cycle import GenerationCycleController

    monkeypatch.setattr(artifact_store, "get_manifest", record_store_read)
    monkeypatch.setattr(
        GenerationCycleController,
        "reenter_after_active_acquisition_overlay",
        record_n6_reentry,
    )
    before_store_files = tuple(
        sorted(
            path.relative_to(artifact_store.root).as_posix()
            for path in artifact_store.root.rglob("*")
            if path.is_file()
        )
    )

    with pytest.raises(ValueError) as exc_info:
        bridge.resume(_route_closure(), ("sha256:" + "a" * 64,))

    after_store_files = tuple(
        sorted(
            path.relative_to(artifact_store.root).as_posix()
            for path in artifact_store.root.rglob("*")
            if path.is_file()
        )
    )
    assert store_reads == []
    assert str(exc_info.value) == "acquisition_world_growth_promotion_runtime_store_mismatch"
    assert n6_calls == []
    assert after_store_files == before_store_files


def test_port_rejects_world_growth_bridge_with_foreign_artifact_store(
    tmp_path: Path,
) -> None:
    port, _, runtime_state_root = _port_fixture(tmp_path, with_attempt=False)
    foreign_store = FileSystemCAS(tmp_path / "foreign-cas")
    bridge = AcquisitionWorldGrowthBridge(
        config=AcquisitionWorldGrowthConfig(),
        repo_root=tmp_path / "repo",
        runtime_root=runtime_state_root,
        authority=port._authority,
        artifact_store=foreign_store,
        event_log=object(),
        epoch_deployment=None,
    )

    with pytest.raises(ValueError, match="acquisition_world_growth_runtime_store_mismatch"):
        WorldBankWDIAcquisitionExecutionPort(
            authority=port._authority,
            registry=port._registry,
            provision=port._provision,
            provision_content_sha256=port._provision_content_sha256,
            runtime_state_root=runtime_state_root,
            artifact_store=port._artifact_store,
            world_growth_bridge=bridge,
        )


def test_port_returns_typed_candidate_limitation_without_filesystem_store_root(
    tmp_path: Path,
) -> None:
    port, observer, _runtime_state_root = _port_fixture(tmp_path)
    port._artifact_store = SimpleNamespace()

    with pytest.raises(LiveAcquisitionExecutionError) as limitation:
        port.execute(_route_closure())

    assert limitation.value.code == "live_artifact_store_backing_mismatch"
    assert observer.calls == []


def test_concrete_port_binds_route_and_governed_storage_before_executor(
    tmp_path: Path,
) -> None:
    port, observer, runtime_state_root = _port_fixture(tmp_path)

    reservation = port.reserve_route_binding(_route_closure())
    result = port.execute(_route_closure())

    assert reservation.attempt_id == _ATTEMPT_ID
    assert isinstance(result, AcquisitionOwnerExecutionResult)
    assert result.disposition == "quarantined_no_growth"
    assert result.owner_receipt_refs == tuple(
        "sha256:" + letter * 64 for letter in ("a", "b", "c", "d")
    )
    assert len(observer.calls) == 1
    call = observer.calls[0]
    assert call["cache_namespace"] == (
        acquisition_surface_execution_module._connector_cache_namespace(reservation)
    )
    assert call["entry_id"].startswith("acquisition-authority:sha256:")
    assert call["attempt_id"] == _ATTEMPT_ID
    assert call["constraints"].country_code == "UKR"
    assert call["constraints"].start_year == call["constraints"].end_year == 2024
    journal_path = call["journal_path"]
    cas_root = call["cas_root"]
    assert isinstance(journal_path, Path)
    assert isinstance(cas_root, Path)
    assert journal_path.is_relative_to(runtime_state_root)
    assert cas_root.is_relative_to(runtime_state_root)
    assert journal_path.name == "evidence-journal.jsonl"
    assert cas_root.name == "cas"
    assert "tenant-a" not in journal_path.as_posix()
    lease_paths = tuple(
        (runtime_state_root / "runtime" / "acquisition" / "worldbank-wdi" / "attempt-leases").glob(
            "*.json"
        )
    )
    assert len(lease_paths) == 1


@pytest.mark.parametrize("legacy", [False, True], ids=["paid-v2", "retained-v1"])
def test_selected_paid_route_leases_one_wdi_capture_and_reopens_fresh(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    legacy: bool,
) -> None:
    """Execute the actual paid-route owner against a controlled selected WDI route."""
    cell_id = "cell-wdi"
    store = FileSystemCAS(tmp_path / "cas").for_tenant(_TENANT_WDI, cell_id=cell_id)
    closure = SimpleNamespace(
        **{
            **vars(_route_closure()),
            "tenant_id": _TENANT_WDI,
            "cell_id": cell_id,
            "native_derivation_leaf_scope": None,
        },
    )
    port, _, runtime_root = _port_fixture(
        tmp_path / "wdi",
        use_default_executor=True,
        artifact_store=store,
    )
    transport_calls = intercepted_wdi_transport(monkeypatch)
    original_executor = acquisition_executor_module.execute_live_catalog_acquisition
    original_prepare = acquisition_executor_module._prepare_live_catalog_authorization
    captures: list[LiveSourceExecutionEvidence] = []
    preparations: list[tuple[str, str]] = []

    def _prepare_and_observe(**kwargs: Any):
        authorization = original_prepare(**kwargs)
        preparations.append((kwargs["entry_id"], kwargs["attempt_id"]))
        return authorization

    monkeypatch.setattr(
        acquisition_executor_module, "_prepare_live_catalog_authorization", _prepare_and_observe
    )

    def _execute_and_observe(**kwargs: Any) -> LiveSourceExecutionEvidence:
        evidence = original_executor(**kwargs)
        assert kwargs["_expected_authorization"] == evidence.authorization
        captures.append(evidence)
        return evidence

    monkeypatch.setattr(
        acquisition_surface_execution_module,
        "execute_live_catalog_acquisition",
        _execute_and_observe,
    )
    with tenant_scope(None, tenant_id=_TENANT_WDI, cell_id=cell_id):
        (selected_binding,) = (
            acquisition_surface_execution_module.resolve_world_bank_wdi_route_execution_bindings(
                closure=closure,
                authority=port._authority,
                registry=port._registry,
                provision=port._provision,
                provision_content_sha256=port._provision_content_sha256,
                artifact_store=store,
            )
        )
        lease_path = port._lease_path(selected_binding)
        if legacy:
            assert port._reserve_first_fresh((selected_binding,)) == selected_binding
            historical_lease_bytes = lease_path.read_bytes()
        else:
            historical_lease_bytes = None

        assert port.reserve_route_binding(closure) == selected_binding
        reserved_bytes = lease_path.read_bytes()
        result = port.execute(closure)

    if historical_lease_bytes is not None:
        assert reserved_bytes == historical_lease_bytes
    lease = canon.from_canonical_bytes(reserved_bytes)
    (evidence,) = captures
    if legacy:
        assert lease["schema_version"] == "polisyos.runtime.world_bank_wdi_attempt_lease.v1"
        assert lease["binding"] == selected_binding.model_dump(mode="json")
    else:
        assert lease["schema_version"] == "polisyos.runtime.paid_live_attempt_lease.v2"
        assert lease["binding_id"] == selected_binding.binding_id
        assert lease["authority_entry_id"] == selected_binding.authority_entry_id
        assert lease["authorization"] == evidence.authorization.model_dump(mode="json")
    assert result.owner_receipt_refs[0] == str(evidence.raw_artifact_id)
    assert preparations == [(selected_binding.authority_entry_id, selected_binding.attempt_id)] * 4
    assert len(transport_calls) == evidence.call_count == 1
    assert transport_calls[0][0] == "GET"

    authority = catalog_read_api.CanonicalAcquisitionAuthority.from_provision(
        repo_root=port._authority.repo_root,
        baseline_path=port._authority.baseline_path,
    )
    cas_store = FileSystemCAS(Path(store.root)).for_tenant(_TENANT_WDI, cell_id=cell_id)
    fresh_port = WorldBankWDIAcquisitionExecutionPort(
        authority=authority,
        registry=port._registry,
        provision=authority.provision,
        provision_content_sha256=authority.provision_content_sha256,
        runtime_state_root=runtime_root,
        artifact_store=cas_store,
    )
    claim_path = port._execution_claim_path(selected_binding)
    claim_bytes = claim_path.read_bytes()
    journal_path = Path(evidence.raw_evidence_ref.journal_path)
    journal_bytes = journal_path.read_bytes()
    with tenant_scope(None, tenant_id=_TENANT_WDI, cell_id=cell_id):
        reopened = authority.resolve_live_source_execution(
            selected_binding.authority_entry_id, evidence, cas_store
        )
        assert reopened.row_count == 1
        assert reopened.data["value"].to_list() == pytest.approx([-17.1])
        assert reopened.version.content_hash == evidence.raw_body_sha256
        with pytest.raises(
            AcquisitionActionServiceError, match="acquisition_live_attempt_exhausted"
        ):
            fresh_port.execute(closure)

    assert len(transport_calls) == 1
    assert lease_path.read_bytes() == reserved_bytes
    assert claim_path.read_bytes() == claim_bytes
    assert journal_path.read_bytes() == journal_bytes


def test_paid_route_rechecks_leased_authorization_after_claim(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A different recomputed request after reservation cannot reach the journal or HTTP."""
    port, _, _ = _port_fixture(tmp_path, use_default_executor=True)
    closure = _route_closure()
    transport_calls = intercepted_wdi_transport(monkeypatch)
    binding = port.reserve_route_binding(closure)
    lease_path = port._lease_path(binding)
    reserved_bytes = lease_path.read_bytes()
    original_claim = port._claim_reserved_binding
    original_projection = acquisition_executor_module._live_request_projection

    def _changed_request(*args: Any, **kwargs: Any) -> dict[str, Any]:
        return {**original_projection(*args, **kwargs), "post_claim_route_change": True}

    def _claim_and_change_request(current_binding: object) -> None:
        original_claim(current_binding)
        monkeypatch.setattr(
            acquisition_executor_module, "_live_request_projection", _changed_request
        )

    monkeypatch.setattr(port, "_claim_reserved_binding", _claim_and_change_request)
    with pytest.raises(LiveAcquisitionExecutionError, match="live_route_lease_authorization_drift"):
        port.execute(closure)

    assert port._execution_claim_path(binding).is_file()
    assert lease_path.read_bytes() == reserved_bytes
    assert not port._governed_journal_path(binding).exists()
    assert transport_calls == []


def test_concrete_port_refuses_replay_and_scope_gaps_before_executor(
    tmp_path: Path,
) -> None:
    port, observer, _ = _port_fixture(tmp_path / "complete")
    port.execute(_route_closure())

    with pytest.raises(AcquisitionActionServiceError) as replay:
        port.execute(
            SimpleNamespace(
                **{
                    **vars(_route_closure()),
                    "tenant_id": "tenant-b",
                }
            )
        )
    assert replay.value.code == "acquisition_live_attempt_exhausted"
    assert len(observer.calls) == 1

    for name, route in (
        ("entry", _route_closure(variable_id="inflation")),
        ("constraints", _route_closure(region="POL")),
    ):
        isolated_port, isolated_observer, _ = _port_fixture(tmp_path / name)
        with pytest.raises(LiveAcquisitionExecutionError):
            isolated_port.execute(route)
        assert isolated_observer.calls == []

    no_attempt_port, no_attempt_observer, _ = _port_fixture(
        tmp_path / "attempt",
        with_attempt=False,
    )
    with pytest.raises(LiveAcquisitionExecutionError) as missing_attempt:
        no_attempt_port.execute(_route_closure())
    assert missing_attempt.value.code == "live_route_authority_attempt_missing"
    assert no_attempt_observer.calls == []


def test_route_projection_states_world_bank_only_scope_without_contract_change(
    tmp_path: Path,
) -> None:
    injected_port, _, _ = _port_fixture(tmp_path / "injected")
    production_port, _, _ = _port_fixture(
        tmp_path / "production",
        use_default_executor=True,
    )
    service = object.__new__(AcquisitionActionService)
    service._authority_provider = SimpleNamespace(
        for_request=lambda **_kwargs: None,
        for_job=lambda **_kwargs: None,
    )
    service._execution_port = injected_port
    service._production_execution_port = None

    injected = service._projection(_projection_closure())
    assert injected.authority_capability == "producer_missing"
    assert injected.execution_capability == "producer_missing"

    service._execution_port = production_port
    externally_supplied = service._projection(_projection_closure())
    assert externally_supplied.authority_capability == "producer_missing"
    assert externally_supplied.execution_capability == "producer_missing"

    service._production_execution_port = production_port
    # Installed code alone does not establish configured authority slots.
    unallocated = service._projection(_projection_closure())
    assert unallocated.authority_capability == "producer_missing"
    service._authority_provider.authority_available = True
    ready = service._projection(_projection_closure())

    assert ready.authority_capability == "ready"
    assert ready.execution_capability == "ready"
    assert (
        "connector_families_except_worldbank.wdi:surface_out_of_scope" in ready.external_nonclosures
    )
    assert "non_fixture_n13b_owner_port:bridge_missing" not in ready.external_nonclosures
    assert ready.authority_badge == "behavioral_fixture_not_production"

    service._authority_provider = None
    service._execution_port = None
    missing = service._projection(_projection_closure())
    assert missing.authority_capability == "producer_missing"
    assert missing.execution_capability == "producer_missing"
    assert "non_fixture_n13b_owner_port:bridge_missing" in missing.external_nonclosures


def test_fixture_port_stays_missing_and_public_route_refuses_before_provider(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    provider_calls: list[str] = []
    service = object.__new__(AcquisitionActionService)
    service._authority_provider = SimpleNamespace(
        for_request=lambda **_kwargs: provider_calls.append("for_request"),
        for_job=lambda **_kwargs: provider_calls.append("for_job"),
    )
    service._execution_port = _FixturePort()
    closure = _projection_closure()

    projection = service._projection(closure)

    assert projection.authority_capability == "producer_missing"
    assert projection.execution_capability == "producer_missing"
    assert "non_fixture_n13b_owner_port:bridge_missing" in projection.external_nonclosures
    monkeypatch.setattr(
        service,
        "_validated_mutation",
        lambda **_kwargs: _validated_mutation_result(closure),
    )
    with pytest.raises(AcquisitionActionServiceError) as exc_info:
        service.execute(
            tenant_id="tenant-a",
            cell_id="cell-a",
            run_id="run-acquisition",
            route_id=closure.route_id,
            request=_projection_request(closure, idempotency_key="missing-authority-owner"),
            bound_permission=object(),
            request_id=None,
            principal=None,
        )
    assert exc_info.value.code == "acquisition_execution_bridge_missing"
    assert provider_calls == []


def test_missing_authority_owner_refuses_before_attempt_reservation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    port, _, runtime_state_root = _port_fixture(
        tmp_path,
        use_default_executor=True,
    )
    closure = _projection_closure()
    service = object.__new__(AcquisitionActionService)
    service._authority_provider = None
    service._execution_port = port
    service._production_execution_port = port
    monkeypatch.setattr(
        service,
        "_validated_mutation",
        lambda **_kwargs: _validated_mutation_result(closure),
    )

    with pytest.raises(AcquisitionActionServiceError) as exc_info:
        service.execute(
            tenant_id="tenant-a",
            cell_id="cell-a",
            run_id="run-acquisition",
            route_id=closure.route_id,
            request=_projection_request(closure, idempotency_key="fixture-port-missing"),
            bound_permission=object(),
            request_id=None,
            principal=None,
        )

    assert exc_info.value.code == "acquisition_authority_producer_missing"
    lease_root = runtime_state_root / "runtime" / "acquisition" / "worldbank-wdi" / "attempt-leases"
    assert not lease_root.exists()


@pytest.mark.parametrize(
    ("gap", "expected_code"),
    [
        ("entry", "live_route_authority_entry_missing"),
        ("constraints", "live_request_outside_authority_countries"),
        ("attempt", "live_route_authority_attempt_missing"),
        ("replay", "acquisition_live_attempt_exhausted"),
    ],
)
def test_public_route_binding_gaps_refuse_before_authority_provider(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    gap: str,
    expected_code: str,
) -> None:
    provider_calls: list[str] = []
    port, _, _ = _port_fixture(
        tmp_path / gap,
        with_attempt=gap != "attempt",
        use_default_executor=True,
    )
    closure = _projection_closure(
        variable_id="inflation" if gap == "entry" else "government.balance",
        region="POL" if gap == "constraints" else "UKR",
    )
    if gap == "replay":
        observer = _ExecutorObserver()
        monkeypatch.setattr(
            acquisition_surface_execution_module,
            "execute_live_catalog_acquisition",
            observer,
        )
        port.execute(closure)
        assert len(observer.calls) == 1
    service = object.__new__(AcquisitionActionService)
    service._authority_provider = SimpleNamespace(
        for_request=lambda **_kwargs: provider_calls.append("for_request"),
        for_job=lambda **_kwargs: provider_calls.append("for_job"),
    )
    service._execution_port = port
    service._production_execution_port = port
    monkeypatch.setattr(
        service,
        "_validated_mutation",
        lambda **_kwargs: _validated_mutation_result(closure),
    )
    request = SimpleNamespace(
        planner_report_hash="sha256:" + "7" * 64,
        replay_pins=SimpleNamespace(model_dump=lambda **_kwargs: {}),
        idempotency_key=f"route-gap-{gap}",
        human_decision_record_ref=None,
        custody_recovery=None,
    )

    projection = service._projection(closure)
    assert projection.authority_capability == "producer_missing"
    assert projection.execution_capability == "producer_missing"
    assert "worldbank.wdi_route_binding:producer_missing" in projection.external_nonclosures
    assert "non_fixture_n13b_owner_port:bridge_missing" not in projection.external_nonclosures

    with pytest.raises(AcquisitionActionServiceError) as exc_info:
        service.execute(
            tenant_id="tenant-a",
            cell_id="cell-a",
            run_id="run-acquisition",
            route_id=closure.route_id,
            request=request,
            bound_permission=object(),
            request_id=None,
            principal=None,
        )

    assert exc_info.value.code == expected_code
    assert provider_calls == []


def test_route_cache_namespaces_preserve_a_warm_entry_across_foreign_same_request(
    tmp_path: Path,
) -> None:
    port, _, _ = _port_fixture(tmp_path / "route")
    binding = port.reserve_route_binding(_route_closure())
    foreign_binding = binding.model_copy(
        update={"tenant_id": "tenant-other", "cell_id": "cell-other"}
    )
    namespace_a = acquisition_surface_execution_module._connector_cache_namespace(binding)
    namespace_b = acquisition_surface_execution_module._connector_cache_namespace(foreign_binding)
    assert namespace_a != namespace_b

    store = FileSystemCAS(tmp_path / "shared-runtime-cas").with_ambient_ownership_enforcement()
    cache_a = ConnectorCacheStore(store, TTLPolicy(ttl=timedelta(hours=1)), namespace=namespace_a)
    cache_b = ConnectorCacheStore(store, TTLPolicy(ttl=timedelta(hours=1)), namespace=namespace_b)
    now = datetime.now(UTC)
    request = FetchRequest(dataset_id="same.public.request")
    result = FetchResult(
        data=[{"value": 1}],
        row_count=1,
        schema_id="test.cache_scope",
        schema_version="1.0",
        version=DataVersion(
            strategy=VersionStrategy.TIMESTAMP,
            value=now.isoformat(),
            timestamp=now,
        ),
        fetched_at=now,
        completeness=1.0,
        quality_tier=QualityTier.SILVER,
    )

    try:
        with tenant_scope(None, tenant_id=binding.tenant_id, cell_id=binding.cell_id):
            cache_a.put(request, result, connector_id="test.connector")
            assert cache_a.get(request, connector_id="test.connector") is not None

        with tenant_scope(
            None, tenant_id=foreign_binding.tenant_id, cell_id=foreign_binding.cell_id
        ):
            assert cache_b.get(request, connector_id="test.connector") is None

        with tenant_scope(None, tenant_id=binding.tenant_id, cell_id=binding.cell_id):
            assert cache_a.get(request, connector_id="test.connector") is not None
    finally:
        cache_a.close()
        cache_b.close()
