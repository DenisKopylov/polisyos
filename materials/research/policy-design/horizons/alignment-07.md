# Legally Selected Rounding Stage Can Flip an Exact Money Threshold

## Finding and boundary

A legal rule can select where an exact amount becomes payable money: per item or line, after aggregation, or only for display. That stage can change a threshold while currency and pre-rounded Decimal values stay fixed. The witness remains in GBP and exact decimal arithmetic, separate from partition-00’s binary64 reduction and case 02’s affine quantity conversion.

In *Koninklijke Ahold* (C-484/06), the Court found the then-applicable EU VAT directives set no particular rounding method and left method and rules to Member State legal systems within EU principles. *Wetherspoon* (C-302/07) likewise found no EU-wide rounding stage and left it to Member State law. Wetherspoon’s requested down-rounding was disputed, not generally authorized by the judgment. Both are 2008 VAT-context rulings. [Ahold, C-484/06](https://eur-lex.europa.eu/legal-content/EN/TXT/PDF/?uri=celex%3A62006CJ0484) · [Wetherspoon, C-302/07](https://eur-lex.europa.eu/legal-content/EN/TXT/HTML/?uri=CELEX%3A62007CJ0302)

HMRC VAT Notice 700 (published 17 December 2014; updated 25 November 2026), §§17.5–17.6, distinguishes invoice traders from retailers. Its invoice-trader concession applies only where VAT charged to customers matches VAT paid to HMRC. It allows total invoice VAT to be rounded down to a penny; line calculations may consistently round down to 0.1p or to the nearest 1p/0.5p, with the final invoice total optionally rounded down. The retailer paragraph says not to round the VAT figure down. Applicability turns on trader status and transaction facts. [HMRC VAT Notice 700](https://www.gov.uk/guidance/vat-guide-notice-700) · [HMRC VATREC12010](https://www.gov.uk/hmrc-internal-manuals/vat-trader-records/vatrec12010)

## Witness and controls

**Bounded Notice 700 example.** Under the invoice-trader concession, take two GBP lines taxed at 20%, each with net value £0.0245. Exact VAT is £0.0049 per line (0.49p), or £0.0098 in total. With the allowed nearest-0.5p line method, each line becomes £0.005 and the invoice total is £0.010. With exact aggregation followed by rounding the total down to a penny, payable VAT is £0.00. The constructed predicate `VAT payable ≥ £0.01` flips. This is an operational discriminator; it asserts no statutory minimum and is not tax advice.

**Stage-only synthetic pair.** Hold both exact line VAT amounts at £0.0049 and hold the rounding quantum, direction, and tie rule fixed at nearest penny, half-up. Per-line rounding yields £0.00 + £0.00 = £0.00; aggregate first gives £0.0098, which rounds to £0.01. The same one-penny predicate flips with stage alone. This abstract rule is separate from the Notice 700 application above.

**Unchanged control.** At two lines of £0.0250 net each, exact line VAT is £0.0050. Nearest-half-penny per-line and aggregate-then-penny routes both yield £0.01. If invoice-trader eligibility, effective rule, or source binding is missing or mixed, neither route can be inferred; return `not_established`. Display rounding can format a decided result but cannot silently select its legal calculation stage.

## Existing owners and reuse

Observed in this checkout: `scientist/policy_design/_period_capacity.py` aggregates validated `MoneyValue` amounts with exact Decimal arithmetic and compares `load > capacity`; `objectives.py` consumes the result as a hard feasibility constraint. The budget-cap path also sums and compares exact Decimals against currency/year-matched caps. Float ratios feed a secondary score/display channel. These paths constrain amount, unit, year, and missing capacity, but do not round operands or bind a legal per-line/aggregate stage. The period-capacity route receives declared amounts and is not a VAT engine.

`LegalThresholdStatement` and `resolve_rule_threshold` are the closest legal owner. They bind reviewer/source references, jurisdiction, domain, population, valid dates, operator, exact values, and unit, then verify the resolved row against the reviewed statement. The inspected statement has no rounding-stage field, and evaluation accepts a float candidate. A stage-aware bridge from reviewed rule basis to an exact money consumer is not established in this route (`bridge_missing`). Foundry’s generic `_materialize_state` path can apply `round` using `Decimal.quantize` with six digits by default, or NumPy/JAX for arrays. Its selected semantic-binding path rejects `round` and admits only identity or a fixed unit scale. Neither path carries a legal-stage contract.

Smallest reuse if a real scoped rule needs it: extend the existing reviewed legal basis with stage, method/quantum, jurisdiction/regime, effective time, and knowledge cutoff, then pass that resolved basis into the existing exact consumer. Keep display formatting outside the legal comparison; do not build a general rounding service without a real consumer.

At pinned Odoo commit `30e383bf93e4c76a90ef55fa80d4a8e71ecc1e66`, `_get_tax_details` names `round_per_line` and `round_globally`. A matching two-line test expects different tax totals (4.86 versus 4.89); the invoice test converts documents to invoices before asserting totals. This is an explicit-scope and consumer-test pattern, not legal authority or an exact-Decimal precedent. [Odoo function](https://github.com/odoo/odoo/blob/30e383bf93e4c76a90ef55fa80d4a8e71ecc1e66/addons/account/models/account_tax.py) · [Odoo tests](https://github.com/odoo/odoo/blob/30e383bf93e4c76a90ef55fa80d4a8e71ecc1e66/addons/account/tests/test_taxes_tax_totals_summary.py)

Adjacent work: `interactions/vintage-02.md` covers statutory CPI indexation and threshold vintages; `interactions/vintage-06.md` covers customs currency conversion; `horizons/make-05.md` separates display rounding in an exact benefit cutoff. `synthesis.md` and `followup.md` do not establish a line-versus-aggregate stage consumer.

## Pattern pass and discriminator

Relevant IDs are P04/P05 (status and scoped authority), P07/P08 (rule replay and distinct valid/knowledge times), P10 (semantic adequacy), P32 (resolve-bind-verify), P37 (predicate provenance), and P38 (stage property versus a `digits` proxy). A future negative test should send the Notice example, synthetic pair, unchanged control, and a removed/mixed basis through the actual consumer. The decisive stage predicate must be independently reviewed/resolved, not consumer asserted.

Disconfirming evidence would be an existing consumer that binds stage and rejects missing/mixed scope, or an applicability ruling excluding these facts. No local experiment or test was run; the arithmetic is constructed and cited sources were read. PolicyOS can carry and compute candidate scoped evidence; HMRC and courts determine and interpret tax rules.
