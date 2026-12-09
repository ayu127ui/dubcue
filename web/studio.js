const $ = id => document.getElementById(id);
const waveHeights = [5, 9, 12, 8, 14, 23, 13, 22, 32, 23, 39, 58, 41, 66, 45, 26, 49, 73, 57, 31, 51, 40, 23, 34, 23, 16, 22, 10, 15, 8, 5];

let configured = false;
let maxUpload = 20 * 1024 * 1024;
let file;
let sourceUrl;
let resultUrls = [];
let job;
let busy = false;

for (const [index, height] of waveHeights.entries()) {
  const bar = document.createElement("i");
  bar.style.setProperty("--height", `${height}px`);
  bar.style.setProperty("--opacity", height / 110 + 0.23);
  bar.style.setProperty("--delay", `${(index % 9) * -0.11}s`);
  $("wave").append(bar);
}

async function request(path, options) {
  const response = await fetch(path, options);
  let data;
  try {
    data = await response.json();
  } catch {
    throw new Error("DubCue returned an unreadable response. Check the Python terminal.");
  }
  if (!response.ok) throw new Error(data.message || "The request failed. Please try again.");
  return data;
}

function renderControls() {
  $("generate").disabled = busy || !configured || !file || job?.status === "processing";
  $("check").disabled = busy;
  $("choose").disabled = busy;
  $("clear-file").disabled = busy;
}

function showError(message = "") {
  $("form-error").textContent = message;
  $("form-error").hidden = !message;
}

function showStatus(title, detail, showCheck = false) {
  $("result").hidden = true;
  $("empty").hidden = false;
  $("status-text").textContent = title;
  $("status-detail").textContent = detail;
  $("check").hidden = !showCheck;
  $("wave").classList.toggle("pending", showCheck || busy);
}

function clearPreview() {
  for (const id of ["source-video", "source-audio"]) {
    $(id).removeAttribute("src");
    $(id).hidden = true;
    $(id).load();
  }
  if (sourceUrl) URL.revokeObjectURL(sourceUrl);
}

function selectFile(selected) {
  if (!selected || busy) return;
  if (!/\.(mp3|mp4)$/i.test(selected.name)) {
    showError("Choose an MP3 or MP4 clip.");
    return;
  }
  if (selected.size === 0 || selected.size > maxUpload) {
    showError(`Choose a non-empty clip up to ${Math.floor(maxUpload / 1048576)} MB.`);
    return;
  }
  clearPreview();
  file = selected;
  sourceUrl = URL.createObjectURL(file);
  const media = $(/\.mp4$/i.test(file.name) ? "source-video" : "source-audio");
  media.src = sourceUrl;
  media.hidden = false;
  $("file-name").textContent = file.name;
  $("source-file").hidden = false;
  showError();
  renderControls();
}

function apiHeaders() {
  return { "X-Demo-Code": $("demo-code").value.trim() };
}

$("choose").addEventListener("click", () => $("file").click());
$("file").addEventListener("change", event => selectFile(event.target.files[0]));
$("clear-file").addEventListener("click", () => {
  clearPreview();
  file = undefined;
  $("file").value = "";
  $("source-file").hidden = true;
  showError();
  renderControls();
  $("choose").focus();
});

const dropzone = $("dropzone");
dropzone.addEventListener("dragover", event => {
  event.preventDefault();
  dropzone.classList.add("dragging");
});
dropzone.addEventListener("dragleave", event => {
  if (!dropzone.contains(event.relatedTarget)) dropzone.classList.remove("dragging");
});
dropzone.addEventListener("drop", event => {
  event.preventDefault();
  dropzone.classList.remove("dragging");
  selectFile(event.dataTransfer.files[0]);
});

$("job-form").addEventListener("submit", async event => {
  event.preventDefault();
  if ($("generate").disabled) return;
  const language = "hi";
  const originalFile = file;
  busy = true;
  renderControls();
  showError();
  $("result-lang").textContent = "HINDI";
  showStatus("Uploading clip", "Starting a Hindi job on AWS…");
  job = undefined;

  try {
    const data = await request(`/api/jobs?language=${language}`, {
      method: "POST",
      headers: { ...apiHeaders(), "X-Filename": encodeURIComponent(originalFile.name) },
      body: originalFile,
    });
    job = { id: data.job_id, language, status: "processing" };
    showStatus("Processing on AWS", "Transcription and dubbing run in the background. Check for your files when ready.", true);
  } catch (error) {
    showStatus("Upload needs attention", "Check the message under Generate and try again.");
    showError(error.message);
  } finally {
    busy = false;
    $("wave").classList.toggle("pending", job?.status === "processing");
    renderControls();
  }
});

function showResult(data) {
  const bytes = Uint8Array.from(atob(data.audio), char => char.charCodeAt(0));
  if (!data.subtitles || !bytes.length) throw new Error("The result is missing its subtitles or audio.");
  const subtitleBlob = new Blob([data.subtitles], { type: "application/x-subrip;charset=utf-8" });
  const audioBlob = new Blob([bytes], { type: "audio/mpeg" });
  resultUrls.forEach(url => URL.revokeObjectURL(url));
  resultUrls = [URL.createObjectURL(subtitleBlob), URL.createObjectURL(audioBlob)];
  $("subtitles").textContent = data.subtitles;
  $("voiceover").src = resultUrls[1];
  $("download-srt").href = resultUrls[0];
  $("download-mp3").href = resultUrls[1];
  $("download-srt").download = `dubcue-${job.id}_${job.language}.srt`;
  $("download-mp3").download = `dubcue-${job.id}_${job.language}.mp3`;
  $("ready-text").textContent = "Hindi result is ready";
  $("empty").hidden = true;
  $("result").hidden = false;
  job.status = "completed";
}

$("check").addEventListener("click", async () => {
  if (busy || job?.status !== "processing") return;
  busy = true;
  renderControls();
  showStatus("Checking AWS", "Looking for your subtitle and voiceover files…", true);
  try {
    const data = await request(`/api/jobs/${encodeURIComponent(job.id)}?language=${job.language}`, { headers: apiHeaders() });
    if (data.status === "completed") {
      showResult(data);
    } else if (data.status === "failed") {
      job.status = "failed";
      showStatus("Processing failed", data.message);
    } else {
      showStatus("Still processing", "Check again in a few seconds.", true);
    }
  } catch (error) {
    showStatus("Could not check results", error.message, true);
  } finally {
    busy = false;
    $("wave").classList.toggle("pending", job.status === "processing");
    renderControls();
  }
});

async function initialize() {
  try {
    const data = await request("/api/config");
    configured = data.configured;
    maxUpload = data.max_upload_bytes;
    $("connection").textContent = configured ? "AWS API configured" : "AWS setup needed";
    $("connection").classList.toggle("configured", configured);
    $("setup").hidden = configured;
  } catch (error) {
    $("connection").textContent = "Local server unavailable";
    showError(error.message);
  }
  renderControls();
}

initialize();
