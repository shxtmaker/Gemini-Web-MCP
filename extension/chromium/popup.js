"use strict";
(() => {
  // extension/src/compat.ts
  var LOCAL_BRIDGE_ORIGINS = [
    "http://127.0.0.1/*",
    "http://localhost/*"
  ];
  function getExtApi() {
    const maybeBrowser = globalThis.browser;
    if (maybeBrowser && maybeBrowser.runtime) {
      return maybeBrowser;
    }
    return chrome;
  }
  function detectBrowser() {
    const baseUrl = getExtApi().runtime.getURL("");
    if (baseUrl.startsWith("moz-extension://")) {
      return "firefox";
    }
    return "chromium";
  }
  function formatStoreLabel(storeId, incognito = false) {
    if (!storeId) {
      return "未识别存储区";
    }
    if (storeId === "firefox-default") {
      return "Firefox 默认容器 (firefox-default)";
    }
    if (storeId === "firefox-private") {
      return "Firefox 隐私窗口 (firefox-private)";
    }
    if (storeId.startsWith("firefox-container-")) {
      return `Firefox 容器 (${storeId})`;
    }
    if (incognito) {
      return `无痕/隐私存储区 (${storeId})`;
    }
    if (storeId === "0") {
      return "默认 Profile 存储区 (0)";
    }
    return `浏览器存储区 (${storeId})`;
  }
  function requestLocalBridgePermission() {
    const api = getExtApi();
    return api.permissions.request({
      origins: [...LOCAL_BRIDGE_ORIGINS]
    });
  }
  async function hasLocalBridgePermission() {
    const api = getExtApi();
    try {
      return await api.permissions.contains({
        origins: [...LOCAL_BRIDGE_ORIGINS]
      });
    } catch {
      return false;
    }
  }
  async function resolveTabStoreId(tab) {
    if (!tab) {
      return null;
    }
    if (typeof tab.cookieStoreId === "string" && tab.cookieStoreId.trim().length > 0) {
      return tab.cookieStoreId;
    }
    const api = getExtApi();
    try {
      const stores = await api.cookies.getAllCookieStores();
      if (typeof tab.id === "number") {
        const matched = stores.find((store) => store.tabIds.includes(tab.id));
        if (matched) {
          return matched.id;
        }
      }
      if (tab.incognito) {
        const privateStore = stores.find(
          (store) => store.id !== "0" && store.id !== "firefox-default"
        );
        if (privateStore) {
          return privateStore.id;
        }
      }
      if (stores.length > 0) {
        return stores[0].id;
      }
    } catch {
    }
    return null;
  }
  async function getActiveTabContext() {
    const api = getExtApi();
    try {
      const tabs = await api.tabs.query({
        active: true,
        currentWindow: true
      });
      const tab = tabs[0];
      const url = typeof tab?.url === "string" ? tab.url : "";
      const incognito = Boolean(tab?.incognito);
      const storeId = await resolveTabStoreId(tab);
      const isGeminiApp = isGeminiAppUrl(url);
      return {
        tabId: typeof tab?.id === "number" ? tab.id : null,
        url,
        isGeminiApp,
        incognito,
        storeId,
        storeLabel: formatStoreLabel(storeId, incognito)
      };
    } catch {
      return {
        tabId: null,
        url: "",
        isGeminiApp: false,
        incognito: false,
        storeId: null,
        storeLabel: formatStoreLabel(null, false)
      };
    }
  }
  function isGeminiAppUrl(rawUrl) {
    if (!rawUrl) {
      return false;
    }
    try {
      const parsed = new URL(rawUrl);
      return parsed.protocol === "https:" && parsed.hostname.toLowerCase() === "gemini.google.com" && (parsed.pathname === "/app" || parsed.pathname.startsWith("/app/"));
    } catch {
      return false;
    }
  }
  async function setPendingBadge(hasPending) {
    const api = getExtApi();
    if (!api.action) {
      return;
    }
    try {
      if (hasPending) {
        await api.action.setBadgeText({ text: "!" });
        await api.action.setBadgeBackgroundColor({ color: "#d93025" });
        if (typeof api.action.setBadgeTextColor === "function") {
          await api.action.setBadgeTextColor({ color: "#ffffff" });
        }
      } else {
        await api.action.setBadgeText({ text: "" });
      }
    } catch {
    }
  }
  async function openOptionsPage() {
    const api = getExtApi();
    await api.runtime.openOptionsPage();
  }
  async function sendRuntimeMessage(message) {
    const api = getExtApi();
    return await api.runtime.sendMessage(message);
  }

  // extension/src/fingerprint.ts
  async function sha256HexPrefix(input, length = 16) {
    const encoded = new TextEncoder().encode(input);
    const digest = await crypto.subtle.digest("SHA-256", encoded);
    const bytes = new Uint8Array(digest);
    let hex = "";
    for (let i = 0; i < bytes.length; i += 1) {
      hex += bytes[i].toString(16).padStart(2, "0");
    }
    return hex.slice(0, length);
  }
  async function computeSessionFingerprint(cookies) {
    const byName = /* @__PURE__ */ new Map();
    for (const item of cookies) {
      if (item.name && item.value) {
        byName.set(item.name, item.value.trim());
      }
    }
    const psid = byName.get("__Secure-1PSID") ?? "";
    if (!psid) {
      return null;
    }
    const osid = byName.get("OSID") ?? "";
    const secureOsid = byName.get("__Secure-OSID") ?? "";
    const payload = `${psid}
${osid}
${secureOsid}`;
    return sha256HexPrefix(payload, 16);
  }

  // extension/src/cookies.ts
  var GEMINI_APP_URL = "https://gemini.google.com/app";
  var GEMINI_HOST_ONLY_COOKIES = /* @__PURE__ */ new Set([
    "OSID",
    "__Secure-OSID"
  ]);
  var ALLOWED_GOOGLE_COOKIE_NAMES = /* @__PURE__ */ new Set([
    "__Secure-1PSID",
    "__Secure-1PSIDTS",
    "__Secure-1PSIDCC",
    "__Secure-1PAPISID",
    "__Secure-3PSID",
    "__Secure-3PSIDTS",
    "__Secure-3PSIDCC",
    "__Secure-3PAPISID",
    "__Secure-OSID",
    "OSID",
    "SID",
    "HSID",
    "SSID",
    "APISID",
    "SAPISID",
    "SIDCC",
    "NID",
    "AEC",
    "SOCS"
  ]);
  function isGoogleDomain(rawDomain) {
    const domain = rawDomain.trim().toLowerCase();
    return domain === ".google.com" || domain === "google.com" || domain.endsWith(".google.com");
  }
  function isGeminiHostDomain(rawDomain) {
    return rawDomain.trim().replace(/^\./, "").toLowerCase() === "gemini.google.com";
  }
  function isUnpartitionedCookie(cookie) {
    const site = cookie.partitionKey?.topLevelSite;
    return typeof site !== "string" || site.trim().length === 0;
  }
  function isAllowedPartitionKey(partitionKey) {
    if (!partitionKey) {
      return true;
    }
    const site = partitionKey.topLevelSite;
    if (typeof site !== "string" || site.trim().length === 0) {
      return true;
    }
    try {
      const parsed = new URL(site.trim());
      if (parsed.protocol !== "https:") {
        return false;
      }
      const host = parsed.hostname.toLowerCase();
      return host === "google.com" || host.endsWith(".google.com");
    } catch {
      return false;
    }
  }
  function isEmptyFirstPartyDomain(cookie) {
    return typeof cookie.firstPartyDomain !== "string" || cookie.firstPartyDomain.trim().length === 0;
  }
  function isAllowedFirstPartyDomain(firstPartyDomain) {
    if (typeof firstPartyDomain !== "string" || firstPartyDomain.trim().length === 0) {
      return true;
    }
    const normalized = firstPartyDomain.trim().replace(/^\./, "").toLowerCase();
    return normalized === "google.com" || normalized.endsWith(".google.com");
  }
  function scoreCandidate(cookie, isHostOnlyName) {
    let score = 0;
    if (isUnpartitionedCookie(cookie)) score += 32;
    if (isEmptyFirstPartyDomain(cookie)) score += 16;
    const domain = cookie.domain.trim().toLowerCase();
    if (isHostOnlyName) {
      if (domain === "gemini.google.com") score += 8;
      if (cookie.hostOnly) score += 4;
    } else {
      if (domain === ".google.com") score += 8;
    }
    if (cookie.path === "/") score += 2;
    if (cookie.secure) score += 1;
    return score;
  }
  function normalizeBrowserCookies(rawCookies) {
    const chosen = /* @__PURE__ */ new Map();
    for (const cookie of rawCookies) {
      const name = cookie.name.trim();
      const value = cookie.value.trim();
      if (!name || !value || !ALLOWED_GOOGLE_COOKIE_NAMES.has(name)) {
        continue;
      }
      if (!isGoogleDomain(cookie.domain)) {
        continue;
      }
      if (!isAllowedPartitionKey(cookie.partitionKey) || !isAllowedFirstPartyDomain(cookie.firstPartyDomain)) {
        continue;
      }
      const isHostOnlyName = GEMINI_HOST_ONLY_COOKIES.has(name);
      if (isHostOnlyName && !isGeminiHostDomain(cookie.domain)) {
        continue;
      }
      const entry = {
        name,
        value,
        domain: isHostOnlyName ? "gemini.google.com" : ".google.com",
        path: cookie.path || "/",
        secure: Boolean(cookie.secure)
      };
      if (typeof cookie.expirationDate === "number" && Number.isFinite(cookie.expirationDate) && cookie.expirationDate > 0) {
        entry.expires = Math.floor(cookie.expirationDate);
      }
      const score = scoreCandidate(cookie, isHostOnlyName);
      const prev = chosen.get(name);
      if (!prev || score > prev.score) {
        chosen.set(name, { score, entry });
      }
    }
    const normalized = Array.from(chosen.values(), (item) => item.entry);
    normalized.sort((a, b) => {
      if (a.name < b.name) return -1;
      if (a.name > b.name) return 1;
      if (a.domain < b.domain) return -1;
      if (a.domain > b.domain) return 1;
      return 0;
    });
    return normalized;
  }
  async function queryCookiesSafe(baseDetails, isFirefox) {
    const api = getExtApi();
    const candidates = [];
    if (isFirefox) {
      candidates.push({ ...baseDetails, partitionKey: {}, firstPartyDomain: null });
      candidates.push({ ...baseDetails, partitionKey: {} });
      candidates.push({ ...baseDetails, firstPartyDomain: null });
      candidates.push({ ...baseDetails });
    } else {
      candidates.push({ ...baseDetails, partitionKey: {} });
      candidates.push({ ...baseDetails });
    }
    let lastError = null;
    for (const query of candidates) {
      try {
        const result = await api.cookies.getAll(query);
        return result;
      } catch (err) {
        lastError = err;
      }
    }
    if (lastError instanceof Error) {
      throw lastError;
    }
    return [];
  }
  function matchesGeminiAppPath(cookiePath) {
    const pathVal = cookiePath || "/";
    return pathVal === "/" || pathVal === "/app" || pathVal.startsWith("/app/");
  }
  async function readGeminiCookies(storeId) {
    const isFirefox = detectBrowser() === "firefox";
    const primaryDetails = { url: GEMINI_APP_URL };
    if (storeId) {
      primaryDetails.storeId = storeId;
    }
    const primaryRaw = await queryCookiesSafe(primaryDetails, isFirefox);
    let cookies = normalizeBrowserCookies(primaryRaw);
    const primaryNames = new Set(cookies.map((c) => c.name));
    if (!primaryNames.has("__Secure-1PSIDTS") || !primaryNames.has("__Secure-3PSIDTS")) {
      const fallbackDetails = { domain: "google.com" };
      if (storeId) {
        fallbackDetails.storeId = storeId;
      }
      const fallbackRaw = await queryCookiesSafe(fallbackDetails, isFirefox);
      const safeFallback = fallbackRaw.filter((cookie) => {
        const name = cookie.name.trim();
        if (!name || !ALLOWED_GOOGLE_COOKIE_NAMES.has(name)) {
          return false;
        }
        if (GEMINI_HOST_ONLY_COOKIES.has(name)) {
          return false;
        }
        if (primaryNames.has(name)) {
          return false;
        }
        const dom = cookie.domain.trim().toLowerCase();
        if (dom !== ".google.com" && dom !== "google.com") {
          return false;
        }
        return matchesGeminiAppPath(cookie.path);
      });
      if (safeFallback.length > 0) {
        cookies = normalizeBrowserCookies([...primaryRaw, ...safeFallback]);
      }
    }
    const names = new Set(cookies.map((c) => c.name));
    const has1psid = names.has("__Secure-1PSID");
    const hasOsid = names.has("OSID");
    const hasSecureOsid = names.has("__Secure-OSID");
    const has1psidts = names.has("__Secure-1PSIDTS");
    const has1psidcc = names.has("__Secure-1PSIDCC");
    const sessionFingerprint = await computeSessionFingerprint(cookies);
    return {
      storeId,
      cookies,
      completeness: {
        cookieCount: cookies.length,
        has1psid,
        hasOsid,
        hasSecureOsid,
        hasAnyOsid: hasOsid || hasSecureOsid,
        has1psidts,
        has1psidcc,
        cookieNames: cookies.map((c) => c.name)
      },
      sessionFingerprint
    };
  }
  function formatCookiesExportJson(cookies) {
    return `${JSON.stringify(cookies, null, 2)}
`;
  }

  // extension/src/storage.ts
  var MAX_HISTORY_ENTRIES = 20;
  var DEFAULT_EXTENSION_STATE = {
    bridgeUrl: "http://127.0.0.1:18971",
    bridgeToken: "",
    confirmedStoreId: null,
    confirmedStoreLabel: null,
    confirmedAt: null,
    hasManualSynced: false,
    autoSyncEnabled: false,
    lastSyncedFingerprint: null,
    lastSyncedAt: null,
    pendingSync: null,
    syncHistory: []
  };
  var STORAGE_KEYS = Object.keys(DEFAULT_EXTENSION_STATE);
  async function loadExtensionState() {
    const api = getExtApi();
    const raw = await api.storage.local.get(STORAGE_KEYS);
    const history = Array.isArray(raw.syncHistory) ? raw.syncHistory.slice(0, MAX_HISTORY_ENTRIES) : [];
    return {
      bridgeUrl: typeof raw.bridgeUrl === "string" && raw.bridgeUrl.trim().length > 0 ? raw.bridgeUrl.trim() : DEFAULT_EXTENSION_STATE.bridgeUrl,
      bridgeToken: typeof raw.bridgeToken === "string" ? raw.bridgeToken : "",
      confirmedStoreId: typeof raw.confirmedStoreId === "string" && raw.confirmedStoreId.length > 0 ? raw.confirmedStoreId : null,
      confirmedStoreLabel: typeof raw.confirmedStoreLabel === "string" && raw.confirmedStoreLabel.length > 0 ? raw.confirmedStoreLabel : null,
      confirmedAt: typeof raw.confirmedAt === "string" ? raw.confirmedAt : null,
      hasManualSynced: Boolean(raw.hasManualSynced),
      autoSyncEnabled: Boolean(raw.autoSyncEnabled),
      lastSyncedFingerprint: typeof raw.lastSyncedFingerprint === "string" && raw.lastSyncedFingerprint.length > 0 ? raw.lastSyncedFingerprint : null,
      lastSyncedAt: typeof raw.lastSyncedAt === "string" ? raw.lastSyncedAt : null,
      pendingSync: raw.pendingSync && typeof raw.pendingSync === "object" ? raw.pendingSync : null,
      syncHistory: history
    };
  }
  async function saveExtensionState(partial) {
    const api = getExtApi();
    const safePatch = {};
    for (const key of STORAGE_KEYS) {
      if (key in partial) {
        const value = partial[key];
        if (key === "syncHistory" && Array.isArray(value)) {
          safePatch.syncHistory = value.slice(0, MAX_HISTORY_ENTRIES);
        } else {
          safePatch[key] = value;
        }
      }
    }
    await api.storage.local.set(safePatch);
  }
  function isExtensionPaired(state) {
    return state.bridgeUrl.trim().length > 0 && state.bridgeToken.trim().length > 0;
  }
  function canEnableAutoSync(state, currentStoreId) {
    return isExtensionPaired(state) && Boolean(state.confirmedStoreId) && (currentStoreId === null || state.confirmedStoreId === currentStoreId) && state.hasManualSynced;
  }

  // extension/src/popup.ts
  var cachedState = null;
  var cachedTab = null;
  var cachedSnapshot = null;
  var cachedHasLocalPerm = false;
  var isBusy = false;
  function getEl(id) {
    const el = document.getElementById(id);
    if (!el) {
      throw new Error(`Popup 缺少必需元素 #${id}`);
    }
    return el;
  }
  function queryElements() {
    return {
      btnRefresh: getEl("btn-refresh"),
      btnOpenOptions: getEl("btn-open-options"),
      btnFooterOptions: getEl("btn-footer-options"),
      pendingBanner: getEl("pending-banner"),
      pendingDetail: getEl("pending-detail"),
      btnRetryPending: getEl("btn-retry-pending"),
      feedbackBanner: getEl("feedback-banner"),
      tabBadge: getEl("tab-badge"),
      currentStoreValue: getEl("current-store-value"),
      boundStoreValue: getEl("bound-store-value"),
      storeMismatchWarning: getEl("store-mismatch-warning"),
      cookieCountBadge: getEl("cookie-count-badge"),
      badge1psid: getEl("badge-1psid"),
      badgeOsid: getEl("badge-osid"),
      badge1psidts: getEl("badge-1psidts"),
      psidtsMissingHint: getEl("psidts-missing-hint"),
      currentFpValue: getEl("current-fp-value"),
      lastFpValue: getEl("last-fp-value"),
      fpDiffBadge: getEl("fp-diff-badge"),
      chkConfirmStore: getEl("chk-confirm-store"),
      confirmStoreName: getEl("confirm-store-name"),
      btnSyncNow: getEl("btn-sync-now"),
      btnCopyJson: getEl("btn-copy-json"),
      btnExportJson: getEl("btn-export-json"),
      chkAutoSync: getEl("chk-auto-sync"),
      autoSyncHint: getEl("auto-sync-hint"),
      historyCount: getEl("history-count"),
      historyList: getEl("history-list"),
      historyEmpty: getEl("history-empty"),
      pairingStatusPill: getEl("pairing-status-pill"),
      permStatusPill: getEl("perm-status-pill")
    };
  }
  function formatTime(iso) {
    if (!iso) {
      return "-";
    }
    const date = new Date(iso);
    if (Number.isNaN(date.getTime())) {
      return iso;
    }
    const pad = (n) => String(n).padStart(2, "0");
    return `${pad(date.getMonth() + 1)}-${pad(date.getDate())} ${pad(date.getHours())}:${pad(
      date.getMinutes()
    )}:${pad(date.getSeconds())}`;
  }
  function formatTriggerLabel(trigger) {
    if (trigger === "auto") return "自动";
    if (trigger === "retry") return "补推";
    return "手动";
  }
  function formatFingerprintTransition(oldFp, newFp) {
    const from = oldFp ?? "无";
    const to = newFp ?? "无";
    return `${from} → ${to}`;
  }
  function showFeedback(els, level, text) {
    els.feedbackBanner.textContent = text;
    els.feedbackBanner.className = `feedback-banner feedback-${level}`;
  }
  function clearFeedback(els) {
    els.feedbackBanner.textContent = "";
    els.feedbackBanner.className = "feedback-banner hidden";
  }
  function renderStatusPill(el, label, present, optional = false) {
    el.textContent = `${present ? "✓" : optional ? "!" : "✕"} ${label}`;
    el.className = `status-pill ${present ? "pill-ok" : optional ? "pill-warn" : "pill-missing"}`;
  }
  function renderHistory(els, history) {
    els.historyCount.textContent = `${history.length} 条`;
    els.historyList.replaceChildren();
    if (history.length === 0) {
      els.historyEmpty.classList.remove("hidden");
      return;
    }
    els.historyEmpty.classList.add("hidden");
    for (const item of history) {
      const li = document.createElement("li");
      li.className = "history-item";
      const topRow = document.createElement("div");
      topRow.className = "history-top";
      const leftGroup = document.createElement("div");
      leftGroup.className = "history-left";
      const triggerBadge = document.createElement("span");
      triggerBadge.className = "badge badge-neutral";
      triggerBadge.textContent = formatTriggerLabel(item.trigger);
      const statusBadge = document.createElement("span");
      if (item.ok && item.onlineVerified !== false) {
        statusBadge.className = "badge badge-ok";
        statusBadge.textContent = "成功";
      } else if (item.ok) {
        statusBadge.className = "badge badge-warn";
        statusBadge.textContent = "已保存";
      } else {
        statusBadge.className = "badge badge-error";
        statusBadge.textContent = "失败";
      }
      leftGroup.append(triggerBadge, statusBadge);
      const timeEl = document.createElement("span");
      timeEl.className = "history-time";
      timeEl.textContent = formatTime(item.timestamp);
      topRow.append(leftGroup, timeEl);
      const fpEl = document.createElement("div");
      fpEl.className = "history-fp";
      fpEl.textContent = `指纹：${formatFingerprintTransition(item.oldFingerprint, item.newFingerprint)}`;
      const msgEl = document.createElement("div");
      msgEl.className = "history-msg";
      msgEl.textContent = item.message;
      li.append(topRow, fpEl, msgEl);
      els.historyList.append(li);
    }
  }
  function renderPopup(els) {
    if (!cachedState || !cachedTab || !cachedSnapshot) {
      return;
    }
    const state = cachedState;
    const tab = cachedTab;
    const snapshot = cachedSnapshot;
    const paired = isExtensionPaired(state);
    const currentStoreId = tab.storeId;
    const isCurrentStoreConfirmed = Boolean(currentStoreId) && state.confirmedStoreId === currentStoreId;
    const isStoreMismatch = Boolean(state.confirmedStoreId) && Boolean(currentStoreId) && state.confirmedStoreId !== currentStoreId;
    if (state.pendingSync) {
      els.pendingBanner.classList.remove("hidden");
      els.pendingDetail.textContent = `${formatFingerprintTransition(
        state.pendingSync.oldFingerprint,
        state.pendingSync.newFingerprint
      )} · ${state.pendingSync.reason}（${formatTime(state.pendingSync.detectedAt)}）`;
      els.btnRetryPending.disabled = isBusy || !paired || !state.confirmedStoreId;
    } else {
      els.pendingBanner.classList.add("hidden");
    }
    if (tab.isGeminiApp) {
      els.tabBadge.textContent = "✓ Gemini 页面";
      els.tabBadge.className = "badge badge-ok";
    } else {
      els.tabBadge.textContent = "非 Gemini 页面";
      els.tabBadge.className = "badge badge-warn";
    }
    els.currentStoreValue.textContent = tab.storeLabel;
    els.currentStoreValue.title = currentStoreId ?? "";
    els.boundStoreValue.textContent = state.confirmedStoreId ? state.confirmedStoreLabel ?? state.confirmedStoreId : "未绑定";
    els.boundStoreValue.title = state.confirmedStoreId ?? "";
    if (isStoreMismatch) {
      els.storeMismatchWarning.classList.remove("hidden");
    } else {
      els.storeMismatchWarning.classList.add("hidden");
    }
    const comp = snapshot.completeness;
    els.cookieCountBadge.textContent = `${comp.cookieCount} 项白名单`;
    els.cookieCountBadge.className = comp.has1psid && comp.hasAnyOsid ? "badge badge-ok" : "badge badge-warn";
    renderStatusPill(els.badge1psid, "__Secure-1PSID", comp.has1psid, false);
    renderStatusPill(els.badgeOsid, "OSID / __Secure-OSID", comp.hasAnyOsid, false);
    renderStatusPill(els.badge1psidts, "__Secure-1PSIDTS", comp.has1psidts, true);
    if (comp.has1psid && comp.hasAnyOsid && !comp.has1psidts) {
      els.psidtsMissingHint.classList.remove("hidden");
    } else {
      els.psidtsMissingHint.classList.add("hidden");
    }
    els.currentFpValue.textContent = snapshot.sessionFingerprint ?? "未检测到完整会话";
    els.lastFpValue.textContent = state.lastSyncedFingerprint ?? "尚未同步";
    if (snapshot.sessionFingerprint && state.lastSyncedFingerprint) {
      els.fpDiffBadge.classList.remove("hidden");
      if (snapshot.sessionFingerprint === state.lastSyncedFingerprint) {
        els.fpDiffBadge.textContent = "已同步一致";
        els.fpDiffBadge.className = "badge badge-ok";
      } else {
        els.fpDiffBadge.textContent = "指纹已变化";
        els.fpDiffBadge.className = "badge badge-warn";
      }
    } else {
      els.fpDiffBadge.classList.add("hidden");
    }
    els.confirmStoreName.textContent = currentStoreId ?? "未知存储区";
    els.chkConfirmStore.checked = isCurrentStoreConfirmed;
    els.chkConfirmStore.disabled = isBusy || !currentStoreId;
    const hasUsableCookies = comp.has1psid && comp.hasAnyOsid;
    els.btnSyncNow.disabled = isBusy || !currentStoreId;
    els.btnSyncNow.textContent = isBusy ? "正在同步并校验…" : !paired ? "一键同步到本机 MCP（请先配对）" : !isCurrentStoreConfirmed ? "一键同步到本机 MCP（请先确认存储区）" : !cachedHasLocalPerm ? "授权本机权限并一键同步" : "一键同步到本机 MCP";
    els.btnCopyJson.disabled = isBusy || !comp.has1psid;
    els.btnExportJson.disabled = isBusy || !comp.has1psid;
    if (!hasUsableCookies && comp.has1psid) {
      els.btnCopyJson.title = "缺少 OSID/__Secure-OSID，导入后可能需刷新 Gemini 页面";
    } else {
      els.btnCopyJson.title = "";
    }
    const autoAllowed = canEnableAutoSync(state, currentStoreId);
    els.chkAutoSync.checked = state.autoSyncEnabled && autoAllowed;
    els.chkAutoSync.disabled = isBusy || !autoAllowed;
    if (autoAllowed) {
      els.autoSyncHint.textContent = state.autoSyncEnabled ? `已启用：正监听已绑定存储区（${state.confirmedStoreId}）的会话指纹变化。` : "已满足全部解锁条件，可随时开启受控自动同步。";
    } else {
      const missing = [];
      if (!paired) missing.push("在设置页完成配对");
      if (!isCurrentStoreConfirmed) missing.push("勾选确认当前副账号存储区");
      if (!state.hasManualSynced) missing.push("至少手动一键同步成功 1 次");
      els.autoSyncHint.textContent = `暂不可开启，需先完成：${missing.join(" → ")}。`;
    }
    renderHistory(els, state.syncHistory);
    if (paired) {
      els.pairingStatusPill.textContent = `已配对 ${state.bridgeUrl.replace(/^http:\/\//, "")}`;
      els.pairingStatusPill.className = "badge badge-ok";
    } else {
      els.pairingStatusPill.textContent = "未配对";
      els.pairingStatusPill.className = "badge badge-warn";
    }
    if (cachedHasLocalPerm) {
      els.permStatusPill.textContent = "本机权限已授";
      els.permStatusPill.className = "badge badge-ok";
    } else {
      els.permStatusPill.textContent = "未授本机权限";
      els.permStatusPill.className = "badge badge-warn";
    }
  }
  async function refreshAll(els) {
    const [state, tab, hasPerm] = await Promise.all([
      loadExtensionState(),
      getActiveTabContext(),
      hasLocalBridgePermission()
    ]);
    const snapshot = await readGeminiCookies(tab.storeId);
    cachedState = state;
    cachedTab = tab;
    cachedSnapshot = snapshot;
    cachedHasLocalPerm = hasPerm;
    renderPopup(els);
  }
  async function copyTextToClipboard(text) {
    if (navigator.clipboard && typeof navigator.clipboard.writeText === "function") {
      try {
        await navigator.clipboard.writeText(text);
        return;
      } catch {
      }
    }
    const textarea = document.createElement("textarea");
    textarea.value = text;
    textarea.setAttribute("readonly", "true");
    textarea.style.position = "fixed";
    textarea.style.opacity = "0";
    textarea.style.pointerEvents = "none";
    document.body.append(textarea);
    try {
      textarea.select();
      const ok = document.execCommand("copy");
      if (!ok) {
        throw new Error("浏览器拒绝写入剪贴板");
      }
    } finally {
      textarea.remove();
    }
  }
  async function handleConfirmToggle(els) {
    if (!cachedTab || !cachedTab.storeId || !cachedState) {
      return;
    }
    const checked = els.chkConfirmStore.checked;
    clearFeedback(els);
    if (checked) {
      const switchingStore = cachedState.confirmedStoreId !== null && cachedState.confirmedStoreId !== cachedTab.storeId;
      if (switchingStore) {
        await saveExtensionState({
          confirmedStoreId: cachedTab.storeId,
          confirmedStoreLabel: cachedTab.storeLabel,
          confirmedAt: (/* @__PURE__ */ new Date()).toISOString(),
          hasManualSynced: false,
          autoSyncEnabled: false,
          lastSyncedFingerprint: null,
          lastSyncedAt: null,
          pendingSync: null
        });
        await setPendingBadge(false);
        await sendRuntimeMessage({
          type: "CANCEL_AUTO_SYNC_ALARM"
        });
        showFeedback(
          els,
          "warn",
          `已切换并绑定新存储区（${cachedTab.storeId}）。为确保安全，自动同步已关闭，请先执行一次手动同步。`
        );
      } else {
        await saveExtensionState({
          confirmedStoreId: cachedTab.storeId,
          confirmedStoreLabel: cachedTab.storeLabel,
          confirmedAt: (/* @__PURE__ */ new Date()).toISOString()
        });
        showFeedback(els, "success", `已绑定当前副账号存储区：${cachedTab.storeId}。`);
      }
    } else {
      await saveExtensionState({
        confirmedStoreId: null,
        confirmedStoreLabel: null,
        confirmedAt: null,
        autoSyncEnabled: false,
        pendingSync: null
      });
      await setPendingBadge(false);
      await sendRuntimeMessage({
        type: "CANCEL_AUTO_SYNC_ALARM"
      });
      showFeedback(els, "warn", "已解除存储区绑定并自动关闭受控自动同步。");
    }
    await refreshAll(els);
  }
  function triggerSyncClick(els, trigger) {
    if (isBusy || !cachedState || !cachedTab) {
      return;
    }
    const targetStoreId = trigger === "retry" ? cachedState.confirmedStoreId : cachedTab.storeId;
    if (!isExtensionPaired(cachedState)) {
      showFeedback(els, "warn", "尚未配对 MCP 桥接通道，请点击右上角「设置」粘贴配对串。");
      return;
    }
    if (!targetStoreId || cachedState.confirmedStoreId !== targetStoreId) {
      showFeedback(els, "warn", "请先勾选「副账号存储区确认」后再执行一键同步。");
      return;
    }
    let permissionRequestPromise = null;
    if (!cachedHasLocalPerm) {
      permissionRequestPromise = requestLocalBridgePermission();
    }
    void (async () => {
      isBusy = true;
      clearFeedback(els);
      renderPopup(els);
      try {
        if (permissionRequestPromise) {
          const granted = await permissionRequestPromise;
          cachedHasLocalPerm = granted;
          if (!granted) {
            showFeedback(
              els,
              "warn",
              "未授予本机桥接访问权限（127.0.0.1 / localhost），无法推送。请重新授权或在设置页授予权限。"
            );
            return;
          }
        }
        const resp = await sendRuntimeMessage({
          type: "SYNC_NOW",
          trigger,
          storeId: targetStoreId
        });
        if (resp.ok) {
          const syncRes = resp.syncResult;
          const level = syncRes && !syncRes.onlineVerified ? "warn" : "success";
          const msg = syncRes?.message ?? "同步成功！";
          showFeedback(els, level, msg);
        } else {
          showFeedback(els, "error", resp.error ?? "同步失败，请确认 MCP 扩展同步通道已开启。");
        }
      } catch (err) {
        showFeedback(
          els,
          "error",
          `同步异常：${err instanceof Error ? err.message : String(err)}`
        );
      } finally {
        isBusy = false;
        await refreshAll(els);
      }
    })();
  }
  async function handleCopyJson(els) {
    if (!cachedTab) {
      return;
    }
    clearFeedback(els);
    try {
      const snapshot = await readGeminiCookies(cachedTab.storeId);
      if (!snapshot.completeness.has1psid) {
        showFeedback(els, "error", "未检测到 __Secure-1PSID，请先登录副账号并打开 gemini.google.com/app。");
        return;
      }
      const jsonText = formatCookiesExportJson(snapshot.cookies);
      await copyTextToClipboard(jsonText);
      const osidNote = snapshot.completeness.hasAnyOsid ? "" : "（注意：当前缺少 OSID，建议刷新 gemini.google.com/app 后重复制）";
      showFeedback(
        els,
        snapshot.completeness.hasAnyOsid ? "success" : "warn",
        `已复制 ${snapshot.cookies.length} 项标准分域 JSON 到剪贴板，请立即前往 MCP 面板点击「从本机剪贴板安全导入」${osidNote}。`
      );
    } catch (err) {
      showFeedback(
        els,
        "error",
        `复制失败：${err instanceof Error ? err.message : String(err)}`
      );
    }
  }
  async function handleExportJson(els) {
    if (!cachedTab) {
      return;
    }
    clearFeedback(els);
    try {
      const snapshot = await readGeminiCookies(cachedTab.storeId);
      if (!snapshot.completeness.has1psid) {
        showFeedback(els, "error", "未检测到 __Secure-1PSID，无法导出。");
        return;
      }
      const jsonText = formatCookiesExportJson(snapshot.cookies);
      const blob = new Blob([jsonText], { type: "application/json;charset=utf-8" });
      const objectUrl = URL.createObjectURL(blob);
      const link = document.createElement("a");
      link.href = objectUrl;
      link.download = "gemini-web-cookies-export.json";
      document.body.append(link);
      try {
        link.click();
      } finally {
        link.remove();
        URL.revokeObjectURL(objectUrl);
      }
      showFeedback(
        els,
        "success",
        `已导出 ${snapshot.cookies.length} 项标准分域 Cookie 至 gemini-web-cookies-export.json（导入后请及时删除该文件）。`
      );
    } catch (err) {
      showFeedback(
        els,
        "error",
        `导出失败：${err instanceof Error ? err.message : String(err)}`
      );
    }
  }
  async function handleAutoSyncToggle(els) {
    if (!cachedState || !cachedTab) {
      return;
    }
    const desired = els.chkAutoSync.checked;
    clearFeedback(els);
    if (desired && !canEnableAutoSync(cachedState, cachedTab.storeId)) {
      els.chkAutoSync.checked = false;
      showFeedback(
        els,
        "warn",
        "需先完成「设置页配对 + 确认当前副账号存储区 + 至少手动同步成功 1 次」后才能开启自动同步。"
      );
      return;
    }
    await saveExtensionState({ autoSyncEnabled: desired });
    if (!desired) {
      await sendRuntimeMessage({
        type: "CANCEL_AUTO_SYNC_ALARM"
      });
      showFeedback(els, "warn", "已关闭受控自动同步。");
    } else {
      showFeedback(
        els,
        "success",
        "已开启受控自动同步（仅会话指纹变化时防抖 30 秒推送，忽略 1PSIDTS 日常轮换）。"
      );
    }
    await refreshAll(els);
  }
  async function initPopup() {
    const els = queryElements();
    els.btnRefresh.addEventListener("click", () => {
      clearFeedback(els);
      void refreshAll(els);
    });
    const handleOpenSettings = () => {
      void openOptionsPage();
    };
    els.btnOpenOptions.addEventListener("click", handleOpenSettings);
    els.btnFooterOptions.addEventListener("click", handleOpenSettings);
    els.chkConfirmStore.addEventListener("change", () => {
      void handleConfirmToggle(els);
    });
    els.btnSyncNow.addEventListener("click", () => {
      triggerSyncClick(els, "manual");
    });
    els.btnRetryPending.addEventListener("click", () => {
      triggerSyncClick(els, "retry");
    });
    els.btnCopyJson.addEventListener("click", () => {
      void handleCopyJson(els);
    });
    els.btnExportJson.addEventListener("click", () => {
      void handleExportJson(els);
    });
    els.chkAutoSync.addEventListener("change", () => {
      void handleAutoSyncToggle(els);
    });
    await refreshAll(els);
  }
  document.addEventListener("DOMContentLoaded", () => {
    void initPopup();
  });
})();
