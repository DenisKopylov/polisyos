# England · Paired appeals can share a date and have opposite outcomes

For a policy claim about the consequences of a decision, identify the exact case and the actor whose decision is at issue. Reuse an admitted fact from a shared hearing if its scope reaches both cases. Resolve the outcome of each separately.

The [Planning Inspectorate data notes](https://www.gov.uk/government/publications/planning-inspectorate-appeals-database/appeals-data-data-notes-and-guidance) give one column two meanings. For delegated cases the date denotes the inspector's decision. For Secretary of State cases it records transmission of a report to the minister. The field alone cannot date the minister's decision. The [publication notes](https://www.gov.uk/government/publications/planning-inspectorate-appeals-database) identify several reasons for missing values, including facts recorded on a lead case. The [statistical quality report](https://assets.publishing.service.gov.uk/media/6a69b83016bc92f51e1a42b3/Annex_B_Planning_Inspectorate_Stats_Release_July_2026_BQR.pdf#page=7) describes a change in the way events for linked cases are counted.

## Two independent within-file checks

| Filter, applied in order | [Current file](https://assets.publishing.service.gov.uk/media/6afc62401ac98ad124e088e3/Casework_Database_-_2611.xlsx) | [Older file](https://assets.publishing.service.gov.uk/media/6afc625245d3e23832284443/Older_Casework_Data_-_2611.xlsx) |
|---|---:|---:|
| Unique keyed records | 91,426 | 95,403 |
| Marked child | 7,021 | 8,025 |
| Pointer resolves to a lead in that file | 6,981 | 7,965 |
| Both delegated, same calendar date, same populated type and procedure | 3,664 | 4,947 |
| Both have one of two labels, Allowed or Dismissed | 1,089 | 2,675 |
| Opposite labels | 187 | 385 |
| Of those, lead allowed and child dismissed | 87 | 193 |
| Of those, lead dismissed and child allowed | 100 | 192 |
| Distinct leads in binary comparison | 858 | 1,366 |
| Leads with at least one opposite child | 162 | 257 |

Exclude 141 current rows with neither a case number nor case type but populated cells in the first 19 columns. Of 40 current children without a valid lead, seven lack a pointer, two have unresolved targets and 31 point to other statuses. The 60 older exclusions include 33 unresolved targets and 27 other statuses. The older identifiers are valid only within that release. No cross-release linkage was attempted.

The comparison holds reporting role, procedure, date and type fixed. Many other differences can matter to a decision. The results disprove automatic copying of outcomes. They cannot show mistaken rulings, differential treatment or a change in quality. A large linked group contributes more than one pair. Counts by distinct lead expose that weighting choice. Neither file measures all submitted appeals or the backlog.

## Reuse and acceptance

Reuse the group relation to find candidate supporting documents. Preserve subject, authority, edition and event kind when attaching a shared observation to each claim. A missing local outcome stays unresolved even when the group is complete for another purpose. The institution retains ownership of its decisions.

Proposed replay with one allowed and one dismissed case. Reverse row order, remove one outcome and keep the common event. The intact case and count of events stay unchanged. Withdraw the common evidence and require both dependent reasons to reopen while preserving each ruling. Switch authority to a ministerial report with no ruling and require the decision date to remain unknown. Compare the bundle view with a fresh per-case read. P02, P05, P08, P14 and P35 apply.

Pipe each original workbook to `.venv/bin/python -IB ../materials/research/policy-design/pins/scan.py` from the product root. Compare archive hash and strict counters in `current-strict.json` and `old-strict.json`. Only aggregates are retained. Use strict counters for child comparisons. The raw pointer audit includes non-child rows and placeholders.
