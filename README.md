## v0.6.64 — Preserve complete Match-the-Following answer text

- Fixed a targeted `/ActualText` collision: complete matched answers ending in `!` were being replaced with the generic `Exclamation Mark` label.
- The writer now gives only the dedicated `match_following_answer` Span role priority over the punctuation annotation fallback, preserving the full lettered answer as `/ActualText`.
- Standalone exclamation annotations and all unrelated Span categories retain their existing behavior.
- Added regression tests for both matched answers ending in `!` and unchanged standalone exclamation annotation behavior.
- Full suite: **302 passed, 1 skipped, 8 subtests passed**. Unit 1 PDF: 12/12 exact matched answer Spans on pages 3 and 7; no false activation on the other 13 pages; text extraction parity passed; all 15 rendered pages pixel-identical; ParentTree has 0 null slots and 0 orphan targets. See [release validation](docs/RELEASE_VALIDATION_V0_6_64.md).
- Validated against the 15-page Unit 1 Answer Keys PDF: all six personality matches and all six tag-question matches retain their complete answer text in the expected `L > LI > Lbl + LBody > P > Span` ownership structure.

## v0.6.63 — Generalized, isolated Match-the-Following detector

The dedicated `match_following.py` rule now recognizes both `Match ...` instructions and `Read. Draw a line to connect ...` instructions. Native straight connectors and contiguous multi-segment/polyline connectors are resolved by their endpoints and restricted to the current matching exercise region. Confirmed matches keep one numbered `LI`; its `LBody` contains the prompt `P` and a second answer `P > Span`. The right-column answer is exposed once under its matched item.

The module is isolated: if the instruction, numbered/lettered columns, or complete connector graph is ambiguous, the original source rows go unchanged to the existing general list/paragraph rules. Other detectors and the global writer are unchanged.

See [Match-the-Following rules](docs/MATCH_THE_FOLLOWING_RULES_V0_6_63.md) and [v0.6.63 validation](docs/RELEASE_VALIDATION_V0_6_63.md).

## v0.6.62 — Consistent Span ActualText boundary spacing

Every `/Span` structure element that has `/ActualText` now receives exactly one leading and one trailing ASCII space. Existing boundary whitespace is normalized (not accumulated), and whitespace-only replacements remain exactly one space. The rule is applied centrally at the final PDF writer boundary, so it covers answer replacements, blank responses, checkbox/tick/cross semantics, visual annotations, list-marker Spans and fallback Spans without changing visible page text or geometry. Non-Span `/ActualText` is left alone; `/P` continues to have no `/ActualText`. Added idempotence and non-Span preservation tests. Full suite: **296 passed, 1 skipped, 8 subtests passed**. The 17-page Unit 6 unsigned working copy normalized 158 Span values with identical text extraction, pixel-identical rendering and a clean ParentTree audit. See [spacing policy](docs/SPAN_ACTUALTEXT_BOUNDARY_SPACING_V0_6_62.md) and [release validation](docs/RELEASE_VALIDATION_V0_6_62.md).

## v0.6.61 — Inline answer fragments stay inside their complete paragraph

Fixed the central text-run mapping for sentences whose visible text is split across multiple PDF `BT`/`ET` text objects around an inline answer. The writer now maps each exact, uniquely occurring paragraph fragment using its native glyph coordinates, even when a broad position proposal has repeated-text review flags. Separate left/right fragments can therefore contribute MCIDs to the same `/P`, while the answer remains a child `/Span` under that `/P`. Duplicate red-answer proposals already represented by a filled-blank Span are counted as intentionally suppressed, not as unmapped Spans. See [global paragraph-fragment mapping](docs/GLOBAL_INLINE_PARAGRAPH_FRAGMENT_MAPPING_V0_6_61.md) and [release validation](docs/RELEASE_VALIDATION_V0_6_61.md).

## v0.6.60 — Word unscrambling and definition matching

Added a dedicated, conservative detector for the Impact 2e activity: “Read. Unscramble the words and write them on the line. Then draw a line to match each word to its definition.” It creates the approved outer activity list and nested numbered word list, with two sibling `/Span` elements in each word paragraph: the printed unscrambled answer and its connector-confirmed definition. Wrapped instruction lines and wrapped definitions remain single semantic units. The rule activates only when its exact instruction, five numbered items, five lettered definitions, printed anagram answers, and complete one-to-one native connector graph are confirmed. Ambiguous or incomplete cases fall back to existing rules. See [implementation rules](docs/UNSCRAMBLE_MATCH_RULES_V0_6_60.md), the [full master rulebook v1.5](docs/IMPACT2E_MASTER_PDF_TAGGING_RULEBOOK_V1_5.md), and [release validation](docs/RELEASE_VALIDATION_V0_6_60.md).

