# Inclusion 06 — Accessible copies of forwarded policy records

## Decision

Should a forwarded policy record include an accessible copy bound to its exact issued version? Approach A keeps the native attachment, minimizing transformation burden but leaving weak offline navigation. Approach B adds static HTML, improving navigation while adding semantic-review and retention costs. Choose B. The signed digest binds the native body to its issued record; it does not establish current policy authority. Other formats are reading or working representations unless the institution adopts and signs one.

## Confirmed path

`publicDecisionVerification.ts` fetches verification metadata by record ID and separately fetches attachment bytes. The latter checks media type and SHA-256 against the displayed digest. The server’s `verified_public_document` returns canonical document bytes only for a verified record with a trusted key and matching signed digest. `PublicDecisionViewerPage` offers `public-decision.json` only while the key is trusted. The page shows record ID and digest, issuer, issue time, key state, use limits, and limitations. The file contains the document body, so forwarding it alone loses citation context. Offline bytes cannot establish future verification.

`runPaperExport.ts` saves captured packet bytes and status Markdown for run-report and case-workspace consumers. `shared/export/printExport.ts` prints selected live DOM on other surfaces. Neither feeds the public decision viewer.

`BureaucraticArtifactView` separately renders a draft AST from a decision packet. It gates HTML download and browser print on AST validation and `checkBureaucraticExportParity`. Its HTML carries packet hash, template version, render time, and draft watermark. A role-gated DOCX path checks package bytes and digest. Existing parity tests reject missing or reordered blocks, changed units, changed links, and hidden evidence. This is AST-to-HTML structure and text parity. It cannot prove that content extracted from an agency scan matches the signed source. This route does not join the public-record verifier.

The closest prior work, [service-04](../service-04.md), concerns multilingual summaries. This case covers version identity and navigation after handoff.

## Pattern pass and evidence

For this standalone derivative the labels are `producer_missing`, `artifact_missing`, `surface_missing`, and `semantic_test_missing`. Relevant risks are P01/P02 for the missing bridge, P03 for the public reader, P05 for authority confusion, P07/P08 for version and time drift, and P10 for structural checks mistaken as semantic proof.

Government Digital Service prefers HTML and specifies headings, table headers, meaningful links, and reading order. Its publishing profile treats PDF/A as archival, calls for OCR of scanned pages, and separately recommends accessible versions ([Publishing accessible documents](https://www.gov.uk/guidance/publishing-accessible-documents), [Viewing government documents](https://www.gov.uk/government/publications/open-standards-for-government/viewing-government-documents)). W3C’s PDF3 and PDF9 techniques describe tagged reading order and navigable headings, with screen-reader or accessibility-tree checks because complex layouts can convert incorrectly ([PDF3](https://www.w3.org/WAI/WCAG21/Techniques/pdf/PDF3), [PDF9](https://www.w3.org/WAI/WCAG21/Techniques/pdf/PDF9.html)). EPUB Accessibility 1.1 requires discoverability metadata to travel in distributed packages and recommends re-evaluation after substantive structural changes ([W3C EPUB Accessibility 1.1](https://www.w3.org/TR/epub-a11y/)).

## Recommendation

Start with static HTML. It supports native headings, section links, browser text settings, and print CSS without an editable-document workflow. Place a “Download accessible reading copy” action beside the native JSON action. Open the file with issuer, exact record ID, public-document digest, issued time, verifier-observed time, schema/rule version, and a clear reading-copy label. Give claims or clauses stable anchors and copyable citations containing record ID, digest, and section anchor. Preserve limitations, statuses, uncertainty, source references, and permitted/denied uses from the verified body. Include the public record URL for later online re-verification.

States are loading, pending, ready, and unavailable. Disable the download during fetch and hash checks. On failure, announce the error in text and save no mismatched copy. Keep `review_due` visible. Apply the current trusted-key rule and revoked-key caveat. No animated transition is needed. The online viewer already renders structured HTML. The gap is a portable version-bound file.

For an agency-supplied image scan, keep the received bytes and digest as the source. OCR is a candidate transcript. Publish a full reading copy only after human checking of headings, tables, amounts, dates, conditions, exceptions, footnotes, and annotations against that scan. If a region is unclear, mark its page and section unavailable and point to the original. Do not infer obscured wording. A corrected scan gets a new source identity and reading copy. Keep each pair immutable under the issuer’s retention rules, label verification time and historical version, and avoid claiming current authority. Carry `not_established` for durability or current authority when that is the verifier’s result.

The institution remains responsible for source text, legal effect, and any official accessible edition. PolicyOS can bind a reading aid to verified bytes and expose what was checked. It does not adjudicate the recipient’s response. EPUB is a later choice if users need reading-system delivery. DOCX suits editable work. Tagged PDF preserves page layout but still needs tag-tree and assistive-technology review.

## Distinguishing experiment

Compare JSON-only handoff with the HTML-plus-native pair on the same records. Ask recipients to identify the record version, locate and cite a named claim or clause, and quote its limiting condition. Include a scan with clear text and one ambiguous table value. The aid must reveal the ambiguity and page locator. Use OCR-only text as a negative control. Change one modal verb or digit while keeping AST-to-HTML parity green; the semantic source check must reject that copy. Check keyboard navigation and screen-reader reading order, not just automated structure or a screenshot. Keep the current native download byte-identical as a control. Reverse the recommendation if HTML does not improve correct version selection or citation at comparable effort, or if reviewed transcription cannot preserve consequential conditions. No tests were run for this research note.
