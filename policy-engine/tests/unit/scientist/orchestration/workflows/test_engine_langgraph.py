from __future__ import annotations

from typing import Any, TypedDict

import pytest
from langgraph.graph import END, START, StateGraph

from polisyos.scientist.orchestration.kernel.fsm import Phase
from polisyos.scientist.orchestration.workflows import (
    LangGraphEngine,
    LangGraphEngineFactory,
    SimpleLoopEngine,
)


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


def test_real_legacy_stream_step_replays_effects_and_keeps_only_final_update() -> None:
    class State(TypedDict, total=False):
        value: int
        basis: str
        phase: str

    effects = []

    def measure(state: State) -> State:
        effects.append(("measure", state["value"]))
        return {"value": state["value"] + 3, "basis": "measured:5"}

    def pack_decision(state: State) -> State:
        effects.append(("pack_decision", state["value"]))
        return {"value": state["value"] * 4, "phase": Phase.DECIDE.value}

    graph = StateGraph(State)
    graph.add_node("measure", measure)
    graph.add_node("pack_decision", pack_decision)
    graph.add_edge(START, "measure")
    graph.add_edge("measure", "pack_decision")
    graph.add_edge("pack_decision", END)
    compiled = graph.compile()
    initial = {"value": 2}
    first_update = {"value": 5, "basis": "measured:5"}
    final_update = {"value": 20, "phase": Phase.DECIDE.value}
    final = {**first_update, **final_update}
    expected_effects = [("measure", 2), ("pack_decision", 5)]
    assert list(compiled.stream(initial)) == [
        {"measure": first_update},
        {"pack_decision": final_update},
    ]
    assert effects == expected_effects

    effects.clear()
    legacy = LangGraphEngine(compiled)
    assert legacy.run(initial) == final
    assert effects == expected_effects

    effects.clear()
    assert legacy.step(initial) == (final_update, True)
    assert effects == expected_effects
    assert legacy.step(initial) == (final_update, True)
    assert effects == expected_effects * 2
    assert initial == {"value": 2}

    effects.clear()
    simple = SimpleLoopEngine(
        [
            ("measure", lambda state: {**state, **measure(state)}),
            ("pack_decision", lambda state: {**state, **pack_decision(state)}),
        ]
    )
    assert simple.step(initial) == (first_update, False)
    assert effects == [("measure", 2)]
    assert simple.step(first_update) == (final, True)
    assert simple.step(final) == (final, True)
    assert effects == expected_effects
