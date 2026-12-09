/**
 * Page Viewport renderer: single-page & continuous scroll, zoom/pan,
 * paper tone filters, and interactive Supernote link hotspots.
 */

export function buildLayerSpec(layerOverrides) {
  if (!layerOverrides || Object.keys(layerOverrides).length === 0) return "";
  return Object.entries(layerOverrides)
    .map(([name, vis]) => `${name}:${vis ? 1 : 0}`)
    .join(",");
}

export function buildPageImageUrl(notePath, pageIdx, layerOverrides = {}, thumbWidth = 0) {
  const params = new URLSearchParams({
    path: notePath,
    page: String(pageIdx),
  });
  const spec = buildLayerSpec(layerOverrides);
  if (spec) params.set("layers", spec);
  if (thumbWidth > 0) params.set("thumb", String(thumbWidth));
  return `/api/notes/page?${params.toString()}`;
}

export class NoteViewer {
  constructor(callbacks) {
    this.callbacks = callbacks;
    this.viewport = document.getElementById("viewer-viewport");
    this.canvasContainer = document.getElementById("viewer-canvas-container");
    this.welcomeState = document.getElementById("welcome-state");
    this.loadingEl = document.getElementById("viewer-loading");
    this.zoomReadout = document.getElementById("zoom-readout");
    this.btnFitWidth = document.getElementById("btn-fit-width");
    this.btnFitPage = document.getElementById("btn-fit-page");

    this.noteInfo = null;
    this.currentPage = 0;
    this.viewMode = "single"; // 'single' | 'continuous'
    this.zoomMode = "fit-width"; // 'fit-width' | 'fit-page' | 'manual'
    this.zoomScale = 1.0;
    this.paperMode = "normal"; // 'normal' | 'warm' | 'invert'
    this.layerOverrides = {}; // { pageIdx: { LAYER: bool } }

    this._observer = null;
    this._renderSeq = 0;
    this._prefetchTimer = null;
    this._prefetched = new Map();
    this._setupPanAndWheel();
  }

  setPaperMode(mode) {
    this.paperMode = mode;
    this.viewport.classList.remove("paper-warm", "paper-invert");
    if (mode === "warm") this.viewport.classList.add("paper-warm");
    if (mode === "invert") this.viewport.classList.add("paper-invert");
  }

  setViewMode(mode) {
    if (this.viewMode === mode) return;
    this.viewMode = mode;
    if (this.noteInfo) {
      this.render();
    }
  }

  loadNotebook(info, startPage = 0) {
    this.noteInfo = info;
    this.currentPage = Math.max(0, Math.min(startPage, info.total_pages - 1));
    this.layerOverrides = {};
    this.welcomeState.classList.add("hidden");
    this.canvasContainer.classList.remove("hidden");
    this.render();
  }

  getPageOverrides(pageIdx = this.currentPage) {
    return this.layerOverrides[pageIdx] || {};
  }

  setLayerVisibility(pageIdx, layerName, visible) {
    if (!this.layerOverrides[pageIdx]) this.layerOverrides[pageIdx] = {};
    this.layerOverrides[pageIdx][layerName] = visible;
    this._refreshPageImage(pageIdx);
  }

  resetPageLayers(pageIdx) {
    delete this.layerOverrides[pageIdx];
    this._refreshPageImage(pageIdx);
  }

  goToPage(pageIdx) {
    if (!this.noteInfo) return;
    const clamped = Math.max(0, Math.min(pageIdx, this.noteInfo.total_pages - 1));
    const changed = clamped !== this.currentPage;
    this.currentPage = clamped;

    if (this.viewMode === "single") {
      this.render();
      this.viewport.scrollTop = 0;
    } else {
      const frame = this.canvasContainer.querySelector(`.page-frame[data-page="${clamped}"]`);
      if (frame) {
        frame.scrollIntoView({ behavior: "smooth", block: "start" });
      }
    }

    if (changed || this.viewMode === "single") {
      this.callbacks.onPageChange(this.currentPage);
    }
  }

  setFitWidth() {
    this.zoomMode = "fit-width";
    this._updateZoomUI();
    this._applyDimensions();
  }

  setFitPage() {
    this.zoomMode = "fit-page";
    this._updateZoomUI();
    this._applyDimensions();
  }

  zoomBy(deltaFactor) {
    if (!this.noteInfo) return;
    const current = this._computeEffectiveScale(this.currentPage);
    this.zoomMode = "manual";
    this.zoomScale = Math.max(0.2, Math.min(4.0, current * deltaFactor));
    this._updateZoomUI();
    this._applyDimensions();
  }

