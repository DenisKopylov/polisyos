"""Build a selected, metered local candidate for Runtime route tests."""

from __future__ import annotations

import asyncio
import json
from contextlib import nullcontext
from dataclasses import replace
from decimal import Decimal
from hashlib import sha256
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from polisyos.core.artifacts import FileSystemCAS
from polisyos.core.llm import LLMProducerOperationBinding
from polisyos.core.llm.context_schema import ContextProbeProfile
from polisyos.core.security import AccessScope
from polisyos.core.security.tenant_context import tenant_scope
from polisyos.fabric.ingestion.source_rights import (
    SourceRightsJournal,
)
from polisyos.runtime.http.routes.context_candidates import (
    ContextCandidateCase,
)
from polisyos.runtime.http.services.control.model_context import (
    ContextSelection,
    _put_binding_artifact,
    prepare_context_operation_binding,
)
from polisyos.scientist import GatewayLLMConfig, GatewayRouteBudget
from polisyos.scientist.orchestration.engine import BudgetLimit, BudgetState, FileBudgetLedger
from polisyos.scientist.orchestration.llm import provider_verification
from polisyos.scientist.orchestration.llm.dispatch_budget import (
    GatewayRouteTariff,
)
from polisyos.scientist.orchestration.llm.factory import verify_selected_chat
from polisyos.scientist.orchestration.llm.profiles.models import ModelProfile
from polisyos.scientist.orchestration.llm.profiles.registry import ModelProfileRegistry

if TYPE_CHECKING:
    from types import SimpleNamespace


def measure_context_profile(
    local: SimpleNamespace,
    config: GatewayLLMConfig,
    budget: GatewayRouteBudget,
    *,
    profile: Literal["standard", "extended", "large", "concise", "parametric"] = "standard",
    spec: ContextProbeProfile | None = None,
) -> LLMProducerOperationBinding:
    """Meter the exact synthetic schema on the selected local recipient first."""
    base = budget.operation_binding
    assert base is not None
    schema = json.loads(budget.cas.get_bytes(base.result_schema_ref))
    labels = schema["json_schema"]["schema"]["properties"]["citation_ids"]["items"]["enum"]
    request = config.synthetic_context_probe(
        tuple(labels),
        profile=profile,
        spec=spec,
        max_request_bytes=budget.tariff.max_request_bytes if spec is not None else None,
    )
    assert request["response_format"] == schema
    assert config.base_url.startswith("http://127.0.0.1:")

    def fact(kind: str, content: dict[str, object]) -> Any:
        return _put_binding_artifact(
            store=budget.cas, tenant=local.tenant, cell=local.cell, kind=kind, payload=content
        )

    binding = base.model_copy(
        update={
            "operation_id": base.operation_id + "-probe",
            "operation_ref": fact(
                "scientist.gateway.schema_probe",
                {
                    "schema": "context-v1",
                    **({"context_probe": spec.model_dump(mode="json")} if spec else {}),
                },
            ),
            "consumer_ref": fact("fixture.probe_verifier", {"difference": "11"}),
            "permission_ref": fact(
                "fixture.probe_grant", {"synthetic_only": True, "url": config.base_url}
            ),
            "input_refs": (
                fact("fixture.synthetic", {"request_json": json.dumps(request, sort_keys=True)}),
            ),
            "input_sha256": config.completion_input_sha256(
                model_name=budget.tariff.model, request=request
            ),
        }
    )
    probe = replace(budget, operation_binding=binding)
    response = asyncio.run(
        verify_selected_chat(
            config=config, budget=probe, dispatch_admission=lambda dispatch: nullcontext()
        )
    )
    event = response.settlement.event
    assert event.physical_attempt_id
    record = probe.read_admitted(event.physical_attempt_id, event.physical_payload_sha256)
    assert record.selected_observation_ref is not None
    return binding


def bound_context_case(
    local: SimpleNamespace,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    rights: SourceRightsJournal,
    store: FileSystemCAS,
    config: GatewayLLMConfig,
    model: str,
    subject: str,
    selection: ContextSelection,
    *,
    ceiling: int = 384,
    verification_profile: Literal[
        "standard", "extended", "large", "concise", "parametric"
    ] = "standard",
    verification_spec: ContextProbeProfile | None = None,
    verification_binding_sink: list[LLMProducerOperationBinding] | None = None,
    signer: Ed25519PrivateKey | None = None,
) -> ContextCandidateCase:
    """Create a server-selected operation with an independently exercised local profile."""
    account = "test-context"
    profile_id = "context_" + sha256((config.base_url + model).encode()).hexdigest()[:12]
    registry = ModelProfileRegistry()
    registry.register(
        ModelProfile(
            profile_id=profile_id,
            display_name="Bound local profile",
            provider="training-gateway",
            model_id=model,
            base_url=config.base_url,
            capabilities=["chat", "json_schema"],
        )
    )
    monkeypatch.setattr(ModelProfileRegistry, "_instance", registry)
    monkeypatch.setattr(provider_verification, "_DEFAULT_VERIFICATION_DIR", tmp_path / "proofs")
    scope = AccessScope.from_dict(
        {
            "tenant_id": local.tenant,
            "cell_id": local.cell,
            "user_sub": subject,
            "roles": ["analyst"],
        }
    )
    with tenant_scope(None, tenant_id=local.tenant, cell_id=local.cell):
        ledger = FileBudgetLedger(tmp_path / "case-budget.json")
        ledger.load_or_bootstrap(
            BudgetState(limits={account: BudgetLimit(key=account, max_usd=Decimal("0.04"))})
        )
        binding = prepare_context_operation_binding(
            cas=store,
            rights=rights,
            scope=scope,
            selection=selection,
            config=config,
            model_name=model,
            profile_id=profile_id,
            operation_id=f"{profile_id}-{subject}",
            spend_identity=account,
            max_completion_tokens=ceiling,
        )
        tariff = GatewayRouteTariff(
            tariff_id=profile_id,
            provider_route=config.base_url,
            model=model,
            provider_receipt_public_key=signer.public_key().public_bytes_raw().hex()
            if signer
            else None,
            max_charge_usd=Decimal("0.005"),
            max_request_bytes=16384,
            max_completion_tokens=ceiling,
            max_timeout_s=30,
            tools_allowed=False,
            response_format_allowed=True,
        )
        budget = GatewayRouteBudget(
            ledger=ledger,
            cas=store.for_tenant(local.tenant, local.cell),
            tariff=tariff,
            budget_key=account,
            attempt_number=1,
            operation_binding=binding,
        )
        verification_budget = budget
        if verification_profile == "extended":
            verification_budget = replace(
                budget,
                tariff=budget.tariff.model_copy(
                    update={"max_request_bytes": 32768, "max_completion_tokens": 2560}
                ),
            )
        elif verification_profile in ("large", "concise"):
            verification_budget = replace(
                budget,
                tariff=budget.tariff.model_copy(
                    update={"max_request_bytes": 163840, "max_completion_tokens": 32768}
                ),
            )
        probe_binding = measure_context_profile(
            local,
            config,
            verification_budget,
            profile=verification_profile,
            spec=verification_spec,
        )
        if verification_binding_sink is not None:
            verification_binding_sink.append(probe_binding)
    return ContextCandidateCase(
        tenant_id=local.tenant,
        cell_id=local.cell,
        subject=subject,
        selection=selection,
        gateway=config,
        model=model,
        route_budgets={config.base_url: budget},
    )
