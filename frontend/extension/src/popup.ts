/**
 * Popup 页面逻辑。
 *
 * MV3 强制约束：
 * - 零内联脚本、零 innerHTML（全部使用 DOM API + textContent 渲染）；
 * - 全部异步调用使用 async/await，严禁 .then() 链；
 * - 若未授予本机桥接权限，必须在按钮点击事件首个同步回合直接调用
 *   `requestLocalBridgePermission()`（前面绝对不能有任何 await！）；
 * - 绝不向 storage.local 持久化任何 Cookie 明文。
 */

import {
  type ActiveTabContext,
  getActiveTabContext,
  hasLocalBridgePermission,
  openOptionsPage,
  requestLocalBridgePermission,
  sendRuntimeMessage,
  setPendingBadge,
} from "./compat";
import {
  type GeminiCookieSnapshot,
  formatCookiesExportJson,
  readGeminiCookies,
} from "./cookies";
import type { BackgroundRequest, BackgroundResponse } from "./messages";
import {
  type ExtensionState,
  type SyncHistoryItem,
  type SyncTrigger,
  canEnableAutoSync,
  isExtensionPaired,
  loadExtensionState,
  saveExtensionState,
} from "./storage";

interface PopupElements {
  btnRefresh: HTMLButtonElement;
  btnOpenOptions: HTMLButtonElement;
  btnFooterOptions: HTMLButtonElement;
  pendingBanner: HTMLElement;
  pendingDetail: HTMLElement;
  btnRetryPending: HTMLButtonElement;
  feedbackBanner: HTMLElement;
  tabBadge: HTMLElement;
  currentStoreValue: HTMLElement;
  boundStoreValue: HTMLElement;
  storeMismatchWarning: HTMLElement;
  cookieCountBadge: HTMLElement;
  badge1psid: HTMLElement;
  badgeOsid: HTMLElement;
  badge1psidts: HTMLElement;
  psidtsMissingHint: HTMLElement;
  currentFpValue: HTMLElement;
  lastFpValue: HTMLElement;
  fpDiffBadge: HTMLElement;
  chkConfirmStore: HTMLInputElement;
  confirmStoreName: HTMLElement;
  btnSyncNow: HTMLButtonElement;
  btnCopyJson: HTMLButtonElement;
  btnExportJson: HTMLButtonElement;
  chkAutoSync: HTMLInputElement;
  autoSyncHint: HTMLElement;
  historyCount: HTMLElement;
  historyList: HTMLUListElement;
  historyEmpty: HTMLElement;
  pairingStatusPill: HTMLElement;
  permStatusPill: HTMLElement;
}

// 仅存当前 Popup 视图快照（Popup 关闭即销毁，绝不落盘任何 Cookie）
let cachedState: ExtensionState | null = null;
let cachedTab: ActiveTabContext | null = null;
let cachedSnapshot: GeminiCookieSnapshot | null = null;
let cachedHasLocalPerm = false;
let isBusy = false;

function getEl<T extends HTMLElement>(id: string): T {
  const el = document.getElementById(id);
  if (!el) {
    throw new Error(`Popup 缺少必需元素 #${id}`);
  }
  return el as T;
}

function queryElements(): PopupElements {
  return {
    btnRefresh: getEl<HTMLButtonElement>("btn-refresh"),
    btnOpenOptions: getEl<HTMLButtonElement>("btn-open-options"),
    btnFooterOptions: getEl<HTMLButtonElement>("btn-footer-options"),
    pendingBanner: getEl<HTMLElement>("pending-banner"),
    pendingDetail: getEl<HTMLElement>("pending-detail"),
    btnRetryPending: getEl<HTMLButtonElement>("btn-retry-pending"),
    feedbackBanner: getEl<HTMLElement>("feedback-banner"),
    tabBadge: getEl<HTMLElement>("tab-badge"),
    currentStoreValue: getEl<HTMLElement>("current-store-value"),
    boundStoreValue: getEl<HTMLElement>("bound-store-value"),
    storeMismatchWarning: getEl<HTMLElement>("store-mismatch-warning"),
    cookieCountBadge: getEl<HTMLElement>("cookie-count-badge"),
    badge1psid: getEl<HTMLElement>("badge-1psid"),
    badgeOsid: getEl<HTMLElement>("badge-osid"),
    badge1psidts: getEl<HTMLElement>("badge-1psidts"),
    psidtsMissingHint: getEl<HTMLElement>("psidts-missing-hint"),
    currentFpValue: getEl<HTMLElement>("current-fp-value"),
    lastFpValue: getEl<HTMLElement>("last-fp-value"),
    fpDiffBadge: getEl<HTMLElement>("fp-diff-badge"),
    chkConfirmStore: getEl<HTMLInputElement>("chk-confirm-store"),
    confirmStoreName: getEl<HTMLElement>("confirm-store-name"),
    btnSyncNow: getEl<HTMLButtonElement>("btn-sync-now"),
    btnCopyJson: getEl<HTMLButtonElement>("btn-copy-json"),
    btnExportJson: getEl<HTMLButtonElement>("btn-export-json"),
    chkAutoSync: getEl<HTMLInputElement>("chk-auto-sync"),
    autoSyncHint: getEl<HTMLElement>("auto-sync-hint"),
    historyCount: getEl<HTMLElement>("history-count"),
    historyList: getEl<HTMLUListElement>("history-list"),
    historyEmpty: getEl<HTMLElement>("history-empty"),
    pairingStatusPill: getEl<HTMLElement>("pairing-status-pill"),
    permStatusPill: getEl<HTMLElement>("perm-status-pill"),
  };
}