  _computeEffectiveScale(pageIdx) {
    const page = this.noteInfo.pages[pageIdx] || {
      width: this.noteInfo.width,
      height: this.noteInfo.height,
    };
    const availW = Math.max(200, this.viewport.clientWidth - 48);
    const availH = Math.max(200, this.viewport.clientHeight - 48);

    if (this.zoomMode === "fit-width") {
      return availW / page.width;
    }
    if (this.zoomMode === "fit-page") {
      return Math.min(availW / page.width, availH / page.height);
    }
    return this.zoomScale;
  }

  _updateZoomUI() {
    this.btnFitWidth.classList.toggle("active", this.zoomMode === "fit-width");
    this.btnFitPage.classList.toggle("active", this.zoomMode === "fit-page");
    if (!this.noteInfo) {
      this.zoomReadout.textContent = "Fit W";
      return;
    }
    const scale = this._computeEffectiveScale(this.currentPage);
    this.zoomReadout.textContent = `${Math.round(scale * 100)}%`;
  }

  _applyDimensions() {
    if (!this.noteInfo) return;
    const frames = this.canvasContainer.querySelectorAll(".page-frame");
    frames.forEach((frame) => {
      const idx = Number(frame.dataset.page);
      const page = this.noteInfo.pages[idx];
      if (!page) return;
      const scale = this._computeEffectiveScale(idx);
      frame.style.width = `${Math.round(page.width * scale)}px`;
      frame.style.height = `${Math.round(page.height * scale)}px`;
    });
    this._updateZoomUI();
  }

  _refreshPageImage(pageIdx) {
    if (!this.noteInfo) return;
    const frame = this.canvasContainer.querySelector(`.page-frame[data-page="${pageIdx}"]`);
    if (!frame) return;
    const img = frame.querySelector("img");
    if (!img) return;
    const url = buildPageImageUrl(
      this.noteInfo.path,
      pageIdx,
      this.getPageOverrides(pageIdx)
    );
    img.src = url;
  }

  _createPageFrame(pageIdx, eager = true, seq = 0) {
    const page = this.noteInfo.pages[pageIdx];
    const scale = this._computeEffectiveScale(pageIdx);
    const frame = document.createElement("div");
    frame.className = "page-frame";
    frame.dataset.page = String(pageIdx);
    frame.style.width = `${Math.round(page.width * scale)}px`;
    frame.style.height = `${Math.round(page.height * scale)}px`;

    const img = document.createElement("img");
    img.className = "page-main-img";
    img.alt = `Page ${pageIdx + 1}`;
    img.draggable = false;
    const url = buildPageImageUrl(
      this.noteInfo.path,
      pageIdx,
      this.getPageOverrides(pageIdx)
    );

    if (eager) {
      let previewImg = null;
      const thumbPreview = this.callbacks.getThumbSrc?.(pageIdx);
      if (thumbPreview) {
        previewImg = document.createElement("img");
        previewImg.className = "page-preview-img";
        previewImg.alt = "";
        previewImg.draggable = false;
        previewImg.src = thumbPreview;
        frame.appendChild(previewImg);
        img.style.opacity = "0";
      }

      this.loadingEl.classList.remove("hidden");
      this.callbacks.onLoadStart?.();

      const finish = (ok) => {
        if (previewImg) previewImg.remove();
        img.style.opacity = "1";
        if (seq === 0 || seq === this._renderSeq) {
          this.loadingEl.classList.add("hidden");
          this.callbacks.onLoadEnd?.();
          if (ok && this.viewMode === "single") {
            this._schedulePrefetch(pageIdx);
          }
        }
      };

      img.addEventListener("load", () => finish(true), { once: true });
      img.addEventListener("error", () => finish(false), { once: true });
      img.src = url;
    } else {
      img.dataset.src = url;
    }

    frame.appendChild(img);
    this._attachLinksToFrame(frame, pageIdx, page);
    return frame;
  }

  _schedulePrefetch(pageIdx) {
    clearTimeout(this._prefetchTimer);
    if (!this.noteInfo) return;
    const notePath = this.noteInfo.path;
    const total = this.noteInfo.total_pages;
    this._prefetchTimer = setTimeout(() => {
      if (!this.noteInfo || this.noteInfo.path !== notePath) return;
      const neighbors = [pageIdx + 1, pageIdx - 1].filter((p) => p >= 0 && p < total);
      for (const nIdx of neighbors) {
        const url = buildPageImageUrl(notePath, nIdx, this.getPageOverrides(nIdx));
        if (this._prefetched.has(url)) continue;
        const pre = new Image();
        pre.src = url;
        this._prefetched.set(url, pre);
        if (this._prefetched.size > 10) {
          const oldest = this._prefetched.keys().next().value;
          this._prefetched.delete(oldest);
        }
      }
    }, 45);
  }

