from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from contextvars import copy_context
from typing import Any

import pytest

from polisyos.scientist.methods.search.adapters import LegacySearchServiceAdapter
from polisyos.scientist.methods.search.contracts import (
    EvaluationBundle,
    GenerationNotice,
    GenerationTransition,
)
from polisyos.scientist.methods.search.controller import SearchConfig, SearchController
from polisyos.scientist.methods.search.frontier import materialize_candidate_proposal
from polisyos.scientist.methods.search.funnel.orchestrator import FunnelOrchestrator
from polisyos.scientist.methods.search.objective import (
    CompositeObjective,
    GDPGrowthObjective,
    OptimizationDirection,
    RawMetricObjective,
)
from polisyos.scientist.methods.search.sentinels import (
    SENTINEL_METADATA_KEY,
    SentinelCandidate,
    SentinelInjector,
    SentinelKind,
    SentinelSet,
    _capture_sentinel_dispatch,
    _restore_sentinel_cadence,
    _sentinel_cadence_state,
    _sentinel_wrapped_source,
    _SentinelCadenceState,
)
from polisyos.scientist.methods.search.stopping import MaxIterations


def test_sentinel_injector_batch_cadence_is_deterministic() -> None:
    sentinel_set = SentinelSet(
        set_id="s1",
        suite_id="bench",
        sentinels=[
            SentinelCandidate(
                sentinel_id="sentinel-a",
                kind=SentinelKind.CALIBRATION,
                candidate={"semantic": {"interventions": [], "objectives": []}},
            ),
            SentinelCandidate(
                sentinel_id="sentinel-b",
                kind=SentinelKind.REGRESSION,
                candidate={"semantic": {"interventions": [], "objectives": []}},
            ),
        ],
        injection_rate=2,
    )
    injector = SentinelInjector(sentinel_set)
    batch = injector.inject_batch(
        [{"candidate": 1}, {"candidate": 2}, {"candidate": 3}, {"candidate": 4}, {"candidate": 5}]
    )

    sentinel_ids = [
        item[SENTINEL_METADATA_KEY]["sentinel_id"]
        for item in batch
        if SENTINEL_METADATA_KEY in item
    ]
    assert sentinel_ids == ["sentinel-a", "sentinel-b"]


def _controls() -> SentinelSet:
    return SentinelSet(
        set_id="known-controls",
        suite_id="bench",
        sentinels=[
            SentinelCandidate(
                sentinel_id=identity,
                kind=SentinelKind.REGRESSION,
                candidate={"x": score},
            )
            for identity, score in [("control-a", 98), ("control-b", 99)]
        ],
        injection_rate=1,
    )


def test_sentinel_wrapper_forwards_only_supported_warm_start_and_context() -> None:
    class ContextualSource(_SentinelSequence):
        def set_search_run_context(self, context):
            self.context = context

        def warm_start_for_context(self, evaluations, *, context):
            assert context is self.context
            self.warm = evaluations

    class LegacySource(_SentinelSequence):
        def warm_start(self, evaluations):
            self.warm = evaluations

    context = {"goal": {"metric": "budget_deficit"}}
    history = [{"selected_source": "retained"}]
    contextual = ContextualSource([{"x": 7}])
    legacy = LegacySource([{"x": 7}])
    for source in (contextual, legacy):
        wrapper = SentinelInjector(_controls()).wrap_candidate_generator(source)
        wrapper.set_search_run_context(context)
        wrapper.warm_start_for_context(history, context=context)
        assert source.warm is history
        assert _sentinel_wrapped_source(wrapper) is source
    assert contextual.context is context

    unsupported = SentinelInjector(_controls()).wrap_candidate_generator(_SentinelSequence([]))
    with pytest.raises(TypeError, match="does not accept warm-start"):
        unsupported.warm_start_for_context(history, context=context)
    nested = SentinelInjector(_controls()).wrap_candidate_generator(unsupported)
    assert _sentinel_wrapped_source(nested) is None
    with pytest.raises(ValueError, match="search_sentinel_single_source_required"):
        with _capture_sentinel_dispatch(nested, single_source_call=True):
            pytest.fail("nested wrapper opened a source scope")


