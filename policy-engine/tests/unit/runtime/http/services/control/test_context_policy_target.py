"""Keep policy-target projections local and exact to their configured owner."""

from __future__ import annotations

import asyncio
from dataclasses import replace
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import pytest

from polisyos.core.artifacts import ArtifactID, ArtifactRef, FileSystemCAS
from polisyos.core.contracts.variable_binding import WindowedRateDefinition
from polisyos.core.security import AccessScope
from polisyos.runtime.http.authorization import get_route_authorization_requirement
from polisyos.runtime.http.errors import RuntimeHTTPError
from polisyos.runtime.http.permissions import RuntimePermission, permissions_for_roles
from polisyos.runtime.http.routes import context_candidates as routes
from polisyos.runtime.http.routes.context_candidates import (
    ContextCandidateCase,
    ContextCandidateProfile,
)
from polisyos.runtime.http.security import PolicyOSRole
from polisyos.runtime.http.services.control.context_policy_target import (
    PolicyTargetContextBinding,
    local_policy_target_reading,
    pin_policy_target_context,
)
from polisyos.runtime.quality import policy_target_reachability as target
from polisyos.scientist import GatewayLLMConfig


def _ref(label: str) -> ArtifactRef:
    """Create a stable synthetic fixture ref."""
    import hashlib

    digest = hashlib.sha256(label.encode()).hexdigest()
    return ArtifactRef(
        artifact_id=ArtifactID("sha256:" + digest),
        kind="runtime.quality.policy_target_result",
        media_type="application/json",
        manifest_profile_sha256="sha256:" + digest,
    )


def _policy_read(
    result_ref: ArtifactRef,
    *,
    population_ref: str = "cohort:graduates",
    resource_unit: str = "desk",
    channel: str = "phone",
    program_id: str = "evening-clinic",
    window_days: int = 14,
    window_end_event: str = "appointment.completed",
    delivery_days: int = 14,
    frontier_status: str = "proved_on_frozen_space",
) -> Any:
    """Provide one narrow owner-shaped candidate result for semantic tests."""
    window = WindowedRateDefinition(
        title="Unique eligible people completing an appointment",
        cohort_event="cohort.eligible",
        start_event="appointment.started",
        end_event=window_end_event,
        window_days=window_days,
        channels=("phone", "site"),
        time_zone="Europe/Amsterdam",
        coverage_ref="coverage:appointments",
    )
    basis = SimpleNamespace(
        denominator=100,
        event_equivalence="not_established",
        population_ref=population_ref,
        window=window,
    )
    program_result_ref = _ref("program-result")
    space_ref = _ref("policy-space")
    decision_ref = _ref("measured-decision")
    world_ref = _ref("model-world")
    level = target.PolicyTargetLevel(successes=37, denominator=100, ratio=Decimal("0.37"))
    world = SimpleNamespace(
        world_id="base",
        result_ref=program_result_ref,
        outcomes={"completed_appointment": level},
    )
    program_range = SimpleNamespace(
        metric_id="completed_appointment",
        denominator=100,
        included_world_ids=("base",),
    )
    program = SimpleNamespace(
        program_id=program_id,
        channel=channel,
        capacity_required=100,
        delivery_days=delivery_days,
        spend=Decimal("350"),
        world_results=(world,),
        conservative_level=level,
        model_world_range=program_range,
        hard_limits_pass=True,
        operational_limits=(),
    )
    payload = {
        "result_ref": result_ref.model_dump(mode="json"),
        "space_ref": space_ref.model_dump(mode="json"),
        "decision_ref": decision_ref.model_dump(mode="json"),
        "population_ref": population_ref,
        "resource_unit": resource_unit,
        "channel": channel,
        "program_id": program_id,
        "window_days": window_days,
        "window": window.model_dump(mode="json"),
        "delivery_days": delivery_days,
        "metric": "completed_appointment",
        "successes": 37,
        "denominator": 100,
        "world": "base",
        "world_result_ref": program_result_ref.model_dump(mode="json"),
        "world_ref": world_ref.model_dump(mode="json"),
        "cohort_alternative_id": "eligible-graduates",
        "spend": "350",
    }
    return SimpleNamespace(
        result_ref=result_ref,
        space_ref=space_ref,
        decision_ref=decision_ref,
        cohort_alternative_id="eligible-graduates",
        world_refs={"base": world_ref},
        frontier_status=frontier_status,
        remaining_program_ids=(),
        authority="finite_candidate_comparison_only",
        target_metric="completed_appointment",
        outcome_slots={"completed_appointment": "person.completed"},
        outcome_basis={"completed_appointment": basis},
        readings=(program,),
        target=Decimal("0.40"),
        required_successes=40,
        unit="ratio",
        resource_id="appointment-desks",
        resource_unit=resource_unit,
        currency="EUR",
        model_dump=lambda *, mode: payload,
    )


