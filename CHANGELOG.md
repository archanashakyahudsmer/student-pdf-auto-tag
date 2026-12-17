## v0.6.64 — Preserve complete Match-the-Following answer text

- Fixed a targeted `/ActualText` collision: complete matched answers ending in `!` were being replaced with the generic `Exclamation Mark` label.
- The writer now gives only the dedicated `match_following_answer` Span role priority over the punctuation annotation fallback, preserving the full lettered answer as `/ActualText`.
- Standalone exclamation annotations and all unrelated Span categories retain their existing behavior.
- Added regression tests for both matched answers ending in `!` and unchanged standalone exclamation annotation behavior.
- Full suite: **302 passed, 1 skipped, 8 subtests passed**. Unit 1 PDF: 12/12 exact matched answer Spans on pages 3 and 7; no false activation on the other 13 pages; text extraction parity passed; all 15 rendered pages pixel-identical; ParentTree has 0 null slots and 0 orphan targets. See [release validation](docs/RELEASE_VALIDATION_V0_6_64.md).
- Validated against the 15-page Unit 1 Answer Keys PDF: all six personality matches and all six tag-question matches retain their complete answer text in the expected `L > LI > Lbl + LBody > P > Span` ownership structure.

## v0.6.63 — Generalized, isolated Match-the-Following detection

### Changes
- Extended the dedicated `match_following.py` detector to recognize `Match ...` instructions and `Read. Draw a line to connect ...` / equivalent explicit connector instructions.
- Added native connector polyline assembly. Adjacent vector segments are joined by shared endpoints, including when the segments are stored in separate PDF drawing operations. Branched/closed paths are rejected.
- Restricted connector endpoint matching to the vertical range of the candidate exercise so answer underlines and connector-like lines from later activities cannot become matches.
- Preserved the confirmed user-approved hierarchy: each numbered `LI` owns its question `P` and a separate answer `P` containing a child `Span` with the complete lettered answer.
- Confirmed right-column options are consumed once and are not duplicated as a second list.
- Kept all work isolated in `app/services/tag_rules/match_following.py`; the registry continues to send unmatched/ambiguous content through the existing generic rules unchanged.

### Regression coverage
- Added support tests for the `Read. Draw a line to connect ...` instruction.
- Added polyline connector test coverage for a multi-segment path.
- Retained safeguards for missing connector evidence, ambiguous and incomplete graphs, unequal list sizes, and image-only left-side items without Figure ownership.

### Validation
- Focused Match-the-Following suite: **17 passed**.
- Full project suite: **300 passed, 1 skipped, 8 subtests passed**.
- Real Unit 1 Answer Keys PDF inspection:
  - PDF page 3, Activity 2: six personality-trait-to-behavior relationships detected and mapped from native connector endpoints.
  - PDF page 7, Activity 1: six question-to-answer relationships detected and mapped, including a connector represented by a two-segment polyline.
- The source PDF contains a populated digital signature and was therefore treated as inspection-only. No changes were made to the uploaded PDF and no tagged derivative was generated in this validation run.

See [Match-the-Following rules](docs/MATCH_THE_FOLLOWING_RULES_V0_6_63.md) and [release validation](docs/RELEASE_VALIDATION_V0_6_63.md).

## v0.6.62 — Consistent Span ActualText boundary spacing

Every `/Span` structure element that has `/ActualText` now receives exactly one leading and one trailing ASCII space. Existing boundary whitespace is normalized (not accumulated), and whitespace-only replacements remain exactly one space. The rule is applied centrally at the final PDF writer boundary, so it covers answer replacements, blank responses, checkbox/tick/cross semantics, visual annotations, list-marker Spans and fallback Spans without changing visible page text or geometry. Non-Span `/ActualText` is left alone; `/P` continues to have no `/ActualText`. Added idempotence and non-Span preservation tests. Full suite: **296 passed, 1 skipped, 8 subtests passed**. The 17-page Unit 6 unsigned working copy normalized 158 Span values with identical text extraction, pixel-identical rendering and a clean ParentTree audit. See [spacing policy](docs/SPAN_ACTUALTEXT_BOUNDARY_SPACING_V0_6_62.md) and [release validation](docs/RELEASE_VALIDATION_V0_6_62.md).

## v0.6.61 — Global inline paragraph-fragment mapping

