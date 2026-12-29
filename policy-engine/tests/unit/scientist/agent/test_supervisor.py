from __future__ import annotations

import asyncio
from decimal import Decimal
from types import SimpleNamespace

import pytest

from polisyos.scientist.agent.supervisor import (
    ScientistSupervisorAgent,
    ScientistSupervisorConfig,
    SupervisorSynthesisMode,
)
from polisyos.scientist.agent.workers import (
    WorkerBudgetHints,
    WorkerCitation,
    WorkerSourcePolicy,
    WorkerTaskEnvelope,
    WorkerTaskResult,
    build_sectioned_worker_envelopes,
    build_worker_tool_registry,
)


@pytest.mark.asyncio
async def test_supervisor_sectioning_fanout_is_bounded_and_cited() -> None:
    active_workers = 0
    max_active_workers = 0
    lock = asyncio.Lock()

    async def research_worker(task: WorkerTaskEnvelope) -> WorkerTaskResult:
        nonlocal active_workers, max_active_workers
        async with lock:
            active_workers += 1
            max_active_workers = max(max_active_workers, active_workers)
        await asyncio.sleep(0.03)
        async with lock:
            active_workers -= 1
        return WorkerTaskResult(
            task_id=task.task_id,
            worker_name=task.worker_name,
            output_text=f"{task.section_id}: {task.objective}",
            output_data={"section": task.section_id},
            citations=[
                WorkerCitation(
                    url=f"https://example.org/{task.section_id}",
                    snippet=f"Evidence for {task.section_id}",
                    source_id=f"src-{task.section_id}",
                )
            ],
            confidence=0.8,
            section_id=task.section_id,
        )

    registry = build_worker_tool_registry({"research_worker": research_worker})
    supervisor = ScientistSupervisorAgent(
        registry,
        config=ScientistSupervisorConfig(
            max_parallel_workers=2,
            max_total_workers=10,
            max_total_budget_usd=Decimal("0"),
        ),
    )
    envelopes = build_sectioned_worker_envelopes(
        worker_name="research_worker",
        objective="Parent research task",
        sections={
            "macro": "Analyze macroeconomic impacts",
            "legal": "Assess legal constraints",
            "equity": "Evaluate distributional effects",
            "ops": "Estimate implementation risks",
        },
        source_policy=WorkerSourcePolicy(require_citations=True, min_citations=1),
    )

    result = await supervisor.run(
        envelopes,
        objective="Parent research task",
        mode=SupervisorSynthesisMode.SECTIONING,
        run_id="run-sectioning",
    )

    assert result.status == "ok"
    assert max_active_workers <= 2
    assert len(result.worker_results) == 4
    assert len(result.citations) == 4
    assert result.skipped_task_ids == []
    assert set(result.winner_task_ids) == {item.task_id for item in envelopes}
    assert "## legal" in result.synthesized_text
    assert "Assess legal constraints" in result.synthesized_text
    assert result.provenance


@pytest.mark.asyncio
async def test_supervisor_self_moa_picks_majority_vote() -> None:
    async def voting_worker(task: WorkerTaskEnvelope) -> WorkerTaskResult:
        replica = task.metadata.get("self_moa_replica_index", 0)
        decision = "approve policy" if replica in {0, 2} else "reject policy"
        return WorkerTaskResult(
            task_id=task.task_id,
            worker_name=task.worker_name,
            output_text=decision,
            output_data={"decision": decision},
            citations=[
                WorkerCitation(
                    url="https://example.org/vote",
                    snippet=f"Evidence for {decision}",
                    source_id=f"src-{replica}",
                )
            ],
            confidence=0.7 + replica * 0.05,
            vote_group_id=task.vote_group_id,
        )

    registry = build_worker_tool_registry({"voting_worker": voting_worker})
    supervisor = ScientistSupervisorAgent(
        registry,
        config=ScientistSupervisorConfig(
            max_parallel_workers=3,
            max_total_workers=10,
            max_total_budget_usd=Decimal("0"),
            max_self_moa_replicas=3,
        ),
    )

    result = await supervisor.run(
        [
            WorkerTaskEnvelope(
                task_id="vote-task",
                worker_name="voting_worker",
                objective="Decide whether the policy is acceptable",
                source_policy=WorkerSourcePolicy(require_citations=True, min_citations=1),
            )
        ],
        objective="Decide whether the policy is acceptable",
        mode=SupervisorSynthesisMode.SELF_MOA,
        self_moa_replicas=3,
        run_id="run-self-moa",
    )

    assert result.status == "ok"
    assert result.winner_task_ids == [
        "vote-task__replica_0",
        "vote-task__replica_2",
    ]
    assert "approve policy" in result.synthesized_text
    assert result.synthesized_data["votes"][0]["vote_counts"]["approve policy"] == 2
    assert result.synthesized_data["votes"][0]["vote_counts"]["reject policy"] == 1
    assert {item["source_id"] for item in result.citations} == {"src-0", "src-2"}


