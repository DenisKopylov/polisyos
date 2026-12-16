"""Entity-resolution helpers and CAS-backed candidate match persistence."""

from .cohorts import (
    AdministrativeChange,
    SimulationSource,
    persist_simulation_source,
    simulation_basis_ref,
)
from .models import (
    EntityMatchBatch,
    EntityMatchCandidate,
    EntityMatchEvidence,
    EntityOverrideAuditRecord,
    EntityOverrideEnvelope,
    EntityRecord,
)
from .resolver import ProbabilisticEntityResolver
from .store import EntityMatchStore

__all__ = [
    "AdministrativeChange",
    "EntityMatchBatch",
    "EntityMatchCandidate",
    "EntityMatchEvidence",
    "EntityMatchStore",
    "EntityOverrideAuditRecord",
    "EntityOverrideEnvelope",
    "EntityRecord",
    "ProbabilisticEntityResolver",
    "SimulationSource",
    "persist_simulation_source",
    "simulation_basis_ref",
]
