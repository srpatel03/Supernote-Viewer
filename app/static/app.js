/**
 * Supernote Viewer main application controller.
 */

import { NoteInspector } from "./inspector.js";
import { NoteViewer, buildLayerSpec } from "./viewer.js";

class SupernoteApp {
  constructor() {
    this.config = null;
    this.activeFolderPath = null;
    this.currentTree = null;
    this.currentNote = null;
    this.mtpDevice = null;
    this.mtpSubpath = [];
    this.paperModes = ["normal", "warm", "invert"];

    this.viewer = new NoteViewer({
      onPageChange: (pageIdx) => this._handlePageChange(pageIdx),
      onLoadStart: () => this.inspector?.setMainPageBusy(true),
      onLoadEnd: () => this.inspector?.setMainPageBusy(false),
      getThumbSrc: (pageIdx) => this.inspector?.getLoadedThumbnailSrc(pageIdx),
      onToast: (msg, isErr) => this.showToast(msg, isErr),
    });

    this.inspector = new NoteInspector({
      onJumpPage: (pageIdx) => this.viewer.goToPage(pageIdx),
      onLayerToggle: (pageIdx, layerName, visible) => {
        this.viewer.setLayerVisibility(pageIdx, layerName, visible);
      },
      onResetLayers: (pageIdx) => {
        this.viewer.resetPageLayers(pageIdx);
      },
      onToast: (msg, isErr) => this.showToast(msg, isErr),
    });

    this._bindControls();
    this._bindDragAndDrop();
    this._bindKeyboardShortcuts();
    this.init();
  }

  async init() {
    await this.inspector.loadAiStatus();
    await this.loadConfig();
  }

  async loadConfig() {
    try {
      const res = await fetch("/api/config");
      if (!res.ok) return;
      this.config = await res.json();
      this._applyPreferences(this.config.preferences || {});
      this._renderSavedFolders();
      this._renderRecentNotes();

      const active = this.config.active_source;
      if (active && active.type === "local" && active.id_or_path) {
        await this.activateLocalFolder(active.id_or_path);
      } else if ((this.config.saved_folders || []).length > 0) {
        await this.activateLocalFolder(this.config.saved_folders[0].path);
      }
    } catch {
      this.showToast("Could not load configuration", true);
    }
  }

  _applyPreferences(prefs) {
    const theme = prefs.theme === "light" ? "light" : "dark";
    document.documentElement.setAttribute("data-theme", theme);

    const paperMode = this.paperModes.includes(prefs.paper_mode) ? prefs.paper_mode : "normal";
    this.viewer.setPaperMode(paperMode);
    const labelMap = { normal: "Normal", warm: "Warm", invert: "Night" };
    document.getElementById("paper-mode-label").textContent = labelMap[paperMode];

    const viewMode = prefs.view_mode === "continuous" ? "continuous" : "single";
    this.viewer.setViewMode(viewMode);
    document.getElementById("btn-view-single").classList.toggle("active", viewMode === "single");
    document.getElementById("btn-view-continuous").classList.toggle("active", viewMode === "continuous");
  }