## v0.6.59 — Global inline Span ownership

Inline Spans that are visually part of an existing paragraph are now attached as child `/Span` elements under that `/P`, including when the Span is painted in a separate adjacent text-show run. The rule uses same-container, same-baseline, left-to-right adjacency, and strict uniqueness checks; unrelated paragraphs remain separate. Existing detection rules, ActualText, MCIDs and reading order are preserved. See [implementation notes](docs/INLINE_SPAN_OWNERSHIP_V0_6_59.md).

## v0.6.58 — Repeated-word occurrence matching

Repeated physical words are now mapped using ordered text-object and glyph-trace alignment, with independent occurrence coordinates. Inline Span proposals are written before their paragraph parents so the exact selected glyphs are not consumed by the containing paragraph. Existing ActualText values and detection semantics are preserved. See [the implementation and validation notes](docs/REPEATED_WORD_OCCURRENCE_MATCHING_V0_6_58.md).

## v0.6.57 — Do not tag underline paths when response text exists

Fixed the remaining text-on-underline duplication: filled response proposals are no longer sent through vector/Form underline path tagging. The detected answer text is wrapped by the native text-show `/Span`; the underline remains untagged visual evidence. Empty response lines still use the existing underline/path tagging flow. Added focused regression tests for filled, empty and unrelated Span proposals.

## v0.6.56 — Text-first response-line Span geometry

When native text is detected on a response underline, the text occurrence now owns the Span geometry. The original underline bbox is retained separately as response-line evidence/member geometry. Filled answers therefore receive a Span around the native answer glyphs only; the underline is not included in the semantic Span region. Empty responses retain the original underline geometry and Blank ActualText. The same precedence is applied to native line candidates and OpenCV-enriched candidates.

## v0.6.55 — Paragraph ActualText policy correction

Paragraph (`/P`) structure elements no longer receive `/ActualText`. The final PDF writer removes it centrally from every paragraph StructElem immediately before serialization, covering normal paragraphs, table-cell paragraphs, list-body fallbacks and any other writer path. Inline `/Span` elements keep their existing `/ActualText` values unchanged. Text visibility and accessible text continue to rely on the paragraph's marked-content runs. Regression coverage verifies `/P` has no `/ActualText` while `/Span` retains it.

## v0.6.54 — Global Span marked-content writer correction

The central PDF writer now materializes eligible child Span proposals from all detector modules as their own `/Span` structure elements and MCID-backed marked-content runs. Partial Span proposals no longer wrap neighboring text accidentally. Exact character ranges disambiguate repeated words; otherwise the writer requires a unique geometry match. Existing `/ActualText` generation and detector rules are preserved. The writer reports every Span proposal as written, intentionally unmarked, or unmapped. See [global Span writer correction](docs/GLOBAL_SPAN_WRITER_FIX_V0_6_54.md).

## v0.6.53 — Safer Match-the-Following validation

The isolated `match_following.py` exception requires an explicit Match heading, distinct columns, consecutive numbered left items, consecutive lettered right answers, and a complete one-to-one mapping from native diagonal connector strokes. A heading, two columns, connector lines alone, or same-baseline alignment alone never activates the exception. Partial or absent connector mappings fall back to existing tagging. Image-only left items also fall back until their native Figure regions can be associated safely. Confirmed text-based items become `L > LI > Lbl + LBody`; their connected right-side answer is retained as `P > Span` inside that item's `LBody`.

The exercise boundary recognizes numbered instructions with or without a period. See [Match-the-Following tagging rules](docs/MATCH_THE_FOLLOWING_RULES_V0_6_52.md) and [v0.6.53 release validation](docs/RELEASE_VALIDATION_V0_6_52.md).

## v0.6.49 — Section-aware repeated-text ownership

Added a spatial section layer before physical text occurrence matching. Numbered activity instructions establish activity sections, while native framed regions, ruled panels, table proposals and large placed image panels establish independent child regions. Each physical word occurrence and each semantic proposal receives section/region ownership metadata. Matching is hard-scoped to the same section and, when available, the same framed region. Broad proposals spanning multiple sections or regions are left for review instead of inheriting whichever region contains their centre. This is an analysis/matching layer; it does not add artificial `Sect` structure elements or replace existing semantic hierarchy.

Synthetic Unit 8-style tests cover a Read card plus Partner A and Partner B panels containing the same phrase, no-heading framed-panel fallback, and broad cross-section proposals. See [section-aware occurrence matching](docs/SECTION_AWARE_OCCURRENCE_MATCHING.md) and [v0.6.49 release validation](docs/RELEASE_VALIDATION_V0_6_49.md).

## v0.6.48 — Sequence-safe repeated text occurrence ownership

