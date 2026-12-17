# AGENTS.md — Contributor and Coding-Agent Instructions

## Project purpose

This repository is a local-only Windows application that accepts **one untagged PDF** and creates **one tagged PDF**. Preserve the original input. Do not change the product contract to accept ZIP uploads or to return JSON, CSV, FDF, or ZIP files unless the project owner explicitly changes that requirement.

## Before changing code

1. Read `README.md`, `ARCHITECTURE.md`, and the current top section of `CHANGELOG.md`.
2. Read the relevant rulebook and release-validation documents under `docs/` before modifying tagging behavior.
3. Inspect the existing implementation and tests. Prefer a focused change in the responsible module over a rewrite.
4. Confirm whether a behavior belongs to analysis/classification, PDF serialization, or the web/API layer before editing.

## Architecture boundaries

- `app/services/tag_rules/` owns semantic classification rules. Keep each tag family in its dedicated module.
- `app/services/tag_rules/registry.py` registers and coordinates independent rule modules.
- `app/services/layout_analyzer.py` coordinates page-level evidence collection and proposal generation.
- `app/services/tag_writer.py` owns low-level PDF structure-tree, marked-content, MCID, MCR, ParentTree, and output-writing work. Do not duplicate semantic classification here.
- `app/services/single_pdf_processor.py` coordinates the end-to-end single-PDF processing workflow.
- `app/main.py` owns the local FastAPI interface and job lifecycle.
- `web/` contains the browser UI. Keep browser requests same-origin with the local API.
- `tools/launch_local.py` owns the local launcher, dependency preflight, port check, version check, and browser launch.

## PDF correctness invariants

- Never overwrite the source PDF.
- Preserve visible page content; tagging should not redraw or rasterize existing content as a substitute for correct structure tagging.
- Preserve text extraction parity and visual parity where the existing validation pipeline checks them.
- Keep MCID-to-structure relationships and ParentTree entries valid. Avoid orphan references and null ParentTree slots.
- Keep semantic hierarchy correct: for example, `L > LI > Lbl + LBody`; keep paragraphs under their true parent when known.
- Detect table/cell geometry before list and paragraph classification. Exclude only cell-owned text lines, not whole text blocks, so neighboring exercise instructions remain classifiable.
- A Table may be nested under its exercise `LBody`, but text inside it must be owned only by nested `P` elements under the correct `TH`/`TD`; do not duplicate cell text as a list-body `P`.
- Create table rows/cells in visual order and validate unique MCID ownership plus ParentTree integrity after writing.
- Do not create a Figure from OpenCV evidence. Figure detection is PyMuPDF-native; OpenCV is used only by independent non-Figure visual rules.
- Do not automatically invent meaningful Figure Alt text. Placeholder Alt text requires human review.
- Keep uncertain or unmappable detections conservative and reviewable rather than fabricating structure.
- Cross-page paragraph continuation must follow the documented logical-paragraph rules and must not merge clearly separate paragraphs.
- Treat signed-PDF signature preservation as a known limitation: the tagged derivative may not retain the original digital signature. The source must remain unchanged.

## Local-only and security constraints

- Do not add cloud uploads, external AI APIs, telemetry, or remote processing without explicit approval.
- Keep the service bound to loopback (`127.0.0.1`) unless explicitly approved otherwise.
- Preserve request-origin protections, trusted-host restrictions, response security headers, upload validation, and file-size limits.
- Do not expose local tracebacks or internal filesystem paths in browser-facing error messages.
- Keep diagnostic logs local. Do not include PDF content in logs.

## Dependencies and implementation

- Respect the pinned versions in `requirements.txt` and `requirements-dev.txt`.
- Avoid adding a heavy dependency unless its purpose, performance impact, Windows compatibility, and maintenance cost are justified.
- Do not introduce OCR or machine-learning inference into the default path unless explicitly requested and documented.
- Keep OpenCV out of Figure detection and Figure writing.
- Keep the app compatible with the documented Python 3.11+ Windows setup.

## Required workflow for code changes

1. Make the smallest responsible change.
2. Add or update focused regression tests in `tests/`.
3. Run the relevant test module while iterating.
4. Run the full suite:
   ```bat
   run_tests_windows.bat
   ```
   or:
   ```powershell
   .\.venv\Scripts\python.exe -m unittest discover -s tests -v
   ```
5. Run syntax/compile checks when Python modules change:
   ```powershell
   .\.venv\Scripts\python.exe -m compileall -q app tools tests
   ```
6. For PDF-writer or tagging-rule changes, validate a representative real PDF and review structure, text parity, visual parity, MCIDs, ParentTree, and manual-review items.
7. Update `CHANGELOG.md`, relevant `docs/` rulebooks/validation notes, and `README.md` if behavior, commands, or limitations change.

## Windows terminal commands

Run commands from the repository root (the folder containing `install_windows.bat`).

### First-time setup
```bat
py -3.11 -m venv .venv
.venv\Scripts\python.exe -m pip install --upgrade pip
.venv\Scripts\python.exe -m pip install -r requirements.txt
```

Or simply double-click `install_windows.bat`.

### Start the browser application
```bat
.venv\Scripts\python.exe tools\launch_local.py
```

Or double-click `start_windows.bat`.

Open `http://127.0.0.1:8765` after the launcher reports that the local engine is ready. Keep the terminal window open while using the application. Stop the server with `CTRL+C` in that terminal.

### Process one PDF from the terminal
```bat
.venv\Scripts\python.exe -m app.cli "C:\path\to\input.pdf"
```

Choose an explicit output path:
```bat
.venv\Scripts\python.exe -m app.cli "C:\path\to\input.pdf" --output "C:\path\to\output_TAGGED.pdf"
```

The CLI defaults to `<input-name>_TAGGED.pdf` beside the input. The output path must differ from the source.

### Run tests and compile checks
```bat
.venv\Scripts\python.exe -m unittest discover -s tests -v
.venv\Scripts\python.exe -m compileall -q app tools tests
```

Or double-click `run_tests_windows.bat`.

### Optional development dependencies
```bat
.venv\Scripts\python.exe -m pip install -r requirements-dev.txt
```

## Documentation maintenance

- `README.md`: user-facing installation, run, CLI, test, and limitation guidance.
- `ARCHITECTURE.md`: module responsibilities, data flow, and structural invariants.
- `CHANGELOG.md`: versioned behavior changes; newest version first.
- `docs/`: detailed tagging rules, architecture decisions, and release validation.
- Keep documentation aligned with the actual source code. Do not claim a test passed unless it was run and its result is known.
