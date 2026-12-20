"""副账号 Cookie 加载、作用域隔离与客户端注入模块（方案 A）。

设计要点（继承阶段 0 实测结论）：
1. 严格仅从显式配置的专用浏览器 Profile（`GEMINI_WEB_PROFILE`）或受限文件
   `~/.config/gemini-web-mcp/cookies.json` 加载副账号凭据，绝不扫描本机默认浏览器。
2. 强制保留 `OSID` / `__Secure-OSID` 的 host-only 隔离（`domain="gemini.google.com"`），
   防止发往 `accounts.google.com/RotateCookies` 或被其它子域同名 Cookie 污染。
3. 支持 `cookies.json` 全部 3 种格式：`cookie_header` 字典、扁平键值字典、Cookie-Editor 列表；
   检测 Chrome DevTools `…`（U+2026）截断符并直接报错 `AUTH_EXPIRED`。
4. 重写 `CookieBundle.__repr__` / `__str__`，确保任何打印或异常格式化都绝不泄露明文。
"""

from __future__ import annotations

import json
import logging
import os
import sys
import warnings
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field, model_validator

from gemini_web_mcp.config import (
    ErrorCode,
    GeminiWebMCPError,
    SecretRedactor,
    Settings,
    sha256_prefix,
)

# 屏蔽 browser_cookie3 在 Windows 上间接引入 wmi.py 时于 Python 3.12+ 产生的无关 SyntaxWarning
warnings.filterwarnings("ignore", category=SyntaxWarning, module=r"^wmi$")

logger = logging.getLogger(__name__)

# host-only Cookie（须严格绑定至 gemini.google.com）
GEMINI_HOST_ONLY_COOKIES: frozenset[str] = frozenset({"OSID", "__Secure-OSID"})

# 允许加载与注入的 Google / Gemini 认证与会话 Cookie 白名单（与 scripts/import_cookies.py、verify_phase0.py 一致）
ALLOWED_GOOGLE_COOKIE_NAMES: frozenset[str] = frozenset(
    {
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
    }
)

# 兼容扁平 JSON 字典中的常见别名键
_KEY_ALIASES: dict[str, str] = {
    "secure_1psid": "__Secure-1PSID",
    "SECURE_1PSID": "__Secure-1PSID",
    "secure_1psidts": "__Secure-1PSIDTS",
    "SECURE_1PSIDTS": "__Secure-1PSIDTS",
    "secure_osid": "__Secure-OSID",
    "SECURE_OSID": "__Secure-OSID",
    "osid": "OSID",
    "secure_1psidcc": "__Secure-1PSIDCC",
    "SECURE_1PSIDCC": "__Secure-1PSIDCC",
}