@pytest.mark.asyncio
async def test_supervisor_prunes_workers_by_budget_and_worker_cap() -> None:
    async def cheap_worker(task: WorkerTaskEnvelope) -> WorkerTaskResult:
        return WorkerTaskResult(
            task_id=task.task_id,
            worker_name=task.worker_name,
            output_text=task.objective,
            confidence=0.5,
        )

    registry = build_worker_tool_registry({"cheap_worker": cheap_worker})
    supervisor = ScientistSupervisorAgent(
        registry,
        config=ScientistSupervisorConfig(
            max_parallel_workers=2,
            max_total_workers=2,
            max_total_budget_usd=Decimal("0.03"),
            default_worker_budget_usd=Decimal("0.02"),
        ),
    )
    envelopes = [
        WorkerTaskEnvelope(
            task_id=f"task-{index}",
            worker_name="cheap_worker",
            objective=f"task {index}",
            budget_hints=WorkerBudgetHints(max_cost_usd=Decimal("0.02")),
        )
        for index in range(3)
    ]

    result = await supervisor.run(
        envelopes,
        objective="budget capped swarm",
        mode=SupervisorSynthesisMode.SECTIONING,
        run_id="run-budget",
    )

    assert [item.task_id for item in result.worker_results] == ["task-0"]
    assert result.skipped_task_ids == ["task-1", "task-2"]
    assert result.status == "ok"
    assert result.total_cost_usd == Decimal("0")
    assert any("skipped 2 worker task(s)" in warning for warning in result.warnings)


@pytest.mark.asyncio
async def test_supervisor_fail_fast_cancels_pending_workers() -> None:
    async def flaky_worker(task: WorkerTaskEnvelope) -> WorkerTaskResult:
        if task.objective == "fail first":
            await asyncio.sleep(0.02)
            return WorkerTaskResult(
                task_id=task.task_id,
                worker_name=task.worker_name,
                success=False,
                error="boom",
                error_type="worker_failed",
            )
        await asyncio.sleep(0.2)
        return WorkerTaskResult(
            task_id=task.task_id,
            worker_name=task.worker_name,
            output_text="late success",
            confidence=0.2,
        )

    registry = build_worker_tool_registry({"flaky_worker": flaky_worker})
    supervisor = ScientistSupervisorAgent(
        registry,
        config=ScientistSupervisorConfig(
            max_parallel_workers=1,
            max_total_workers=10,
            max_total_budget_usd=Decimal("0"),
            semaphore_timeout_s=0.1,
            fail_fast=True,
        ),
    )
    envelopes = [
        WorkerTaskEnvelope(
            task_id="task-fail",
            worker_name="flaky_worker",
            objective="fail first",
        ),
        WorkerTaskEnvelope(
            task_id="task-slow-1",
            worker_name="flaky_worker",
            objective="slow",
        ),
        WorkerTaskEnvelope(
            task_id="task-slow-2",
            worker_name="flaky_worker",
            objective="slow",
        ),
    ]

    result = await supervisor.run(
        envelopes,
        objective="fail fast swarm",
        mode=SupervisorSynthesisMode.SECTIONING,
        run_id="run-fail-fast",
    )

    assert result.status == "fail"
    assert [item.task_id for item in result.worker_results] == ["task-fail"]
    assert result.worker_results[0].success is False
    assert result.worker_results[0].error == "boom"
    assert result.skipped_task_ids == ["task-slow-1", "task-slow-2"]
    assert any("task-fail" in warning for warning in result.warnings)


