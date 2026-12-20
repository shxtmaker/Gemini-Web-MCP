/**
 * Options 设置页逻辑。
 *
 * MV3 强制约束：
 * - 零内联脚本、零 innerHTML；
 * - 全部异步流程使用 async/await，严禁 .then() 链；
 * - 「保存并申请本机权限」与「申请本机权限」点击回调必须在首个同步回合直接调用
 *   `requestLocalBridgePermission()`（前面严禁任何 await！）。
 */

import {
  checkBridgeHealth,
  normalizeLocalBridgeUrl,
  parsePairingString,
} from "./bridge";
import {
  detectBrowser,
  hasLocalBridgePermission,
  removeLocalBridgePermission,
  requestLocalBridgePermission,
  sendRuntimeMessage,
  setPendingBadge,
} from "./compat";
import type { BackgroundRequest, BackgroundResponse } from "./messages";
import {
  DEFAULT_EXTENSION_STATE,
  type ExtensionState,
  isExtensionPaired,
  loadExtensionState,
  saveExtensionState,
} from "./storage";

interface OptionsElements {
  browserBadge: HTMLElement;
  feedbackBanner: HTMLElement;
  pairingBadge: HTMLElement;
  inputPairingJson: HTMLTextAreaElement;
  btnParsePairing: HTMLButtonElement;
  parseStatus: HTMLElement;
  inputBridgeUrl: HTMLInputElement;
  inputBridgeToken: HTMLInputElement;
  btnToggleToken: HTMLButtonElement;
  btnSaveAndGrant: HTMLButtonElement;
  btnTestHealth: HTMLButtonElement;
  btnClearPairing: HTMLButtonElement;
  healthResult: HTMLElement;
  permBadge: HTMLElement;
  btnGrantPerm: HTMLButtonElement;
  btnRevokePerm: HTMLButtonElement;
  storeBadge: HTMLElement;
  infoStoreId: HTMLElement;
  infoConfirmedAt: HTMLElement;
  infoManualSynced: HTMLElement;
  infoAutoSync: HTMLElement;
  infoLastFp: HTMLElement;
  btnResetStore: HTMLButtonElement;
}

function getEl<T extends HTMLElement>(id: string): T {
  const el = document.getElementById(id);
  if (!el) {
    throw new Error(`设置页缺少必需元素 #${id}`);
  }
  return el as T;
}

function queryElements(): OptionsElements {
  return {
    browserBadge: getEl<HTMLElement>("browser-badge"),
    feedbackBanner: getEl<HTMLElement>("feedback-banner"),
    pairingBadge: getEl<HTMLElement>("pairing-badge"),
    inputPairingJson: getEl<HTMLTextAreaElement>("input-pairing-json"),
    btnParsePairing: getEl<HTMLButtonElement>("btn-parse-pairing"),
    parseStatus: getEl<HTMLElement>("parse-status"),
    inputBridgeUrl: getEl<HTMLInputElement>("input-bridge-url"),
    inputBridgeToken: getEl<HTMLInputElement>("input-bridge-token"),
    btnToggleToken: getEl<HTMLButtonElement>("btn-toggle-token"),
    btnSaveAndGrant: getEl<HTMLButtonElement>("btn-save-and-grant"),
    btnTestHealth: getEl<HTMLButtonElement>("btn-test-health"),
    btnClearPairing: getEl<HTMLButtonElement>("btn-clear-pairing"),
    healthResult: getEl<HTMLElement>("health-result"),
    permBadge: getEl<HTMLElement>("perm-badge"),
    btnGrantPerm: getEl<HTMLButtonElement>("btn-grant-perm"),
    btnRevokePerm: getEl<HTMLButtonElement>("btn-revoke-perm"),
    storeBadge: getEl<HTMLElement>("store-badge"),
    infoStoreId: getEl<HTMLElement>("info-store-id"),
    infoConfirmedAt: getEl<HTMLElement>("info-confirmed-at"),
    infoManualSynced: getEl<HTMLElement>("info-manual-synced"),
    infoAutoSync: getEl<HTMLElement>("info-auto-sync"),
    infoLastFp: getEl<HTMLElement>("info-last-fp"),
    btnResetStore: getEl<HTMLButtonElement>("btn-reset-store"),
  };
}

function showFeedback(
  els: OptionsElements,
  level: "success" | "warn" | "error",
  message: string,
): void {
  els.feedbackBanner.textContent = message;
  els.feedbackBanner.className = `feedback-banner feedback-${level}`;
}

function formatDateTime(iso: string | null): string {
  if (!iso) {
    return "-";
  }
  const date = new Date(iso);
  if (Number.isNaN(date.getTime())) {
    return iso;
  }
  return date.toLocaleString("zh-CN", { hour12: false });
}

