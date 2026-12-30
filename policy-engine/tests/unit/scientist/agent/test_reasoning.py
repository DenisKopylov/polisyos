from __future__ import annotations

import pytest
from pydantic import ValidationError

from polisyos.scientist.agent.reasoning import (
    LATSAgentSearch,
    LATSConfig,
    ReasoningAction,
    ReasoningNode,
    ReasoningPolicyGate,
    ReasoningStatus,
    TreeOfThoughtConfig,
    TreeOfThoughtPlanner,
)


def _gate() -> ReasoningPolicyGate:
    return ReasoningPolicyGate(enabled=True, offline_validation_ref="sha256:" + "a" * 64)


def test_tree_of_thought_is_offline_gated_by_default() -> None:
    report = TreeOfThoughtPlanner().run(
        objective="choose policy",
        expand=lambda _node: [ReasoningAction(action_id="a", description="A")],
        evaluate=lambda _node: 1.0,
    )

    assert report.status == ReasoningStatus.OFFLINE_GATED
    assert report.gate["allowed"] is False
    assert "tree_of_thought_requires_offline_validation" in report.warnings


def test_tree_of_thought_selects_best_scored_path() -> None:
    def expand(node: ReasoningNode) -> list[ReasoningAction]:
        if node.depth == 0:
            return [
                ReasoningAction(action_id="safe", description="Safe", expected_value=0.4),
                ReasoningAction(action_id="bold", description="Bold", expected_value=0.7),
            ]
        if node.action and node.action.action_id == "bold":
            return [ReasoningAction(action_id="audit", description="Audit", expected_value=0.9)]
        return [ReasoningAction(action_id="wait", description="Wait", expected_value=0.2)]

    def evaluate(node: ReasoningNode) -> float:
        path_bonus = {"safe": 0.4, "bold": 0.7, "audit": 1.0, "wait": 0.1}
        return path_bonus[node.action.action_id] if node.action else 0.0

    report = TreeOfThoughtPlanner(
        config=TreeOfThoughtConfig(max_depth=2, beam_width=2, branching_factor=2),
        gate=_gate(),
    ).run(objective="choose policy", expand=expand, evaluate=evaluate)

    assert report.status == ReasoningStatus.COMPLETED
    assert report.best_action_path == ["bold", "audit"]
    assert report.best_score == 1.0
    assert report.metrics["node_count"] >= 4


def test_lats_mcts_prefers_high_value_action() -> None:
    actions = [
        ReasoningAction(action_id="low", description="Low", expected_value=0.1),
        ReasoningAction(action_id="high", description="High", expected_value=0.9),
    ]

    def legal_actions(node: ReasoningNode) -> list[ReasoningAction]:
        if node.depth >= 2:
            return []
        return actions

    def transition(node: ReasoningNode, action: ReasoningAction) -> dict[str, str]:
        return {"objective": f"{node.objective}/{action.action_id}"}

    def evaluate(node: ReasoningNode) -> float:
        path = node.objective
        return path.count("high") - 0.1 * path.count("low")

    report = LATSAgentSearch(
        config=LATSConfig(max_iterations=20, max_depth=2, branching_factor=2),
        gate=_gate(),
    ).run(
        objective="root",
        legal_actions=legal_actions,
        transition=transition,
        evaluate=evaluate,
    )

    assert report.status == ReasoningStatus.COMPLETED
    assert "high" in report.best_action_path
    assert report.metrics["root_visits"] == 20


def test_lats_mcts_is_offline_gated_by_default() -> None:
    callback_nodes: list[ReasoningNode] = []
    report = LATSAgentSearch().run(
        objective="choose policy",
        legal_actions=lambda node: callback_nodes.append(node)
        or [ReasoningAction(action_id="a", description="A")],
        transition=lambda _node, action: {"objective": action.description},
        evaluate=lambda _node: 1.0,
    )

    assert report.status == ReasoningStatus.OFFLINE_GATED
    assert report.gate["allowed"] is False
    assert "lats_mcts_requires_offline_validation" in report.warnings
    assert callback_nodes == []


def test_lats_config_defaults_and_rejects_values_outside_limits() -> None:
    config = LATSConfig()

    assert config.max_iterations == 32
    assert config.max_depth == 4
    assert config.exploration_weight == 1.41421356237
    assert config.branching_factor == 4

    for field, value in (
        ("max_iterations", 0),
        ("max_iterations", 4097),
        ("max_depth", 0),
        ("max_depth", 33),
        ("exploration_weight", -0.1),
        ("exploration_weight", 10.1),
        ("branching_factor", 0),
        ("branching_factor", 65),
    ):
        with pytest.raises(ValidationError):
            LATSConfig.model_validate({field: value})


