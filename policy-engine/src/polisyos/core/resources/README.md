# Resources (`polisyos.core.resources`)

`polisyos.core.resources` is the supported entrypoint for shared local work reservations and
preallocated output files. Higher layers import these named operations from the package root.
`reservation.py` holds their implementation.

## Public surface

- `subset_count` measures the exact size of a size-bounded combination space.
  `subset_positions` finds one combination by its size-major lexicographic rank.
  Neither operation establishes feasibility, optimality or actual work completed.
- `encode_exact_count` and `decode_exact_count` preserve the integer value through JSON.
  Numbers above the interoperable integer range use canonical lowercase hexadecimal strings.
  The consuming schema must select this representation and enforce its own read limits.

- `WorkResourceProfile` records the owner, work unit, per-unit memory estimate, capacity, and the
  declared sources of those values.
- `available_memory_bytes` reports conservative host-available memory together with the platform
  source used to measure it.
- `ResourceReservationError` reports unknown or exhausted capacity and reservation failures.
- `WorkReservation`, `reserve_work`, and `async_reserve_work` hold capacity for a bounded number of
  work units. The effective count can be lower than requested. The asynchronous context manager
  releases its lease when the context ends, including cancellation. Asynchronous waiters use a
  caller-owned request ID and absolute deadline to keep their FIFO position across process resume.
- `WorkRequestStatus` and `inspect_work_request` expose a read-only view of one durable waiter,
  including whether it is waiting, active, or expired and whether its owner is attached. They do not
  create or extend reservations.
- `ReservedOutputFile` and `reserve_output_file` reserve memory and preallocate a requested output
  file. Closing releases the memory lease and leaves the file in place. `discard()` closes the
  handle and removes the file after a known failed operation.

The reservation registry coordinates cooperating processes on one host through a shared local
directory. It does not coordinate reservations across hosts. A profile records estimates and their
declared sources. It does not prove that the estimate matches real process usage or grant policy
authority.

## Import contract

Use explicit names from the package root, for example

```python
from polisyos.core.resources import WorkResourceProfile, async_reserve_work
```

Keep implementation helpers and platform probes private to the reservation owner. Do not import
them from higher layers through `polisyos.core.resources.reservation`.