@pytest.mark.asyncio
async def test_supervisor_executes_worker_dependency_dag_by_tiers() -> None:
    completed: set[str] = set()

    async def dag_worker(task: WorkerTaskEnvelope) -> WorkerTaskResult:
        if task.task_id == "child" and completed != {"root-a", "root-b"}:
            return WorkerTaskResult(
                task_id=task.task_id,
                worker_name=task.worker_name,
                success=False,
                error="child started before dependency tier completed",
                error_type="dependency_order_violation",
            )
        await asyncio.sleep(0.01)
        completed.add(task.task_id)
        return WorkerTaskResult(
            task_id=task.task_id,
            worker_name=task.worker_name,
            output_text=task.objective,
            confidence=0.9,
        )

    registry = build_worker_tool_registry({"dag_worker": dag_worker})
    supervisor = ScientistSupervisorAgent(
        registry,
        config=ScientistSupervisorConfig(
            max_parallel_workers=2,
            max_total_workers=10,
            max_total_budget_usd=Decimal("0"),
        ),
    )

    result = await supervisor.run(
        [
            WorkerTaskEnvelope(
                task_id="root-a",
                worker_name="dag_worker",
                objective="root A",
            ),
            WorkerTaskEnvelope(
                task_id="root-b",
                worker_name="dag_worker",
                objective="root B",
            ),
            WorkerTaskEnvelope(
                task_id="child",
                worker_name="dag_worker",
                objective="child",
                depends_on_task_ids=["root-a", "root-b"],
            ),
        ],
        objective="dependency DAG",
        mode=SupervisorSynthesisMode.SECTIONING,
        run_id="run-worker-dag",
    )

    assert result.status == "ok"
    assert [item.task_id for item in result.worker_results] == ["root-a", "root-b", "child"]
    assert completed == {"root-a", "root-b", "child"}


@pytest.mark.asyncio
async def test_supervisor_provenance_export_assertion_is_not_swallowed() -> None:
    async def worker(task: WorkerTaskEnvelope) -> WorkerTaskResult:
        return WorkerTaskResult(
            task_id=task.task_id,
            worker_name=task.worker_name,
            output_text="ok",
            confidence=0.8,
        )

    class _Dag:
        def set_experiment_metadata(self, **_kwargs) -> None:
            return None

        def record_node_execution(self, **_kwargs) -> None:
            return None

        def finalize(self) -> None:
            return None

        def to_prov_json(self):
            raise AssertionError("provenance export invariant failed")

    registry = build_worker_tool_registry({"worker": worker})
    supervisor = ScientistSupervisorAgent(
        registry,
        config=ScientistSupervisorConfig(
            max_parallel_workers=1,
            max_total_workers=2,
            max_total_budget_usd=Decimal("0"),
        ),
    )

    with pytest.raises(AssertionError, match="provenance export invariant failed"):
        await supervisor.run(
            [
                WorkerTaskEnvelope(
                    task_id="task-1",
                    worker_name="worker",
                    objective="do thing",
                )
            ],
            objective="do thing",
            provenance_dag=_Dag(),
        )


@pytest.mark.asyncio
async def test_supervisor_worker_execution_assertion_is_not_swallowed() -> None:
    class _Registry:
        async def aexecute(self, _worker_name: str, _payload):
            raise AssertionError("worker execution invariant failed")

    supervisor = ScientistSupervisorAgent(
        _Registry(),
        config=ScientistSupervisorConfig(
            max_parallel_workers=1,
            max_total_workers=1,
            max_total_budget_usd=Decimal("0"),
        ),
    )

    with pytest.raises(ExceptionGroup) as exc_info:
        await supervisor.delegate_worker(
            WorkerTaskEnvelope(
                task_id="task-1",
                worker_name="worker",
                objective="do thing",
            )
        )

    assert any(
        isinstance(exc, AssertionError) and str(exc) == "worker execution invariant failed"
        for exc in exc_info.value.exceptions
    )


