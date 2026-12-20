/**
 * 会话指纹与安全哈希工具（与 Python 端 `cookie_io.compute_session_fingerprint` 字节级一致）。
 *
 * 算法：
 *   SHA-256(f"{psid}\n{osid}\n{secure_osid}".encode("utf-8")).hexdigest()[:16]
 *
 * 注意：
 * - 若缺少 `__Secure-1PSID` 返回 null；
 * - 刻意排除 `__Secure-1PSIDTS`、`SIDCC` 等高频轮换项，避免与 MCP 端 auto_refresh 互相覆盖。
 */

export interface CookieNameValue {
  name: string;
  value: string;
}

/** 计算字符串 UTF-8 编码后的 SHA-256 小写十六进制前缀。 */
export async function sha256HexPrefix(input: string, length = 16): Promise<string> {
  const encoded = new TextEncoder().encode(input);
  const digest = await crypto.subtle.digest("SHA-256", encoded);
  const bytes = new Uint8Array(digest);
  let hex = "";
  for (let i = 0; i < bytes.length; i += 1) {
    hex += bytes[i].toString(16).padStart(2, "0");
  }
  return hex.slice(0, length);
}

/** 计算 Gemini 会话指纹（16 位小写十六进制；缺 __Secure-1PSID 时返回 null）。 */
export async function computeSessionFingerprint(
  cookies: readonly CookieNameValue[],
): Promise<string | null> {
  const byName = new Map<string, string>();
  for (const item of cookies) {
    if (item.name && item.value) {
      byName.set(item.name, item.value.trim());
    }
  }

  const psid = byName.get("__Secure-1PSID") ?? "";
  if (!psid) {
    return null;
  }

  const osid = byName.get("OSID") ?? "";
  const secureOsid = byName.get("__Secure-OSID") ?? "";
  const payload = `${psid}\n${osid}\n${secureOsid}`;
  return sha256HexPrefix(payload, 16);
}

/** 计算 cookieStoreId 的脱敏 16 位 SHA-256 前缀（供推送审计，不暴露原始 storeId）。 */
export async function computeStoreIdHash(storeId: string | null): Promise<string | null> {
  if (!storeId) {
    return null;
  }
  return sha256HexPrefix(storeId, 16);
}