def _case(binding: PolicyTargetContextBinding) -> ContextCandidateCase:
    """Construct a scoped case whose ordinary selection stays separate."""
    return ContextCandidateCase(
        tenant_id="tenant-a",
        cell_id="cell-a",
        subject="reviewer-a",
        selection=SimpleNamespace(case_id="policy-case"),  # type: ignore[arg-type]
        gateway=GatewayLLMConfig(
            base_url="http://127.0.0.1:3001",
            api_key="",
            timeout_s=20,
            max_retries=0,
            default_provider="test-provider",
        ),
        model="test-model",
        policy_target_context=binding,
        context_mode="local_policy_target_read_only",
    )


def test_local_policy_target_binding_keeps_recipient_type_explicit(tmp_path: Path) -> None:
    """Service identities remain distinct from legacy user-subject bindings."""
    cas = FileSystemCAS(tmp_path / "cas")
    ref = _ref("target-result")
    result = _policy_read(ref)
    service_id = "spiffe://polisyos.test/cell/cell-a/svc/target-reader"
    with patch.object(target, "read_policy_target", return_value=result):
        user = pin_policy_target_context(
            cas=cas,
            result_ref=ref,
            program_id="evening-clinic",
            tenant_id="tenant-a",
            cell_id="cell-a",
            subject=service_id,
        )
        service = pin_policy_target_context(
            cas=cas,
            result_ref=ref,
            program_id="evening-clinic",
            tenant_id="tenant-a",
            cell_id="cell-a",
            subject=service_id,
            principal_type="service",
        )
    assert user.principal_type == "user" and "principal_type" not in user.model_dump()
    assert service.principal_type == "service"
    assert service.model_dump()["principal_type"] == "service"
    assert PolicyTargetContextBinding.model_validate(service.model_dump()) == service
    with pytest.raises(ValueError):
        PolicyTargetContextBinding.model_validate(
            {**service.model_dump(), "principal_type": "unknown"}
        )


