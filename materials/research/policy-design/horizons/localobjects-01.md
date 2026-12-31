# Plan-mark identity decides which road measure is in scope

## Decision

Should PolicyOS accept a road intervention from a coloured line by appearance, or require a binding to the right adopted plan family, printed sheet, legend and legal schedule row? Springwell Solar Farm Order 2026 Schedule 8 Part 4 names a 55 metre B1191 segment, starting 550 metres from B1188 at PTR01 and running generally north-east to PTR02. It incorporates the green mark on sheet 5 of the Traffic Regulations Plans and specifies 30 mph. [Schedule 8 Part 4](https://www.legislation.gov.uk/uksi/2026/419/schedule/8/part/4)

The map reference is load-bearing. Schedule 13 lists plans for certification under Article 41. It names Traffic Regulations Plans `EN010149/APP/2.6`, revision 1, November 2024, and Streets, Rights of Way and Access Plans `EN010149/APP/2.4.3`, revision 3, June 2025. The PINS plan PDFs cited below are published copies; I did not compare them with post-order certified copies. [Schedule 13](https://www.legislation.gov.uk/uksi/2026/419/schedule/13/data.html) · [Article 41](https://www.legislation.gov.uk/uksi/2026/419/article/41)

## Confirmed evidence and conflict

The PINS published 2.6 plan’s PDF page 8 is printed “Sheet 5 of 15”. Its title block identifies 2.6, revision 01, November 2024. The sheet’s legend maps green to permanent speed limit change and its map shows the B1191 segment with PTR01 and PTR02. [Traffic Regulations Plans, sheet 5](https://nsip-documents.planninginspectorate.gov.uk/published-documents/EN010149-000151-2.6%20Traffic%20Regulations%20Plans.pdf#page=8)

The PINS-published 2.4.3 plan copy also has a sheet 5 around B1191 and B1188. There green dashed lines mean proposed public rights of way, and the plan note directs traffic regulation information to the Traffic Regulations Plan. Its sheet 5 drawing revision is 02, January 2025, within the document-level revision schedule. [Streets, Rights of Way and Access Plans, sheet 5](https://nsip-documents.planninginspectorate.gov.uk/published-documents/EN010149-000534-2.4.3%20Streets%2C%20Rights%20of%20Way%20and%20Access%20Plans.pdf#page=8)

This is a source-selection conflict, not evidence of two contradictory speed orders. “Sheet 5” or “green line” alone cannot identify the intervention. A point 600 metres from B1188 along the named stretch is within the 55 metre schedule span. A point 610 metres along it lies beyond this row. Schedule 8’s plan reference locates the DCO-authorized measure. Article 17 separately governs its exercise by the undertaker, requires notice before exercise, and says a provision is made by written instrument to have effect as a traffic order. The sources inspected here do not establish a later exercise instrument, so a current active 30 mph restriction remains unestablished. [Article 17](https://www.legislation.gov.uk/uksi/2026/419/article/17)

## Current PolicyOS path

`fabric/docs/backends/pdf.py::extract_pdf_pages` extracts layout text page by page and reports incomplete text coverage. `ir/loading/citations.py::FragmentLocator` records page ranges and text offsets; `fabric/docs/library.py::DocumentSpan` requires a quoted text span. Neither binds a mark’s page-space geometry. `data_forge/domains/legal/source_relation.py::LegalSourceRelationReceipt` pins the representation, document version, hash, time and scope, but its authority is limited to selected source text. `runtime/quality/legal_action_applicability.py::LegalActionApplicabilityRequest`, `_check_action`, and `read_legal_action_applicability` replay dated legal inputs and expose mixed applicability results. The request and consumer have no plan-mark reference.

The closest current integration example is `tests/integration/fabric/test_http_document_library.py::test_exact_http_html_and_pdf_have_independent_current_reuse`. It proves PDF version and page binding, not mark semantics. No product test was run for this proposal.

## Recommendation and pattern pass

Two routes are plausible. OCR and colour matching can confuse this road’s footpath mark with a traffic intervention. Prefer extending the existing citation path with a typed graphic sublocator and a separately verified `PlanMarkReceipt`. Bind it to exact `DocumentRepresentation` version and hash, PDF page index and printed sheet label, drawing reference/revision/date, page coordinate frame and transformation, mark geometry fingerprint, legend entry, and Schedule 8 row with PTR identifiers. Keep the extracted path candidate until an independent reviewer reconciles it with the post-order certified plan and schedule. PyMuPDF’s `Page.get_drawings()` returns vector paths with commands, bounding rectangles, colour and fill. Its documented example extracts and redraws the paths; the docs caution that hidden or complex page definitions may not reconstruct faithfully. A scanned or flattened mark therefore needs reviewed visual anchoring or `not_established`. [PyMuPDF drawing extraction and example](https://pymupdf.readthedocs.io/en/latest/recipes-drawing-and-graphics.html)

Reuse `LegalActionApplicability` as the consumer. Bind the receipt to the target row, recompute mark-to-row correspondence and exact document identity, then return the schedule-scope result with `effect_status=not_established` until a separate exercise instrument is admitted. Keep the source relation’s text-only authority intact. The visible review should put the original crop, title block, legend key and statutory row together, pair colours with labels and PTR IDs, and offer keyboard-accessible links to each source. Zoom and viewport changes must not change the resolved mark or status.

Pattern pass: P01/P02 for the producer-to-consumer bridge, P03 for a visible evidence projection, P05 and P32 for resolve-bind-verify authority, P07/P08 for version and time replay, P10/P33/P37/P38 for semantic and divergent-case checks, and P27 for extending the existing document and legal owners. The narrowly established capability state is `artifact_missing` for a persisted plan-mark locator. The inspected path has text and page binding, but no typed graphic-mark artifact.

## Distinguishing replay

Replay the 2.6 sheet 5 mark against Schedule 8 at 600 metres and 610 metres from B1188 along B1191. The first should report an in-schedule segment; the second should report outside this row. Both must say the active restriction is unestablished without the written instrument. Substitute 2.4.3 sheet 5 while keeping the road and page label: its green right-of-way line must not satisfy the traffic-mark predicate. An unrelated nearby green feature must not create another speed segment. Resizing or zooming the viewer should leave all results fixed.

Falsify this recommendation if the current legal consumer already resolves an exact graphic mark against its schedule row, or if a distinguishing replay accepts the wrong plan family. The proposed replay and extraction are unrun.