def test_sentinel_wrapper_restarts_exact_idle_cadence_after_generation_notice() -> None:
    transient = GenerationNotice(
        GenerationTransition.TRANSIENT_EMPTY, "source temporarily empty", retry_after_seconds=0.01
    )

    class TransientSource(_SentinelSequence):
        def generate(self, *args):
            if self.calls == 1:
                self.calls += 1
                raise transient
            return super().generate(*args)

    source = TransientSource([{}, {"x": 7}, {"x": 8}])
    controls = _controls()
    wrapper = SentinelInjector(controls).wrap_candidate_generator(source)
    with _capture_sentinel_dispatch(wrapper, single_source_call=True) as dispatch:
        assert dispatch is not None
        initial = _sentinel_cadence_state(wrapper)
        assert wrapper.generate_batch([], None, {}, 4) == []
        with pytest.raises(GenerationNotice) as raised:
            wrapper.generate_batch([], None, {}, 4)
        assert raised.value is transient
        assert _sentinel_cadence_state(wrapper) == initial

        [ordinary] = wrapper.generate_batch([], None, {}, 4)
        assert ordinary == {"x": 7}
        with pytest.raises(ValueError, match="search_sentinel_dispatch_mismatch"):
            dispatch.consume({"x": 700})
        with pytest.raises(ValueError, match="search_sentinel_checkpoint_dispatch_not_idle"):
            _sentinel_cadence_state(wrapper)
        with pytest.raises(ValueError, match="search_sentinel_dispatch_not_consumed"):
            wrapper.generate_batch([], None, {}, 4)
        assert source.calls == 3
        assert dispatch.consume(ordinary) is False
        [first] = wrapper.generate_batch([], None, {}, 4)
        assert first[SENTINEL_METADATA_KEY]["sentinel_id"] == "control-a"
        assert dispatch.consume(first) is True
        [ordinary] = wrapper.generate_batch([], None, {}, 4)
        assert ordinary == {"x": 8}
        assert dispatch.consume(ordinary) is False
        retained = _SentinelCadenceState.model_validate_json(
            _sentinel_cadence_state(wrapper).model_dump_json()
        )
    assert retained.cursor == 1 and retained.sentinel_due and retained.regulars_since_last == 0

    changed = controls.model_copy(deep=True)
    changed.sentinels[1].candidate["x"] = 100
    foreign = SentinelInjector(changed).wrap_candidate_generator(_SentinelSequence([]))
    with _capture_sentinel_dispatch(foreign, single_source_call=True):
        with pytest.raises(ValueError, match="search_sentinel_checkpoint_set_mismatch"):
            _restore_sentinel_cadence(foreign, retained)

    next_source = _SentinelSequence([{"x": 9}])
    fresh = SentinelInjector(controls.model_copy(deep=True)).wrap_candidate_generator(next_source)
    with _capture_sentinel_dispatch(fresh, single_source_call=True) as fresh_dispatch:
        assert fresh_dispatch is not None
        _restore_sentinel_cadence(fresh, retained)
        with pytest.raises(ValueError, match="search_sentinel_checkpoint_target_not_pristine"):
            _restore_sentinel_cadence(fresh, retained)
        [second] = fresh.generate_batch([], None, {}, 4)
        assert second[SENTINEL_METADATA_KEY]["sentinel_id"] == "control-b"
        assert fresh_dispatch.consume(second) is True and next_source.calls == 0
        [ordinary] = fresh.generate_batch([], None, {}, 4)
        assert ordinary == {"x": 9} and next_source.calls == 1
        assert fresh_dispatch.consume(ordinary) is False


