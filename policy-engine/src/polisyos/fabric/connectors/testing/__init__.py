"""
Connector Testing Infrastructure -- Phase 2.10.

Public API for the shared test harness that gives connector developers
automatic protocol compliance, schema validation, resilience verification,
and consumer-contract checking without boilerplate.
"""

from __future__ import annotations

import importlib
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from polisyos.fabric.connectors.testing.conformance import (
        ConformanceIssue,
        ConformanceReport,
        ConnectorConformanceHarnessV2,
        validate_source_conformance_v2,
    )
    from polisyos.fabric.connectors.testing.contracts import (
        ContractViolation,
        assert_schema_compliance,
    )
    from polisyos.fabric.connectors.testing.fixtures import (
        FaultInjector,
        FaultProfile,
        FaultSequence,
        SimulatedHTTPError,
    )
    from polisyos.fabric.connectors.testing.harness import ConnectorTestHarness

from polisyos.fabric.connectors.testing.simulator import (
    APISimulator,
    MissingFixtureError,
    SimulatorFixture,
    SimulatorMode,
)

__all__ = [
    # Simulator -- record / replay / synthetic API mocking
    "APISimulator",
    "ConformanceIssue",
    "ConformanceReport",
    "ConnectorConformanceHarnessV2",
    # Harness -- the primary entry-point for connector developers
    "ConnectorTestHarness",
    "ContractViolation",
    # Fault injection -- chaos testing for resilience verification
    "FaultInjector",
    "FaultProfile",
    "FaultSequence",
    "MissingFixtureError",
    "SimulatedHTTPError",
    "SimulatorFixture",
    "SimulatorMode",
    # Contract verification
    "assert_schema_compliance",
    "validate_source_conformance_v2",
]

# A captured session is also read by the offline migration profile, which
# has no test runner. Load the test harness only when its exports are used.
_TEST_EXPORTS = {
    "ConformanceIssue": "polisyos.fabric.connectors.testing.conformance",
    "ConformanceReport": "polisyos.fabric.connectors.testing.conformance",
    "ConnectorConformanceHarnessV2": "polisyos.fabric.connectors.testing.conformance",
    "validate_source_conformance_v2": "polisyos.fabric.connectors.testing.conformance",
    "ContractViolation": "polisyos.fabric.connectors.testing.contracts",
    "assert_schema_compliance": "polisyos.fabric.connectors.testing.contracts",
    "FaultInjector": "polisyos.fabric.connectors.testing.fixtures",
    "FaultProfile": "polisyos.fabric.connectors.testing.fixtures",
    "FaultSequence": "polisyos.fabric.connectors.testing.fixtures",
    "SimulatedHTTPError": "polisyos.fabric.connectors.testing.fixtures",
    "ConnectorTestHarness": "polisyos.fabric.connectors.testing.harness",
}


def __getattr__(name: str) -> object:
    """Resolve the existing test-only facade without importing it during replay."""
    module_name = _TEST_EXPORTS.get(name)
    if module_name is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    value = getattr(importlib.import_module(module_name), name)
    globals()[name] = value
    return value


def __dir__() -> list[str]:
    """Include the deferred test exports for interactive callers."""
    return sorted(set(globals()) | set(__all__))
