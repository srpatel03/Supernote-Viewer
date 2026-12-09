/**
 * Right Inspector Panel:
 * Thumbnails, Headings (with cropped handwritten preview), Keywords,
 * Links, Layers toggle, Recognized Text + Search, and Future AI Readiness.
 */

import { buildPageImageUrl } from "./viewer.js";

export class NoteInspector {
  constructor(callbacks) {
    this.callbacks = callbacks;
    this.noteInfo = null;
    this.currentPage = 0;
    this.activeTab = "thumbs";

    this.thumbsGrid = document.getElementById("thumbs-grid");
    this.inspectorBody = document.querySelector(".inspector-body");
    this.headingsList = document.getElementById("headings-list");
    this.keywordsList = document.getElementById("keywords-list");
    this.linksList = document.getElementById("links-list");
    this.layersList = document.getElementById("layers-list");
    this.textPre = document.getElementById("page-recognized-text");
    this.textSourceBadge = document.getElementById("text-source-badge");
    this.searchInput = document.getElementById("input-note-search");
    this.searchResultsEl = document.getElementById("note-search-results");
    this.aiStatusPill = document.getElementById("ai-status-pill");
    this.aiSettingsBox = document.getElementById("ai-settings-box");
    this.aiSetupGuide = document.getElementById("ai-setup-guide");
    this.aiReadinessEl = document.getElementById("ai-note-readiness");

    this.aiStatus = null;
    this._activeExtractJobId = null;
    this._activeSummaryJobId = null;

    this._mainPageBusy = false;
    this._thumbObserver = null;
    this._thumbImgs = new Map();
    this._thumbPending = new Set();
    this._thumbVisible = new Set();
    this._thumbInFlight = 0;
    this._maxThumbConcurrency = 2;

    this._setupTabs();
    this._setupActions();
  }

  _setupTabs() {
    document.querySelectorAll(".inspector-tab").forEach((btn) => {
      btn.addEventListener("click", () => {
        const tab = btn.dataset.tab;
        this.activeTab = tab;
        document.querySelectorAll(".inspector-tab").forEach((b) => {
          b.classList.toggle("active", b.dataset.tab === tab);
        });
        document.querySelectorAll(".inspector-pane").forEach((pane) => {
          pane.classList.toggle("hidden", pane.id !== `tab-${tab}`);
          pane.classList.toggle("active", pane.id === `tab-${tab}`);
        });
        if (tab === "text" && this.noteInfo) {
          this.loadPageText(this.currentPage);
        }
        if (tab === "ai") {
          this.loadAiStatus();
          if (this.noteInfo) {
            this.loadAiReadiness();
            this.loadCachedPageOcr(this.currentPage);
          }
        }
      });
    });
  }