def test_terminal_notice_keeps_partial_rows_without_issuing_a_sentinel() -> None:
    controls = _controls()
    control = SentinelInjector(controls).inject_batch([{"x": 7}])[-1]
    notice = GenerationNotice(
        GenerationTransition.EXHAUSTED, "no more candidates", candidates=(control,)
    )

    class TerminalSource(_SentinelSequence):
        def generate_batch(self, *_args):
            raise notice

    wrapper = SentinelInjector(controls).wrap_batch_generator(TerminalSource([]))
    with _capture_sentinel_dispatch(wrapper) as dispatch:
        assert dispatch is not None
        with pytest.raises(GenerationNotice) as raised:
            wrapper.generate_batch([], None, {}, 3)
        assert raised.value is notice
        assert not dispatch.idle
        assert dispatch.consume(control) is False
        assert dispatch.idle


@pytest.mark.parametrize(
    "transition", [GenerationTransition.EXHAUSTED, GenerationTransition.ATTEMPT_LIMIT]
)
def test_synthesized_batch_keeps_successes_before_terminal_notice(transition) -> None:
    notice = GenerationNotice(transition, "source finished", candidates=({"x": 8},))

    class TerminalSource(_SentinelSequence):
        def generate(self, *args):
            if self.calls:
                raise notice
            return super().generate(*args)

    wrapper = SentinelInjector(_controls()).wrap_batch_generator(TerminalSource([{"x": 7}]))
    with _capture_sentinel_dispatch(wrapper) as dispatch:
        assert dispatch is not None
        with pytest.raises(GenerationNotice) as raised:
            wrapper.generate_batch([], None, {}, 3)
        assert raised.value.transition is transition and raised.value.reason == notice.reason
        assert raised.value.candidates == ({"x": 7}, {"x": 8})
        for ordinary in raised.value.candidates:
            assert not dispatch.idle and dispatch.consume(ordinary) is False
        assert dispatch.idle


def test_sentinel_owner_rejects_nested_alias_and_revokes_copied_context() -> None:
    injector = SentinelInjector(_controls())
    source = _SentinelSequence([{"x": 7}])
    wrapper = injector.wrap_candidate_generator(source)
    alias = injector.wrap_candidate_generator(_SentinelSequence([]))
    with _capture_sentinel_dispatch(wrapper, single_source_call=True) as dispatch:
        assert dispatch is not None
        stale = copy_context()
        [ordinary] = wrapper.generate_batch([], None, {}, 4)
        for other in (wrapper, alias):
            with pytest.raises(ValueError, match="search_sentinel_dispatch_owner_active"):
                with _capture_sentinel_dispatch(other, single_source_call=True):
                    pytest.fail("an injector already has a live owner")
        with pytest.raises(ValueError, match="search_sentinel_dispatch_owner_active"):
            alias.generate([], None, {})
        with pytest.raises(ValueError, match="search_sentinel_dispatch_owner_active"):
            injector.inject_batch([{"x": 100}])
        with ThreadPoolExecutor(max_workers=1) as workers:
            attempted = workers.submit(stale.run, wrapper.generate, [], None, {})
            with pytest.raises(ValueError, match="search_sentinel_dispatch_owner_active"):
                attempted.result(timeout=2)
        assert dispatch.consume(ordinary) is False
        assert _sentinel_cadence_state(wrapper).cursor == 0
    with pytest.raises(ValueError, match="search_sentinel_dispatch_scope_closed"):
        dispatch.consume(ordinary)
    with pytest.raises(ValueError, match="search_sentinel_dispatch_scope_closed"):
        stale.run(_sentinel_cadence_state, wrapper)
    with _capture_sentinel_dispatch(wrapper, single_source_call=True) as replacement:
        assert replacement is not None
        with pytest.raises(ValueError, match="search_sentinel_dispatch_scope_closed"):
            stale.run(wrapper.generate, [], None, {})
        [control] = wrapper.generate_batch([], None, {}, 4)
        assert control[SENTINEL_METADATA_KEY]["sentinel_id"] == "control-a"
        assert replacement.consume(control) is True and source.calls == 1


