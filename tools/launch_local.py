from __future__ import annotations

import importlib
import importlib.metadata
import json
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
import webbrowser
from pathlib import Path
from typing import Any

PROJECT_DIR = Path(__file__).resolve().parents[1]
HOST = "127.0.0.1"
PORT = 8765
BASE_URL = f"http://{HOST}:{PORT}"
EXPECTED_VERSION = "0.6.64"


def port_is_open(host: str = HOST, port: int = PORT) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.settimeout(0.4)
        return sock.connect_ex((host, port)) == 0


def read_health(timeout: float = 1.0) -> dict[str, Any] | None:
    request = urllib.request.Request(f"{BASE_URL}/api/health", headers={"Cache-Control": "no-store"})
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            if response.status != 200:
                return None
            data = json.loads(response.read().decode("utf-8"))
            return data if isinstance(data, dict) else None
    except (urllib.error.URLError, TimeoutError, OSError, ValueError, json.JSONDecodeError):
        return None


def dependency_preflight() -> bool:
    modules = ("fastapi", "uvicorn", "multipart", "pypdf", "pdfplumber", "fitz", "pypdfium2", "PIL", "cv2")
    print("Checking local PDF tagging dependencies…", flush=True)
    missing: list[str] = []
    for module_name in modules:
        try:
            module = importlib.import_module(module_name)
            version = getattr(module, "__version__", None)
            print(f"  OK  {module_name}" + (f" ({version})" if version else ""), flush=True)
        except Exception as exc:
            missing.append(f"{module_name}: {type(exc).__name__}: {exc}")
            print(f"  FAIL  {missing[-1]}", flush=True)
    try:
        # Import the actual FastAPI application before starting the server so
        # an import-time PDF/OpenCV error is reported clearly in this window.
        sys.path.insert(0, str(PROJECT_DIR))
        importlib.import_module("app.main")
        print("  OK  app.main", flush=True)
    except Exception as exc:
        missing.append(f"app.main: {type(exc).__name__}: {exc}")
        print(f"  FAIL  {missing[-1]}", flush=True)
    if missing:
        print("\nSome dependencies or application modules could not be loaded.", flush=True)
        print("Run install_windows.bat again. If it still fails, send the error above.", flush=True)
        return False
    return True


def main() -> int:
    print("=" * 58)
    print(f" AUTOMATIC PDF TAGGING v{EXPECTED_VERSION} — LOCAL WINDOWS")
    print("=" * 58)
    print(f"Project: {PROJECT_DIR}", flush=True)

    existing = read_health()
    if existing:
        running_version = str(existing.get("version", "unknown"))
        if running_version == EXPECTED_VERSION:
            print(f"Version {EXPECTED_VERSION} is already running at {BASE_URL}.", flush=True)
            webbrowser.open(BASE_URL)
            print("Leave the existing application window running. Press CTRL+C there to stop it.", flush=True)
            return 0
        print(f"Another Automatic PDF Tagging version ({running_version}) is already running on port {PORT}.", flush=True)
        print("Close the Command Prompt window that started the old version with CTRL+C, then run this launcher again.", flush=True)
        input("Press ENTER to close this window…")
        return 1

    if port_is_open():
        print(f"ERROR: Port {PORT} is occupied by another program, but it is not this application's health endpoint.", flush=True)
        print("Close the program using port 8765 or contact support. The launcher will not terminate another process.", flush=True)
        input("Press ENTER to close this window…")
        return 1

    if not dependency_preflight():
        input("Press ENTER to close this window…")
        return 1

    command = [
        sys.executable, "-m", "uvicorn", "app.main:app",
        "--host", HOST, "--port", str(PORT), "--log-level", "info",
    ]
    print("\nStarting the local API. The browser will open only after its health check succeeds.", flush=True)
    print(f"Expected address: {BASE_URL}", flush=True)
    process = subprocess.Popen(command, cwd=str(PROJECT_DIR))

    try:
        deadline = time.monotonic() + 35
        while time.monotonic() < deadline:
            if process.poll() is not None:
                print(f"\nERROR: The local server stopped during startup (exit code {process.returncode}).", flush=True)
                print("Review the Python/Uvicorn error shown above. Run install_windows.bat if a dependency is missing.", flush=True)
                input("Press ENTER to close this window…")
                return 1
            health = read_health(timeout=0.6)
            if health:
                running_version = str(health.get("version", "unknown"))
                if running_version != EXPECTED_VERSION:
                    print(f"ERROR: Unexpected server version {running_version}; expected {EXPECTED_VERSION}.", flush=True)
                    process.terminate()
                    return 1
                if health.get("status") != "ok" or health.get("processing_mode") != "local_only":
                    print("ERROR: Local health check did not pass.", flush=True)
                    process.terminate()
                    return 1
                print(f"\nLocal PDF tagging engine is ready: {BASE_URL}", flush=True)
                webbrowser.open(BASE_URL)
                print("Upload one PDF. The only downloadable output is a tagged PDF.", flush=True)
                print("Keep this Command Prompt window open. Press CTRL+C to stop the application.\n", flush=True)
                process.wait()
                return int(process.returncode or 0)
            time.sleep(0.35)

        print("\nERROR: The server did not become ready within 35 seconds.", flush=True)
        print("The browser was not opened. Check the startup errors above.", flush=True)
        process.terminate()
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            process.kill()
        input("Press ENTER to close this window…")
        return 1
    except KeyboardInterrupt:
        print("\nStopping local PDF tagging engine…", flush=True)
        process.terminate()
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            process.kill()
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
