const APP_VERSION = "0.6.64";
const API_ORIGINS = new Set(["http://127.0.0.1:8765", "http://localhost:8765"]);

const fileInput = document.getElementById("file-input");
const dropzone = document.getElementById("dropzone");
const selectedFile = document.getElementById("selected-file");
const processButton = document.getElementById("process-button");
const uploadForm = document.getElementById("upload-form");
const jobPanel = document.getElementById("job-panel");
const jobTitle = document.getElementById("job-title");
const jobMessage = document.getElementById("job-message");
const jobStatus = document.getElementById("job-status");
const progressBar = document.getElementById("progress-bar");
const jobSpinner = document.getElementById("job-spinner");
const downloadArea = document.getElementById("download-area");
const downloadButton = document.getElementById("download-button");
const backendPill = document.getElementById("backend-pill");
const backendPillText = document.getElementById("backend-pill-text");
const connectionNotice = document.getElementById("connection-notice");
const connectionTitle = document.getElementById("connection-title");
const connectionMessage = document.getElementById("connection-message");

let selectedFileObject = null;
let pollTimer = null;
let activeJobId = null;
let backendReady = false;
let backendCheckTimer = null;

const START_INSTRUCTIONS = "The local tagging server is not responding. Close any old application window, extract the latest project, run install_windows.bat once, then run start_windows.bat. Keep its Command Prompt window open. Open the app only at http://127.0.0.1:8765; do not open web/index.html directly.";

function updateProcessButton() {
  processButton.disabled = !backendReady || !selectedFileObject;
}

function setBackendState(state, message = "") {
  backendReady = state === "online";
  backendPill.classList.remove("online", "offline", "checking");
  backendPill.classList.add(state);
  backendPillText.textContent = state === "online" ? "Local engine ready" : state === "checking" ? "Checking local engine…" : "Local engine offline";
  if (state === "online") {
    connectionNotice.classList.add("hidden");
  } else {
    connectionTitle.textContent = state === "checking" ? "Connecting to the local tagging engine" : "Cannot connect to the local tagging engine";
    connectionMessage.textContent = message || START_INSTRUCTIONS;
    connectionNotice.classList.remove("hidden");
  }
  updateProcessButton();
}