def test_orchestrator_submit_extracts_sentinel_metadata() -> None:
    sentinel_set = SentinelSet(
        set_id="s1",
        suite_id="bench",
        sentinels=[
            SentinelCandidate(
                sentinel_id="sentinel-a",
                kind=SentinelKind.CALIBRATION,
                candidate={"semantic": {"interventions": [], "objectives": []}},
            )
        ],
        injection_rate=1,
    )
    injector = SentinelInjector(sentinel_set)
    injected = injector.inject_batch([{"candidate": 1}])
    sentinel_candidate = injected[-1]

    ticket = FunnelOrchestrator([]).submit(sentinel_candidate, {})
    assert ticket.context["is_sentinel"] is True
    assert ticket.context["sentinel_id"] == "sentinel-a"


def test_search_controller_excludes_sentinels_from_history() -> None:
    sentinel_set = SentinelSet(
        set_id="s1",
        suite_id="bench",
        sentinels=[
            SentinelCandidate(
                sentinel_id="sentinel-a",
                kind=SentinelKind.CALIBRATION,
                candidate={
                    "x": 99,
                    "semantic": {
                        "interventions": [{"type": "sentinel"}],
                        "objectives": [{"name": "gdp"}],
                    },
                },
            )
        ],
        injection_rate=1,
    )

    class Generator:
        def __init__(self):
            self._value = 0

        def generate(self, history, current_best, context):
            self._value += 1
            return {
                "x": float(self._value),
                "semantic": {
                    "interventions": [{"type": "tax_reform"}],
                    "objectives": [{"name": "gdp"}],
                },
            }

    wrapped = SentinelInjector(sentinel_set).wrap_candidate_generator(Generator())

    controller = SearchController(
        config=SearchConfig(
            stopping=MaxIterations(3),
            objective=CompositeObjective([GDPGrowthObjective()]),
        ),
        candidate_generator=wrapped,
        stage_a_evaluator=lambda candidate, context: (0.0, True),
        stage_b_evaluator=lambda candidate, context: {
            "simulation_results": {"gdp_change": candidate.get("x", 0.0)},
            "feedback": {"verdict": "APPROVE"},
        },
    )

    result = controller.run({"user_request": "sentinel exclusion"})
    assert len(result.history) == 3
    assert result.telemetry["sentinel_evaluations"] == 1
    assert result.telemetry["training_evaluations"] == 0
    assert result.telemetry["history_size"] == 3
    assert result.telemetry["new_evaluations"] == 3
    assert result.telemetry["evaluation_count"] == 4
    assert result.telemetry["scientific_evaluations"] == 3


class _SentinelSequence:
    def __init__(self, candidates: list[dict[str, Any]]) -> None:
        self.candidates = iter(candidates)
        self.calls = 0

    def generate(self, *_args: object) -> dict[str, Any]:
        self.calls += 1
        return next(self.candidates)


def _evaluate_candidate_cost(candidate: dict[str, Any], _context: dict[str, Any]) -> dict[str, Any]:
    """Return a generic synthetic measurement for search-lifecycle tests."""
    return {
        "simulation_results": {
            "candidate_cost": candidate["x"],
            "metric_units": {"candidate_cost": "candidate-cost-unit"},
        },
        "feedback": {"verdict": "APPROVE"},
    }