Repeated words and phrases are now matched to physical page occurrences using exact ordered token sequences and local geometry. Broad proposals containing multiple identical copies are marked ambiguous rather than selecting the first visual match. Writer-level geometry ties are not broken by source order. Added screenshot-style regression coverage for `Really?`, `Are there really`, and `Really` across cards and table cells. Full suite: 246 passed, 1 skipped, 8 subtests passed. See [repeated text occurrence mapping](docs/REPEATED_TEXT_OCCURRENCE_MAPPING.md) and [v0.6.48 release validation](docs/RELEASE_VALIDATION_V0_6_48.md).

## v0.6.47 — ActualText tick and cross integration

This release adds native black/red/pink tick and cross recognition to the ActualText pipeline. It supports standalone Unicode mark glyphs exposed by PyMuPDF and compact native vector marks composed from one or more drawing paths. All constituent paths of a multi-stroke mark are associated with one occurrence-specific `/Span` and the legacy ActualText wording.

Each mark must map to one unique same-row semantic text owner. Ambiguous ownership and Unicode marks embedded in mixed texttrace runs remain review-only. Marks already contained in a detected checkbox control are suppressed because the checkbox itself already represents the checked/unchecked state. No OCR or raster-only mark recognition is added.

Real Unit 7 inspection found 18 marks: 14 ticks were already inside checkbox controls and were suppressed, four separate instruction ticks remained independent candidates, and no crosses were present. That source PDF has a populated digital signature, so its source was not rewritten. Automated validation: **218 passed, 1 skipped**.

See [ActualText Phase 5 design](docs/ACTUAL_TEXT_PHASE_5.md) and [v0.6.47 release validation](docs/RELEASE_VALIDATION_V0_6_47.md).

# Automatic PDF Tagging — Local Windows Application v0.6.64

A local-only Windows application:

**Upload one untagged PDF → Generate actual PDF tags → Download one tagged PDF.**

The original PDF is never overwritten. The application does not provide ZIP, JSON or CSV result downloads.

## v0.6.35 — Correct label/body splitting across PDF TJ arrays

Fixed a writer-stage issue where list markers and option bodies could be emitted in one PDF `TJ` text-show operation with kerning numbers between encoded string fragments. The previous splitter inspected only the first string fragment, so short option bodies such as `b. flight`, `d. weight` and `b. skilled` could fall below the body-match threshold and be sent to a fallback paragraph. The writer now scans the complete `TJ` array, splits after the visible marker across fragment boundaries, and preserves every original encoded byte and numeric kerning adjustment. This produces separate `Lbl` and `LBody/P` marked content without changing visible appearance. See [TJ-array marker splitting](docs/TJ_ARRAY_MARKER_SPLITTING.md) and [v0.6.35 release validation](docs/RELEASE_VALIDATION_V0_6_35.md).

## v0.6.34 — Nested numbered questions with spaced response areas

When an exercise says “Write answers to the questions,” its indented numbered questions now remain in one nested `L` even when large answer-writing areas separate them. Consecutive numeric markers, stable indentation, explicit instruction context and a bounded Y gap are required. Wrapped question lines in separate PDF text blocks stay with the correct question. Blank response Spans are assigned to the matching question's `LBody`; the next numbered question ends that response region. The generic PDF writer is unchanged. See [nested numbered-question list design](docs/NESTED_NUMBERED_QUESTION_LISTS.md) and [v0.6.34 release validation](docs/RELEASE_VALIDATION_V0_6_34.md).

## v0.6.33 — Horizontal multiple-choice grid detection

The list analyzer now recognizes horizontally arranged answer choices using the exercise selection instruction, numbered question anchors, same-baseline grouping, X-column order, consecutive alphabetic labels, and the next question's Y position. Lowercase `a.`–`d.` and uppercase markers are supported. Each numbered question remains a sibling item, and its own choices become a nested `L` under that question's `LBody`. Ambiguous or incomplete rows remain reviewable. The generic PDF writer is unchanged. See [horizontal multiple-choice grid design](docs/HORIZONTAL_MULTIPLE_CHOICE_GRID.md) and [v0.6.33 release validation](docs/RELEASE_VALIDATION_V0_6_33.md).

## v0.6.32 — Shared position-aware text occurrence index

Every selectable PDF word now receives a unique page-local occurrence ID with its own X/Y bounding box. The occurrence index is attached to paragraph, heading, list, table-cell and answer-span proposals; proposal reports expose occurrence IDs, tight position bounds and match status. The PDF writer prefers the tight occurrence bbox when matching source text-show operations, while retaining the proposal bbox as a fallback. Ambiguous occurrence ownership is recorded instead of being silently resolved by matching text alone. This is a shared evidence layer, not a new tag classifier, and it does not rewrite source text or PDF content streams. See [v0.6.32 release validation](docs/RELEASE_VALIDATION_V0_6_32.md) and [position-aware text design](docs/POSITION_AWARE_TEXT.md).

