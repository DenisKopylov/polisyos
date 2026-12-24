"""Serve one finite, candidate-only local NL fixture through the real dispatch path."""

from __future__ import annotations

import json
import threading
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from hashlib import sha256
from pathlib import Path
from typing import TYPE_CHECKING

from polisyos.common.producer_request import ProducerRequestBinding, read_producer_payload
from polisyos.core.artifacts import FileSystemCAS
from polisyos.core.llm import LLMSettlementOwnershipError
from polisyos.runtime.http.services.control.nl_fixture_bridge import LocalNLFixtureIssuer
from polisyos.runtime.http.services.control.nl_local_dispatch import (
    LocalNLAuthenticatedJob,
    LocalNLDispatchAdmission,
    LocalNLFixtureOperationPermission,
    LocalNLFixtureScope,
    LocalNLPreparedOperation,
    _CompilerKind,
    _N4Kind,
    build_local_nl_dispatch_admission,
    local_nl_gateway_config_for_profile,
    local_nl_result_schema_sha256,
    local_nl_tools_sha256,
)
from polisyos.runtime.http.services.control.selected_llm_profile import (
    selected_llm_profile_from_model,
)
from polisyos.runtime.http.services.control_registry_providers import ControlRegistryProviders
from polisyos.scientist.orchestration.engine.budget import BudgetLimit, BudgetState
from polisyos.scientist.orchestration.engine.budget_ledger import FileBudgetLedger
from polisyos.scientist.orchestration.llm.profiles import ModelProfile, ModelProfileRegistry
from tests._helpers.controlled_candidate_profile import ControlledCandidateGateway

if TYPE_CHECKING:
    from polisyos.runtime.quality.generic_simulation_admission import (
        GenericCycleSimulationProfileV1,
    )

_PROFILE_ID = "nl_local_fixture"
_FIXTURE_ID = "nl-local-synthetic-fixture"
_SHARED_CAP_USD = Decimal("0.50")
_REQUEST_CAP_USD = Decimal("0.05")
# Up to 13 requests for a compiler, a root proposal and one child. Keep
# the same shared ceiling even if all operation reservations remain open.
_PAIR_REQUEST_CAP_USD = Decimal("0.03")
_MAX_COMPLETION_TOKENS = 8192
_MAX_TIMEOUT_S = 120
_SCOPE_TTL = timedelta(minutes=5)
_OPERATION_TTL = timedelta(minutes=2)
_ALLOWED_SEQUENCE: tuple[tuple[str, str | None, str | None], ...] = (
    (_CompilerKind, None, None),
    (_N4Kind, "draft", "draft_policy"),
    (_N4Kind, "drafter_multipass", "side_effects_check"),
    (_N4Kind, "drafter_multipass", "constraint_verify"),
    # These fixture passes have no findings to consolidate. The native
    # orchestrator proceeds directly to the formalizer in this case.
    (_N4Kind, "formalizer", "formalize"),
    (_N4Kind, "critic", "critique"),
)


def _allowed_sequence(
    *, include_consolidation: bool
) -> tuple[tuple[str, str | None, str | None], ...]:
    """Add one declared consolidation operation after the two review passes."""
    if type(include_consolidation) is not bool:
        raise TypeError("local_nl_fixture_consolidation_scope_invalid")
    if include_consolidation:
        return (
            *_ALLOWED_SEQUENCE[:4],
            (_N4Kind, "drafter_consolidation", "consolidation"),
            *_ALLOWED_SEQUENCE[4:],
        )
    return _ALLOWED_SEQUENCE


@dataclass(slots=True)
class _JobSequence:
    """Remember one authenticated synthetic run and its next permitted call."""

    identity: tuple[str, str | None, str, str, str]
    question: str
    next_index: int = 0
    subjects: dict[int, str] = field(default_factory=dict)
    operation_ids: set[str] = field(default_factory=set)


