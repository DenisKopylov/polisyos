"""
Async Chain Executor — parallel execution of independent DAG levels.

``AsyncChainExecutor`` parallelises method chains by executing all nodes
within the same topological *level* concurrently via ``asyncio.gather``.
Nodes at different levels are still executed sequentially (level k must
complete before level k+1 starts) because nodes in higher levels may
consume outputs produced by nodes in lower levels.

Design
------
- Each node is dispatched in a thread pool via ``asyncio.to_thread`` so
  that CPU-bound ``pure_step`` calls don't block the event loop.
- An optional *per-node timeout* is enforced via ``asyncio.timeout``
  (Python 3.11+).  Set ``timeout_per_node=None`` (default) to disable.
- Errors in individual nodes are collected and re-raised as an
  ``AsyncChainExecutionError`` that aggregates all failures.
- State is merged level-by-level: each node's ``output`` dict is shallow-
  merged into a shared mutable state dict so that subsequent nodes can
  read upstream results.

Usage
-----
::

    import asyncio
    from polisyos.foundry.methods.backends.async_chain_executor import AsyncChainExecutor

    executor = AsyncChainExecutor()
    result = asyncio.run(
        executor.execute(chain, initial_state=state, params_map={})
    )
    print(result.total_wall_time_ms)

Thread safety
-------------
``AsyncChainExecutor`` itself is stateless and can be reused across calls.
The shared *state dict* is only mutated between levels, never within a
level, so no additional locking is needed.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

from polisyos.foundry.methods._internal.executable_identity import _signature_matches
from polisyos.foundry.methods._internal.logging import get_foundry_logger
from polisyos.foundry.methods.backends.adapters import adapt_state
from polisyos.foundry.methods.backends.chain_executor import (
    ChainExecutionResult,
    MethodDispatchTiming,
    _build_level_parallel_reproducibility_contract,
    _build_node_param_payload,
    _validate_compiled_execution_plan,
)
from polisyos.foundry.methods.backends.dispatch import MethodDispatcher
from polisyos.foundry.methods.backends.protocol import MethodResult
from polisyos.foundry.methods.components.io import (
    _validate_materialized_input_slots,
    materialize_method_input,
    validate_value_for_slot,
)
from polisyos.foundry.methods.exceptions import MethodContractError
from polisyos.foundry.methods.selection.registry import MethodRegistry, get_registry

_log = get_foundry_logger("foundry.backends.async_chain")

__all__ = [
    "AsyncChainExecutionError",
    "AsyncChainExecutor",
    "AsyncNodeError",
]


# ---------------------------------------------------------------------------
# Exceptions
# ---------------------------------------------------------------------------


@dataclass
class AsyncNodeError:
    """Details of a single node failure during async execution."""

    node_id: UUID
    method_fqn: str
    error: BaseException

    def __str__(self) -> str:
        return f"[{self.method_fqn}] {type(self.error).__name__}: {self.error}"


@dataclass(frozen=True, slots=True)
class _LevelExecution:
    """Collect successes, failures, and timings from one executed level."""

    results: tuple[tuple[UUID, MethodResult], ...]
    errors: tuple[AsyncNodeError, ...]
    dispatch_timings: tuple[tuple[UUID, MethodDispatchTiming], ...]


@dataclass(frozen=True, slots=True)
class _NodeDispatchOutcome:
    """One async node call with its exact dispatcher interval."""

    node_id: UUID
    result: MethodResult | None
    error: Exception | None
    timing: MethodDispatchTiming


class AsyncChainExecutionError(Exception):
    """
    Raised when one or more nodes in an async chain fail.

    All node errors are collected so that callers can diagnose multiple
    failures in a single run rather than stopping at the first error.  When
    execution stops after a level has both successes and failures,
    ``partial_result`` contains only the completed results.  The exception
    remains terminal; the partial result is not a successful chain result.
    """

    def __init__(
        self,
        node_errors: list[AsyncNodeError],
        *,
        partial_result: ChainExecutionResult | None = None,
        failed_level_index: int | None = None,
        blocked_node_ids: tuple[UUID, ...] = (),
    ) -> None:
        msgs = "\n  ".join(str(e) for e in node_errors)
        super().__init__(f"{len(node_errors)} node(s) failed:\n  {msgs}")
        self.node_errors = list(node_errors)
        self.partial_result = partial_result
        self.failed_level_index = failed_level_index
        self.blocked_node_ids = blocked_node_ids


# ---------------------------------------------------------------------------
# AsyncChainExecutor
# ---------------------------------------------------------------------------


class AsyncChainExecutor:
    """
    Executes a ``CompiledMethodChain`` with level-wise parallelism.

    Parameters
    ----------
    dispatcher:
        Optional ``MethodDispatcher`` to use.  Defaults to the global singleton.
    registry:
        Optional ``MethodRegistry`` to use.  Defaults to ``get_registry()``.
    """

    def __init__(
        self,
        dispatcher: MethodDispatcher | None = None,
        registry: MethodRegistry | None = None,
    ) -> None:
        self._dispatcher = dispatcher
        self._registry = registry

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    async def execute(
        self,
        chain: Any,  # CompiledMethodChain — avoid circular import
        initial_state: Any,
        params_map: Mapping[UUID, Mapping[str, Any]] | None = None,
        *,
        fx_rate_provider: Any | None = None,
        timeout_per_node: float | None = None,
        seed: int = 0,
        node_seeds: Mapping[UUID, int] | None = None,
        initial_state_by_node: Mapping[UUID, Any] | None = None,
    ) -> ChainExecutionResult:
        """
        Execute *chain* with level-wise parallelism.

        Parameters
        ----------
        chain:
            A ``CompiledMethodChain`` produced by ``MethodComposer.build()``.
        initial_state:
            Initial state dict passed to the first level.
        params_map:
            Mapping from node UUID to parameter dict.  Nodes not in the
            map receive an empty parameter dict.
        timeout_per_node:
            Per-node wall-clock timeout in seconds.  ``None`` = no timeout.
        seed:
            Random seed threaded through for reproducibility.

        Returns
        -------
        ChainExecutionResult
            Aggregated results including final state and per-node timing.

        Raises
        ------
        AsyncChainExecutionError
            If any node raises an exception.  The exception retains the
            completed ``ChainExecutionResult`` in ``partial_result`` while
            preserving the terminal failure and exact ``node_errors``.
        """
        reg = self._registry if self._registry is not None else get_registry()
        _validate_compiled_execution_plan(chain, registry=reg)
        disp = self._dispatcher or MethodDispatcher.get_instance()
        params_map = params_map or {}

        # Get parallel levels from the DAG
        levels: list[list[UUID]] = chain.dag.compute_parallel_levels()
        total_nodes = sum(len(lvl) for lvl in levels)

        _log.info("chain_start", total_levels=len(levels), total_nodes=total_nodes)
        chain_t0 = time.perf_counter()

        state: Any = dict(initial_state) if isinstance(initial_state, dict) else initial_state
        all_node_results: list[tuple[UUID, MethodResult]] = []
        all_dispatch_timings: dict[UUID, MethodDispatchTiming] = {}
        node_slot_outputs: dict[UUID, dict[str, Any]] = {}

        for level_idx, level in enumerate(levels):
            _log.debug("chain_level_start", level_idx=level_idx, level_size=len(level))
            level_t0 = time.perf_counter()

            level_execution = await self._execute_level(
                level=level,
                chain=chain,
                state=state,
                params_map=params_map,
                slot_outputs=node_slot_outputs,
                fx_rate_provider=fx_rate_provider,
                timeout_per_node=timeout_per_node,
                registry=reg,
                dispatcher=disp,
                seed=seed,
                node_seeds=node_seeds,
                initial_state_by_node=initial_state_by_node,
            )
            state = self._merge_level_results(
                level_results=level_execution.results,
                state=state,
                node_slot_outputs=node_slot_outputs,
                all_node_results=all_node_results,
            )
            all_dispatch_timings.update(dict(level_execution.dispatch_timings))

            if level_execution.errors:
                partial_result = ChainExecutionResult(
                    final_state=state,
                    node_results=tuple(all_node_results),
                    reproducibility_contract=_build_level_parallel_reproducibility_contract(
                        levels,
                        all_node_results,
                    ),
                    warnings=tuple(getattr(chain, "warnings", ())),
                    validation_context=getattr(chain, "validation_context", None),
                    node_dispatch_timings=dict(all_dispatch_timings),
                )
                blocked_node_ids = tuple(
                    node_id
                    for remaining_level in levels[level_idx + 1 :]
                    for node_id in remaining_level
                )
                raise AsyncChainExecutionError(
                    list(level_execution.errors),
                    partial_result=partial_result,
                    failed_level_index=level_idx,
                    blocked_node_ids=blocked_node_ids,
                )

            level_elapsed_ms = (time.perf_counter() - level_t0) * 1000
            _log.debug(
                "chain_level_complete",
                level_idx=level_idx,
                level_size=len(level),
                elapsed_ms=round(level_elapsed_ms, 2),
            )

        chain_elapsed_ms = (time.perf_counter() - chain_t0) * 1000
        _log.info(
            "chain_complete",
            total_levels=len(levels),
            total_nodes=len(all_node_results),
            total_wall_time_ms=round(chain_elapsed_ms, 2),
        )

        return ChainExecutionResult(
            final_state=state,
            node_results=tuple(all_node_results),
            reproducibility_contract=_build_level_parallel_reproducibility_contract(
                levels,
                all_node_results,
            ),
            warnings=tuple(getattr(chain, "warnings", ())),
            validation_context=getattr(chain, "validation_context", None),
            node_dispatch_timings=dict(all_dispatch_timings),
        )

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    async def _execute_level(
        self,
        level: list[UUID],
        chain: Any,
        state: Any,
        params_map: Mapping[UUID, Mapping[str, Any]],
        slot_outputs: Mapping[UUID, Mapping[str, Any]],
        fx_rate_provider: Any | None,
        timeout_per_node: float | None,
        registry: MethodRegistry,
        dispatcher: MethodDispatcher,
        seed: int,
        node_seeds: Mapping[UUID, int] | None = None,
        initial_state_by_node: Mapping[UUID, Any] | None = None,
    ) -> _LevelExecution:
        """Execute all nodes in *level* concurrently."""

        async def _dispatch_with_timing(node_id: UUID) -> _NodeDispatchOutcome:
            started_at = datetime.now(UTC)
            started = time.perf_counter()
            try:
                result = await self._dispatch_node(
                    node_id=node_id,
                    chain=chain,
                    state=state if not isinstance(state, dict) else dict(state),
                    fallback_state=(
                        state
                        if initial_state_by_node is None
                        else initial_state_by_node.get(node_id, state)
                    ),
                    params=dict(params_map.get(node_id, {})),
                    slot_outputs=slot_outputs,
                    fx_rate_provider=fx_rate_provider,
                    timeout=timeout_per_node,
                    registry=registry,
                    dispatcher=dispatcher,
                    seed=(seed if node_seeds is None else node_seeds.get(node_id, seed)),
                )
            except Exception as error:
                completed_at = datetime.now(UTC)
                elapsed_ms = max((time.perf_counter() - started) * 1000.0, 0.0)
                return _NodeDispatchOutcome(
                    node_id=node_id,
                    result=None,
                    error=error,
                    timing=MethodDispatchTiming(started_at, completed_at, elapsed_ms),
                )
            completed_at = datetime.now(UTC)
            elapsed_ms = max((time.perf_counter() - started) * 1000.0, 0.0)
            return _NodeDispatchOutcome(
                node_id=node_id,
                result=result,
                error=None,
                timing=MethodDispatchTiming(started_at, completed_at, elapsed_ms),
            )

        tasks = [_dispatch_with_timing(node_id) for node_id in level]
        raw_results = await asyncio.gather(*tasks, return_exceptions=True)
        node_errors: list[AsyncNodeError] = []
        level_results: list[tuple[UUID, MethodResult]] = []
        dispatch_timings: list[tuple[UUID, MethodDispatchTiming]] = []

        for node_id, raw in zip(level, raw_results, strict=True):
            if isinstance(raw, BaseException):
                if not isinstance(raw, Exception):
                    raise raw
                node = chain.get_node(node_id)
                node_errors.append(
                    AsyncNodeError(node_id=node_id, method_fqn=node.method_fqn, error=raw)
                )
                continue
            if not isinstance(raw, _NodeDispatchOutcome) or raw.node_id != node_id:
                raise RuntimeError("async_chain_dispatch_outcome_identity_mismatch")
            dispatch_timings.append((node_id, raw.timing))
            if raw.error is not None:
                node = chain.get_node(node_id)
                node_errors.append(
                    AsyncNodeError(node_id=node_id, method_fqn=node.method_fqn, error=raw.error)
                )
            elif raw.result is not None:
                level_results.append((node_id, raw.result))
            else:
                raise RuntimeError("async_chain_dispatch_outcome_missing_result")

        return _LevelExecution(
            results=tuple(level_results),
            errors=tuple(node_errors),
            dispatch_timings=tuple(dispatch_timings),
        )

    @staticmethod
    def _merge_level_results(
        *,
        level_results: tuple[tuple[UUID, MethodResult], ...],
        state: Any,
        node_slot_outputs: dict[UUID, dict[str, Any]],
        all_node_results: list[tuple[UUID, MethodResult]],
    ) -> Any:
        """Merge completed results while leaving failed nodes unrepresented."""
        for node_id, result in level_results:
            all_node_results.append((node_id, result))
            node_slot_outputs[node_id] = dict(result.slot_outputs)
            if isinstance(result.output, dict):
                if isinstance(state, dict):
                    state.update(result.output)
                else:
                    state = dict(result.output)
            else:
                state = result.output
        return state

    async def _dispatch_node(
        self,
        node_id: UUID,
        chain: Any,
        state: Any,
        fallback_state: Any,
        params: dict[str, Any],
        slot_outputs: Mapping[UUID, Mapping[str, Any]],
        fx_rate_provider: Any | None,
        timeout: float | None,
        registry: MethodRegistry,
        dispatcher: MethodDispatcher,
        seed: int,
    ) -> MethodResult:
        """Dispatch a single node asynchronously."""
        import polisyos.foundry.methods.backends.chain_executor as chain_exec

        node = chain.get_node(node_id)
        method_class = registry.get(node.method_fqn)
        chain_exec._validate_node_implementation(chain, node_id, method_class)
        signature = chain.get_signature(node_id)
        if not _signature_matches(method_class, signature):
            raise MethodContractError(
                signature.fqn, "Selected method signature differs from the compiled chain"
            )

        # Reuse the sequential static -> dynamic -> override payload contract.
        node_params = _build_node_param_payload(node, {node_id: params})

        bound_inputs: dict[str, Any] = {}
        for binding in chain.get_bindings_for_target(node_id):
            source_node_id = binding.source_node_id
            if source_node_id is None:
                raise MethodContractError(
                    signature.fqn,
                    f"binding for target slot '{binding.target_slot}' is missing source_node_id",
                )
            source_outputs = slot_outputs.get(source_node_id)
            if source_outputs is None:
                raise MethodContractError(
                    signature.fqn,
                    (
                        f"binding source node {source_node_id} for target slot "
                        f"'{binding.target_slot}' has not produced slot outputs"
                    ),
                )
            if binding.source_slot not in source_outputs:
                raise MethodContractError(
                    signature.fqn,
                    (
                        f"source slot '{binding.source_slot}' was not produced by "
                        f"{binding.source_method}"
                    ),
                )

            source_value = source_outputs[binding.source_slot]
            source_backend = chain.get_signature(source_node_id).backend
            if source_backend is not signature.backend:
                source_value = adapt_state(
                    source_value,
                    source_backend=source_backend,
                    target_backend=signature.backend,
                )
            source_value = chain_exec._apply_binding_adapters(
                source_value,
                binding=binding,
                target_backend=signature.backend,
                fx_rate_provider=fx_rate_provider,
                context=state,
            )

            target_slot = signature.get_input_slot(binding.target_slot)
            if target_slot is None:
                raise MethodContractError(
                    signature.fqn,
                    f"target slot '{binding.target_slot}' is not declared by method",
                )
            validate_value_for_slot(
                target_slot,
                source_value,
                method_fqn=signature.fqn,
                label="input",
            )
            bound_inputs[binding.target_slot] = source_value

        materialized_state = materialize_method_input(
            method_class=method_class,
            signature=signature,
            bound_inputs=bound_inputs,
            fallback_state=fallback_state,
        )
        _validate_materialized_input_slots(
            signature=signature, materialized_state=materialized_state
        )

        async def _run() -> MethodResult:
            return await asyncio.to_thread(
                dispatcher.dispatch,
                method_class=method_class,
                signature=signature,
                state=materialized_state,
                params=node_params,
                seed=seed,
            )

        if timeout is not None:
            async with asyncio.timeout(timeout):
                return await _run()
        return await _run()
