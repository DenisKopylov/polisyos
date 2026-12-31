"""Reproduce the N6 fallback using two available cycles and controlled ports."""
import asyncio
from polisyos.runtime.quality.generation_cycle import GenerationCycleController
from tests._helpers.controlled_candidate_profile import _StableShadowGrounding, _budget, _problem
from tests.unit.runtime.quality.test_generation_cycle import _CounterexampleAwareGenerator, _ReadyValuePort

generator = _CounterexampleAwareGenerator()
controller = GenerationCycleController(
    generation_port=generator, grounding_port=_StableShadowGrounding(),
    value_port=_ReadyValuePort(), authority_scope="production",
)
run = asyncio.run(controller.run(_problem("bounded_frontier_stop"), budget_state=_budget(), max_cycles=2))
(cycle,) = run.cycles
assert len(generator.problems) == 1
observed = cycle.terminal_kind, cycle.voi_decision.scheduler_action, cycle.voi_decision.next_action
print("STOP", observed, run.promotion_port.status, len(run.promotion_port.receipts))
assert observed == ("frontier_stable", "advance", "stop")
assert run.promotion_port.status == "not_promoted" and run.promotion_port.receipts == ()
