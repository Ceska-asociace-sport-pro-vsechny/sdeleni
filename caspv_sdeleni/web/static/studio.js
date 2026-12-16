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
  const elapsedEl = document.getElementById("job-progress-elapsed");
  const doneEl = document.getElementById("job-progress-done-link");

  let startedMs = Date.now();
  let startSynced = false;
  let finished = false;
  if (elapsedEl) elapsedEl.textContent = "(0 s)";
  const tickTimer = window.setInterval(() => {
    if (finished || !elapsedEl) return;
    const sec = Math.max(0, Math.floor((Date.now() - startedMs) / 1000));
    elapsedEl.textContent = "(" + sec + " s)";
  }, 1000);

  const es = new EventSource("/jobs/" + encodeURIComponent(jobId) + "/events");
  es.onmessage = (ev) => {
    try {
      const data = JSON.parse(ev.data);
      if (!startSynced && data.created_at_utc) {
        const parsedMs = Date.parse(data.created_at_utc);
        if (!Number.isNaN(parsedMs)) {
          startedMs = parsedMs;
          startSynced = true;
        }
      }
      if (bar) bar.style.width = (data.progress_pct || 0) + "%";
      if (msg) msg.textContent = data.message || data.status;
      if (data.status === "COMPLETED" || data.status === "FAILED") {
        finished = true;
        window.clearInterval(tickTimer);
        es.close();
        if (data.status === "COMPLETED" && doneEl && data.issue) {
          doneEl.innerHTML = "";
          const link = document.createElement("a");
          link.href = "/vydani/" + encodeURIComponent(data.issue);
          link.className = "btn btn-sm btn-primary";
          link.textContent = "Otevřít vygenerovaný Editor →";
          doneEl.appendChild(link);
        }
        setTimeout(() => {
          if (data.status === "COMPLETED" && data.issue) {
            window.location.href = "/vydani/" + encodeURIComponent(data.issue);
          } else {
            window.location.reload();
          }
        }, 1200);
      }
    } catch (e) {}
  };
  es.onerror = () => {
    finished = true;
    window.clearInterval(tickTimer);
    es.close();
    if (msg) {
      msg.textContent = (msg.textContent || "Průběh se aktualizuje") + " – obnovte stránku (F5) pro aktuální stav.";
    }
  };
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

function attachAiBusyForm(form) {
  if (!form || form.getAttribute("data-busy-bound") === "1") return;
  form.setAttribute("data-busy-bound", "1");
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
}