function formatBytes(bytes) {
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KB`;
  return `${(bytes / (1024 * 1024)).toFixed(1)} MB`;
}

function chooseFile(file) {
  if (!file) return;
  if (!file.name.toLowerCase().endsWith(".pdf") || (file.type && file.type !== "application/pdf" && file.type !== "application/octet-stream")) {
    selectedFileObject = null;
    selectedFile.classList.add("hidden");
    updateProcessButton();
    fileInput.value = "";
    alert("Please select one PDF file. ZIP and other formats are not supported.");
    return;
  }
  selectedFileObject = file;
  selectedFile.textContent = `${file.name} · ${formatBytes(file.size)}`;
  selectedFile.classList.remove("hidden");
  updateProcessButton();
}

fileInput.addEventListener("change", () => chooseFile(fileInput.files[0]));
["dragenter", "dragover"].forEach(eventName => {
  dropzone.addEventListener(eventName, event => {
    event.preventDefault();
    dropzone.classList.add("dragover");
  });
});
["dragleave", "drop"].forEach(eventName => {
  dropzone.addEventListener(eventName, event => {
    event.preventDefault();
    dropzone.classList.remove("dragover");
  });
});
dropzone.addEventListener("drop", event => chooseFile(event.dataTransfer.files[0]));

function setStatus(status, message, progress = 0) {
  jobStatus.textContent = status.replaceAll("_", " ");
  jobStatus.classList.toggle("done", status === "completed");
  jobStatus.classList.toggle("error", status === "failed");
  jobMessage.textContent = message || "";
  progressBar.style.width = `${Math.max(0, Math.min(100, Number(progress) || 0))}%`;
  jobSpinner.classList.toggle("hidden", status === "completed" || status === "failed");
}

function isAppOriginValid() {
  return window.location.protocol === "http:" && API_ORIGINS.has(window.location.origin);
}

async function fetchWithTimeout(url, options = {}, timeoutMs = 7000) {
  const controller = new AbortController();
  const timer = window.setTimeout(() => controller.abort(), timeoutMs);
  try {
    return await fetch(url, { ...options, signal: controller.signal, cache: "no-store" });
  } finally {
    window.clearTimeout(timer);
  }
}

async function checkBackend({ showChecking = false } = {}) {
  if (window.location.protocol === "file:") {
    setBackendState("offline", "This page was opened directly from the project folder. Do not double-click web/index.html. Run start_windows.bat and use http://127.0.0.1:8765.");
    return false;
  }
  if (!isAppOriginValid()) {
    setBackendState("offline", "Wrong application address. Start the app with start_windows.bat, then open exactly http://127.0.0.1:8765.");
    return false;
  }
  if (showChecking) setBackendState("checking");
  try {
    const response = await fetchWithTimeout("/api/health", {}, 3500);
    if (!response.ok) throw new Error(`Local health check returned HTTP ${response.status}.`);
    const health = await response.json();
    if (health.version !== APP_VERSION) {
      setBackendState("offline", `A different application version (${health.version || "unknown"}) is running. Close its Command Prompt window, start v${APP_VERSION} using start_windows.bat, and reload this page.`);
      return false;
    }
    if (health.status !== "ok" || health.processing_mode !== "local_only") {
      throw new Error("The local tagging service did not pass its health check.");
    }
    setBackendState("online");
    return true;
  } catch (error) {
    const detail = error.name === "AbortError" ? "The local service did not answer the health check in time." : START_INSTRUCTIONS;
    setBackendState("offline", detail);
    return false;
  }
}

function friendlyNetworkError(error) {
  if (error && error.name === "AbortError") return "The local tagging service took too long to respond. Keep the application Command Prompt open and try again.";
  return START_INSTRUCTIONS;
}

async function pollJob(jobId) {
  try {
    const response = await fetchWithTimeout(`/api/jobs/${jobId}`, {}, 10000);
    let job;
    try { job = await response.json(); } catch { job = {}; }
    if (!response.ok) throw new Error(job.detail || `Could not read processing status (HTTP ${response.status}).`);
    setStatus(job.status, job.message, job.progress);

    if (job.status === "completed") {
      clearInterval(pollTimer);
      jobTitle.textContent = "Your tagged PDF is ready";
      downloadButton.href = job.download_url;
      downloadButton.download = job.download_filename || "tagged.pdf";
      downloadArea.classList.remove("hidden");
      updateProcessButton();
      return;
    }
    if (job.status === "failed") {
      clearInterval(pollTimer);
      jobTitle.textContent = "PDF tagging could not be completed";
      downloadArea.classList.add("hidden");
      updateProcessButton();
    }
  } catch (error) {
    clearInterval(pollTimer);
    const message = error instanceof TypeError || error.name === "AbortError" ? friendlyNetworkError(error) : error.message;
    setStatus("failed", message, 100);
    jobTitle.textContent = "Connection to PDF tagging engine was lost";
    downloadArea.classList.add("hidden");
    setBackendState("offline", message);
    updateProcessButton();
  }
}

uploadForm.addEventListener("submit", async event => {
  event.preventDefault();
  if (!selectedFileObject) return;
  if (!backendReady && !(await checkBackend())) return;
  if (pollTimer) clearInterval(pollTimer);
  activeJobId = null;
  downloadArea.classList.add("hidden");
  jobPanel.classList.remove("hidden");
  jobTitle.textContent = "Tagging your PDF";
  setStatus("queued", "Uploading your PDF to the local application…", 3);
  processButton.disabled = true;

  const formData = new FormData();
  formData.append("file", selectedFileObject, selectedFileObject.name);
  try {
    const response = await fetchWithTimeout("/api/jobs", { method: "POST", body: formData }, 30000);
    let payload;
    try { payload = await response.json(); } catch { payload = {}; }
    if (!response.ok) throw new Error(payload.detail || `PDF upload failed (HTTP ${response.status}).`);
    activeJobId = payload.job_id;
    pollTimer = setInterval(() => pollJob(payload.job_id), 900);
    await pollJob(payload.job_id);
  } catch (error) {
    const message = error instanceof TypeError || error.name === "AbortError" ? friendlyNetworkError(error) : error.message;
    setStatus("failed", message, 100);
    jobTitle.textContent = "Could not connect to PDF tagging engine";
    processButton.disabled = false;
    await checkBackend();
  }
});

// Detect direct-file launches and stale/old backend processes before the user uploads.
void checkBackend({ showChecking: true });
backendCheckTimer = window.setInterval(() => {
  if (!backendReady) void checkBackend();
}, 10000);
