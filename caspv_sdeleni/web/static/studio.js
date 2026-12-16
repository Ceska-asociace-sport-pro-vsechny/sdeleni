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

function generateStrongPassword(inputId, btn) {
  const inp = document.getElementById(inputId);
  if (!inp || !window.crypto || !window.crypto.getRandomValues) return;
  const words = [
    "sokol", "beh", "hora", "louka", "les", "reka", "pole", "most",
    "brana", "cesta", "strom", "kvet", "mrak", "vitr", "slunce", "hvezda",
    "mesto", "zamek", "studna", "pramen", "skala", "stezka", "jitro", "vecer",
    "jaro", "leto", "podzim", "zima", "kolo", "mic", "start", "cil"
  ];
  const buf = new Uint32Array(5);
  window.crypto.getRandomValues(buf);
  const picked = [];
  for (let i = 0; i < 4; i++) {
    picked.push(words[buf[i] % words.length]);
  }
  const num = 10 + (buf[4] % 90);
  inp.value = picked.join("-") + "-" + num;
  inp.type = "text";
  if (btn) btn.textContent = "Vygenerováno (uložte v prohlížeči)";
}

function togglePasswordVisibility(inputId, btn) {
  const inp = document.getElementById(inputId);
  if (!inp) return;
  const show = inp.type === "password";
  inp.type = show ? "text" : "password";
  if (btn) btn.textContent = show ? "Skrýt" : "Zobrazit";
}

function copyFieldText(inputId, btn) {
  const inp = document.getElementById(inputId);
  if (!inp) return;
  inp.select();
  inp.setSelectionRange(0, 99999);
  if (navigator.clipboard && navigator.clipboard.writeText) {
    navigator.clipboard.writeText(inp.value).catch(() => {});
  } else {
    try { document.execCommand("copy"); } catch (e) {}
  }
  if (btn) {
    const orig = btn.textContent;
    btn.textContent = "Zkopírováno";
    setTimeout(() => { btn.textContent = orig; }, 1800);
  }
}

function renderLlmModelOptions(modelSel, list, preferredId) {
  if (!modelSel) return;
  const items = Array.isArray(list) ? list : [];
  modelSel.innerHTML = "";
  let matched = false;
  items.forEach((m) => {
    const opt = document.createElement("option");
    opt.value = m.id;
    opt.textContent = m.label || m.id;
    if (preferredId && m.id === preferredId) {
      opt.selected = true;
      matched = true;
    }
    modelSel.appendChild(opt);
  });
  if (preferredId && !matched && items.length > 0) {
    const customOpt = document.createElement("option");
    customOpt.value = preferredId;
    customOpt.textContent = preferredId + " (uložený model)";
    customOpt.selected = true;
    modelSel.appendChild(customOpt);
  } else if (!matched && modelSel.options.length > 0) {
    modelSel.options[0].selected = true;
  }
}

function initLlmProviderModelPicker() {
  const provSel = document.getElementById("llm_provider");
  const modelSel = document.getElementById("llm_model");
  const catEl = document.getElementById("llm-catalog-json");
  if (!provSel || !modelSel || !catEl) return;
  let catalog = {};
  try {
    catalog = JSON.parse(catEl.textContent || "{}");
  } catch (e) {
    return;
  }
  const initialModel = modelSel.getAttribute("data-current-model") || modelSel.value || "";
  const applyProvider = (useInitial) => {
    const prov = provSel.value || "gemini";
    const list = catalog[prov] || catalog["gemini"] || [];
    renderLlmModelOptions(modelSel, list, useInitial ? initialModel : "");
  };
  applyProvider(true);
  provSel.addEventListener("change", () => applyProvider(false));
}

async function refreshLiveLlmModels(btn) {
  const provSel = document.getElementById("llm_provider");
  const modelSel = document.getElementById("llm_model");
  const keyInp = document.getElementById("llm_api_key");
  const noteEl = document.getElementById("llm-models-note");
  if (!provSel || !modelSel) return;
  const form = provSel.closest("form");
  const csrfEl = form ? form.querySelector('input[name="csrf_token"]') : null;
  const body = new URLSearchParams();
  body.set("provider", provSel.value || "gemini");
  body.set("api_key", keyInp ? keyInp.value || "" : "");
  if (csrfEl && csrfEl.value) body.set("csrf_token", csrfEl.value);
  if (btn) btn.disabled = true;
  if (noteEl) noteEl.textContent = "Načítám aktuální modely z API…";
  try {
    const resp = await fetch("/api/llm/models", {
      method: "POST",
      headers: { "Content-Type": "application/x-www-form-urlencoded" },
      body: body.toString(),
    });
    const data = await resp.json();
    if (Array.isArray(data.models) && data.models.length > 0) {
      renderLlmModelOptions(modelSel, data.models, modelSel.value);
    }
    if (noteEl) {
      noteEl.textContent = data.live
        ? "Načten živý seznam (" + data.models.length + " modelů přímo z API)."
        : (data.note || "Zobrazen vestavěný aktuální katalog.");
    }
  } catch (e) {
    if (noteEl) noteEl.textContent = "Nepodařilo se spojit s endpointem modelů.";
  } finally {
    if (btn) btn.disabled = false;
  }
}