class CookieBundle(BaseModel):
    """专用副账号 Cookie 封装（按 `.google.com` 与 `gemini.google.com` 严格分域隔离）。"""

    source: str
    google_cookies: dict[str, str] = Field(default_factory=dict)
    gemini_cookies: dict[str, str] = Field(default_factory=dict)
    secure_1psid: str
    secure_1psidts: str | None = None
    fingerprint: str = ""
    has_osid: bool = False

    @model_validator(mode="after")
    def _normalize_invariants(self) -> "CookieBundle":
        # 强制隔离 host-only Cookie，绝不允许 OSID/__Secure-OSID 留在 .google.com
        for host_only in GEMINI_HOST_ONLY_COOKIES:
            if host_only in self.google_cookies:
                val = self.google_cookies.pop(host_only)
                if val and host_only not in self.gemini_cookies:
                    self.gemini_cookies[host_only] = val

        # 确保主认证键存在于 google_cookies 中
        if self.secure_1psid:
            self.google_cookies.setdefault("__Secure-1PSID", self.secure_1psid)
        if self.secure_1psidts:
            self.google_cookies.setdefault("__Secure-1PSIDTS", self.secure_1psidts)

        if not self.fingerprint and self.secure_1psid:
            self.fingerprint = sha256_prefix(self.secure_1psid, 8)

        self.has_osid = bool(
            self.gemini_cookies.get("OSID") or self.gemini_cookies.get("__Secure-OSID")
        )
        return self

    def to_cookie_entries(self) -> list[tuple[str, str, str]]:
        """展开为 `(name, value, domain)` 三元组列表，保持 `.google.com` 与 `gemini.google.com` 域隔离。"""
        entries: list[tuple[str, str, str]] = []
        for name in sorted(self.google_cookies.keys()):
            value = self.google_cookies[name]
            if name and value:
                entries.append((name, value, ".google.com"))
        for name in sorted(self.gemini_cookies.keys()):
            value = self.gemini_cookies[name]
            if name and value:
                entries.append((name, value, "gemini.google.com"))
        return entries

    def register_secrets(self, redactor: SecretRedactor) -> None:
        """将当前凭据集合中的全部敏感值注册到脱敏器。"""
        redactor.register(self.secure_1psid)
        redactor.register(self.secure_1psidts)
        for val in self.google_cookies.values():
            redactor.register(val)
        for val in self.gemini_cookies.values():
            redactor.register(val)

    def summary(self) -> dict[str, Any]:
        """返回完全脱敏的诊断摘要字典（零 Cookie 明文）。"""
        osid_val = self.gemini_cookies.get("OSID")
        secure_osid_val = self.gemini_cookies.get("__Secure-OSID")
        return {
            "source": self.source,
            "fingerprint": self.fingerprint,
            "has_1psid": bool(self.secure_1psid),
            "has_1psidts": bool(self.secure_1psidts),
            "has_osid": self.has_osid,
            "has_secure_osid": bool(secure_osid_val),
            "cookie_count": len(self.google_cookies) + len(self.gemini_cookies),
            "google_cookie_names": sorted(self.google_cookies.keys()),
            "gemini_cookie_names": sorted(self.gemini_cookies.keys()),
            "psid_sha256_prefix": self.fingerprint,
            "psidts_sha256_prefix": sha256_prefix(self.secure_1psidts) if self.secure_1psidts else None,
            "osid_sha256_prefix": sha256_prefix(osid_val) if osid_val else None,
            "secure_osid_sha256_prefix": sha256_prefix(secure_osid_val) if secure_osid_val else None,
        }

    def __repr__(self) -> str:
        """安全字符串表示，确保打印或日志格式化绝不泄露 Cookie 明文。"""
        return (
            f"CookieBundle(source={self.source!r}, fingerprint={self.fingerprint!r}, "
            f"has_1psidts={bool(self.secure_1psidts)}, has_osid={self.has_osid}, "
            f"google_count={len(self.google_cookies)}, gemini_count={len(self.gemini_cookies)})"
        )

    def __str__(self) -> str:
        return self.__repr__()


# -----------------------------
# 浏览器显式 Profile 定位（绝不扫描默认浏览器）
# -----------------------------


@dataclass(frozen=True)
class _ChromiumSpec:
    name: str
    user_data_dir: Path
    bc3_fn_name: str


def _chromium_browser_specs() -> list[_ChromiumSpec]:
    """返回各平台常见 Chromium 系浏览器的 User Data 根目录。"""
    if sys.platform == "win32":
        local_app = Path(os.environ.get("LOCALAPPDATA", ""))
        raw = [
            ("chrome", local_app / "Google" / "Chrome" / "User Data", "chrome"),
            ("edge", local_app / "Microsoft" / "Edge" / "User Data", "edge"),
            ("brave", local_app / "BraveSoftware" / "Brave-Browser" / "User Data", "brave"),
            ("chromium", local_app / "Chromium" / "User Data", "chromium"),
        ]
    elif sys.platform.startswith("linux"):
        home = Path.home()
        raw = [
            ("chrome", home / ".config" / "google-chrome", "chrome"),
            ("chromium", home / ".config" / "chromium", "chromium"),
            ("edge", home / ".config" / "microsoft-edge", "edge"),
            ("brave", home / ".config" / "BraveSoftware" / "Brave-Browser", "brave"),
        ]
    else:
        home = Path.home()
        raw = [
            ("chrome", home / "Library" / "Application Support" / "Google" / "Chrome", "chrome"),
            ("edge", home / "Library" / "Application Support" / "Microsoft Edge", "edge"),
            ("brave", home / "Library" / "Application Support" / "BraveSoftware" / "Brave-Browser", "brave"),
            ("chromium", home / "Library" / "Application Support" / "Chromium", "chromium"),
        ]
    return [_ChromiumSpec(name=n, user_data_dir=d, bc3_fn_name=fn) for n, d, fn in raw]


