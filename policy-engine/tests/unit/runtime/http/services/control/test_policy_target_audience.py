"""Check configured candidate-only projections and selection semantics."""

from __future__ import annotations

from decimal import Decimal
from types import SimpleNamespace

import pytest

from polisyos.core.artifacts import FileSystemCAS
from polisyos.runtime.http.services.control.context_policy_target import (
    PolicyTargetAudienceProjection,
    PolicyTargetContextBinding,
    PolicyTargetExpertDetail,
    PolicyTargetExpertWorldTarget,
    PolicyTargetMachineDetail,
    PolicyTargetReaderDetail,
    PolicyTargetReviewerDetail,
    local_policy_target_reading,
    pin_policy_target_context,
    policy_target_result_sha256,
    read_policy_target_context,
)
from polisyos.runtime.http.services.policy_bundle_view import PolicyBundleAudience
from polisyos.runtime.quality import policy_target_reachability as target
from tests.unit.runtime.http.services.control.test_context_policy_target import (
    _policy_read,
    _ref,
)


def _program(
    program_id: str,
    spend: str,
    world_successes: tuple[int, ...],
    *,
    hard_limits_pass: bool = True,
    operational_limits: tuple[object, ...] = (),
) -> SimpleNamespace:
    """Build one bounded candidate row for the real projection owner."""
    world_ids = ("base", "alternate")[: len(world_successes)]
    worlds = tuple(
        SimpleNamespace(
            world_id=world_id,
            result_ref=_ref(f"{program_id}-{world_id}-result"),
            outcomes={
                "completed_appointment": target.PolicyTargetLevel(
                    successes=successes,
                    denominator=100,
                    ratio=Decimal(successes) / Decimal(100),
                )
            },
        )
        for world_id, successes in zip(world_ids, world_successes, strict=True)
    )
    conservative_successes = min(world_successes)
    level = target.PolicyTargetLevel(
        successes=conservative_successes,
        denominator=100,
        ratio=Decimal(conservative_successes) / Decimal(100),
    )
    return SimpleNamespace(
        program_id=program_id,
        channel="phone",
        capacity_required=100,
        delivery_days=14,
        spend=Decimal(spend),
        world_results=worlds,
        conservative_level=level,
        model_world_range=SimpleNamespace(
            metric_id="completed_appointment",
            denominator=100,
            included_world_ids=world_ids,
        ),
        hard_limits_pass=hard_limits_pass,
        operational_limits=operational_limits,
    )


def _candidate_read(rows: tuple[SimpleNamespace, ...], *, budget: str = "100") -> SimpleNamespace:
    """Build a complete synthetic finite-menu read for consumer tests."""
    result = _policy_read(_ref("policy-target-audience-result"))
    world_ids = tuple(sorted({world.world_id for row in rows for world in row.world_results}))
    result.world_refs = {world_id: _ref(f"input-{world_id}") for world_id in world_ids}
    for row in rows:
        row.model_world_range.included_world_ids = world_ids
        row.world_results = tuple(
            next(world for world in row.world_results if world.world_id == world_id)
            for world_id in world_ids
        )
    result.readings = rows
    result.total_program_ids = tuple(row.program_id for row in rows)
    result.remaining_program_ids = ()
    result.frontier_status = "proved_on_frozen_space"
    result.current_limits = SimpleNamespace(budget=Decimal(budget))
    result.target = Decimal("0.40")
    result.required_successes = 40

    eligible = tuple(
        row
        for row in rows
        if row.hard_limits_pass
        and not row.operational_limits
        and row.spend <= result.current_limits.budget
    )
    reaching = tuple(row for row in eligible if row.conservative_level.exact() >= result.target)
    minimum_spend = min((row.spend for row in reaching), default=None)
    result.reaches_target = bool(reaching)
    result.least_spend_program_ids = tuple(
        sorted(row.program_id for row in reaching if row.spend == minimum_spend)
    )
    best = min(
        eligible,
        key=lambda row: (-row.conservative_level.exact(), row.spend, row.program_id),
    )
    result.best_program_id = best.program_id
    result.best_level = best.conservative_level
    result.remaining_gap_count = max(
        0, result.required_successes - best.conservative_level.successes
    )
    result.model_dump = lambda *, mode: {
        "result_ref": result.result_ref.model_dump(mode="json"),
        "budget": str(result.current_limits.budget),
        "target": str(result.target),
        "required_successes": result.required_successes,
        "reaches_target": result.reaches_target,
        "least_spend_program_ids": list(result.least_spend_program_ids),
        "best_program_id": result.best_program_id,
        "remaining_gap_count": result.remaining_gap_count,
        "program_ids": list(result.total_program_ids),
        "programs": [
            {
                "program_id": row.program_id,
                "spend": str(row.spend),
                "successes": row.conservative_level.successes,
                "hard_limits_pass": row.hard_limits_pass,
                "operational_limits": list(row.operational_limits),
            }
            for row in result.readings
        ],
    }
    return result