@pytest.mark.parametrize("split", [False, True], ids=["full", "split"])
def test_rejected_sentinel_does_not_reduce_the_scientific_stage_b_base(split: bool) -> None:
    source = _SentinelSequence(
        [
            {"candidate_id": "sentinel-pass", "x": -100, "__sentinel__": {"sentinel_id": "pass"}},
            {
                "candidate_id": "sentinel-reject",
                "x": -99,
                "__sentinel__": {"sentinel_id": "reject"},
            },
            {"candidate_id": "ordinary", "x": 7},
        ]
    )
    evaluated: list[str] = []

    def stage_a(candidate: dict[str, Any], _context: dict[str, Any]) -> tuple[float, bool]:
        return 0.0, candidate["candidate_id"] != "sentinel-reject"

    def stage_b(candidate: dict[str, Any], context: dict[str, Any]) -> dict[str, Any]:
        evaluated.append(candidate["candidate_id"])
        return _evaluate_candidate_cost(candidate, context)

    controller = SearchController(
        SearchConfig(
            MaxIterations(1),
            CompositeObjective(
                [
                    RawMetricObjective(
                        "candidate_cost",
                        direction=OptimizationDirection.MINIMIZE,
                        expected_unit="candidate-cost-unit",
                    )
                ]
            ),
        ),
        source,
        stage_a_evaluator=stage_a,
        stage_b_evaluator=stage_b,
    )
    if split:
        service = LegacySearchServiceAdapter(controller)
        for _ in range(3):
            (proposal,) = service.ask(None, None, {})
            candidate = materialize_candidate_proposal(proposal)
            _, passed = stage_a(candidate, {})
            service.tell(
                proposal.candidate_id,
                EvaluationBundle(
                    objective_value=candidate["x"] if passed else None,
                    is_promising=passed,
                    stage_a_passed=passed,
                    stage_b_result=stage_b(candidate, {}) if passed else None,
                ),
            )
        result = service.snapshot()
    else:
        result = controller.run({})

    assert evaluated == ["sentinel-pass", "ordinary"]
    assert result.stage_a_evaluations == 3 and result.stage_b_evaluations == 2
    assert result.telemetry["sentinel_evaluations"] == 2
    assert result.telemetry["scientific_evaluations"] == 1
    assert result.telemetry["sentinel_stage_b_evaluations"] == 1
    assert result.telemetry["work_attempts"]["evaluation"]["completed"] == 3
    assert result.iterations_completed == 1 and result.best_objective == 7.0
    assert [item.candidate["candidate_id"] for item in result.history] == ["ordinary"]


@pytest.mark.parametrize("split", [False, True], ids=["full", "split"])
def test_sentinel_only_search_uses_finite_shared_evaluation_attempt_limit(split: bool) -> None:
    source = _SentinelSequence(
        [
            {"candidate_id": f"control-{i}", "x": -1, "__sentinel__": {"sentinel_id": f"s-{i}"}}
            for i in range(10)
        ]
    )
    evaluated: list[str] = []

    def stage_b(candidate: dict[str, Any], context: dict[str, Any]) -> dict[str, Any]:
        evaluated.append(candidate["candidate_id"])
        return _evaluate_candidate_cost(candidate, context)

    controller = SearchController(
        SearchConfig(
            MaxIterations(20),
            CompositeObjective(
                [
                    RawMetricObjective(
                        "candidate_cost",
                        direction=OptimizationDirection.MINIMIZE,
                        expected_unit="candidate-cost-unit",
                    )
                ]
            ),
            max_iterations_hard_limit=1,
            max_evaluation_attempts=3,
        ),
        source,
        stage_a_evaluator=lambda *_: (0.0, True),
        stage_b_evaluator=stage_b,
    )
    if split:
        service = LegacySearchServiceAdapter(controller)
        for _ in range(3):
            (proposal,) = service.ask(None, None, {})
            candidate = materialize_candidate_proposal(proposal)
            service.tell(
                proposal.candidate_id,
                EvaluationBundle(
                    objective_value=-1,
                    is_promising=True,
                    stage_b_result=stage_b(candidate, {}),
                ),
            )
        assert service.ask(None, None, {}) == []
        result = service.snapshot()
    else:
        result = controller.run({})

    assert source.calls == 3 and evaluated == ["control-0", "control-1", "control-2"]
    assert result.stopping_reason == "search_evaluation_attempt_limit_reached"
    assert result.history == [] and result.best_candidate is None
    assert result.iterations_completed == result.telemetry["scientific_evaluations"] == 0
    assert result.telemetry["evaluation_count"] == result.telemetry["sentinel_evaluations"] == 3
    assert result.telemetry["work_attempts"]["evaluation"]["started"] == 3