## v0.6.31 — Repeated-text position mapping

Repeated words or phrases can appear in different page regions and belong to different semantic structures. The writer now uses original PDF text-trace character coordinates when matching proposal text to a rendered occurrence. This keeps, for example, a word-bank occurrence separate from the same word inside a sentence/list item, even when the PDF content stream emits them in a different order from their visual top-to-bottom order. When positional evidence cannot be recovered for ambiguous duplicates, the writer avoids guessing and reports the content for review. See [v0.6.31 release validation](docs/RELEASE_VALIDATION_V0_6_31.md).

## Windows installation

1. Install Python 3.11 or newer.
2. Extract this project folder to a writable local folder.
3. Double-click `install_windows.bat` once.
4. Double-click `start_windows.bat` to start the application.
5. Wait for the Command Prompt to say `Local PDF tagging engine is ready` and for the browser to open.
6. Use `http://127.0.0.1:8765`. Do not double-click `web/index.html` or open it with `file://`.
7. Keep the Command Prompt window open while using the application.

If port 8765 is already used by an older application instance, close that instance's Command Prompt with CTRL+C and start v0.6.53 again. The launcher checks the backend version before opening the browser and does not kill unrelated processes.


## v0.6.30 — Windows staging-path recovery

Temporary PDF working-copy creation now recreates a missing staging parent and retries a narrow `FileNotFoundError` race before writing. This applies to both signature cleanup and empty-structure-shell cleanup. The original uploaded PDF remains untouched, and the normal text/visual parity checks still apply. See [v0.6.30 release validation](docs/RELEASE_VALIDATION_V0_6_30.md).

## v0.6.29 — Multiple-choice question nesting

Numbered questions with a clear consecutive uppercase A/B/C answer-choice sequence now keep the prompt in the outer question item's `LBody` and place the options in a nested `L` under that same `LBody`. Each option has its own `LI`, visible `Lbl` and `LBody/P`. The next numbered question remains an outer-list sibling. Same-indent choices and marker/body text split across aligned source blocks are supported. Incomplete choices, chart/matching labels and unrelated bold instructions remain reviewable rather than being forced into a multiple-choice list. See [the v0.6.29 list tagging plan](docs/LIST_TAGGING_PLAN.md).

## Phase 2.1 — PP-DocLayoutV3 integration and benchmarking (experimental)

The v0.6.22 package adds an optional, analysis-only adapter for PP-DocLayoutV3. It renders PDF pages locally, records layout regions and page-local reading-order predictions, maps model geometry back to PDF points, and saves PNG overlays plus a JSON benchmark report. It does not call the PDF tag writer or modify the input PDF. PaddleOCR is an optional dependency and is not loaded by the normal app.

Use the separate `.venv-phase2` environment and follow [Phase 2.1 setup and benchmark instructions](docs/PHASE_2_1_PPDOC_LAYOUT_V3.md). The first actual GPU inference must be run on the target Windows/NVIDIA computer; unit tests use a fake model so the base test suite does not require PaddleOCR or model downloads.

## v0.6.28 — Table-first detection and content ownership

Table detection now runs before list and paragraph classification. Text lines inside detected table cells are excluded from the list/paragraph pass, while an exercise instruction immediately above or beside a chart remains available. A reconciliation stage attaches the Table to the appropriate `LBody`, creates one `P` under each populated `TH`/`TD`, and keeps cell nodes text-neutral so one source text operation has one semantic owner. Table rows are serialized in visual top-to-bottom order. Cell paragraphs retain complete `/ActualText` so words split across source PDF text-show operations remain spaced correctly.

The regression suite includes a synthetic numbered exercise with a four-column table. The supplied Unit 8 page 9 now has two tables nested under the correct exercise bodies, and no table-cell paragraph is duplicated as ordinary list-body text. See [v0.6.28 release validation](docs/RELEASE_VALIDATION_V0_6_28.md).

## v0.6.24 heading false-positive correction

This release makes heading classification conservative. A paragraph is no longer promoted to H2 merely because one line or inline fragment is bold. The analyzer uses median visible font sizes, requires consistent typography across paragraph lines, removes the permissive short-bold-line threshold, and leaves sentence-like text and worksheet instructions as paragraph content. H2 is limited to a single standalone line with at least two words; non-bold H2 candidates also require stronger font contrast and title-case wording. Large unit titles remain eligible for H1. See [the v0.6.24 release validation](docs/RELEASE_VALIDATION_V0_6_24.md).

## v0.6.23 fill-in-the-blank list handling

