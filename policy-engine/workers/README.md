# External worker profiles

This root contains separately packaged worker implementations selected through explicit
runtime configuration. A worker is an execution dependency, not an importable PolicyOS
product API; its own lock, protocol and source binding define its runtime boundary.

[`dowhy-014/README.md`](dowhy-014/README.md) documents the isolated DoWhy profile,
supported operations and limits. A worker response remains candidate computation until
the owning PolicyOS path validates and consumes it.

[`ruptures-1110/README.md`](ruptures-1110/README.md) documents the fixed Python 3.12
profile for `ruptures==1.1.10`.
The application stays on Python 3.14; the separate profile handles the library's
`<3.14` runtime marker without changing the application lock. The profile is not a
PolicyOS package and imports no product modules. The coordinator owns its generated
`uv.lock` and environment.

Launch `worker.py` with that profile's Python as `python -I -B worker.py`. It reads one
UTF-8 JSON request from stdin, bounded to 8 MiB and 100,000 signal points, and writes
one JSON response to stdout. Duplicate keys, unknown fields or operations, non-finite
numbers, and version mismatches fail with a nonzero exit and bounded stderr text. The
only operations are `probe`, `pelt`, and `binseg`; `probe` has fixed empty-signal `l2`
parameters, PELT uses `penalty`, and Binseg uses `breaks`. Models are limited to the
one-dimensional `ar`, `l1`, `l2`, `normal`, and `rbf` names. The response records the
exact request-byte SHA-256, interpreter version, installed versions for every locked
non-project distribution, and breakpoints without the terminal signal endpoint.

The result is candidate computation only. This worker does not validate source
provenance, persist artifacts, select methods, or assert scientific or governance
authority. The parent bridge owns source/lock verification, timeout, request binding,
consumer validation, and lifecycle effects; a successful worker response alone proves
none of those capabilities.