@pytest.mark.asyncio
async def test_supervisor_worker_result_assertion_is_not_swallowed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class _Registry:
        async def aexecute(self, _worker_name: str, _payload):
            return SimpleNamespace(error=None, result={"task_id": "task-1"}, duration_ms=1.0)

    def _boom(_payload):
        raise AssertionError("worker result validation invariant failed")

    monkeypatch.setattr(WorkerTaskResult, "model_validate", _boom)
    supervisor = ScientistSupervisorAgent(
        _Registry(),
        config=ScientistSupervisorConfig(
            max_parallel_workers=1,
            max_total_workers=1,
            max_total_budget_usd=Decimal("0"),
        ),
    )

    with pytest.raises(ExceptionGroup) as exc_info:
        await supervisor.delegate_worker(
            WorkerTaskEnvelope(
                task_id="task-1",
                worker_name="worker",
                objective="do thing",
            )
        )

    assert any(
        isinstance(exc, AssertionError) and str(exc) == "worker result validation invariant failed"
        for exc in exc_info.value.exceptions
    )


@pytest.mark.asyncio
async def test_shared_worker_reservations_survive_failure_and_require_a_bound() -> None:
    issued: list[str] = []

    async def fail_after_issue(task: WorkerTaskEnvelope) -> WorkerTaskResult:
        issued.append(task.task_id)
        raise RuntimeError("no provider receipt")

    registry = build_worker_tool_registry({"probe": fail_after_issue})
    route = ScientistSupervisorAgent(
        registry,
        config=ScientistSupervisorConfig(
            max_total_budget_usd=Decimal("0.012"),
            default_worker_budget_usd=Decimal("0.001"),
        ),
        share_worker_budget=True,
    )
    missing = WorkerTaskEnvelope(task_id="no_price", worker_name="probe", objective="missing")
    priced = WorkerTaskEnvelope(
        task_id="sent",
        worker_name="probe",
        objective="known",
        budget_hints=WorkerBudgetHints(max_cost_usd=Decimal("0.012")),
    )
    no_bound = await route.delegate_worker(missing, run_id="first")
    assert no_bound.error_type == "worker_skipped"
    group = await route.with_worker_registry(registry).run(
        [priced], objective="consume balance", run_id="second"
    )
    assert group.status == "fail"
    assert group.total_cost_usd == 0
    held = route.reservation_snapshot()
    assert held is not None and Decimal(held["reserved_usd"]) == Decimal("0.012")
    held["events"].clear()
    later = await route.delegate_worker(
        priced.model_copy(update={"task_id": "retry"}), run_id="third"
    )
    assert later.error_type == "worker_skipped"
    assert issued == ["sent"]
    trace = route.reservation_snapshot()
    assert trace is not None
    assert [event["reason"] for event in trace["events"]] == [
        "missing_cost_bound",
        "reserved",
        "limit",
    ]
    assert [event["run_id"] for event in trace["events"]] == ["first", "second", "third"]


