# Causal Method Facade

`polisyos.foundry.methods.causal` is the flat public facade for causal catalog
methods.

The facade root declares the export-name tuple without loading catalog
implementations. The private `_exports.py` compatibility module exposes the
same tuple. First attribute access resolves the canonical owner from
`_facade.py`.

The implementation remains under `catalog/causal/`; this package exists so
callers have a documented family home while removed deep legacy paths such as
`polisyos.foundry.methods.causal.synthetic_control` stay unavailable.


The flat facade also exposes selected runtime contracts and helpers for causal
capability construction, transport limitations, distributional effects and
bounds, and identification results. Each name resolves to its existing
`catalog/causal/` owner object. `BootstrapExecutionWork` remains on the stable
`polisyos.foundry.methods` API. These routes add no authority or evidence
semantics.

`validate_aipw_candidate_call_parameters` uses the NumPy runner to resolve
parameters for the canonical AIPW signature and checks the native 95% interval.
It prepares the call only. The caller owns the selected input rows, method
identity, and eligibility to run the candidate.

Private infrastructure helpers `_worker_process.py` and `_source_identity.py` keep bounded worker transport and loaded-source identity checks outside the pure catalog methods. They do not add facade exports.
