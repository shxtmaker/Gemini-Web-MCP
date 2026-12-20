/**
 * 扩展后台脚本（Chromium MV3 Service Worker / Firefox MV3 Background Script）。
 *
 * MV3 强制约束：
 * - 严禁在全局可变变量中保存运行时状态，全部按需从 storage.local 读写；
 * - 全部事件监听器在顶层同步注册；
 * - 严禁使用 setTimeout/setInterval，受控自动同步统一使用 alarms（>= 0.5 分钟防抖）；
 * - 仅在已绑定 store 的会话指纹核心 Cookie（__Secure-1PSID / OSID / __Secure-OSID）
 *   变化且新指纹与上次成功同步不同时才推送，忽略 __Secure-1PSIDTS / SIDCC 日常轮换。
 */

import { pushCookiesToBridge } from "./bridge";
import {
  detectBrowser,
  getExtApi,
  hasLocalBridgePermission,
  registerRuntimeMessageListener,
  setPendingBadge,
} from "./compat";
import { isFingerprintCookieChange, readGeminiCookies } from "./cookies";
import { computeStoreIdHash } from "./fingerprint";
import type { BackgroundRequest, BackgroundResponse } from "./messages";
import {
  appendSyncHistory,
  isExtensionPaired,
  loadExtensionState,
  saveExtensionState,
} from "./storage";

const AUTO_SYNC_ALARM_NAME = "gemini-web-auto-sync";
const AUTO_SYNC_DEBOUNCE_MINUTES = 0.5;

/** 按 storage.local 中的 pendingSync 同步更新扩展图标角标。 */
async function syncBadgeFromStorage(): Promise<void> {
  const state = await loadExtensionState();
  await setPendingBadge(state.pendingSync !== null);
}

/** 处理 cookies.onChanged：仅对已启用自动同步的绑定 store 中 3 项指纹 Cookie 触发防抖闹钟。 */
async function handleCookieChanged(changeInfo: chrome.cookies.CookieChangeInfo): Promise<void> {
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
    delayInMinutes: AUTO_SYNC_DEBOUNCE_MINUTES,
  });
}

/** 处理 alarms.onAlarm：防抖到期后重新读取 Cookie、比对会话指纹并在变化时静默推送。 */
async function handleAlarm(alarm: chrome.alarms.Alarm): Promise<void> {
  if (alarm.name !== AUTO_SYNC_ALARM_NAME) {
    return;
  }

  const state = await loadExtensionState();
  if (!state.autoSyncEnabled || !state.confirmedStoreId || !isExtensionPaired(state)) {
    return;
  }

  const snapshot = await readGeminiCookies(state.confirmedStoreId);
  const newFingerprint = snapshot.sessionFingerprint;

  // 若未检测到完整会话（缺少 __Secure-1PSID 或尚未生成 host-only OSID），不推送
  if (!newFingerprint || !snapshot.completeness.hasAnyOsid) {
    return;
  }

  // 核心去重：仅当新指纹与上次成功同步不同才推送
  if (newFingerprint === state.lastSyncedFingerprint) {
    if (state.pendingSync !== null) {
      await saveExtensionState({ pendingSync: null });
      await setPendingBadge(false);
    }
    return;
  }

  const now = new Date().toISOString();
  const hasPermission = await hasLocalBridgePermission();
  if (!hasPermission) {
    await saveExtensionState({
      pendingSync: {
        detectedAt: now,
        oldFingerprint: state.lastSyncedFingerprint,
        newFingerprint,
        reason: "未授予本机桥接权限",
      },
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
      message: "未授予本机桥接权限，已静默记入待补推",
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
    allow_partial: false,
  });

  if (result.ok && result.saved) {
    await saveExtensionState({
      lastSyncedFingerprint: newFingerprint,
      lastSyncedAt: now,
      pendingSync: null,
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
      message: result.message,
    });
    return;
  }

  // 通道未开启或其他推送失败：静默记录 pendingSync 并点亮角标，绝不弹窗
  const reason = result.kind === "network" ? "通道未开启" : result.message;
  await saveExtensionState({
    pendingSync: {
      detectedAt: now,
      oldFingerprint: state.lastSyncedFingerprint,
      newFingerprint,
      reason,
    },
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
    message: result.kind === "network" ? "通道未开启，已静默记入待补推" : result.message,
  });
}

/** 处理来自 Popup 的手动一键同步 / 待补推操作。 */
async function handleManualSync(
  trigger: "manual" | "retry",
  storeId: string,
): Promise<BackgroundResponse> {
  const state = await loadExtensionState();

  if (!isExtensionPaired(state)) {
    return {
      ok: false,
      error: "尚未完成配对，请先打开设置页粘贴 MCP 配对串。",
    };
  }

  if (!state.confirmedStoreId || state.confirmedStoreId !== storeId) {
    return {
      ok: false,
      error: "当前存储区尚未完成副账号确认，请先勾选确认框绑定当前存储区。",
    };
  }

  const hasPermission = await hasLocalBridgePermission();
  if (!hasPermission) {
    return {
      ok: false,
      error: "尚未授予本机桥接访问权限（127.0.0.1 / localhost），请点击授权或前往设置页开启。",
    };
  }

  const snapshot = await readGeminiCookies(storeId);
  const newFingerprint = snapshot.sessionFingerprint;
  if (!newFingerprint) {
    return {
      ok: false,
      error: "未检测到必需的 __Secure-1PSID，请先在当前存储区登录副账号并打开 https://gemini.google.com/app。",
    };
  }

  if (!snapshot.completeness.hasAnyOsid) {
    return {
      ok: false,
      error: "未检测到 gemini.google.com 的 host-only OSID / __Secure-OSID，请刷新 https://gemini.google.com/app 后重试。",
    };
  }

  const now = new Date().toISOString();
  const storeIdHash = await computeStoreIdHash(storeId);
  const result = await pushCookiesToBridge(state.bridgeUrl, state.bridgeToken, {
    cookies: snapshot.cookies,
    trigger: "manual",
    session_fingerprint: newFingerprint,
    previous_fingerprint: state.lastSyncedFingerprint,
    browser: detectBrowser(),
    store_id_hash: storeIdHash,
    allow_partial: false,
  });

  if (result.ok && result.saved) {
    await saveExtensionState({
      hasManualSynced: true,
      lastSyncedFingerprint: newFingerprint,
      lastSyncedAt: now,
      pendingSync: null,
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
      message: result.message,
    });
    return {
      ok: true,
      syncResult: result,
      sessionFingerprint: newFingerprint,
      previousFingerprint: state.lastSyncedFingerprint,
    };
  }

  if (trigger === "retry") {
    const reason = result.kind === "network" ? "通道未开启" : result.message;
    await saveExtensionState({
      pendingSync: {
        detectedAt: now,
        oldFingerprint: state.lastSyncedFingerprint,
        newFingerprint,
        reason,
      },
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
    message: result.message,
  });

  return {
    ok: false,
    error: result.message,
    syncResult: result,
    sessionFingerprint: newFingerprint,
    previousFingerprint: state.lastSyncedFingerprint,
  };
}

/** 统一分发运行时消息。 */
async function handleRuntimeMessage(message: BackgroundRequest): Promise<BackgroundResponse> {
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

// 顶层同步注册所有 MV3 后台事件监听器
const extApi = getExtApi();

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

registerRuntimeMessageListener<BackgroundRequest, BackgroundResponse>(handleRuntimeMessage);
