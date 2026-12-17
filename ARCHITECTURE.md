# Architecture — Automatic PDF Tagging v0.6.52


## Section-aware occurrence ownership (v0.6.49)

`app/services/section_detector.py` runs after native text-line extraction and table geometry detection but before line/word occurrence attachment. It creates page activity sections from numbered instruction anchors (such as `1 Read` and `2 Work in pairs`) and independent child regions from native rectangular drawing operators, reconstructed ruled panels, accepted Table proposals, and sufficiently large placed image rectangles. Each word occurrence, text line and semantic proposal receives a `section_id`; enclosed content may also receive a `region_id`.

`position_aware_text.py` applies these identities as hard matching constraints before ordered-token and geometry matching. Identical words in different activities or framed panels therefore cannot be consumed by one another. A broad proposal whose bbox materially spans multiple sections or regions is marked for review. Section IDs are matching metadata only: they do not create artificial structure elements or override the semantic parent hierarchy produced by the existing rule modules.


## Strict Match-the-Following exception (v0.6.52)

`app/services/tag_rules/match_following.py` runs before the generic list and paragraph rules. It is gated by an explicit Match heading, two non-overlapping columns, consecutive numbered left markers, consecutive lettered right markers, equal row counts, and a one-to-one pairing. Native diagonal vector segments may resolve crossed pairs; without such segments, only same-baseline pairs are accepted. Connector geometry is pairing evidence only and cannot trigger classification.

A confirmed exercise becomes `L > LI > Lbl + LBody`, with the paired right-side answer represented as `P > Span` inside that item's `LBody`. Only the confirmed left/right text rows are excluded from generic text rules. The heading and all unrelated lines continue through the existing pipeline. If any required evidence is missing or ambiguous, no special proposals are emitted and the existing rules receive the original blocks. Image-only left-side items are not yet supported by this text-row matcher.

## Multi-column worksheet tables and text coverage

The paragraph rule can annotate recurring page-wide column anchors across separate text blocks, preventing adjacent column content from being joined. The table rule includes a conservative framed two-column reference-chart recognizer; detected content is nested as `Table > TR > TH/TD > P`. The writer maps repeated text objects to the same cell paragraph and resolves duplicate text substrings using visual position. For each candidate phrase, it compares the original text-show range against contiguous per-word occurrence windows on the proposal; a proposal-wide union bbox is only a fallback when the phrase is not ambiguous. Duplicate protection also recognizes a short phrase embedded in a longer proposal. A separate audit follows nested marked-content operators in direct page streams to report tagged, artifact, and untagged text-show payloads. The audit is not a full PDF/UA validator and does not recursively inspect Form XObjects.

## 1. Product boundary

This is a local Windows application for converting one untagged PDF into one tagged PDF.

```text
One untagged PDF
      |
      v
Local browser UI (web/)
      |
      v
FastAPI upload + job API (app/main.py)
      |
      v
Single-PDF processor
      |
      +--> PDF/layout evidence analysis
      |       |
      |       +--> Independent semantic tag rules
      |       +--> Native PDF geometry and visual evidence
      |
      v
PDF structure/tag writer
      |
      v
Validation and output checks
      |
      v
One downloadable tagged PDF
```

The source PDF is not overwritten. The API accepts a single `.pdf` upload; ZIP and other formats are rejected. The browser-facing product returns a tagged PDF, not a ZIP/JSON/CSV/FDF package. Processing is local to the Windows computer; the documented release does not use cloud uploads or external AI APIs.

## ActualText Phase 1–5 integration (v0.6.47)

`app/services/actual_text/` is an analysis-only detector package for red/pink visible text, horizontal underlines, strikethroughs and correction replacements. It reads native PyMuPDF texttrace glyphs and vector drawings, then attaches occurrence-specific Span proposals to existing semantic owners. It does not reclassify the existing paragraph, list, table-cell or reading-order structures.

Phase 1–2 colour and underline detectors split same-colour traces into visual baseline/column runs. Red answers painted into a blank may attach to one paragraph through a tightly bounded spatial response-slot match. Underlines are matched to individual glyph boxes.

