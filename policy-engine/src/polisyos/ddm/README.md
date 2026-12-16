<a id="polisyosddm"></a>

# Monitoring data drift, metric degradation and model readiness (DDM)

- Last updated: 2026-12-16

`polisyos.ddm` defines evidence contracts for data drift, metric degradation,
model readiness, incidents, shifts, calibration, and root-cause evidence. It
supports bounded replay checks. The default monitor has no admitted production
observation source and therefore does not claim live production monitoring.

See the [source admission rules](calibration/observations.py) and
[admission tests](../../../tests/unit/ddm/test_observation_source_admission.py)
for the conditions under which an observation can enter a replay.

Schema IDs, YAML contract IDs, and policy IDs that still contain `ddm_15_7`
are compatibility identifiers, not Python package names. DDM behavior tests
live under `tests/unit/ddm`.

## Example

```python
from polisyos.ddm import DriftAndDegradationMonitor

monitor = DriftAndDegradationMonitor()
```

## Entry Points

- `DriftAndDegradationMonitor`
- `DDMWindowResult`
- `PerformanceDegradationEvent`
- `ShiftDetectedEvent`
- `ShiftRiskEvent`
- `IncidentPayload`
- `ModelRegistryReadinessRecord`
- `RegistryGateDecision`

## Source-bound observation replay

`calibration/observations.py` resolves a configured finite replay source and
recomputes its whole trigger/event/budget basis independently of consumer lists.
Its strict source identity, report digest and explicit observation window remain
separate from effective checking time. `[]` alone is a consumer assertion; it
cannot establish observed emptiness. Serialized registry digests do not restore
checker authority. Rebinding resolves the configured source again, and retained
private evidence detects changed or unavailable source bytes before consumption.

Finite replay proves only a bounded software protocol. Its current candidate
validity never grants production promotion. The default monitor has no admitted
production observation source and therefore fails closed. Production integration
still needs the actual source owner, its selected stream/window, delivery and
coverage basis, and currentness evidence; this module does not invent them.

## Calibration input and holdout

Run `python -m polisyos.ddm.calibration.calibrate` with the selected
`--statistic-csv` and declared calibration and holdout periods. The normal
CSV columns are `statistic`, `stream_id`, `observation_id`, and `observed_at`.
Timestamps include a time zone. The report binds the input bytes and rows
selected into each start-inclusive, end-exclusive period. A missing or
unresolved holdout keeps the research threshold and reports the false-positive
measurement as unavailable.

The default method is `raw_empirical_quantile`. Selecting
`--calibration-method moving_block_bootstrap_quantile` binds the actual
resampling plan to the CSV coordinates, block length and seed. Finite inputs
carry unqualified provenance. Their numeric diagnostics cannot establish the
stationarity, independence or current production coverage required for an
empirical production certificate.
Saved reports without input provenance stay readable. Their method names
remain historical labels. Update consumers before writing the new profile.