  _setupActions() {
    document.getElementById("btn-reset-layers").addEventListener("click", () => {
      if (!this.noteInfo) return;
      this.callbacks.onResetLayers(this.currentPage);
      this.renderLayers(this.currentPage, {});
    });

    document.getElementById("btn-copy-text").addEventListener("click", async () => {
      const txt = this.textPre.textContent || "";
      if (!txt.trim()) return;
      try {
        await navigator.clipboard.writeText(txt);
        this.callbacks.onToast("Copied recognized text to clipboard");
      } catch {
        this.callbacks.onToast("Copy failed", true);
      }
    });

    const runSearch = () => this.searchNotebook();
    document.getElementById("btn-note-search").addEventListener("click", runSearch);
    this.searchInput.addEventListener("keydown", (e) => {
      if (e.key === "Enter") runSearch();
    });

    // Local AI controls
    document.getElementById("btn-ai-refresh").addEventListener("click", () => this.loadAiStatus(true));
    document.getElementById("btn-ai-settings").addEventListener("click", () => {
      this.aiSettingsBox.classList.toggle("hidden");
    });

    document.getElementById("ai-backend-select").addEventListener("change", (e) => {
      const ep = document.getElementById("ai-endpoint-input");
      if (e.target.value === "ollama" && ep.value.includes("1234")) {
        ep.value = "http://127.0.0.1:11434";
      } else if (e.target.value === "openai_local" && ep.value.includes("11434")) {
        ep.value = "http://127.0.0.1:1234";
      }
    });

    document.getElementById("btn-ai-save-config").addEventListener("click", () => this.saveAiConfig());
    document.getElementById("ai-provider-mode").addEventListener("change", () => this._syncAiSettingsVisibility());
    document.getElementById("ai-cloud-provider").addEventListener("change", () => this._syncCloudProviderFields(true));
    document.getElementById("btn-ai-clear-key").addEventListener("click", () => this.clearCloudApiKey());

    document.getElementById("ai-scope-select").addEventListener("change", (e) => {
      document.getElementById("ai-range-input").classList.toggle("hidden", e.target.value !== "range");
    });

    document.getElementById("ai-summary-style").addEventListener("change", (e) => {
      document.getElementById("ai-custom-prompt").classList.toggle("hidden", e.target.value !== "custom");
    });

    document.getElementById("btn-ai-extract").addEventListener("click", () => this.startExtractJob());
    document.getElementById("btn-ai-summarize").addEventListener("click", () => this.startSummaryJob());
    document.getElementById("btn-ai-extract-cancel").addEventListener("click", () => this.cancelJob("extract"));
    document.getElementById("btn-ai-summary-cancel").addEventListener("click", () => this.cancelJob("summarize"));

    document.getElementById("btn-ai-extract-copy").addEventListener("click", () => {
      this._copyText(document.getElementById("ai-extract-output").textContent, "Copied extracted text");
    });
    document.getElementById("btn-ai-summary-copy").addEventListener("click", () => {
      this._copyText(document.getElementById("ai-summary-output").textContent, "Copied summary");
    });
    document.getElementById("btn-ai-extract-download").addEventListener("click", () => {
      this._downloadMarkdown("extracted", document.getElementById("ai-extract-output").textContent);
    });
    document.getElementById("btn-ai-summary-download").addEventListener("click", () => {
      this._downloadMarkdown("summary", document.getElementById("ai-summary-output").textContent);
    });
  }

  async _copyText(txt, okMsg) {
    if (!txt || !txt.trim()) return;
    try {
      await navigator.clipboard.writeText(txt);
      this.callbacks.onToast(okMsg);
    } catch {
      this.callbacks.onToast("Copy failed", true);
    }
  }

  _downloadMarkdown(suffix, content) {
    if (!content || !content.trim()) return;
    const stem = (this.noteInfo?.name || "note").replace(/\.note$/i, "");
    const blob = new Blob([content], { type: "text/markdown;charset=utf-8" });
    const url = URL.createObjectURL(blob);
    const a = document.createElement("a");
    a.href = url;
    a.download = `${stem}_${suffix}.md`;
    a.click();
    setTimeout(() => URL.revokeObjectURL(url), 1000);
  }

  async loadAiStatus(forceRefresh = false) {
    try {
      const url = forceRefresh ? "/api/ai/status?refresh=1" : "/api/ai/status";
      const res = await fetch(url);
      if (!res.ok) return;
      const data = await res.json();
      this.aiStatus = data;
      this._renderAiStatus(data);
    } catch {
      this.aiStatusPill.textContent = "AI Unavailable";
      this.aiStatusPill.className = "ai-pill offline";
    }
  }

