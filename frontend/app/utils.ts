/**
 * MCP App 配置面板通用工具函数（安全 DOM 构造、格式化、ToolResult 解析与默认元数据）。
 */

import type { CallToolResult } from "@modelcontextprotocol/sdk/types.js";
import type {
  AuditNoticeObject,
  BridgeMode,
  CookiesLocalStatus,
  CookieSummary,
  LastErrorInfo,
  SectionId,
  SettingMeta,
} from "./types";

/** 9 项可编辑运行参数的内置兜底元数据（当服务端暂未返回 settings_metadata 时使用）。 */
export const FALLBACK_SETTINGS_METADATA: readonly SettingMeta[] = [
  {
    key: "min_interval_seconds",
    label: "最小请求间隔（秒）",
    type: "float",
    effect_tier: "immediate",
    effect_label: "即时生效",
    env_var: "GEMINI_WEB_MIN_INTERVAL",
    min: 0,
    max: 300,
    step: 0.5,
    description: "连续发起 ask / chat / Deep Research 请求之间的最小冷却间隔。",
  },
  {
    key: "daily_ask_chat_limit",
    label: "每日问答/会话软上限",
    type: "int",
    effect_tier: "immediate",
    effect_label: "即时生效",
    env_var: "GEMINI_WEB_DAILY_ASK_CHAT_LIMIT",
    min: 0,
    max: 5000,
    step: 1,
    description: "本机每日 ask 与 chat 的软上限保护，设为 0 表示禁止调用。",
  },
  {
    key: "daily_deep_research_limit",
    label: "每日 Deep Research 软上限",
    type: "int",
    effect_tier: "immediate",
    effect_label: "即时生效",
    env_var: "GEMINI_WEB_DAILY_DR_LIMIT",
    min: 0,
    max: 500,
    step: 1,
    description: "本机每日 Deep Research 异步任务发起上限。",
  },
  {
    key: "request_timeout_seconds",
    label: "单次请求超时（秒）",
    type: "float",
    effect_tier: "immediate",
    effect_label: "即时生效",
    env_var: "GEMINI_WEB_TIMEOUT",
    min: 5,
    max: 600,
    step: 5,
    description: "单次上游生成或查询请求的超时时间。",
  },
  {
    key: "session_ttl_days",
    label: "持久化会话保留天数",
    type: "int",
    effect_tier: "immediate",
    effect_label: "即时生效",
    env_var: "GEMINI_WEB_SESSION_TTL_DAYS",
    min: 1,
    max: 365,
    step: 1,
    description: "超过该天数未活跃的多轮会话将由后台清理器自动清理。",
  },
  {
    key: "proxy",
    label: "HTTP / SOCKS 代理地址",
    type: "string",
    effect_tier: "next_rebuild",
    effect_label: "下次重建客户端生效",
    env_var: "GEMINI_WEB_PROXY",
    nullable: true,
    placeholder: "留空则不使用代理，如 http://127.0.0.1:7890",
    description: "访问 gemini.google.com 使用的代理 URL；修改后将在空闲重建客户端时生效。",
  },
  {
    key: "browser_profile",
    label: "显式专用浏览器 Profile",
    type: "string",
    effect_tier: "next_rebuild",
    effect_label: "下次重建客户端生效",
    env_var: "GEMINI_WEB_PROFILE",
    nullable: true,
    placeholder: "留空则仅读取 cookies.json，如 firefox:secondary",
    description: "可选 `<browser>:<profile>` 格式，严禁填主账号默认 Profile。",
  },
  {
    key: "init_timeout_seconds",
    label: "客户端初始化超时（秒）",
    type: "float",
    effect_tier: "next_rebuild",
    effect_label: "下次重建客户端生效",
    env_var: "GEMINI_WEB_INIT_TIMEOUT",
    min: 5,
    max: 300,
    step: 5,
    description: "GeminiClient.init() 鉴权握手与模型发现的最大等待时间。",
  },
  {
    key: "bridge_port",
    label: "本机扩展同步桥接端口",
    type: "int",
    effect_tier: "bridge_restart",
    effect_label: "通道重启生效",
    env_var: "GEMINI_WEB_BRIDGE_PORT",
    min: 1024,
    max: 65535,
    step: 1,
    description: "仅绑定 127.0.0.1；通道关闭时即时生效，运行中需重启通道后生效。",
  },
];

/** 将子节点安全挂载到父元素：仅 Node 走 appendChild，其余类型一律转为安全文本节点，防止任何上游对象导致渲染崩溃。 */
function appendChildSafe(parent: HTMLElement, child: unknown): void {
  if (child === null || child === undefined || child === false) {
    return;
  }
  if (child instanceof Node) {
    parent.appendChild(child);
    return;
  }
  if (typeof child === "string" || typeof child === "number") {
    parent.appendChild(document.createTextNode(String(child)));
    return;
  }
  parent.appendChild(document.createTextNode(formatCompactValue(child)));
}