Phase 3 recognises a red/pink vector line as a strikethrough only when it passes through the middle of glyph boxes, not near the glyph baseline. It reconstructs only the crossed glyph characters. A red/pink replacement above the strike is paired only when horizontal overlap, vertical gap, centre alignment, one-to-one replacement use and independent semantic-parent mapping are all confirmed. The parents can be distinct proposals because correction text may occupy a separate annotation block above the original word. The combined replacement meaning is attached to the crossed-text Span; the separately painted replacement gets a whitespace ActualText Span so it is not announced twice.

The writer isolates exact glyph ranges in supported simple-font ASCII `Tj`/`TJ` operations and preserves original encoded bytes and numeric kerning operands. Repeated words are resolved by occurrence geometry and paint sequence, never by first-string matching. Unsupported encodings, unverified trace mappings, overlapping ranges and ambiguous owners remain review-only. See `docs/ACTUAL_TEXT_PHASE_1_2.md` and `docs/ACTUAL_TEXT_PHASE_3.md` for support boundaries and test cases.

Phase 4 adds native vector shape enclosures. `enclosures.py` classifies red/pink small circles, ovals and rounded rectangles using the legacy shape-specific geometry gates, then selects enclosed text by visible glyph centres. A small circle uses a single complete word token so adjacent words do not leak into the circle's bounding rectangle; option letters get the established answer-choice wording. Ovals and rounded rectangles accept one visual row and reconstruct spaces between glyph runs. Multiple rows, overlapping enclosures, ambiguous parent ownership and shape/underline or shape/strike conflicts stay review-only. Different enclosed words may share one semantic paragraph because collision identity is the glyph index pair `(trace_index, glyph_index)`, not the parent ID or trace ID alone.

The shape ActualText proposals use the same paint-sequence-aware writer splitting as earlier phases. Red text already covered by a stronger shape description is suppressed. Shape content remains vector/native selectable text only; raster-only enclosures are not included. See `docs/ACTUAL_TEXT_PHASE_4.md` for geometric thresholds and validation cases.

Phase 5 adds native tick/cross marks. `tick_cross.py` recognises compact same-colour native vector stroke clusters with local raster diagonal-coverage classification, and standalone Unicode mark glyphs exposed by PyMuPDF texttrace. Every mark must map to one unique same-row `P`, `LBody`, `TD` or `TH` owner. Multi-path marks are wrapped together by matching each original drawing operation; ambiguous owners and mixed texttrace glyph runs remain review-only. Existing checkbox controls suppress a second mark Span when the mark lies inside the control, preventing duplicate assistive-technology announcements. See `docs/ACTUAL_TEXT_PHASE_5.md` for wording and geometry boundaries.

## 2. Runtime and entry points

| Component | Responsibility |
|---|---|
| `start_windows.bat` | Activates the project virtual environment and starts the local launcher |
| `install_windows.bat` | Creates `.venv`, verifies Python 3.11+, and installs pinned runtime dependencies |
| `tools/launch_local.py` | Checks dependencies, checks port 8765 and the running app version, starts Uvicorn, waits for health, and opens the browser |
| `app/main.py` | FastAPI application, static UI hosting, upload validation, job state, background processing, status and download endpoints |
| `app/cli.py` | Command-line entry point for processing one PDF without using the browser UI |
| `web/` | Static HTML, CSS, and JavaScript frontend |
| `app/config.py` | Project/workspace paths and upload/page limits |

The local web address is `http://127.0.0.1:8765`. The launcher intentionally does not terminate unrelated processes that occupy the port.

## 3. Processing pipeline

### 3.1 Input and job lifecycle

1. The browser submits one PDF to `POST /api/jobs`.
2. The API sanitizes the filename, enforces the `.pdf` extension and configured upload-size limit, and checks for a PDF header.
3. The source is saved in a per-job local workspace.
4. A background task calls `generate_single_tagged_pdf(...)` from `app/services/single_pdf_processor.py`.
5. The job state is updated while processing. The UI polls `GET /api/jobs/{job_id}`.
6. On success, the API exposes a PDF download endpoint. On failure, local diagnostics are written to the workspace log; internal tracebacks are not returned to the UI.

