# `ruptures==1.1.10` worker profile

This isolated profile uses Python 3.12 because `ruptures==1.1.10` excludes Python 3.14.
It is not an importable PolicyOS package. The profile declares only the direct
`ruptures==1.1.10` requirement; its adjacent `uv.lock` pins the complete environment.
Install or refresh it with `uv sync --project workers/ruptures-1110 --python 3.12 --frozen`.
The application remains on its Python 3.14 lock.

The owning bridge selects the profile through the server-owned absolute
`POLISYOS_RUPTURES_WORKER_PYTHON` interpreter path and launches the fixed
`workers/ruptures-1110/worker.py` script with `python -I -B`. No path, code, executable,
or configuration is accepted from the request. The bridge independently binds the
worker source, lock, request and response and owns its timeout and consumer checks.

## Request

The worker reads one UTF-8 JSON value from stdin, at most 8 MiB. The top-level object
must contain exactly:

```json
{
  "schema": "polisyos.ruptures.request.v1",
  "operation": "pelt",
  "signal": [0.0, 1.0],
  "model": "l2",
  "min_size": 2,
  "penalty": 1.0,
  "breaks": 0
}
```

The built-in operator presets are `ruptures-1110.rows-100k.v1` (default) and
`ruptures-1110.rows-200k.v1`. The same trusted `POLISYOS_RUPTURES_RESOURCE_PROFILE`
setting can contain a strict JSON object to select other row and memory capacities:

```json
{
  "schema": "polisyos.ruptures.resource-profile.v2",
  "max_rows": 100003,
  "rbf_max_rows": 3200,
  "max_working_set_bytes": 402653184
}
```

The operator value cannot set request/response bytes or runtime; those remain fixed
at 8 MiB and 60 seconds. The adapter validates whole-input response, linear-memory,
and quadratic `rbf` estimates against the configured memory ceiling and current
available memory before launch. `rbf` materializes a dense pairwise kernel matrix,
so it has its own row ceiling. The request has no profile field. The adapter derives
a stable content identity from the validated typed values and fixed v2 limits, then
injects only that canonical profile into the sanitized child environment. The
worker independently validates the schema, types, memory estimates, fixed limits,
and derived identity, then echoes the full profile in its response. Unknown fields,
malformed controls, identity mismatches, and over-budget inputs fail closed. These
are admission ceilings, not OS-enforced process memory limits.

The supported model names are
`ar`, `l1`, `l2`, `normal`, and `rbf`; the signal is one-dimensional. `min_size` is an
integer of at least 2. `penalty` is finite and greater than zero. `breaks` is a
non-negative integer bounded by the signal length and `min_size` for Binseg.

`probe` requires the fixed empty signal, `l2`, `min_size=2`, `penalty=1.0`, and
`breaks=0`; it imports NumPy and the real ruptures backend. `pelt` fits the supplied
signal and predicts with `penalty`, requiring `breaks=0`. `binseg` fits the signal and
predicts with `breaks`, requiring the unused `penalty=1.0` default.

Duplicate keys, unknown keys or operations, non-finite values, invalid controls, a
missing lock distribution, or an installed version mismatch fail with a nonzero exit
and bounded stderr text. Failures write no success response to stdout.

## Response and limits

Success writes exactly one JSON object with `schema`, `request_sha256`, `python`,
`versions`, `breakpoints`, the complete negotiated `resource_profile`, and
`active_max_rows` for the selected cost model. The digest binds the exact input bytes.
`versions` maps each locked non-project distribution name to its installed metadata
version; each version must equal its lock row. `breakpoints` contains backend segment
ends except the terminal signal length.

This is a bounded candidate computation. It does not admit source provenance, persist
artifacts, choose a method, validate causal assumptions, or assert scientific or
governance authority. The bridge must validate and consume the result before it can
affect PolicyOS lifecycle state. The profile does not claim support for Python 3.14,
other ruptures releases, signals above the selected model-specific bound, extra model
families, or native platform installations outside the separately installed environment.