/** 安全创建 DOM 节点（严禁使用 innerHTML 拼接服务端数据）。 */
export function h<K extends keyof HTMLElementTagNameMap>(
  tag: K,
  attrs?: Record<string, string | number | boolean | null | undefined> | null,
  ...children: Array<Node | string | number | null | undefined | false>
): HTMLElementTagNameMap[K] {
  const node = document.createElement(tag);
  if (attrs) {
    for (const [key, value] of Object.entries(attrs)) {
      if (value === undefined || value === null || value === false) {
        continue;
      }
      if (key === "className") {
        node.className = String(value);
      } else if (value === true) {
        node.setAttribute(key, "");
      } else {
        node.setAttribute(key, String(value));
      }
    }
  }
  for (const child of children) {
    appendChildSafe(node, child);
  }
  return node;
}

/** 安全清空容器并挂载子节点。 */
export function mount(
  container: HTMLElement,
  ...children: Array<Node | string | number | null | undefined | false>
): void {
  container.replaceChildren();
  for (const child of children) {
    appendChildSafe(container, child);
  }
}

/** 从 MCP CallToolResult 提取结构化 JSON 载荷（优先 structuredContent，回退 text JSON）。 */
export function extractToolPayload<T extends object>(
  result: CallToolResult | undefined | null,
): T {
  if (!result) {
    return { ok: false, error: "服务端未返回响应内容。" } as unknown as T;
  }

  const sc = (result as { structuredContent?: unknown }).structuredContent;
  if (sc && typeof sc === "object" && !Array.isArray(sc)) {
    return sc as T;
  }

  const textParts: string[] = [];
  if (Array.isArray(result.content)) {
    for (const block of result.content) {
      if (block && typeof block === "object" && "type" in block && block.type === "text") {
        const txt = (block as { text?: unknown }).text;
        if (typeof txt === "string" && txt.trim()) {
          textParts.push(txt);
        }
      }
    }
  }

  const combined = textParts.join("\n").trim();
  if (combined) {
    try {
      const parsed: unknown = JSON.parse(combined);
      if (parsed && typeof parsed === "object" && !Array.isArray(parsed)) {
        return parsed as T;
      }
    } catch {
      // 非 JSON 文本则按错误或提示文本包装
      return {
        ok: !result.isError,
        ...(result.isError ? { error: combined } : { message: combined }),
      } as unknown as T;
    }
  }

  if (result.isError) {
    return { ok: false, error: "工具执行返回错误状态，未提供详细信息。" } as unknown as T;
  }
  return { ok: true } as unknown as T;
}

/** 规范化 open_settings 传入的 section 参数。 */
export function normalizeSection(raw: unknown): SectionId | null {
  if (typeof raw !== "string") {
    return null;
  }
  const key = raw.trim().toLowerCase();
  if (!key) {
    return null;
  }
  if (["diagnostics", "status", "auth", "overview", "诊断", "状态"].includes(key)) {
    return "diagnostics";
  }
  if (["cookies", "cookie", "import", "导入", "凭据"].includes(key)) {
    return "cookies";
  }
  if (["bridge", "extension", "sync", "pairing", "扩展", "桥接", "配对"].includes(key)) {
    return "bridge";
  }
  if (["settings", "config", "params", "参数", "设置"].includes(key)) {
    return "settings";
  }
  return null;
}

/** 将 ISO 时间串格式化为易读中文时间。 */
export function formatDateTime(iso: string | null | undefined): string {
  if (!iso || typeof iso !== "string") {
    return "—";
  }
  const dt = new Date(iso);
  if (Number.isNaN(dt.getTime())) {
    return iso;
  }
  try {
    return dt.toLocaleString("zh-CN", {
      month: "2-digit",
      day: "2-digit",
      hour: "2-digit",
      minute: "2-digit",
      second: "2-digit",
      hour12: false,
    });
  } catch {
    return iso;
  }
}

/** 将剩余秒数格式化为 mm:ss 或 X 小时 X 分。 */
export function formatCountdown(seconds: number | null | undefined): string {
  if (typeof seconds !== "number" || !Number.isFinite(seconds) || seconds <= 0) {
    return "00:00";
  }
  const total = Math.ceil(seconds);
  const hrs = Math.floor(total / 3600);
  const mins = Math.floor((total % 3600) / 60);
  const secs = total % 60;
  const pad = (n: number): string => String(n).padStart(2, "0");
  if (hrs > 0) {
    return `${hrs}:${pad(mins)}:${pad(secs)}`;
  }
  return `${pad(mins)}:${pad(secs)}`;
}

/** 格式化文件大小。 */
export function formatBytes(bytes: number | null | undefined): string {
  if (typeof bytes !== "number" || !Number.isFinite(bytes) || bytes < 0) {
    return "—";
  }
  if (bytes < 1024) {
    return `${bytes} B`;
  }
  return `${(bytes / 1024).toFixed(1)} KiB`;
}

