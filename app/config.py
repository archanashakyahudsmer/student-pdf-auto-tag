from __future__ import annotations

import os
from pathlib import Path

PROJECT_DIR = Path(__file__).resolve().parents[1]
APP_DIR = PROJECT_DIR / "app"
WEB_DIR = PROJECT_DIR / "web"
WORKSPACE_DIR = Path(os.environ.get("AUTO_PDF_TAGGER_WORKSPACE", PROJECT_DIR / "workspace")).resolve()
JOBS_DIR = WORKSPACE_DIR / "jobs"

MAX_SINGLE_FILE_BYTES = int(os.environ.get("AUTO_PDF_TAGGER_MAX_FILE_BYTES", 100 * 1024 * 1024))
MAX_PAGES_PER_PDF = int(os.environ.get("AUTO_PDF_TAGGER_MAX_PAGES", 1000))
MAX_UPLOAD_CHUNK = 1024 * 1024

for folder in (WORKSPACE_DIR, JOBS_DIR):
    folder.mkdir(parents=True, exist_ok=True)