def install_local_nl_fixture(
    service: object,
    gateway: ControlledCandidateGateway,
    tmp_path: Path,
    *,
    model_id: str,
    questions: tuple[str, ...],
    preselected_frame: bool = False,
    include_consolidation: bool = False,
    simulation_profiles: tuple[GenericCycleSimulationProfileV1, ...] | None = None,
) -> str:
    """Install one local provider restricted to declared questions and N4 calls.

    Permissions are built after the real producer prepares each wire request.
    The fixture uses the actual tenant-scoped CAS and one durable budget ledger
    per run; model output remains candidate-only.
    """
    if type(gateway) is not ControlledCandidateGateway:
        raise TypeError("local_nl_fixture_gateway_type_invalid")
    if (
        not isinstance(tmp_path, Path)
        or not tmp_path.is_dir()
        or type(model_id) is not str
        or not model_id
        or model_id != model_id.strip()
        or type(questions) is not tuple
        or not questions
        or any(
            type(question) is not str or not question or question != question.strip()
            for question in questions
        )
        or len(set(questions)) != len(questions)
        or type(include_consolidation) is not bool
    ):
        raise ValueError("local_nl_fixture_configuration_invalid")

    pair = None
    if simulation_profiles is not None:
        from polisyos.runtime.quality.generic_simulation_admission import (
            GenericCycleSimulationProfileV1,
        )

        if (
            type(simulation_profiles) is not tuple
            or len(simulation_profiles) != 2
            or any(type(p) is not GenericCycleSimulationProfileV1 for p in simulation_profiles)
            or tuple(p.profile_selection_kind for p in simulation_profiles)
            != ("problem", "n4_candidate_child")
            or preselected_frame
            or len(questions) != 1
        ):
            raise ValueError("nl_local_fixture_simulation_profiles_invalid")
        parent, child = simulation_profiles
        pair = (parent.content_hash, child.content_hash)
    providers = getattr(service, "_registry_providers", None)
    if type(providers) is not ControlRegistryProviders:
        raise TypeError("local_nl_fixture_registry_providers_missing")
    existing_issuer = getattr(service, "_local_nl_fixture", None)
    if existing_issuer is not None:
        raise ValueError("local_nl_fixture_already_installed")

    registry = ModelProfileRegistry()
    profile = ModelProfile(
        profile_id=_PROFILE_ID,
        display_name="Controlled local NL fixture",
        description="Synthetic local candidate-only provider for declared questions.",
        provider="controlled_local_gateway",
        model_id=model_id,
        base_url=gateway.base_url,
        capabilities=["chat", "tool_calling"],
    )
    registry.register(profile)
    fixture_config = local_nl_gateway_config_for_profile(
        registry=registry,
        profile_id=_PROFILE_ID,
        gateway_environment=gateway.environment(),
        max_timeout_s=_MAX_TIMEOUT_S,
    )
    service._registry_providers = replace(providers, model_profiles=registry)
    if service._registry_providers.model_profiles is not registry:
        raise LLMSettlementOwnershipError("nl_local_fixture_registry_install_failed")

    fixture_root = tmp_path / "local-nl-fixture"
    cas = FileSystemCAS(fixture_root / "cas")
    ledger_root = fixture_root / "ledgers"
    lock = threading.RLock()
    sequence = _allowed_sequence(include_consolidation=include_consolidation)
    child_offset = len(sequence)
    if pair is not None:
        sequence += sequence[1:]
    request_cap = _PAIR_REQUEST_CAP_USD if pair is not None else _REQUEST_CAP_USD
    sequences: dict[str, _JobSequence] = {}
    ledgers: dict[str, FileBudgetLedger] = {}

    def ledger_for(job: LocalNLAuthenticatedJob) -> FileBudgetLedger:
        """Return the durable finite ledger bound to a run id."""
        ledger = ledgers.get(job.run_id)
        if ledger is None:
            budget_key = f"nl-run:{job.run_id}"
            run_digest = sha256(job.run_id.encode("utf-8")).hexdigest()
            ledger = FileBudgetLedger(ledger_root / run_digest / "budget.json")
            ledger.load_or_bootstrap(
                BudgetState(
                    limits={
                        budget_key: BudgetLimit(
                            key=budget_key,
                            max_usd=_SHARED_CAP_USD,
                        )
                    }
                )
            )
            ledgers[job.run_id] = ledger
        return ledger

    def issue(
        job: LocalNLAuthenticatedJob,
        operation: LocalNLPreparedOperation,
    ) -> LocalNLDispatchAdmission:
        """Admit one exact next operation in the server-owned fixture sequence."""
        if (
            type(job) is not LocalNLAuthenticatedJob
            or type(operation) is not LocalNLPreparedOperation
            or service._registry_providers.model_profiles is not registry
            or type(operation.raw_input) is not bytes
            or type(operation.wire_payload) is not bytes
        ):
            raise LLMSettlementOwnershipError("nl_local_fixture_request_owner_invalid")
        if (
            operation.operation_id != f"{job.job_id}:{sha256(operation.wire_payload).hexdigest()}"
            or len(operation.operation_id) > 160
        ):
            raise LLMSettlementOwnershipError("nl_local_fixture_operation_id_invalid")
        try:
            question = operation.raw_input.decode("utf-8", errors="strict")
            body_value = json.loads(operation.wire_payload)
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise LLMSettlementOwnershipError("nl_local_fixture_input_invalid") from exc
        if question not in questions:
            raise LLMSettlementOwnershipError("nl_local_fixture_question_not_declared")
        if (
            type(body_value) is not dict
            or body_value.get("model") != model_id
            or type(body_value.get("max_tokens")) is not int
            or not 1 <= body_value["max_tokens"] <= _MAX_COMPLETION_TOKENS
        ):
            raise LLMSettlementOwnershipError("nl_local_fixture_wire_scope_invalid")
        body = body_value

        n4_context: dict[str, object] | None = None
        if operation.operation_kind == _CompilerKind:
            sequence_item = sequence[0]
            if operation.n4_binding is not None:
                raise LLMSettlementOwnershipError("nl_local_fixture_compiler_n4_binding_refused")
        elif operation.operation_kind == _N4Kind:
            if type(operation.n4_binding) is not ProducerRequestBinding:
                raise LLMSettlementOwnershipError("nl_local_fixture_n4_binding_missing")
            try:
                n4_context = read_producer_payload(body)
            except (TypeError, ValueError) as exc:
                raise LLMSettlementOwnershipError("nl_local_fixture_n4_context_invalid") from exc
            attempt = n4_context.get("attempt")
            if (
                n4_context.get("producer_id") != "scientist.n4"
                or n4_context.get("model_id") != model_id
                or type(n4_context.get("stage")) is not str
                or type(n4_context.get("instance")) is not str
                or type(attempt) is not int
                or attempt != 0
                or (
                    operation.n4_binding.subject_ref,
                    operation.n4_binding.model_id,
                    operation.n4_binding.producer_id,
                )
                != (n4_context.get("subject_ref"), model_id, "scientist.n4")
            ):
                raise LLMSettlementOwnershipError("nl_local_fixture_n4_context_scope_invalid")
            sequence_item = (_N4Kind, n4_context["stage"], n4_context["instance"])
        else:
            raise LLMSettlementOwnershipError("nl_local_fixture_operation_kind_invalid")

        identity = (job.tenant_id, job.cell_id, job.job_id, job.actor_id, job.role)
        with lock:
            registered_issuer = getattr(service, "_local_nl_fixture", None)
            if service._registry_providers.model_profiles is not registry or (
                registered_issuer is not issuer
            ):
                raise LLMSettlementOwnershipError("nl_local_fixture_registry_changed")
            current = sequences.get(job.run_id)
            if current is not None and (
                current.identity != identity or current.question != question
            ):
                raise LLMSettlementOwnershipError("nl_local_fixture_run_identity_changed")
            if current is None:
                initial_index = 1 if preselected_frame else 0
                if sequence_item != sequence[initial_index]:
                    raise LLMSettlementOwnershipError(
                        "nl_local_fixture_sequence_must_start_at_compile"
                    )
                current = _JobSequence(
                    identity=identity, question=question, next_index=initial_index
                )
            sequence_index = current.next_index
            if (
                sequence_index >= len(sequence)
                or sequence[sequence_index] != sequence_item
                or operation.operation_id in current.operation_ids
            ):
                raise LLMSettlementOwnershipError("nl_local_fixture_operation_sequence_refused")

            if n4_context is not None and pair is not None:
                subject = str(n4_context["subject_ref"])
                index = int(sequence_index >= child_offset)
                if (
                    current.subjects.get(index, subject) != subject
                    or current.subjects.get(1 - index) == subject
                ):
                    raise LLMSettlementOwnershipError("nl_local_fixture_subject_reused")

            now = datetime.now(UTC)
            permission_values: dict[str, object] = {
                "operation_id": operation.operation_id,
                "operation_kind": operation.operation_kind,
                "raw_input_sha256": "sha256:" + sha256(operation.raw_input).hexdigest(),
                "wire_payload_sha256": "sha256:" + sha256(operation.wire_payload).hexdigest(),
                "result_schema_sha256": local_nl_result_schema_sha256(
                    operation.operation_kind,
                    operation.wire_payload,
                    n4_binding=operation.n4_binding,
                ),
                "tools_sha256": local_nl_tools_sha256(operation.wire_payload),
                "max_request_usd": request_cap,
                "max_completion_tokens": body["max_tokens"],
                "max_timeout_s": _MAX_TIMEOUT_S,
                "expires_at": now + _OPERATION_TTL,
                "attempt_number": 1,
            }
            if operation.operation_kind == _N4Kind:
                assert n4_context is not None
                permission_values.update(
                    {
                        "stage": n4_context["stage"],
                        "n4_subject_ref": n4_context["subject_ref"],
                        "n4_source_input_sha256": n4_context["source_input_sha256"],
                        "n4_prepared_input_sha256": n4_context["prepared_input_sha256"],
                        "n4_context_id": n4_context["context_id"],
                        "n4_instance": n4_context["instance"],
                        "n4_attempt": n4_context["attempt"],
                    }
                )
            permission = LocalNLFixtureOperationPermission.model_validate(permission_values)
            selected = selected_llm_profile_from_model(profile)
            budget_key = f"nl-run:{job.run_id}"
            scope = LocalNLFixtureScope(
                fixture_id=_FIXTURE_ID,
                case_id="nl-local-synthetic-case",
                tenant_id=job.tenant_id,
                cell_id=job.cell_id,
                authenticated_job_id=job.job_id,
                run_id=job.run_id,
                actor_id=job.actor_id,
                role=job.role,
                profile_id=_PROFILE_ID,
                profile_fingerprint=selected.profile_fingerprint,
                endpoint_fingerprint=selected.endpoint_fingerprint,
                selection_fingerprint=selected.selection_fingerprint,
                model_id=model_id,
                endpoint=gateway.base_url,
                budget_key=budget_key,
                shared_cap_usd=_SHARED_CAP_USD,
                expires_at=now + _SCOPE_TTL,
                operations=(permission,),
            )
            admission = build_local_nl_dispatch_admission(
                scope=scope,
                authenticated_job=job,
                operation=operation,
                registry=registry,
                gateway_environment=gateway.environment(),
                cas=cas,
                ledger=ledger_for(job),
            )
            if n4_context is not None and pair is not None:
                current.subjects[int(sequence_index >= child_offset)] = str(
                    n4_context["subject_ref"]
                )
            current.next_index += 1
            current.operation_ids.add(operation.operation_id)
            sequences[job.run_id] = current
            return admission

    issuer = LocalNLFixtureIssuer(
        profile_id=_PROFILE_ID,
        model_id=model_id,
        endpoint=gateway.base_url,
        config=fixture_config,
        questions=questions,
        issue=issue,
        simulation_profile_hashes=pair,
    )
    service._local_nl_fixture = issuer
    return _PROFILE_ID