  _attachLinksToFrame(frame, pageIdx, page) {
    const links = (this.noteInfo.links || []).filter((l) => l.page === pageIdx && l.rect);
    for (const link of links) {
      const [left, top, right, bottom] = link.rect;
      const pw = link.page_width || page.width;
      const ph = link.page_height || page.height;
      const hotspot = document.createElement("div");
      hotspot.className = "link-hotspot";
      hotspot.style.left = `${(left / pw) * 100}%`;
      hotspot.style.top = `${(top / ph) * 100}%`;
      hotspot.style.width = `${Math.max(1, ((right - left) / pw) * 100)}%`;
      hotspot.style.height = `${Math.max(1, ((bottom - top) / ph) * 100)}%`;
      hotspot.title = link.label || "Open link";

      hotspot.addEventListener("click", (e) => {
        e.stopPropagation();
        if (link.kind === "page" && typeof link.target_page === "number") {
          this.goToPage(link.target_page);
        } else if (link.kind === "web" && link.url) {
          window.open(link.url, "_blank", "noopener,noreferrer");
        } else if (link.filepath) {
          this.callbacks.onToast(`Linked file: ${link.filepath}`);
        }
      });
      frame.appendChild(hotspot);
    }
  }

  render() {
    if (!this.noteInfo) return;
    if (this._observer) {
      this._observer.disconnect();
      this._observer = null;
    }
    this.canvasContainer.innerHTML = "";

    if (this.viewMode === "single") {
      const seq = ++this._renderSeq;
      const frame = this._createPageFrame(this.currentPage, true, seq);
      this.canvasContainer.appendChild(frame);
      this._updateZoomUI();
      return;
    }

    this._renderSeq++;
    this.callbacks.onLoadEnd?.();

    // Continuous Scroll mode with IntersectionObserver lazy loading + active page tracking
    const frag = document.createDocumentFragment();
    for (let i = 0; i < this.noteInfo.total_pages; i++) {
      const eager = Math.abs(i - this.currentPage) <= 1;
      frag.appendChild(this._createPageFrame(i, eager));
    }
    this.canvasContainer.appendChild(frag);
    this._updateZoomUI();

    this._observer = new IntersectionObserver(
      (entries) => {
        let bestVisible = null;
        for (const entry of entries) {
          if (entry.isIntersecting) {
            const img = entry.target.querySelector("img");
            if (img && img.dataset.src && !img.src) {
              img.src = img.dataset.src;
              delete img.dataset.src;
            }
            if (!bestVisible || entry.intersectionRatio > bestVisible.intersectionRatio) {
              bestVisible = entry;
            }
          }
        }
        if (bestVisible) {
          const pIdx = Number(bestVisible.target.dataset.page);
          if (pIdx !== this.currentPage) {
            this.currentPage = pIdx;
            this.callbacks.onPageChange(pIdx);
          }
        }
      },
      { root: this.viewport, threshold: [0.1, 0.55] }
    );

    this.canvasContainer.querySelectorAll(".page-frame").forEach((el) => {
      this._observer.observe(el);
    });
  }

  _setupPanAndWheel() {
    window.addEventListener("resize", () => {
      if (this.noteInfo && this.zoomMode !== "manual") {
        this._applyDimensions();
      }
    });

    this.viewport.addEventListener(
      "wheel",
      (e) => {
        if (!this.noteInfo || !e.ctrlKey) return;
        e.preventDefault();
        this.zoomBy(e.deltaY < 0 ? 1.12 : 1 / 1.12);
      },
      { passive: false }
    );

    let dragging = false;
    let startX = 0;
    let startY = 0;
    let startLeft = 0;
    let startTop = 0;

    this.viewport.addEventListener("mousedown", (e) => {
      if (e.button !== 0 || e.target.closest(".link-hotspot") || !this.noteInfo) return;
      if (
        this.viewport.scrollWidth <= this.viewport.clientWidth &&
        this.viewport.scrollHeight <= this.viewport.clientHeight
      ) {
        return;
      }
      dragging = true;
      startX = e.clientX;
      startY = e.clientY;
      startLeft = this.viewport.scrollLeft;
      startTop = this.viewport.scrollTop;
      this.viewport.style.cursor = "grabbing";
    });

    window.addEventListener("mousemove", (e) => {
      if (!dragging) return;
      this.viewport.scrollLeft = startLeft - (e.clientX - startX);
      this.viewport.scrollTop = startTop - (e.clientY - startY);
    });

    window.addEventListener("mouseup", () => {
      if (!dragging) return;
      dragging = false;
      this.viewport.style.cursor = "";
    });
  }
}