def test_service_target_read_binds_the_exact_principal_and_refuses_model_route(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A service can reopen its local result without inheriting user or model access."""
    cas = FileSystemCAS(tmp_path / "cas")
    ref = _ref("target-result")
    result = _policy_read(ref)
    service_id = "spiffe://polisyos.test/cell/cell-a/svc/target-reader"
    with patch.object(target, "read_policy_target", return_value=result):
        binding = pin_policy_target_context(
            cas=cas,
            result_ref=ref,
            program_id="evening-clinic",
            tenant_id="tenant-a",
            cell_id="cell-a",
            subject=service_id,
            principal_type="service",
        )
        service_case = replace(_case(binding), subject=service_id)
        profile = ContextCandidateProfile(cas=cas, rights=object(), cases=(service_case,))
        scope = AccessScope.for_service(
            tenant_id="tenant-a", cell_id="cell-a", spiffe_id=service_id
        )
        assert RuntimePermission.RUNS_REVIEW in permissions_for_roles(scope.roles)
        without_role = replace(scope, roles=frozenset())
        assert RuntimePermission.RUNS_REVIEW not in permissions_for_roles(without_role.roles)
        authorized = SimpleNamespace(
            app=SimpleNamespace(state=SimpleNamespace()),
            state=SimpleNamespace(access_scope=scope),
        )
        permission = routes._READ_POLICY_TARGET._authorize(authorized)  # type: ignore[arg-type]
        assert permission.subject == service_id
        denied = SimpleNamespace(
            app=SimpleNamespace(state=SimpleNamespace()),
            state=SimpleNamespace(access_scope=without_role),
        )
        with pytest.raises(RuntimeHTTPError) as permission_error:
            routes._READ_POLICY_TARGET._authorize(denied)  # type: ignore[arg-type]
        assert permission_error.value.status_code == 403
        projection = profile.read_policy_target_for_case(scope=scope, case_id="policy-case")
        assert projection.result_ref == ref
        assert projection.event_equivalence == "not_established"

        for changed in (
            replace(scope, tenant_id="tenant-b"),
            replace(scope, cell_id="cell-b"),
            replace(scope, spiffe_id="spiffe://polisyos.test/cell/cell-a/svc/other"),
            replace(scope, spiffe_id=""),
            replace(scope, user_sub="unrelated-user"),
            AccessScope.from_dict(
                {
                    "tenant_id": "tenant-a",
                    "cell_id": "cell-a",
                    "user_sub": service_id,
                    "roles": ["analyst"],
                }
            ),
        ):
            with pytest.raises(LookupError, match="policy_target_context_case_unavailable"):
                profile.read_policy_target_for_case(scope=changed, case_id="policy-case")

        request = SimpleNamespace(
            app=SimpleNamespace(state=SimpleNamespace(runtime_context_candidates=profile))
        )
        monkeypatch.setattr(routes, "require_access_scope", lambda _: scope)
        response = routes.Response()
        reading = asyncio.run(
            routes.read_local_policy_target_context("policy-case", request, response)  # type: ignore[arg-type]
        )
        assert reading.program_id == "evening-clinic"
        assert reading.event_equivalence == "not_established"
        assert response.headers["Cache-Control"] == "no-store"
        with pytest.raises(RuntimeHTTPError) as exc:
            asyncio.run(routes._configured_case_for_route(request, "policy-case"))  # type: ignore[arg-type]
        assert exc.value.status_code == 404
        with pytest.raises(ValueError, match="policy_target_context_is_local_read_only"):
            service_case.current_selection(cas)

    changed = _policy_read(ref, window_days=30)
    with (
        patch.object(target, "read_policy_target", return_value=changed),
        pytest.raises(ValueError, match="policy_target_context_result_not_current"),
    ):
        profile.read_policy_target_for_case(scope=scope, case_id="policy-case")


def test_service_and_user_with_same_subject_select_separate_target_cases(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A string collision cannot let a user occupy a service's configured slot."""
    cas = FileSystemCAS(tmp_path / "cas")
    ref = _ref("target-result")
    result = _policy_read(ref)
    subject = "spiffe://polisyos.test/cell/cell-a/svc/target-reader"
    with patch.object(target, "read_policy_target", return_value=result):
        common = {
            "cas": cas,
            "result_ref": ref,
            "program_id": "evening-clinic",
            "tenant_id": "tenant-a",
            "cell_id": "cell-a",
            "subject": subject,
        }
        user = replace(_case(pin_policy_target_context(**common)), subject=subject)
        service = replace(
            _case(pin_policy_target_context(**common, principal_type="service")),
            subject=subject,
        )
        profile = ContextCandidateProfile(cas=cas, rights=object(), cases=(service, user))
        request = SimpleNamespace(
            app=SimpleNamespace(state=SimpleNamespace(runtime_context_candidates=profile))
        )
        service_scope = AccessScope.for_service(
            tenant_id="tenant-a", cell_id="cell-a", spiffe_id=subject
        )
        user_scope = AccessScope.from_dict(
            {
                "tenant_id": "tenant-a",
                "cell_id": "cell-a",
                "user_sub": subject,
                "roles": ["analyst"],
            }
        )
        for scope, expected in ((service_scope, "service"), (user_scope, "user")):
            monkeypatch.setattr(routes, "require_access_scope", lambda _, value=scope: value)
            _, _, selected = routes._configured_policy_target_case(request, "policy-case")  # type: ignore[arg-type]
            assert selected.recipient_type == expected
            assert profile.read_policy_target_for_case(scope=scope, case_id="policy-case")


def test_local_profile_reads_exact_program_and_window_without_relabeling_outcomes(
    tmp_path: Path,
) -> None:
    """A complete selected result remains a candidate and is scoped to its recipient."""
    cas = FileSystemCAS(tmp_path / "cas")
    ref = _ref("target-result")
    result = _policy_read(ref)
    with patch.object(target, "read_policy_target", return_value=result):
        binding = pin_policy_target_context(
            cas=cas,
            result_ref=ref,
            program_id="evening-clinic",
            tenant_id="tenant-a",
            cell_id="cell-a",
            subject="reviewer-a",
        )
        case = _case(binding)
        profile = ContextCandidateProfile(cas=cas, rights=object(), cases=(case,))
        scope = AccessScope.from_dict(
            {
                "tenant_id": "tenant-a",
                "cell_id": "cell-a",
                "user_sub": "reviewer-a",
                "roles": ["analyst"],
            }
        )
        projection = profile.read_policy_target_for_case(scope=scope, case_id="policy-case")

    assert projection.result_ref == ref
    assert projection.space_ref == result.space_ref
    assert projection.decision_ref == result.decision_ref
    assert projection.cohort_alternative_id == "eligible-graduates"
    assert projection.input_worlds[0].world_ref == result.world_refs["base"]
    assert projection.result_sha256 == binding.result_sha256
    assert projection.program_id == "evening-clinic"
    assert projection.channel == "phone"
    assert projection.population_ref == "cohort:graduates"
    assert projection.target_metric == "completed_appointment"
    assert projection.outcome_slot == "person.completed"
    assert projection.target_unit == "ratio"
    assert projection.denominator == 100
    assert projection.required_successes == 40
    assert projection.conservative_successes == 37
    assert projection.window.window_days == 14
    assert projection.event_equivalence == "not_established"
    reading = local_policy_target_reading(projection)
    public_payload = reading.model_dump(mode="json")
    assert public_payload["window"]["end_event"] == "appointment.completed"
    assert public_payload["worlds"] == [{"world_id": "base", "successes": 37, "denominator": 100}]
    assert not {
        "result_ref",
        "space_ref",
        "decision_ref",
        "result_sha256",
        "input_worlds",
        "population_ref",
        "coverage_ref",
    }.intersection(public_payload)
    assert not {"result_ref", "coverage_ref"}.intersection(public_payload["window"])
    for change in (
        {"tenant_id": "tenant-b"},
        {"cell_id": "cell-b"},
        {"user_sub": "reviewer-b"},
    ):
        with pytest.raises(LookupError, match="policy_target_context_case_unavailable"):
            profile.read_policy_target_for_case(
                scope=replace(scope, **change), case_id="policy-case"
            )


@pytest.mark.parametrize(
    "change",
    [
        {"program_id": "day-clinic"},
        {"population_ref": "cohort:all-residents"},
        {"resource_unit": "hours"},
        {"channel": "walk-in"},
        {"window_days": 30},
        {"window_end_event": "appointment.confirmed"},
        {"delivery_days": 7},
    ],
)
def test_same_numbers_with_changed_measurement_scope_expire_the_local_pin(
    tmp_path: Path, change: dict[str, object]
) -> None:
    """Changing a group, unit, program channel or time window invalidates same-ref reuse."""
    cas = FileSystemCAS(tmp_path / "cas")
    ref = _ref("target-result")
    original = _policy_read(ref)
    with patch.object(target, "read_policy_target", return_value=original):
        binding = pin_policy_target_context(
            cas=cas,
            result_ref=ref,
            program_id="evening-clinic",
            tenant_id="tenant-a",
            cell_id="cell-a",
            subject="reviewer-a",
        )
    changed = _policy_read(ref, **change)
    with (
        patch.object(target, "read_policy_target", return_value=changed),
        pytest.raises(ValueError, match="policy_target_context_result_not_current"),
    ):
        routes.ContextCandidateCase(
            tenant_id="tenant-a",
            cell_id="cell-a",
            subject="reviewer-a",
            selection=SimpleNamespace(case_id="policy-case"),  # type: ignore[arg-type]
            gateway=GatewayLLMConfig(
                base_url="http://127.0.0.1:3001",
                api_key="",
                timeout_s=20,
                max_retries=0,
                default_provider="test-provider",
            ),
            model="test-model",
            policy_target_context=binding,
            context_mode="local_policy_target_read_only",
        ).current_local_policy_target_projection(cas)


def test_model_context_route_blocks_policy_data_without_a_transfer_grant(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The ordinary provider route refuses the local-only comparison before dispatch."""
    cas = FileSystemCAS(tmp_path / "cas")
    ref = _ref("target-result")
    result = _policy_read(ref)
    with patch.object(target, "read_policy_target", return_value=result):
        binding = pin_policy_target_context(
            cas=cas,
            result_ref=ref,
            program_id="evening-clinic",
            tenant_id="tenant-a",
            cell_id="cell-a",
            subject="reviewer-a",
        )
        case = _case(binding)
        profile = ContextCandidateProfile(cas=cas, rights=object(), cases=(case,))
    scope = AccessScope.from_dict(
        {
            "tenant_id": "tenant-a",
            "cell_id": "cell-a",
            "user_sub": "reviewer-a",
            "roles": ["analyst"],
        }
    )
    request = SimpleNamespace(
        app=SimpleNamespace(state=SimpleNamespace(runtime_context_candidates=profile))
    )
    monkeypatch.setattr(routes, "require_access_scope", lambda _: scope)

    with (
        patch.object(target, "read_policy_target", return_value=result),
        pytest.raises(RuntimeHTTPError) as exc,
    ):
        asyncio.run(routes._configured_case_for_route(request, "policy-case"))  # type: ignore[arg-type]
    assert exc.value.status_code == 403
    assert "local read-only" in exc.value.detail


def test_local_policy_target_http_consumer_returns_a_safe_read_only_projection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The user-facing read reopens the owner result and omits all private refs."""
    cas = FileSystemCAS(tmp_path / "cas")
    ref = _ref("target-result")
    result = _policy_read(ref)
    with patch.object(target, "read_policy_target", return_value=result):
        binding = pin_policy_target_context(
            cas=cas,
            result_ref=ref,
            program_id="evening-clinic",
            tenant_id="tenant-a",
            cell_id="cell-a",
            subject="reviewer-a",
        )
        profile = ContextCandidateProfile(cas=cas, rights=object(), cases=(_case(binding),))
    scope = AccessScope.from_dict(
        {
            "tenant_id": "tenant-a",
            "cell_id": "cell-a",
            "user_sub": "reviewer-a",
            "roles": ["analyst"],
        }
    )
    monkeypatch.setattr(routes, "require_access_scope", lambda _: scope)
    request = SimpleNamespace(
        app=SimpleNamespace(state=SimpleNamespace(runtime_context_candidates=profile))
    )
    response = routes.Response()

    async def read() -> Any:
        with patch.object(target, "read_policy_target", return_value=result):
            return await routes.read_local_policy_target_context(
                "policy-case",
                request,
                response,  # type: ignore[arg-type]
            )

    reading = asyncio.run(read())
    public_payload = reading.model_dump(mode="json")
    assert response.headers["Cache-Control"] == "no-store"
    assert public_payload["program_id"] == "evening-clinic"
    assert public_payload["cohort_alternative_id"] == "eligible-graduates"
    assert public_payload["target_metric"] == "completed_appointment"
    assert public_payload["window"]["window_days"] == 14
    assert not {
        "result_ref",
        "space_ref",
        "decision_ref",
        "result_sha256",
        "input_worlds",
        "population_ref",
        "coverage_ref",
    }.intersection(public_payload)


def test_removing_local_binding_cannot_restore_provider_mode(tmp_path: Path) -> None:
    """Deleting an optional binding while keeping its declared mode is invalid."""
    cas = FileSystemCAS(tmp_path / "cas")
    ref = _ref("target-result")
    result = _policy_read(ref)
    with patch.object(target, "read_policy_target", return_value=result):
        binding = pin_policy_target_context(
            cas=cas,
            result_ref=ref,
            program_id="evening-clinic",
            tenant_id="tenant-a",
            cell_id="cell-a",
            subject="reviewer-a",
        )
    case = _case(binding)
    with pytest.raises(ValueError, match="Policy-target local context requires its exact binding"):
        replace(case, policy_target_context=None)

    with pytest.raises(ValueError, match="Unsupported model context mode"):
        replace(case, policy_target_context=None, context_mode="unrestricted")  # type: ignore[arg-type]


def test_local_policy_target_route_uses_current_review_role_and_tenant_binding() -> None:
    """A current RUNS_REVIEW grant gates the read and role removal drops it."""
    route = next(
        item for item in routes.router.routes if item.path.endswith("/{case_id}/policy-target")
    )
    requirement = get_route_authorization_requirement(route)
    assert requirement.permission is RuntimePermission.RUNS_REVIEW
    assert requirement.resource_binding.resource_kind == "runtime.evidence.policy_target.local_read"
    assert requirement.resource_binding.source.value == "tenant_collection"

    before = AccessScope.from_dict(
        {
            "tenant_id": "tenant-a",
            "cell_id": "cell-a",
            "user_sub": "reviewer-a",
            "roles": ["analyst", "viewer"],
        }
    )
    after_partial_role_change = replace(before, roles=frozenset({PolicyOSRole.VIEWER}))
    assert RuntimePermission.RUNS_REVIEW in permissions_for_roles(before.roles)
    assert RuntimePermission.RUNS_REVIEW not in permissions_for_roles(
        after_partial_role_change.roles
    )


def test_local_pin_rejects_another_result_profile_with_same_numbers(tmp_path: Path) -> None:
    """The selected artifact and manifest profile are part of the local pin."""
    cas = FileSystemCAS(tmp_path / "cas")
    ref = _ref("target-result")
    result = _policy_read(ref)
    with patch.object(target, "read_policy_target", return_value=result):
        binding = pin_policy_target_context(
            cas=cas,
            result_ref=ref,
            program_id="evening-clinic",
            tenant_id="tenant-a",
            cell_id="cell-a",
            subject="reviewer-a",
        )
    other = _policy_read(_ref("same-numbers-other-result"))
    with (
        patch.object(target, "read_policy_target", return_value=other),
        pytest.raises(ValueError, match="policy_target_context_result_not_current"),
    ):
        routes.read_policy_target_context(cas=cas, binding=binding)
