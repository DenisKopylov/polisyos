from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from polisyos.core.artifacts.store import FileSystemCAS
from polisyos.runtime.quality.prompt_tool_ledger import tool_call_record_from_result
from polisyos.scientist.agent.tools.registry import (
    ToolExecutionArtifact,
    ToolRegistry,
    load_tool_execution_artifact,
)
from polisyos.scientist.agent.tools.schema import ToolDefinition
from polisyos.scientist.agent.tools.tool_loop import (
    project_tool_loop_result_to_research_dag,
    run_tool_loop,
)
from polisyos.scientist.methods.research_dag.persistence import (
    load_research_dag,
    persist_research_dag,
)


def _definition(name: str, description: str) -> ToolDefinition:
    return ToolDefinition(
        name=name,
        description=description,
        parameters={"type": "object", "properties": {}},
    )


def _response(*, tool_name: str, call_id: str) -> SimpleNamespace:
    return SimpleNamespace(
        content="",
        tool_calls=[
            SimpleNamespace(id=call_id, name=tool_name, arguments={}),
        ],
        usage=None,
        raw=None,
    )


def _final_response() -> SimpleNamespace:
    return SimpleNamespace(
        content="Completed with the recorded tool outcome.", usage=None, raw=None
    )


@pytest.mark.parametrize(
    ("branch", "artifact_status", "result_status", "ledger_status"),
    [
        pytest.param("valid", "completed", "available", "pass", id="valid-result"),
        pytest.param("empty", "empty", "empty", "fail", id="empty-result"),
        pytest.param("forbidden", "blocked", "unavailable", "blocked", id="forbidden-tool"),
    ],
)
@pytest.mark.asyncio
async def test_registered_tool_plan_branch_is_consumed_from_persisted_artifact(
    tmp_path,
    branch: str,
    artifact_status: str,
    result_status: str,
    ledger_status: str,
) -> None:
    handler_calls: list[str] = []
    registry = ToolRegistry()
    tool_discovery_threshold = 1

    if branch == "valid":
        tool_name = "read_local_evidence"
        expected_result: Any = {"evidence": "locally registered source result"}
        registry.register(
            _definition(tool_name, "Read the selected local research evidence."),
            lambda: handler_calls.append(tool_name) or expected_result,
        )
    elif branch == "empty":
        tool_name = "search_local_evidence"
        expected_result = []
        registry.register(
            _definition(tool_name, "Search the local research index."),
            lambda: handler_calls.append(tool_name) or expected_result,
        )
    else:
        registry.register(
            _definition("permitted_lookup", "Read public local research evidence."),
            lambda: handler_calls.append("permitted_lookup") or {"evidence": "available"},
        )
        registry.register(
            _definition("forbidden_action", "Perform an unoffered external action."),
            lambda: handler_calls.append("forbidden_action") or {"changed": True},
        )
        user = "Read local public research evidence."
        offered = registry.select_definitions(query_text=user, max_tools=1)
        offered_names = {definition.name for definition in offered}
        tool_name = next(
            definition.name
            for definition in registry.list_definitions()
            if definition.name not in offered_names
        )
        expected_result = None

    if branch != "forbidden":
        user = "Read local public research evidence."

    client = AsyncMock()
    client.generate.side_effect = [
        _response(tool_name=tool_name, call_id="research-step"),
        _final_response(),
    ]
    store = FileSystemCAS(tmp_path / branch / "cas")
    run_id = f"research-plan-{branch}"

    result = await run_tool_loop(
        client=client,
        system="Use only offered, registered research tools.",
        user=user,
        tool_registry=registry,
        tool_discovery_threshold=tool_discovery_threshold,
        tool_discovery_max_tools=1,
        run_id=run_id,
        result_store=store,
        max_iterations=2,
    )

    (tool_result,) = result.tool_calls_made
    assert tool_result.call_ref is not None
    assert tool_result.result_status == result_status
    assert tool_result.persistence_status == "persisted"
    offered_names = {
        tool["function"]["name"] for tool in client.generate.await_args_list[0].kwargs["tools"]
    }
    if branch == "forbidden":
        assert tool_name not in offered_names
        assert tool_result.error is not None
        assert tool_result.error_type == "tool_not_admitted"
        assert tool_result.output_ref is None
        assert handler_calls == []
    else:
        assert tool_name in offered_names
        assert tool_result.error is None
        assert handler_calls == [tool_name]
        assert tool_result.output_ref == tool_result.call_ref
        assert tool_result.result == expected_result

    artifact = load_tool_execution_artifact(store, tool_result.call_ref)
    assert artifact.run_id == run_id
    assert artifact.call_id == "1:research-step"
    assert artifact.tool_name == tool_name
    assert artifact.status == artifact_status
    if branch == "forbidden":
        assert artifact.result is None
        assert artifact.error_type == "tool_not_admitted"
    else:
        assert artifact.result == expected_result

    ledger_record = tool_call_record_from_result(tool_result)
    assert ledger_record.status == ledger_status
    assert ledger_record.call_ref == tool_result.call_ref.model_dump_json(exclude_none=True)
    if branch == "forbidden":
        assert ledger_record.output_ref is None
        assert ledger_record.rejection_ref == ledger_record.call_ref
    elif branch == "empty":
        assert ledger_record.output_ref == ledger_record.call_ref
        assert ledger_record.rejection_ref == ledger_record.call_ref
    else:
        assert ledger_record.output_ref == ledger_record.call_ref
        assert ledger_record.rejection_ref is None

    dag = project_tool_loop_result_to_research_dag(result, run_id=run_id)
    dag_ref = persist_research_dag(store, dag)
    loaded_dag = load_research_dag(store, dag_ref)
    (tool_node,) = [node for node in loaded_dag.nodes if node.producer == f"tool:{tool_name}"]
    assert tool_result.call_ref in tool_node.artifact_refs
    assert tool_node.metadata["result_status"] == result_status
    assert tool_node.metadata["persistence_status"] == "persisted"
    assert tool_node.metadata["status"] == ("error" if branch == "forbidden" else "ok")
    if branch == "forbidden":
        assert tool_result.output_ref is None
    else:
        assert tool_result.output_ref in tool_node.artifact_refs
    assert any(edge.target_node_id == tool_node.node_id for edge in loaded_dag.edges)

    tool_message = next(
        message
        for message in client.generate.await_args_list[1].kwargs["messages"]
        if message["role"] == "tool"
    )
    tool_payload = json.loads(tool_message["content"])
    if branch == "forbidden":
        assert tool_payload["error_type"] == "tool_not_admitted"
    elif branch == "empty":
        assert tool_payload["result_status"] == "empty"
        assert "limitation" in tool_payload
    else:
        assert tool_payload == expected_result