def _firefox_profile_roots() -> list[Path]:
    """返回各平台 Firefox Profiles 根目录列表。"""
    if sys.platform == "win32":
        appdata = Path(os.environ.get("APPDATA", ""))
        return [appdata / "Mozilla" / "Firefox" / "Profiles"]
    if sys.platform.startswith("linux"):
        home = Path.home()
        return [
            home / ".mozilla" / "firefox",
            home / "snap" / "firefox" / "common" / ".mozilla" / "firefox",
        ]
    return [Path.home() / "Library" / "Application Support" / "Firefox" / "Profiles"]


def _resolve_firefox_cookie_db(profile_name: str) -> Path:
    """仅定位用户显式指定的单个 Firefox Profile 的 `cookies.sqlite`。"""
    # 允许直接传入显式目录或 sqlite 文件路径
    direct = Path(profile_name).expanduser()
    if direct.is_file() and direct.name == "cookies.sqlite":
        return direct
    if direct.is_dir() and (direct / "cookies.sqlite").is_file():
        return direct / "cookies.sqlite"

    suffix_matches: list[Path] = []
    for root in _firefox_profile_roots():
        if not root.is_dir():
            continue
        exact_db = root / profile_name / "cookies.sqlite"
        if exact_db.is_file():
            return exact_db
        # 兼容 Firefox `<random>.<profile_name>` 命名约定（如 `abcd1234.secondary`）
        for child in sorted(root.iterdir()):
            if child.is_dir() and child.name.endswith(f".{profile_name}"):
                cand = child / "cookies.sqlite"
                if cand.is_file():
                    suffix_matches.append(cand)

    if len(suffix_matches) == 1:
        return suffix_matches[0]
    if len(suffix_matches) > 1:
        raise ValueError(
            f"匹配到多个名为 `{profile_name}` 的 Firefox Profile，请改用完整目录名以避免歧义。"
        )
    raise FileNotFoundError(f"未找到指定的 Firefox Profile：`{profile_name}`。")


def _resolve_chromium_cookie_db(
    browser_name: str, profile_name: str
) -> tuple[str, Path, Path | None]:
    """仅定位用户显式指定的单个 Chromium Profile 的 Cookies SQLite 与 Local State。"""
    spec = next((s for s in _chromium_browser_specs() if s.name == browser_name), None)
    if spec is None:
        raise ValueError(
            f"不支持的浏览器类型 `{browser_name}`（仅支持 firefox、chrome、chromium、edge、brave）。"
        )

    # 支持直接传入绝对路径或 User Data 下的相对 Profile 目录名
    direct = Path(profile_name).expanduser()
    if direct.is_file():
        ls = direct.parent.parent / "Local State"
        return spec.bc3_fn_name, direct, ls if ls.is_file() else None

    if direct.is_dir():
        for rel in (Path("Network") / "Cookies", Path("Cookies")):
            cand = direct / rel
            if cand.is_file():
                ls = direct.parent / "Local State"
                return spec.bc3_fn_name, cand, ls if ls.is_file() else None

    if not spec.user_data_dir.is_dir():
        raise FileNotFoundError(f"未找到浏览器 `{browser_name}` 的数据目录。")

    profile_dir = spec.user_data_dir / profile_name
    for rel in (Path("Network") / "Cookies", Path("Cookies")):
        cand = profile_dir / rel
        if cand.is_file():
            ls = spec.user_data_dir / "Local State"
            return spec.bc3_fn_name, cand, ls if ls.is_file() else None

    raise FileNotFoundError(
        f"在 `{browser_name}` Profile `{profile_name}` 中未找到 Cookies 数据库。"
    )