function _appendChatMeta(bubbleWrap, meta, form) {
  if (!bubbleWrap || !meta) return;
  const csrfEl = form ? form.querySelector('input[name="csrf_token"]') : null;
  const issueEl = form ? form.querySelector('input[name="issue"]') : null;
  const csrfVal = csrfEl ? csrfEl.value : "";
  const issueVal = (meta.issue || (issueEl ? issueEl.value : "") || "").trim();

  const hasActions =
    (meta.applied_bulletin && meta.rollback_rev_id) ||
    (Array.isArray(meta.updated_fields) && meta.updated_fields.length > 0) ||
    Boolean(meta.updated_rule_file);

  if (hasActions) {
    const row = document.createElement("div");
    row.style.display = "flex";
    row.style.flexWrap = "wrap";
    row.style.gap = "8px";
    row.style.marginTop = "8px";
    row.style.alignItems = "center";

    if (meta.applied_bulletin && meta.rollback_rev_id && issueVal) {
      const rbForm = document.createElement("form");
      rbForm.method = "post";
      rbForm.action = "/vydani/" + encodeURIComponent(issueVal) + "/obnovit-revizi";
      rbForm.style.display = "inline";

      const inpCsrf = document.createElement("input");
      inpCsrf.type = "hidden";
      inpCsrf.name = "csrf_token";
      inpCsrf.value = csrfVal;
      rbForm.appendChild(inpCsrf);

      const inpRev = document.createElement("input");
      inpRev.type = "hidden";
      inpRev.name = "rev_id";
      inpRev.value = String(meta.rollback_rev_id);
      rbForm.appendChild(inpRev);

      const rbBtn = document.createElement("button");
      rbBtn.type = "submit";
      rbBtn.className = "btn btn-sm";
      rbBtn.textContent = "Vrátit předchozí revizi";
      rbForm.appendChild(rbBtn);
      row.appendChild(rbForm);
    }

    if (Array.isArray(meta.updated_fields) && meta.updated_fields.length > 0) {
      const bFields = document.createElement("span");
      bFields.className = "badge badge-ok";
      bFields.textContent = "Změněno nastavení: " + meta.updated_fields.join(", ");
      row.appendChild(bFields);
    }

    if (meta.updated_rule_file) {
      const bRule = document.createElement("span");
      bRule.className = "badge badge-ok";
      bRule.textContent = "Upravena pravidla: " + meta.updated_rule_file;
      row.appendChild(bRule);
    }
    bubbleWrap.appendChild(row);
  }

  if (meta.needs_code_change && meta.code_change_request) {
    const box = document.createElement("div");
    box.style.marginTop = "10px";
    box.style.padding = "10px 12px";
    box.style.background = "#EEF4FA";
    box.style.border = "1px solid #B7CEE6";
    box.style.borderLeft = "4px solid var(--navy)";
    box.style.borderRadius = "8px";

    const title = document.createElement("div");
    title.style.fontSize = "0.84rem";
    title.style.color = "var(--navy)";
    title.style.fontWeight = "700";
    title.style.marginBottom = "4px";
    title.textContent = "Požadavek vyžaduje úpravu šablony nebo kódu (AI Správce)";
    box.appendChild(title);

    const req = document.createElement("div");
    req.style.fontSize = "0.86rem";
    req.style.marginBottom = "8px";
    req.style.whiteSpace = "pre-wrap";
    req.textContent = String(meta.code_change_request);
    box.appendChild(req);

    const hf = document.createElement("form");
    hf.method = "post";
    hf.action = "/asistent/spravce";
    hf.className = "ai-busy-form";
    hf.setAttribute("data-busy-text", "AI Správce navrhuje úpravu kódu a spouští testy v pískovišti");

    const hCsrf = document.createElement("input");
    hCsrf.type = "hidden";
    hCsrf.name = "csrf_token";
    hCsrf.value = csrfVal;
    hf.appendChild(hCsrf);

    const hPrompt = document.createElement("input");
    hPrompt.type = "hidden";
    hPrompt.name = "prompt";
    hPrompt.value = String(meta.code_change_request);
    hf.appendChild(hPrompt);

    const hBtn = document.createElement("button");
    hBtn.type = "submit";
    hBtn.className = "btn btn-sm btn-primary";
    hBtn.textContent = "Předat AI Správci a připravit návrh opravy kódu →";
    hf.appendChild(hBtn);

    const banner = document.createElement("div");
    banner.className = "ai-busy-banner";
    banner.style.display = "none";
    banner.style.marginTop = "8px";
    banner.setAttribute("role", "status");
    banner.setAttribute("aria-live", "polite");

    const spin = document.createElement("span");
    spin.className = "ai-spinner";
    spin.setAttribute("aria-hidden", "true");
    banner.appendChild(spin);

    const lbl = document.createElement("span");
    lbl.className = "ai-busy-label";
    lbl.textContent = "AI Správce pracuje…";
    banner.appendChild(lbl);
    hf.appendChild(banner);

    attachAiBusyForm(hf);
    box.appendChild(hf);
    bubbleWrap.appendChild(box);
  }
}