/** 从 cookies_local 提取统一摘要对象（兼容嵌套 summary 与扁平字段）。 */
export function extractLocalSummary(local: CookiesLocalStatus | null | undefined): CookieSummary {
  if (!local) {
    return {};
  }
  const s = local.summary ?? {};
  return {
    source: s.source,
    fingerprint: s.fingerprint ?? local.fingerprint ?? s.psid_sha256_prefix,
    session_fingerprint: s.session_fingerprint ?? local.session_fingerprint,
    has_1psid: s.has_1psid ?? local.has_1psid,
    has_1psidts: s.has_1psidts ?? local.has_1psidts,
    has_osid: s.has_osid ?? local.has_osid,
    has_secure_osid: s.has_secure_osid ?? local.has_secure_osid,
    cookie_count: s.cookie_count ?? local.cookie_count,
    google_cookie_names: s.google_cookie_names,
    gemini_cookie_names: s.gemini_cookie_names,
    cookie_names: s.cookie_names,
    psid_sha256_prefix: s.psid_sha256_prefix,
    psidts_sha256_prefix: s.psidts_sha256_prefix,
    osid_sha256_prefix: s.osid_sha256_prefix,
    secure_osid_sha256_prefix: s.secure_osid_sha256_prefix,
  };
}

/** 格式化最近错误信息。 */
export function formatLastError(
  raw: LastErrorInfo | string | null | undefined,
): { code: string; message: string; time: string } | null {
  if (!raw) {
    return null;
  }
  if (typeof raw === "string") {
    return { code: "ERROR", message: raw, time: "" };
  }
  const message = raw.message ?? raw.error ?? "";
  const code = raw.code ?? raw.error_code ?? "";
  const time = raw.timestamp ?? raw.at ?? raw.time ?? "";
  if (!message && !code) {
    return null;
  }
  return {
    code: code || "ERROR",
    message: message || "发生未知错误",
    time: time ? formatDateTime(time) : "",
  };
}

/** 格式化桥接关闭模式中文标签。 */
export function formatBridgeModeLabel(mode: string | null | undefined): string {
  switch (mode) {
    case "auto_10m":
      return "10 分钟后自动关闭（默认）";
    case "once":
      return "同步成功后立即关闭";
    case "manual":
      return "手动常驻（直到关闭或退出）";
    default:
      return mode || "auto_10m";
  }
}

/** 规范化桥接模式枚举。 */
export function normalizeBridgeMode(mode: string | null | undefined): BridgeMode {
  if (mode === "once" || mode === "manual" || mode === "auto_10m") {
    return mode;
  }
  return "auto_10m";
}

/** 格式化生效级别中文标签及 CSS 样式修饰类。 */
export function formatEffectTier(
  tier: string,
  customLabel?: string,
): { label: string; badgeClass: string } {
  switch (tier) {
    case "immediate":
      return {
        label: customLabel || "即时生效",
        badgeClass: "badge-success",
      };
    case "next_rebuild":
      return {
        label: customLabel || "下次重建客户端生效",
        badgeClass: "badge-info",
      };
    case "bridge_restart":
      return {
        label: customLabel || "通道重启生效",
        badgeClass: "badge-warning",
      };
    default:
      return {
        label: customLabel || tier,
        badgeClass: "badge-neutral",
      };
  }
}

/** 提取服务端下发的审计提示文本（附强健中文兜底）。 */
export function extractAuditNoticeText(
  notice: string | AuditNoticeObject | null | undefined,
): string {
  const fallback =
    "安全提示：手动粘贴导入会将 Cookie 文本经 MCP App 工具调用参数（tools/call）传输，宿主可能对工具参数进行审计或留存。强烈建议优先使用「从本机剪贴板安全导入」、「本地文件直读」或「配套浏览器扩展同步」（明文完全不经过面板与工具参数）。";
  if (!notice) {
    return fallback;
  }
  if (typeof notice === "string") {
    return notice.trim() || fallback;
  }
  const parts = [notice.summary, notice.message, notice.risk, notice.recommendation].filter(
    (s): s is string => typeof s === "string" && s.trim().length > 0,
  );
  return parts.length > 0 ? parts.join(" ") : fallback;
}

/** 格式化套餐等级（兼容纯字符串与 gemini-webapi 的 {id, label} 对象）。 */
export function formatTierLabel(tier: unknown): string {
  if (tier === null || tier === undefined) {
    return "";
  }
  if (typeof tier === "string") {
    return tier.trim();
  }
  if (typeof tier === "number" || typeof tier === "boolean") {
    return String(tier);
  }
  if (typeof tier === "object") {
    const obj = tier as Record<string, unknown>;
    if (typeof obj.label === "string" && obj.label.trim()) {
      return obj.label.trim();
    }
    if (typeof obj.name === "string" && obj.name.trim()) {
      return obj.name.trim();
    }
    if (obj.id !== undefined && obj.id !== null) {
      return String(obj.id);
    }
    return formatCompactValue(tier);
  }
  return String(tier);
}

/** 将未知对象安全格式化为脱敏简短展示串（用于上游额度/风控字典）。 */
export function formatCompactValue(value: unknown): string {
  if (value === null || value === undefined) {
    return "—";
  }
  if (typeof value === "boolean") {
    return value ? "是" : "否";
  }
  if (typeof value === "number" || typeof value === "string") {
    return String(value);
  }
  try {
    return JSON.stringify(value);
  } catch {
    return String(value);
  }
}