function initMailBackendFields() {
  const sel = document.getElementById("mail_backend");
  if (!sel) return;
  const presetsEl = document.getElementById("mail-presets-json");
  let presets = {};
  try {
    presets = presetsEl ? JSON.parse(presetsEl.textContent || "{}") : {};
  } catch (e) {}

  const smtpWrap = document.getElementById("mail-custom-servers");
  const hintBox = document.getElementById("mail-provider-hint");
  const smtpHost = document.getElementById("mail_smtp_host");
  const smtpPort = document.getElementById("mail_smtp_port");
  const imapHost = document.getElementById("mail_imap_host");
  const imapPort = document.getElementById("mail_imap_port");
  const pwLabel = document.getElementById("mail_password_label");

  const updateMailUi = () => {
    const val = sel.value || "smtp_imap";
    const p = presets[val] || {};
    const isPreset = val === "google" || val === "microsoft";
    if (smtpWrap) smtpWrap.style.display = isPreset ? "none" : "block";
    if (isPreset && p.smtp_host) {
      if (smtpHost) smtpHost.value = p.smtp_host;
      if (smtpPort) smtpPort.value = String(p.smtp_port || 587);
      if (imapHost) imapHost.value = p.imap_host;
      if (imapPort) imapPort.value = String(p.imap_port || 993);
    }
    if (hintBox) {
      if (val === "google") {
        hintBox.style.display = "block";
        hintBox.innerHTML =
          "<strong>Google (Gmail / Google Workspace):</strong> Servery <code>smtp.gmail.com:587</code> a <code>imap.gmail.com:993</code> se nastaví automaticky. Do pole hesla zadejte <strong>Heslo aplikace (App Password)</strong> z nastavení Google účtu (nebo <code>oauth2:TOKEN</code>).";
      } else if (val === "microsoft") {
        hintBox.style.display = "block";
        hintBox.innerHTML =
          "<strong>Microsoft (Outlook / Microsoft 365):</strong> Servery <code>smtp.office365.com:587</code> a <code>outlook.office365.com:993</code> se nastaví automaticky. Zadejte e-mail schránky a <strong>Heslo aplikace</strong> nebo <code>oauth2:TOKEN</code>.";
      } else {
        hintBox.style.display = "none";
        hintBox.textContent = "";
      }
    }
    if (pwLabel) {
      pwLabel.textContent = isPreset ? "Heslo aplikace (nebo oauth2:TOKEN)" : "Heslo ke schránce";
    }
  };

  updateMailUi();
  sel.addEventListener("change", updateMailUi);
}

function _appendChatBubble(logEl, authorLabel, text, isUser) {
  const wrap = document.createElement("div");
  wrap.style.padding = "8px 10px";
  wrap.style.borderRadius = "8px";
  wrap.style.background = isUser ? "#E8F1FC" : "#FFFFFF";
  wrap.style.border = "1px solid var(--border)";

  const hdr = document.createElement("div");
  hdr.style.fontSize = "0.78rem";
  hdr.style.color = "var(--muted)";
  hdr.style.marginBottom = "3px";
  const strong = document.createElement("strong");
  strong.textContent = authorLabel;
  hdr.appendChild(strong);
  hdr.appendChild(document.createTextNode(" · právě teď"));

  const body = document.createElement("div");
  body.style.whiteSpace = "pre-wrap";
  body.style.fontSize = "0.9rem";
  body.textContent = text;

  wrap.appendChild(hdr);
  wrap.appendChild(body);
  logEl.appendChild(wrap);
  logEl.scrollTop = logEl.scrollHeight;
  return { wrap, body };
}