function initAiChatComposers() {
  document.querySelectorAll("form.ai-chat-form").forEach((form) => {
    const ta = form.querySelector('textarea[name="prompt"]');
    const btn = form.querySelector('button[type="submit"]');
    const scope = form.parentElement || document;
    let inFlight = false;

    if (ta) {
      ta.addEventListener("keydown", (ev) => {
        if (ev.key === "Enter" && !ev.shiftKey && !ev.isComposing) {
          ev.preventDefault();
          if (!inFlight && ta.value.trim()) {
            if (typeof form.requestSubmit === "function") form.requestSubmit();
            else form.dispatchEvent(new Event("submit", { cancelable: true, bubbles: true }));
          }
        }
      });
    }

    scope.querySelectorAll(".ai-quick-prompt-btn").forEach((qBtn) => {
      qBtn.addEventListener("click", () => {
        if (inFlight || !ta) return;
        const preset = (qBtn.getAttribute("data-prompt") || "").trim();
        if (!preset) return;
        const existing = ta.value.trim();
        ta.value = existing ? preset + "\n\nDoplňující pokyn redaktora: " + existing : preset;
        if (typeof form.requestSubmit === "function") form.requestSubmit();
        else form.dispatchEvent(new Event("submit", { cancelable: true, bubbles: true }));
      });
    });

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

    form.addEventListener("submit", async (ev) => {
      ev.preventDefault();
      if (inFlight) return;
      const promptText = ta ? ta.value.trim() : "";
      if (!promptText) return;

      const fd = new FormData(form);
      if (ta) ta.value = "";
      logEl.querySelectorAll(":scope > p").forEach((p) => p.remove());

      _appendChatBubble(logEl, "Vy", promptText, true);
      const typingBubble = _appendChatBubble(logEl, "AI Redaktor", "", false);
      typingBubble.body.innerHTML = "";
      const waitWrap = document.createElement("span");
      waitWrap.style.display = "inline-flex";
      waitWrap.style.alignItems = "center";
      waitWrap.style.gap = "8px";
      const waitSpin = document.createElement("span");
      waitSpin.className = "ai-spinner";
      waitSpin.setAttribute("aria-hidden", "true");
      const waitLabel = document.createElement("span");
      let waitSec = 0;
      waitLabel.textContent = "AI píše… (0 s)";
      waitWrap.appendChild(waitSpin);
      waitWrap.appendChild(waitLabel);
      typingBubble.body.appendChild(waitWrap);

      const waitTimer = window.setInterval(() => {
        waitSec += 1;
        waitLabel.textContent = "AI píše… (" + waitSec + " s)";
      }, 1000);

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
        typingBubble.body.innerHTML = "";
        if (!resp.ok || !data.ok) {
          typingBubble.body.textContent = data.error || "Chyba při komunikaci s AI Redaktorem.";
          typingBubble.wrap.style.borderColor = "#DC2626";
          typingBubble.wrap.style.background = "#FEECEC";
        } else {
          typingBubble.body.textContent = data.reply || "Hotovo.";
          _appendChatMeta(typingBubble.wrap, data.meta || {}, form);
          const mdArea = document.getElementById("md-editor");
          const ver = data.preview_ver || data.new_sha;
          if (data.meta && data.meta.applied_bulletin && mdArea && data.updated_markdown) {
            mdArea.value = data.updated_markdown;
            ["#pane-pdf iframe", "#pane-web iframe", "#pane-email iframe"].forEach((sel) => {
              const fr = document.querySelector(sel);
              if (fr && fr.src && ver) {
                fr.src = fr.src.replace(/([?&]v=)[^&]*/, "$1" + encodeURIComponent(ver));
              }
            });
          }
        }
      } catch (err) {
        typingBubble.body.innerHTML = "";
        typingBubble.body.textContent = "Nepodařilo se spojit se serverem.";
        typingBubble.wrap.style.borderColor = "#DC2626";
        typingBubble.wrap.style.background = "#FEECEC";
      } finally {
        window.clearInterval(waitTimer);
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
  document.querySelectorAll("form.ai-busy-form").forEach((form) => attachAiBusyForm(form));
}

document.addEventListener("DOMContentLoaded", () => {
  initDropzone();
  initLlmProviderModelPicker();
  initMailBackendFields();
  initAiChatComposers();
  initAiBusyForms();
});