The API health endpoint reports the application version, local-only processing mode, and PDF-only output contract.

### 3.2 Analysis and proposal generation

The processing services inspect the existing PDF's text, geometry, drawing operations, images, and layout. The analyzer produces semantic proposals; it does not itself serialize the final structure tree.

Relevant modules include:

- `app/services/pdf_analyzer.py` — PDF-level analysis and validation helpers.
- `app/services/layout_analyzer.py` — page-level layout coordination, geometry extraction, and calls into the rule registry.
- `app/services/structure_reader.py` — reads the PDF structure tree for inspection.
- `app/services/activities.py` — identifies instructional activity context.
- `app/services/table_detector.py` — table-related detection support.
- `app/services/span_classifier.py` — inline span classification support.
- `app/services/visual_detector.py` — OpenCV-assisted visual candidates for non-Figure marks such as blank rules/boxes, arrows, and circled marks.
- `app/services/position_aware_text.py` — page-local native word occurrences with unique identities and PDF-point bounding boxes. Each text proposal retains its individual matched word boxes and IDs, not only one broad union box.

### 3.2.1 Table-first detection and content ownership (v0.6.28)

Page analysis follows this ordering:

1. Extract native text lines and geometry from the source PDF.
2. Detect table, row and cell geometry before running list/paragraph rules.
3. Exclude only text baselines covered by actual TH/TD geometry from the list/paragraph input. Filtering is line-level so a nearby exercise instruction in the same PDF text block is retained.
4. Run activity, list, heading, paragraph and inline-span rules on the remaining lines.
5. Reconcile ownership: attach a detected Table to the nearest suitable exercise LBody, create one P under each populated TH/TD, and keep TH/TD text-neutral. Empty cells remain semantic cells without fabricated text.
6. Map original text-show operations to a single owner and serialize the Table/TR/TH/TD skeleton in visual top-to-bottom order before writing text MCIDs.

The PDF writer applies case-sensitive, hyphen-aware and per-cell-limited matching for table-cell paragraphs. Complete normalized cell text is stored as `/ActualText` on the cell's P so whitespace survives when the source stores words in separate text-show operations. The original text-show operators and drawing operations are preserved; table exclusion affects semantic rule inputs, not the source appearance.

### Table ownership invariant

A numbered exercise may correctly have `L > LI > Lbl + LBody > Table`. This does **not** mean table-cell text belongs directly to the list body. The list body owns the exercise instruction and Table child; each cell owns its own P text. No table-cell text should also be represented as a list-body paragraph.

### 3.2.2 Horizontal multiple-choice grids (v0.6.33)

The dedicated `app/services/tag_rules/multiple_choice_grid.py` module recognizes exercises whose selection instruction is followed by short numbered question anchors and horizontally arranged answer choices. It clusters option lines by their PDF-point Y baseline, orders them by X position, verifies consecutive alphabetic labels and non-empty bodies, and bounds each option row by the next numbered question. It requires a nearby selection-activity cue and declines ambiguous/incomplete grids.

The detector returns question-to-option associations only. `list.py` turns those associations into the standard `L > LI > LBody > L` hierarchy, with one nested option list per question. The position-aware occurrence index supplies tighter marker/body coordinates. `tag_writer.py` remains a generic serializer and is unchanged by this feature. See `docs/HORIZONTAL_MULTIPLE_CHOICE_GRID.md`.

### 3.2.3 Spaced nested numbered-question lists (v0.6.34)

When an exercise's `LBody` explicitly requests written answers to questions, an indented numeric sequence can continue as one nested `L` across blank response areas. The rule checks the parent instruction, sequential numeric labels, stable X indentation and a bounded vertical gap. It does not relax adjacency for ordinary numbered lists. Separate-block continuation text receives a slightly wider indentation tolerance only inside this confirmed question list. Response-line Spans are assigned to the nearest question `LBody`; the next question's top coordinate ends the previous response region.


