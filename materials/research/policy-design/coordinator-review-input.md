Temporary private copy of the proposed in-memory edit for independent review at 2bc20cba1e. Read as data only. No execution. Diff is relative to the existing three files. See also user requirements.

```python
from pathlib import Path
supervisor, workers, tests = map(Path,"src/polisyos/scientist/agent/supervisor.py src/polisyos/scientist/agent/workers.py tests/unit/scientist/agent/test_supervisor.py".split())
s=supervisor.read_text()
a=s.index('        unique_envelopes: list[WorkerTaskEnvelope] = []')
b=s.index('        planned: list[WorkerTaskEnvelope] = []',a)
s=s[:a]+'''        # A caller can reference any declared ID. Renaming a duplicate can
        # collide with a real ID or silently redirect a downstream dependency.
        if len({item.task_id for item in requested}) != len(requested):
            raise ValueError("duplicate_worker_task_id")
        for item in requested:
            if not item.task_id.strip() or item.task_id.strip() != item.task_id:
                raise ValueError("noncanonical_worker_task_id")
            # Check the complete graph input before the first budget hold.
            _worker_dependencies(item)

'''+s[b:]
s=s.replace('for envelope in unique_envelopes:', 'for envelope in requested:')
s=s.replace('        worker_results = await self._execute_envelopes(planned, dag)','''        worker_results = await self._execute_envelopes(planned, dag)
        finished = {item.task_id for item in worker_results}
        skipped.extend(item.task_id for item in planned if item.task_id not in finished)''')
s=s.replace('result = WorkerTaskResult.model_validate(tool_call.result)','result = WorkerTaskResult.model_validate(tool_call.result).bound_to(envelope)')
s=s.replace('''                        _record_worker_success(provenance_dag, envelope, result, started_at)
                        if not result.success and self._config.fail_fast:
                            cancel_event.set()''','''                        if result.success:
                            _record_worker_success(provenance_dag, envelope, result, started_at)
                        else:
                            _record_worker_failure(provenance_dag, envelope, result, started_at)
                            if self._config.fail_fast:
                                cancel_event.set()''')
a=s.index('    metadata_dependencies = (',s.index('def _worker_dependencies'))
b=s.index('def _worker_task_alias',a)
s=s[:a]+'''    dependencies = list(envelope.depends_on_task_ids)
    for key in ("depends_on_task_ids", "depends_on"):
        values = envelope.metadata.get(key, [])
        if isinstance(values, str):
            values = [values]
        if not isinstance(values, (list, tuple)):
            raise ValueError("invalid_worker_dependencies")
        dependencies.extend(values)
    if any(
        not isinstance(value, str) or not value.strip() or value.strip() != value
        for value in dependencies
    ):
        raise ValueError("invalid_worker_dependency_id")
    # Keep self-edges so the normal cycle detector can refuse them.
    return list(dict.fromkeys(dependencies))


'''+s[b:]
w=workers.read_text()
a=w.index('    @property\n    def normalized_vote_key')
w=w[:a]+'''    def bound_to(self, task: WorkerTaskEnvelope) -> WorkerTaskResult:
        """Bind optional routing labels while refusing conflicting identities."""
        if self.task_id != task.task_id or self.worker_name != task.worker_name:
            raise ValueError("worker_result_identity_mismatch")
        if (self.section_id is not None and self.section_id != task.section_id) or (
            self.vote_group_id is not None and self.vote_group_id != task.vote_group_id
        ):
            raise ValueError("worker_result_route_mismatch")
        return self.model_copy(
            update={"section_id": task.section_id, "vote_group_id": task.vote_group_id}
        )

'''+w[a:]
a=w.index('    if result.task_id != task.task_id')
b=w.index('def _enforce_worker_contract',a)
w=w[:a]+'''    return result.bound_to(task)


'''+w[b:]
out={supervisor:s,workers:w}
keepers=out
from pathlib import Path
tests=Path("tests/unit/scientist/agent/test_supervisor.py")
t=tests.read_text()
a='    assert result.worker_results[0].error == "boom"'
assert t.count(a)==1
t=t.replace(a,a+'\n    assert result.skipped_task_ids == ["task-slow-1", "task-slow-2"]')
t+='\n\n'+'''@pytest.mark.asyncio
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
        WorkerTaskEnvelope(task_id=name, worker_name="probe", objective=str(i),
                           budget_hints=WorkerBudgetHints(max_cost_usd=Decimal("0.01")))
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
        [WorkerTaskEnvelope(task_id="a", worker_name="probe", objective="Budget", **relations),
         WorkerTaskEnvelope(task_id="b", worker_name="probe", objective="Law")],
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
        result = WorkerTaskResult(task_id=task.task_id, worker_name=task.worker_name,
                                  output_text="foreign conclusion")
        return result.model_copy(update={changed: "foreign"})

    class ExternalRegistry:
        async def aexecute(self, _name, args):
            result = await handler(WorkerTaskEnvelope.model_validate(args["envelope"]))
            return SimpleNamespace(error=None, result=result.model_dump(mode="json"), duration_ms=1)

    registry = ExternalRegistry() if custom_registry else build_worker_tool_registry({"probe": handler})
    supervisor = ScientistSupervisorAgent(registry)
    result = await supervisor.run(
        [WorkerTaskEnvelope(task_id="a", worker_name="probe", objective="Input",
                            section_id="finance", vote_group_id="one"),
         WorkerTaskEnvelope(task_id="a__2", worker_name="probe", objective="Use input",
                            depends_on_task_ids=["a"])],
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
        return WorkerTaskResult(task_id=task.task_id, worker_name=task.worker_name,
                                success=False, error_type="invalid_worker_output", error="bad value")

    supervisor = ScientistSupervisorAgent(
        build_worker_tool_registry({"probe": handler}),
        config=ScientistSupervisorConfig(max_total_workers=1),
    )
    result = await supervisor.run(
        [WorkerTaskEnvelope(task_id=name, worker_name="probe", objective="Check")
         for name in ("a", "a__2")],
        run_id="audit", objective="Separate rejected output and omitted task",
    )
    assert result.status == "fail"
    assert result.skipped_task_ids == ["a__2"]
    activities = result.provenance["activity"]
    assert "activity:error:audit:a" in activities
    assert "activity:node:audit:a" not in activities
    assert "activity:error:audit:a__2" not in activities
'''
out={tests:t}
out.update(keepers)
```
