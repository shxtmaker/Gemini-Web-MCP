/**
 * 扩展本地状态持久化层（基于 storage.local）。
 *
 * 安全红线：
 * - 严禁持久化任何 Cookie 明文！
 * - 仅保存配对配置（bridgeUrl / bridgeToken）、已确认的 cookieStoreId、
 *   手动同步标记、自动同步开关、会话指纹、待补推摘要及最近 20 条脱敏历史。
 */

import { getExtApi } from "./compat";

export const MAX_HISTORY_ENTRIES = 20;

export type SyncTrigger = "manual" | "auto" | "retry";

export interface PendingSyncInfo {
  detectedAt: string;
  oldFingerprint: string | null;
  newFingerprint: string;
  reason: string;
}

export interface SyncHistoryItem {
  id: string;
  timestamp: string;
  trigger: SyncTrigger;
  oldFingerprint: string | null;
  newFingerprint: string | null;
  ok: boolean;
  saved?: boolean;
  onlineVerified?: boolean;
  message: string;
}

export interface ExtensionState {
  bridgeUrl: string;
  bridgeToken: string;
  confirmedStoreId: string | null;
  confirmedStoreLabel: string | null;
  confirmedAt: string | null;
  hasManualSynced: boolean;
  autoSyncEnabled: boolean;
  lastSyncedFingerprint: string | null;
  lastSyncedAt: string | null;
  pendingSync: PendingSyncInfo | null;
  syncHistory: SyncHistoryItem[];
}

export const DEFAULT_EXTENSION_STATE: ExtensionState = {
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
  syncHistory: [],
};

const STORAGE_KEYS = Object.keys(DEFAULT_EXTENSION_STATE) as (keyof ExtensionState)[];

/** 读取完整扩展状态（每次事件均按需读取，不依赖 Service Worker 内存全局变量）。 */
export async function loadExtensionState(): Promise<ExtensionState> {
  const api = getExtApi();
  const raw = await api.storage.local.get(STORAGE_KEYS);

  const history = Array.isArray(raw.syncHistory)
    ? (raw.syncHistory as SyncHistoryItem[]).slice(0, MAX_HISTORY_ENTRIES)
    : [];

  return {
    bridgeUrl:
      typeof raw.bridgeUrl === "string" && raw.bridgeUrl.trim().length > 0
        ? raw.bridgeUrl.trim()
        : DEFAULT_EXTENSION_STATE.bridgeUrl,
    bridgeToken: typeof raw.bridgeToken === "string" ? raw.bridgeToken : "",
    confirmedStoreId:
      typeof raw.confirmedStoreId === "string" && raw.confirmedStoreId.length > 0
        ? raw.confirmedStoreId
        : null,
    confirmedStoreLabel:
      typeof raw.confirmedStoreLabel === "string" && raw.confirmedStoreLabel.length > 0
        ? raw.confirmedStoreLabel
        : null,
    confirmedAt: typeof raw.confirmedAt === "string" ? raw.confirmedAt : null,
    hasManualSynced: Boolean(raw.hasManualSynced),
    autoSyncEnabled: Boolean(raw.autoSyncEnabled),
    lastSyncedFingerprint:
      typeof raw.lastSyncedFingerprint === "string" && raw.lastSyncedFingerprint.length > 0
        ? raw.lastSyncedFingerprint
        : null,
    lastSyncedAt: typeof raw.lastSyncedAt === "string" ? raw.lastSyncedAt : null,
    pendingSync:
      raw.pendingSync && typeof raw.pendingSync === "object"
        ? (raw.pendingSync as PendingSyncInfo)
        : null,
    syncHistory: history,
  };
}

/** 局部更新扩展状态（仅允许写入白名单元数据键，绝不写入 Cookie）。 */
export async function saveExtensionState(partial: Partial<ExtensionState>): Promise<void> {
  const api = getExtApi();
  const safePatch: Partial<ExtensionState> = {};

  for (const key of STORAGE_KEYS) {
    if (key in partial) {
      const value = partial[key];
      if (key === "syncHistory" && Array.isArray(value)) {
        safePatch.syncHistory = value.slice(0, MAX_HISTORY_ENTRIES);
      } else {
        (safePatch as Record<string, unknown>)[key] = value;
      }
    }
  }

  await api.storage.local.set(safePatch);
}

/** 追加一条脱敏同步历史记录（保留最新 20 条）。 */
export async function appendSyncHistory(
  entry: Omit<SyncHistoryItem, "id">,
): Promise<SyncHistoryItem[]> {
  const state = await loadExtensionState();
  const item: SyncHistoryItem = {
    id: `${Date.now()}-${Math.random().toString(16).slice(2, 8)}`,
    ...entry,
  };
  const updated = [item, ...state.syncHistory].slice(0, MAX_HISTORY_ENTRIES);
  await saveExtensionState({ syncHistory: updated });
  return updated;
}

/** 判断扩展是否已完成有效配对。 */
export function isExtensionPaired(state: ExtensionState): boolean {
  return state.bridgeUrl.trim().length > 0 && state.bridgeToken.trim().length > 0;
}

/** 判断自动同步是否满足全部解锁前提（已配对 + 已确认存储区 + 至少手动同步成功一次）。 */
export function canEnableAutoSync(state: ExtensionState, currentStoreId: string | null): boolean {
  return (
    isExtensionPaired(state) &&
    Boolean(state.confirmedStoreId) &&
    (currentStoreId === null || state.confirmedStoreId === currentStoreId) &&
    state.hasManualSynced
  );
}