This release fixes worksheet list items whose sentences are stored in separate PDF text-show operations around answer underlines. The text fragments before and after the blank are mapped back to the same logical paragraph under the corresponding list-item body. Bold numbered exercise prompts are kept separate from the answer list, and nearby continuation text is no longer treated as a filled answer merely because it is close to a response line. See [the v0.6.23 release validation](docs/RELEASE_VALIDATION_V0_6_23.md).

## Visual validation tolerance (updated in v0.6.22)

Visual parity records strict pixel identity and permits only a maximum absolute RGB channel difference of 1/255 for PDFium raster rounding. Any larger pixel difference still fails the writer validation. See [Unit 3 worksheet validation](docs/UNIT_3_WORKSHEET_VALIDATION_V0_6_22.md).

## Local-only processing

PDF processing runs on this Windows computer. No cloud uploads or external AI APIs are used. The only user-downloadable result is a tagged PDF.

## Current tagging scope

The writer generates PDF structure and marked-content mappings for supported content, including headings, paragraphs, lists, spans, tables and figures. OpenCV is integrated into the existing layout-analysis flow and supplements native PDF analysis with blank-line, response-box, arrow and circled-mark detection. Full-page scanned images are analyzed rather than masked as ordinary illustrations; scan-only findings are reported for review because a mark inside one image XObject cannot yet receive its own Span without OCR/region segmentation. Embedded illustrations remain protected against duplicate tagging. Complex layouts and uncertain detections still require accuracy work. This release is not certified as PDF/UA conformant.


## Cross-page paragraph continuity (updated in v0.6.16)

The paragraph rule keeps one logical paragraph in one `/P` even when its text continues onto the next PDF page. Cross-page stitching now considers the page's actual text-content bounds in addition to physical margins, tolerates small horizontal/font-metric changes between pages, and normalizes embedded PDF font-subset prefixes. It recognizes lowercase continuation and case-insensitive connectors while retaining safeguards against joining clearly separate paragraphs. The tagged output is still verified through the structure tree and ParentTree checks.

## Figure detection and tagging (introduced in v0.6.14)

Figure handling is isolated in `app/services/tag_rules/figure.py`. Since v0.6.15, PyMuPDF is the only evidence source used by this rule: it supplies each displayed image placement and transformation, and its native vector drawing geometry is used to recognize connected graphic organizers. Every direct image placement is mapped separately, including repeated uses of the same image resource. A Form XObject is automatically treated as a Figure only when its complete nested content is exactly one image and does not mix in text or unrelated vector painting; more complex Forms remain for review rather than being incorrectly swallowed as one Figure.

Connected vector organizers are represented as one `/Figure` structure element with multiple MCR children, so the component paths do not become separate Figures. This rule requires a connected graph of at least four curved ellipse nodes joined by line connectors; ordinary tables, grids, isolated shapes and unrelated lines are not sufficient. The image/diagram itself is represented by the Figure, while text labels remain mapped to their own text structure and should be described in the Figure's Alt text.

As of v0.6.15, OpenCV is completely excluded from Figure detection, image confirmation, Figure-boundary calculation, and Figure writing. Raster Figure placement, repeated occurrences, image-only Forms, and connected vector diagrams are decided from PyMuPDF-native PDF geometry and content-operation mapping only. If PyMuPDF cannot map the visual object to a real source operation, the Figure rule leaves it for review rather than using a pixel fallback. OpenCV remains available to the independent blank, response-box, arrow and circled-mark rules; those rules do not create or modify Figure tags.

Figure Alt text is emitted as a review placeholder because meaningful descriptions depend on the diagram's instructional meaning. A human must replace each placeholder before accessibility sign-off. See [Figure Detection Rules v0.6.15](docs/FIGURE_DETECTION_RULES_V0_6_15.md) and [v0.6.15 Release Validation](docs/RELEASE_VALIDATION_V0_6_15.md).

## Checkbox tagging rules (introduced in v0.6.11)

All static checkbox-specific rules are maintained in **one dedicated module**: `app/services/tag_rules/checkbox.py`. It detects small, unfilled vector-square controls only when nearby instructions, recognized T/F/Yes/No column headings, or a repeated aligned checklist provide context. It reads checked/unchecked state from the interior of the box, so a colored focus border alone is not treated as a checkmark.

Each detected control becomes one `Span` with `/ActualText` such as `Checkbox, unchecked`, `True, checked`, or `False, unchecked`. The Span is placed inside the existing paragraph, list-item `LBody`, or table cell that owns it; the checkbox rule does not create a new `P` or `LI`. For multi-row paragraphs emitted as separate PDF text objects, the writer reuses the existing P and interleaves checkbox Spans with text MCIDs in original page-content order.