/** 格式化 ISO 时间为紧凑中文时间（MM-DD HH:mm:ss）。 */
function formatTime(iso: string | null | undefined): string {
  if (!iso) {
    return "-";
  }
  const date = new Date(iso);
  if (Number.isNaN(date.getTime())) {
    return iso;
  }
  const pad = (n: number) => String(n).padStart(2, "0");
  return `${pad(date.getMonth() + 1)}-${pad(date.getDate())} ${pad(date.getHours())}:${pad(
    date.getMinutes(),
  )}:${pad(date.getSeconds())}`;
}

function formatTriggerLabel(trigger: SyncTrigger): string {
  if (trigger === "auto") return "自动";
  if (trigger === "retry") return "补推";
  return "手动";
}

function formatFingerprintTransition(
  oldFp: string | null,
  newFp: string | null,
): string {
  const from = oldFp ?? "无";
  const to = newFp ?? "无";
  return `${from} → ${to}`;
}

function showFeedback(
  els: PopupElements,
  level: "success" | "warn" | "error",
  text: string,
): void {
  els.feedbackBanner.textContent = text;
  els.feedbackBanner.className = `feedback-banner feedback-${level}`;
}

function clearFeedback(els: PopupElements): void {
  els.feedbackBanner.textContent = "";
  els.feedbackBanner.className = "feedback-banner hidden";
}

function renderStatusPill(
  el: HTMLElement,
  label: string,
  present: boolean,
  optional = false,
): void {
  el.textContent = `${present ? "✓" : optional ? "!" : "✕"} ${label}`;
  el.className = `status-pill ${
    present ? "pill-ok" : optional ? "pill-warn" : "pill-missing"
  }`;
}

