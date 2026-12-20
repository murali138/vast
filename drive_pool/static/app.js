/* DrivePool — Multi-Account Google Drive Aggregator Frontend */
(function () {
  "use strict";

  const state = {
    summary: null,
    settings: null,
    files: [],
    view: "files",            // 'files' | 'activity'
    category: "all",
    starred: false,
    accountFilter: null,
    search: "",
    sortBy: "modified",
    sortDir: "desc",
    viewMode: "list",         // 'list' | 'grid'
    selectedFile: null,
  };

  const $ = (id) => document.getElementById(id);

  function esc(val) {
    return String(val == null ? "" : val)
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#39;");
  }

  function fmtBytes(bytes) {
    const b = Number(bytes || 0);
    if (b <= 0) return "0 B";
    const units = ["B", "KB", "MB", "GB", "TB"];
    const i = Math.min(units.length - 1, Math.floor(Math.log(b) / Math.log(1024)));
    const val = b / Math.pow(1024, i);
    return `${val >= 10 || i === 0 ? val.toFixed(1).replace(/\.0$/, "") : val.toFixed(2)} ${units[i]}`;
  }

  function fmtDate(iso) {
    if (!iso) return "—";
    try {
      const d = new Date(iso);
      if (isNaN(d.getTime())) return iso.slice(0, 10);
      return d.toLocaleDateString(undefined, { month: "short", day: "numeric", year: "numeric" });
    } catch {
      return "—";
    }
  }

  function toast(message, kind = "info") {
    const el = document.createElement("div");
    el.className = `toast ${kind}`;
    el.textContent = message;
    $("toastStack").appendChild(el);
    setTimeout(() => el.remove(), 3800);
  }

  async function api(url, opts = {}) {
    const init = Object.assign({ headers: {} }, opts);
    if (init.body && typeof init.body === "object" && !(init.body instanceof Blob)) {
      init.headers["Content-Type"] = "application/json";
      init.body = JSON.stringify(init.body);
    }
    const resp = await fetch(url, init);
    const data = await resp.json().catch(() => ({}));
    if (!resp.ok) {
      throw new Error(data.error || `Request failed (${resp.status})`);
    }
    return data;
  }

  function openModal(id) { $(id).classList.remove("hidden"); }
  function closeModal(id) { $(id).classList.add("hidden"); }

  // -------------------------------------------------------------------
  // Initial Load & Refresh
  // -------------------------------------------------------------------
  async function loadAll() {
    try {
      const [settings, summary] = await Promise.all([
        api("/api/settings"),
        api("/api/summary"),
      ]);
      state.settings = settings;
      state.summary = summary;
      renderSettingsUI();
      renderSummary();
      await loadFiles();
      if (state.view === "activity") await loadActivity();
    } catch (err) {
      toast(err.message, "error");
    }
  }

  async function loadFiles() {
    const params = new URLSearchParams();
    if (state.search) params.set("q", state.search);
    if (state.accountFilter !== null) params.set("account_id", String(state.accountFilter));
    if (state.category) params.set("category", state.category);
    if (state.starred) params.set("starred", "1");
    params.set("sort_by", state.sortBy);
    params.set("sort_dir", state.sortDir);
    const res = await api(`/api/files?${params.toString()}`);
    state.files = res.files || [];
    $("filesSummaryMeta").textContent = `${res.count} item${res.count === 1 ? "" : "s"} · ${fmtBytes(res.total_bytes)}`;
    renderFiles();
  }

  async function loadActivity() {
    const res = await api("/api/activity?limit=40");
    const items = res.activity || [];
    const el = $("activityList");
    if (!items.length) {
      el.innerHTML = `<div class="hint-text">No activity recorded yet.</div>`;
      return;
    }
    el.innerHTML = items.map((a) => `
      <div class="activity-row">
        <div>
          <strong>${esc(a.action.replace("_", " ").toUpperCase())}</strong>
          <span> — ${esc(a.message)}</span>
        </div>
        <div class="activity-time">${esc((a.created_at || "").replace("T", " ").slice(0, 16))}</div>
      </div>
    `).join("");
  }

  // -------------------------------------------------------------------
  // Rendering: Settings & Summary
  // -------------------------------------------------------------------
  function renderSettingsUI() {
    const s = state.settings;
    if (!s) return;
    $("oauthRedirectUri").textContent = s.redirect_uri || `${location.origin}/api/oauth/callback`;
    $("settingClientId").value = s.oauth_client_id || "";
    $("settingClientSecret").value = "";
    $("settingClientSecret").placeholder = s.has_oauth_secret
      ? "Saved (leave blank to keep)"
      : "Paste Google OAuth Client Secret";
    $("oauthConfigStatus").textContent = s.oauth_configured
      ? "✓ OAuth credentials configured"
      : "Not configured yet";
    $("oauthNotReadyNotice").classList.toggle("hidden", !!s.oauth_configured);

    $("settingStrategy").value = s.routing_strategy || "most_free";
    $("settingReserveMb").value = s.reserve_buffer_mb ?? 500;
    $("settingChunkMb").value = s.chunk_size_mb ?? 256;
    $("settingAutoSplit").checked = !!s.auto_split_large_files;
  }

  function renderSummary() {
    const s = state.summary;
    if (!s) return;
    const accts = s.accounts || [];
    const hasAccounts = accts.length > 0;

    $("emptyHero").classList.toggle("hidden", hasAccounts);
    $("poolCard").classList.toggle("hidden", !hasAccounts);
    $("filesView").classList.toggle("hidden", !hasAccounts || state.view !== "files");
    $("activityView").classList.toggle("hidden", state.view !== "activity");
    $("demoBadge").classList.toggle("hidden", !s.has_demo);
    $("demoInfoBar").classList.toggle("hidden", !s.has_demo);

    $("countAll").textContent = String(s.total_files || 0);
    $("countSplit").textContent = String(s.split_files_count || 0);

    if (!hasAccounts) {
      $("sidebarPoolEq").textContent = "0 Accounts Linked";
      $("sidebarAccountsList").innerHTML = `<div class="hint-text" style="padding:0 .5rem;">No Gmail Drives connected yet.</div>`;
      $("rebalanceBanner").classList.add("hidden");
      return;
    }

    const eqParts = accts.map((a) => fmtBytes(a.quota_limit).replace(" ", "")).slice(0, 4);
    const eqText = accts.length <= 4
      ? `${eqParts.join(" + ")} = ${fmtBytes(s.total_limit)}`
      : `${accts.length} Gmail IDs = ${fmtBytes(s.total_limit)}`;
    $("poolEquationLabel").textContent = `Interlinked Pool · ${eqText}`;
    $("sidebarPoolEq").textContent = `${accts.length} Drive${accts.length === 1 ? "" : "s"} · ${fmtBytes(s.total_limit)}`;

    $("poolTotalFree").textContent = `${fmtBytes(s.total_free)} Free`;
    $("poolTotalBreakdown").textContent = `of ${fmtBytes(s.total_limit)} pooled (${s.usage_pct}% used)`;
    $("statAccountCount").textContent = `${s.active_account_count}/${s.account_count}`;
    $("statTotalUsed").textContent = fmtBytes(s.total_usage);
    $("statLargestFree").textContent = fmtBytes(s.largest_single_free);
    $("statTotalFiles").textContent = String(s.total_files);

    // Stacked multi-account bar
    const totalLimit = s.total_limit || 1;
    $("stackedBar").innerHTML = accts.map((a) => {
      const pct = Math.max(a.quota_usage > 0 ? 0.6 : 0, (a.quota_usage / totalLimit) * 100);
      return `<div class="stacked-seg" style="width:${pct.toFixed(2)}%;background:${esc(a.color)}" title="${esc(a.nickname)} (${esc(a.email)}): ${fmtBytes(a.quota_usage)} used of ${fmtBytes(a.quota_limit)}"></div>`;
    }).join("");

    // Accounts grid cards
    $("accountsGrid").innerHTML = accts.map((a) => {
      const initials = (a.nickname || a.email || "G").slice(0, 1).toUpperCase();
      const statusCls = a.status !== "connected" ? "error" : (!a.is_enabled ? "paused" : "");
      const statusLabel = a.status !== "connected" ? "Error" : (!a.is_enabled ? "Paused" : (a.provider === "demo" ? "Demo" : "Active"));
      return `
        <div class="acct-card ${a.is_enabled ? "" : "paused"}">
          <div class="acct-card-top">
            <div class="acct-avatar" style="background:${esc(a.color)}">${esc(initials)}</div>
            <div class="acct-identity">
              <div class="acct-nick">${esc(a.nickname)}</div>
              <div class="acct-email" title="${esc(a.email)}">${esc(a.email)}</div>
            </div>
            <span class="status-pill ${statusCls}">${statusLabel}</span>
          </div>
          <div class="acct-bar">
            <div class="acct-bar-fill" style="width:${Math.min(100, a.usage_pct)}%;background:${esc(a.color)}"></div>
          </div>
          <div class="acct-quota-row">
            <span><strong>${fmtBytes(a.quota_usage)}</strong> / ${fmtBytes(a.quota_limit)}</span>
            <span>${fmtBytes(a.quota_free)} free</span>
          </div>
          ${a.last_error ? `<div class="hint-text" style="color:var(--danger)">${esc(a.last_error)}</div>` : ""}
          <div class="acct-actions-row">
            <button class="btn btn-ghost btn-xs" data-act="filter-acct" data-id="${a.id}">View ${a.file_count || 0} files</button>
            <div class="acct-btns">
              <button class="icon-btn" data-act="toggle-acct" data-id="${a.id}" data-enabled="${a.is_enabled ? "0" : "1"}" title="${a.is_enabled ? "Pause auto-routing" : "Resume auto-routing"}">${a.is_enabled ? "⏸" : "▶"}</button>
              <button class="icon-btn" data-act="sync-acct" data-id="${a.id}" title="Sync account">↻</button>
              <button class="icon-btn danger" data-act="remove-acct" data-id="${a.id}" data-email="${esc(a.email)}" title="Disconnect account">🗑</button>
            </div>
          </div>
        </div>
      `;
    }).join("");

    // Sidebar account filter list
    $("sidebarAccountsList").innerHTML = accts.map((a) => `
      <button class="side-acct ${state.accountFilter === a.id ? "active" : ""}" data-act="filter-acct" data-id="${a.id}">
        <div class="side-acct-top">
          <span class="dot" style="background:${esc(a.color)}"></span>
          <span class="side-acct-name">${esc(a.nickname)}</span>
        </div>
        <div class="side-acct-meta">
          <span>${fmtBytes(a.quota_usage)} / ${fmtBytes(a.quota_limit)}</span>
          <span>${a.usage_pct}%</span>
        </div>
        <div class="side-acct-bar">
          <div class="side-acct-fill" style="width:${Math.min(100, a.usage_pct)}%;background:${esc(a.color)}"></div>
        </div>
      </button>
    `).join("");

    // Upload destination select
    const targetSel = $("uploadTargetAccount");
    const prevVal = targetSel.value;
    targetSel.innerHTML = `<option value="auto">Auto-select best Gmail</option>` +
      accts.filter((a) => a.is_enabled && a.status === "connected").map((a) =>
        `<option value="${a.id}">${esc(a.nickname)} (${fmtBytes(a.quota_free)} free)</option>`
      ).join("");
    if ([...targetSel.options].some((o) => o.value === prevVal)) targetSel.value = prevVal;

    // Rebalance banner
    const sugg = (s.rebalance_suggestions || [])[0];
    if (sugg) {
      $("rebalanceMsg").textContent = `${sugg.reason} Move "${sugg.name}" (${fmtBytes(sugg.size_bytes)}) from ${sugg.from_nickname} to ${sugg.to_nickname}?`;
      $("btnApplyRebalance").dataset.fileKey = sugg.file_key;
      $("btnApplyRebalance").dataset.targetId = String(sugg.to_account_id);
      $("rebalanceBanner").classList.remove("hidden");
    } else {
      $("rebalanceBanner").classList.add("hidden");
    }
  }

  // -------------------------------------------------------------------
  // Rendering: Files Browser
  // -------------------------------------------------------------------
  function fileIconText(item) {
    if (item.kind === "split") return "SPLIT";
    if (item.is_folder) return "DIR";
    const ext = (item.name || "").split(".").pop();
    if (ext && ext.length <= 4 && ext !== item.name) return ext.toUpperCase();
    return (item.category || "FILE").slice(0, 4).toUpperCase();
  }

  function accountBadgeHtml(item) {
    if (item.kind === "split") {
      const tip = (item.chunks || [])
        .map((c) => `Part ${c.chunk_index + 1}: ${c.account_nickname} (${fmtBytes(c.chunk_size)})`)
        .join(" · ");
      return `<span class="acct-badge split" title="${esc(tip)}">Split · ${item.chunks.length} parts</span>`;
    }
    return `<span class="acct-badge" title="${esc(item.account_email)}"><span class="dot" style="background:${esc(item.account_color)}"></span>${esc(item.account_nickname)}</span>`;
  }

  function fileActionsHtml(item) {
    const canMove = item.kind === "single" && !item.is_folder && (state.summary?.accounts || []).length >= 2;
    return `
      <button class="icon-btn" data-file-act="star" data-key="${esc(item.file_key)}" data-starred="${item.is_starred ? "0" : "1"}" title="${item.is_starred ? "Unstar" : "Star"}">${item.is_starred ? "★" : "☆"}</button>
      ${!item.is_folder ? `<button class="icon-btn" data-file-act="download" data-key="${esc(item.file_key)}" title="Download">↓</button>` : ""}
      ${canMove ? `<button class="icon-btn" data-file-act="move" data-key="${esc(item.file_key)}" data-name="${esc(item.name)}" data-size="${item.size_bytes}" data-from="${item.account_id}" title="Move to another Gmail">⇄</button>` : ""}
      <button class="icon-btn" data-file-act="rename" data-key="${esc(item.file_key)}" data-name="${esc(item.name)}" title="Rename">✎</button>
      <button class="icon-btn danger" data-file-act="delete" data-key="${esc(item.file_key)}" data-name="${esc(item.name)}" title="Delete">🗑</button>
    `;
  }

  function renderFiles() {
    const container = $("filesContainer");
    const chip = $("activeAccountChip");
    if (state.accountFilter !== null && state.summary) {
      const a = state.summary.accounts.find((x) => x.id === state.accountFilter);
      if (a) {
        $("activeAccountChipDot").style.background = a.color;
        $("activeAccountChipText").textContent = a.nickname;
        chip.classList.remove("hidden");
      }
    } else {
      chip.classList.add("hidden");
    }

    const titles = {
      all: state.starred ? "Starred Files" : "All Pooled Files",
      split: "Split Files (Spanning Multiple Drives)",
      documents: "Documents",
      images: "Images",
      videos: "Videos",
      audio: "Audio",
      archives: "Archives",
    };
    $("viewTitle").textContent = titles[state.category] || "Pooled Files";

    if (!state.files.length) {
      container.className = "files-empty";
      container.innerHTML = state.search
        ? `No files matched "<strong>${esc(state.search)}</strong>" across your linked drives.`
        : `No files here yet. Click <strong>Upload to Pool</strong> to add a file and watch auto-routing in action.`;
      return;
    }

    if (state.viewMode === "grid") {
      container.className = "files-grid";
      container.innerHTML = state.files.map((it) => `
        <div class="file-card">
          <div class="file-card-top">
            <div class="file-icon cat-${esc(it.category)} ${it.kind === "split" ? "is-split" : ""}">${esc(fileIconText(it))}</div>
            <div class="file-actions">${fileActionsHtml(it)}</div>
          </div>
          <div class="file-name-wrap">
            <div class="file-name" title="${esc(it.name)}">${esc(it.name)}</div>
            <div class="file-sub">${it.is_folder ? "Folder" : fmtBytes(it.size_bytes)} · ${fmtDate(it.modified_at)}</div>
          </div>
          <div class="file-card-foot">
            ${accountBadgeHtml(it)}
          </div>
        </div>
      `).join("");
      return;
    }

    container.className = "files-list";
    container.innerHTML = `
      <div class="file-row file-row-head">
        <div>Name</div>
        <div>Stored On</div>
        <div>Size</div>
        <div>Modified</div>
        <div style="text-align:right">Actions</div>
      </div>
    ` + state.files.map((it) => `
      <div class="file-row">
        <div class="file-main">
          <div class="file-icon cat-${esc(it.category)} ${it.kind === "split" ? "is-split" : ""}">${esc(fileIconText(it))}</div>
          <div class="file-name-wrap">
            <div class="file-name" title="${esc(it.name)}">${esc(it.name)}</div>
            ${it.kind === "split" ? `<div class="file-sub">${(it.chunks || []).map((c) => `${esc(c.account_nickname)}: ${fmtBytes(c.chunk_size)}`).join(" · ")}</div>` : (it.is_virtual ? `<div class="file-sub">Demo sample metadata</div>` : "")}
          </div>
        </div>
        <div>${accountBadgeHtml(it)}</div>
        <div class="file-size">${it.is_folder ? "—" : fmtBytes(it.size_bytes)}</div>
        <div class="file-date">${fmtDate(it.modified_at)}</div>
        <div class="file-actions">${fileActionsHtml(it)}</div>
      </div>
    `).join("");
  }

  // -------------------------------------------------------------------
  // Upload & Route Preview
  // -------------------------------------------------------------------
  async function updateRoutePreview() {
    const preview = $("routePreview");
    if (!state.selectedFile) {
      preview.classList.add("hidden");
      $("btnStartUpload").disabled = true;
      $("selectedFileInfo").textContent = "No file selected";
      return;
    }
    $("btnStartUpload").disabled = false;
    $("selectedFileInfo").textContent = `${state.selectedFile.name} (${fmtBytes(state.selectedFile.size)})`;

    try {
      const plan = await api("/api/upload/plan", {
        method: "POST",
        body: {
          size_bytes: state.selectedFile.size,
          strategy: $("uploadStrategy").value || null,
          target_account_id: $("uploadTargetAccount").value,
          allow_split: $("uploadAllowSplit").checked,
          force_split: $("uploadForceSplit").checked,
        },
      });
      preview.classList.remove("hidden", "split", "error");
      if (plan.mode === "split") {
        preview.classList.add("split");
        const parts = plan.chunks.map((c) =>
          `<span class="acct-badge split"><span class="dot" style="background:${esc(c.color)}"></span>Part ${c.chunk_index + 1} → ${esc(c.nickname)} (${fmtBytes(c.chunk_size)})</span>`
        ).join(" ");
        preview.innerHTML = `<strong>Split Plan:</strong> ${parts}`;
      } else {
        preview.innerHTML = `<strong>Auto-route target:</strong> <span class="dot" style="background:${esc(plan.account.color)}"></span> <strong>${esc(plan.account.nickname)}</strong> (${esc(plan.account.email)}) · ${fmtBytes(plan.account.quota_free)} free`;
      }
    } catch (err) {
      preview.classList.remove("hidden", "split");
      preview.classList.add("error");
      preview.textContent = err.message;
      $("btnStartUpload").disabled = true;
    }
  }

  function performUpload() {
    const file = state.selectedFile;
    if (!file) return;
    const params = new URLSearchParams({
      name: file.name,
      mime: file.type || "application/octet-stream",
      allow_split: $("uploadAllowSplit").checked ? "1" : "0",
      force_split: $("uploadForceSplit").checked ? "1" : "0",
    });
    const strat = $("uploadStrategy").value;
    if (strat) params.set("strategy", strat);
    const target = $("uploadTargetAccount").value;
    if (target && target !== "auto") params.set("target_account_id", target);

    $("uploadProgressWrap").classList.remove("hidden");
    $("uploadProgressFill").style.width = "0%";
    $("uploadProgressLabel").textContent = "Starting upload...";
    $("btnStartUpload").disabled = true;

    const xhr = new XMLHttpRequest();
    xhr.open("POST", `/api/upload?${params.toString()}`);
    xhr.upload.onprogress = (e) => {
      if (e.lengthComputable) {
        const pct = Math.round((e.loaded / e.total) * 100);
        $("uploadProgressFill").style.width = `${pct}%`;
        $("uploadProgressLabel").textContent = pct < 100
          ? `Uploading ${pct}% (${fmtBytes(e.loaded)} / ${fmtBytes(e.total)})`
          : "Saving to Google Drive...";
      }
    };
    xhr.onload = async () => {
      $("btnStartUpload").disabled = false;
      $("uploadProgressWrap").classList.add("hidden");
      let data = {};
      try { data = JSON.parse(xhr.responseText || "{}"); } catch {}
      if (xhr.status >= 200 && xhr.status < 300) {
        if (data.mode === "split") {
          toast(`Split-uploaded "${data.name}" into ${data.chunk_count} parts across accounts!`, "success");
        } else {
          toast(`Uploaded "${data.name}" to ${data.account_nickname}.`, "success");
        }
        state.selectedFile = null;
        $("fileInput").value = "";
        $("dropzoneLabel").innerHTML = `Drop a file here, or <strong>click to browse</strong>`;
        await updateRoutePreview();
        await loadAll();
      } else {
        toast(data.error || `Upload failed (${xhr.status})`, "error");
      }
    };
    xhr.onerror = () => {
      $("btnStartUpload").disabled = false;
      $("uploadProgressWrap").classList.add("hidden");
      toast("Upload failed due to network error.", "error");
    };
    xhr.send(file);
  }

  // -------------------------------------------------------------------
  // Event Binding
  // -------------------------------------------------------------------
  function bindEvents() {
    // Mobile sidebar
    $("btnMobileMenu").addEventListener("click", () => {
      document.querySelector(".sidebar").classList.toggle("open");
    });

    // Navigation items
    document.querySelectorAll(".nav-item").forEach((btn) => {
      btn.addEventListener("click", async () => {
        document.querySelectorAll(".nav-item").forEach((b) => b.classList.remove("active"));
        btn.classList.add("active");
        document.querySelector(".sidebar").classList.remove("open");
        state.view = btn.dataset.view;
        if (state.view === "files") {
          state.category = btn.dataset.category || "all";
          state.starred = btn.dataset.starred === "1";
          $("filesView").classList.toggle("hidden", !state.summary?.accounts?.length);
          $("activityView").classList.add("hidden");
          await loadFiles();
        } else {
          $("filesView").classList.add("hidden");
          $("activityView").classList.remove("hidden");
          await loadActivity();
        }
      });
    });

    // Search
    let searchTimer = null;
    $("searchInput").addEventListener("input", (e) => {
      clearTimeout(searchTimer);
      searchTimer = setTimeout(() => {
        state.search = e.target.value.trim();
        loadFiles();
      }, 200);
    });

    // Sort & View mode
    $("sortSelect").addEventListener("change", (e) => {
      const [by, dir] = e.target.value.split(":");
      state.sortBy = by;
      state.sortDir = dir;
      loadFiles();
    });
    $("btnViewList").addEventListener("click", () => {
      state.viewMode = "list";
      $("btnViewList").classList.add("active");
      $("btnViewGrid").classList.remove("active");
      renderFiles();
    });
    $("btnViewGrid").addEventListener("click", () => {
      state.viewMode = "grid";
      $("btnViewGrid").classList.add("active");
      $("btnViewList").classList.remove("active");
      renderFiles();
    });

    $("btnClearAccountFilter").addEventListener("click", () => {
      state.accountFilter = null;
      renderSummary();
      loadFiles();
    });

    // Sync All
    $("btnSyncAll").addEventListener("click", async () => {
      $("btnSyncAll").disabled = true;
      try {
        const res = await api("/api/sync", { method: "POST", body: {} });
        state.summary = res.summary;
        renderSummary();
        await loadFiles();
        if (res.errors?.length) {
          toast(`Synced with ${res.errors.length} error(s): ${res.errors[0].error}`, "error");
        } else {
          toast("Synced all connected Google Drives.", "success");
        }
      } catch (err) {
        toast(err.message, "error");
      } finally {
        $("btnSyncAll").disabled = false;
      }
    });

    // Open modals
    ["btnConnectTop", "btnSidebarAddAcct", "btnHeroConnect"].forEach((id) => {
      $(id).addEventListener("click", () => openModal("connectModal"));
    });
    $("btnOpenSettings").addEventListener("click", () => openModal("settingsModal"));
    $("btnHeroSetup").addEventListener("click", () => openModal("settingsModal"));
    $("btnJumpToOAuthSetup").addEventListener("click", () => {
      closeModal("connectModal");
      openModal("settingsModal");
    });

    document.querySelectorAll("[data-close]").forEach((btn) => {
      btn.addEventListener("click", () => closeModal(btn.dataset.close));
    });
    document.querySelectorAll(".modal-backdrop").forEach((bd) => {
      bd.addEventListener("click", (e) => {
        if (e.target === bd) bd.classList.add("hidden");
      });
    });

    // Settings tabs
    document.querySelectorAll(".tab").forEach((tab) => {
      tab.addEventListener("click", () => {
        document.querySelectorAll(".tab").forEach((t) => t.classList.remove("active"));
        document.querySelectorAll(".tab-panel").forEach((p) => p.classList.add("hidden"));
        tab.classList.add("active");
        $(tab.dataset.tab).classList.remove("hidden");
      });
    });

    // Copy redirect URI
    $("btnCopyRedirect").addEventListener("click", async () => {
      const uri = $("oauthRedirectUri").textContent;
      try {
        await navigator.clipboard.writeText(uri);
        toast("Redirect URI copied!", "success");
      } catch {
        toast(uri);
      }
    });

    // Upload panel
    $("btnOpenUpload").addEventListener("click", () => {
      if (!state.summary?.accounts?.length) {
        openModal("connectModal");
        return;
      }
      state.view = "files";
      $("filesView").classList.remove("hidden");
      $("activityView").classList.add("hidden");
      $("uploadPanel").classList.remove("hidden");
      $("uploadPanel").scrollIntoView({ behavior: "smooth", block: "nearest" });
    });
    $("btnCloseUpload").addEventListener("click", () => $("uploadPanel").classList.add("hidden"));

    const dz = $("dropzone");
    dz.addEventListener("click", () => $("fileInput").click());
    dz.addEventListener("dragover", (e) => { e.preventDefault(); dz.classList.add("dragover"); });
    dz.addEventListener("dragleave", () => dz.classList.remove("dragover"));
    dz.addEventListener("drop", (e) => {
      e.preventDefault();
      dz.classList.remove("dragover");
      const file = e.dataTransfer?.files?.[0];
      if (file) {
        state.selectedFile = file;
        $("dropzoneLabel").innerHTML = `Selected: <strong>${esc(file.name)}</strong>`;
        updateRoutePreview();
      }
    });
    $("fileInput").addEventListener("change", (e) => {
      const file = e.target.files?.[0];
      if (file) {
        state.selectedFile = file;
        $("dropzoneLabel").innerHTML = `Selected: <strong>${esc(file.name)}</strong>`;
        updateRoutePreview();
      }
    });
    ["uploadStrategy", "uploadTargetAccount", "uploadAllowSplit", "uploadForceSplit"].forEach((id) => {
      $(id).addEventListener("change", updateRoutePreview);
    });
    $("btnStartUpload").addEventListener("click", performUpload);

    // Demo quick actions
    $("btnHeroDemo").addEventListener("click", async () => {
      try {
        await api("/api/demo/seed", { method: "POST", body: {} });
        toast("Demo pool ready: 15 GB + 15 GB = 30 GB!", "success");
        await loadAll();
      } catch (err) {
        toast(err.message, "error");
      }
    });
    $("btnAddExtraDemo").addEventListener("click", async () => {
      try {
        const res = await api("/api/demo/accounts", { method: "POST", body: { quota_gb: 15 } });
        toast(`Added ${res.account.email} (+15 GB).`, "success");
        await loadAll();
      } catch (err) {
        toast(err.message, "error");
      }
    });
    $("btnClearDemo").addEventListener("click", async () => {
      if (!confirm("Remove all Demo Sandbox accounts and their local files?")) return;
      try {
        await api("/api/demo/clear", { method: "POST", body: {} });
        state.accountFilter = null;
        toast("Demo accounts cleared.");
        await loadAll();
      } catch (err) {
        toast(err.message, "error");
      }
    });

    // Connect Google OAuth form
    $("connectGoogleForm").addEventListener("submit", async (e) => {
      e.preventDefault();
      try {
        const res = await api("/api/oauth/start", {
          method: "POST",
          body: {
            nickname: $("connectNickname").value.trim(),
            color: $("connectColor").value,
          },
        });
        window.location.href = res.auth_url;
      } catch (err) {
        toast(err.message, "error");
        openModal("settingsModal");
      }
    });

    // Add Demo Account form
    $("connectDemoForm").addEventListener("submit", async (e) => {
      e.preventDefault();
      try {
        const res = await api("/api/demo/accounts", {
          method: "POST",
          body: {
            email: $("demoEmail").value.trim(),
            quota_gb: Number($("demoQuotaGb").value || 15),
          },
        });
        $("demoEmail").value = "";
        closeModal("connectModal");
        toast(`Added ${res.account.email} (${fmtBytes(res.account.quota_limit)}).`, "success");
        await loadAll();
      } catch (err) {
        toast(err.message, "error");
      }
    });

    // Import client_secret.json
    $("importJsonFile").addEventListener("change", async (e) => {
      const f = e.target.files?.[0];
      if (!f) return;
      try {
        const text = await f.text();
        const res = await api("/api/settings/import-json", { method: "POST", body: { json: text } });
        state.settings = res;
        renderSettingsUI();
        toast("Imported Google OAuth credentials JSON!", "success");
      } catch (err) {
        toast(err.message, "error");
      } finally {
        e.target.value = "";
      }
    });

    // Save OAuth credentials
    $("oauthSettingsForm").addEventListener("submit", async (e) => {
      e.preventDefault();
      try {
        const body = { oauth_client_id: $("settingClientId").value.trim() };
        const sec = $("settingClientSecret").value.trim();
        if (sec) body.oauth_client_secret = sec;
        const res = await api("/api/settings", { method: "PATCH", body });
        state.settings = res;
        renderSettingsUI();
        toast("OAuth credentials saved locally.", "success");
      } catch (err) {
        toast(err.message, "error");
      }
    });

    // Save routing settings
    $("routingSettingsForm").addEventListener("submit", async (e) => {
      e.preventDefault();
      try {
        const res = await api("/api/settings", {
          method: "PATCH",
          body: {
            routing_strategy: $("settingStrategy").value,
            reserve_buffer_mb: Number($("settingReserveMb").value || 0),
            chunk_size_mb: Number($("settingChunkMb").value || 256),
            auto_split_large_files: $("settingAutoSplit").checked,
          },
        });
        state.settings = res;
        renderSettingsUI();
        toast("Routing rules saved.", "success");
      } catch (err) {
        toast(err.message, "error");
      }
    });

    // Rebalance banner action
    $("btnApplyRebalance").addEventListener("click", async () => {
      const fileKey = $("btnApplyRebalance").dataset.fileKey;
      const targetId = Number($("btnApplyRebalance").dataset.targetId);
      try {
        const res = await api("/api/files/move", {
          method: "POST",
          body: { file_key: fileKey, target_account_id: targetId },
        });
        toast(`Moved "${res.name}" to ${res.to_account_email}.`, "success");
        await loadAll();
      } catch (err) {
        toast(err.message, "error");
      }
    });

    // Account card delegated actions
    document.addEventListener("click", async (e) => {
      const actBtn = e.target.closest("[data-act]");
      if (actBtn) {
        const act = actBtn.dataset.act;
        const id = Number(actBtn.dataset.id);
        if (act === "filter-acct") {
          state.accountFilter = state.accountFilter === id ? null : id;
          state.view = "files";
          $("filesView").classList.remove("hidden");
          $("activityView").classList.add("hidden");
          renderSummary();
          await loadFiles();
        } else if (act === "toggle-acct") {
          try {
            await api(`/api/accounts/${id}`, { method: "PATCH", body: { is_enabled: actBtn.dataset.enabled === "1" } });
            toast(actBtn.dataset.enabled === "1" ? "Account enabled for auto-routing." : "Account paused from auto-routing.");
            await loadAll();
          } catch (err) { toast(err.message, "error"); }
        } else if (act === "sync-acct") {
          try {
            await api("/api/sync", { method: "POST", body: { account_id: id } });
            toast("Account synced.", "success");
            await loadAll();
          } catch (err) { toast(err.message, "error"); }
        } else if (act === "remove-acct") {
          if (!confirm(`Disconnect ${actBtn.dataset.email} from DrivePool? (Your files in Google Drive stay safe.)`)) return;
          try {
            await api(`/api/accounts/${id}`, { method: "DELETE" });
            if (state.accountFilter === id) state.accountFilter = null;
            toast(`Disconnected ${actBtn.dataset.email}.`);
            await loadAll();
          } catch (err) { toast(err.message, "error"); }
        }
        return;
      }

      const fBtn = e.target.closest("[data-file-act]");
      if (!fBtn) return;
      const fAct = fBtn.dataset.fileAct;
      const key = fBtn.dataset.key;
      if (fAct === "download") {
        window.location.href = `/api/files/download?key=${encodeURIComponent(key)}`;
      } else if (fAct === "star") {
        try {
          await api("/api/files/star", { method: "PATCH", body: { file_key: key, is_starred: fBtn.dataset.starred === "1" } });
          await loadFiles();
        } catch (err) { toast(err.message, "error"); }
      } else if (fAct === "rename") {
        $("renameFileKey").value = key;
        $("renameInput").value = fBtn.dataset.name || "";
        openModal("renameModal");
      } else if (fAct === "move") {
        const fromId = Number(fBtn.dataset.from);
        const targets = (state.summary?.accounts || []).filter((a) => a.id !== fromId && a.status === "connected");
        $("moveFileKey").value = key;
        $("moveFileName").textContent = fBtn.dataset.name || "";
        $("moveFileSize").textContent = fmtBytes(Number(fBtn.dataset.size || 0));
        $("moveTargetSelect").innerHTML = targets.map((a) =>
          `<option value="${a.id}">${esc(a.nickname)} (${esc(a.email)}) — ${fmtBytes(a.quota_free)} free</option>`
        ).join("");
        openModal("moveModal");
      } else if (fAct === "delete") {
        if (!confirm(`Delete "${fBtn.dataset.name}" from DrivePool?`)) return;
        try {
          await api(`/api/files?key=${encodeURIComponent(key)}`, { method: "DELETE" });
          toast(`Deleted "${fBtn.dataset.name}".`);
          await loadAll();
        } catch (err) { toast(err.message, "error"); }
      }
    });

    // Rename form
    $("renameForm").addEventListener("submit", async (e) => {
      e.preventDefault();
      try {
        await api("/api/files/rename", {
          method: "PATCH",
          body: { file_key: $("renameFileKey").value, name: $("renameInput").value.trim() },
        });
        closeModal("renameModal");
        toast("File renamed.", "success");
        await loadFiles();
      } catch (err) { toast(err.message, "error"); }
    });

    // Move form
    $("moveForm").addEventListener("submit", async (e) => {
      e.preventDefault();
      $("btnConfirmMove").disabled = true;
      try {
        const res = await api("/api/files/move", {
          method: "POST",
          body: {
            file_key: $("moveFileKey").value,
            target_account_id: Number($("moveTargetSelect").value),
          },
        });
        closeModal("moveModal");
        toast(`Moved "${res.name}" to ${res.to_account_email}.`, "success");
        await loadAll();
      } catch (err) {
        toast(err.message, "error");
      } finally {
        $("btnConfirmMove").disabled = false;
      }
    });

    $("btnRefreshActivity").addEventListener("click", loadActivity);
  }

  bindEvents();
  loadAll().then(() => {
    const params = new URLSearchParams(location.search);
    if (params.get("connected") === "1") {
      toast("Google Drive account connected and added to your pool!", "success");
      history.replaceState({}, "", "/");
    }
  });
})();