function initAiChatComposers() {
  document.querySelectorAll("form.ai-chat-form").forEach((form) => {
    const ta = form.querySelector('textarea[name="prompt"]');
    const btn = form.querySelector('button[type="submit"]');
    if (ta) {
      ta.addEventListener("keydown", (ev) => {
        if (ev.key === "Enter" && !ev.shiftKey && !ev.isComposing) {
          ev.preventDefault();
          if (ta.value.trim()) {
            if (typeof form.requestSubmit === "function") form.requestSubmit();
            else form.dispatchEvent(new Event("submit", { cancelable: true, bubbles: true }));
          }
        }
      });
    }

    const logEl = form.parentElement ? form.parentElement.querySelector(".ai-chat-log") : null;
    if (!logEl || typeof window.fetch !== "function" || typeof window.FormData !== "function") {
      form.addEventListener("submit", () => {
        if (btn) {
          btn.disabled = true;
          btn.textContent = btn.getAttribute("data-pending-text") || "AI píše…";
        }
      });
      return;
    }

    let inFlight = false;
    form.addEventListener("submit", async (ev) => {
      ev.preventDefault();
      if (inFlight) return;
      const promptText = ta ? ta.value.trim() : "";
      if (!promptText) return;

      const fd = new FormData(form);
      if (ta) ta.value = "";
      logEl.querySelectorAll(":scope > p").forEach((p) => p.remove());

      _appendChatBubble(logEl, "Vy", promptText, true);
      const typingBubble = _appendChatBubble(logEl, "AI Redaktor", "AI píše…", false);

      const origBtnText = btn ? btn.textContent : "";
      inFlight = true;
      if (btn) {
        btn.disabled = true;
        btn.textContent = btn.getAttribute("data-pending-text") || "AI píše…";
      }

      try {
        const resp = await fetch(form.action, {
          method: "POST",
          headers: { Accept: "application/json", "X-Requested-With": "fetch" },
          body: fd,
        });
        const data = await resp.json();
        if (!resp.ok || !data.ok) {
          typingBubble.body.textContent = data.error || "Chyba při komunikaci s AI Redaktorem.";
          typingBubble.wrap.style.borderColor = "#DC2626";
          typingBubble.wrap.style.background = "#FEECEC";
        } else {
          typingBubble.body.textContent = data.reply || "Hotovo.";
          const mdArea = document.getElementById("md-editor");
          if (data.meta && data.meta.applied_bulletin && mdArea && data.updated_markdown) {
            mdArea.value = data.updated_markdown;
            ["#pane-pdf iframe", "#pane-web iframe", "#pane-email iframe"].forEach((sel) => {
              const fr = document.querySelector(sel);
              if (fr && fr.src && data.new_sha) {
                fr.src = fr.src.replace(/([?&]v=)[^&]*/, "$1" + encodeURIComponent(data.new_sha));
              }
            });
          }
        }
      } catch (err) {
        typingBubble.body.textContent = "Nepodařilo se spojit se serverem.";
        typingBubble.wrap.style.borderColor = "#DC2626";
        typingBubble.wrap.style.background = "#FEECEC";
      } finally {
        inFlight = false;
        if (btn) {
          btn.disabled = false;
          btn.textContent = origBtnText || "Odeslat AI Redaktorovi";
        }
        logEl.scrollTop = logEl.scrollHeight;
        if (ta) ta.focus();
      }
    });
  });
}

function initAiBusyForms() {
  document.querySelectorAll("form.ai-busy-form").forEach((form) => {
    let lastClickedBtn = null;
    form.querySelectorAll('button[type="submit"], input[type="submit"]').forEach((btn) => {
      btn.addEventListener("click", () => {
        lastClickedBtn = btn;
      });
    });
    form.addEventListener("submit", (ev) => {
      const submitter = ev.submitter || lastClickedBtn;
      if (submitter && submitter.name) {
        let hidden = form.querySelector('input[type="hidden"][data-busy-submitter="1"]');
        if (!hidden) {
          hidden = document.createElement("input");
          hidden.type = "hidden";
          hidden.setAttribute("data-busy-submitter", "1");
          form.appendChild(hidden);
        }
        hidden.name = submitter.name;
        hidden.value = submitter.value || "";
      }
      form.querySelectorAll('button[type="submit"], input[type="submit"]').forEach((b) => {
        b.disabled = true;
      });
      const banner = form.querySelector(".ai-busy-banner");
      const label = form.querySelector(".ai-busy-label");
      const baseText = form.getAttribute("data-busy-text") || "AI právě zpracovává váš požadavek";
      if (banner) banner.style.display = "flex";
      let sec = 0;
      if (label) label.textContent = baseText + "… (" + sec + " s)";
      window.setInterval(() => {
        sec += 1;
        if (label) label.textContent = baseText + "… (" + sec + " s)";
      }, 1000);
    });
  });
}

document.addEventListener("DOMContentLoaded", () => {
  initDropzone();
  initLlmProviderModelPicker();
  initMailBackendFields();
  initAiChatComposers();
  initAiBusyForms();
});