def _is_google_domain(domain: str) -> bool:
    return domain in (".google.com", "google.com") or domain.endswith(".google.com")


def _extract_bundle_from_cookiejar(jar: Any, source: str) -> CookieBundle:
    """从 browser-cookie3 返回的 CookieJar 中提取未过期的白名单 Cookie 并严格分域。"""
    google_exact: dict[str, str] = {}
    google_fallback: dict[str, str] = {}
    gemini_cookies: dict[str, str] = {}

    for cookie in jar:
        # 严格过滤已过期 Cookie
        is_expired_fn = getattr(cookie, "is_expired", None)
        if callable(is_expired_fn) and is_expired_fn():
            continue

        raw_name = (getattr(cookie, "name", "") or "").strip()
        value = (getattr(cookie, "value", "") or "").strip()
        domain = (getattr(cookie, "domain", "") or "").strip().lower()
        if not raw_name or not value or raw_name not in ALLOWED_GOOGLE_COOKIE_NAMES:
            continue
        if not _is_google_domain(domain):
            continue

        if raw_name in GEMINI_HOST_ONLY_COOKIES:
            # 仅接受 gemini.google.com 的 OSID / __Secure-OSID
            if domain.lstrip(".") == "gemini.google.com":
                gemini_cookies[raw_name] = value
            continue

        if domain == ".google.com":
            google_exact[raw_name] = value
        else:
            google_fallback[raw_name] = value

    google_cookies: dict[str, str] = dict(google_fallback)
    google_cookies.update(google_exact)

    psid = google_cookies.get("__Secure-1PSID")
    psidts = google_cookies.get("__Secure-1PSIDTS")
    if not psid:
        raise ValueError(
            f"从浏览器 Profile `{source}` 未读取到未过期的 `__Secure-1PSID`。"
        )

    return CookieBundle(
        source=source,
        google_cookies=google_cookies,
        gemini_cookies=gemini_cookies,
        secure_1psid=psid,
        secure_1psidts=psidts,
        fingerprint=sha256_prefix(psid, 8),
        has_osid=bool(gemini_cookies.get("OSID") or gemini_cookies.get("__Secure-OSID")),
    )


def _load_from_explicit_browser_profile(profile_spec: str) -> CookieBundle:
    """仅从显式 `<browser>:<profile>` 读取专用副账号 Cookie（绝不扫描默认浏览器）。"""
    if ":" not in profile_spec:
        raise ValueError(
            "GEMINI_WEB_PROFILE 格式须为 `<browser>:<profile>`（例如 `firefox:secondary` 或 `chrome:Profile 2`）。"
        )
    browser_name, profile_name = profile_spec.split(":", 1)
    browser_name = browser_name.strip().lower()
    profile_name = profile_name.strip()
    if not browser_name or not profile_name:
        raise ValueError("GEMINI_WEB_PROFILE 浏览器名或 Profile 名不能为空。")

    import browser_cookie3 as bc3

    if browser_name == "firefox":
        cookie_db = _resolve_firefox_cookie_db(profile_name)
        jar = bc3.firefox(cookie_file=str(cookie_db), domain_name="google.com")
    else:
        bc3_fn_name, cookie_db, local_state = _resolve_chromium_cookie_db(
            browser_name, profile_name
        )
        fn = getattr(bc3, bc3_fn_name)
        kwargs: dict[str, Any] = {
            "cookie_file": str(cookie_db),
            "domain_name": "google.com",
        }
        if local_state is not None:
            kwargs["key_file"] = str(local_state)
        jar = fn(**kwargs)

    try:
        return _extract_bundle_from_cookiejar(jar, source=f"profile:{browser_name}:{profile_name}")
    finally:
        del jar