### Changes
- Fixed writer mapping when one logical list-body paragraph is painted across separate PDF text-show objects, including text on both sides of an inline completed answer.
- If a complete `/P` string is not present inside one `BT`/`ET` object, the writer may map each individual run fragment only when its normalized text occurs exactly once in that paragraph and its native glyph bbox matches the exact position-aware word-occurrence window (or the paragraph's coordinate bounds when the fragment includes source text not present in the position index).
- Paragraphs with repeated-text review flags may use this verified fragment-only path; the writer does not relax whole-string matching or fall back to first/nearest string selection.
- A single semantic `/P` can now own the left and right source text fragments as multiple MCID-backed marked-content references, with inline answer `/Span` elements retained as children of that same `/P`.
- Duplicate red-answer proposals already represented by a mapped filled-blank Span are reported as intentionally suppressed, rather than as missing/unmapped Spans.

### Regression coverage
- Added a regression test for a sentence split across two separate source text objects, with position-review ambiguity present and exact geometry confirming each fragment belongs to the same `/P`.
- Verified the second fragment still maps to the same `/P` after the proposal has already been consumed by the first fragment.

### Automated validation
- Full test suite: **295 passed, 1 skipped, 8 subtests passed**.
- Real Unit 6 PDF end-to-end validation: all four page-15 sentence bodies contain their pre-answer and post-answer text MCIDs under one `/P`; each completed answer is a child `/Span` of that same `/P`.
- Page 15 Span proposals: 5 total, 4 written, 1 intentionally suppressed duplicate, 0 unmapped.
- Across all 17 pages, extracted text is identical and rendered pages are pixel-identical. ParentTree has no null slots or orphan targets.
- The full document remains `tagged_with_review_items` because unrelated page-level figure, table, drawing and mapping review items remain; this is not a PDF/UA certification.

See [global paragraph-fragment mapping](docs/GLOBAL_INLINE_PARAGRAPH_FRAGMENT_MAPPING_V0_6_61.md) and [release validation](docs/RELEASE_VALIDATION_V0_6_61.md).

## v0.6.60 — Word unscrambling + definition matching

### Changes
- Added a standalone `unscramble_match.py` activity rule, evaluated before generic matching/list/paragraph rules.
- The detector requires the exact combined instruction, five numbered jumbled-word items, five lettered definitions, one visible printed anagram answer per item, and a complete one-to-one native connector-line graph.
- The approved output is `L > LI > Lbl + LBody`; its `LBody` contains the instruction `P` and a nested `L` of numbered words. Each word's `P` contains two sibling `Span` elements: the unscrambled answer first and the full matched definition (including its letter marker) second.
- Preserved native per-line text spans in layout extraction so the detector can separate the jumbled word, printed answer, and definition occurrences by position.
- Added writer-level support for one semantic definition `/Span` to own multiple physical text-show fragments when a definition wraps to a continuation line. The complete definition remains one `/ActualText` value.
- Added custom list-marker/body splitting so numbered labels map to real `/Lbl` elements and the instruction/body remains under the correct `LBody`.
- Wrapped instruction lines and unmarked definition continuation lines are retained as one semantic unit when column, line-spacing, and source-order evidence is unambiguous.

### Safeguards
- No match is inferred from word meaning, alphabetical order, or nearest position when connector evidence is available.
- An incomplete, conflicting, or ambiguous connector graph does not consume the content; existing general rules remain the fallback.
- Already completed answer-key underlines are not emitted as empty response Spans. Blank student worksheets are not assumed to be completed answer keys.
- Definitions are exposed once; connector strokes are not text tags; the two-column exercise is not converted into a `Table`; `/Div` is not added by default.
- Existing Match-the-Following, lists, paragraphs, tables, and other detection modules retain their normal path when this exact pattern is not confirmed.

### Automated validation
- Full suite: **290 passed, 1 skipped, 8 subtests passed**.
- Focused rule suite: **6 passed**.
- The pre-existing table-first test was aligned with the global policy that `/P` elements do not carry `/ActualText`; its two native MCID text runs are checked in order instead.
- Generated-PDF visual comparison: pixel-identical; native text extraction: identical; ParentTree: no null slots or orphan references.

### Regression coverage
- Exact approved hierarchy and two sibling Spans per item.
- Wrapped instruction and wrapped definition handling.
- Connector-graph fail-safe and no answer guessing.
- Registry filtering without duplicate right-column content.
- End-to-end PDF writing of five word paragraphs, five real labels, ten child Spans, MCIDs, and ParentTree mappings.

See [word unscrambling + definition matching rules](docs/UNSCRAMBLE_MATCH_RULES_V0_6_60.md) and [release validation](docs/RELEASE_VALIDATION_V0_6_60.md).

## v0.6.59 — Global inline Span ownership

### Change
- Added a shared inline-Span ownership pass at the central writer boundary.
- When a Span is wrapped in a redundant P whose complete text is exactly the Span text, the writer checks for a preceding P in the same semantic container, on the same visual baseline, immediately to its left.
- On a unique match, the Span is reparented to that existing P and the now-redundant wrapper P is suppressed.
- The pass is conservative: different baselines, different semantic containers, large horizontal gaps, multiple child Spans, and wrappers containing additional text are left unchanged.
- Separate text-show runs that are semantic children of the same P are tagged independently; only Spans whose glyph region overlaps the current run are split inside that run.
- List writer fallbacks now respect explicitly suppressed redundant P wrappers.

### Preserved behavior
- Span ActualText is unchanged.
- Paragraph ActualText remains absent.
- Text, glyph coordinates, source ordering, reading order and MCID ownership remain unchanged.
- Detection rules for lists, tables, figures, blanks, circles, matching exercises and repeated-word occurrences are unchanged.

### Regression tests
- Same-baseline inline Span is moved under the preceding P.
- Different-baseline Span remains separate.
- Different semantic container is not crossed.
- Large horizontal gap is not treated as inline.
- Wrapper with additional text is not suppressed.
- Multiple Spans in one wrapper are not collapsed.
- End-to-end PDF writer emits a real child `/Span` under the owning `/P`.

### Automated test suite
- 255 passed
- 1 skipped

### Real-PDF validation
Input: `Impact2e_AmE_LF_StudentWorksheets_AnswerKeys_Unit06.pdf` (15 pages; source has a populated digital signature, so testing used a temporary unsigned working copy).
- Page 10: all three `Answers will vary.` Span proposals were reassigned to their corresponding question paragraph proposals.
- Structure tree: all three answer notices are real `/Span` children at `Document/Sect/L/LI/LBody/P/Span`.
- Paragraphs: 355; `/P` elements with `/ActualText`: 0.
- Spans: 199; all 199 retain `/ActualText` and MCID references.
- ParentTree: 15 page keys, 910 slots, 0 null slots, 0 orphan targets.
- Structure warnings: 0.
- Text parity: passed on all 15 pages.
- Visual parity: pixel-identical on all 15 pages.

The original signed PDF remains unchanged. The tagged test output does not retain the source digital signature.

## v0.6.58 — Repeated-word occurrence matching

### Changes
- Added ordered text-object-to-trace alignment for PDFs where many Tj/TJ runs are painted within one BT/ET object or are aggregated by MuPDF into one trace span.
- Each text object is aligned monotonically against its physical trace occurrences. The page-level trace cursor prevents a later identical word from stealing an earlier occurrence.
- Inline `/Span` proposals are processed before their paragraph/container parents, so a paragraph cannot consume the exact glyph range intended for its child Span.
- Existing page-and-coordinate occurrence IDs remain the semantic source of truth. Ambiguous or unresolvable proposals continue to be flagged for review rather than assigned by text equality alone.
- Existing ActualText values are unchanged. Paragraph `/P` ActualText remains removed under the v0.6.55 policy.

### Regression tests
- Same word in a word bank and a lower answer column.
- Same word painted in different source order and visual order.
- Repeated word across list and paragraph content.
- Multiple identical fragments within one aggregated trace/text object.
- Form XObject copy does not steal a direct page-level occurrence.
- Span child gets first claim on the exact source glyph range.

### Full test suite
- 248 passed
- 1 skipped

### Real PDF validation
Input: `Impact2e_AmE_LF_StudentWorksheets_AnswerKeys_Unit06.pdf` (15 pages; tested using a temporary unsigned copy because the source contains a digital signature).

- Text parity: passed on all 15 pages.
- Visual parity: pixel-identical on all 15 pages.
- Page 12: 21 answer Span elements written; repeated word occurrences use separate glyph positions.
- Page 12 word-bank `bank` remains a paragraph occurrence at y≈176pt; the answer `bank` is a child Span at y≈427pt.
- Structure elements: 1,159.
- Paragraphs: 385; paragraphs with `/ActualText`: 0.
- Spans: 199; all 199 retain `/ActualText` and have MCID references.
- ParentTree: 15 page keys, 921 slots, 0 null slots, 0 orphan targets.
- Structure warnings: 0.

The writer still reports some unmapped/review proposals elsewhere in the document. This release does not claim that every proposal on every page has been resolved.

## v0.6.57 — Do not tag underline paths when response text exists

Filled responses on underlines are now excluded from vector/Form path tagging. Only the answer text receives the semantic `/Span`; the underlying rule is not separately wrapped. Empty response lines remain eligible for blank path tagging. Added regression tests.

## v0.6.56 — Text-first response-line Span geometry\n\nFilled answer words written on response underlines now use native answer glyph coordinates as the Span bbox, while keeping the underline separately as detection evidence. Empty response lines continue to use their underline geometry and Blank ActualText. Added filled/empty regression tests.\n\n## v0.6.55 — Paragraph ActualText policy correction\n\nRemoved `/ActualText` from all paragraph (`/P`) structure elements in the central PDF writer. Existing `/Span` ActualText is preserved unchanged. Added an end-to-end regression test for the policy.\n\n## v0.6.54 — Global Span marked-content writer correction

- Generalized the central text-run splitter so every eligible child `/Span` proposal can be materialized inside its owning paragraph/list/table text run, not only legacy ActualText enclosure sources.
- Partial Span text can no longer claim an entire neighboring text-show run merely because it covers 45% or more of that run. A Span owns a whole run only when its visible text matches the whole run; otherwise the writer splits the exact character range.
- Added exact `character_range` support for inline Span proposals when the parent proposal matches the source text-show run. This keeps repeated identical words occurrence-safe; geometry remains the fallback, and ambiguous occurrences are not guessed.
- Preserved the existing `/ActualText` calculation and detector semantics. Visual-only controls, empty blank responses, and list-bullet markers remain on their dedicated writer paths.
- Added a page-level Span audit: reports total, written, intentionally unmarked, and unmapped Span proposals. Unmapped proposals now produce explicit warnings instead of silently falling back to ordinary paragraph text.
- Added regressions for a generic child Span, a high-overlap partial Span, and repeated words within one text-show run.
- Full suite: **269 passed, 1 skipped, 8 subtests passed**.

## v0.6.53 — Word-bank instruction and repeated-occurrence isolation

- Recognize the exact instruction wording `Use the words from the box` (and singular/plural variants) as a `word_bank_completion` activity, alongside the existing `in the box` phrasing.
- Preserve the instruction paragraph and word-bank row as separate paragraph proposals under the exercise prompt; do not concatenate the word bank into the instruction.
- Added regression coverage proving repeated answer words such as `camp` and `club` retain independent spatial occurrence IDs in the word bank and lower sentence-answer regions.
- No change to Match-the-Following classification or general list/paragraph grouping rules.
- Added an end-to-end synthetic PDF regression: repeated `camp` and `club` occurrences remain in their correct upper/lower regions after tagging, with text/visual parity and a clean ParentTree audit.
- Full suite: 266 passed, 1 skipped, 8 subtests passed.

## v0.6.52 — Support validated horizontal match connectors

- Accept long horizontal connector strokes as pairing evidence when their endpoints map to valid left/right item rows and they complete a unique one-to-one connector graph.
- Keep the strict activation gates unchanged: explicit Match heading, two distinct marked columns, consecutive markers, equal counts, and complete one-to-one mapping. A horizontal line alone still cannot trigger matching.
- Added regression coverage for a mixed diagonal/horizontal connector graph.
- Tested the 12-page Unit 7 answer-key PDF: page 8's five matches were confirmed (1→e, 2→a, 3→c, 4→b, 5→d); page 2's more complex fill-in-and-match layout safely fell back rather than guessing.
- Full suite: 263 passed, 1 skipped, 8 subtests passed. End-to-end tagged PDF generated with valid ParentTree audit.

## v0.6.51 — Safer Match-the-Following validation

- Removed same-baseline row pairing as a fallback: visual alignment does not prove that the answers correspond, because matching worksheets often shuffle the right-column answers.
- Require a complete native connector mapping before creating answer ownership inside individual `LI` items; partial connector graphs and unconnected columns fall back without guessed pairings.
- Stop the matching region at numbered exercise instructions even when the marker has no period (for example, `2 Circle.` or `4 Complete...`).
- Reject image-only left entries until native Figure-to-number ownership is implemented, preventing empty numbered markers from being mistaken for text questions.
- Added regression tests for row-alignment false matches, image-only rows and exercise-boundary handling.

Validation on the supplied 13-page worksheet: page 2 (image-to-word, no native connector graph) falls back; page 8 (text columns, no connector graph) falls back; page 12 (one example connector only) falls back. This is intentional: no incomplete or guessed mapping is emitted. Full PDF generation was blocked because the uploaded PDF contains an existing inconsistent tag structure; the application correctly refused to rewrite it.

Automated validation: 262 passed, 1 skipped, 8 subtests passed.

## v0.6.50 — Strict Match-the-Following structure

- Added `app/services/tag_rules/match_following.py` as an isolated high-confidence exception before generic list and paragraph rules.
- Requires an explicit Match heading, two spatially distinct columns, consecutive numbered left items, consecutive lettered right answers, equal item counts, and a verified one-to-one pairing.
- Native diagonal vector connectors can resolve crossed relationships. When no connectors exist, only strict same-baseline one-to-one pairs are accepted. Partial, ambiguous or conflicting connector graphs fall back to existing rules.
- Confirmed left items are represented as `L > LI > Lbl + LBody`; the associated right answer is represented as `P > Span` inside the same `LBody`.
- Only confirmed left/right row lines are withheld from generic list/paragraph classification. The exercise heading and all unrelated page content remain in the normal pipeline.
- Added negative regressions proving that connector lines alone, a missing heading, a one-column list and unequal item counts do not trigger the exception.
- Image-only left-side items are not yet fully supported because their connector endpoint must be associated with a native Figure region; such layouts remain on the existing tagging path.

Validation: 231 tests passed, 1 skipped. Python compile validation passed.

## v0.6.49 — Section-aware repeated-text ownership

- Added `app/services/section_detector.py` to identify numbered activity sections from native text anchors and child regions from native rectangle drawings, ruled panels, detected Table proposals and large image placements.
- Added stable page-local `section_id` and `region_id` ownership metadata to native word occurrences, text lines and semantic proposals.
- Applied section and region constraints before exact ordered token-sequence matching, so matching phrases in a Read card, Partner A panel and Partner B panel cannot consume one another's physical word occurrences.
- Added conservative review handling for broad proposal boxes crossing multiple sections/regions and for overlapping region candidates.
- Extended proposal QA CSV and analysis report with section/region identities and detection counts.
- Added synthetic Unit 8-style regression tests covering activity headings, Partner A/B panels, same phrase in three regions, no-heading fallback, and broad cross-section proposals.
- Existing semantic structure rules and PDF writer hierarchy are unchanged; section IDs are analysis constraints, not new PDF `Sect` elements.

Validation: section/occurrence focused tests passed. Full-suite results are recorded in `docs/RELEASE_VALIDATION_V0_6_49.md`.

## v0.6.48 — Sequence-safe repeated text occurrence ownership

Repeated words and phrases are now matched to physical page occurrences using exact ordered token sequences and local geometry. Broad proposals containing multiple identical copies are marked ambiguous rather than selecting the first visual match. Writer-level geometry ties are not broken by source order. Added screenshot-style regression coverage for `Really?`, `Are there really`, and `Really` across cards and table cells. Full suite: 246 passed, 1 skipped, 8 subtests passed. See [repeated text occurrence mapping](docs/REPEATED_TEXT_OCCURRENCE_MAPPING.md) and [v0.6.48 release validation](docs/RELEASE_VALIDATION_V0_6_48.md).

## v0.6.47 — ActualText tick and cross integration

- Added native Unicode glyph and compact vector-path recognition for tick/check and cross/X marks in black, red and pink.
- Reconstructed multi-stroke vector marks from their original path operations and added writer matching so all strokes receive one occurrence-specific `/Span` with the legacy ActualText wording.
- Mapped each mark to one nearby same-row semantic owner; ambiguous ownership and mixed texttrace glyph runs remain review-only.
- Suppressed marks already contained in an existing `checkbox_control` Span so the checkbox state is not announced twice.
- Added per-page/document detection metrics and regression tests for mark semantics, path grouping, owner ambiguity, checkbox suppression, text parity, pixel-identical visual parity and ParentTree integrity.
- Real Unit 7 check: 18 tick/cross candidates; 14 were already represented by checkbox controls and suppressed; 4 separate instruction ticks remained candidates; no crosses were present. The populated Enfocus Preflight signature caused the writer to correctly skip rewriting the source.
- Validation: 218 passed, 1 skipped; Python compilation passed.

See `docs/ACTUAL_TEXT_PHASE_5.md` and `docs/RELEASE_VALIDATION_V0_6_47.md`.

## v0.6.46 — ActualText circle, oval and rounded-rectangle integration

- Ported the legacy red/pink vector enclosure rules for small answer circles, horizontal ovals and rounded rectangles into `app/services/actual_text/enclosures.py`.
- Small answer circles resolve one complete word or one option letter using word-level geometry, preventing neighbouring letters from being swept into a small circle's bounding rectangle.
- Ovals and rounded rectangles reconstruct one visual text row from native glyph centres. Multi-row enclosures remain review-only.
- Each enclosure must map to one physical glyph occurrence and one existing semantic parent. Different words in the same texttrace/paragraph can be independently enclosed; two shapes claiming the same glyphs are both sent to review.
- Red/pink text already described by a shape is suppressed to prevent duplicate announcement. If a shape overlaps a more precise underline or strikethrough span, the shape is sent to review.
- Added writer split sources for all three enclosure types, retaining the existing ASCII `Tj`/`TJ` byte and kerning safeguards.
- Real Unit 7 check: six shapes found and visually confirmed on page 2 (five ovals around answer choices and one small circle around `cut`). The PDF has a populated Enfocus Preflight digital signature, so the application correctly skipped rewriting it.
- Synthetic end-to-end tests verify circle, oval and rounded rectangle ActualText, repeated occurrence selection, multi-word phrases, same-parent distinct shapes, conflicting shapes, mark precedence, text parity, pixel-identical visual parity and ParentTree integrity.

See `docs/ACTUAL_TEXT_PHASE_4.md` and `docs/RELEASE_VALIDATION_V0_6_46.md`.

## v0.6.45 — ActualText strikethrough and replacement integration

- Added native red/pink vector strikethrough detection based on mid-glyph vertical intersection, separate from underline detection.
- Extracted only the crossed glyph range, preserving the exact occurrence bbox and paint-sequence mapping for partial text-show splitting.
- Matched a nearby red/pink correction above the crossed text only when geometry, one-to-one candidate ownership, and independent unique semantic-parent mappings are confirmed; the two parent proposals may differ for separate annotation blocks.
- Paired correction ActualText describes the crossed word/text and its replacement. The separate red correction run receives a whitespace ActualText Span so the correction is not announced twice.
- Ambiguous, conflicting, unsupported or unowned cases remain review-required; ordinary red underline rules are not reclassified as strikes.
- Added writer support for strikethrough and replacement ActualText split sources. Existing red/pink text and underline behaviours remain enabled.

## v0.6.44 — Integrate ActualText red/pink text and underline detection

- Ported the legacy Actual Text Tagger red/pink colour-family semantics into `app/services/actual_text/`.
- Detects red/pink visible text from native PyMuPDF texttrace glyphs and creates independent `/Span` proposals with the legacy response-description wording. `Answers will vary` notices retain their original wording.
- Splits PyMuPDF traces into visual baseline/column runs before classification so many answer lines inside one trace are not merged into a single ActualText occurrence.
- Detects simple red/pink horizontal vector underlines and maps them to the exact glyph boxes, including a single-character part of a repeated word.
- Matches every detection to an existing semantic parent. Red answers inserted into a printed blank may use a narrowly bounded paragraph-baseline geometry match; ambiguous or unmatched content is review-only.
- Extended the writer to isolate the exact source glyph range for supported ASCII `Tj`/`TJ` text runs while preserving original encoded bytes and numeric kerning adjustments. Unsupported encodings remain reviewable instead of being re-encoded.
- Added regressions for repeated words, one-letter underlines, multiline colour traces, blank-slot answers, ambiguous ownership, ParentTree integrity, text parity and pixel-level visual parity.
- Real 12-page Unit 7 analysis: 86 red/pink runs detected, 82 matched to semantic parents, 4 content candidates left for review, and 1 red stroke left for review because no glyph baseline matched. Its signed Enfocus Preflight signature caused the writer to correctly skip rewriting.
- Validation: 197 tests passed, 1 skipped; Python compilation passed.

See `docs/ACTUAL_TEXT_PHASE_1_2.md` and `docs/RELEASE_VALIDATION_V0_6_44.md`.

## v0.6.43 — Paint-sequence-safe repeated-text mapping

- Replaced page-wide greedy text-trace substring matching with verified PDF paint-sequence alignment.
- Counted nested Form XObject paint events so Form text cannot steal the geometry of a page-level text-show operator.
- Preserved internal spaces while normalizing trace characters for multi-word runs.
- Kept a unique-occurrence-only fallback when sequence mapping is unavailable; ambiguous repeated text is not guessed.
- Added an end-to-end regression for the repeated-word/Form-XObject collision.
- Validation: 205 passed, 1 skipped, 8 subtests passed; Python compilation passed.

## v0.6.42 — Match repeated phrases by individual word-occurrence windows

- Extended the position-aware text index to retain each matched native word's occurrence ID, normalized token, line identity, source indices, and individual bbox on every textual proposal. The proposal-wide bbox remains available for broad semantic geometry, but it is no longer the only positional evidence.
- Updated writer matching to compare each text-show occurrence against contiguous, candidate-specific word windows inside a proposal. A repeated phrase such as `belong to` can therefore be matched to the upper list occurrence or the lower sentence occurrence without either one borrowing the other's broad proposal bbox.
- Expanded duplicate protection from exact whole-proposal text equality to overlapping whole-phrase containment. When `belong to` is also contained in a longer sentence proposal, the writer requires positional evidence instead of falling back to the first matching string in content order.
- Added regressions for repeated phrase occurrences in separate visual regions, including reverse content-stream order, with distinct list-body and prose owners. Existing exact repeated-word, repeated-list-word, and paragraph mapping tests remain in place.
- No OCR, cloud processing, or PDF content rewriting was added. Native text and geometry remain authoritative; ambiguous matches stay conservative and reviewable.

## v0.6.41 — Fix circled exercise-number label mapping

The tag writer now recovers a standalone numeric marker run as the matching `Lbl` when a page-wide text trace points that repeated digit to an unrelated footer occurrence. Recovery requires the exact marker text, the following same-item body paragraph in the same text object, and adjacent same-baseline native word-occurrence boxes. This keeps decorative circle artwork separate while making the visible exercise numeral an actual accessible list label. Added positive and negative regression tests.

## v0.6.40 — Merge consecutive numbered-list fragments without requiring blank lines

- Added a shared post-layout reconciliation pass that merges fragments of one visually continuous numeric list when items share a semantic parent, marker indentation, consecutive numbering, and plausible vertical spacing.
- Recovers a leading standalone numeric marker when the ordinary parser starts at item 2 or later, provided same-baseline response text or an attached native blank Span confirms the item.
- Makes writing-line geometry optional for list membership. Blank-response Spans are retained only on items that actually have response rules; items without a blank line still receive their own `LI` and `LBody`.
- Rehomes adjacent and wrapped paragraph content into the matching item `LBody`, preserves item text, and updates list/item geometry and visual item order.
- Keeps distinct exercises separate by reconciling only markers under the same semantic parent and visual marker column.
- Added regressions for fragmented 1–5 lists, a recovered first marker followed by an existing 2–5 list, body-paragraph ownership, and optional blank-response spans.
- Validated against the uploaded 17-page Unit 6 worksheet: Partner A (page 5), Partner B (page 6), and Grammar exercise 1 (page 7) each produce one five-item numbered list. The separate exercise on page 6 remains separate.
- Full suite: **199 passed, 1 skipped, 8 subtests passed**. PDF text parity passed; all 17 pages are pixel-identical at 144 DPI; ParentTree has 0 null slots and 0 orphan targets. See `docs/RELEASE_VALIDATION_V0_6_40.md`.

## v0.6.39 — Inline numbered blank-response lists and table-cell ownership

Numbered writing-list detection now extracts leading numeric markers from full paragraphs and table-cell paragraphs using native PyMuPDF word-occurrence coordinates. Marker text is moved into `Lbl`; the remaining sentence text is preserved as a `P` inside that item's `LBody`, alongside the matched blank-response `Span`. The detector supports `LBody`, `TD`, and `TH` owners, keeps one list per continuous sequence, and no longer requires the first recovered marker to be `1.`. It still requires every converted item to have matching horizontal response-rule geometry, so isolated numbers are not forced into lists. Added regressions for an inline marker in a table cell and sequences beginning at `2.`.

## v0.6.38 — Complete-question and two-row multiple-choice grids

- Accept complete sentence question anchors, including long prompts ending with question marks.
- Support lowercase and uppercase A–D markers in coordinate-first grids and sequential fallback detection.
- Recognize both one-baseline four-column layouts and two-baseline/two-column layouts.
- Split multiple options in one source line using native word-occurrence coordinates so each option owns only its own words and bbox.
- Bound each option group by the next numbered question under the same selection instruction.
- Keep list parent ownership independent from the active parser stack and preserve `LBody` ownership across numeric-to-alphabetic family changes.
- Added regressions for inline marker splitting, mixed one-/two-row question groups, five questions / twenty options, and lowercase fallback choices.

## v0.6.37 — Keep separate numbered worksheet exercises in independent lists

- Treat a numbered worksheet activity prompt (exercise number followed by an instruction cue such as Read, Complete, Fill in, Circle or Unscramble) as an explicit exercise boundary.
- Close the active list stack before creating a fresh top-level `L` for the next exercise. Each exercise root contains exactly its own exercise-prompt `LI`, preventing Exercise 1 and Exercise 2 from becoming sibling items in one combined root list.
- Preserve each exercise's numbered questions as a separate nested `exercise_question_list` under its exercise `LBody`. Existing horizontal multiple-choice option lists remain nested beneath the appropriate question `LBody`; written-answer question lists retain their existing `nested_question_list` role.
- Added a regression test for two distinct exercises on the same page: a five-question horizontal multiple-choice activity followed by a five-question word-unscrambling activity. It verifies two independent root lists, one prompt item per root, five question items per exercise, and five question-owned multiple-choice lists in the first exercise.
- Applied the rule to the supplied 14-page Unit 5 answer-key PDF. Page 3 now has two independent exercise root lists, with their own question lists; the first activity retains five distinct 4-option child lists.
- The geometry/list proposal layer is changed; the generic PDF writer and existing visual content are unchanged.

## v0.6.36 — Use measured body indentation and coordinate-match detached fill-in answers

- Replaced estimated list-item body indentation with the first body-word X coordinate from the line's native position-aware word occurrences. The previous formula overestimated the body start for `1.` markers and rejected wrapped lines beginning at the actual text indent.
- Expanded explicit nested-question context to include fill-in-the-blank and complete-the-sentence exercise instructions. Consecutive numbered questions within that exercise now remain in one nested `L` when indentation, sequence and Y-gap evidence agree.
- Added detached answer reconciliation after native blank detection: an answer paragraph is consumed only when its normalized text exactly matches a filled blank's answer and its X/Y box overlaps that blank's source rule. The answer Span's matching bbox expands to include the visible answer word while original response-rule `member_bboxes` remain intact for vector-path mapping.
- Added regression tests for actual occurrence-derived indentation, four sequential wrapped questions, fill-in-the-blank context, exact-coordinate answer transfer, and non-matching distant duplicate answers.
- Reprocessed the supplied 14-page Unit 5 answer-key PDF. On PDF page 7, exercise 1 now contains one nested numbered-question list with four sibling `LI` items; each item's wrapped text is retained, and `forces`, `curve`, `pressure`, and `robots` are owned by their corresponding question's blank-response Span. Existing horizontal multiple-choice grids remain detected.

## v0.6.35 — Preserve short option labels split across TJ fragments

- Fixed PDF writer marker/body splitting when one visible option (for example `b. flight`) is encoded in a `TJ` array across multiple text-string fragments with numeric kerning adjustments between the label characters.
- Added a streaming decoder for each TJ text fragment using the active font's ToUnicode CMap or supported simple-font encoding.
- The splitter now places pre-marker kerning with the marker, moves post-marker kerning with the body, and preserves all original encoded bytes and numeric adjustments. It never decodes/re-encodes the full visible phrase.
- Added regression tests for `b. flight`, `d. weight`, and `b. skilled` patterns, plus preservation of fragment order and kerning operands.
- Reprocessed the supplied Unit 5 worksheet: all five horizontal option grids contain four separate `Lbl` markers and four answer-body paragraphs; all three previously missed options are now properly nested.
- Text parity passed; all 14 pages are pixel-identical at 144 DPI; ParentTree has zero null slots and zero orphan targets.

## v0.6.34 — Nested numbered questions with spaced response areas

- Added a guarded continuation rule for nested numbered-question lists when an outer exercise explicitly asks learners to write answers to questions. Consecutive numeric markers at stable indentation remain in one child `L` even when blank writing areas create large vertical gaps.
- Added `nested_question_list` evidence and propagated nested item geometry into the owning exercise `LI` and `LBody`. Separate-block wrapped question lines can remain with the nested question instead of being absorbed into the outer instruction paragraph.
- Added question-aware blank response ownership: response rules below each nested question are assigned to that question's `LBody`, and the next question establishes the boundary.
- Added unit and writer-level regression tests for three questions separated by response lines, including MCID/ParentTree, text-parity and visual-parity validation.
- Real Unit 5 Worksheet 3.5.2 exercise 3 output confirms one nested question list with three `LI` children; each question `LBody` owns its own prompt and response-line Span. All 14 pages preserve exact text and pixel-identical appearance; ParentTree has 0 null slots and 0 orphan targets. The existing horizontal multiple-choice grid on page 3 remains intact.
- Full suite: 182 passed, 1 skipped, 5 subtests passed; compile checks clean.
- Existing horizontal multiple-choice grid detection and the generic PDF writer remain unchanged. See `docs/RELEASE_VALIDATION_V0_6_34.md`.

## v0.6.33 — Horizontal multiple-choice grid detection

- Added `app/services/tag_rules/multiple_choice_grid.py` as a coordinate-first detector for worksheet exercises with horizontally arranged alphabetic answer choices.
- Uses an exercise-level selection instruction (for example, “Circle all the correct letters for each item”), short numbered question anchors, same-baseline clustering, left-to-right X ordering, consecutive option labels, non-empty bodies, and the next question's Y position as a boundary.
- Supports lowercase and uppercase alphabetic markers, with at least three consecutive options and explicit spacing/spread checks for distinct columns. Incomplete, ambiguous, out-of-order, or context-free rows are not promoted to nested multiple-choice lists.
- Integrates with the existing list builder: each numbered question remains an outer-list sibling; its own options become a separate child `L` under that question's `LBody`; each option receives its own `LI`, `Lbl`, and `LBody/P`. The existing generic PDF writer is unchanged.
- Uses the v0.6.32 position-aware word occurrences to separate option marker and option-body geometry. No OCR, cloud service, or model inference was added.
- Added regression tests for five numbered topics with four horizontal lowercase choices each, exercise-context requirements, incomplete/out-of-order sequences, column-spacing checks, and question boundaries.
- Real Unit 5 Vocabulary page 3 analysis identifies five question groups and five separate nested option lists, with four options under each question.
- Full PDF validation: **178 passed, 1 skipped, 5 subtests passed**; `compileall` clean. The uploaded 14-page Unit 5 PDF produces five separate question-owned option lists on PDF page 3; text parity and 14/14 pixel-level visual parity pass; ParentTree has 0 null slots and 0 orphan targets. See `docs/RELEASE_VALIDATION_V0_6_33.md`. PDF/UA conformance is not claimed.

## v0.6.32 — Shared position-aware text occurrence index

- Added `app/services/position_aware_text.py` as a common coordinate-aware evidence layer for every selectable word occurrence.
- Assigns a unique page-local occurrence ID, normalized token, PDF-point bbox, center point, and source block/line/word indices. Identical words at different positions are never deduplicated.
- Attaches word occurrence IDs to native line records and semantic proposals for paragraphs, headings, list labels/bodies/items, table cells and inline answer spans.
- Resolves occurrence ownership by semantic leaf priority and geometric specificity; equally ranked ties are marked ambiguous rather than guessed.
- The writer prefers the tighter occurrence bbox over a broad proposal bbox when comparing text-trace candidates.
- Adds proposal CSV diagnostics (`position_bbox`, occurrence count/IDs and match status) and page/document-level occurrence audit summaries.
- Adds regression tests for repeated `Read.` / `Which` words in the real Unit 5 worksheet, independently positioned instructions, headings and answer spans.
- The module is analysis-only: it does not change visible PDF text, rewrite content streams, or replace the existing semantic rules/writer.

## v0.6.31 — Position-aware mapping for repeated text occurrences

- Added PyMuPDF text-trace character geometry to the PDF writer so each proposal is matched to the visible occurrence at its own page coordinates, not merely the first equal string in a text-show object.
- Repeated identical text proposals now require positional evidence when their structure owners differ. If the PDF's text encoding cannot be aligned to trace geometry, ambiguous occurrences are left for conservative fallback tagging and review rather than being assigned to the wrong paragraph/list/table location.
- Added writer-level regression PDFs for repeated words in a Table/TD/P versus paragraph and in an L/LI/LBody/P list versus paragraph. In each case the lower occurrence is emitted first in content-stream order while the upper occurrence belongs to a different structure parent. Both outputs preserve the correct parent/position mapping.
- Preserved original text-show operators and visual appearance; the trace is analysis-only and does not rewrite PDF text.
- Full suite: 170 passed, 1 skipped, 5 subtests passed. Unit 8 (16 pages): text parity passed; all pages pixel-identical at 144 DPI; 0 untagged visible text characters; ParentTree null slots 0; orphan targets 0.

## v0.6.30 — Staging directory recovery for Windows PDF jobs

- Fixed a Windows processing failure where a staging directory could disappear between directory creation and opening the unsigned working-copy or empty-structure working-copy PDF.
- Added a narrow three-attempt retry that recreates the destination parent only when the file open itself raises `FileNotFoundError`; PDF serialization errors are not retried or suppressed.
- Added a regression test that deliberately removes the staging directory between parent creation and opening the unsigned working-copy file, then verifies that processing recovers and creates the copy.
- Updated the backend, launcher, browser guard, health endpoint expectations, and Windows installer/start labels to v0.6.30.
- Existing PDF tagging, signature-safety, source-preservation, and output-validation rules are unchanged.

## v0.6.29 — Multiple-choice options nested under their question

- Fixed release packaging version drift: the Python launcher, browser-side backend guard, web version label, and Windows start/installer scripts now all identify v0.6.29. Added a regression test that checks these entry points against the backend version.
- Extended the existing `app/services/tag_rules/list.py` recognition and list-tree construction; no parallel list pipeline or new structural role was introduced.
- Recognizes a numbered question followed by at least three consecutive uppercase consecutive uppercase option markers beginning with A (A-C or longer) with non-empty bodies, question/selection-prompt context, nearby vertical spacing and coherent option alignment.
- Forces the answer-choice `L` to be a child of the owning question's `LBody`, even when option markers use the same x-position as the question marker. The next numbered question remains a sibling `LI` in the outer questions list.
- Supports option marker and body text extracted in separate source blocks when their baselines and horizontal geometry establish the relationship. Marker and option text retain separate `Lbl` and `P` targets.
- Allows a bold numbered worksheet prompt into the outer question list only for a recognized Choose/Select/Circle/Answer prompt with a complete option sequence. Other bold worksheet instructions retain their existing exclusion.
- Incomplete or malformed A/B/C sequences, chart/matching labels and bold non-choice instructions remain reviewable paragraph content rather than fabricated nested list items.
- Added list-rule tests for proposal ancestry, same/indented x positions, multiple question groups, split source blocks, chart/matching/isolated/missing-body/bold-prompt boundaries, and a writer-level generated-PDF structure/MCID/ParentTree/text/visual parity check.
- Focused validation: `python -m pytest -q -p no:cacheprovider tests/test_tag_rules.py tests/test_mvp.py::ListStructureWriterTests` — 33 passed, 2 subtests passed.
- Full suite: `python -m pytest -q -p no:cacheprovider` — 166 passed, 1 skipped, 5 subtests passed.
- Unit 8 and Unit 3 regression PDFs: text parity passed; visual parity passed on all 16 pages of each file (maximum channel delta 0 for Unit 8 and 1 for Unit 3); untagged visible text 0; ParentTree null slots 0; orphan targets 0; no false multiple-choice child lists detected in either document.
- PDF/UA conformance is not claimed.

## v0.6.28 — Table-first detection and single-owner cell content

- Reordered page analysis so table geometry is detected before list/paragraph classification.
- Added line-level exclusion for text baselines inside detected TH/TD cells. When an instruction and a chart share a PDF text block, only the cell-owned lines are withheld; the instruction remains eligible for list and paragraph rules.
- Added a table ownership reconciliation stage. A table is attached to its nearest suitable exercise LBody; each populated TH/TD receives one nested P; the TH/TD itself is text-neutral; empty cells remain represented without fabricated text.
- Reconstructed spaces between pdfplumber cell-character fragments using their measured x-gaps.
- Sorted table rows by visual top-to-bottom geometry before creating TR/TH/TD proposals and creating the structure skeleton before text MCIDs are serialized.
- Added per-cell text-show reuse limits, hyphen-aware/case-sensitive matching, and complete P-level /ActualText for table-cell paragraphs. This prevents repeated words in different cells/tables from being claimed by the wrong cell and preserves spacing when cell text is split across operators.
- Added three focused table-first regression tests, including a generated numbered-exercise/four-column-table PDF fixture.
- Full suite: 160 passed, 1 skipped, 3 subtests passed.
- Unit 8 (16 pages): text parity passed; 16/16 pages pixel-identical at 144 DPI; 2 page-9 tables attached under their exercise LBody; 20 table-cell text lines excluded from list/paragraph rules; 16 cell paragraphs created; untagged text characters 0; ParentTree null slots 0; orphan targets 0.
- Unit 3 (16 pages): text parity passed; all pages pass configured visual parity (maximum channel delta 1; 1/16 pages strictly pixel-identical); untagged text characters 0; ParentTree null slots 0; orphan targets 0.
- Both outputs remain `tagged_with_review_items` because other semantic review items (notably meaningful Figure Alt text and some visual/vector classifications) remain. PDF/UA conformance is not claimed.

## v0.6.24 — Conservative heading classification

- Fixed false H2 promotion of normal paragraphs when a paragraph aggregate contained one bold line or bold inline fragment.
- Line-level font size now uses the median of visible span sizes; a line is classified as bold only when all visible text spans are bold.
- Paragraph aggregates use median line size and require consistent typography before being considered as headings.
- Removed the permissive short-bold-line H2 path (size ratio 1.08); H2 now requires stronger size contrast and stable, uniform typography.
- Ordinary sentence text ending with punctuation and common worksheet instructions (Read, Write, Complete, Match, Fill in, etc.) remain paragraph content rather than headings.
- Very large worksheet section titles remain eligible for H1, including titles with mixed bold/regular styling such as “Unit 8 Unit Opener”.
- Regression suite: 157 passed, 1 skipped, 3 subtests passed.
- Revalidated 16-page Unit 8 and Unit 3 PDFs: text parity passed; built-in PyPDFium visual parity passed on all pages (Unit 8 exact; Unit 3 within one RGB level); ParentTree null slots 0 and orphan targets 0. Both outputs remain `tagged_with_review_items`; PDF/UA conformance is not claimed.

## v0.6.23 — Fill-in-the-blank list fragments and answer-line association

- Fixed mapping for text-show fragments that begin with punctuation (for example, the period and following sentence text after an inline blank). Each source fragment now maps to its unique occurrence inside the same `list_body_paragraph` proposal, so pre-blank and post-blank text remains under the same `L > LI > LBody > P` hierarchy.
- Normalized non-printing ASCII separator characters as spaces during text matching. Original PDF text-show operators and encoded glyphs remain unchanged.
- Prevented bold numbered worksheet instructions such as `2 Read. Unscramble...` from being parsed as answer-list items. The prompt and word bank remain outside the four-item answer list.
- Tightened blank-answer association using baseline proximity plus horizontal centering. The continuation text `their community.` on the next visual line is no longer mistaken for an answer written on the underline; genuine answer-key text aligned over a rule remains recognized.
- Added six regression tests covering prompt-vs-list classification, four fill-in-the-blank items, punctuation-leading and control-separator text fragments, false answer association, and preservation of a real answer.
- Full test suite: 151 passed, 1 skipped, 3 subtests passed.
- Unit 8 16-page validation: text parity passed; all pages pixel-identical at 144 DPI; 612 text-show operators; zero untagged text-show operators; ParentTree null slots: 0; orphan targets: 0.
- Unit 3 16-page regression: text parity passed; visual parity passed within the configured one-channel-level tolerance; ParentTree null slots: 0; orphan targets: 0.
- Writer status remains `tagged_with_review_items`; Figure Alt text, vector drawing semantics, and other flagged items still require review. PDF/UA conformance is not claimed.

## v0.6.22 — Tolerant raster parity for harmless PDFium rounding

- Kept v0.6.21 paragraph, multi-column, cross-object matching and text-coverage changes.
- Updated visual parity to tolerate a maximum per-channel RGB delta of 1 (out of 255), while still failing any larger render difference. Strict pixel identity remains separately recorded; it is no longer incorrectly required when differences are limited to one-level antialias/quantization rounding.
- Added unit tests proving that one-level differences pass and two-level differences fail.
- Tested the 16-page Unit 3 worksheet: all text-show characters are either structurally tagged or recognized as footer artifacts; untagged direct text-show characters: 0.
- Page rendering comparison: all 16 pages within RGB tolerance 1 at 144 DPI; maximum observed channel delta: 1. Text extraction parity passed.
- The output remains tagged with review items: Figure Alt text and unclassified vector drawings need manual semantic review. PDF/UA conformance is not claimed.

## v0.6.22 — Two-column reference chart and cross-object text coverage

- Added page-wide multi-column evidence across independent PDF text blocks. Repeated x anchors on at least three paired baselines prevent adjacent columns from being merged into one paragraph.
- Added conservative recognition of framed two-column reference charts using an outer panel, a header separator, recurring text anchors, and paired baselines. One-column Partner A/Partner B exercise panels remain ordinary exercise content.
- Inferred table structure is `Table > TR > TH/TD > P`; cell paragraphs may map across multiple original PDF text objects while remaining one logical paragraph.
- Fixed duplicate-phrase region matching so a later short proposal cannot steal a substring from an earlier, longer proposal at a different visual position.
- Prevented `/ActualText` on a logical paragraph from overriding separately tagged inline Span children when the same P is assembled from multiple proposal fragments.
- Added a stack-aware direct-page text-show coverage audit that correctly follows outer MCIDs through nested non-MCID `/Span` marked content.
- Regression suite: 143 passed, 1 skipped, 3 subtests passed. Full 16-page worksheet: text parity passed; all pages pixel-identical at 144 DPI; ParentTree null slots 0 and orphan targets 0. Page 5: one inferred 2-column reference table (4 rows, 8 cells, 8 nested paragraphs), both lower exercise panels rejected as tables, and zero untagged direct text-show payload characters.
- Writer status remains `tagged_with_review_items`; review items elsewhere still require human review. This validation does not claim PDF/UA conformance.

## v0.6.20 — One content item per logical paragraph

- Fixed the PDF writer, not just the paragraph detector: multiple text-show operations mapped to the same paragraph are now wrapped by one marked-content sequence and one MCID/MCR when the run contains no separately tagged inline semantics.
- The writer stores the normalized complete paragraph in `/ActualText` on that `/P`, so the structure exposes the complete phrase as one logical text item instead of separate per-line content items. Original text positioning, line wrapping, and rendered appearance are unchanged.
- The coalescing applies to ordinary paragraphs and list-body paragraphs. It is deliberately skipped when runs contain inline blank/checkbox/punctuation candidates or a separate list marker, preserving nested Span and Lbl semantics.
- Added a regression test asserting that a multi-line paragraph has one `/P`, one MCID/MCR, one continuous `/ActualText` string, and unchanged page text.
- Validation on `Impact2e_AmE_L3_StudentWorksheets_Unit08.pdf`: the target paragraph on page 1 now has exactly one MCR under its `/P`; the complete paragraph is stored as one `/ActualText` string. All 16 pages are pixel-identical to the source at 144 DPI and text extraction matches exactly. ParentTree null slots: 0; orphan targets: 0. Automated suite: 137 passed, 1 skipped, 3 subtests passed. Writer status remains `tagged_with_review_items`; human review is still required for unrelated items.

## v0.6.19 — Reconstruct worksheet paragraphs split by inline blanks

- Updated `app/services/tag_rules/paragraph.py` to reassemble same-baseline text fragments from a single PDF text block before evaluating the next visual line. This covers worksheet sentences interrupted by fill-in-the-blank spaces and separate text-show runs.
- Allowed the next wrapped line to continue when its x-coordinate shifts because the preceding visual line contained multiple inline fragments, or when continuation wording and normal line pitch support the flow.
- Preserved the repeated-column annotation guard so two-column word banks and compact grids remain separate.
- Added a regression test reproducing the fragmented worksheet exercise on page 7 of the supplied Unit 8 PDF; it now produces one 15-fragment list-body `/P` instead of multiple `/P` elements.
- Full automated suite: 136 passed, 1 skipped, 3 subtests passed.
- End-to-end validation on the 16-page supplied Unit 8 PDF: text parity passed; all pages pixel-identical at 144 DPI; ParentTree null slots: 0; orphan targets: 0. Output remains `tagged_with_review_items` because existing review items (including Figure Alt text and conservative vector/blank detections) are intentionally not auto-resolved. PDF/UA conformance is not claimed.

## v0.6.18 — Phase 2.1 PP-DocLayoutV3 benchmark adapter (experimental)

- Added an optional, analysis-only PP-DocLayoutV3 adapter using the official PaddleOCR `LayoutDetection` interface. PaddleOCR is imported lazily and is not required by normal application startup or PDF tagging.
- Added PDF page rendering, page-local region predictions, confidence/label/order retention, segmentation polygon support, mapping from rendered pixels back to PDF points (including rotated pages), native text/drawing diagnostics, overlays, timings, and a JSON report.
- Added `tools/benchmark_pp_doclayoutv3.py`, an isolated Phase 2 requirements file, Windows environment setup helper, and a detailed installation/benchmarking guide.
- Kept model outputs out of the semantic tag rules and `tag_writer.py`; the source PDF is never modified.
- Added 6 mocked-model regression tests for output normalization, invalid detections, coordinate mapping, analysis artifacts, and no source-PDF modification.
- Real PP-DocLayoutV3 inference is not claimed as completed in this container because PaddleOCR/PaddleX/PaddlePaddle are not installed here. A Windows NVIDIA run remains an acceptance gate.

## v0.6.17 — Repository documentation

- Added `AGENTS.md` with contributor/coding-agent instructions, PDF correctness invariants, security constraints, Windows terminal commands, and required test workflow.
- Added `ARCHITECTURE.md` describing runtime entry points, the analysis/rule/writer pipeline, module ownership, validation, workspace, dependencies, and extension guidance.
- Expanded `README.md` with copy-ready Windows terminal commands for setup, launch, single-PDF CLI processing, tests, and compile checks.

## v0.6.17 — Numbered blank-response lists

- Added a geometry-aware reconciliation pass in `app/services/tag_rules/list.py` after native blank detection. Standalone sequential numeric marker text such as `1.` is promoted only when each marker has a corresponding horizontal PDF response-rule path.
- Builds the requested hierarchy under the owning exercise body: `L > LI > (Lbl + LBody > Span)`. Every numbered response has its own `LI`, `Lbl`, `LBody`, and `Blank` Span; two or more drawn writing rules for the same answer are retained as multiple path MCIDs under that item's single Span.
- Fixed writer matching for standalone number labels emitted as `\n1.` at the end of a preceding text object: surrounding run whitespace is ignored for matching, so the visible number is marked under its own `Lbl` rather than falling back to `P`.
- Removes the marker-only P proposals and the former aggregate blank Span only when all items in the sequence are matched. Unmatched or partial geometry remains on the existing blank-tagging path; isolated numbers without answer-rule evidence are not forced into lists.
- Applied to the Unit 6 Student Worksheets PDF: page 1 produces one 8-item nested list; page 2 produces one 8-item nested list; page 12 produces three nested 3-item lists, each with two writing-rule paths per answer Span.
- Added synthetic regression tests for per-item structure, multi-line answer areas, conservative rejection without answer-line geometry, and leading-newline label mapping. Full-document writer and ParentTree validation are recorded in `docs/RELEASE_VALIDATION_V0_6_17.md`.
- Final validation on the 17-page Unit 6 source: 129 tests passed, 1 skipped, 3 subtests passed; all 17 pages passed text parity and were pixel-identical at 108 DPI; ParentTree null slots and orphan targets: 0.

## v0.6.16 — Cross-page paragraph continuity

- Updated `app/services/tag_rules/paragraph.py` so cross-page paragraph stitching considers the page's actual text-content bounds as well as physical page margins. Paragraphs no longer have to end within the former fixed 72 pt / 10% bottom band.
- Relaxed cross-page horizontal alignment and font-size tolerances to accommodate small page-to-page coordinate shifts; embedded subset font prefixes are normalized before comparing typefaces.
- Expanded the first-content region on the following page and made explicit continuation connectors case-insensitive (for example, `However` and `And`).
- Preserved a safeguard against merging a complete standalone paragraph with a new uppercase paragraph when no continuation evidence exists.
- Added regression tests for large-margin page breaks, uppercase continuation connectors, font subset names, and separate paragraphs. Added an end-to-end generated-PDF test confirming one `/P` with MCIDs on both pages and no ParentTree orphan targets.
- Full automated test suite: 126 passed, 1 skipped, 3 subtests passed.
- Known follow-up: number-only ordered markers such as `1.` followed by a separate drawn response line are still not promoted to `L > LI > Lbl > LBody`; this is a separate list/blank-association issue and was intentionally not changed in this paragraph-only update.

## v0.6.15 — PyMuPDF-only Figure detection

- Removed OpenCV completely from the Figure-tagging path: no raster fallback, pixel confirmation, contour analysis, or OpenCV-derived boundary/region proposal can create or influence a Figure.
- Figure classification, placement geometry, repeated-image occurrence tracking, safe one-image Form handling, and connected vector organizer detection use PyMuPDF-native PDF evidence and the writer's exact content-operation mapping only.
- If native PDF evidence cannot safely map an image or diagram to a source content operation, the Figure rule leaves it for manual review rather than guessing from rendered pixels.
- Kept OpenCV installed and unchanged for independent non-Figure visual rules, including blank lines/boxes, arrows, and circled marks. PyMuPDF image bboxes remain available to mask embedded illustrations from those unrelated rules.
- Removed the former OpenCV image-confirmation diagnostics; native image inventory and occurrence geometry are the only Figure evidence.
- Added a regression test that disables the OpenCV detector while processing a native image and confirms that one Figure, its MCID, text parity, visual parity, and ParentTree mapping are still produced.
- Preserved existing direct-image, repeated-placement, image-only Form, vector diagram, and image-Link handling.
- The release is not a PDF/UA conformance certification; meaningful Figure Alt text still requires human review.

## v0.6.14 — PyMuPDF-first Figure detection

- Isolated Figure classification and serialization in `app/services/tag_rules/figure.py`; existing blank, list, paragraph, checkbox and footer rule modules remain unchanged.
- Used PyMuPDF native drawing geometry to identify connected vector graphic organizers: at least four cubic ellipse nodes connected by at least three endpoint-to-ellipse line connectors are grouped as one Figure.
- Each detected organizer is written as one `/Figure` StructElem with multiple MCR children, one for each mapped source path operation, preserving the original vector artwork.
- Reworked direct image tagging to create a separate Figure for each displayed `/Do` placement, including repeated uses of the same image resource.
- Added conservative Form XObject support: only a Form whose complete nested content is exactly one image placement, with no text or other vector painting, is automatically tagged as a Figure. More complex Forms are left for review.
- Added a conditional OpenCV fallback for image-only pages without extractable text or native image inventory. OpenCV regions are review-only unless they can be mapped to a real PDF content operation; internal pixel edges are not treated as Figure boundaries.
- Preserved the rule that ordinary images have Figure/MCR associations and no OBJR; only genuine actionable Link annotations receive a separate Link/OBJR relationship.
- Added regression tests for connected vector organizer graphs, rejecting a simple table/unconnected shapes, repeated placements of the same image, and a single-image Form XObject.
- Release test on the 7-page Process Writing worksheet: one Figure on page 1 (5 nodes, 4 connectors) and one Figure on page 2 (7 nodes, 6 connectors); no additional diagram Figures on pages 3–7.
- Text extraction parity passed. All 7 output pages were pixel-identical to the untagged test source at 144 DPI. ParentTree orphan targets/references: 0.
- The uploaded `(1).pdf` copy was already tagged and was not overwritten or retagged. The writer test used the matching untagged original in the local reference material, with only its out-of-page, empty Enfocus Preflight signature widget removed from a temporary test fixture.
- Figure Alt text remains a placeholder requiring a meaningful human description before accessibility sign-off. This release does not claim PDF/UA conformance.

## v0.6.13 — Complete logical paragraph grouping (Option A)

- Confirmed the permanent paragraph rule: one complete logical paragraph is one `/P`, even when it contains multiple sentences, printed lines, or separate PDF text objects. A terminal period does not automatically split a paragraph.
- Improved `app/services/tag_rules/paragraph.py` to combine cross-block continuation based on baseline spacing, horizontal alignment, indentation, compatible typography, text flow and semantic context; punctuation is evidence only.
- Added protection for distinct paragraphs, first-line indents, new list markers, structural boundaries, columns and two-column word banks so continuation logic does not over-merge separate content.
- Preserved inline blanks and punctuation fragments within their owning paragraph; list-body and table-cell paragraphs retain their correct parent.
- Ensured the writer maps all matching text-show runs to the same paragraph StructElem rather than creating a new `/P` for every line/text object.
- Added regression coverage for multiple sentences, uppercase continuation across blocks, first-line indents, inline blanks, word-bank columns, list-body grouping and cross-page parent safety.
- Full automated suite: 118 tests passed, 3 subtests passed.
- Tested on the supplied 15-page Unit 1 Student Worksheet: page 1's nine-line introduction is one `/P` with MCIDs 18–26; text parity passed; all 15 pages were pixel-identical at 144 DPI; ParentTree orphan references: 0.
- Added the permanent paragraph rulebook and v0.6.13 release validation report.

## v0.6.12 — Recurring footer artifacts

- Added `app/services/tag_rules/footer.py` as the independent home for recurring footer identification, page-number recognition, exact footer bounding boxes, and Pagination/Footer Artifact rules.
- Uses pdfplumber native character geometry, font information and cross-page repetition; pypdf writes Artifact marked-content wrappers; PyMuPDF/OpenCV remain supporting visual evidence. No new ML model or processing pipeline was introduced.
- Detects repeated copyright/legal footer text, recognized publisher-name footer text, and isolated page-number folios. Image-only publisher logos are not automatically artifacted in this increment. Page-number values may change or reset at worksheet boundaries; isolated digit matching is validated against the exact PDF text matrix and footer bbox.
- Marks original footer content as `/Artifact` with `/Type /Pagination`, `/Subtype /Footer`, and `/Attached [/Bottom]`; visible content is preserved and receives no StructElem, MCID or ParentTree entry.
- For copyright text inside a Form XObject, only the specific footer text-show operator is wrapped. Other content in the same form, including top-of-page branding, remains untouched.
- Removed blanket bottom-band suppression from OpenCV visual detection. Only visual candidates overlapping exact confirmed footer bboxes are excluded; questions, response lines, blanks, tables and figures near the bottom remain eligible for tagging.
- Added geometry-aware page-number writer matching to prevent a page-number digit from being confused with an exercise/list number elsewhere on the page.
- Added regression tests for repeated copyright and folios, numbering resets, single-page conservatism, exact artifact properties, Form-XObject copyright matching, numeric body/footer collisions and low-page visual-content protection.
- Tested on the supplied 15-page Unit 1 Student Worksheet: 15 copyright items and 15 page-number items identified; source page-number resets are supported. Writer wrapped 15 copyright Form-XObject operations and 18 direct folio text-show operations (including three duplicate source overlays).
- Text extraction parity and pixel-identical visual comparison passed for all 15 pages; ParentTree orphan targets/references: 0.
- Footer logos/graphics without a native text cue remain unclassified and are preserved for review; the source corpus's top-positioned publisher logo is not treated as a footer.
- Full automated suite: 107 tests passed, 3 subtests passed.

## v0.6.11 — Context-aware static checkbox tagging

- Added `app/services/tag_rules/checkbox.py` as the independent home for static checkbox outline detection, checked/unchecked state inference, T/F and Yes/No column label association, contextual parent selection, and checkbox `/ActualText`.
- Registered the checkbox module in the existing rule registry and invoked it in the existing unified page-layout analysis flow.
- Detects small, thin, unfilled vector-square controls only when there is contextual evidence; lone decorative squares and common large response/table outlines are not treated as checkboxes.
- Reads state from the box interior, so an external colored focus/selection border does not create a false checked state.
- Places one checkbox Span under its existing P, LBody, TD or TH parent; it does not create a new paragraph or list item for the control.
- Writer wraps the original vector outline and any internal checkmark strokes together as one control Span. Original artwork is not redrawn or rasterized.
- Adds source-order-aware mapping for multiple text-show objects belonging to one logical paragraph, including legacy WinAnsi apostrophe normalization for proposal matching. Checkbox Spans and option-text MCIDs remain interleaved inside the same P.
- Adds regression tests for checklist rows, T/F headings and state, focus-highlight rejection, decorative-square rejection, table-cell parentage, multi-object paragraph ordering, and legacy apostrophe encoding.
- Full automated suite: 98 tests passed.
- Tested on the supplied 15-page Unit 1 Student Worksheet: six empty vector checkboxes on page 1 became six `Span` elements with `/ActualText` `Checkbox, unchecked`; all six were nested under the existing P nodes within the question's LBody.
- ParentTree orphan targets: 0. Original/tagged render comparison: 15/15 pages pixel-identical at 144 DPI.
- T/F screenshot-style association was tested in a synthetic PDF; the supplied 15-page input itself contains a checklist, not a T/F grid.
- Interactive AcroForm checkbox widgets remain fail-safe blocked rather than flattened; raster-only checkboxes require OCR/region segmentation and remain out of scope for this increment.

## v0.6.10 — Figure MCID and explicit image-link association

- Ordinary direct image XObjects are now represented by `/Figure` structure elements with page-content MCIDs.
- Removed image-object `/StructParent` and `/OBJR` children from ordinary Figures; the Figure points to the actual `Do` invocation through marked content.
- A separate `/Link` structure element is created only when an actionable `/Subtype /Link` annotation (`/A` or `/Dest`) geometrically overlaps the image.
- For clickable images, `/Link` contains the Figure and the annotation OBJR; the Figure itself retains its MCID and alternative text.
- Added regression coverage for ordinary images, clickable images, and scanned image pages.

## v0.6.9 — Context-aware blank and response-space tagging

- Added `app/services/tag_rules/blank.py` as the single home for blank detection, answer/blank semantics, response-line grouping, semantic parent selection, and empty chart-cell rules.
- Integrated the blank module into the existing registry-driven layout-analysis flow; no separate processing pipeline was added.
- Detects direct PDF vector underlines and line-like Form-XObject writing rules; the writer wraps the original source operation rather than drawing new lines or rasterizing the page.
- Associates inline blanks with `P`, list-body blanks with `LBody` when no paragraph wrapper applies, and table blanks with the owning `TD`/`TH` or its paragraph.
- Groups multiple writing lines belonging to one response region under one `Span` while preserving original visual artwork and reading order.
- Uses visible answer text for answer-key `/ActualText` where the source provides a filled response; otherwise uses concise descriptions such as `Blank` or `Blank for student response`.
- Adds contextual detection for intentionally empty response cells in charts, including the Unit 2 vocabulary chart prompt “How many have you seen before?”; ordinary empty table cells without response instructions are not tagged automatically.
- Empty table-cell response Spans are placed directly under the owning cell with `/ActualText`, without inventing a paragraph or painting a visual line; these no-MCID cases remain flagged for review.
- Added regression tests for positive/negative empty-cell prompts, inline/list/table parentage, answer text, and writer behavior.
- Full automated suite: 88 passed, 3 subtests passed.
- Tested on the supplied 16-page Unit 2 Answer Key PDF: 95 blank-response Spans (73 under P, 10 under LBody, 12 under TD/TH); pixel-identical rendering across all 16 pages; no ParentTree orphan targets.
- The input has a signed `Enfocus Preflight` signature. The derivative output does not retain the source signature; the input is never modified.

## v0.6.8 — Complete paragraph tagging rules

- Expanded `app/services/tag_rules/paragraph.py` to group visual text lines into complete logical paragraphs using source-block identity, line spacing, baseline, indentation, typography, punctuation and continuation wording.
- Kept one `P` across wrapped lines, commas, multi-sentence paragraphs and hyphenated line wraps; punctuation is evidence, not an automatic paragraph boundary.
- Preserved paragraph parentage under `Sect`, list-item `LBody`, and detected table cells (`TH`/`TD`). Multiple paragraphs remain separate `P` nodes within the same body or cell.
- Added conservative column and cross-page continuation handling; ambiguous cases remain reviewable rather than being merged by punctuation alone.
- Fixed writer region matching so a short list-body text fallback cannot steal a run that directly belongs to a larger section paragraph.
- Confirmed the actual worksheet's two-line introduction is represented by one `P` with two page MCIDs.
- Added paragraph rulebook documentation and regression coverage, including cross-page continuation inside a shared LBody and a shared table cell.
- Full automated suite: 79 tests passed.

## v0.6.7 — Dedicated list structure rules

- Consolidated all list-specific detection, grouping, marker, continuation, nesting, proposal, and writer fallback rules in `app/services/tag_rules/list.py`.
- Produces one `L` per complete list and one `LI` per detected item, with exactly one `Lbl` followed by one `LBody`.
- Preserves numeric/alphabetic labels separately from the item body; bullet `Lbl` nodes use child `Span` with `/ActualText` exactly `Bullet `.
- Keeps multiple/wrapped paragraphs inside the same `LBody` and sublists nested under the correct parent `LBody`.
- Closes a list when intervening non-list content breaks the sequence; avoids treating standalone chart labels as list items without a marker/body relationship.
- Adds safe `/ActualText` fallbacks for extracted markers and list-body paragraphs that cannot be mapped to independent source text-show operators, without changing visible page painting.
- Adds writer-level tests for `LI -> Lbl, LBody` child order, non-empty labels/bodies, nested `P -> L` order, bullet labels, and ParentTree integrity.
- Keeps the existing local-only workflow and unified PDF pipeline; the only downloadable result remains one tagged PDF.

## v0.6.6 — Modular tag-rule architecture

- Refactored text classification into independent rule modules under `app/services/tag_rules/`.
- Added a rule registry with rule listing, module replacement and optional custom proposal-rule registration.
- Kept one unified analysis pipeline and the existing PDF writer contract; OpenCV remains a supplemental visual detector in that same pipeline.
- Extracted direct-image Figure tagging and Document/Sect structure creation from `tag_writer.py` into their own rule modules.