def assert_local_nl_fixture_run(
    tmp_path: Path,
    run_id: str,
    job_id: str,
    *,
    preselected_frame: bool = False,
    include_consolidation: bool = False,
    include_child: bool = False,
) -> None:
    """Reopen the durable ledger and account for every expected producer operation."""
    run_digest = sha256(run_id.encode("utf-8")).hexdigest()
    fixture_root = tmp_path / "local-nl-fixture"
    snapshot = FileBudgetLedger(fixture_root / "ledgers" / run_digest / "budget.json").snapshot()
    key = f"nl-run:{run_id}"
    sequence = _allowed_sequence(include_consolidation=include_consolidation)
    if include_child:
        sequence += sequence[1:]
    request_cap = _PAIR_REQUEST_CAP_USD if include_child else _REQUEST_CAP_USD
    expected = [kind for kind, _, _ in sequence[int(preselected_frame) :]]
    assert snapshot.state.limits[key].max_usd == _SHARED_CAP_USD
    assert snapshot.state.reserved == {key: request_cap * len(expected)}
    assert not snapshot.state.spent.get(key)
    kinds = []
    operations = set()
    for reservation in snapshot.compute_reservations.values():
        assert reservation.status == "reserved" and reservation.actual_amount is None
        assert reservation.reserved_amount == request_cap
        dispatch = reservation.provider_dispatch
        assert dispatch is not None and dispatch.payload_sha256
        binding = dispatch.operation_binding
        assert binding is not None and binding.profile_id == _PROFILE_ID
        assert binding.spend_identity == reservation.key == key
        assert binding.operation_id == f"{job_id}:{dispatch.payload_sha256}"
        operations.add(binding.operation_id)
        kinds.append(binding.operation_ref.kind)
    assert len(operations) == len(expected)
    assert sorted(kinds) == sorted(expected)
