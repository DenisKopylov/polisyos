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
    EntityNameNormalization,
    EntityNameVariant,
    EntityOverrideAuditRecord,
    EntityOverrideEnvelope,
    EntityRecord,
)
from .resolver import WeightedEntityMatchResolver
from .store import EntityMatchStore

__all__ = [
    "AdministrativeChange",
    "EntityMatchBatch",
    "EntityMatchCandidate",
    "EntityMatchEvidence",
    "EntityMatchStore",
    "EntityNameNormalization",
    "EntityNameVariant",
    "EntityOverrideAuditRecord",
    "EntityOverrideEnvelope",
    "EntityRecord",
    "SimulationSource",
    "WeightedEntityMatchResolver",
    "persist_simulation_source",
    "simulation_basis_ref",
]