# -----------------------------
# cookies.json 多格式解析（3 种格式）
# -----------------------------


def _validate_cookie_value(name: str, value: str) -> None:
    """校验白名单 Cookie 值，拒绝省略号截断符（…）与非法控制/非 ASCII 字符。"""
    if "\u2026" in value:
        raise GeminiWebMCPError(
            ErrorCode.AUTH_EXPIRED,
            f"Cookie 字段 `{name}` 包含省略号截断符（…，通常由 Chrome DevTools 折叠视图截断导致），"
            "请使用 scripts/import_cookies.py 重新导入完整 Cookie。",
        )
    if any(ord(ch) < 0x20 or ord(ch) > 0x7E for ch in value):
        raise GeminiWebMCPError(
            ErrorCode.AUTH_EXPIRED,
            f"Cookie 字段 `{name}` 包含非法控制字符或非 ASCII 字符，疑似复制损坏，请重新导入 Cookie。",
        )


def _assign_cookie_by_domain(
    name: str,
    value: str,
    google_cookies: dict[str, str],
    gemini_cookies: dict[str, str],
) -> None:
    """按 host-only 规则将白名单 Cookie 分别归入 gemini_cookies 或 google_cookies。"""
    if name in GEMINI_HOST_ONLY_COOKIES:
        gemini_cookies[name] = value
    else:
        google_cookies[name] = value


def _parse_cookie_header_into(
    header_str: str,
    google_cookies: dict[str, str],
    gemini_cookies: dict[str, str],
) -> None:
    """解析 `cookie_header` 请求头字符串，先白名单过滤再校验值合法性。"""
    if "\u2026" in header_str:
        raise GeminiWebMCPError(
            ErrorCode.AUTH_EXPIRED,
            "检测到 `cookie_header` 包含省略号截断符（…），请改用 DevTools Copy as cURL (bash) "
            "并通过 scripts/import_cookies.py 重新导入。",
        )
    cleaned = header_str.strip()
    if cleaned.lower().startswith("cookie:"):
        cleaned = cleaned.split(":", 1)[1].strip()

    for segment in cleaned.split(";"):
        segment = segment.strip()
        if "=" not in segment:
            continue
        raw_name, raw_val = segment.split("=", 1)
        name = _KEY_ALIASES.get(raw_name.strip(), raw_name.strip())
        value = raw_val.strip()
        if not name or not value or name not in ALLOWED_GOOGLE_COOKIE_NAMES:
            continue
        _validate_cookie_value(name, value)
        _assign_cookie_by_domain(name, value, google_cookies, gemini_cookies)


