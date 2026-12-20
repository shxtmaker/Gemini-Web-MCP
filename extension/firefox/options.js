"use strict";
(() => {
  // extension/src/bridge.ts
  var HEALTH_TIMEOUT_MS = 6e3;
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
  function parsePairingString(rawText) {
    const cleaned = rawText.replace(/^\uFEFF/, "").trim();
    if (!cleaned) {
      return { ok: false, error: "配对串内容为空。" };
    }
    let parsed;
    try {
      parsed = JSON.parse(cleaned);
    } catch {
      return { ok: false, error: "配对串不是合法的 JSON，请从 MCP 配置面板重新复制完整配对串。" };
    }
    if (!parsed || typeof parsed !== "object" || Array.isArray(parsed)) {
      return { ok: false, error: "配对串必须为 JSON 对象。" };
    }
    const record = parsed;
    const versionRaw = record.v;
    const version = typeof versionRaw === "number" ? versionRaw : 1;
    if (version !== 1) {
      return { ok: false, error: `不支持的配对串协议版本：v=${String(versionRaw)}。` };
    }
    const rawUrl = typeof record.url === "string" ? record.url : "";
    const urlCheck = normalizeLocalBridgeUrl(rawUrl);
    if (!urlCheck.ok) {
      return { ok: false, error: urlCheck.error };
    }
    const token = typeof record.token === "string" ? record.token.trim() : "";
    if (token.length < 16) {
      return { ok: false, error: "配对串缺少有效 Token（长度过短或为空）。" };
    }
    return {
      ok: true,
      url: urlCheck.url,
      token,
      version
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
  async function checkBridgeHealth(bridgeUrl, bridgeToken) {
    const urlCheck = normalizeLocalBridgeUrl(bridgeUrl);
    if (!urlCheck.ok) {
      return { ok: false, status: null, kind: "error", message: urlCheck.error };
    }
    const token = bridgeToken.trim();
    if (!token) {
      return { ok: false, status: null, kind: "auth", message: "请先填写鉴权 Token 或粘贴配对串。" };
    }
    let resp;
    try {
      resp = await fetchWithTimeout(
        `${urlCheck.url}/api/v1/health`,
        {
          method: "GET",
          headers: {
            Authorization: `Bearer ${token}`
          }
        },
        HEALTH_TIMEOUT_MS
      );
    } catch (err) {
      const isAbort = err instanceof DOMException && (err.name === "TimeoutError" || err.name === "AbortError");
      return {
        ok: false,
        status: null,
        kind: "network",
        message: isAbort ? "连接本机桥接超时，请确认 MCP 配置面板中的扩展同步通道已开启。" : "无法连接本机桥接（通道未开启、端口不匹配或尚未授予本机访问权限）。"
      };
    }
    const data = await readJsonSafe(resp);
    if (resp.ok && data?.ok === true) {
      return {
        ok: true,
        status: resp.status,
        kind: "ok",
        service: typeof data.service === "string" ? data.service : "gemini-web-mcp",
        version: typeof data.version === "string" ? data.version : void 0,
        mode: typeof data.mode === "string" ? data.mode : void 0,
        message: `连接成功（${typeof data.service === "string" ? data.service : "gemini-web-mcp"}${typeof data.version === "string" ? ` v${data.version}` : ""}，鉴权通过）`
      };
    }
    if (resp.status === 429) {
      const retryAfter = parseRetryAfter(resp, data);
      return {
        ok: false,
        status: 429,
        kind: "locked",
        retryAfterSeconds: retryAfter,
        message: retryAfter ? `鉴权连续失败已触发锁定，请 ${retryAfter} 秒后重试。` : "鉴权连续失败已触发临时锁定，请稍后重试。"
      };
    }
    if (resp.status === 401 || resp.status === 403) {
      return {
        ok: false,
        status: resp.status,
        kind: "auth",
        message: extractServerError(data, "鉴权失败：Token 不匹配或请求来源被拒绝，请重新复制配对串。")
      };
    }
    return {
      ok: false,
      status: resp.status,
      kind: "error",
      message: extractServerError(data, `桥接返回异常状态码 HTTP ${resp.status}。`)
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
  async function removeLocalBridgePermission() {
    const api = getExtApi();
    try {
      return await api.permissions.remove({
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
  async function sendRuntimeMessage(message) {
    const api = getExtApi();
    return await api.runtime.sendMessage(message);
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

  // extension/src/options.ts
  function getEl(id) {
    const el = document.getElementById(id);
    if (!el) {
      throw new Error(`设置页缺少必需元素 #${id}`);
    }
    return el;
  }
  function queryElements() {
    return {
      browserBadge: getEl("browser-badge"),
      feedbackBanner: getEl("feedback-banner"),
      pairingBadge: getEl("pairing-badge"),
      inputPairingJson: getEl("input-pairing-json"),
      btnParsePairing: getEl("btn-parse-pairing"),
      parseStatus: getEl("parse-status"),
      inputBridgeUrl: getEl("input-bridge-url"),
      inputBridgeToken: getEl("input-bridge-token"),
      btnToggleToken: getEl("btn-toggle-token"),
      btnSaveAndGrant: getEl("btn-save-and-grant"),
      btnTestHealth: getEl("btn-test-health"),
      btnClearPairing: getEl("btn-clear-pairing"),
      healthResult: getEl("health-result"),
      permBadge: getEl("perm-badge"),
      btnGrantPerm: getEl("btn-grant-perm"),
      btnRevokePerm: getEl("btn-revoke-perm"),
      storeBadge: getEl("store-badge"),
      infoStoreId: getEl("info-store-id"),
      infoConfirmedAt: getEl("info-confirmed-at"),
      infoManualSynced: getEl("info-manual-synced"),
      infoAutoSync: getEl("info-auto-sync"),
      infoLastFp: getEl("info-last-fp"),
      btnResetStore: getEl("btn-reset-store")
    };
  }
  function showFeedback(els, level, message) {
    els.feedbackBanner.textContent = message;
    els.feedbackBanner.className = `feedback-banner feedback-${level}`;
  }
  function formatDateTime(iso) {
    if (!iso) {
      return "-";
    }
    const date = new Date(iso);
    if (Number.isNaN(date.getTime())) {
      return iso;
    }
    return date.toLocaleString("zh-CN", { hour12: false });
  }
  function renderState(els, state, hasPerm, hydrateInputs = false) {
    const browser = detectBrowser();
    els.browserBadge.textContent = browser === "firefox" ? "Firefox MV3" : "Chromium MV3";
    if (hydrateInputs) {
      els.inputBridgeUrl.value = state.bridgeUrl;
      els.inputBridgeToken.value = state.bridgeToken;
    }
    const paired = isExtensionPaired(state);
    if (paired) {
      els.pairingBadge.textContent = "已配对";
      els.pairingBadge.className = "badge badge-ok";
    } else {
      els.pairingBadge.textContent = "未配对";
      els.pairingBadge.className = "badge badge-warn";
    }
    if (hasPerm) {
      els.permBadge.textContent = "已授权本机访问";
      els.permBadge.className = "badge badge-ok";
      els.btnRevokePerm.disabled = false;
    } else {
      els.permBadge.textContent = "未授权本机访问";
      els.permBadge.className = "badge badge-warn";
      els.btnRevokePerm.disabled = true;
    }
    if (state.confirmedStoreId) {
      els.storeBadge.textContent = "已绑定";
      els.storeBadge.className = "badge badge-ok";
      els.infoStoreId.textContent = state.confirmedStoreLabel ? `${state.confirmedStoreLabel}` : state.confirmedStoreId;
      els.infoConfirmedAt.textContent = formatDateTime(state.confirmedAt);
      els.btnResetStore.disabled = false;
    } else {
      els.storeBadge.textContent = "未绑定";
      els.storeBadge.className = "badge badge-neutral";
      els.infoStoreId.textContent = "尚未绑定（请在副账号浏览器打开 Popup 勾选确认）";
      els.infoConfirmedAt.textContent = "-";
      els.btnResetStore.disabled = true;
    }
    els.infoManualSynced.textContent = state.hasManualSynced ? "是（已解锁自动同步）" : "否";
    els.infoAutoSync.textContent = state.autoSyncEnabled ? "已开启" : "未开启";
    els.infoLastFp.textContent = state.lastSyncedFingerprint ?? "暂无";
  }
  async function refreshPage(els, hydrateInputs = false) {
    const [state, hasPerm] = await Promise.all([
      loadExtensionState(),
      hasLocalBridgePermission()
    ]);
    renderState(els, state, hasPerm, hydrateInputs);
  }
  function applyPairingJson(els, silentOnIncomplete = false) {
    const raw = els.inputPairingJson.value.trim();
    if (!raw) {
      if (!silentOnIncomplete) {
        els.parseStatus.textContent = "请先粘贴 MCP 配置面板生成的 JSON 配对串。";
      }
      return false;
    }
    if (silentOnIncomplete && (!raw.startsWith("{") || !raw.endsWith("}"))) {
      return false;
    }
    const parsed = parsePairingString(raw);
    if (!parsed.ok) {
      if (!silentOnIncomplete) {
        els.parseStatus.textContent = parsed.error;
        showFeedback(els, "error", parsed.error);
      }
      return false;
    }
    els.inputBridgeUrl.value = parsed.url;
    els.inputBridgeToken.value = parsed.token;
    els.inputPairingJson.value = "";
    els.parseStatus.textContent = `已自动解析并回填：${parsed.url}（Token 已填入，请点击「保存并申请本机权限」）`;
    showFeedback(
      els,
      "success",
      `配对串解析成功（${parsed.url}），请点击「保存并申请本机权限」完成保存。`
    );
    return true;
  }
  function handleSaveAndGrantClick(els) {
    if (els.inputPairingJson.value.trim().startsWith("{")) {
      applyPairingJson(els, true);
    }
    const rawUrl = els.inputBridgeUrl.value.trim();
    const rawToken = els.inputBridgeToken.value.trim();
    const urlCheck = normalizeLocalBridgeUrl(rawUrl);
    if (!urlCheck.ok) {
      showFeedback(els, "error", urlCheck.error);
      return;
    }
    if (rawToken.length < 16) {
      showFeedback(els, "error", "请填写有效的鉴权 Token（可从 MCP 面板复制配对串自动填入）。");
      return;
    }
    const permPromise = requestLocalBridgePermission();
    void (async () => {
      els.btnSaveAndGrant.disabled = true;
      try {
        const granted = await permPromise;
        await saveExtensionState({
          bridgeUrl: urlCheck.url,
          bridgeToken: rawToken
        });
        if (granted) {
          showFeedback(
            els,
            "success",
            `配对配置已保存（${urlCheck.url}），且本机桥接访问权限已授予！可点击「测试连通」验证。`
          );
        } else {
          showFeedback(
            els,
            "warn",
            `配对配置已保存（${urlCheck.url}），但您拒绝了本机访问权限；同步推送前需授予 http://127.0.0.1/* 权限。`
          );
        }
      } catch (err) {
        showFeedback(
          els,
          "error",
          `保存或申请权限失败：${err instanceof Error ? err.message : String(err)}`
        );
      } finally {
        els.btnSaveAndGrant.disabled = false;
        await refreshPage(els, true);
      }
    })();
  }
  function handleGrantPermClick(els) {
    const permPromise = requestLocalBridgePermission();
    void (async () => {
      els.btnGrantPerm.disabled = true;
      try {
        const granted = await permPromise;
        showFeedback(
          els,
          granted ? "success" : "warn",
          granted ? "已授予本机桥接访问权限（http://127.0.0.1/* 与 http://localhost/*）。" : "未授予本机桥接访问权限，扩展无法向本机 MCP 桥接发起请求。"
        );
      } catch (err) {
        showFeedback(
          els,
          "error",
          `申请权限失败：${err instanceof Error ? err.message : String(err)}`
        );
      } finally {
        els.btnGrantPerm.disabled = false;
        await refreshPage(els, false);
      }
    })();
  }
  async function handleRevokePerm(els) {
    els.btnRevokePerm.disabled = true;
    try {
      const removed = await removeLocalBridgePermission();
      showFeedback(
        els,
        removed ? "warn" : "error",
        removed ? "已撤销本机桥接访问权限（127.0.0.1 / localhost）。如需再次推送，请重新授权。" : "未能撤销本机访问权限，请重试。"
      );
    } finally {
      await refreshPage(els, false);
    }
  }
  async function handleTestHealth(els) {
    const rawUrl = els.inputBridgeUrl.value.trim();
    const rawToken = els.inputBridgeToken.value.trim();
    els.btnTestHealth.disabled = true;
    els.healthResult.classList.remove("hidden");
    els.healthResult.className = "health-box";
    els.healthResult.textContent = "正在连接本机 MCP 桥接通道并校验 Token…";
    try {
      const hasPerm = await hasLocalBridgePermission();
      if (!hasPerm) {
        els.healthResult.className = "health-box health-error";
        els.healthResult.textContent = "尚未授予本机桥接访问权限，请先点击「保存并申请本机权限」后再测试连通。";
        return;
      }
      const result = await checkBridgeHealth(rawUrl, rawToken);
      if (result.ok) {
        const modeMap = {
          auto_10m: "10 分钟后自动关闭",
          once: "首次同步成功后立即关闭",
          manual: "手动常驻"
        };
        const modeDesc = result.mode ? ` · 通道模式：${modeMap[result.mode] ?? result.mode}` : "";
        els.healthResult.className = "health-box health-ok";
        els.healthResult.textContent = `✓ ${result.message}${modeDesc}`;
      } else {
        els.healthResult.className = "health-box health-error";
        els.healthResult.textContent = `✕ ${result.message}`;
      }
    } finally {
      els.btnTestHealth.disabled = false;
    }
  }
  async function handleClearPairing(els) {
    await saveExtensionState({
      bridgeUrl: DEFAULT_EXTENSION_STATE.bridgeUrl,
      bridgeToken: "",
      autoSyncEnabled: false
    });
    await sendRuntimeMessage({
      type: "CANCEL_AUTO_SYNC_ALARM"
    });
    els.healthResult.classList.add("hidden");
    showFeedback(els, "warn", "已清除配对信息并关闭受控自动同步。");
    await refreshPage(els, true);
  }
  async function handleResetStore(els) {
    await saveExtensionState({
      confirmedStoreId: null,
      confirmedStoreLabel: null,
      confirmedAt: null,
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
      "已重置存储区绑定并关闭自动同步。请前往副账号浏览器打开 Popup 重新确认绑定。"
    );
    await refreshPage(els, false);
  }
  async function initOptions() {
    const els = queryElements();
    els.inputPairingJson.addEventListener("input", () => {
      applyPairingJson(els, true);
    });
    els.btnParsePairing.addEventListener("click", () => {
      applyPairingJson(els, false);
    });
    els.btnToggleToken.addEventListener("click", () => {
      const isPassword = els.inputBridgeToken.type === "password";
      els.inputBridgeToken.type = isPassword ? "text" : "password";
      els.btnToggleToken.textContent = isPassword ? "隐藏" : "显示";
    });
    els.btnSaveAndGrant.addEventListener("click", () => {
      handleSaveAndGrantClick(els);
    });
    els.btnGrantPerm.addEventListener("click", () => {
      handleGrantPermClick(els);
    });
    els.btnRevokePerm.addEventListener("click", () => {
      void handleRevokePerm(els);
    });
    els.btnTestHealth.addEventListener("click", () => {
      void handleTestHealth(els);
    });
    els.btnClearPairing.addEventListener("click", () => {
      void handleClearPairing(els);
    });
    els.btnResetStore.addEventListener("click", () => {
      void handleResetStore(els);
    });
    await refreshPage(els, true);
  }
  document.addEventListener("DOMContentLoaded", () => {
    void initOptions();
  });
})();