/** 使用安全 DOM API 渲染最近同步历史列表（零 innerHTML）。 */
function renderHistory(els: PopupElements, history: readonly SyncHistoryItem[]): void {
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

/** 根据最新加载的状态刷新全部 Popup 界面。 */
function renderPopup(els: PopupElements): void {
  if (!cachedState || !cachedTab || !cachedSnapshot) {
    return;
  }

  const state = cachedState;
  const tab = cachedTab;
  const snapshot = cachedSnapshot;
  const paired = isExtensionPaired(state);
  const currentStoreId = tab.storeId;
  const isCurrentStoreConfirmed =
    Boolean(currentStoreId) && state.confirmedStoreId === currentStoreId;
  const isStoreMismatch =
    Boolean(state.confirmedStoreId) &&
    Boolean(currentStoreId) &&
    state.confirmedStoreId !== currentStoreId;

  // 1. 待补推横幅
  if (state.pendingSync) {
    els.pendingBanner.classList.remove("hidden");
    els.pendingDetail.textContent = `${formatFingerprintTransition(
      state.pendingSync.oldFingerprint,
      state.pendingSync.newFingerprint,
    )} · ${state.pendingSync.reason}（${formatTime(state.pendingSync.detectedAt)}）`;
    els.btnRetryPending.disabled = isBusy || !paired || !state.confirmedStoreId;
  } else {
    els.pendingBanner.classList.add("hidden");
  }

  // 2. 当前标签页与存储区
  if (tab.isGeminiApp) {
    els.tabBadge.textContent = "✓ Gemini 页面";
    els.tabBadge.className = "badge badge-ok";
  } else {
    els.tabBadge.textContent = "非 Gemini 页面";
    els.tabBadge.className = "badge badge-warn";
  }

  els.currentStoreValue.textContent = tab.storeLabel;
  els.currentStoreValue.title = currentStoreId ?? "";
  els.boundStoreValue.textContent = state.confirmedStoreId
    ? state.confirmedStoreLabel ?? state.confirmedStoreId
    : "未绑定";
  els.boundStoreValue.title = state.confirmedStoreId ?? "";

  if (isStoreMismatch) {
    els.storeMismatchWarning.classList.remove("hidden");
  } else {
    els.storeMismatchWarning.classList.add("hidden");
  }

  // 3. Cookie 完整度与会话指纹
  const comp = snapshot.completeness;
  els.cookieCountBadge.textContent = `${comp.cookieCount} 项白名单`;
  els.cookieCountBadge.className =
    comp.has1psid && comp.hasAnyOsid ? "badge badge-ok" : "badge badge-warn";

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

  // 4. 副账号确认框
  els.confirmStoreName.textContent = currentStoreId ?? "未知存储区";
  els.chkConfirmStore.checked = isCurrentStoreConfirmed;
  els.chkConfirmStore.disabled = isBusy || !currentStoreId;

  // 5. 操作按钮
  const hasUsableCookies = comp.has1psid && comp.hasAnyOsid;
  els.btnSyncNow.disabled = isBusy || !currentStoreId;
  els.btnSyncNow.textContent = isBusy
    ? "正在同步并校验…"
    : !paired
      ? "一键同步到本机 MCP（请先配对）"
      : !isCurrentStoreConfirmed
        ? "一键同步到本机 MCP（请先确认存储区）"
        : !cachedHasLocalPerm
          ? "授权本机权限并一键同步"
          : "一键同步到本机 MCP";

  els.btnCopyJson.disabled = isBusy || !comp.has1psid;
  els.btnExportJson.disabled = isBusy || !comp.has1psid;
  if (!hasUsableCookies && comp.has1psid) {
    els.btnCopyJson.title = "缺少 OSID/__Secure-OSID，导入后可能需刷新 Gemini 页面";
  } else {
    els.btnCopyJson.title = "";
  }

  // 6. 受控自动同步开关
  const autoAllowed = canEnableAutoSync(state, currentStoreId);
  els.chkAutoSync.checked = state.autoSyncEnabled && autoAllowed;
  els.chkAutoSync.disabled = isBusy || !autoAllowed;

  if (autoAllowed) {
    els.autoSyncHint.textContent = state.autoSyncEnabled
      ? `已启用：正监听已绑定存储区（${state.confirmedStoreId}）的会话指纹变化。`
      : "已满足全部解锁条件，可随时开启受控自动同步。";
  } else {
    const missing: string[] = [];
    if (!paired) missing.push("在设置页完成配对");
    if (!isCurrentStoreConfirmed) missing.push("勾选确认当前副账号存储区");
    if (!state.hasManualSynced) missing.push("至少手动一键同步成功 1 次");
    els.autoSyncHint.textContent = `暂不可开启，需先完成：${missing.join(" → ")}。`;
  }

  // 7. 同步历史
  renderHistory(els, state.syncHistory);

  // 8. 底部状态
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

/** 刷新所有状态（storage.local + 当前标签页 + 内存 Cookie 快照 + 本机权限）。 */
async function refreshAll(els: PopupElements): Promise<void> {
  const [state, tab, hasPerm] = await Promise.all([
    loadExtensionState(),
    getActiveTabContext(),
    hasLocalBridgePermission(),
  ]);
  const snapshot = await readGeminiCookies(tab.storeId);

  cachedState = state;
  cachedTab = tab;
  cachedSnapshot = snapshot;
  cachedHasLocalPerm = hasPerm;

  renderPopup(els);
}

/** 复制纯文本到剪贴板（优先 navigator.clipboard，失败回退临时 textarea 并立即清理）。 */
async function copyTextToClipboard(text: string): Promise<void> {
  if (navigator.clipboard && typeof navigator.clipboard.writeText === "function") {
    try {
      await navigator.clipboard.writeText(text);
      return;
    } catch {
      // 回退到 execCommand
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

/** 处理副账号确认框切换。 */
async function handleConfirmToggle(els: PopupElements): Promise<void> {
  if (!cachedTab || !cachedTab.storeId || !cachedState) {
    return;
  }

  const checked = els.chkConfirmStore.checked;
  clearFeedback(els);

  if (checked) {
    const switchingStore =
      cachedState.confirmedStoreId !== null &&
      cachedState.confirmedStoreId !== cachedTab.storeId;

    if (switchingStore) {
      await saveExtensionState({
        confirmedStoreId: cachedTab.storeId,
        confirmedStoreLabel: cachedTab.storeLabel,
        confirmedAt: new Date().toISOString(),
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
        `已切换并绑定新存储区（${cachedTab.storeId}）。为确保安全，自动同步已关闭，请先执行一次手动同步。`,
      );
    } else {
      await saveExtensionState({
        confirmedStoreId: cachedTab.storeId,
        confirmedStoreLabel: cachedTab.storeLabel,
        confirmedAt: new Date().toISOString(),
      });
      showFeedback(els, "success", `已绑定当前副账号存储区：${cachedTab.storeId}。`);
    }
  } else {
    await saveExtensionState({
      confirmedStoreId: null,
      confirmedStoreLabel: null,
      confirmedAt: null,
      autoSyncEnabled: false,
      pendingSync: null,
    });
    await setPendingBadge(false);
    await sendRuntimeMessage<BackgroundRequest, BackgroundResponse>({
      type: "CANCEL_AUTO_SYNC_ALARM",
    });
    showFeedback(els, "warn", "已解除存储区绑定并自动关闭受控自动同步。");
  }

  await refreshAll(els);
}

/**
 * 发起手动同步或待补推同步。
 *
 * 注意：此函数被点击事件直接同步调用，若本机权限未授予，会在任何 await 之前
 * 立即调用 `requestLocalBridgePermission()` 以遵守 MV3 用户手势要求！
 */
function triggerSyncClick(
  els: PopupElements,
  trigger: "manual" | "retry",
): void {
  if (isBusy || !cachedState || !cachedTab) {
    return;
  }

  const targetStoreId =
    trigger === "retry" ? cachedState.confirmedStoreId : cachedTab.storeId;

  if (!isExtensionPaired(cachedState)) {
    showFeedback(els, "warn", "尚未配对 MCP 桥接通道，请点击右上角「设置」粘贴配对串。");
    return;
  }

  if (!targetStoreId || cachedState.confirmedStoreId !== targetStoreId) {
    showFeedback(els, "warn", "请先勾选「副账号存储区确认」后再执行一键同步。");
    return;
  }

  // 在首个同步回合检查并申请本机权限（严禁在前面出现任何 await！）
  let permissionRequestPromise: Promise<boolean> | null = null;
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
            "未授予本机桥接访问权限（127.0.0.1 / localhost），无法推送。请重新授权或在设置页授予权限。",
          );
          return;
        }
      }

      const resp = await sendRuntimeMessage<BackgroundRequest, BackgroundResponse>({
        type: "SYNC_NOW",
        trigger,
        storeId: targetStoreId,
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
        `同步异常：${err instanceof Error ? err.message : String(err)}`,
      );
    } finally {
      isBusy = false;
      await refreshAll(els);
    }
  })();
}

/** 处理复制标准分域 JSON（仅在内存读取并写入剪贴板，绝不落盘）。 */
async function handleCopyJson(els: PopupElements): Promise<void> {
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
    const osidNote = snapshot.completeness.hasAnyOsid
      ? ""
      : "（注意：当前缺少 OSID，建议刷新 gemini.google.com/app 后重复制）";
    showFeedback(
      els,
      snapshot.completeness.hasAnyOsid ? "success" : "warn",
      `已复制 ${snapshot.cookies.length} 项标准分域 JSON 到剪贴板，请立即前往 MCP 面板点击「从本机剪贴板安全导入」${osidNote}。`,
    );
  } catch (err) {
    showFeedback(
      els,
      "error",
      `复制失败：${err instanceof Error ? err.message : String(err)}`,
    );
  }
}