def _reaching_result() -> SimpleNamespace:
    return _candidate_read(
        (
            _program("cheap-a", "60", (41, 42)),
            _program("cheap-b", "60", (40, 42)),
            _program("costly", "90", (50, 55)),
        )
    )


def _bind_and_read(
    result: SimpleNamespace,
    audience: PolicyBundleAudience,
    *,
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
    program_id: str = "cheap-a",
):
    """Use the public binding and read functions with the selected owner result."""
    monkeypatch.setattr(target, "read_policy_target", lambda _cas, _ref: result)
    principal_type = "service" if audience is PolicyBundleAudience.MACHINE else "user"
    subject = (
        "spiffe://polisyos.test/cell/cell-a/svc/target-reader"
        if principal_type == "service"
        else "configured-user"
    )
    cas = FileSystemCAS(tmp_path / audience.value / "cas")
    binding = pin_policy_target_context(
        cas=cas,
        result_ref=result.result_ref,
        program_id=program_id,
        tenant_id="tenant-a",
        cell_id="cell-a",
        subject=subject,
        principal_type=principal_type,
        audience=audience,
    )
    return local_policy_target_reading(read_policy_target_context(cas=cas, binding=binding))


@pytest.mark.parametrize(
    ("audience", "detail_type", "detail_kind"),
    [
        (PolicyBundleAudience.READER, PolicyTargetReaderDetail, "reader_summary"),
        (PolicyBundleAudience.REVIEWER, PolicyTargetReviewerDetail, "reviewer_comparison"),
        (PolicyBundleAudience.EXPERT, PolicyTargetExpertDetail, "expert_world_sensitivity"),
        (PolicyBundleAudience.MACHINE, PolicyTargetMachineDetail, "machine_contract"),
    ],
)
def test_configured_audience_projection_has_common_truth_and_role_detail(
    audience,
    detail_type,
    detail_kind,
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Project the exact same verified candidate with typed role-specific detail."""
    result = _reaching_result()
    reading = _bind_and_read(result, audience, tmp_path=tmp_path, monkeypatch=monkeypatch)

    assert reading.program_id == "cheap-a"
    assert reading.conservative_successes == 41
    assert reading.denominator == 100
    assert reading.audience_projection is not None
    projection = reading.audience_projection
    assert projection.audience is audience
    assert projection.result_sha256 == policy_target_result_sha256(result)
    assert projection.budget == "100"
    assert projection.decision_rule == "minimum_spend_reaching_target_else_best_eligible_level"
    assert projection.selection_basis == "minimum_spend_target_reacher"
    assert projection.remaining_gap_count == 0
    assert projection.candidate_status == "candidate_only"
    assert projection.publication_status == "not_issued"
    assert projection.authority == "finite_candidate_comparison_only"
    assert projection.event_equivalence == "not_established"
    assert isinstance(projection.detail, detail_type)
    assert projection.detail.kind == detail_kind

    payload = reading.model_dump(mode="json", exclude_none=True)
    private_keys = {
        "result_ref",
        "space_ref",
        "decision_ref",
        "world_ref",
        "coverage_ref",
        "token",
        "api_key",
        "secret",
    }

    def keys(value: object) -> set[str]:
        if isinstance(value, dict):
            return set(value) | set().union(*(keys(item) for item in value.values()))
        if isinstance(value, list):
            return set().union(*(keys(item) for item in value))
        return set()

    assert not private_keys.intersection(keys(payload))
    if audience is PolicyBundleAudience.READER:
        assert projection.detail.decision_summary == "lowest_cost_target_reacher"
    elif audience is PolicyBundleAudience.REVIEWER:
        assert projection.detail.minimum_spend_target_reacher_ids == ("cheap-a", "cheap-b")
        assert tuple(row.program_id for row in projection.detail.candidate_comparisons) == (
            "cheap-a",
            "cheap-b",
            "costly",
        )
    elif audience is PolicyBundleAudience.EXPERT:
        assert projection.detail.minimum_successes == 41
        assert projection.detail.maximum_successes == 42
        assert [row.target_reached for row in projection.detail.world_target_results] == [
            True,
            True,
        ]
    else:
        assert projection.detail.metric_id == "completed_appointment"
        assert projection.detail.outcome_slot == "person.completed"
        assert projection.detail.denominator == 100
        assert projection.detail.window_days == 14


def test_minimum_cost_ties_are_accepted_but_a_costlier_target_reacher_is_refused(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Allow all exact cheapest peers while refusing an independently dominated choice."""
    result = _reaching_result()
    monkeypatch.setattr(target, "read_policy_target", lambda _cas, _ref: result)
    cas = FileSystemCAS(tmp_path / "cas")
    for program_id in ("cheap-a", "cheap-b"):
        binding = pin_policy_target_context(
            cas=cas,
            result_ref=result.result_ref,
            program_id=program_id,
            tenant_id="tenant-a",
            cell_id="cell-a",
            subject="reviewer-a",
            audience=PolicyBundleAudience.REVIEWER,
        )
        assert binding.program_id == program_id
    with pytest.raises(ValueError, match="policy_target_context_program_not_selected_by_rule"):
        pin_policy_target_context(
            cas=cas,
            result_ref=result.result_ref,
            program_id="costly",
            tenant_id="tenant-a",
            cell_id="cell-a",
            subject="reviewer-a",
            audience=PolicyBundleAudience.REVIEWER,
        )


def test_best_eligible_candidate_is_selected_when_reachers_break_the_budget(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A high outcome outside current limits cannot displace the feasible best row."""
    result = _candidate_read(
        (
            _program("over-budget", "125", (60, 65)),
            _program("best", "70", (35, 36)),
            _program("other", "70", (32, 34)),
            _program("hard-blocked", "20", (90, 92), hard_limits_pass=False),
        )
    )
    monkeypatch.setattr(target, "read_policy_target", lambda _cas, _ref: result)
    cas = FileSystemCAS(tmp_path / "cas")
    binding = pin_policy_target_context(
        cas=cas,
        result_ref=result.result_ref,
        program_id="best",
        tenant_id="tenant-a",
        cell_id="cell-a",
        subject="reviewer-a",
        audience=PolicyBundleAudience.REVIEWER,
    )
    projection = read_policy_target_context(cas=cas, binding=binding).audience_projection
    assert projection is not None
    assert projection.selection_basis == "best_eligible_level"
    assert projection.remaining_gap_count == 5
    rows = {row.program_id: row for row in projection.detail.candidate_comparisons}
    assert rows["over-budget"].reaches_target and not rows["over-budget"].feasible
    assert rows["hard-blocked"].reaches_target and not rows["hard-blocked"].feasible
    assert rows["best"].feasible and not rows["best"].reaches_target
    with pytest.raises(ValueError, match="policy_target_context_program_not_selected_by_rule"):
        pin_policy_target_context(
            cas=cas,
            result_ref=result.result_ref,
            program_id="over-budget",
            tenant_id="tenant-a",
            cell_id="cell-a",
            subject="reviewer-a",
            audience=PolicyBundleAudience.REVIEWER,
        )


def test_fallback_best_level_uses_producer_cost_and_identity_tie_breaks(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Below-target ties use the producer's outcome, spend, then identity ordering."""
    result = _candidate_read(
        (
            _program("best-a", "70", (35, 36)),
            _program("best-b", "70", (35, 36)),
            _program("higher-cost", "80", (35, 37)),
        )
    )
    monkeypatch.setattr(target, "read_policy_target", lambda _cas, _ref: result)
    cas = FileSystemCAS(tmp_path / "cas")
    binding = pin_policy_target_context(
        cas=cas,
        result_ref=result.result_ref,
        program_id="best-a",
        tenant_id="tenant-a",
        cell_id="cell-a",
        subject="reviewer-a",
        audience=PolicyBundleAudience.REVIEWER,
    )
    assert binding.program_id == "best-a"
    with pytest.raises(ValueError, match="policy_target_context_program_not_selected_by_rule"):
        pin_policy_target_context(
            cas=cas,
            result_ref=result.result_ref,
            program_id="best-b",
            tenant_id="tenant-a",
            cell_id="cell-a",
            subject="reviewer-a",
            audience=PolicyBundleAudience.REVIEWER,
        )


def test_projection_refuses_inconsistent_owner_summary_and_audience_principal_pair(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A content-bound but internally inconsistent summary stays closed."""
    result = _reaching_result()
    result.least_spend_program_ids = ("costly",)
    monkeypatch.setattr(target, "read_policy_target", lambda _cas, _ref: result)
    with pytest.raises(ValueError, match="policy_target_context_decision_mismatch"):
        pin_policy_target_context(
            cas=FileSystemCAS(tmp_path / "cas"),
            result_ref=result.result_ref,
            program_id="cheap-a",
            tenant_id="tenant-a",
            cell_id="cell-a",
            subject="reviewer-a",
            audience=PolicyBundleAudience.REVIEWER,
        )

    with pytest.raises(ValueError, match="policy_target_audience_principal_type_mismatch"):
        PolicyTargetContextBinding(
            result_ref=_ref("invalid-machine-binding"),
            program_id="cheap-a",
            tenant_id="tenant-a",
            cell_id="cell-a",
            subject="human-reader",
            audience=PolicyBundleAudience.MACHINE,
            result_sha256="0" * 64,
        )

    with pytest.raises(ValueError, match="policy_target_audience_detail_mismatch"):
        PolicyTargetAudienceProjection(
            audience=PolicyBundleAudience.READER,
            result_sha256="0" * 64,
            budget="100",
            selection_basis="best_eligible_level",
            remaining_gap_count=1,
            detail=PolicyTargetExpertDetail(
                minimum_successes=30,
                maximum_successes=35,
                world_count=1,
                world_target_results=(
                    PolicyTargetExpertWorldTarget(
                        world_id="base", successes=30, target_reached=False
                    ),
                ),
            ),
        )


def test_legacy_binding_does_not_emit_audience_detail(tmp_path, monkeypatch) -> None:
    """Unconfigured cases retain their existing local reading wire shape."""
    result = _policy_read(_ref("legacy-policy-target-result"))
    monkeypatch.setattr(target, "read_policy_target", lambda _cas, _ref: result)
    cas = FileSystemCAS(tmp_path / "cas")
    binding = pin_policy_target_context(
        cas=cas,
        result_ref=result.result_ref,
        program_id="evening-clinic",
        tenant_id="tenant-a",
        cell_id="cell-a",
        subject="reviewer-a",
    )
    reading = local_policy_target_reading(read_policy_target_context(cas=cas, binding=binding))
    assert reading.audience_projection is None
    assert "audience_projection" not in reading.model_dump(mode="json")