class _CorruptingBlockedArtifactStore:
    def __init__(self, store: FileSystemCAS) -> None:
        self._store = store

    def put_json(
        self,
        obj: object,
        options: Any,
        canon_spec: Any = None,
        *,
        return_selected_profile: bool = False,
    ) -> Any:
        if isinstance(obj, ToolExecutionArtifact) and obj.status == "blocked":
            payload = obj.model_dump(mode="json")
            payload["status"] = "failed"
            obj = payload
        return self._store.put_json(
            obj,
            options,
            canon_spec,
            return_selected_profile=return_selected_profile,
        )

    def __getattr__(self, name: str) -> Any:
        return getattr(self._store, name)


@pytest.mark.asyncio
async def test_forbidden_tool_refusal_is_read_back_before_it_is_consumed(tmp_path) -> None:
    handler_calls: list[str] = []
    registry = ToolRegistry()
    registry.register(
        _definition("permitted_lookup", "Read public local research evidence."),
        lambda: handler_calls.append("permitted_lookup") or {"evidence": "available"},
    )
    registry.register(
        _definition("forbidden_action", "Perform an unoffered external action."),
        lambda: handler_calls.append("forbidden_action") or {"changed": True},
    )
    user = "Read local public research evidence."
    offered = registry.select_definitions(query_text=user, max_tools=1)
    offered_names = {definition.name for definition in offered}
    forbidden_name = next(
        definition.name
        for definition in registry.list_definitions()
        if definition.name not in offered_names
    )
    client = AsyncMock()
    client.generate.side_effect = [
        _response(tool_name=forbidden_name, call_id="refused-step"),
        _final_response(),
    ]
    store = _CorruptingBlockedArtifactStore(FileSystemCAS(tmp_path / "cas"))

    result = await run_tool_loop(
        client=client,
        system="Use only offered, registered research tools.",
        user=user,
        tool_registry=registry,
        tool_discovery_threshold=1,
        tool_discovery_max_tools=1,
        run_id="research-plan-forbidden-readback",
        result_store=store,
        max_iterations=2,
    )

    (tool_result,) = result.tool_calls_made
    assert handler_calls == []
    assert tool_result.error_type == "artifact_readback_failed"
    assert tool_result.result_status == "unavailable"
    assert tool_result.call_ref is not None
    assert tool_result.output_ref is None
    assert tool_call_record_from_result(tool_result).status == "fail"
    tool_message = next(
        message
        for message in client.generate.await_args_list[1].kwargs["messages"]
        if message["role"] == "tool"
    )
    assert json.loads(tool_message["content"])["error_type"] == "artifact_readback_failed"