### 3.3 Independent tag-rule modules

`app/services/tag_rules/` contains the semantic rule modules. `registry.py` registers them and coordinates text and table rules.

| Module | Main responsibility |
|---|---|
| `document.py` | Document-level structure |
| `section.py` | Section/container structure |
| `headline.py` | Heading identification |
| `level.py` | Heading-level decisions |
| `paragraph.py` | Logical paragraph grouping, including documented cross-page continuation |
| `list.py` | List grouping and `L`, `LI`, `Lbl`, `LBody` hierarchy |
| `multiple_choice_grid.py` | Selection-context, numbered-question, baseline and X-column detection for horizontal answer-choice grids; returns associations to `list.py` without writing structure |
| `span.py` | Inline semantic spans |
| `blank.py` | Blank/response-space detection and parent association |
| `checkbox.py` | Static vector checkbox state and semantic Span |
| `table.py` | Table, row, header, and cell proposals |
| `figure.py` | Figure detection from PyMuPDF-native image placements and vector geometry |
| `footer.py` | Recurring footer/page-number Artifact identification |
| `registry.py` | Module registration and coordinated rule execution |

**Figure/OpenCV boundary:** Figure detection is deliberately independent of OpenCV. PyMuPDF-native evidence and source-operation mapping are used for Figure decisions. OpenCV remains in the separate visual-detection path for non-Figure visual candidates; it must not create, confirm, or define Figure tags.

**Conservative handling:** if evidence cannot be safely mapped to an original PDF content operation, the detection may be left for review instead of inventing a tag. Meaningful Figure Alt text requires human review.

### 3.4 PDF writing

`app/services/tag_writer.py` owns low-level PDF serialization. Its responsibilities include:

- Creating PDF structure elements (`/StructElem`) with semantic roles.
- Creating marked-content references (`/MCR`) and page MCIDs.
- Wrapping or associating original content operations with marked content.
- Maintaining the ParentTree mapping from page MCIDs to their owning structure elements.
- Writing `/ActualText`, `/Alt`, table scope, and Artifact metadata where applicable.
- Preserving original visible content and ordering semantic children against source-content order where supported.

Keep semantic decisions in the relevant rule module. The writer should serialize proposals and maintain PDF-level invariants, not become a second independent classifier.

### 3.5 Validation and output

The processor and analysis helpers validate the generated output, including checks represented in the existing release reports and tests:

- Output exists and is a non-empty PDF.
- Text extraction parity is checked where the validation workflow applies.
- Visual parity is checked by rendering source and output pages.
- Structure-tree and MCID/ParentTree relationships are inspected.
- Orphan ParentTree references and invalid/null slots are treated as structural defects.

These checks are not a PDF/UA conformance certification. Screen-reader and PDF accessibility-checker review is still required. A tagged derivative may not retain a source digital signature; the original remains unchanged.

## 4. Workspace and logs

`app/config.py` defines the workspace using `AUTO_PDF_TAGGER_WORKSPACE` when set, otherwise the repository's `workspace/` directory. Job data is stored under the workspace jobs directory. The application writes diagnostic logs under the workspace logs directory. The repository includes `workspace/.gitkeep` so the folder is present in source control.

Do not commit user PDFs, generated tagged PDFs, or diagnostic logs.

## 5. Dependencies

Runtime pins are maintained in `requirements.txt`:

- FastAPI, Uvicorn, and python-multipart — local API and upload handling.
- pypdf — PDF object and structure writing.
- pdfplumber — character/text geometry and recurring-footer evidence.
- PyMuPDF — native PDF text, image, drawing, and geometry analysis.
- pypdfium2 and Pillow — PDF rendering/image support.
- opencv-python-headless — non-Figure visual candidate detection.

`requirements-dev.txt` includes runtime requirements plus ReportLab for development/test PDF fixture generation.

## 6. Test organization

`tests/` contains unit and integration tests for API behavior, launch checks, tagging rules, paragraphs, figures, visual detection, blanks, checkboxes, footers, and PDF output behavior.

