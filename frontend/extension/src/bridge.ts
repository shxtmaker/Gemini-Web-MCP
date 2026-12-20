/**
 * 本机 MCP HTTP 桥接通信与配对串校验模块。
 *
 * 安全规范：
 * - 严格限制桥接地址仅允许 `http://127.0.0.1:<port>` 或 `http://localhost:<port>`；
 * - 仅发起 `GET /api/v1/health` 与 `POST /api/v1/cookies/sync`；
 * - 所有错误信息与返回对象均严格脱敏，绝不包含 Token 或 Cookie 明文。
 */

import type { BrowserFamily } from "./compat";
import type { NormalizedCookie } from "./cookies";

export interface PairingParseResult {
  ok: true;
  url: string;
  token: string;
  version: number;
}

export interface PairingParseError {
  ok: false;
  error: string;
}

export interface BridgeHealthResult {
  ok: boolean;
  status: number | null;
  kind: "ok" | "network" | "auth" | "locked" | "error";
  message: string;
  service?: string;
  version?: string;
  mode?: string;
  retryAfterSeconds?: number;
}

export interface BridgeSyncPayload {
  cookies: NormalizedCookie[];
  trigger: "manual" | "auto";
  session_fingerprint: string;
  previous_fingerprint: string | null;
  browser: BrowserFamily;
  store_id_hash: string | null;
  allow_partial: boolean;
}

export interface BridgeSyncResult {
  ok: boolean;
  saved: boolean;
  onlineVerified: boolean;
  verificationDeferred: boolean;
  status: number | null;
  kind: "ok" | "network" | "auth" | "locked" | "validation" | "error";
  message: string;
  onlineError?: string | null;
  warnings: string[];
  retryAfterSeconds?: number;
}

const HEALTH_TIMEOUT_MS = 6000;
const SYNC_TIMEOUT_MS = 35000;

/** 校验并规范化本机桥接 URL（仅允许本机环回地址 http://127.0.0.1 或 http://localhost）。 */
export function normalizeLocalBridgeUrl(rawUrl: string): { ok: true; url: string } | { ok: false; error: string } {
  const trimmed = rawUrl.trim();
  if (!trimmed) {
    return { ok: false, error: "桥接地址不能为空。" };
  }

  let parsed: URL;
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
    url: `http://${host}:${portNum}`,
  };
}

/** 解析 MCP 配置面板生成的配对 JSON 串：{"v":1,"url":"http://127.0.0.1:18971","token":"..."}。 */
export function parsePairingString(rawText: string): PairingParseResult | PairingParseError {
  const cleaned = rawText.replace(/^\uFEFF/, "").trim();
  if (!cleaned) {
    return { ok: false, error: "配对串内容为空。" };
  }

  let parsed: unknown;
  try {
    parsed = JSON.parse(cleaned);
  } catch {
    return { ok: false, error: "配对串不是合法的 JSON，请从 MCP 配置面板重新复制完整配对串。" };
  }

  if (!parsed || typeof parsed !== "object" || Array.isArray(parsed)) {
    return { ok: false, error: "配对串必须为 JSON 对象。" };
  }

  const record = parsed as Record<string, unknown>;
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
    version,
  };
}

/** 带超时的 fetch 封装，不泄漏敏感头（使用原生 AbortSignal.timeout，零 setTimeout）。 */
async function fetchWithTimeout(
  url: string,
  init: RequestInit,
  timeoutMs: number,
): Promise<Response> {
  return await fetch(url, {
    ...init,
    signal: AbortSignal.timeout(timeoutMs),
    cache: "no-store",
    credentials: "omit",
  });
}

/** 安全尝试解析 JSON 响应体。 */
async function readJsonSafe(resp: Response): Promise<Record<string, unknown> | null> {
  try {
    const data: unknown = await resp.json();
    if (data && typeof data === "object" && !Array.isArray(data)) {
      return data as Record<string, unknown>;
    }
  } catch {
    // 非 JSON 响应忽略
  }
  return null;
}

/** 提取服务端返回的脱敏错误文本。 */
function extractServerError(data: Record<string, unknown> | null, fallback: string): string {
  if (!data) {
    return fallback;
  }
  const candidate = data.error ?? data.detail ?? data.message;
  if (typeof candidate === "string" && candidate.trim().length > 0) {
    return candidate.trim().slice(0, 240);
  }
  return fallback;
}

/** 提取 429 Retry-After 秒数。 */
function parseRetryAfter(resp: Response, data: Record<string, unknown> | null): number | undefined {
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
  return undefined;
}