  _renderAiStatus(data) {
    const pill = this.aiStatusPill;
    const guide = this.aiSetupGuide;
    if (data.status === "ready" && data.using_cloud) {
      pill.className = "ai-pill cloud";
      pill.textContent = data.active_label || "Cloud AI Ready";
      if (data.resolved_cloud_model) {
        guide.classList.remove("hidden");
        guide.innerHTML = `Active model: <code>${this._esc(data.resolved_cloud_model)}</code>`;
      } else {
        guide.classList.add("hidden");
      }
    } else if (data.status === "ready") {
      pill.className = "ai-pill ready";
      pill.textContent = data.active_label || `Local AI Ready (${data.active_backend})`;
      guide.classList.add("hidden");
    } else if (data.status === "no_models") {
      pill.className = "ai-pill no_models";
      pill.textContent = "Local AI: No Models";
      guide.classList.remove("hidden");
      guide.innerHTML = `<strong>${this._esc(data.setup_hint)}</strong><br>Recommended: <code>ollama pull qwen2.5vl:7b</code> or <code>ollama pull gemma3:4b</code>`;
    } else {
      pill.className = "ai-pill offline";
      pill.textContent = data.active_label || "AI Offline";
      guide.classList.remove("hidden");
      guide.innerHTML = `<strong>AI Setup:</strong><br>${this._esc(data.setup_hint)}`;
    }

    const saved = data.saved_config || {};
    document.getElementById("ai-provider-mode").value = saved.provider_mode || data.provider_mode || "local";
    document.getElementById("ai-backend-select").value = data.active_backend || saved.backend || "ollama";
    document.getElementById("ai-endpoint-input").value = data.endpoint || saved.endpoint || "http://127.0.0.1:11434";
    document.getElementById("ai-cloud-provider").value = saved.cloud_provider || "gemini";
    document.getElementById("ai-cloud-endpoint").value = saved.cloud_endpoint || "";
    document.getElementById("ai-cloud-custom-model").value = saved.cloud_model || "";
    this._syncAiSettingsVisibility();
    this._syncCloudProviderFields(false);

    const models = data.models || [];
    const visionSel = document.getElementById("ai-vision-model-select");
    const textSel = document.getElementById("ai-text-model-select");
    visionSel.innerHTML = "";
    textSel.innerHTML = "";

    if (models.length === 0) {
      visionSel.innerHTML = '<option value="">(No local models detected)</option>';
      textSel.innerHTML = '<option value="">(No local models detected)</option>';
    } else {
      const visionFirst = [...models].sort((a, b) => Number(b.is_vision) - Number(a.is_vision));
      visionFirst.forEach((m) => {
        const opt = document.createElement("option");
        opt.value = m.name;
        opt.textContent = m.name + (m.is_vision ? " (Vision)" : "");
        visionSel.appendChild(opt);
      });
      models.forEach((m) => {
        const opt = document.createElement("option");
        opt.value = m.name;
        opt.textContent = m.name;
        textSel.appendChild(opt);
      });
      if (saved.vision_model && models.some((m) => m.name === saved.vision_model)) {
        visionSel.value = saved.vision_model;
      }
      if (saved.text_model && models.some((m) => m.name === saved.text_model)) {
        textSel.value = saved.text_model;
      }
    }

    const canRun = Boolean(this.noteInfo && data.status === "ready");
    const extractBtn = document.getElementById("btn-ai-extract");
    const summaryBtn = document.getElementById("btn-ai-summarize");
    const extractHdr = document.getElementById("ai-extract-heading");
    const summaryHdr = document.getElementById("ai-summary-heading");
    extractBtn.disabled = !canRun;
    summaryBtn.disabled = !canRun;

    if (data.using_cloud) {
      const cloudKey = saved.cloud_provider || "gemini";
      const providerName = (data.cloud_providers || {})[cloudKey]?.name || "Cloud AI";
      extractHdr.textContent = "1. Cloud AI Text Extraction";
      extractBtn.textContent = `Extract Text (${providerName})`;
      summaryHdr.textContent = "2. Cloud AI Summarization";
      summaryBtn.textContent = `Summarize (${providerName})`;
    } else {
      extractHdr.textContent = "1. Local AI Text Extraction";
      extractBtn.textContent = "Extract Handwriting Text (Local)";
      summaryHdr.textContent = "2. Local AI Summarization";
      summaryBtn.textContent = "Summarize Locally";
    }
  }

  _syncAiSettingsVisibility() {
    const mode = document.getElementById("ai-provider-mode").value;
    document.getElementById("ai-local-settings-group").classList.toggle("hidden", mode === "cloud");
    document.getElementById("ai-cloud-settings-group").classList.toggle("hidden", mode === "local");
  }