  async _savePreferences(updates) {
    try {
      const res = await fetch("/api/config/preferences", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(updates),
      });
      if (res.ok && this.config) {
        const data = await res.json();
        this.config.preferences = data.preferences;
      }
    } catch {
      // Non-fatal
    }
  }

  _bindControls() {
    // Sidebars & Right Inspector Resize Handle
    const leftSidebar = document.getElementById("left-sidebar");
    const rightSidebar = document.getElementById("right-sidebar");
    const rightHandle = document.getElementById("right-resize-handle");
    document.getElementById("btn-toggle-left").addEventListener("click", () => {
      leftSidebar.classList.toggle("collapsed");
      window.dispatchEvent(new Event("resize"));
    });
    document.getElementById("btn-toggle-right").addEventListener("click", () => {
      const collapsed = rightSidebar.classList.toggle("collapsed");
      rightHandle.classList.toggle("hidden", collapsed);
      window.dispatchEvent(new Event("resize"));
    });
    this._setupRightPaneResize(rightSidebar, rightHandle);

    // Source tabs
    const switchSourceTab = (tabName) => {
      document.querySelectorAll(".source-tab").forEach((b) => {
        b.classList.toggle("active", b.dataset.sourceTab === tabName);
      });
      document.querySelectorAll(".source-panel").forEach((p) => {
        const match = p.id === `panel-source-${tabName}`;
        p.classList.toggle("hidden", !match);
        p.classList.toggle("active", match);
      });
    };

    document.querySelectorAll(".source-tab").forEach((btn) => {
      btn.addEventListener("click", () => switchSourceTab(btn.dataset.sourceTab));
    });

    document.getElementById("active-source-pill").addEventListener("click", () => {
      leftSidebar.classList.remove("collapsed");
    });

    // Welcome quick actions
    document.getElementById("btn-welcome-browse").addEventListener("click", () => this.pickLocalFolder());
    document.getElementById("btn-welcome-mtp").addEventListener("click", () => {
      leftSidebar.classList.remove("collapsed");
      switchSourceTab("mtp");
      this.scanMtpDevices();
    });

    // Local Folder actions
    document.getElementById("btn-pick-folder").addEventListener("click", () => this.pickLocalFolder());
    document.getElementById("form-add-folder").addEventListener("submit", (e) => {
      e.preventDefault();
      const input = document.getElementById("input-folder-path");
      const val = input.value.trim();
      if (val) {
        this.addLocalFolder(val);
        input.value = "";
      }
    });
    document.getElementById("btn-refresh-tree").addEventListener("click", () => {
      if (this.activeFolderPath) this.activateLocalFolder(this.activeFolderPath);
    });

    const filterInput = document.getElementById("input-tree-filter");
    filterInput.addEventListener("input", () => {
      if (!filterInput.value.trim()) {
        document.getElementById("deep-search-results").classList.add("hidden");
      }
      this._renderTree();
    });
    filterInput.addEventListener("keydown", (e) => {
      if (e.key === "Enter") {
        this.runDeepFolderSearch();
      }
    });
    document.getElementById("btn-folder-deep-search").addEventListener("click", () => {
      this.runDeepFolderSearch();
    });

    // MTP actions
    document.getElementById("btn-scan-mtp").addEventListener("click", () => this.scanMtpDevices());
    document.getElementById("btn-mtp-note-root").addEventListener("click", () => {
      if (this.mtpDevice) this.browseMtpFolder(this.mtpDevice, null, true);
    });

    // File upload input
    document.getElementById("input-file-upload").addEventListener("change", (e) => {
      const file = e.target.files?.[0];
      if (file) this.uploadAndOpenFile(file);
      e.target.value = "";
    });

    // Page navigation
    document.getElementById("btn-prev-page").addEventListener("click", () => {
      if (this.currentNote) this.viewer.goToPage(this.viewer.currentPage - 1);
    });
    document.getElementById("btn-next-page").addEventListener("click", () => {
      if (this.currentNote) this.viewer.goToPage(this.viewer.currentPage + 1);
    });
    const pageInput = document.getElementById("page-number-input");
    pageInput.addEventListener("change", () => {
      if (!this.currentNote) return;
      const target = Math.max(1, Math.min(this.currentNote.total_pages, Number(pageInput.value) || 1));
      this.viewer.goToPage(target - 1);
    });

    // View mode
    document.getElementById("btn-view-single").addEventListener("click", () => {
      this._applyPreferences({ ...this.config?.preferences, view_mode: "single" });
      this._savePreferences({ view_mode: "single" });
    });
    document.getElementById("btn-view-continuous").addEventListener("click", () => {
      this._applyPreferences({ ...this.config?.preferences, view_mode: "continuous" });
      this._savePreferences({ view_mode: "continuous" });
    });

    // Zoom
    document.getElementById("btn-zoom-in").addEventListener("click", () => this.viewer.zoomBy(1.18));
    document.getElementById("btn-zoom-out").addEventListener("click", () => this.viewer.zoomBy(1 / 1.18));
    document.getElementById("btn-fit-width").addEventListener("click", () => this.viewer.setFitWidth());
    document.getElementById("btn-fit-page").addEventListener("click", () => this.viewer.setFitPage());

    // Paper tone & Theme
    document.getElementById("btn-paper-mode").addEventListener("click", () => {
      const idx = this.paperModes.indexOf(this.viewer.paperMode);
      const next = this.paperModes[(idx + 1) % this.paperModes.length];
      this._applyPreferences({ ...this.config?.preferences, paper_mode: next });
      this._savePreferences({ paper_mode: next });
    });

    document.getElementById("btn-theme-toggle").addEventListener("click", () => this.toggleTheme());

    // Export dropdown
    const exportBtn = document.getElementById("btn-export-menu");
    const exportMenu = document.getElementById("export-dropdown");
    exportBtn.addEventListener("click", (e) => {
      e.stopPropagation();
      exportMenu.classList.toggle("hidden");
    });
    window.addEventListener("click", () => exportMenu.classList.add("hidden"));

    document.getElementById("btn-export-png").addEventListener("click", () => {
      if (!this.currentNote) return;
      const spec = buildLayerSpec(this.viewer.getPageOverrides(this.viewer.currentPage));
      const params = new URLSearchParams({
        path: this.currentNote.path,
        page: String(this.viewer.currentPage),
      });
      if (spec) params.set("layers", spec);
      window.location.href = `/api/notes/export/png?${params.toString()}`;
    });

    document.getElementById("btn-export-pdf").addEventListener("click", () => {
      if (!this.currentNote) return;
      this.showToast("Generating PDF for download...");
      window.location.href = `/api/notes/export/pdf?path=${encodeURIComponent(this.currentNote.path)}`;
    });

    document.getElementById("btn-exit-app").addEventListener("click", () => this.exitApp());
  }

  async exitApp() {
    if (!window.confirm("Shut down Supernote Viewer and close the Command Prompt window?")) {
      return;
    }
    try {
      await fetch("/api/system/shutdown", { method: "POST" });
    } catch {
      // Server may already be closing
    }
    document.getElementById("shutdown-overlay").classList.remove("hidden");
    setTimeout(() => {
      try {
        window.close();
      } catch {
        // Browsers may block closing tabs not opened by script
      }
    }, 300);
  }

  _setupRightPaneResize(rightSidebar, handle) {
    const STORAGE_KEY = "sn_right_sidebar_width";
    const DEFAULT_MIN_W = 290;

    const getMinWidth = () => {
      const parsed = parseFloat(getComputedStyle(rightSidebar).minWidth);
      return Number.isFinite(parsed) && parsed > 0 ? parsed : DEFAULT_MIN_W;
    };

    const clampWidth = (rawWidth) => {
      const minW = getMinWidth();
      const maxW = Math.max(minW, Math.floor(window.innerWidth * 0.65));
      return Math.round(Math.max(minW, Math.min(maxW, rawWidth)));
    };

    try {
      const saved = Number(localStorage.getItem(STORAGE_KEY));
      if (Number.isFinite(saved) && saved >= DEFAULT_MIN_W) {
        rightSidebar.style.width = `${clampWidth(saved)}px`;
      }
    } catch {
      // Ignore storage failures
    }

    let dragging = false;
    handle.addEventListener("mousedown", (e) => {
      if (e.button !== 0) return;
      e.preventDefault();
      dragging = true;
      handle.classList.add("dragging");
      rightSidebar.classList.add("resizing");
      document.body.style.cursor = "col-resize";
    });

    window.addEventListener("mousemove", (e) => {
      if (!dragging) return;
      const newWidth = clampWidth(window.innerWidth - e.clientX);
      rightSidebar.style.width = `${newWidth}px`;
      window.dispatchEvent(new Event("resize"));
    });

    window.addEventListener("mouseup", () => {
      if (!dragging) return;
      dragging = false;
      handle.classList.remove("dragging");
      rightSidebar.classList.remove("resizing");
      document.body.style.cursor = "";
      try {
        localStorage.setItem(STORAGE_KEY, String(Math.round(rightSidebar.getBoundingClientRect().width)));
      } catch {
        // Ignore storage failures
      }
      window.dispatchEvent(new Event("resize"));
    });

    handle.addEventListener("dblclick", () => {
      const resetW = getMinWidth();
      rightSidebar.style.width = `${resetW}px`;
      try {
        localStorage.removeItem(STORAGE_KEY);
      } catch {
        // Ignore storage failures
      }
      window.dispatchEvent(new Event("resize"));
    });
  }

  toggleTheme() {
    const cur = document.documentElement.getAttribute("data-theme") || "dark";
    const next = cur === "dark" ? "light" : "dark";
    this._applyPreferences({ ...this.config?.preferences, theme: next });
    this._savePreferences({ theme: next });
  }

  _bindDragAndDrop() {
    const overlay = document.getElementById("drop-overlay");
    let dragDepth = 0;

    window.addEventListener("dragenter", (e) => {
      e.preventDefault();
      dragDepth++;
      overlay.classList.remove("hidden");
    });
    window.addEventListener("dragover", (e) => e.preventDefault());
    window.addEventListener("dragleave", () => {
      dragDepth = Math.max(0, dragDepth - 1);
      if (dragDepth === 0) overlay.classList.add("hidden");
    });
    window.addEventListener("drop", (e) => {
      e.preventDefault();
      dragDepth = 0;
      overlay.classList.add("hidden");
      const file = e.dataTransfer?.files?.[0];
      if (file) this.uploadAndOpenFile(file);
    });
  }

  _bindKeyboardShortcuts() {
    window.addEventListener("keydown", (e) => {
      const tag = document.activeElement?.tagName;
      if (tag === "INPUT" || tag === "TEXTAREA" || tag === "SELECT") return;

      if (e.key === "/") {
        e.preventDefault();
        document.getElementById("left-sidebar").classList.remove("collapsed");
        document.getElementById("input-tree-filter").focus();
        return;
      }
      if (e.key.toLowerCase() === "d") {
        this.toggleTheme();
        return;
      }
      if (!this.currentNote) return;

      if (e.key === "ArrowRight" || e.key === "PageDown") {
        e.preventDefault();
        this.viewer.goToPage(this.viewer.currentPage + 1);
      } else if (e.key === "ArrowLeft" || e.key === "PageUp") {
        e.preventDefault();
        this.viewer.goToPage(this.viewer.currentPage - 1);
      } else if (e.key === "+" || e.key === "=") {
        e.preventDefault();
        this.viewer.zoomBy(1.18);
      } else if (e.key === "-") {
        e.preventDefault();
        this.viewer.zoomBy(1 / 1.18);
      } else if (e.key.toLowerCase() === "w") {
        this.viewer.setFitWidth();
      } else if (e.key.toLowerCase() === "f") {
        this.viewer.setFitPage();
      }
    });
  }

  async pickLocalFolder() {
    this.showToast("Opening Windows folder picker...");
    try {
      const res = await fetch("/api/sources/pick-folder", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ initial_dir: this.activeFolderPath }),
      });
      const data = await res.json();
      if (!res.ok) {
        this.showToast(data.error || "Folder picker failed", true);
        return;
      }
      if (data.cancelled || !data.folder) return;
      this.config = data.config;
      this._renderSavedFolders();
      await this.activateLocalFolder(data.folder.path);
    } catch {
      this.showToast("Failed to open Windows folder picker", true);
    }
  }

  async addLocalFolder(folderPath) {
    try {
      const res = await fetch("/api/sources/folders", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ path: folderPath, activate: true }),
      });
      const data = await res.json();
      if (!res.ok) {
        this.showToast(data.error || "Could not add folder", true);
        return;
      }
      this.config = data.config;
      this._renderSavedFolders();
      await this.activateLocalFolder(data.folder.path);
    } catch {
      this.showToast("Failed to add folder", true);
    }
  }

  async removeLocalFolder(folderId) {
    try {
      const res = await fetch(`/api/sources/folders/${encodeURIComponent(folderId)}`, {
        method: "DELETE",
      });
      const data = await res.json();
      if (!res.ok) return;
      this.config = data.config;
      this._renderSavedFolders();
      if (this.config.active_source?.type === "local") {
        await this.activateLocalFolder(this.config.active_source.id_or_path);
      } else {
        this.activeFolderPath = null;
        this.currentTree = null;
        document.getElementById("active-source-label").textContent = "No source selected";
        document.getElementById("local-tree-container").innerHTML =
          '<div class="empty-hint">Add or browse a folder to list your `.note` notebooks.</div>';
      }
    } catch {
      this.showToast("Could not remove folder", true);
    }
  }

  async activateLocalFolder(folderPath) {
    this.activeFolderPath = folderPath;
    this._renderSavedFolders();
    const container = document.getElementById("local-tree-container");
    container.innerHTML = '<div class="empty-hint">Scanning `.note` files...</div>';
    try {
      const res = await fetch(`/api/sources/local/tree?path=${encodeURIComponent(folderPath)}`);
      const data = await res.json();
      if (!res.ok) {
        container.innerHTML = `<div class="empty-hint">${this._esc(data.error || "Failed to read folder")}</div>`;
        return;
      }
      this.currentTree = data;
      document.getElementById("active-source-label").textContent = data.name || folderPath;
      this._renderTree();
    } catch {
      container.innerHTML = '<div class="empty-hint">Error reading folder.</div>';
    }
  }

  _renderSavedFolders() {
    const listEl = document.getElementById("saved-folders-list");
    const folders = this.config?.saved_folders || [];
    if (folders.length === 0) {
      listEl.innerHTML = '<li class="empty-hint">No saved folders yet.</li>';
      return;
    }
    listEl.innerHTML = "";
    folders.forEach((f) => {
      const li = document.createElement("li");
      const isActive =
        this.activeFolderPath && f.path.toLowerCase() === this.activeFolderPath.toLowerCase();
      li.className = "saved-folder-item" + (isActive ? " active" : "");

      const meta = document.createElement("div");
      meta.className = "saved-folder-meta";
      meta.innerHTML = `<div class="saved-folder-name">${this._esc(f.name)}</div><div class="saved-folder-path">${this._esc(f.path)}</div>`;
      meta.addEventListener("click", () => this.activateLocalFolder(f.path));

      const rmBtn = document.createElement("button");
      rmBtn.className = "mini-btn";
      rmBtn.textContent = "×";
      rmBtn.title = "Remove saved folder";
      rmBtn.addEventListener("click", (e) => {
        e.stopPropagation();
        this.removeLocalFolder(f.id);
      });

      li.append(meta, rmBtn);
      listEl.appendChild(li);
    });
  }

  _renderTree() {
    const container = document.getElementById("local-tree-container");
    if (!this.currentTree) return;
    const filter = document.getElementById("input-tree-filter").value.trim().toLowerCase();
    container.innerHTML = "";

    const buildNode = (node, isRoot = false) => {
      const matchingFiles = (node.files || []).filter(
        (f) => !filter || f.name.toLowerCase().includes(filter)
      );
      const childEls = (node.folders || [])
        .map((sub) => buildNode(sub, false))
        .filter(Boolean);

      if (!isRoot && matchingFiles.length === 0 && childEls.length === 0) {
        return null;
      }

      const wrapper = document.createElement("div");
      let childrenDiv = wrapper;

      if (!isRoot) {
        const hdr = document.createElement("div");
        hdr.className = "tree-folder-hdr";
        hdr.textContent = `▾ ${node.name} (${node.note_count})`;
        childrenDiv = document.createElement("div");
        childrenDiv.className = "tree-children";
        let open = true;
        hdr.addEventListener("click", () => {
          open = !open;
          childrenDiv.classList.toggle("hidden", !open);
          hdr.textContent = `${open ? "▾" : "▸"} ${node.name} (${node.note_count})`;
        });
        wrapper.append(hdr, childrenDiv);
      }

      childEls.forEach((c) => childrenDiv.appendChild(c));
      matchingFiles.forEach((f) => {
        const row = document.createElement("div");
        row.className =
          "tree-file" + (this.currentNote?.path === f.full_path ? " active" : "");
        row.dataset.path = f.full_path;
        row.innerHTML = `<span class="tree-file-name" title="${this._esc(f.rel_path)}">${this._esc(f.name)}</span><span class="tree-file-meta">${this._fmtSize(f.size_bytes)}</span>`;
        row.addEventListener("click", () => this.openNote(f.full_path, "local"));
        childrenDiv.appendChild(row);
      });

      return wrapper;
    };

    const rootEl = buildNode(this.currentTree, true);
    if (!rootEl || rootEl.children.length === 0) {
      container.innerHTML = '<div class="empty-hint">No `.note` files found matching filter.</div>';
      return;
    }
    container.appendChild(rootEl);
  }

  async runDeepFolderSearch() {
    if (!this.activeFolderPath) return;
    const q = document.getElementById("input-tree-filter").value.trim();
    const box = document.getElementById("deep-search-results");
    if (!q) {
      box.classList.add("hidden");
      return;
    }
    box.classList.remove("hidden");
    box.innerHTML = '<div class="empty-hint">Searching inside notes...</div>';
    try {
      const url = `/api/search?folder=${encodeURIComponent(this.activeFolderPath)}&q=${encodeURIComponent(q)}`;
      const res = await fetch(url);
      const data = await res.json();
      const matches = data.matches || [];
      if (matches.length === 0) {
        box.innerHTML = '<div class="empty-hint">No matches across folder.</div>';
        return;
      }
      box.innerHTML = "";
      matches.forEach((m) => {
        const item = document.createElement("div");
        item.className = "inspector-item";
        item.innerHTML = `<strong>${this._esc(m.name)}</strong> · Page ${m.page + 1}<div class="saved-folder-path">${this._esc(m.snippet)}</div>`;
        item.addEventListener("click", () => this.openNote(m.full_path, "local", m.page));
        box.appendChild(item);
      });
    } catch {
      box.innerHTML = '<div class="empty-hint">Folder search failed.</div>';
    }
  }

  async scanMtpDevices() {
    const listEl = document.getElementById("mtp-devices-list");
    listEl.innerHTML = '<div class="empty-hint">Scanning connected USB devices...</div>';
    try {
      const res = await fetch("/api/mtp/devices");
      const data = await res.json();
      if (!res.ok) {
        listEl.innerHTML = `<div class="empty-hint">${this._esc(data.error || "Scan failed")}</div>`;
        return;
      }
      const devices = data.devices || [];
      if (devices.length === 0) {
        listEl.innerHTML =
          '<div class="empty-hint">No MTP devices detected. Plug in your Supernote Manta via USB and unlock its screen if needed.</div>';
        return;
      }
      listEl.innerHTML = "";
      devices.forEach((dev) => {
        const card = document.createElement("div");
        card.className = "mtp-device-card" + (this.mtpDevice === dev.name ? " active" : "");
        card.innerHTML = `<strong>${this._esc(dev.name)}</strong>${
          dev.is_supernote ? '<span class="mtp-badge">Supernote</span>' : ""
        }<div class="saved-folder-path">${this._esc(dev.type)}</div>`;
        card.addEventListener("click", () => this.browseMtpFolder(dev.name, null, true));
        listEl.appendChild(card);
      });
    } catch {
      listEl.innerHTML = '<div class="empty-hint">Failed to scan USB devices.</div>';
    }
  }

  async browseMtpFolder(deviceName, subpath = [], autoNote = false) {
    this.mtpDevice = deviceName;
    const browser = document.getElementById("mtp-browser");
    const entriesEl = document.getElementById("mtp-entries-list");
    browser.classList.remove("hidden");
    entriesEl.innerHTML = '<div class="empty-hint">Reading device folder...</div>';

    const params = new URLSearchParams({ device: deviceName });
    if (subpath !== null) params.set("subpath", JSON.stringify(subpath));
    if (autoNote) params.set("auto_note", "1");

    try {
      const res = await fetch(`/api/mtp/browse?${params.toString()}`);
      const data = await res.json();
      if (!res.ok) {
        entriesEl.innerHTML = `<div class="empty-hint">${this._esc(data.error || "MTP browse failed")}</div>`;
        return;
      }
      this.mtpSubpath = data.subpath || [];
      document.getElementById("active-source-label").textContent = `USB: ${deviceName}`;
      this._renderMtpBreadcrumbs();

      entriesEl.innerHTML = "";
      if ((data.folders || []).length === 0 && (data.files || []).length === 0) {
        entriesEl.innerHTML = '<div class="empty-hint">No folders or `.note` files here.</div>';
        return;
      }

      data.folders.forEach((folder) => {
        const row = document.createElement("div");
        row.className = "tree-folder-hdr";
        row.textContent = `▸ ${folder.name}`;
        row.addEventListener("click", () => this.browseMtpFolder(deviceName, folder.subpath, false));
        entriesEl.appendChild(row);
      });

      data.files.forEach((file) => {
        const row = document.createElement("div");
        row.className = "tree-file";
        row.innerHTML = `<span class="tree-file-name">${this._esc(file.name)}</span><span class="tree-file-meta">${this._esc(file.size_str || ".note")}</span>`;
        row.addEventListener("click", () => this.openMtpFile(deviceName, file.subpath));
        entriesEl.appendChild(row);
      });
    } catch {
      entriesEl.innerHTML = '<div class="empty-hint">Error browsing MTP folder.</div>';
    }
  }

  _renderMtpBreadcrumbs() {
    const crumbsEl = document.getElementById("mtp-breadcrumbs");
    crumbsEl.innerHTML = "";
    const rootCrumb = document.createElement("span");
    rootCrumb.className = "mtp-crumb";
    rootCrumb.textContent = this.mtpDevice;
    rootCrumb.addEventListener("click", () => this.browseMtpFolder(this.mtpDevice, [], false));
    crumbsEl.appendChild(rootCrumb);

    this.mtpSubpath.forEach((seg, idx) => {
      const sep = document.createElement("span");
      sep.textContent = "/";
      const link = document.createElement("span");
      link.className = "mtp-crumb";
      link.textContent = seg;
      const targetPath = this.mtpSubpath.slice(0, idx + 1);
      link.addEventListener("click", () => this.browseMtpFolder(this.mtpDevice, targetPath, false));
      crumbsEl.append(sep, link);
    });
  }

  async openMtpFile(deviceName, subpath) {
    const forceRefresh = document.getElementById("chk-mtp-refresh").checked;
    this.showToast(`Copying ${subpath[subpath.length - 1]} from Supernote...`);
    try {
      const res = await fetch("/api/mtp/open", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          device: deviceName,
          subpath,
          force_refresh: forceRefresh,
        }),
      });
      const data = await res.json();
      if (!res.ok) {
        this.showToast(data.error || "Could not open file from Manta", true);
        return;
      }
      await this.openNote(data.cached_path, "mtp");
    } catch {
      this.showToast("Failed to copy file from Supernote Manta", true);
    }
  }

  async uploadAndOpenFile(file) {
    if (!file.name.toLowerCase().endsWith(".note")) {
      this.showToast("Please select a .note file", true);
      return;
    }
    this.showToast(`Opening ${file.name}...`);
    const form = new FormData();
    form.append("file", file);
    try {
      const res = await fetch("/api/uploads", { method: "POST", body: form });
      const data = await res.json();
      if (!res.ok) {
        this.showToast(data.error || "Upload failed", true);
        return;
      }
      await this.openNote(data.path, "uploads");
    } catch {
      this.showToast("Failed to open uploaded .note file", true);
    }
  }

  async openNote(notePath, sourceType = "local", startPage = 0) {
    try {
      const url = `/api/notes/info?path=${encodeURIComponent(notePath)}&source_type=${encodeURIComponent(sourceType)}`;
      const res = await fetch(url);
      const info = await res.json();
      if (!res.ok) {
        this.showToast(info.error || "Failed to open note", true);
        return;
      }
      this.currentNote = info;
      this.viewer.loadNotebook(info, startPage);
      this.inspector.loadNotebook(info, startPage, this.viewer.getPageOverrides(startPage));
      this._updateTopbarForNote(info, startPage);
      this._highlightActiveTreeFile(info.path);
      await this._refreshRecentNotes();
    } catch {
      this.showToast("Error opening .note file", true);
    }
  }

  _updateTopbarForNote(info, pageIdx) {
    document.getElementById("note-title-bar").textContent = info.name;
    document.getElementById("page-total-label").textContent = `/ ${info.total_pages}`;
    const pageInput = document.getElementById("page-number-input");
    pageInput.max = String(info.total_pages);
    pageInput.value = String(pageIdx + 1);
    pageInput.disabled = false;

    [
      "btn-prev-page",
      "btn-next-page",
      "btn-zoom-in",
      "btn-zoom-out",
      "btn-fit-width",
      "btn-fit-page",
      "btn-export-menu",
    ].forEach((id) => {
      document.getElementById(id).disabled = false;
    });
    this._syncNavButtons(pageIdx);
  }

  _handlePageChange(pageIdx) {
    document.getElementById("page-number-input").value = String(pageIdx + 1);
    this._syncNavButtons(pageIdx);
    this.inspector.onPageChanged(pageIdx, this.viewer.getPageOverrides(pageIdx));
  }

  _syncNavButtons(pageIdx) {
    if (!this.currentNote) return;
    document.getElementById("btn-prev-page").disabled = pageIdx <= 0;
    document.getElementById("btn-next-page").disabled = pageIdx >= this.currentNote.total_pages - 1;
  }

  _highlightActiveTreeFile(notePath) {
    document.querySelectorAll(".tree-file").forEach((el) => {
      el.classList.toggle("active", el.dataset.path === notePath);
    });
  }

  async _refreshRecentNotes() {
    try {
      const res = await fetch("/api/config");
      if (!res.ok) return;
      this.config = await res.json();
      this._renderRecentNotes();
    } catch {
      // ignore
    }
  }

  _renderRecentNotes() {
    const listEl = document.getElementById("recent-notes-list");
    const recents = this.config?.recent_notes || [];
    if (recents.length === 0) {
      listEl.innerHTML = '<li class="empty-hint">No recently opened notes yet.</li>';
      return;
    }
    listEl.innerHTML = "";
    recents.forEach((item) => {
      const li = document.createElement("li");
      li.className = "saved-folder-item";
      li.innerHTML = `<div class="saved-folder-meta"><div class="saved-folder-name">${this._esc(item.name)}</div><div class="saved-folder-path">${this._esc(item.source_type)} · ${this._esc(item.path)}</div></div>`;
      li.addEventListener("click", () => this.openNote(item.path, item.source_type));
      listEl.appendChild(li);
    });
  }

  showToast(message, isError = false) {
    const toast = document.getElementById("toast");
    toast.textContent = message;
    toast.classList.toggle("error", isError);
    toast.classList.remove("hidden");
    clearTimeout(this._toastTimer);
    this._toastTimer = setTimeout(() => toast.classList.add("hidden"), 3200);
  }

  _fmtSize(bytes) {
    if (!bytes) return "";
    if (bytes < 1024) return `${bytes} B`;
    if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(0)} KB`;
    return `${(bytes / (1024 * 1024)).toFixed(1)} MB`;
  }

  _esc(str) {
    return String(str)
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;");
  }
}

window.addEventListener("DOMContentLoaded", () => {
  window.supernoteApp = new SupernoteApp();
});
