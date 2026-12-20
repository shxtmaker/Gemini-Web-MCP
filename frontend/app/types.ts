/**
 * Gemini-Web-MCP 配置面板（MCP App）前后端契约类型定义。
 * 所有数据结构均保持脱敏，严禁在快照或日志中携带 Cookie 明文。
 */

export type SectionId = "diagnostics" | "cookies" | "bridge" | "settings";

export type BridgeMode = "auto_10m" | "once" | "manual";

export type EffectTier = "immediate" | "next_rebuild" | "bridge_restart";

export interface CookieSummary {
  source?: string | null;
  fingerprint?: string | null;
  session_fingerprint?: string | null;
  has_1psid?: boolean;
  has_1psidts?: boolean;
  has_osid?: boolean;
  has_secure_osid?: boolean;
  cookie_count?: number;
  google_cookie_names?: string[];
  gemini_cookie_names?: string[];
  cookie_names?: string[];
  psid_sha256_prefix?: string | null;
  psidts_sha256_prefix?: string | null;
  osid_sha256_prefix?: string | null;
  secure_osid_sha256_prefix?: string | null;
}

export interface CookiesLocalStatus {
  exists: boolean;
  valid?: boolean;
  ok?: boolean;
  path?: string;
  cookies_file?: string;
  size?: number;
  size_bytes?: number;
  mtime?: string | null;
  updated_at?: string | null;
  detected_format?: string | null;
  session_fingerprint?: string | null;
  fingerprint?: string | null;
  has_1psid?: boolean;
  has_1psidts?: boolean;
  has_osid?: boolean;
  has_secure_osid?: boolean;
  cookie_count?: number;
  summary?: CookieSummary | null;
  warnings?: string[];
  error?: string | null;
  error_code?: string | null;
}

export interface AvailableModel {
  semantic_tier?: string | null;
  model_id?: string;
  model_name?: string;
  display_name?: string;
  is_available?: boolean;
  advanced_only?: boolean;
  aliases?: string[];
}

export interface TierInfo {
  id?: number | string;
  label?: string;
  name?: string;
}

export interface OnlineStatus {
  ok?: boolean;
  checked?: boolean;
  verified?: boolean;
  cookie_valid?: boolean;
  initialized?: boolean;
  state?: string;
  account_status?: string | null;
  tier?: string | TierInfo | Record<string, unknown> | null;
  available_models?: AvailableModel[];
  usage_info?: Record<string, unknown> | null;
  quotas?: Record<string, unknown> | null;
  abuse_status?: unknown;
  cookie_source?: string | null;
  cookie_fingerprint?: string | null;
  session_fingerprint?: string | null;
  has_osid?: boolean;
  client_dirty?: boolean;
  pending_reload?: boolean;
  active_requests?: number;
  verified_at?: string | null;
  checked_at?: string | null;
  error_code?: string | null;
  error?: string | null;
}

export interface LastErrorInfo {
  code?: string;
  error_code?: string;
  message?: string;
  error?: string;
  timestamp?: string;
  at?: string;
  time?: string;
}

export interface LocalLimits {
  date?: string;
  ask_chat_used?: number;
  ask_chat_limit?: number;
  ask_chat_remaining?: number;
  deep_research_used?: number;
  deep_research_limit?: number;
  deep_research_remaining?: number;
  min_interval_seconds?: number;
  last_error?: LastErrorInfo | string | null;
}

export interface SyncHistoryItem {
  timestamp?: string | null;
  time?: string | null;
  at?: string | null;
  synced_at?: string | null;
  trigger?: string | null;
  old_fingerprint?: string | null;
  previous_fingerprint?: string | null;
  new_fingerprint?: string | null;
  session_fingerprint?: string | null;
  ok?: boolean;
  saved?: boolean;
  online_verified?: boolean;
  result?: string | null;
  status?: string | null;
  browser?: string | null;
  source?: string | null;
  error?: string | null;
}

