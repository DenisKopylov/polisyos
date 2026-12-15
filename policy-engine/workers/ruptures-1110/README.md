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

Signals contain at most 100,000 finite JSON numbers. The supported model names are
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
`versions`, and `breakpoints`. The digest binds the exact input bytes. `versions` maps
each locked non-project distribution name to its installed metadata version; each
version must equal its lock row. `breakpoints` contains backend segment ends except the
terminal signal length.

This is a bounded candidate computation. It does not admit source provenance, persist
artifacts, choose a method, validate causal assumptions, or assert scientific or
governance authority. The bridge must validate and consume the result before it can
affect PolicyOS lifecycle state. The profile does not claim support for Python 3.14,
other ruptures releases, signals above the stated bound, extra model families, or
native platform installations outside the separately installed environment.
