from __future__ import annotations

import re
import shutil
import threading
import traceback
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from fastapi import BackgroundTasks, FastAPI, File, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from starlette.middleware.trustedhost import TrustedHostMiddleware

from .config import JOBS_DIR, MAX_SINGLE_FILE_BYTES, MAX_UPLOAD_CHUNK, WEB_DIR
from .services.single_pdf_processor import generate_single_tagged_pdf

APP_VERSION = "0.6.64"

app = FastAPI(
    title="Automatic PDF Tagging",
    version=APP_VERSION,
    docs_url=None,
    redoc_url=None,
    openapi_url=None,
)
app.add_middleware(TrustedHostMiddleware, allowed_hosts=["127.0.0.1", "localhost", "testserver"])
app.mount("/static", StaticFiles(directory=str(WEB_DIR)), name="static")


@app.middleware("http")
async def local_request_security(request: Request, call_next):
    if request.url.path.startswith("/api/") and request.method in {"POST", "PUT", "PATCH", "DELETE"}:
        origin = request.headers.get("origin")
        if origin:
            parsed = urlparse(origin)
            try:
                allowed_origins = {
                    ("http", "127.0.0.1", 8765),
                    ("http", "localhost", 8765),
                }
                origin_key = (parsed.scheme.casefold(), (parsed.hostname or "").casefold(), parsed.port)
            except ValueError:
                origin_key = ("", "", None)
            if origin_key not in allowed_origins:
                return JSONResponse({"detail": "Only this local application's origin is accepted."}, status_code=403)
        if request.headers.get("sec-fetch-site", "").casefold() == "cross-site":
            return JSONResponse({"detail": "Cross-site requests are not accepted."}, status_code=403)

    response = await call_next(request)
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["Referrer-Policy"] = "no-referrer"
    response.headers["Cache-Control"] = "no-store"
    response.headers["Content-Security-Policy"] = (
        "default-src 'self'; script-src 'self'; style-src 'self'; connect-src 'self'; "
        "img-src 'self' data:; object-src 'none'; base-uri 'none'; frame-ancestors 'none'"
    )
    return response


JOBS: dict[str, dict[str, Any]] = {}
JOBS_LOCK = threading.Lock()


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _job_dir(job_id: str) -> Path:
    return JOBS_DIR / job_id


def _safe_filename(filename: str) -> str:
    clean = re.split(r"[/\\]+", filename)[-1]
    clean = re.sub(r"[^A-Za-z0-9._ -]+", "_", clean).strip(" .")
    if not clean:
        clean = "document"
    return clean[:160]


def _update_job(job_id: str, **values: Any) -> None:
    with JOBS_LOCK:
        if job_id in JOBS:
            JOBS[job_id].update(values)
            JOBS[job_id]["updated_at"] = _utc_now()


def _record_failure(job_id: str, upload_name: str, exc: Exception) -> str:
    """Write local diagnostic details without retaining PDF content or exposing a traceback in the UI."""
    log_path = Path(JOBS_DIR).parent / "logs" / "application.log"
    log_path.parent.mkdir(parents=True, exist_ok=True)
    entry = (
        f"\n[{_utc_now()}] job={job_id} file={upload_name!r} "
        f"exception={type(exc).__name__}: {exc}\n"
        f"{traceback.format_exc()}"
    )
    with log_path.open("a", encoding="utf-8") as handle:
        handle.write(entry)
    return str(log_path)


def _run_job(job_id: str, upload_path: str, upload_name: str) -> None:
    job_dir = _job_dir(job_id)
    _update_job(job_id, status="processing", progress=8, message="Reading the PDF and identifying document content…")
    try:
        _update_job(job_id, progress=24, message="Generating headings, paragraphs, lists, spans, tables and figure structure…")
        result = generate_single_tagged_pdf(job_dir, upload_path, upload_name)
        output_path = Path(result["output_path"]).resolve()
        if not output_path.is_file() or output_path.suffix.casefold() != ".pdf" or output_path.stat().st_size < 8:
            raise RuntimeError("The tagging engine did not create a valid PDF output.")
        _update_job(
            job_id,
            status="completed",
            progress=100,
            message=result["message"],
            output_path=str(output_path),
            output_filename=result["output_filename"],
        )
    except Exception as exc:
        # Preserve the single-PDF download contract: diagnostics are stored only
        # in the local workspace and never exposed as downloadable output.
        try:
            diagnostic_path = _record_failure(job_id, upload_name, exc)
            diagnostic_suffix = (
                f" Diagnostic reference: {job_id[:8].upper()}. "
                "Local details: workspace\\logs\\application.log."
            )
        except Exception:
            diagnostic_path = None
            diagnostic_suffix = f" Diagnostic reference: {job_id[:8].upper()}."

        shutil.rmtree(job_dir / "internal", ignore_errors=True)
        shutil.rmtree(job_dir / "staging", ignore_errors=True)
        shutil.rmtree(job_dir / "output", ignore_errors=True)
        if isinstance(exc, (ValueError, PermissionError, RuntimeError)):
            user_message = str(exc)
        else:
            user_message = (
                f"An internal processing error stopped tagging ({type(exc).__name__}). "
                "The original PDF was not changed. "
            )
        _update_job(
            job_id,
            status="failed",
            progress=100,
            message=user_message + diagnostic_suffix,
            diagnostic_available=bool(diagnostic_path),
        )
    finally:
        Path(upload_path).unlink(missing_ok=True)