function renderState(
  els: OptionsElements,
  state: ExtensionState,
  hasPerm: boolean,
  hydrateInputs = false,
): void {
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
    els.infoStoreId.textContent = state.confirmedStoreLabel
      ? `${state.confirmedStoreLabel}`
      : state.confirmedStoreId;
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

async function refreshPage(els: OptionsElements, hydrateInputs = false): Promise<void> {
  const [state, hasPerm] = await Promise.all([
    loadExtensionState(),
    hasLocalBridgePermission(),
  ]);
  renderState(els, state, hasPerm, hydrateInputs);
}

/** 尝试解析配对串并自动回填地址与 Token。 */
function applyPairingJson(els: OptionsElements, silentOnIncomplete = false): boolean {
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
  // 解析成功后清空原始粘贴框，减少明文 Token 在页面停留
  els.inputPairingJson.value = "";
  els.parseStatus.textContent = `已自动解析并回填：${parsed.url}（Token 已填入，请点击「保存并申请本机权限」）`;
  showFeedback(
    els,
    "success",
    `配对串解析成功（${parsed.url}），请点击「保存并申请本机权限」完成保存。`,
  );
  return true;
}

/**
 * 点击「保存并申请本机权限」：
 * 必须在点击回调的首个同步回合内校验输入并直接调用 requestLocalBridgePermission()，
 * 前面绝对不能有任何 await！
 */
function handleSaveAndGrantClick(els: OptionsElements): void {
  // 若用户直接粘贴了配对串但未点解析按钮，先同步解析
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

  // 首个同步回合直接发起权限申请（零前置 await！）
  const permPromise = requestLocalBridgePermission();

  void (async () => {
    els.btnSaveAndGrant.disabled = true;
    try {
      const granted = await permPromise;
      await saveExtensionState({
        bridgeUrl: urlCheck.url,
        bridgeToken: rawToken,
      });

      if (granted) {
        showFeedback(
          els,
          "success",
          `配对配置已保存（${urlCheck.url}），且本机桥接访问权限已授予！可点击「测试连通」验证。`,
        );
      } else {
        showFeedback(
          els,
          "warn",
          `配对配置已保存（${urlCheck.url}），但您拒绝了本机访问权限；同步推送前需授予 http://127.0.0.1/* 权限。`,
        );
      }
    } catch (err) {
      showFeedback(
        els,
        "error",
        `保存或申请权限失败：${err instanceof Error ? err.message : String(err)}`,
      );
    } finally {
      els.btnSaveAndGrant.disabled = false;
      await refreshPage(els, true);
    }
  })();
}

/** 点击「申请本机权限」（同样同步首位直调 permissions.request，零前置 await）。 */
function handleGrantPermClick(els: OptionsElements): void {
  const permPromise = requestLocalBridgePermission();
  void (async () => {
    els.btnGrantPerm.disabled = true;
    try {
      const granted = await permPromise;
      showFeedback(
        els,
        granted ? "success" : "warn",
        granted
          ? "已授予本机桥接访问权限（http://127.0.0.1/* 与 http://localhost/*）。"
          : "未授予本机桥接访问权限，扩展无法向本机 MCP 桥接发起请求。",
      );
    } catch (err) {
      showFeedback(
        els,
        "error",
        `申请权限失败：${err instanceof Error ? err.message : String(err)}`,
      );
    } finally {
      els.btnGrantPerm.disabled = false;
      await refreshPage(els, false);
    }
  })();
}

/** 点击「撤销本机权限」。 */
async function handleRevokePerm(els: OptionsElements): Promise<void> {
  els.btnRevokePerm.disabled = true;
  try {
    const removed = await removeLocalBridgePermission();
    showFeedback(
      els,
      removed ? "warn" : "error",
      removed
        ? "已撤销本机桥接访问权限（127.0.0.1 / localhost）。如需再次推送，请重新授权。"
        : "未能撤销本机访问权限，请重试。",
    );
  } finally {
    await refreshPage(els, false);
  }
}

/** 点击「测试连通」（GET <bridgeUrl>/api/v1/health）。 */
async function handleTestHealth(els: OptionsElements): Promise<void> {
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
      els.healthResult.textContent =
        "尚未授予本机桥接访问权限，请先点击「保存并申请本机权限」后再测试连通。";
      return;
    }

    const result = await checkBridgeHealth(rawUrl, rawToken);
    if (result.ok) {
      const modeMap: Record<string, string> = {
        auto_10m: "10 分钟后自动关闭",
        once: "首次同步成功后立即关闭",
        manual: "手动常驻",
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

/** 清除配对信息并关闭自动同步。 */
async function handleClearPairing(els: OptionsElements): Promise<void> {
  await saveExtensionState({
    bridgeUrl: DEFAULT_EXTENSION_STATE.bridgeUrl,
    bridgeToken: "",
    autoSyncEnabled: false,
  });
  await sendRuntimeMessage<BackgroundRequest, BackgroundResponse>({
    type: "CANCEL_AUTO_SYNC_ALARM",
  });
  els.healthResult.classList.add("hidden");
  showFeedback(els, "warn", "已清除配对信息并关闭受控自动同步。");
  await refreshPage(els, true);
}

/** 重置已绑定的 cookieStoreId 并清理自动同步与待补推状态。 */
async function handleResetStore(els: OptionsElements): Promise<void> {
  await saveExtensionState({
    confirmedStoreId: null,
    confirmedStoreLabel: null,
    confirmedAt: null,
    hasManualSynced: false,
    autoSyncEnabled: false,
    lastSyncedFingerprint: null,
    lastSyncedAt: null,
    pendingSync: null,
  });
  await setPendingBadge(false);
  await sendRuntimeMessage<BackgroundRequest, BackgroundResponse>({
    type: "CANCEL_AUTO_SYNC_ALARM",
  });
  showFeedback(
    els,
    "warn",
    "已重置存储区绑定并关闭自动同步。请前往副账号浏览器打开 Popup 重新确认绑定。",
  );
  await refreshPage(els, false);
}

async function initOptions(): Promise<void> {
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

  // 同步直接绑定，确保 permissions.request 在首个同步回合执行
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