This increment supports **static vector checkboxes**. Interactive AcroForm checkbox widgets remain fail-safe blocked rather than being flattened or converted to static Spans, and raster-only controls inside a full-page scan require OCR/region segmentation. See [Checkbox Tagging Rules v0.6.11](docs/CHECKBOX_TAGGING_RULES_V0_6_11.md) and [v0.6.11 Release Validation](docs/RELEASE_VALIDATION_V0_6_11.md).

## Validation recorded for v0.6.11

- All 98 automated Python tests passed.
- The supplied 15-page Unit 1 Student Worksheet generated a tagged PDF with six checkbox Spans on page 1; all six were visibly empty and received `/ActualText` `Checkbox, unchecked`.
- All six checkbox Spans are nested in their existing paragraph under the question's `LBody`; no additional paragraph or list item was created for a checkbox.
- The first two option lines, despite being separate PDF text objects, remain in one logical P with the order `Span → text MCID → Span → text MCID`.
- ParentTree orphan target count was zero.
- Original and tagged PDF renders were pixel-identical across all 15 pages at 144 DPI.
- The T/F screenshot pattern was tested with a synthetic regression PDF; it is not present in the supplied 15-page Unit 1 input PDF.
- Interactive AcroForm checkboxes are not supported in this increment; unsupported fields are rejected safely.


## Recurring footer handling (introduced in v0.6.12)

All recurring footer-specific identification and Artifact decisions are maintained in `app/services/tag_rules/footer.py`. pdfplumber is the primary source for character text, coordinates, font properties and cross-page repetition. A copyright/legal or recognized publisher-name phrase must recur in a stable bottom position; a page number must be an isolated numeric folio with repeated baseline, font size and alignment. Page-number values may restart at worksheet boundaries. A one-page document cannot establish recurrence by itself.

Confirmed footer text remains visible but is marked in the original content stream as `/Artifact` with `/Type /Pagination`, `/Subtype /Footer`, and `/Attached [/Bottom]`. Direct page-number runs are matched using their PDF text matrix and exact footer bounding box, not a substring search, so an exercise number elsewhere on the page is not accidentally artifacted. Copyright text inside a Form XObject is marked at the individual text-show operation; the whole Form is never artifacted because it may also contain header/logo content.

The blanket bottom-band visual suppression has been removed. OpenCV candidates are excluded only when they overlap a confirmed footer item's exact bbox, so lower-page questions, answer lines, blanks, tables and figures remain eligible for normal tagging. Footer logos/graphics without a matching native text cue are preserved for review and are not automatically artifacted in this increment.

See [Footer Tagging Rules v0.6.12](docs/FOOTER_TAGGING_RULES_V0_6_12.md), [Release Validation v0.6.12](docs/RELEASE_VALIDATION_V0_6_12.md), and [Tag Rules Architecture v0.6.12](docs/TAG_RULES_ARCHITECTURE_V0_6_13.md).

## List structure rules (retained from v0.6.7)

All list-specific recognition and semantic decisions are maintained in **one file**: `app/services/tag_rules/list.py`.

The module groups a complete list under one `L`, creates one `LI` per list item, separates its marker into `Lbl` and content into `LBody`, keeps wrapped or multiple paragraphs in the same item body, nests sublists below the correct `LBody`, and starts a new `L` when intervening non-list content breaks the sequence. It preserves ordered marker text such as `1.` and `a.`. For bullet labels, it creates a child `Span` with `/ActualText` exactly `Bullet ` (including the trailing space), following the supplied accessibility instructions.

The list module also owns list-specific fallbacks for source PDFs whose marker glyphs are not independently mapped to a text-show operator. In that case the writer emits a zero-paint marked-content reference with `/ActualText`, preserving the visible source appearance while retaining the semantic label. Unmapped list-body paragraph text can similarly be represented with `/ActualText`; such cases remain reviewable in the processing report.

The PDF writer still performs generic low-level structure-tree and MCID serialization. It delegates list decisions to `tag_rules/list.py`; it does not contain an independent list classifier.

**Numbered blank-response lists (updated in v0.6.17):** when a standalone sequential marker (`1.`, `2.`, ...) is geometrically aligned with a native PDF answer-rule path, the analyzer creates a nested ordered list under the owning prompt's `LBody`. Every response item receives its own `LI`, `Lbl`, `LBody`, and `Span`; multiple drawn writing rules belonging to one answer share that item's Span as multiple MCID references. Marker-only text without matching answer-rule geometry remains ordinary content and is not forced into a list. The writer also trims only surrounding whitespace when matching a standalone label, so a marker encoded with a leading newline is still mapped to its visible `Lbl`.

## Independent tag rules

Tag classification is organized under `app/services/tag_rules/`. The primary modules are `document.py`, `section.py`, `figure.py`, `paragraph.py`, `headline.py`, `level.py`, `list.py`, `blank.py`, `checkbox.py`, `span.py`, `table.py`, and `footer.py`. The `registry.py` module coordinates these independent rules while preserving one unified PDF processing pipeline.