  _syncCloudProviderFields(resetToAuto = false) {
    const provider = document.getElementById("ai-cloud-provider").value;
    const isCustom = provider === "openai_custom";
    document.getElementById("ai-cloud-endpoint-wrap").classList.toggle("hidden", !isCustom);
    document.getElementById("ai-cloud-custom-model-wrap").classList.toggle("hidden", !isCustom);

    const saved = this.aiStatus?.saved_config || {};
    const discovered = (saved.cloud_provider === provider ? this.aiStatus?.cloud_models : []) || [];
    const autoName =
      saved.cloud_provider === provider && this.aiStatus?.resolved_cloud_model
        ? `Auto (${this.aiStatus.resolved_cloud_model})`
        : "Auto (Detect from API Key)";

    const modelSel = document.getElementById("ai-cloud-model-select");
    modelSel.innerHTML = "";
    const autoOpt = document.createElement("option");
    autoOpt.value = "";
    autoOpt.textContent = autoName;
    modelSel.appendChild(autoOpt);

    discovered.forEach((m) => {
      const opt = document.createElement("option");
      opt.value = m;
      opt.textContent = m;
      modelSel.appendChild(opt);
    });

    if (resetToAuto) {
      modelSel.value = "";
      document.getElementById("ai-cloud-custom-model").value = "";
    } else if (saved.cloud_provider === provider && saved.cloud_model) {
      if (!discovered.includes(saved.cloud_model)) {
        const savedOpt = document.createElement("option");
        savedOpt.value = saved.cloud_model;
        savedOpt.textContent = saved.cloud_model;
        modelSel.appendChild(savedOpt);
      }
      modelSel.value = saved.cloud_model;
    } else {
      modelSel.value = "";
    }

    const keyMeta = (this.aiStatus?.api_keys || {})[provider] || { has_key: false, hint: "" };
    const keyInput = document.getElementById("ai-api-key-input");
    const keyLabel = document.getElementById("ai-key-status-label");
    if (keyMeta.has_key) {
      keyLabel.textContent = `(Saved: ${keyMeta.hint})`;
      keyInput.placeholder = "Saved locally — paste new key to replace";
    } else {
      keyLabel.textContent = "(Not set)";
      keyInput.placeholder = "Paste API key...";
    }
    document.getElementById("btn-ai-clear-key").disabled = !keyMeta.has_key;
  }

  async clearCloudApiKey() {
    const provider = document.getElementById("ai-cloud-provider").value;
    try {
      const res = await fetch(`/api/ai/key/${encodeURIComponent(provider)}`, { method: "DELETE" });
      const data = await res.json();
      if (!res.ok) return;
      this.aiStatus = data.status;
      this._renderAiStatus(data.status);
      this.callbacks.onToast(`Cleared saved API key for ${provider}`);
    } catch {
      this.callbacks.onToast("Failed to clear API key", true);
    }
  }