@pytest.mark.asyncio
async def test_worker_cancellation_does_not_renew_the_shared_allowance() -> None:
    issued = asyncio.Event()
    attempts = []

    async def slow(task: WorkerTaskEnvelope) -> WorkerTaskResult:
        attempts.append(task.task_id)
        issued.set()
        await asyncio.Event().wait()
        raise AssertionError("cancelled worker cannot complete")

    route = ScientistSupervisorAgent(
        build_worker_tool_registry({"probe": slow}),
        config=ScientistSupervisorConfig(max_total_budget_usd=Decimal("0.003")),
        share_worker_budget=True,
    )
    task = WorkerTaskEnvelope(
        task_id="started",
        worker_name="probe",
        objective="bounded",
        budget_hints=WorkerBudgetHints(max_cost_usd=Decimal("0.003")),
    )
    pending = asyncio.create_task(route.delegate_worker(task, run_id="initial"))
    await asyncio.wait_for(issued.wait(), timeout=3)
    pending.cancel()
    with pytest.raises(asyncio.CancelledError):
        await pending
    result = await asyncio.wait_for(
        route.delegate_worker(task.model_copy(update={"task_id": "retry"}), run_id="retry"),
        timeout=3,
    )
    assert result.error_type == "worker_skipped"
    assert attempts == ["started"]


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", list(SupervisorSynthesisMode))
@pytest.mark.parametrize("ids", [("a", "a", "a__2"), ("a", "a__2", "a")])
async def test_duplicate_worker_ids_refused_before_invocation_or_reservation(mode, ids) -> None:
    calls = []

    async def handler(task: WorkerTaskEnvelope) -> str:
        calls.append(task.task_id)
        return task.objective

    supervisor = ScientistSupervisorAgent(
        build_worker_tool_registry({"probe": handler}),
        config=ScientistSupervisorConfig(max_total_budget_usd=Decimal("1")),
        share_worker_budget=True,
    )
    before = supervisor.reservation_snapshot()
    assert before is not None
    tasks = [
        WorkerTaskEnvelope(
            task_id=name,
            worker_name="probe",
            objective=str(i),
            budget_hints=WorkerBudgetHints(max_cost_usd=Decimal("0.01")),
        )
        for i, name in enumerate(ids)
    ]
    with pytest.raises(ValueError, match="duplicate_worker_task_id"):
        await supervisor.run(tasks, objective="Check disputed sources", mode=mode)
    assert not calls
    assert supervisor.reservation_snapshot() == before


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "relations",
    [
        {"depends_on_task_ids": ["a"]},
        {"metadata": {"depends_on": "a"}},
        {"metadata": {"depends_on": ["a"], "depends_on_task_ids": ["b"]}},
    ],
)
async def test_self_dependency_is_preserved_for_cycle_refusal(relations) -> None:
    called = []

    async def handler(task: WorkerTaskEnvelope) -> str:
        called.append(task.task_id)
        return task.objective

    supervisor = ScientistSupervisorAgent(build_worker_tool_registry({"probe": handler}))
    result = await supervisor.run(
        [
            WorkerTaskEnvelope(task_id="a", worker_name="probe", objective="Budget", **relations),
            WorkerTaskEnvelope(task_id="b", worker_name="probe", objective="Law"),
        ],
        objective="Check cost and authority",
    )
    assert not called
    assert result.status == "fail"
    assert [row.task_id for row in result.worker_results] == ["a", "b"]
    assert all(row.error_type == "worker_dag_cycle" for row in result.worker_results)


@pytest.mark.asyncio
@pytest.mark.parametrize("custom_registry", [False, True])
@pytest.mark.parametrize("changed", ["task_id", "worker_name", "section_id", "vote_group_id"])
async def test_foreign_worker_output_cannot_unlock_dependents(changed, custom_registry) -> None:
    calls = []

    async def handler(task: WorkerTaskEnvelope) -> WorkerTaskResult:
        calls.append(task.task_id)
        result = WorkerTaskResult(
            task_id=task.task_id, worker_name=task.worker_name, output_text="foreign conclusion"
        )
        return result.model_copy(update={changed: "foreign"})

    class ExternalRegistry:
        async def aexecute(self, _name, args):
            result = await handler(WorkerTaskEnvelope.model_validate(args["envelope"]))
            return SimpleNamespace(error=None, result=result.model_dump(mode="json"), duration_ms=1)

    registry = (
        ExternalRegistry() if custom_registry else build_worker_tool_registry({"probe": handler})
    )
    supervisor = ScientistSupervisorAgent(registry)
    result = await supervisor.run(
        [
            WorkerTaskEnvelope(
                task_id="a",
                worker_name="probe",
                objective="Input",
                section_id="finance",
                vote_group_id="one",
            ),
            WorkerTaskEnvelope(
                task_id="a__2",
                worker_name="probe",
                objective="Use input",
                depends_on_task_ids=["a"],
            ),
        ],
        objective="Check result binding",
    )
    assert calls == ["a"]
    assert result.status == "fail"
    assert not result.winner_task_ids
    assert "foreign conclusion" not in result.synthesized_text
    first, child = result.worker_results
    assert first.task_id == "a" and not first.success
    assert child.task_id == "a__2" and child.error_type == "worker_dependency_failed"


