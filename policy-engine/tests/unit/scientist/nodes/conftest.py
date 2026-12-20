from __future__ import annotations

import logging
from collections.abc import Iterator

import pytest

from polisyos.core.registry import build_default_registry_bundle
from polisyos.core.run.context import RunContext
from polisyos.scientist.orchestration.engine.context import ExecutionContext
from polisyos.scientist.orchestration.engine.state import ExperimentState
from tests._helpers.artifacts import build_direct_cas_store

cas_store = pytest.fixture(name="cas_store")(build_direct_cas_store)


@pytest.fixture
def registry_bundle_ref(cas_store):
    return build_default_registry_bundle(cas_store).bundle_ref


@pytest.fixture
def execution_context(cas_store, registry_bundle_ref) -> Iterator[ExecutionContext]:
    run = RunContext.start(store=cas_store, registry_bundle=registry_bundle_ref, run_id="R_test")
    context = ExecutionContext(store=cas_store, run=run, logger=logging.getLogger("test.nodes"))
    try:
        yield context
    finally:
        if run._active_lease is not None:
            # An unfinished test context has no observed terminal outcome.
            run.suspend_for_resume()


@pytest.fixture
def minimal_state(registry_bundle_ref) -> ExperimentState:
    return ExperimentState(
        run_id="R_test",
        inputs={"registry_bundle_ref": registry_bundle_ref},
    )


@pytest.fixture
def artifact_ref_factory(cas_store):
    """Return a callable that creates distinct ArtifactRef objects."""
    from polisyos.core.artifacts.store import PutOptions

    counter = 0

    def _make(kind: str = "test.artifact", data: dict | None = None):
        nonlocal counter
        counter += 1
        payload = data or {"seq": counter}
        return cas_store.put_json(payload, PutOptions(kind=kind, media_type="application/json"))

    return _make
