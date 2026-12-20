/**
 * Popup / Options 与 Background 之间的消息协议定义（全部严格脱敏，不传 Cookie 明文）。
 */

import type { BridgeSyncResult } from "./bridge";
import type { SyncTrigger } from "./storage";

export type BackgroundRequest =
  | {
      type: "SYNC_NOW";
      trigger: Extract<SyncTrigger, "manual" | "retry">;
      storeId: string;
    }
  | {
      type: "REFRESH_BADGE";
    }
  | {
      type: "CANCEL_AUTO_SYNC_ALARM";
    };

export interface BackgroundResponse {
  ok: boolean;
  error?: string;
  syncResult?: BridgeSyncResult;
  sessionFingerprint?: string | null;
  previousFingerprint?: string | null;
}
