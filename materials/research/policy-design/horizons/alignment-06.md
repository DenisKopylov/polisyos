# Keep repeated civil times distinct before a policy cutoff

## Decision

Admit a signed local civil-time event to an authoritative projection only after it has an exact instant. Preserve its local text, IANA zone, resolution basis, and UTC instant. Keep receipt time separate from event validity. If a repeated hour remains unresolved, retain the signed artifact as refused evidence and mark that source window `limited`.

## Confirmed path and nearby work

`common/timestamps.ensure_utc` rejects naive datetimes, and `parse_iso_datetime` returns `None` for naive timestamp text. Fabric’s `data_plane/temporal.ensure_aware_utc` attaches UTC to naive values. `parse_datetime_utc` uses that helper. The live consumer `watermark._rows_with_timestamps` does the same for naive datetime objects before `assign_windows` sorts and groups events. These parser contracts differ at a consequential boundary. Neither represents a local timestamp with a separate IANA name.

`InstitutionalEvidenceEvent` carries aware `issued_at`, `received_at`, and `effective_at` fields. `_reconcile` orders source members by receipt time, while `_active_events` compares `effective_at` with request `as_of`. `confirmatory_feedback._candidate` reopens the intake and requires matching `as_of` and `known_at`. Its integration test records a correction received at tick 28 but effective at tick 5. The new snapshot applies it while a fresh read of the earlier snapshot stays unchanged. This event-versus-knowledge bridge is implemented and consumer-tested.

The local-time slice is `absent/unallocated`. The event contract has no zone or fold witness, and matching tests omit transitions. Prior `horizons/feasible-06.md` and `interactions/appeal-05.md` already separate legal `as_of`, `known_at`, late receipt, issue, and effect times. `interactions/continuity-01.md` keeps obligation states distinct. None resolves a repeated local hour. No civil-time or fold case appears in `followup.md`. The synthesis says late facts should preserve the old read and review only affected current claims.

## Standards and two designs

RFC 3339 requires an offset for a full timestamp. RFC 9557 adds an IANA zone annotation and defines handling for offset-zone conflicts. Python’s `ZoneInfo` maps `fold=0` and `fold=1` to the two occurrences in a repeated interval. PEP 495 defines gap behavior, where neither fold value makes a nonexistent local time real. CPython 3.14’s `ZoneInfo.fromutc` derives the fold, and `test_folds_and_gaps` checks offsets around transitions. IANA notes that zone rules can change. [RFC 3339 §5.6](https://www.rfc-editor.org/rfc/rfc3339.html#section-5.6), [RFC 9557 §3.4](https://www.rfc-editor.org/rfc/rfc9557.html#section-3.4), [Python 3.14 `zoneinfo`](https://docs.python.org/3.14/library/zoneinfo.html), [PEP 495](https://peps.python.org/pep-0495/#summary-of-rules-at-a-transition), [CPython 3.14 `ZoneInfo.fromutc`](https://github.com/python/cpython/blob/v3.14.0/Lib/zoneinfo/_zoneinfo.py#L106), [CPython 3.14 `test_folds_and_gaps`](https://github.com/python/cpython/blob/v3.14.0/Lib/test/test_zoneinfo/test_zoneinfo.py#L291), [IANA tzdb 2024b theory](https://data.iana.org/time-zones/tzdb-2024b/theory.html#scope-of-the-tz-database).

- **Offset-only input** requires an RFC 3339 timestamp with an explicit offset at the source boundary. Reuse the existing aware datetime and UTC normalization path. It is the narrowest intake rule and gives a unique instant. It leaves the source responsible for resolving local law and cannot verify that its offset agrees with the claimed jurisdiction.
- **A civil-time witness** adds the original wall time, IANA zone, source offset or explicit fold, and PolicyOS's pinned zone-data version beside the existing institutional event. Check for zero, one, or multiple candidates. Verify an offset against the named zone, then reuse `ensure_utc` for ordering and replay. Route a gap, unresolved fold, unavailable zone-data revision, or mismatch through the existing refusal and `limited` coverage path. Preserve the signed source artifact for review.

Keep the resolver’s data version with each result. Exact as-issued replay uses that version and stored offset. A current review records its selected current version as a new input and leaves the old read immutable. If old zone data is unavailable, a source-signed offset still fixes the instant, while historical zone-to-offset validation is `not_established`.

For a legal local cutoff, prefer the witness at `InstitutionalEventIntake.effective_at`. Keep `received_at` and `known_at` as instants. The institution signs the local value and disambiguator and owns its legal meaning. PolicyOS validates and replays the mapping without choosing which repeated occurrence the statute means. Include the resolution basis in intake readback and audit evidence. A new dashboard is `surface_out_of_scope` until a reviewer workflow needs it.

## Distinguishing case and falsifier

Use the documented Los Angeles fall-back date, 2020-11-01. Suppose the signed legal cutoff is the first `01:30-07:00`, or `08:30Z`. Replay two synthetic variants with separate signatures in separate fresh runs. Hold institutional identity, source, scope, sequence, instrument, `issued_at`, `received_at`, source cut, and `known_at` fixed. Each signature covers its own event bytes; only the `effective_at` offset changes. `01:15-07:00` resolves to `08:15Z` and is effective by the cutoff. `01:15-08:00` resolves to `09:15Z` and is after it. The `02:15-08:00` event at `10:15Z` is the unambiguous control. Naive `01:15` plus `America/Los_Angeles` has two possible instants. The spring-gap time `2020-03-08 02:30` must be refused. An unsupported zone or unavailable tzdb revision leaves the claim limited. [Python 3.14 `zoneinfo`](https://docs.python.org/3.14/library/zoneinfo.html), [PEP 495](https://peps.python.org/pep-0495/#summary-of-rules-at-a-transition).

Receipt coverage must remain identical. Only effective-event membership may change. Falsify the proposal if the current producer and `confirmatory_feedback` consumer already preserve both outcomes under replay from signed, versioned zone and fold evidence. No product experiment or test was run.

## Pattern pass

`P08` covers time-role separation, `P07` rule-versioned replay, and `P10` semantic adequacy. The proposed slice remains `semantic_test_missing` until a test exercises both fold instants, the gap refusal, the unambiguous control, and a late receipt through the actual consumer.