See [docs/TAG_RULES_ARCHITECTURE_V0_6_14.md](docs/TAG_RULES_ARCHITECTURE_V0_6_14.md) for the general modular architecture and [docs/LIST_TAGGING_PLAN.md](docs/LIST_TAGGING_PLAN.md) for list rules, decision logic, structure invariants, and extension guidance.

## Validation recorded for v0.6.7

- All 65 automated Python tests passed in the development container.
- Python compilation and JavaScript syntax checks passed.
- The supplied 11-page `Impact2e_AmE_L3_StudentWorksheets_WritingGenre.pdf` generated a tagged PDF with 46 `L`, 183 `LI`, 183 `Lbl`, 183 `LBody`, and 18 nested lists.
- Every `LI` had `Lbl` followed by `LBody`; every label and body contained content; all 46 lists had one or more `LI`; ParentTree orphan target count was zero.
- The source PDF contained a populated digital signature. The tagged derivative does not carry that signature; the original uploaded PDF was left unchanged.
- Structural checks are not a PDF/UA conformance certification. Review the result with a screen reader and a PDF accessibility checker before production use.

## Run tests

Double-click `run_tests_windows.bat`.

The automated tests check the list proposal hierarchy and the final PDF structure tree, including one `Lbl` and one `LBody` for every `LI`, nested lists inside `LBody`, bullet `ActualText`, and ParentTree references. The tests are not a PDF/UA conformance certification; screen-reader and assistive-technology review is still required.


## Paragraph structure rules in v0.6.13

All paragraph-specific grouping and boundary rules are maintained in `app/services/tag_rules/paragraph.py`. **The accepted Option A rule is one complete logical paragraph = one `P`, even when it contains multiple sentences, printed lines, or separate PDF text objects.** A period, question mark, exclamation mark, comma, visual line wrap, or PDF text-block boundary does not automatically split a paragraph. The analyzer combines baseline spacing, alignment, indentation, typography, text flow, markers, column layout and structural context. The writer maps every corresponding text-show run to the same `P` structure element. Paragraphs remain nested under their true parent (`Sect`, `LBody`, `TH` or `TD`) when identified. See [Paragraph Tagging Rules v0.6.13](docs/PARAGRAPH_TAGGING_RULES_V0_6_13.md).

The current cross-page merge is conservative: it can share one `P` across section, list-body or table-cell contexts. Nested continuation is accepted only when both page fragments identify the same logical `LBody` or table cell; the writer then reuses that parent chain so it does not duplicate the list or table structures. If the parent identity is not stable across pages, the case remains for review rather than moving content to an incorrect parent.

## Validation recorded for v0.6.8

- 79 automated tests passed after paragraph writer-mapping and nested cross-page regression fixes.
- The supplied 11-page Writing Genre worksheet generated a tagged PDF.
- Its first-page introductory paragraph maps two text-line MCIDs to one `P` structure element.
- The structure audit reported no orphan ParentTree references.
- The original signed input is preserved; the tagged derivative does not carry the source digital signature.


## Validation recorded for v0.6.13

- All 118 automated Python tests passed; 3 subtests passed.
- The supplied 15-page Unit 1 Student Worksheet generated a tagged PDF.
- Its page-1 opening paragraph beginning `Who you are is the result of many things.` remains one `/P` across nine extracted visual lines and nine MCID/MCR references (page 1 MCIDs 18–26). The sentence beginning `Some things...` remains in the same paragraph.
- Separate exercise items and two-column word-bank entries remain separate. Inline blank Spans retain their owning paragraph/list/table context.
- Text extraction parity passed; all 15 output pages were pixel-identical to the source at 144 DPI. ParentTree audit reported zero orphan targets and zero orphan references.
- These checks are not a PDF/UA certification; screen-reader review remains required. Windows-specific verification remains a release check.

See [v0.6.13 Release Validation](docs/RELEASE_VALIDATION_V0_6_13.md) and [Tag Rules Architecture v0.6.13](docs/TAG_RULES_ARCHITECTURE_V0_6_13.md).

## Blank and response-space rules (introduced in v0.6.9)

All blank/response-space logic is maintained in **one dedicated module**: `app/services/tag_rules/blank.py`. It is registered through `tag_rules/registry.py` and called by the existing page-layout analyzer; it does not create a second PDF-processing pipeline.

The module detects direct vector response rules and line-like Form-XObject invocations, groups multiple writing lines that form one answer area, associates visible answer text with its underlying response rule, rejects common frame/table borders and text-decoration strokes, and selects the semantic parent. Inline blanks are placed under `P`; list-body blanks without a paragraph wrapper are placed under `LBody`; table blanks are placed under the owning `TD`/`TH`, or under its `P` when they are inline in a cell paragraph. It does not create a `P` solely to contain a blank.

