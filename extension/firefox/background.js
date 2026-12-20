"use strict";
(() => {
  // extension/src/bridge.ts
  var SYNC_TIMEOUT_MS = 35e3;
  function normalizeLocalBridgeUrl(rawUrl) {
    const trimmed = rawUrl.trim();
    if (!trimmed) {
      return { ok: false, error: "桥接地址不能为空。" };
    }
    let parsed;
    try {
      parsed = new URL(trimmed);
    } catch {
      return { ok: false, error: "桥接地址格式无效，请使用如 http://127.0.0.1:18971 的格式。" };
    }
    if (parsed.protocol !== "http:") {
      return { ok: false, error: "仅支持本机 HTTP 环回桥接（http://127.0.0.1 或 http://localhost）。" };
    }
    const host = parsed.hostname.toLowerCase();
    if (host !== "127.0.0.1" && host !== "localhost") {
      return { ok: false, error: "出于安全限制，桥接地址仅允许指向本机 127.0.0.1 或 localhost。" };
    }
    if (parsed.username || parsed.password) {
      return { ok: false, error: "桥接地址不能包含内嵌凭据。" };
    }
    if (parsed.pathname !== "" && parsed.pathname !== "/") {
      return { ok: false, error: "桥接地址请填写基础原点（例如 http://127.0.0.1:18971），不要附带路径。" };
    }
    if (parsed.search || parsed.hash) {
      return { ok: false, error: "桥接地址不能包含查询参数或锚点。" };
    }
    const portNum = parsed.port ? Number(parsed.port) : 80;
    if (!Number.isInteger(portNum) || portNum < 1 || portNum > 65535) {
      return { ok: false, error: "桥接端口号无效（须在 1~65535 范围内）。" };
    }
    return {
      ok: true,
      url: `http://${host}:${portNum}`
    };
  }
  async function fetchWithTimeout(url, init, timeoutMs) {
    return await fetch(url, {
      ...init,
      signal: AbortSignal.timeout(timeoutMs),
      cache: "no-store",
      credentials: "omit"
    });
  }
  async function readJsonSafe(resp) {
    try {
      const data = await resp.json();
      if (data && typeof data === "object" && !Array.isArray(data)) {
        return data;
      }
    } catch {
    }
    return null;
  }
  function extractServerError(data, fallback) {
    if (!data) {
      return fallback;
    }
    const candidate = data.error ?? data.detail ?? data.message;
    if (typeof candidate === "string" && candidate.trim().length > 0) {
      return candidate.trim().slice(0, 240);
    }
    return fallback;
  }
  function parseRetryAfter(resp, data) {
    const headerVal = resp.headers.get("retry-after");
    if (headerVal) {
      const num = Number(headerVal);
      if (Number.isFinite(num) && num > 0) {
        return Math.ceil(num);
      }
    }
    if (data && typeof data.retry_after === "number" && data.retry_after > 0) {
      return Math.ceil(data.retry_after);
    }
    return void 0;
  }
  async function pushCookiesToBridge(bridgeUrl, bridgeToken, payload) {
    const urlCheck = normalizeLocalBridgeUrl(bridgeUrl);
    if (!urlCheck.ok) {
      return {
        ok: false,
        saved: false,
        onlineVerified: false,
        verificationDeferred: false,
        status: null,
        kind: "validation",
        message: urlCheck.error,
        warnings: []
      };
    }
    const token = bridgeToken.trim();
    if (!token) {
      return {
        ok: false,
        saved: false,
        onlineVerified: false,
        verificationDeferred: false,
        status: null,
        kind: "auth",
        message: "尚未配置鉴权 Token，请先打开设置页完成配对。",
        warnings: []
      };
    }
    let resp;
    try {
      resp = await fetchWithTimeout(
        `${urlCheck.url}/api/v1/cookies/sync`,
        {
          method: "POST",
          headers: {
            "Content-Type": "application/json",
            Authorization: `Bearer ${token}`
          },
          body: JSON.stringify(payload)
        },
        SYNC_TIMEOUT_MS
      );
    } catch (err) {
      const isAbort = err instanceof DOMException && (err.name === "TimeoutError" || err.name === "AbortError");
      return {
        ok: false,
        saved: false,
        onlineVerified: false,
        verificationDeferred: false,
        status: null,
        kind: "network",
        message: isAbort ? "同步请求超时，请检查本机 MCP 服务状态。" : "通道未开启或无法连接本机桥接。",
        warnings: []
      };
    }
    const data = await readJsonSafe(resp);
    const warnings = Array.isArray(data?.warnings) ? data.warnings.filter((w) => typeof w === "string") : [];
    if (resp.ok && data && (data.ok === true || data.saved === true)) {
      const saved = data.saved !== false;
      const onlineVerified = Boolean(data.online_verified);
      const verificationDeferred = Boolean(data.verification_deferred);
      const onlineError = typeof data.online_error === "string" && data.online_error.trim().length > 0 ? data.online_error.trim() : null;
      let message = "已同步并在线校验通过";
      if (saved && verificationDeferred) {
        message = "已本地保存（MCP 正在处理任务，稍后自动校验）";
      } else if (saved && !onlineVerified) {
        message = onlineError ? `已本地保存，但在线校验未通过：${onlineError}` : "已本地保存，但在线校验未通过";
      }
      return {
        ok: true,
        saved,
        onlineVerified,
        verificationDeferred,
        status: resp.status,
        kind: "ok",
        message,
        onlineError,
        warnings
      };
    }
    if (resp.status === 429) {
      const retryAfter = parseRetryAfter(resp, data);
      return {
        ok: false,
        saved: false,
        onlineVerified: false,
        verificationDeferred: false,
        status: 429,
        kind: "locked",
        retryAfterSeconds: retryAfter,
        message: retryAfter ? `鉴权失败次数过多，通道已锁定（约 ${retryAfter} 秒后重试）。` : "鉴权失败次数过多，通道已临时锁定。",
        warnings
      };
    }
    if (resp.status === 401 || resp.status === 403) {
      return {
        ok: false,
        saved: false,
        onlineVerified: false,
        verificationDeferred: false,
        status: resp.status,
        kind: "auth",
        message: extractServerError(data, "鉴权失败：Token 不匹配或来源受限，请前往设置页更新配对串。"),
        warnings
      };
    }
    if (resp.status === 400 || resp.status === 413 || resp.status === 422) {
      return {
        ok: false,
        saved: false,
        onlineVerified: false,
        verificationDeferred: false,
        status: resp.status,
        kind: "validation",
        message: extractServerError(data, `Cookie 校验未通过（HTTP ${resp.status}）。`),
        warnings
      };
    }
    return {
      ok: false,
      saved: false,
      onlineVerified: false,
      verificationDeferred: false,
      status: resp.status,
      kind: "error",
      message: extractServerError(data, `推送失败（HTTP ${resp.status}）。`),
      warnings
    };
  }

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
  function registerRuntimeMessageListener(handler) {
    const maybeBrowser = globalThis.browser;
    if (maybeBrowser && maybeBrowser.runtime && maybeBrowser.runtime.onMessage) {
      maybeBrowser.runtime.onMessage.addListener((message) => {
        return (async () => {
          try {
            return await handler(message);
          } catch (err) {
            return {
              ok: false,
              error: err instanceof Error ? err.message : String(err)
            };
          }
        })();
      });
      return;
    }
    chrome.runtime.onMessage.addListener((message, _sender, sendResponse) => {
      void (async () => {
        try {
          const result = await handler(message);
          sendResponse(result);
        } catch (err) {
          sendResponse({
            ok: false,
            error: err instanceof Error ? err.message : String(err)
          });
        }
      })();
      return true;
    });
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
  async function computeStoreIdHash(storeId) {
    if (!storeId) {
      return null;
    }
    return sha256HexPrefix(storeId, 16);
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
  var FINGERPRINT_COOKIE_NAMES = /* @__PURE__ */ new Set([
    "__Secure-1PSID",
    "OSID",
    "__Secure-OSID"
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
  function isFingerprintCookieChange(changeInfo) {
    if (changeInfo.removed && changeInfo.cause === "overwrite") {
      return false;
    }
    const extCookie = changeInfo.cookie;
    const { name, domain } = extCookie;
    if (!FINGERPRINT_COOKIE_NAMES.has(name)) {
      return false;
    }
    if (!isAllowedPartitionKey(extCookie.partitionKey) || !isAllowedFirstPartyDomain(extCookie.firstPartyDomain)) {
      return false;
    }
    if (GEMINI_HOST_ONLY_COOKIES.has(name)) {
      return isGeminiHostDomain(domain);
    }
    return isGoogleDomain(domain);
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
  async function appendSyncHistory(entry) {
    const state = await loadExtensionState();
    const item = {
      id: `${Date.now()}-${Math.random().toString(16).slice(2, 8)}`,
      ...entry
    };
    const updated = [item, ...state.syncHistory].slice(0, MAX_HISTORY_ENTRIES);
    await saveExtensionState({ syncHistory: updated });
    return updated;
  }
  function isExtensionPaired(state) {
    return state.bridgeUrl.trim().length > 0 && state.bridgeToken.trim().length > 0;
  }

  // extension/src/background.ts
  var AUTO_SYNC_ALARM_NAME = "gemini-web-auto-sync";
  var AUTO_SYNC_DEBOUNCE_MINUTES = 0.5;
  async function syncBadgeFromStorage() {
    const state = await loadExtensionState();
    await setPendingBadge(state.pendingSync !== null);
  }
  async function handleCookieChanged(changeInfo) {
    if (!isFingerprintCookieChange(changeInfo)) {
      return;
    }
    const state = await loadExtensionState();
    if (!state.autoSyncEnabled || !state.confirmedStoreId || !isExtensionPaired(state)) {
      return;
    }
    if (changeInfo.cookie.storeId !== state.confirmedStoreId) {
      return;
    }
    const api = getExtApi();
    await api.alarms.create(AUTO_SYNC_ALARM_NAME, {
      delayInMinutes: AUTO_SYNC_DEBOUNCE_MINUTES
    });
  }
  async function handleAlarm(alarm) {
    if (alarm.name !== AUTO_SYNC_ALARM_NAME) {
      return;
    }
    const state = await loadExtensionState();
    if (!state.autoSyncEnabled || !state.confirmedStoreId || !isExtensionPaired(state)) {
      return;
    }
    const snapshot = await readGeminiCookies(state.confirmedStoreId);
    const newFingerprint = snapshot.sessionFingerprint;
    if (!newFingerprint || !snapshot.completeness.hasAnyOsid) {
      return;
    }
    if (newFingerprint === state.lastSyncedFingerprint) {
      if (state.pendingSync !== null) {
        await saveExtensionState({ pendingSync: null });
        await setPendingBadge(false);
      }
      return;
    }
    const now = (/* @__PURE__ */ new Date()).toISOString();
    const hasPermission = await hasLocalBridgePermission();
    if (!hasPermission) {
      await saveExtensionState({
        pendingSync: {
          detectedAt: now,
          oldFingerprint: state.lastSyncedFingerprint,
          newFingerprint,
          reason: "未授予本机桥接权限"
        }
      });
      await setPendingBadge(true);
      await appendSyncHistory({
        timestamp: now,
        trigger: "auto",
        oldFingerprint: state.lastSyncedFingerprint,
        newFingerprint,
        ok: false,
        saved: false,
        onlineVerified: false,
        message: "未授予本机桥接权限，已静默记入待补推"
      });
      return;
    }
    const storeIdHash = await computeStoreIdHash(state.confirmedStoreId);
    const result = await pushCookiesToBridge(state.bridgeUrl, state.bridgeToken, {
      cookies: snapshot.cookies,
      trigger: "auto",
      session_fingerprint: newFingerprint,
      previous_fingerprint: state.lastSyncedFingerprint,
      browser: detectBrowser(),
      store_id_hash: storeIdHash,
      allow_partial: false
    });
    if (result.ok && result.saved) {
      await saveExtensionState({
        lastSyncedFingerprint: newFingerprint,
        lastSyncedAt: now,
        pendingSync: null
      });
      await setPendingBadge(false);
      await appendSyncHistory({
        timestamp: now,
        trigger: "auto",
        oldFingerprint: state.lastSyncedFingerprint,
        newFingerprint,
        ok: true,
        saved: result.saved,
        onlineVerified: result.onlineVerified,
        message: result.message
      });
      return;
    }
    const reason = result.kind === "network" ? "通道未开启" : result.message;
    await saveExtensionState({
      pendingSync: {
        detectedAt: now,
        oldFingerprint: state.lastSyncedFingerprint,
        newFingerprint,
        reason
      }
    });
    await setPendingBadge(true);
    await appendSyncHistory({
      timestamp: now,
      trigger: "auto",
      oldFingerprint: state.lastSyncedFingerprint,
      newFingerprint,
      ok: false,
      saved: false,
      onlineVerified: false,
      message: result.kind === "network" ? "通道未开启，已静默记入待补推" : result.message
    });
  }
  async function handleManualSync(trigger, storeId) {
    const state = await loadExtensionState();
    if (!isExtensionPaired(state)) {
      return {
        ok: false,
        error: "尚未完成配对，请先打开设置页粘贴 MCP 配对串。"
      };
    }
    if (!state.confirmedStoreId || state.confirmedStoreId !== storeId) {
      return {
        ok: false,
        error: "当前存储区尚未完成副账号确认，请先勾选确认框绑定当前存储区。"
      };
    }
    const hasPermission = await hasLocalBridgePermission();
    if (!hasPermission) {
      return {
        ok: false,
        error: "尚未授予本机桥接访问权限（127.0.0.1 / localhost），请点击授权或前往设置页开启。"
      };
    }
    const snapshot = await readGeminiCookies(storeId);
    const newFingerprint = snapshot.sessionFingerprint;
    if (!newFingerprint) {
      return {
        ok: false,
        error: "未检测到必需的 __Secure-1PSID，请先在当前存储区登录副账号并打开 https://gemini.google.com/app。"
      };
    }
    if (!snapshot.completeness.hasAnyOsid) {
      return {
        ok: false,
        error: "未检测到 gemini.google.com 的 host-only OSID / __Secure-OSID，请刷新 https://gemini.google.com/app 后重试。"
      };
    }
    const now = (/* @__PURE__ */ new Date()).toISOString();
    const storeIdHash = await computeStoreIdHash(storeId);
    const result = await pushCookiesToBridge(state.bridgeUrl, state.bridgeToken, {
      cookies: snapshot.cookies,
      trigger: "manual",
      session_fingerprint: newFingerprint,
      previous_fingerprint: state.lastSyncedFingerprint,
      browser: detectBrowser(),
      store_id_hash: storeIdHash,
      allow_partial: false
    });
    if (result.ok && result.saved) {
      await saveExtensionState({
        hasManualSynced: true,
        lastSyncedFingerprint: newFingerprint,
        lastSyncedAt: now,
        pendingSync: null
      });
      await setPendingBadge(false);
      await appendSyncHistory({
        timestamp: now,
        trigger,
        oldFingerprint: state.lastSyncedFingerprint,
        newFingerprint,
        ok: true,
        saved: result.saved,
        onlineVerified: result.onlineVerified,
        message: result.message
      });
      return {
        ok: true,
        syncResult: result,
        sessionFingerprint: newFingerprint,
        previousFingerprint: state.lastSyncedFingerprint
      };
    }
    if (trigger === "retry") {
      const reason = result.kind === "network" ? "通道未开启" : result.message;
      await saveExtensionState({
        pendingSync: {
          detectedAt: now,
          oldFingerprint: state.lastSyncedFingerprint,
          newFingerprint,
          reason
        }
      });
      await setPendingBadge(true);
    }
    await appendSyncHistory({
      timestamp: now,
      trigger,
      oldFingerprint: state.lastSyncedFingerprint,
      newFingerprint,
      ok: false,
      saved: false,
      onlineVerified: false,
      message: result.message
    });
    return {
      ok: false,
      error: result.message,
      syncResult: result,
      sessionFingerprint: newFingerprint,
      previousFingerprint: state.lastSyncedFingerprint
    };
  }
  async function handleRuntimeMessage(message) {
    if (!message || typeof message !== "object") {
      return { ok: false, error: "无效的消息格式。" };
    }
    switch (message.type) {
      case "SYNC_NOW":
        return await handleManualSync(message.trigger, message.storeId);
      case "REFRESH_BADGE":
        await syncBadgeFromStorage();
        return { ok: true };
      case "CANCEL_AUTO_SYNC_ALARM": {
        const api = getExtApi();
        await api.alarms.clear(AUTO_SYNC_ALARM_NAME);
        return { ok: true };
      }
      default:
        return { ok: false, error: "未知的消息类型。" };
    }
  }
  var extApi = getExtApi();
  extApi.runtime.onInstalled.addListener(() => {
    void syncBadgeFromStorage();
  });
  extApi.runtime.onStartup.addListener(() => {
    void syncBadgeFromStorage();
  });
  extApi.cookies.onChanged.addListener((changeInfo) => {
    void handleCookieChanged(changeInfo);
  });
  extApi.alarms.onAlarm.addListener((alarm) => {
    void handleAlarm(alarm);
  });
  registerRuntimeMessageListener(handleRuntimeMessage);
})();