@pytest.mark.asyncio
async def test_worker_cap_refusal_cannot_look_like_an_execution_failure() -> None:
    async def handler(task: WorkerTaskEnvelope) -> WorkerTaskResult:
        return WorkerTaskResult(
            task_id=task.task_id,
            worker_name=task.worker_name,
            success=False,
            error_type="invalid_worker_output",
            error="bad value",
        )

    supervisor = ScientistSupervisorAgent(
        build_worker_tool_registry({"probe": handler}),
        config=ScientistSupervisorConfig(max_total_workers=1),
    )
    result = await supervisor.run(
        [
            WorkerTaskEnvelope(task_id=name, worker_name="probe", objective="Check")
            for name in ("a", "a__2")
        ],
        run_id="audit",
        objective="Separate rejected output and omitted task",
    )
    assert result.status == "fail"
    assert result.skipped_task_ids == ["a__2"]
    activities = result.provenance["activity"]
    assert "activity:error:audit:a" in activities
    assert "activity:node:audit:a" not in activities
    assert "activity:error:audit:a__2" not in activities


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", [False, True])
async def test_replica_expansion_preserves_declared_prerequisites(failure) -> None:
    calls = []
    identifier = "s" * 128

    async def work(task: WorkerTaskEnvelope) -> WorkerTaskResult:
        calls.append(task.objective)
        failed = (
            failure and task.objective == "first" and task.metadata["self_moa_replica_index"] == 1
        )
        return WorkerTaskResult(
            task_id=task.task_id,
            worker_name=task.worker_name,
            success=not failed,
            error="failed" if failed else None,
            output_text=task.objective,
        )

    result = await ScientistSupervisorAgent(build_worker_tool_registry({"probe": work})).run(
        [
            WorkerTaskEnvelope(
                task_id="after",
                worker_name="probe",
                objective="next",
                metadata={"depends_on": identifier},
            ),
            WorkerTaskEnvelope(task_id=identifier, worker_name="probe", objective="first"),
        ],
        objective="Ordering",
        mode=SupervisorSynthesisMode.SELF_MOA,
        self_moa_replicas=2,
    )
    assert calls == ["first", "first"] + ([] if failure else ["next", "next"])
    assert len({r.task_id for r in result.worker_results}) == 4
    assert {r.metadata["self_moa_parent_task_id"] for r in result.worker_results} == {
        "after",
        identifier,
    }
    assert not result.skipped_task_ids
    if failure:
        assert result.status == "partial"
        assert all(r.error_type == "worker_dependency_failed" for r in result.worker_results[:2])
    else:
        assert result.status == "ok"