@app.get("/", response_class=HTMLResponse)
def index() -> HTMLResponse:
    return HTMLResponse((WEB_DIR / "index.html").read_text(encoding="utf-8"))


@app.get("/api/health")
def health() -> dict[str, str | bool]:
    return {"status": "ok", "application": "Automatic PDF Tagging", "version": APP_VERSION, "processing_mode": "local_only", "pdf_output_only": True}


@app.post("/api/jobs")
async def create_job(background_tasks: BackgroundTasks, file: UploadFile = File(...)) -> JSONResponse:
    filename = _safe_filename(file.filename or "document.pdf")
    if not filename.casefold().endswith(".pdf"):
        raise HTTPException(status_code=400, detail="Please upload one PDF file. ZIP and other formats are not accepted.")

    job_id = uuid.uuid4().hex
    job_dir = _job_dir(job_id)
    input_dir = job_dir / "input"
    input_dir.mkdir(parents=True, exist_ok=True)
    input_path = input_dir / "source.pdf"
    total = 0
    header = b""
    try:
        with input_path.open("wb") as destination:
            while True:
                chunk = await file.read(MAX_UPLOAD_CHUNK)
                if not chunk:
                    break
                if not header:
                    header = chunk[:1024]
                total += len(chunk)
                if total > MAX_SINGLE_FILE_BYTES:
                    raise HTTPException(status_code=413, detail=f"PDF exceeds the {MAX_SINGLE_FILE_BYTES // (1024 * 1024)} MB upload limit.")
                destination.write(chunk)
    except Exception:
        input_path.unlink(missing_ok=True)
        shutil.rmtree(job_dir, ignore_errors=True)
        raise
    finally:
        await file.close()

    if b"%PDF-" not in header:
        shutil.rmtree(job_dir, ignore_errors=True)
        raise HTTPException(status_code=400, detail="The uploaded file is not a valid PDF.")

    with JOBS_LOCK:
        JOBS[job_id] = {
            "job_id": job_id,
            "source_filename": filename,
            "status": "queued",
            "progress": 2,
            "message": "PDF received. Processing locally…",
            "created_at": _utc_now(),
            "updated_at": _utc_now(),
        }
    background_tasks.add_task(_run_job, job_id, str(input_path), filename)
    return JSONResponse({"job_id": job_id, "status": "queued", "message": "PDF accepted."}, status_code=202)


@app.get("/api/jobs/{job_id}")
def get_job(job_id: str) -> dict[str, Any]:
    with JOBS_LOCK:
        record = JOBS.get(job_id)
    if not record:
        raise HTTPException(status_code=404, detail="Processing session not found. Restart by uploading the PDF again.")
    response = {
        "job_id": record["job_id"],
        "status": record["status"],
        "progress": record.get("progress", 0),
        "message": record.get("message", ""),
    }
    if record.get("status") == "completed":
        response["download_url"] = f"/api/jobs/{job_id}/download"
        response["download_filename"] = record.get("output_filename")
    return response


@app.get("/api/jobs/{job_id}/download")
def download_tagged_pdf(job_id: str) -> FileResponse:
    with JOBS_LOCK:
        record = JOBS.get(job_id)
    if not record or record.get("status") != "completed":
        raise HTTPException(status_code=404, detail="The tagged PDF is not ready for download.")
    output_path = Path(record.get("output_path", "")).resolve()
    if not output_path.is_file() or output_path.suffix.casefold() != ".pdf" or _job_dir(job_id).resolve() not in output_path.parents:
        raise HTTPException(status_code=404, detail="The tagged PDF output could not be found.")
    return FileResponse(
        output_path,
        media_type="application/pdf",
        filename=record.get("output_filename") or output_path.name,
        headers={"X-Content-Type-Options": "nosniff"},
    )
