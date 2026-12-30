"""Exercise adaptive request sizing through the bound model-context lifecycle."""

from __future__ import annotations

import asyncio
import json
from dataclasses import replace
from decimal import Decimal
from types import SimpleNamespace
from typing import Any

import pytest

from polisyos.core.artifacts import FileSystemCAS
from polisyos.core.security import AccessScope
from polisyos.core.security.tenant_context import tenant_scope
from polisyos.fabric.ingestion.source_rights import SourceRightsJournal
from polisyos.runtime.http.services.control.model_context import (
    prepare_context_operation_binding,
    produce_context_candidate,
    read_context_candidate,
)
from polisyos.scientist import GatewayLLMConfig, GatewayRouteBudget
from polisyos.scientist.orchestration.engine import BudgetLimit, BudgetState, FileBudgetLedger
from polisyos.scientist.orchestration.llm.dispatch_budget import GatewayRouteTariff
from polisyos.scientist.orchestration.llm.profiles.models import ModelProfile
from polisyos.scientist.orchestration.llm.profiles.registry import ModelProfileRegistry
from tests._helpers.context_candidate import measure_context_profile
from tests.integration.runtime.http import test_context_candidate_v32
from tests.integration.runtime.http.test_context_candidate_v32 import (
    _BOUND_MODEL,
    _READERS,
    _authorized_documents,
    _model_recipient,
    _selection,
)

authenticated_runtime = test_context_candidate_v32.authenticated_runtime
context_origin = test_context_candidate_v32.context_origin


def test_adaptive_binding_produce_read_and_tariff_replacement_refusal(
    authenticated_runtime: SimpleNamespace,
    context_origin: tuple[str, Any],
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Bind a permitted unmeasured size, dispatch it, read it, and reject tariff drift."""
    from polisyos.scientist.orchestration.llm import provider_verification

    local = authenticated_runtime
    origin, received = context_origin
    model_url = origin + "/v1"
    model = _BOUND_MODEL
    profile_id = "adaptive_context_profile"
    spend_identity = "adaptive-context-spend"
    cas = FileSystemCAS(tmp_path / "adaptive-context-cas")
    rights, holder, source_signer, documents = _authorized_documents(
        local,
        tmp_path,
        origin,
        cas,
        model_recipients=(_model_recipient(model_url, model),),
    )
    scope = AccessScope.from_dict(
        {
            "tenant_id": local.tenant,
            "cell_id": local.cell,
            "user_sub": _READERS[0],
            "roles": ["analyst"],
        }
    )
    registry = ModelProfileRegistry()
    registry.register(
        ModelProfile(
            profile_id=profile_id,
            display_name="Adaptive context profile",
            provider="training-gateway",
            model_id=model,
            base_url=model_url,
            capabilities=["chat", "json_schema"],
        )
    )
    monkeypatch.setattr(ModelProfileRegistry, "_instance", registry)
    monkeypatch.setattr(
        provider_verification, "_DEFAULT_VERIFICATION_DIR", tmp_path / "provider-proof"
    )
    config = GatewayLLMConfig(
        base_url=model_url,
        api_key="",
        timeout_s=20,
        max_retries=0,
        default_provider="training-gateway",
    )
    selection = _selection(documents[_READERS[0]])
    ledger = FileBudgetLedger(tmp_path / "adaptive-context-budget.json")
    ledger.load_or_bootstrap(
        BudgetState(
            limits={spend_identity: BudgetLimit(key=spend_identity, max_usd=Decimal("0.05"))}
        )
    )
    tariff = GatewayRouteTariff(
        tariff_id="adaptive-context-route",
        provider_route=model_url,
        model=model,
        provider_receipt_public_key=None,
        max_charge_usd=Decimal("0.005"),
        max_request_bytes=32_768,
        max_completion_tokens=2_048,
        max_timeout_s=20,
        tools_allowed=False,
        response_format_allowed=True,
    )
    with tenant_scope(None, tenant_id=local.tenant, cell_id=local.cell):
        primer_binding = prepare_context_operation_binding(
            cas=cas,
            rights=rights,
            scope=scope,
            selection=selection,
            config=config,
            model_name=model,
            profile_id=profile_id,
            operation_id="adaptive-context-primer",
            spend_identity=spend_identity,
            max_completion_tokens=384,
        )
        probe_budget = GatewayRouteBudget(
            ledger=ledger,
            cas=cas.for_tenant(local.tenant, local.cell),
            tariff=tariff,
            budget_key=spend_identity,
            attempt_number=1,
            operation_binding=primer_binding,
        )
        measure_context_profile(local, config, probe_budget, profile="standard")
        planning_budget = replace(probe_budget, operation_binding=None)
        binding = prepare_context_operation_binding(
            cas=cas,
            rights=rights,
            scope=scope,
            selection=selection,
            config=config,
            model_name=model,
            profile_id=profile_id,
            operation_id="adaptive-context-work",
            spend_identity=spend_identity,
            max_completion_tokens=2_048,
            route_budget=planning_budget,
        )
        operation = json.loads(
            cas.for_tenant(local.tenant, local.cell).get_bytes(binding.operation_ref)
        )
        profile = operation["request_profile"]
        assert 384 < profile["completion_tokens"] <= 2_048
        assert profile["response_length_evidence"] == "permitted_unmeasured"
        assert profile["payment_status"] == "not_established_before_dispatch"
        assert profile["tariff_sha256"] == planning_budget.tariff_sha256

        active_budget = replace(probe_budget, operation_binding=binding)
        record_ref = asyncio.run(
            produce_context_candidate(
                cas=cas,
                rights=rights,
                scope=scope,
                selection=selection,
                config=config,
                model_name=model,
                operation_binding=binding,
                route_budgets={model_url: active_budget},
            )
        )
        reader = SourceRightsJournal(
            tmp_path / "rights.sqlite",
            holder_keys={holder: source_signer.public_key().public_bytes_raw()},
        )
        reading = read_context_candidate(
            cas=FileSystemCAS(tmp_path / "adaptive-context-cas"),
            rights=reader,
            scope=scope,
            selection=selection,
            record_ref=record_ref,
            expected_operation_binding=binding,
        )
        assert reading.status == "candidate_unverified", reading.model_dump(mode="json")
        assert reading.audit is not None and reading.audit.billing_status == "unknown"

        tariff_changed = active_budget.tariff.model_copy(
            update={"max_charge_usd": Decimal("0.006")}
        )
        refused_budget = replace(active_budget, tariff=tariff_changed)
        refused_ref = asyncio.run(
            produce_context_candidate(
                cas=cas,
                rights=rights,
                scope=scope,
                selection=selection,
                config=config,
                model_name=model,
                operation_binding=binding,
                route_budgets={model_url: refused_budget},
            )
        )
        refused = read_context_candidate(
            cas=FileSystemCAS(tmp_path / "adaptive-context-cas"),
            rights=reader,
            scope=scope,
            selection=selection,
            record_ref=refused_ref,
            expected_operation_binding=binding,
        )

    assert len(received) == 1
    assert received[0]["max_tokens"] == profile["completion_tokens"]
    assert refused.status == "blocked"