def _load_from_cookies_file(path: Path) -> CookieBundle:
    """从 `cookies.json` 加载副账号凭据，兼容 cookie_header、扁平字典与 Cookie-Editor 列表 3 种格式。"""
    target = Path(path).expanduser()
    if not target.is_file():
        raise GeminiWebMCPError(
            ErrorCode.AUTH_EXPIRED,
            f"未找到副账号 Cookie 文件（{target}），请先运行 scripts/import_cookies.py 导入专用副账号 Cookie。",
            details={"cookies_file": str(target)},
        )

    try:
        raw_text = target.read_text(encoding="utf-8-sig")
    except OSError as exc:
        raise GeminiWebMCPError(
            ErrorCode.AUTH_EXPIRED,
            f"无法读取 Cookie 文件（{target}）：{exc}",
            details={"cookies_file": str(target)},
        ) from None

    if "\u2026" in raw_text:
        raise GeminiWebMCPError(
            ErrorCode.AUTH_EXPIRED,
            "检测到 Cookie 文件包含省略号截断符（…，通常由 Chrome DevTools 折叠视图截断导致），"
            "请运行 scripts/import_cookies.py 重新导入完整 Cookie。",
            details={"cookies_file": str(target)},
        )

    try:
        raw_data = json.loads(raw_text)
    except json.JSONDecodeError as exc:
        raise GeminiWebMCPError(
            ErrorCode.AUTH_EXPIRED,
            f"Cookie 文件不是合法 JSON（位置 {exc.pos}），请运行 scripts/import_cookies.py 重新导入。",
            details={"cookies_file": str(target)},
        ) from None

    google_cookies: dict[str, str] = {}
    gemini_cookies: dict[str, str] = {}
    source_tag = f"file:{target.name}"

    if isinstance(raw_data, dict):
        # 格式 1：`{"cookie_header": "..."}`（支持同时附带扁平字段覆盖）
        header_val = raw_data.get("cookie_header") or raw_data.get("cookie") or raw_data.get("Cookie")
        if isinstance(header_val, str) and header_val.strip():
            _parse_cookie_header_into(header_val, google_cookies, gemini_cookies)

        # 格式 2：扁平字典 `{"__Secure-1PSID": "...", "OSID": "...", ...}`（支持别名）
        for raw_k, raw_v in raw_data.items():
            if raw_k in ("cookie_header", "cookie", "Cookie"):
                continue
            if not isinstance(raw_v, str) or not raw_v.strip():
                continue
            name = _KEY_ALIASES.get(raw_k.strip(), raw_k.strip())
            if name not in ALLOWED_GOOGLE_COOKIE_NAMES:
                continue
            value = raw_v.strip()
            _validate_cookie_value(name, value)
            _assign_cookie_by_domain(name, value, google_cookies, gemini_cookies)

    elif isinstance(raw_data, list):
        # 格式 3：Cookie-Editor / import_cookies.py 输出的 Cookie 列表
        google_exact: dict[str, str] = {}
        google_fallback: dict[str, str] = {}

        for item in raw_data:
            if not isinstance(item, dict):
                continue
            raw_name = str(item.get("name", "")).strip()
            name = _KEY_ALIASES.get(raw_name, raw_name)
            value = str(item.get("value", "")).strip()
            domain = str(item.get("domain", "")).strip().lower()
            if not name or not value or name not in ALLOWED_GOOGLE_COOKIE_NAMES:
                continue
            _validate_cookie_value(name, value)

            if not domain:
                domain = "gemini.google.com" if name in GEMINI_HOST_ONLY_COOKIES else ".google.com"

            if not _is_google_domain(domain):
                continue

            if name in GEMINI_HOST_ONLY_COOKIES:
                # 仅接受绑定至 gemini.google.com 的 OSID / __Secure-OSID
                if domain.lstrip(".") == "gemini.google.com":
                    gemini_cookies[name] = value
                continue

            if domain == ".google.com":
                google_exact[name] = value
            else:
                google_fallback[name] = value

        google_cookies.update(google_fallback)
        google_cookies.update(google_exact)
    else:
        raise GeminiWebMCPError(
            ErrorCode.AUTH_EXPIRED,
            "Cookie 文件顶层结构不支持（仅支持 JSON 对象字典或 Cookie 列表），请重新导入。",
            details={"cookies_file": str(target)},
        )

    psid = google_cookies.get("__Secure-1PSID")
    psidts = google_cookies.get("__Secure-1PSIDTS")
    if not psid:
        raise GeminiWebMCPError(
            ErrorCode.AUTH_EXPIRED,
            "Cookie 文件中缺少有效的 `__Secure-1PSID`，请使用 scripts/import_cookies.py 重新导入副账号 Cookie。",
            details={"cookies_file": str(target)},
        )

    return CookieBundle(
        source=source_tag,
        google_cookies=google_cookies,
        gemini_cookies=gemini_cookies,
        secure_1psid=psid,
        secure_1psidts=psidts,
        fingerprint=sha256_prefix(psid, 8),
        has_osid=bool(gemini_cookies.get("OSID") or gemini_cookies.get("__Secure-OSID")),
    )