For answer-key blanks, the `/ActualText` can describe the student's answer (for example, `Blank student's response is ...`) when that answer is visibly printed over the response rule. Empty response areas use concise text such as `Blank` or `Blank for student response`. Multiple physical writing lines belonging to one response area share one semantic `Span` and multiple marked-content references, preserving their visual appearance.

A genuinely empty table cell has no original text or drawing operation to wrap. When the nearby exercise instruction and the table's populated/empty-cell pattern strongly indicate learner response cells, the module adds a `Span` with `/ActualText` directly under the cell. This is marked for review because it has no source MCID and does not paint a new line or create a paragraph. Ordinary blank cells in descriptive tables are not automatically treated as response blanks.

See [Blank Tagging Rules v0.6.9](docs/BLANK_TAGGING_RULES_V0_6_9.md) for the full decision rules, evidence thresholds, current limitations, and examples.

## Validation recorded for v0.6.10

- Full automated suite: **89 passed, 3 subtests passed**.
- The supplied 16-page `Impact2e_AmE_L3_StudentWorksheets_AnswerKeys_Unit02.pdf` generated a tagged PDF with 95 blank-response `Span` elements: 73 under `P`, 10 directly under `LBody`, and 12 under table cells.
- Five spans represent intentionally empty table cells. They carry `/ActualText` under their owning `TD` but have no source MCID; they are flagged for review.
- The writer's text-parity and 144-DPI visual-parity checks passed for all 16 pages.
- The ParentTree audit found zero orphan targets, zero orphan references and zero null slots in its 949 page-array slots.
- The source contains a signed `Enfocus Preflight` signature. The tagged derivative does not retain that signature; the original source remains unchanged.
- Figure/link regression tests confirm ordinary images have a Figure MCID, no Figure OBJR and no Link tag; a synthetic image with an actual URI annotation creates `Link > Figure` with the annotation OBJR attached to Link.
- These checks do not certify PDF/UA conformance. Review blank placement, Figure alternatives and announcement using a screen reader and a PDF accessibility checker before production use.


## Figure and image-link rules in v0.6.10

- An ordinary image is tagged as `Sect > Figure` and is associated with the original image invocation through a page MCID. It does not receive an OBJR and is never inferred to be a Link.
- A separate `Link` is created for an image only when an actual actionable `/Subtype /Link` annotation overlaps its image area. The hierarchy is `Sect > Link > Figure`, with the annotation OBJR attached to the Link and the image MCID attached to Figure.
- The OBJR therefore identifies the clickable annotation only; it is not used to represent ordinary image objects.

See [Figure and Image-Link Tagging Rules v0.6.10](docs/FIGURE_LINK_TAGGING_RULES_V0_6_10.md) for the exact ordinary-image and clickable-image behavior, and [Release Validation v0.6.10](docs/RELEASE_VALIDATION_V0_6_10.md) for regression and real-PDF results.

## Run from the Windows terminal

Open Command Prompt or PowerShell in the extracted project folder (the folder containing `install_windows.bat`).

### First-time installation

```bat
py -3.11 -m venv .venv
.venv\Scripts\python.exe -m pip install --upgrade pip
.venv\Scripts\python.exe -m pip install -r requirements.txt
```

You can run `install_windows.bat` instead to perform the same setup.

### Start the local web application

```bat
.venv\Scripts\python.exe tools\launch_local.py
```

Or run:

```bat
start_windows.bat
```

Open `http://127.0.0.1:8765` when the launcher reports that the local engine is ready. Keep the terminal window open while using the application. Press `CTRL+C` in that terminal to stop the server.

### Tag one PDF from the terminal (without the browser)

```bat
.venv\Scripts\python.exe -m app.cli "C:\path\to\input.pdf"
```

To choose the output location:

```bat
.venv\Scripts\python.exe -m app.cli "C:\path\to\input.pdf" --output "C:\path\to\output_TAGGED.pdf"
```

By default, the CLI writes `<input-name>_TAGGED.pdf` beside the source. The source and output paths must be different.

### Run automated tests

```bat
.venv\Scripts\python.exe -m unittest discover -s tests -v
```

Or run `run_tests_windows.bat`.

### Compile-check the Python code

```bat
.venv\Scripts\python.exe -m compileall -q app tools tests
```

### Install development/test fixture dependencies (optional)

```bat
.venv\Scripts\python.exe -m pip install -r requirements-dev.txt
```

For the module map and processing flow, see [ARCHITECTURE.md](ARCHITECTURE.md). Contributor and coding-agent rules are in [AGENTS.md](AGENTS.md).
