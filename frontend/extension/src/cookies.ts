/**
 * 精确 Cookie 读取与分域规范化模块（零 Content Script）。
 *
 * 使用 `cookies.getAll({ url: "https://gemini.google.com/app", storeId, partitionKey: {} })`
 * 精确获取当前存储区实际会发往 gemini.google.com/app 的 Cookie（兼容 CHIPS / Firefox
 * Total Cookie Protection 分区 Cookie 与 Firefox First-Party Isolation），
 * 天然排除 accounts.google.com 等他域同名 OSID，并拦截无关第三方 topLevelSite 分区 Cookie。
 */

import { detectBrowser, getExtApi } from "./compat";
import { computeSessionFingerprint } from "./fingerprint";

export const GEMINI_APP_URL = "https://gemini.google.com/app";

/** host-only Cookie（严格绑定 gemini.google.com，避免发往 accounts.google.com）。 */
export const GEMINI_HOST_ONLY_COOKIES: ReadonlySet<string> = new Set([
  "OSID",
  "__Secure-OSID",
]);

/** 与 Python 端 ALLOWED_GOOGLE_COOKIE_NAMES 完全一致的 19 项白名单。 */
export const ALLOWED_GOOGLE_COOKIE_NAMES: ReadonlySet<string> = new Set([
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
  "SOCS",
]);

/** 仅响应这 3 项会话核心 Cookie 变更；刻意忽略 __Secure-1PSIDTS / SIDCC 日常轮换。 */
export const FINGERPRINT_COOKIE_NAMES: ReadonlySet<string> = new Set([
  "__Secure-1PSID",
  "OSID",
  "__Secure-OSID",
]);

export interface CookiePartitionKey {
  topLevelSite?: string;
  hasCrossSiteAncestor?: boolean;
}

/** 兼容 Chromium CHIPS（partitionKey）与 Firefox FPI（firstPartyDomain）的扩展 Cookie 结构。 */
export type ExtendedBrowserCookie = Omit<chrome.cookies.Cookie, "partitionKey"> & {
  partitionKey?: CookiePartitionKey | null;
  firstPartyDomain?: string;
};

type ExtendedGetAllDetails = Omit<chrome.cookies.GetAllDetails, "partitionKey"> & {
  partitionKey?: CookiePartitionKey;
  firstPartyDomain?: string | null;
};

export interface NormalizedCookie {
  name: string;
  value: string;
  domain: string;
  path: string;
  secure: boolean;
  expires?: number;
}

export interface CookieCompleteness {
  cookieCount: number;
  has1psid: boolean;
  hasOsid: boolean;
  hasSecureOsid: boolean;
  hasAnyOsid: boolean;
  has1psidts: boolean;
  has1psidcc: boolean;
  cookieNames: string[];
}

export interface GeminiCookieSnapshot {
  storeId: string | null;
  cookies: NormalizedCookie[];
  completeness: CookieCompleteness;
  sessionFingerprint: string | null;
}

/** 校验域是否归属 google.com 作用域。 */
function isGoogleDomain(rawDomain: string): boolean {
  const domain = rawDomain.trim().toLowerCase();
  return domain === ".google.com" || domain === "google.com" || domain.endsWith(".google.com");
}

/** 校验域是否精确对应 gemini.google.com（排除 accounts.google.com 等他域）。 */
function isGeminiHostDomain(rawDomain: string): boolean {
  return rawDomain.trim().replace(/^\./, "").toLowerCase() === "gemini.google.com";
}

/** 判断 Cookie 是否为未分区状态（无 partitionKey 或无 topLevelSite）。 */
function isUnpartitionedCookie(cookie: ExtendedBrowserCookie): boolean {
  const site = cookie.partitionKey?.topLevelSite;
  return typeof site !== "string" || site.trim().length === 0;
}

/**
 * 校验分区键 topLevelSite 安全性：
 * - 允许未分区 Cookie；
 * - 允许 topLevelSite 为 https://google.com 或 https://*.google.com 的分区 Cookie；
 * - 严禁接收挂在无关第三方站点（如 https://example.com）下的分区 Cookie。
 */