  async saveAiConfig() {
    const apiKeyInput = document.getElementById("ai-api-key-input");
    const provider = document.getElementById("ai-cloud-provider").value;
    const selectedModel = document.getElementById("ai-cloud-model-select").value;
    const customModel = document.getElementById("ai-cloud-custom-model").value.trim();
    const chosenCloudModel =
      provider === "openai_custom" ? (customModel || selectedModel) : selectedModel;

    const payload = {
      provider_mode: document.getElementById("ai-provider-mode").value,
      backend: document.getElementById("ai-backend-select").value,
      endpoint: document.getElementById("ai-endpoint-input").value.trim(),
      vision_model: document.getElementById("ai-vision-model-select").value,
      text_model: document.getElementById("ai-text-model-select").value,
      cloud_provider: provider,
      cloud_model: chosenCloudModel,
      cloud_endpoint: document.getElementById("ai-cloud-endpoint").value.trim(),
    };
    const typedKey = apiKeyInput.value.trim();
    if (typedKey) {
      payload.api_key = typedKey;
    }
    try {
      const res = await fetch("/api/ai/config", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload),
      });
      const data = await res.json();
      if (!res.ok) {
        this.callbacks.onToast(data.error || "Invalid AI settings", true);
        return;
      }
      apiKeyInput.value = "";
      this.aiStatus = data.status;
      this._renderAiStatus(data.status);
      if (data.status.cloud_discovery_error) {
        this.callbacks.onToast(data.status.cloud_discovery_error, true);
      } else {
        this.aiSettingsBox.classList.add("hidden");
        this.callbacks.onToast("Saved AI settings locally");
      }
    } catch {
      this.callbacks.onToast("Failed to save AI settings", true);
    }
  }

  async loadAiReadiness() {
    if (!this.noteInfo) return;
    this.aiReadinessEl.textContent = "Checking notebook text & AI readiness...";
    try {
      const res = await fetch(`/api/ai/preview?path=${encodeURIComponent(this.noteInfo.path)}`);
      const data = await res.json();
      if (!res.ok) {
        this.aiReadinessEl.textContent = data.error || "Unable to inspect notebook.";
        return;
      }
      this.aiReadinessEl.innerHTML = `
        <strong>${this._esc(data.note_name)}</strong> (${data.total_pages} pages)<br>
        <span>${this._esc(data.message)}</span>
      `;
      if (this.aiStatus) {
        const canRun = this.aiStatus.status === "ready";
        document.getElementById("btn-ai-extract").disabled = !canRun;
        document.getElementById("btn-ai-summarize").disabled = !canRun;
      }
    } catch {
      this.aiReadinessEl.textContent = "Error checking AI readiness.";
    }
  }

  async loadCachedPageOcr(pageIdx) {
    if (!this.noteInfo) return;
    try {
      const res = await fetch(
        `/api/ai/extracted?path=${encodeURIComponent(this.noteInfo.path)}&page=${pageIdx}`
      );
      if (!res.ok) return;
      const rec = await res.json();
      const wrap = document.getElementById("ai-extract-output-wrap");
      const out = document.getElementById("ai-extract-output");
      if (rec.text && rec.text.trim()) {
        out.textContent = rec.text;
        wrap.classList.remove("hidden");
      } else if (!this._activeExtractJobId) {
        out.textContent = "";
        wrap.classList.add("hidden");
      }
    } catch {
      // ignore
    }
  }

  async startExtractJob() {
    if (!this.noteInfo) return;
    const body = {
      path: this.noteInfo.path,
      scope: document.getElementById("ai-scope-select").value,
      current_page: this.currentPage,
      page_range: document.getElementById("ai-range-input").value,
      model: document.getElementById("ai-vision-model-select").value,
      force_refresh: document.getElementById("chk-ai-force").checked,
    };
    const res = await fetch("/api/ai/extract", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
    });
    const data = await res.json();
    if (!res.ok) {
      this.callbacks.onToast(data.error || "Failed to start extraction", true);
      return;
    }
    this._activeExtractJobId = data.job_id;
    this._pollJob(data.job_id, "extract");
  }

  async startSummaryJob() {
    if (!this.noteInfo) return;
    const body = {
      path: this.noteInfo.path,
      scope: document.getElementById("ai-scope-select").value,
      current_page: this.currentPage,
      page_range: document.getElementById("ai-range-input").value,
      style: document.getElementById("ai-summary-style").value,
      custom_prompt: document.getElementById("ai-custom-prompt").value,
      text_model: document.getElementById("ai-text-model-select").value,
      vision_model: document.getElementById("ai-vision-model-select").value,
      force_refresh: document.getElementById("chk-ai-force").checked,
    };
    const res = await fetch("/api/ai/summarize", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
    });
    const data = await res.json();
    if (!res.ok) {
      this.callbacks.onToast(data.error || "Failed to start summarization", true);
      return;
    }
    this._activeSummaryJobId = data.job_id;
    this._pollJob(data.job_id, "summarize");
  }

  async cancelJob(kind) {
    const jobId = kind === "extract" ? this._activeExtractJobId : this._activeSummaryJobId;
    if (!jobId) return;
    await fetch(`/api/ai/jobs/${encodeURIComponent(jobId)}/cancel`, { method: "POST" });
  }

  async _pollJob(jobId, kind) {
    const isExtract = kind === "extract";
    const progRow = document.getElementById(isExtract ? "ai-extract-progress" : "ai-summary-progress");
    const statusEl = document.getElementById(isExtract ? "ai-extract-status" : "ai-summary-status");
    const barEl = document.getElementById(isExtract ? "ai-extract-bar" : "ai-summary-bar");
    const outWrap = document.getElementById(isExtract ? "ai-extract-output-wrap" : "ai-summary-output-wrap");
    const outEl = document.getElementById(isExtract ? "ai-extract-output" : "ai-summary-output");

    progRow.classList.remove("hidden");
    const tick = async () => {
      try {
        const res = await fetch(`/api/ai/jobs/${encodeURIComponent(jobId)}`);
        if (!res.ok) {
          progRow.classList.add("hidden");
          return;
        }
        const job = await res.json();
        const pct = Math.min(100, Math.round((job.current_step / Math.max(1, job.total_steps)) * 100));
        barEl.style.width = `${pct}%`;
        statusEl.textContent = job.message || "Working...";

        if (job.status === "running") {
          setTimeout(tick, 450);
          return;
        }

        progRow.classList.add("hidden");
        if (isExtract) this._activeExtractJobId = null;
        else this._activeSummaryJobId = null;

        if (job.status === "done" && job.result) {
          outWrap.classList.remove("hidden");
          outEl.textContent = isExtract
            ? job.result.combined_markdown || ""
            : job.result.summary || "";
          this.loadAiReadiness();
          if (this.activeTab === "text") this.loadPageText(this.currentPage);
        } else if (job.status === "cancelled") {
          this.callbacks.onToast("AI task cancelled");
        } else {
          this.callbacks.onToast(job.error || "AI task failed", true);
        }
      } catch {
        progRow.classList.add("hidden");
      }
    };
    tick();
  }

  loadNotebook(info, currentPage, layerOverrides = {}) {
    this.noteInfo = info;
    this.currentPage = currentPage;
    this.searchResultsEl.classList.add("hidden");
    this.searchResultsEl.innerHTML = "";

    this._renderThumbs();
    this._renderHeadings();
    this._renderKeywords();
    this._renderLinks();
    this.renderLayers(currentPage, layerOverrides);

    if (this.activeTab === "text") this.loadPageText(currentPage);
    if (this.activeTab === "ai") {
      this.loadAiReadiness();
      this.loadCachedPageOcr(currentPage);
    }
    if (this.aiStatus) {
      const canRun = this.aiStatus.status === "ready";
      document.getElementById("btn-ai-extract").disabled = !canRun;
      document.getElementById("btn-ai-summarize").disabled = !canRun;
    }
  }

  setMainPageBusy(busy) {
    this._mainPageBusy = Boolean(busy);
    if (!this._mainPageBusy) {
      this._pumpThumbnailQueue();
    }
  }

  getLoadedThumbnailSrc(pageIdx) {
    const img = this._thumbImgs.get(pageIdx);
    if (img && img.complete && img.naturalWidth > 0 && img.src) {
      return img.src;
    }
    return null;
  }

  onPageChanged(pageIdx, layerOverrides = {}) {
    this.currentPage = pageIdx;
    this.thumbsGrid.querySelectorAll(".thumb-card").forEach((card) => {
      const active = Number(card.dataset.page) === pageIdx;
      card.classList.toggle("active", active);
      if (active && this.activeTab === "thumbs") {
        card.scrollIntoView({ block: "nearest" });
      }
    });
    this.renderLayers(pageIdx, layerOverrides);
    if (this.activeTab === "text") {
      this.loadPageText(pageIdx);
    }
    if (this.activeTab === "ai") {
      this.loadCachedPageOcr(pageIdx);
    }
    this._pumpThumbnailQueue();
  }

  _renderThumbs() {
    if (this._thumbObserver) {
      this._thumbObserver.disconnect();
      this._thumbObserver = null;
    }
    this._thumbImgs.clear();
    this._thumbPending.clear();
    this._thumbVisible.clear();
    this._thumbInFlight = 0;

    this.thumbsGrid.innerHTML = "";
    const frag = document.createDocumentFragment();
    for (let i = 0; i < this.noteInfo.total_pages; i++) {
      const card = document.createElement("div");
      card.className = "thumb-card" + (i === this.currentPage ? " active" : "");
      card.dataset.page = String(i);

      const img = document.createElement("img");
      img.alt = `Page ${i + 1}`;
      img.dataset.thumbSrc = buildPageImageUrl(this.noteInfo.path, i, {}, 200);
      img.dataset.page = String(i);
      this._thumbImgs.set(i, img);

      const lbl = document.createElement("div");
      lbl.className = "thumb-label";
      lbl.textContent = `Page ${i + 1}`;

      card.append(img, lbl);
      card.addEventListener("click", () => this.callbacks.onJumpPage(i));
      frag.appendChild(card);
    }
    this.thumbsGrid.appendChild(frag);

    this._thumbObserver = new IntersectionObserver(
      (entries) => {
        for (const entry of entries) {
          const pIdx = Number(entry.target.dataset.page);
          const img = this._thumbImgs.get(pIdx);
          if (!img || !img.dataset.thumbSrc) continue;
          if (entry.isIntersecting) {
            this._thumbVisible.add(pIdx);
            this._thumbPending.add(pIdx);
          } else {
            this._thumbVisible.delete(pIdx);
          }
        }
        this._pumpThumbnailQueue();
      },
      { root: this.inspectorBody, rootMargin: "180px 0px" }
    );

    this.thumbsGrid.querySelectorAll(".thumb-card").forEach((card) => {
      this._thumbObserver.observe(card);
    });
  }

  _pumpThumbnailQueue() {
    if (this._mainPageBusy || !this.noteInfo) return;
    while (this._thumbInFlight < this._maxThumbConcurrency && this._thumbPending.size > 0) {
      // Pick visible thumbnails nearest to currentPage first
      let bestIdx = null;
      let bestScore = Infinity;
      for (const pIdx of this._thumbPending) {
        const isVis = this._thumbVisible.has(pIdx) ? 0 : 10000;
        const score = isVis + Math.abs(pIdx - this.currentPage);
        if (score < bestScore) {
          bestScore = score;
          bestIdx = pIdx;
        }
      }
      if (bestIdx === null) break;
      this._thumbPending.delete(bestIdx);
      const img = this._thumbImgs.get(bestIdx);
      if (!img || !img.dataset.thumbSrc || img.src) continue;

      const src = img.dataset.thumbSrc;
      delete img.dataset.thumbSrc;
      this._thumbInFlight++;
      const done = () => {
        this._thumbInFlight = Math.max(0, this._thumbInFlight - 1);
        this._pumpThumbnailQueue();
      };
      img.addEventListener("load", done, { once: true });
      img.addEventListener("error", done, { once: true });
      img.src = src;
    }
  }

  _renderHeadings() {
    const titles = this.noteInfo.titles || [];
    if (titles.length === 0) {
      this.headingsList.innerHTML = '<div class="empty-hint">No Supernote headings found in this notebook.</div>';
      return;
    }
    this.headingsList.innerHTML = "";
    titles.forEach((t) => {
      const item = document.createElement("div");
      item.className = "inspector-item";
      item.style.marginLeft = `${Math.max(0, (t.level - 1) * 10)}px`;

      const hdr = document.createElement("div");
      hdr.innerHTML = `<strong>Heading (L${t.level})</strong> · Page ${t.page + 1}`;

      const img = document.createElement("img");
      img.className = "heading-preview-img";
      img.loading = "lazy";
      img.alt = `Heading on page ${t.page + 1}`;
      img.src = `/api/notes/title-preview?path=${encodeURIComponent(this.noteInfo.path)}&title_index=${t.index}`;

      item.append(hdr, img);
      item.addEventListener("click", () => this.callbacks.onJumpPage(t.page));
      this.headingsList.appendChild(item);
    });
  }

  _renderKeywords() {
    const kws = this.noteInfo.keywords || [];
    if (kws.length === 0) {
      this.keywordsList.innerHTML = '<div class="empty-hint">No Supernote keywords found in this notebook.</div>';
      return;
    }
    this.keywordsList.innerHTML = "";
    kws.forEach((kw) => {
      const item = document.createElement("div");
      item.className = "inspector-item";
      item.innerHTML = `<strong>${this._esc(kw.keyword)}</strong><div class="saved-folder-path">Page ${kw.page + 1}</div>`;
      item.addEventListener("click", () => this.callbacks.onJumpPage(kw.page));
      this.keywordsList.appendChild(item);
    });
  }

  _renderLinks() {
    const links = this.noteInfo.links || [];
    if (links.length === 0) {
      this.linksList.innerHTML = '<div class="empty-hint">No Supernote links found in this notebook.</div>';
      return;
    }
    this.linksList.innerHTML = "";
    links.forEach((link) => {
      const item = document.createElement("div");
      item.className = "inspector-item";
      item.innerHTML = `
        <strong>${this._esc(link.label || "Link")}</strong>
        <div class="saved-folder-path">From Page ${link.page + 1} · ${this._esc(link.kind)}</div>
      `;
      item.addEventListener("click", () => {
        if (link.kind === "page" && typeof link.target_page === "number") {
          this.callbacks.onJumpPage(link.target_page);
        } else if (link.kind === "web" && link.url) {
          window.open(link.url, "_blank", "noopener,noreferrer");
        } else if (link.filepath) {
          this.callbacks.onToast(`Linked file: ${link.filepath}`);
        }
      });
      this.linksList.appendChild(item);
    });
  }

  renderLayers(pageIdx, overrides = {}) {
    if (!this.noteInfo) return;
    const page = this.noteInfo.pages[pageIdx];
    if (!page || !page.layers || page.layers.length === 0) {
      this.layersList.innerHTML = '<div class="empty-hint">No layer metadata on this page.</div>';
      return;
    }
    this.layersList.innerHTML = "";
    page.layers.forEach((layer) => {
      const row = document.createElement("label");
      row.className = "layer-row";

      const left = document.createElement("span");
      left.textContent = layer.name + (layer.has_content ? "" : " (empty)");

      const chk = document.createElement("input");
      chk.type = "checkbox";
      chk.checked =
        layer.name in overrides ? Boolean(overrides[layer.name]) : Boolean(layer.visible_default);
      chk.addEventListener("change", () => {
        this.callbacks.onLayerToggle(pageIdx, layer.name, chk.checked);
      });

      row.append(left, chk);
      this.layersList.appendChild(row);
    });
  }

  async loadPageText(pageIdx) {
    if (!this.noteInfo) return;
    this.textPre.textContent = "Loading text...";
    this.textSourceBadge.classList.add("hidden");
    try {
      const url = `/api/notes/text?path=${encodeURIComponent(this.noteInfo.path)}&page=${pageIdx}`;
      const res = await fetch(url);
      const data = await res.json();
      if (!res.ok) {
        this.textPre.textContent = data.error || "Failed to load text.";
        return;
      }
      if (data.text && data.text.trim()) {
        this.textPre.textContent = data.text;
        this.textSourceBadge.textContent = "Supernote RTR";
        this.textSourceBadge.classList.remove("hidden");
        return;
      }
      // Fall back to cached Local AI extracted text if available
      const aiRes = await fetch(
        `/api/ai/extracted?path=${encodeURIComponent(this.noteInfo.path)}&page=${pageIdx}`
      );
      if (aiRes.ok) {
        const aiData = await aiRes.json();
        if (aiData.text && aiData.text.trim()) {
          this.textPre.textContent = aiData.text;
          this.textSourceBadge.textContent = `Local AI (${aiData.model || "OCR"})`;
          this.textSourceBadge.classList.remove("hidden");
          return;
        }
      }
      this.textPre.textContent =
        "(No embedded recognized text on this page — open the AI tab to extract handwriting locally.)";
    } catch {
      this.textPre.textContent = "Error loading recognized text.";
    }
  }

  async searchNotebook() {
    if (!this.noteInfo) return;
    const q = this.searchInput.value.trim();
    if (!q) {
      this.searchResultsEl.classList.add("hidden");
      return;
    }
    this.searchResultsEl.classList.remove("hidden");
    this.searchResultsEl.innerHTML = '<div class="empty-hint">Searching...</div>';
    try {
      const url = `/api/notes/search?path=${encodeURIComponent(this.noteInfo.path)}&q=${encodeURIComponent(q)}`;
      const res = await fetch(url);
      const data = await res.json();
      const matches = data.matches || [];
      if (matches.length === 0) {
        this.searchResultsEl.innerHTML = '<div class="empty-hint">No matches found in this notebook.</div>';
        return;
      }
      this.searchResultsEl.innerHTML = "";
      matches.forEach((m) => {
        const item = document.createElement("div");
        item.className = "inspector-item";
        item.innerHTML = `<strong>Page ${m.page + 1} (${this._esc(m.source)})</strong><div class="saved-folder-path">${this._esc(m.snippet)}</div>`;
        item.addEventListener("click", () => this.callbacks.onJumpPage(m.page));
        this.searchResultsEl.appendChild(item);
      });
    } catch {
      this.searchResultsEl.innerHTML = '<div class="empty-hint">Search failed.</div>';
    }
  }

  _esc(str) {
    return String(str)
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;");
  }
}
