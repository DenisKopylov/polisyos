# Source Quality Calibration

Related references: [Deep research evidence](deep-research-evidence.md), [Continuous governance](continuous-governance.md), [Claim Ledger](claim-ledger.md).

Owner: `@scientist-owners`
Source of truth: `src/polisyos/scientist/evidence/source_quality.py`, `src/polisyos/runtime/http/services/control/nl_pipeline.py`, and `tests/unit/scientist/evidence/test_source_quality.py`.
Source pin: `codex/docs-refresh-e02-20261014` at `bafca83bff9ff49eef1466bc491a8420b5cd1dbb`.
Evidence level: implementation and test sources inspected at this pin; tests not executed. The runtime use below is the HTTP NL path, not proof of integration in every Scientist workflow.

Source quality calibration turns raw `SourceMetadata` into a decision-facing
`SourceQualityAssessment`. The assessment is deterministic and auditable, but
the composite score is explicitly advisory until an empirical calibration set
is accepted. Publication gates must use the lifecycle fields, not the numeric
score alone.

## Score Status

`score_source_quality(...)` emits component scores for authority, freshness,
primary-source posture, anti-SEO risk, and duplicate status. Every signal
includes `score_calibration:advisory_v1` in its reasons. The advisory composite
uses transparent fixed weights:

| Component | Weight |
| --- | ---: |
| Authority | 0.32 |
| Freshness | 0.22 |
| Primary-source status | 0.22 |
| Anti-SEO posture | 0.16 |
| Independent evidence | 0.08 |

These values are decision-support signals, not truth estimates. A high score
cannot override stale, review, or withdrawn lifecycle states.

## Source Classes

`classify_source_class(...)` maps source metadata into TTL and authority classes:

| Class | Examples |
| --- | --- |
| `primary` | government, law, statute, regulation, official, `.gov` |
| `academic` | academic, journal, working paper, `.edu` |
| `institutional` | recognized multilateral or nonprofit/institutional domains |
| `news` | news, press, media |
| `web` | general web sources |

Duplicates are not independent evidence. A source with
`duplicate_of_source_id` may remain publishable only if no stale/review/withdraw
state applies, but it receives no independent-evidence credit.

## Freshness TTL

Freshness is calibrated by claim family and source class:

| Claim family | Primary | Academic | Institutional | News | Web |
| --- | ---: | ---: | ---: | ---: | ---: |
| recommendation | 730 | 1095 | 365 | 90 | 180 |
| empirical | 730 | 1095 | 365 | 90 | 180 |
| numerical | 365 | 730 | 180 | 30 | 90 |
| causal | 730 | 1825 | 365 | 60 | 90 |
| normative | 3650 | 1825 | 1095 | 90 | 180 |
| forecast | 180 | 365 | 90 | 30 | 45 |
| distributional | 365 | 1095 | 180 | 60 | 90 |
| implementation | 365 | 365 | 180 | 60 | 90 |
| caveat | 365 | 730 | 180 | 90 | 180 |

Unknown claim families use conservative defaults by source class:
`primary=365`, `academic=730`, `institutional=180`, `news=60`, `web=90`.

Claim-family aliases are normalized before TTL lookup so the source-quality
layer matches claim-support semantics: `factual`/`fact` map to `empirical`,
`legal`/`statutory` map to `normative`, and `welfare`/cost-benefit claims use
the causal TTL calibration.

## Runtime Report

`build_source_quality_report(...)` now produces the deterministic
`policyos.scientist.source_quality_report.v3` artifact. Existing v2 reports
remain unchanged and do not require a migration. The report records:

- `score_calibration = advisory`
- one `SourceQualityAssessment` per normalized source
- `independence_status = dependent` only for a declared duplicate or a duplicate
  recomputed from exact selected source refs in a reopened SourceCollection;
  all other sources remain `not_established`
- an optional `source_origin_reconciliation` projection with the selected
  SourceCollection ref, exact member and transport witness refs, raw digest,
  matching report source IDs, and the reader's reason code
- fail issues when stale, review, withdrawn, unavailable, or conflicted sources
  are not publishable, plus warning issues when source lineage is unavailable
  or only partly maps to the report sources

The source-origin projection records lineage only. The fixture collection still
carries `external_source_rights = not_established` and
`production_currentness = not_established`. A shared raw origin can explain a
duplicate relationship, but the projection never establishes independence,
publication authority, or rights. URLs, connector labels, and equal text cannot
join sources. An exact collection read reopens source artifacts and transport
witnesses before producing group evidence.

The HTTP NL report consumer accepts an explicitly selected JSON
`source_collection_ref` from the retrieval trace and stores the collection ref
as a manifest input. The current trace producer does not yet emit this field,
so existing runs keep lineage at `not_established` until an upstream selected
collection is actually bound.

The policy grounding matrix folds non-pass source-quality reports into final
policy quality status. This prevents withdrawn primary sources from remaining
publishable even when structural data/method/norm refs are present.

## Invalidation Mapping

`source_invalidation_state(...)` maps source events to decision states:

| Source invalidation | Decision state | Publication posture |
| --- | --- | --- |
| `none` | `publishable` | publishable if no other blocker applies |
| `stale` | `stale` | not publishable until refreshed or reviewed |
| `unavailable` | `review` | human/reissue review required |
| `contradicted` | `review` | human/reissue review required |
| `superseded` | `review` | human/reissue review required |
| `withdrawn` | `withdraw` | not publishable |

Withdrawn primary sources cannot remain publishable. The assessment records
`withdrawn_primary_source_blocks_publication` and sets `publishable=False`.
Continuous governance still owns explicit artifact withdrawal records; source
quality only declares that the source posture is no longer publishable.

## Conflict Behavior

Source conflicts are handled independently from freshness:

| Conflict level | Decision state |
| --- | --- |
| `none` | unchanged |
| `minor` | publishable advisory reason |
| `material` | `review` |
| `blocking` | `review` |

The most restrictive state wins across freshness, invalidation, and conflict.
For example, a fresh source with a material conflict enters `review`, while a
withdrawn source remains `withdraw` even if it is otherwise recent and
authoritative.

## Verification

```bash
uv run pytest tests/unit/scientist/evidence/test_source_quality.py -q
```