def test_lats_mcts_expands_siblings_despite_opposed_priors_and_negative_scores() -> None:
    actions = [
        ReasoningAction(
            action_id="prior_favorite",
            description="Prior favorite",
            prior_score=10.0,
        ),
        ReasoningAction(
            action_id="actual_winner",
            description="Actual winner",
            prior_score=-10.0,
        ),
    ]
    legal_action_calls: list[str] = []

    def legal_actions(node: ReasoningNode) -> list[ReasoningAction]:
        legal_action_calls.append(node.node_id)
        return actions if node.depth == 0 else []

    def evaluate(node: ReasoningNode) -> float:
        assert node.action is not None
        return {"prior_favorite": -6.0, "actual_winner": -2.0}[node.action.action_id]

    report = LATSAgentSearch(
        config=LATSConfig(max_iterations=2, max_depth=1, branching_factor=2),
        gate=_gate(),
    ).run(
        objective="choose policy",
        legal_actions=legal_actions,
        transition=lambda _node, action: {"objective": action.description},
        evaluate=evaluate,
    )

    root_children = [node for node in report.nodes if node.parent_id == "mcts_0000"]
    assert [node.action.action_id for node in root_children if node.action] == [
        "prior_favorite",
        "actual_winner",
    ]
    assert legal_action_calls == ["mcts_0000"]
    assert report.status == ReasoningStatus.COMPLETED
    assert report.best_action_path == ["actual_winner"]
    assert report.best_score == -2.0


def test_lats_mcts_budget_one_returns_its_only_expanded_action() -> None:
    actions = [
        ReasoningAction(action_id="a", description="A"),
        ReasoningAction(action_id="b", description="B"),
    ]
    report = LATSAgentSearch(
        config=LATSConfig(max_iterations=1, max_depth=3, branching_factor=2),
        gate=_gate(),
    ).run(
        objective="choose policy",
        legal_actions=lambda node: actions if node.depth == 0 else [],
        transition=lambda _node, action: {"objective": action.description},
        evaluate=lambda _node: -3.0,
    )

    assert len(report.nodes) == 2
    assert report.nodes[1].action is not None
    assert report.best_action_path == [report.nodes[1].action.action_id]
    assert report.best_score == -3.0
    assert report.metrics["root_visits"] == 1


def test_lats_mcts_truncates_menus_transparently_at_branching_factor() -> None:
    actions = [
        ReasoningAction(action_id="a", description="A", prior_score=3.0),
        ReasoningAction(action_id="b", description="B", prior_score=2.0),
        ReasoningAction(action_id="c", description="C", prior_score=1.0),
    ]
    report = LATSAgentSearch(
        config=LATSConfig(max_iterations=2, max_depth=1, branching_factor=2),
        gate=_gate(),
    ).run(
        objective="choose policy",
        legal_actions=lambda node: actions if node.depth == 0 else [],
        transition=lambda _node, action: {"objective": action.description},
        evaluate=lambda node: -1.0 if node.action else 0.0,
    )

    root_children = [node for node in report.nodes if node.parent_id == "mcts_0000"]
    assert [node.action.action_id for node in root_children if node.action] == ["a", "b"]
    assert report.metrics["branching_factor"] == 2
    assert report.metrics["action_menu_count"] == 1
    assert report.metrics["action_menu_truncation_count"] == 1
    assert report.metrics["action_menu_truncations"] == {"mcts_0000": 1}
    assert report.warnings == ["lats_action_menu_truncated"]


def test_lats_mcts_does_not_expand_actions_at_terminal_depth() -> None:
    action_depths: list[int] = []

    def legal_actions(node: ReasoningNode) -> list[ReasoningAction]:
        action_depths.append(node.depth)
        return [ReasoningAction(action_id="step", description="Step")]

    report = LATSAgentSearch(
        config=LATSConfig(max_iterations=4, max_depth=1, branching_factor=1),
        gate=_gate(),
    ).run(
        objective="choose policy",
        legal_actions=legal_actions,
        transition=lambda node, _action: {"objective": f"depth-{node.depth + 1}"},
        evaluate=lambda node: -float(node.depth),
    )

    assert action_depths == [0]
    assert report.metrics["max_depth_reached"] == 1
    assert len(report.nodes) == 2


def test_lats_mcts_empty_action_set_is_cached_and_reports_no_actions() -> None:
    legal_action_calls = 0

    def legal_actions(_node: ReasoningNode) -> list[ReasoningAction]:
        nonlocal legal_action_calls
        legal_action_calls += 1
        return []

    report = LATSAgentSearch(
        config=LATSConfig(max_iterations=3, max_depth=2),
        gate=_gate(),
    ).run(
        objective="choose policy",
        legal_actions=legal_actions,
        transition=lambda _node, action: {"objective": action.description},
        evaluate=lambda _node: -1.0,
    )

    assert report.status == ReasoningStatus.NO_ACTIONS
    assert report.best_action_path == []
    assert report.best_node_id == "mcts_0000"
    assert report.metrics["root_visits"] == 3
    assert report.metrics["action_menu_count"] == 1
    assert legal_action_calls == 1