Run the full suite from the repository root:

```bat
.venv\Scripts\python.exe -m unittest discover -s tests -v
```

Compile Python modules:

```bat
.venv\Scripts\python.exe -m compileall -q app tools tests
```

For behavior changes, update focused regression tests and the corresponding rulebook/release-validation document under `docs/`.

## 7. Extension guidance

1. Identify the semantic owner for the new behavior.
2. Add or update the relevant dedicated rule module.
3. Register the rule in `registry.py` if it is a new module.
4. Add the smallest necessary analyzer integration point.
5. Keep PDF serialization changes centralized in `tag_writer.py`.
6. Add unit tests and, for writer changes, end-to-end PDF tests.
7. Update documentation and the changelog.
8. Run the complete test suite and representative real-PDF validation.

Avoid creating a parallel processing pipeline or placing unrelated rule logic into the writer.

## 8. Optional Phase 2.1 layout benchmark

`app/services/pp_doclayoutv3.py` is an optional analysis-only adapter. It lazily imports `paddleocr.LayoutDetection`, renders each PDF page with PyMuPDF, maps predicted image-space regions back to unrotated PDF points, and writes a JSON report with overlays. The standard app pipeline does not import this module and does not load PaddleOCR. Keep model predictions separate from semantic proposals until a manually reviewed benchmark proves the geometry/order mapping is reliable. The benchmark CLI is `tools/benchmark_pp_doclayoutv3.py`; setup and interpretation are documented in `docs/PHASE_2_1_PPDOC_LAYOUT_V3.md`.


## TJ-array label/body splitting (v0.6.35)

The generic writer's list-label split can span multiple encoded strings inside a single PDF `TJ` array. The active font's ToUnicode mapping (or supported simple-font encoding) is used to find the exact visible marker boundary across text fragments. Numeric kerning adjustments before the final marker glyph stay in the marker operator; later adjustments stay in the body operator. All original glyph bytes and numeric adjustments are retained. This avoids fallback paragraph tagging for short option bodies without modifying source text or its appearance.


## Geometric question continuation and detached answer ownership (v0.6.36)

The list parser derives `body_indent` from the first body-word occurrence in the native PDF position index. This removes the label-length estimate that could reject a continuation line even when it began at the same X position as the original question body. Fill-in-the-blank exercise instructions now activate the guarded `nested_question_list` behavior. After blank geometry is detected, detached answer paragraphs are matched to filled blank Spans by exact answer text and X/Y overlap; only matches whose Span is already owned by a question paragraph in a nested numbered list are transferred. The Span bbox is expanded for text-run mapping, while `member_bboxes` are preserved for original vector-line matching.

## Independent worksheet exercise boundaries (v0.6.37)

The list rule recognizes a numbered exercise prompt from its exercise marker and instruction cue. `process_candidate` closes the current list stack before opening a new root `L` with `activity_role="exercise_list"`. This is an explicit activity boundary: consecutive exercise numbers do not become sibling `LI` elements of one shared `L`.

Each exercise root owns one prompt `LI`. Its instruction paragraph remains in that item's `LBody`; its numbered questions form a child `L` under the same `LBody`. The child uses `exercise_question_list` unless a more specific written-answer rule applies. Horizontal multiple-choice detectors continue to attach a separate option `L` to each question's own `LBody`. The generic PDF writer is unchanged.


Implementation and actual Unit 5 validation details: see `docs/INDEPENDENT_EXERCISE_LIST_BOUNDARIES.md` and `docs/RELEASE_VALIDATION_V0_6_37.md`.

## Repeated text occurrence ownership (v0.6.48)

`position_aware_text.py` delegates spatial proposal matching to `occurrence_matcher.py`. Exact ordered word sequences are resolved within each proposal bbox; duplicated or spatially disjoint candidates are review-only. `tag_writer.py` requires geometry for page-level duplicate text and refuses tied geometry scores. The design prevents repeated words in separate cards, questions and table cells from being silently consumed by one proposal while preserving explicit multi-text-object paragraph proposals.
