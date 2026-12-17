# Automatic PDF Tagging – v0.6.64

A Windows-based application that automatically adds accessibility tags to PDF documents while preserving their original appearance.

### Features
- Automatically detects headings, paragraphs, lists, tables, and figures.
- Adds `/ActualText` to Span elements.
- Detects checkboxes, blanks, ticks, crosses, and annotations.
- Supports complex list structures and Match-the-Following exercises.
- Preserves original PDF text and visual appearance.
- Processes PDFs locally without cloud uploads or external AI APIs.

### Installation & Usage
1. Extract the project folder.
2. Run `install_windows.bat`.
3. Run `start_windows.bat`.
4. Open `http://127.0.0.1:8765`.
5. Upload a PDF and download the tagged PDF.

### Requirements
- Windows
- Python 3.11 or newer

**Note:** This tool is not certified as PDF/UA conformant. Manual accessibility review is required.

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
