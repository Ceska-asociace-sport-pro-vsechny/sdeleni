// Klientská logika Redakčního studia ČASPV (zero-CDN, vanilla JS + SSE)

function wrapSelection(textareaId, before, after) {
  const ta = document.getElementById(textareaId);
  if (!ta) return;
  const start = ta.selectionStart || 0;
  const end = ta.selectionEnd || 0;
  const val = ta.value;
  const sel = val.slice(start, end) || "text";
  ta.value = val.slice(0, start) + before + sel + after + val.slice(end);
  ta.focus();
  ta.setSelectionRange(start + before.length, start + before.length + sel.length);
}

function switchPreviewTab(tabName, btn) {
  document.querySelectorAll(".preview-pane").forEach((el) => (el.style.display = "none"));
  document.querySelectorAll(".preview-tab-btn").forEach((b) => b.classList.remove("btn-primary"));
  const target = document.getElementById("pane-" + tabName);
  if (target) target.style.display = "block";
  if (btn) btn.classList.add("btn-primary");
}

function showCitationQuote(citId, label, url, quote) {
  const box = document.getElementById("provenance-drawer");
  if (!box) return;
  box.style.display = "block";
  document.getElementById("prov-title").textContent = "[Zdroj #" + citId + "] " + label;
  const linkEl = document.getElementById("prov-url");
  if (url && /^https?:\/\//i.test(url)) {
    linkEl.href = url;
    linkEl.textContent = url;
    linkEl.style.display = "inline";
  } else {
    linkEl.style.display = "none";
  }
  document.getElementById("prov-quote").textContent = quote || "(Bez uložené citace)";
}

function attachJobStream(jobId) {
  const box = document.getElementById("job-progress-box");
  if (!box || !jobId) return;
  box.style.display = "block";
  const bar = document.getElementById("job-progress-bar");
  const msg = document.getElementById("job-progress-msg");
  const es = new EventSource("/jobs/" + encodeURIComponent(jobId) + "/events");
  es.onmessage = (ev) => {
    try {
      const data = JSON.parse(ev.data);
      if (bar) bar.style.width = (data.progress_pct || 0) + "%";
      if (msg) msg.textContent = data.message || data.status;
      if (data.status === "COMPLETED" || data.status === "FAILED") {
        es.close();
        setTimeout(() => window.location.reload(), 700);
      }
    } catch (e) {}
  };
  es.onerror = () => es.close();
}

function initDropzone() {
  const dz = document.getElementById("podklady-dropzone");
  const inp = document.getElementById("podklady-file-input");
  const form = document.getElementById("podklady-upload-form");
  if (!dz || !inp || !form) return;
  dz.addEventListener("click", () => inp.click());
  inp.addEventListener("change", () => {
    if (inp.files && inp.files.length > 0) form.submit();
  });
  dz.addEventListener("dragover", (e) => {
    e.preventDefault();
    dz.classList.add("dragover");
  });
  dz.addEventListener("dragleave", () => dz.classList.remove("dragover"));
  dz.addEventListener("drop", (e) => {
    e.preventDefault();
    dz.classList.remove("dragover");
    if (e.dataTransfer && e.dataTransfer.files.length > 0) {
      inp.files = e.dataTransfer.files;
      form.submit();
    }
  });
}

document.addEventListener("DOMContentLoaded", initDropzone);