/** 测试本机 MCP 桥接通道连通性与 Token 鉴权状态（GET /api/v1/health）。 */
export async function checkBridgeHealth(
  bridgeUrl: string,
  bridgeToken: string,
): Promise<BridgeHealthResult> {
  const urlCheck = normalizeLocalBridgeUrl(bridgeUrl);
  if (!urlCheck.ok) {
    return { ok: false, status: null, kind: "error", message: urlCheck.error };
  }
  const token = bridgeToken.trim();
  if (!token) {
    return { ok: false, status: null, kind: "auth", message: "请先填写鉴权 Token 或粘贴配对串。" };
  }

  let resp: Response;
  try {
    resp = await fetchWithTimeout(
      `${urlCheck.url}/api/v1/health`,
      {
        method: "GET",
        headers: {
          Authorization: `Bearer ${token}`,
        },
      },
      HEALTH_TIMEOUT_MS,
    );
  } catch (err) {
    const isAbort =
      err instanceof DOMException && (err.name === "TimeoutError" || err.name === "AbortError");
    return {
      ok: false,
      status: null,
      kind: "network",
      message: isAbort
        ? "连接本机桥接超时，请确认 MCP 配置面板中的扩展同步通道已开启。"
        : "无法连接本机桥接（通道未开启、端口不匹配或尚未授予本机访问权限）。",
    };
  }

  const data = await readJsonSafe(resp);
  if (resp.ok && data?.ok === true) {
    return {
      ok: true,
      status: resp.status,
      kind: "ok",
      service: typeof data.service === "string" ? data.service : "gemini-web-mcp",
      version: typeof data.version === "string" ? data.version : undefined,
      mode: typeof data.mode === "string" ? data.mode : undefined,
      message: `连接成功（${typeof data.service === "string" ? data.service : "gemini-web-mcp"}${
        typeof data.version === "string" ? ` v${data.version}` : ""
      }，鉴权通过）`,
    };
  }

  if (resp.status === 429) {
    const retryAfter = parseRetryAfter(resp, data);
    return {
      ok: false,
      status: 429,
      kind: "locked",
      retryAfterSeconds: retryAfter,
      message: retryAfter
        ? `鉴权连续失败已触发锁定，请 ${retryAfter} 秒后重试。`
        : "鉴权连续失败已触发临时锁定，请稍后重试。",
    };
  }

  if (resp.status === 401 || resp.status === 403) {
    return {
      ok: false,
      status: resp.status,
      kind: "auth",
      message: extractServerError(data, "鉴权失败：Token 不匹配或请求来源被拒绝，请重新复制配对串。"),
    };
  }

  return {
    ok: false,
    status: resp.status,
    kind: "error",
    message: extractServerError(data, `桥接返回异常状态码 HTTP ${resp.status}。`),
  };
}

/** 向本机 MCP 桥接通道推送白名单 Cookie（POST /api/v1/cookies/sync）。 */
export async function pushCookiesToBridge(
  bridgeUrl: string,
  bridgeToken: string,
  payload: BridgeSyncPayload,
): Promise<BridgeSyncResult> {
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
      warnings: [],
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
      warnings: [],
    };
  }

  let resp: Response;
  try {
    resp = await fetchWithTimeout(
      `${urlCheck.url}/api/v1/cookies/sync`,
      {
        method: "POST",
        headers: {
          "Content-Type": "application/json",
          Authorization: `Bearer ${token}`,
        },
        body: JSON.stringify(payload),
      },
      SYNC_TIMEOUT_MS,
    );
  } catch (err) {
    const isAbort =
      err instanceof DOMException && (err.name === "TimeoutError" || err.name === "AbortError");
    return {
      ok: false,
      saved: false,
      onlineVerified: false,
      verificationDeferred: false,
      status: null,
      kind: "network",
      message: isAbort
        ? "同步请求超时，请检查本机 MCP 服务状态。"
        : "通道未开启或无法连接本机桥接。",
      warnings: [],
    };
  }

  const data = await readJsonSafe(resp);
  const warnings = Array.isArray(data?.warnings)
    ? data.warnings.filter((w): w is string => typeof w === "string")
    : [];

  if (resp.ok && data && (data.ok === true || data.saved === true)) {
    const saved = data.saved !== false;
    const onlineVerified = Boolean(data.online_verified);
    const verificationDeferred = Boolean(data.verification_deferred);
    const onlineError =
      typeof data.online_error === "string" && data.online_error.trim().length > 0
        ? data.online_error.trim()
        : null;

    let message = "已同步并在线校验通过";
    if (saved && verificationDeferred) {
      message = "已本地保存（MCP 正在处理任务，稍后自动校验）";
    } else if (saved && !onlineVerified) {
      message = onlineError
        ? `已本地保存，但在线校验未通过：${onlineError}`
        : "已本地保存，但在线校验未通过";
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
      warnings,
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
      message: retryAfter
        ? `鉴权失败次数过多，通道已锁定（约 ${retryAfter} 秒后重试）。`
        : "鉴权失败次数过多，通道已临时锁定。",
      warnings,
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
      warnings,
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
      warnings,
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
    warnings,
  };
}