def load_cookies(
    settings: Settings,
    redactor: SecretRedactor | None = None,
) -> CookieBundle:
    """按方案 A 优先级加载副账号 Cookie 并注册到脱敏器。

    优先级：
    1. 若显式配置了 `settings.browser_profile`（如 `firefox:secondary`、`chrome:Profile 2`），
       仅尝试读取该专用 Profile；如遇 Windows ABE 解密失败或 Profile 缺失，记录脱敏警告后自动回退。
    2. 读取 `settings.cookies_file`（支持 `cookie_header`、扁平字典、Cookie-Editor 列表 3 种格式）。
    3. 若均无有效 `__Secure-1PSID`，抛出 `GeminiWebMCPError(ErrorCode.AUTH_EXPIRED, ...)`。
    """
    profile_error_note: str | None = None

    if settings.browser_profile:
        try:
            bundle = _load_from_explicit_browser_profile(settings.browser_profile)
            if redactor is not None:
                bundle.register_secrets(redactor)
            return bundle
        except Exception as exc:
            raw_err = f"{type(exc).__name__}: {exc}"
            active_redactor = redactor if redactor is not None else SecretRedactor()
            safe_err = active_redactor.redact(raw_err)
            is_abe = (
                "Unable to get key for cookie decryption" in raw_err
                or type(exc).__name__ == "BrowserCookieError"
            )
            profile_error_note = safe_err
            if is_abe:
                logger.warning(
                    "从显式浏览器 Profile `%s` 读取 Cookie 失败（疑似 Chrome/Edge 127+ ABE 加密受限），"
                    "将回退至 cookies.json：%s",
                    settings.browser_profile,
                    safe_err,
                )
            else:
                logger.warning(
                    "从显式浏览器 Profile `%s` 读取 Cookie 失败，将回退至 cookies.json：%s",
                    settings.browser_profile,
                    safe_err,
                )

    try:
        bundle = _load_from_cookies_file(settings.cookies_file)
    except GeminiWebMCPError as exc:
        if profile_error_note:
            merged_details = dict(exc.details or {})
            merged_details["browser_profile"] = settings.browser_profile
            merged_details["browser_profile_error"] = profile_error_note
            raise GeminiWebMCPError(
                exc.error_code,
                f"显式浏览器 Profile `{settings.browser_profile}` 读取失败且回退加载 cookies.json 亦失败：{exc.message}",
                details=merged_details,
            ) from None
        raise

    if redactor is not None:
        bundle.register_secrets(redactor)
    return bundle


def inject_cookies_into_client(client: Any, bundle: CookieBundle) -> None:
    """将 CookieBundle 按域隔离注入 `client.cookies`。

    - 兼容 `curl_cffi.requests.Cookies`（真实 `GeminiClient.cookies`）与 dict / 自定义 mock。
    - 严格保留 `OSID` / `__Secure-OSID` 的 `domain="gemini.google.com"` host-only 隔离，
      以及其余 Google Cookie 的 `domain=".google.com"`。
    """
    cookies_obj = getattr(client, "cookies", None)
    if cookies_obj is None:
        raise ValueError("目标 client 缺少可用的 cookies 属性，无法注入 Cookie。")

    set_method = getattr(cookies_obj, "set", None)
    for name, value, domain in bundle.to_cookie_entries():
        if callable(set_method):
            try:
                set_method(name, value, domain=domain, path="/", secure=True)
            except TypeError:
                # 兼容仅接受 `(name, value, domain=...)` 或 `(name, value)` 的轻量 mock
                try:
                    set_method(name, value, domain=domain)
                except TypeError:
                    set_method(name, value)
        else:
            # 兼容 dict / MutableMapping mock
            cookies_obj[name] = value
