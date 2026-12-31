# Brazil · A target revision can change the verdict even when output is fixed

A review board asks whether a delivery commitment was met. Keep the original annual-law goal, the amended goal and the agency's midyear planning figure separately. The [SIOP field dictionary, pp. 7–8](https://orcamento.dados.gov.br/siopdoc/lib/exe/fetch.php/acesso_publico%3Adados_abertos%3Adicionario_de_dados_affo_2025_final_v22-05-2026.pdf#page=7) distinguishes these fields. It separates current-budget production from production against prior commitments. An amendment and a report of internal replanning need different evidence.

## A directly observable reversal

In the [2025 full-year release](https://orcamento.dados.gov.br/siopdoc/lib/exe/fetch.php/acesso_publico%3Adados_abertos%3Aacompanhamentoorcamentario_2025jandez_20260522_ascii.zip), unit `20118`, action `216H`, locator `0001`, reports 31 against an initial target of 33 and a revised target of 31. The agency planning figure is 33. In unit `14105`, action `219Z`, locator `0029`, four units meet the original two but fall below the revised six. Both respondents describe the budget process as helpful. That answer cannot settle either threshold comparison. It also cannot identify what the programme would have produced under the old budget.

## What was measured

Use the annual ASCII archives linked from the [Ministry's SIOP page](https://orcamento.dados.gov.br/siopdoc/doku.php/acesso_publico%3Adados_abertos/). The [2024 archive](https://orcamento.dados.gov.br/siopdoc/lib/exe/fetch.php/acesso_publico%3Adados_abertos%3Aacompanhamentoorcamentario_2024jandez_20260707_ascii.zip) has 21,297 physical rows and the 2025 archive 21,249. Treat each record as a row, never an independent policy. Show locator and budget plan (PO) levels separately. A locator and its components may describe overlapping production.

Count a hit when reported current-budget output is at least the specified target. Compare two thresholds on one physical row with one output. This diagnostic makes no claim about official grading, causal impact, or whether higher production is socially preferable.

| Year and unit | Comparable rows | Target changed | Newly meets | No longer meets | Different verdict using internal plan vs original / comparable |
|---|---:|---:|---:|---:|---:|
| 2024 locator | 4,093 | 164 | 18 | 22 | 241 / 4,018 |
| 2024 PO | 3,164 | 167 | 19 | 13 | 322 / 3,120 |
| 2025 locator | 4,023 | 210 | 27 | 39 | 224 / 3,993 |
| 2025 PO | 3,537 | 181 | 18 | 32 | 268 / 3,489 |

## Reproduce and challenge

Pipe each original ZIP to `python3 -IB scan.py` from the private `siop` directory. Compare output with `2024.json` or `2025.json`, including input SHA-256, counts and example keys. No raw archive is retained. Keys combine year, reporting level, sphere, budget unit, function, subfunction, programme, action, locator and PO. Translate the two source labels per level explicitly. Quarantine all eight rows of four colliding 2024 keys. Exclude non-collection, PO 0000, missing product or unit, missing or nonpositive original or amended goal, missing or negative output and missing date. Use decimal arithmetic. The final column also requires a positive internal plan. Measurement dates can be in the following year. The file does not establish what an analyst knew on the intervention date.

Scan the structured response files separately. Of 77,847 and 92,103 response lines, use only the matching budget-process question with verified wording. It moves from form 64 item 4 to form 67 item 1. Old item 1 concerned regulatory change. The older response distinguishes yes from no, and the newer one adds direction. Keep ambiguous and absent responses separate. In 2025 the respondents answered no on 32 locator rows and 22 PO rows with a threshold reversal. This is consistent with a changed comparison while delivery itself is unaffected. Neither interpretation of change is causal proof.

## PolicyOS test

Replay a revision through the current assessment and the historical publication. For the same production claim, amendment evidence may change attainment of the amended goal only. Changing a self-report must leave both comparisons unchanged. Remove the legal basis or its effective time and require an explicit limitation on amendment authority, preserving the descriptive pair and the original goal. Change only the unit or the output definition and refuse the numerical pairing. Verify both on reopening, with the original and amended deadlines shown. Keep policy efficacy separate from all three production comparisons. P07, P08, P10, P14 and P37 apply. The product replay remains a proposal.