/** 处理导出标准分域 JSON 文件（Blob 下载，适合跨机/无头环境兜底）。 */
async function handleExportJson(els: PopupElements): Promise<void> {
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
      `已导出 ${snapshot.cookies.length} 项标准分域 Cookie 至 gemini-web-cookies-export.json（导入后请及时删除该文件）。`,
    );
  } catch (err) {
    showFeedback(
      els,
      "error",
      `导出失败：${err instanceof Error ? err.message : String(err)}`,
    );
  }
}

/** 处理受控自动同步开关切换。 */
async function handleAutoSyncToggle(els: PopupElements): Promise<void> {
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
      "需先完成「设置页配对 + 确认当前副账号存储区 + 至少手动同步成功 1 次」后才能开启自动同步。",
    );
    return;
  }

  await saveExtensionState({ autoSyncEnabled: desired });
  if (!desired) {
    await sendRuntimeMessage<BackgroundRequest, BackgroundResponse>({
      type: "CANCEL_AUTO_SYNC_ALARM",
    });
    showFeedback(els, "warn", "已关闭受控自动同步。");
  } else {
    showFeedback(
      els,
      "success",
      "已开启受控自动同步（仅会话指纹变化时防抖 30 秒推送，忽略 1PSIDTS 日常轮换）。",
    );
  }

  await refreshAll(els);
}

/** 初始化 Popup 事件绑定与首屏数据加载。 */
async function initPopup(): Promise<void> {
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

  // 同步直接绑定，确保权限申请位于点击事件首个同步回合内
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