export function isAllowedPartitionKey(partitionKey: CookiePartitionKey | null | undefined): boolean {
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

/** 判断 Cookie 的 firstPartyDomain 是否为空（标准非 FPI 隔离态）。 */
function isEmptyFirstPartyDomain(cookie: ExtendedBrowserCookie): boolean {
  return typeof cookie.firstPartyDomain !== "string" || cookie.firstPartyDomain.trim().length === 0;
}

/**
 * 校验 Firefox firstPartyDomain 安全性：
 * - 仅允许空字符串或 google.com / *.google.com，拒绝无关第三方域。
 */
export function isAllowedFirstPartyDomain(firstPartyDomain: string | undefined): boolean {
  if (typeof firstPartyDomain !== "string" || firstPartyDomain.trim().length === 0) {
    return true;
  }
  const normalized = firstPartyDomain.trim().replace(/^\./, "").toLowerCase();
  return normalized === "google.com" || normalized.endsWith(".google.com");
}

/** 判断 cookies.onChanged 事件是否属于会话指纹相关的有效变更。 */
export function isFingerprintCookieChange(changeInfo: chrome.cookies.CookieChangeInfo): boolean {
  // 浏览器更新 Cookie 时会先发出 removed=true & cause="overwrite"，直接忽略减少抖动
  if (changeInfo.removed && changeInfo.cause === "overwrite") {
    return false;
  }

  const extCookie = changeInfo.cookie as ExtendedBrowserCookie;
  const { name, domain } = extCookie;
  if (!FINGERPRINT_COOKIE_NAMES.has(name)) {
    return false;
  }

  if (
    !isAllowedPartitionKey(extCookie.partitionKey) ||
    !isAllowedFirstPartyDomain(extCookie.firstPartyDomain)
  ) {
    return false;
  }

  if (GEMINI_HOST_ONLY_COOKIES.has(name)) {
    return isGeminiHostDomain(domain);
  }
  return isGoogleDomain(domain);
}

/**
 * 为候选同名 Cookie 计算优先级（严格保证高优先级覆盖低优先级）：
 * 未分区 (+32) > 空 firstPartyDomain (+16) > 精确域名 (+8) > hostOnly (+4) > path "/" (+2) > secure (+1)。
 */
function scoreCandidate(cookie: ExtendedBrowserCookie, isHostOnlyName: boolean): number {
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

/** 将浏览器原始 Cookie 列表过滤并规范化为标准分域白名单列表。 */
export function normalizeBrowserCookies(
  rawCookies: readonly ExtendedBrowserCookie[],
): NormalizedCookie[] {
  const chosen = new Map<string, { score: number; entry: NormalizedCookie }>();

  for (const cookie of rawCookies) {
    const name = cookie.name.trim();
    const value = cookie.value.trim();
    if (!name || !value || !ALLOWED_GOOGLE_COOKIE_NAMES.has(name)) {
      continue;
    }
    if (!isGoogleDomain(cookie.domain)) {
      continue;
    }
    if (
      !isAllowedPartitionKey(cookie.partitionKey) ||
      !isAllowedFirstPartyDomain(cookie.firstPartyDomain)
    ) {
      continue;
    }

    const isHostOnlyName = GEMINI_HOST_ONLY_COOKIES.has(name);
    if (isHostOnlyName && !isGeminiHostDomain(cookie.domain)) {
      continue;
    }

    const entry: NormalizedCookie = {
      name,
      value,
      domain: isHostOnlyName ? "gemini.google.com" : ".google.com",
      path: cookie.path || "/",
      secure: Boolean(cookie.secure),
    };

    if (
      typeof cookie.expirationDate === "number" &&
      Number.isFinite(cookie.expirationDate) &&
      cookie.expirationDate > 0
    ) {
      entry.expires = Math.floor(cookie.expirationDate);
    }

    const score = scoreCandidate(cookie, isHostOnlyName);
    const prev = chosen.get(name);
    // 严格大于才替换，确保先入为主（主查询优先于兜底查询）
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

/**
 * 兼容降级调用 cookies.getAll：
 * - 优先携带 `partitionKey: {}`（返回未分区 + CHIPS/TCP 分区 Cookie）；
 * - Firefox 下同时携带 `firstPartyDomain: null`（兼容 First-Party Isolation）；
 * - 若目标浏览器版本不识别某扩展属性，自动按顺序降级重试，绝不中断读取。
 */
async function queryCookiesSafe(
  baseDetails: ExtendedGetAllDetails,
  isFirefox: boolean,
): Promise<ExtendedBrowserCookie[]> {
  const api = getExtApi();
  const candidates: ExtendedGetAllDetails[] = [];

  if (isFirefox) {
    candidates.push({ ...baseDetails, partitionKey: {}, firstPartyDomain: null });
    candidates.push({ ...baseDetails, partitionKey: {} });
    candidates.push({ ...baseDetails, firstPartyDomain: null });
    candidates.push({ ...baseDetails });
  } else {
    candidates.push({ ...baseDetails, partitionKey: {} });
    candidates.push({ ...baseDetails });
  }

  let lastError: unknown = null;
  for (const query of candidates) {
    try {
      const result = await api.cookies.getAll(query as chrome.cookies.GetAllDetails);
      return result as ExtendedBrowserCookie[];
    } catch (err) {
      lastError = err;
    }
  }

  if (lastError instanceof Error) {
    throw lastError;
  }
  return [];
}

/** 判断兜底查询返回的 Cookie 路径是否会随请求发往 gemini.google.com/app。 */
function matchesGeminiAppPath(cookiePath: string | undefined): boolean {
  const pathVal = cookiePath || "/";
  return pathVal === "/" || pathVal === "/app" || pathVal.startsWith("/app/");
}

/** 读取指定存储区当前会发往 gemini.google.com/app 的白名单 Cookie 快照（纯内存，不落盘）。 */
export async function readGeminiCookies(storeId: string | null): Promise<GeminiCookieSnapshot> {
  const isFirefox = detectBrowser() === "firefox";

  // 1. 主查询：精确面向 https://gemini.google.com/app（含 partitionKey: {} 与 Firefox FPI 支持）
  const primaryDetails: ExtendedGetAllDetails = { url: GEMINI_APP_URL };
  if (storeId) {
    primaryDetails.storeId = storeId;
  }
  const primaryRaw = await queryCookiesSafe(primaryDetails, isFirefox);
  let cookies = normalizeBrowserCookies(primaryRaw);

  // 2. 受限兜底查询：若主查询仍缺 __Secure-1PSIDTS 或 __Secure-3PSIDTS，
  //    补充查询 domain="google.com"（仅合并 .google.com / google.com 且非 host-only 的白名单项）
  const primaryNames = new Set(cookies.map((c) => c.name));
  if (!primaryNames.has("__Secure-1PSIDTS") || !primaryNames.has("__Secure-3PSIDTS")) {
    const fallbackDetails: ExtendedGetAllDetails = { domain: "google.com" };
    if (storeId) {
      fallbackDetails.storeId = storeId;
    }
    const fallbackRaw = await queryCookiesSafe(fallbackDetails, isFirefox);
    const safeFallback = fallbackRaw.filter((cookie) => {
      const name = cookie.name.trim();
      if (!name || !ALLOWED_GOOGLE_COOKIE_NAMES.has(name)) {
        return false;
      }
      // 严禁兜底引入 host-only Cookie（绝不混入 accounts.google.com 的 OSID / __Secure-OSID）
      if (GEMINI_HOST_ONLY_COOKIES.has(name)) {
        return false;
      }
      // 仅补充主查询缺失项，避免覆盖精确 URL 命中的 Cookie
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
      cookieNames: cookies.map((c) => c.name),
    },
    sessionFingerprint,
  };
}

/** 序列化为标准分域 JSON 字符串（仅在用户主动复制或导出时内存生成）。 */
export function formatCookiesExportJson(cookies: readonly NormalizedCookie[]): string {
  return `${JSON.stringify(cookies, null, 2)}\n`;
}
