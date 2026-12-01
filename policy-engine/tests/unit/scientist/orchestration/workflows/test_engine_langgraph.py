from __future__ import annotations

from typing import Any

import pytest
from langgraph.graph import END, START, StateGraph

from polisyos.scientist.orchestration.kernel.fsm import Phase
from polisyos.scientist.orchestration.workflows import LangGraphEngine, LangGraphEngineFactory


def test_legacy_adapter_runs_and_steps_a_compiled_state_graph() -> None:
    def pack_decision(state: dict[str, Any]) -> dict[str, Any]:
        return {"value": state["value"] + 3, "phase": Phase.DECIDE.value}

    graph = StateGraph(dict)
    graph.add_node("pack_decision", pack_decision)
    graph.add_edge(START, "pack_decision")
    graph.add_edge("pack_decision", END)

    initial = {"value": 2, "source": "original"}
    engine = LangGraphEngine(graph.compile())
    assert engine.run(initial) == {"value": 5, "phase": Phase.DECIDE.value}
    assert engine.current_phase == Phase.DECIDE.value
    assert engine.current_node is None

    engine = LangGraphEngineFactory(graph.compile).create()
    state, terminal = engine.step(initial)
    assert state == {"value": 5, "source": "original", "phase": Phase.DECIDE.value}
    assert terminal is True
    assert engine.current_node == "pack_decision"
    assert engine.current_phase == Phase.DECIDE.value

    engine.reset()
    assert engine.current_phase == Phase.INTAKE.value
    assert engine.current_node is None


def test_legacy_adapter_requires_an_explicit_graph_builder() -> None:
    with pytest.raises(RuntimeError) as classmethod_failure:
        LangGraphEngine.from_existing_workflow()
    assert str(classmethod_failure.value) == (
        "LangGraph legacy workflow was removed. Use polisyos.scientist.run_experiment() engine DAG."
    )

    with pytest.raises(RuntimeError) as factory_failure:
        LangGraphEngineFactory().create()
    assert str(factory_failure.value) == (
        "LangGraph legacy workflow was removed. Use scientist.workflows.default engine DAG."
    )