export interface BridgeStatus {
  running: boolean;
  host?: string;
  port?: number;
  configured_port?: number;
  port_restart_pending?: boolean;
  bound_port?: number;
  url?: string;
  mode?: BridgeMode | string;
  started_at?: string | null;
  expires_at?: string | null;
  remaining_seconds?: number | null;
  has_token?: boolean;
  token_fingerprint?: string | null;
  token_rotated_at?: string | null;
  locked_until?: string | null;
  failed_attempts?: number;
  lockout_remaining_seconds?: number | null;
  last_sync?: SyncHistoryItem | null;
  sync_history?: SyncHistoryItem[];
  last_error?: string | null;
  pending_port_change?: number | null;
}

export interface SettingMeta {
  key: string;
  label: string;
  type: "string" | "int" | "integer" | "float" | "number" | "boolean";
  effect_tier: EffectTier | string;
  effect_label?: string;
  env_var?: string | null;
  min?: number | null;
  max?: number | null;
  step?: number | null;
  nullable?: boolean;
  placeholder?: string;
  description?: string;
}

export interface AuditNoticeObject {
  summary?: string;
  message?: string;
  risk?: string;
  recommendation?: string;
  args_may_be_logged?: boolean;
}

export interface AppSnapshot {
  ok?: boolean;
  version?: string;
  section?: string | null;
  home_dir?: string;
  cookies_file?: string;
  cookies_local?: CookiesLocalStatus | null;
  online_status?: OnlineStatus | null;
  local_limits?: LocalLimits | null;
  active_sessions_count?: number;
  pending_tasks_count?: number;
  completed_tasks_count?: number;
  janitor?: Record<string, unknown> | null;
  bridge?: BridgeStatus | null;
  settings?: Record<string, unknown> | null;
  env_overrides?: Record<string, string> | null;
  settings_metadata?: SettingMeta[] | null;
  audit_notice?: string | AuditNoticeObject | null;
  error?: string | null;
  error_code?: string | null;
}

export interface CookieImportResult {
  ok: boolean;
  saved?: boolean;
  online_verified?: boolean;
  verification_deferred?: boolean;
  online_error?: string | null;
  detected_format?: string | null;
  summary?: CookieSummary | null;
  warnings?: string[];
  online_status?: OnlineStatus | null;
  clipboard_cleared?: boolean | null;
  source?: string | null;
  error?: string | null;
  error_code?: string | null;
  message?: string | null;
}

export interface VerifyCookiesResult {
  ok: boolean;
  cookie_valid?: boolean;
  online_verified?: boolean;
  verification_deferred?: boolean;
  warning?: string | null;
  online_error?: string | null;
  online_status?: OnlineStatus | null;
  cookies_local?: CookiesLocalStatus | null;
  snapshot?: AppSnapshot | null;
  error?: string | null;
  error_code?: string | null;
  message?: string | null;
}

export interface ClearCookiesResult {
  ok: boolean;
  cleared?: boolean;
  file_removed?: boolean;
  cache_files_removed?: number;
  deleted_cookies_file?: boolean;
  deleted_cache_count?: number;
  message?: string | null;
  error?: string | null;
  error_code?: string | null;
}

export interface BridgeControlResult {
  ok: boolean;
  bridge?: BridgeStatus | null;
  message?: string | null;
  error?: string | null;
  error_code?: string | null;
}

export interface CopyPairingResult {
  ok: boolean;
  copied?: boolean;
  auto_clear_seconds?: number;
  url?: string;
  token_fingerprint?: string | null;
  message?: string | null;
  error?: string | null;
  error_code?: string | null;
}

export interface PairingInfoResult {
  ok: boolean;
  pairing_string?: string;
  pairing_json?: string;
  payload?: {
    v?: number;
    url?: string;
    token?: string;
  };
  url?: string;
  token?: string;
  token_fingerprint?: string | null;
  warning?: string | null;
  error?: string | null;
  error_code?: string | null;
}

export interface SaveSettingsResult {
  ok: boolean;
  saved_keys?: string[];
  immediate_applied?: string[];
  rebuild_queued?: string[];
  restart_required?: string[];
  env_overridden?: string[] | Record<string, string>;
  settings?: Record<string, unknown> | null;
  env_overrides?: Record<string, string> | null;
  message?: string | null;
  error?: string | null;
  error_code?: string | null;
}
