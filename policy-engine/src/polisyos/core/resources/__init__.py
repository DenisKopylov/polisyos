"""Shared work reservations, exact counts and bounded subset selection."""

from polisyos.core.contracts.resource_policy import ModelStateResourceLimits, ResolvedLimit
from polisyos.core.resources.counts import decode_exact_count, encode_exact_count
from polisyos.core.resources.reservation import (
    ReservedOutputFile,
    ResourceReservationError,
    WorkRequestStatus,
    WorkReservation,
    WorkResourceProfile,
    async_reserve_work,
    available_memory_bytes,
    inspect_work_request,
    reserve_output_file,
    reserve_work,
)
from polisyos.core.resources.subset_counts import subset_count, subset_positions

__all__ = [
    "ModelStateResourceLimits",
    "ReservedOutputFile",
    "ResolvedLimit",
    "ResourceReservationError",
    "WorkRequestStatus",
    "WorkReservation",
    "WorkResourceProfile",
    "async_reserve_work",
    "available_memory_bytes",
    "decode_exact_count",
    "encode_exact_count",
    "inspect_work_request",
    "reserve_output_file",
    "reserve_work",
    "subset_count",
    "subset_positions",
]