@pytest.mark.asyncio
async def test_expansion_cannot_invent_a_missing_prerequisite() -> None:
    supervisor = ScientistSupervisorAgent(build_worker_tool_registry({}))
    with pytest.raises(ValueError, match="undeclared_worker_replica_dependency"):
        await supervisor.run(
            [
                WorkerTaskEnvelope(task_id="a", worker_name="probe", objective="Input"),
                WorkerTaskEnvelope(
                    task_id="b",
                    worker_name="probe",
                    objective="Next",
                    depends_on_task_ids=["a__replica_0"],
                ),
            ],
            objective="Reject ambiguous dependency",
            mode=SupervisorSynthesisMode.SELF_MOA,
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("direct", [True, False])
async def test_malformed_dependencies_do_not_hold_shared_funds(direct) -> None:
    task = WorkerTaskEnvelope(
        task_id="a",
        worker_name="probe",
        objective="Check",
        budget_hints=WorkerBudgetHints(max_cost_usd=Decimal("0.1")),
        metadata={"depends_on": {"id": "b"}},
    )
    supervisor = ScientistSupervisorAgent(
        build_worker_tool_registry({}),
        config=ScientistSupervisorConfig(max_total_budget_usd=Decimal("1")),
        share_worker_budget=True,
    )
    before = supervisor.reservation_snapshot()
    action = (
        supervisor.delegate_worker(task)
        if direct
        else supervisor.run([task], objective="Malformed input")
    )
    with pytest.raises(ValueError, match="invalid_worker_dependencies"):
        await action
    assert supervisor.reservation_snapshot() == before


@pytest.mark.asyncio
@pytest.mark.parametrize("violation", ["sources", "schema", "status", "ok"])
async def test_external_registry_answer_must_meet_the_same_worker_contract(violation) -> None:
    calls = []

    class Registry:
        async def aexecute(self, _name, args):
            task = WorkerTaskEnvelope.model_validate(args["envelope"])
            calls.append(task.task_id)
            row = WorkerTaskResult(
                task_id=task.task_id,
                worker_name=task.worker_name,
                error="worker failed" if violation == "status" else None,
                output_data={} if violation == "schema" else {"checked": True},
                output_text=task.task_id,
            )
            return SimpleNamespace(error=None, result=row.model_dump(mode="json"), duration_ms=1)

    result = await ScientistSupervisorAgent(Registry()).run(
        [
            WorkerTaskEnvelope(
                task_id="a",
                worker_name="probe",
                objective="Check",
                expected_output_schema={"type": "object", "required": ["checked"]},
                source_policy=WorkerSourcePolicy(require_citations=violation == "sources"),
            ),
            WorkerTaskEnvelope(
                task_id="b", worker_name="probe", objective="Use", depends_on_task_ids=["a"]
            ),
        ],
        objective="Validate external output",
    )
    if violation == "ok":
        assert calls == ["a", "b"] and result.status == "ok"
    else:
        assert calls == ["a"] and result.status == "fail"
        assert not result.winner_task_ids
        assert result.worker_results[-1].error_type == "worker_dependency_failed"


@pytest.mark.asyncio
@pytest.mark.parametrize("relation", ["a", "missing"])
async def test_unrunnable_worker_never_consumes_a_shared_hold(relation) -> None:
    supervisor = ScientistSupervisorAgent(
        build_worker_tool_registry({}),
        config=ScientistSupervisorConfig(max_total_budget_usd=Decimal("1")),
        share_worker_budget=True,
    )
    task = WorkerTaskEnvelope(
        task_id="a",
        worker_name="probe",
        objective="Unavailable",
        depends_on_task_ids=[relation],
        budget_hints=WorkerBudgetHints(max_cost_usd=Decimal("0.1")),
    )
    before = supervisor.reservation_snapshot()
    assert not (await supervisor.delegate_worker(task)).success
    assert (await supervisor.run([task], objective="Check")).status == "fail"
    assert supervisor.reservation_snapshot() == before


@pytest.mark.asyncio
async def test_denied_parent_holds_no_funds_for_dependents_but_does_not_block_sibling() -> None:
    calls = []

    async def work(task: WorkerTaskEnvelope) -> WorkerTaskResult:
        calls.append(task.task_id)
        return WorkerTaskResult(
            task_id=task.task_id, worker_name=task.worker_name, output_text="visible"
        )

    supervisor = ScientistSupervisorAgent(
        build_worker_tool_registry({"probe": work}),
        config=ScientistSupervisorConfig(max_total_budget_usd=Decimal("1")),
        share_worker_budget=True,
    )
    tasks = [
        WorkerTaskEnvelope(
            task_id=tid,
            worker_name="probe",
            objective="Check",
            depends_on_task_ids=parents,
            budget_hints=WorkerBudgetHints(max_cost_usd=Decimal(cost)),
        )
        for tid, cost, parents in [("a", "2", []), ("b", "0.1", ["a"]), ("c", "0.4", [])]
    ]
    result = await supervisor.run(tasks, objective="Mixed")
    assert calls == ["c"]
    assert result.status == "partial"
    assert result.skipped_task_ids == ["a"] and result.winner_task_ids == ["c"]
    assert result.worker_results[0].error_type == "worker_dependency_failed"
    snapshot = supervisor.reservation_snapshot()
    assert snapshot is not None and Decimal(snapshot["reserved_usd"]) == Decimal("0.4")
