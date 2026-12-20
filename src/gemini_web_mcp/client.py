"""Gemini Web 异步客户端封装层（单实例管理、安全初始化、本地化模型映射、会话持久化与错误映射）。

严格继承阶段 0 实测结论：
1. 必须注入含 OSID/__Secure-OSID（domain="gemini.google.com"）与 .google.com 的完整白名单 Cookie，
   并隔离 GEMINI_COOKIE_PATH 至受限缓存目录。
2. 通过 importlib 屏蔽 gemini_webapi.utils.get_access_token.load_browser_cookies，严禁扫描本机默认浏览器。
3. 拦截 _extract_payload，凡跳转离开 https://gemini.google.com/（如 ServiceLogin）一律判未认证，
   并配合 asyncio.wait_for 彻底防护 gemini-webapi==2.1.1 上游 Issue #381 self._lock 永久死锁。
4. 严格四重鉴权：AccountStatus.AVAILABLE + 非 Guest + bool(access_token) + 非登录页 build_label。
5. 本地化模型映射：兼容中文账号返回的 `gemini-自动`/`gemini-氦`/`gemini-neon`，
   通过 model_id / model_number / 多语言别名映射到 flash / pro / thinking，且绝不自动降级。
"""

from __future__ import annotations

import asyncio
import importlib
import os
import threading
import uuid
from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from gemini_web_mcp.auth import (
    ALLOWED_GOOGLE_COOKIE_NAMES,
    CookieBundle,
    inject_cookies_into_client,
    load_cookies,
)
from gemini_web_mcp.config import (
    ErrorCode,
    GeminiWebMCPError,
    SecretRedactor,
    Settings,
    atomic_write_json,
    ensure_secure_dir,
    read_json_file,
    save_config,
    secure_file,
)
from gemini_web_mcp.cookie_io import (
    atomic_write_cookies,
    clear_cookies_file,
    compute_file_signature,
    parse_cookies_input,
    validate_and_summarize,
)
from gemini_web_mcp.guard import ContentGuard
from gemini_web_mcp.limiter import CallCategory, RateLimiter

# 分级生效参数分类
_IMMEDIATE_SETTING_KEYS: frozenset[str] = frozenset(
    {
        "min_interval_seconds",
        "daily_ask_chat_limit",
        "daily_deep_research_limit",
        "request_timeout_seconds",
        "session_ttl_days",
    }
)
_NEXT_REBUILD_SETTING_KEYS: frozenset[str] = frozenset(
    {
        "proxy",
        "browser_profile",
        "init_timeout_seconds",
    }
)
_BRIDGE_RESTART_SETTING_KEYS: frozenset[str] = frozenset({"bridge_port"})

# 已知 model_id 与语义档位映射（来自 gemini_webapi constants.py 与阶段 0 PRO 副账号实测）
_TIER_MODEL_IDS: dict[str, frozenset[str]] = {
    "auto": frozenset({"8c46e95b1a07cecc", "cf41b0e0dd7d53e5"}),
    "lite": frozenset({"8c46e95b1a07cecc", "cf41b0e0dd7d53e5"}),
    "flash": frozenset({"56fdd199312815e2", "fbb127bbb056c959"}),
    "pro": frozenset({"e6fa609c3fa255c0", "9d8ca3786ebdfbea"}),
}

# 已知内部 model_number 与语义档位对应（1=Flash, 3=Pro, 6=Lite/Auto）
_TIER_MODEL_NUMBERS: dict[str, int] = {
    "auto": 6,
    "lite": 6,
    "flash": 1,
    "pro": 3,
}

# 多语言关键词兜底（覆盖中英文界面）
_TIER_KEYWORDS: dict[str, tuple[str, ...]] = {
    "auto": ("auto", "自动", "lite", "快速", "fast"),
    "lite": ("lite", "auto", "自动", "快速", "fast"),
    "flash": ("flash", "氦", "helium", "日常帮助", "everyday"),
    "pro": ("pro", "neon", "更深入的分析", "advanced", "深入"),
    "thinking": ("thinking", "思考", "推理", "deep-think", "deepthink"),
}


def _now_dt() -> datetime:
    return datetime.now(timezone.utc).astimezone()


def _now_iso() -> str:
    return _now_dt().isoformat()


def _parse_iso(ts: str | None) -> datetime | None:
    if not ts or not isinstance(ts, str):
        return None
    try:
        dt = datetime.fromisoformat(ts)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt
    except ValueError:
        return None


def _infer_semantic_tier(model: Any) -> str | None:
    """根据 model_id、model_number 与多语言名称推断 AvailableModel 的语义档位。"""
    model_id = str(getattr(model, "model_id", "") or "").lower()
    for tier in ("pro", "flash", "auto"):
        if model_id in _TIER_MODEL_IDS[tier]:
            return tier

    model_number = getattr(model, "model_number", None)
    if model_number == 3:
        return "pro"
    if model_number == 1:
        return "flash"
    if model_number == 6:
        return "auto"

    haystack = " ".join(
        [
            str(getattr(model, "model_name", "") or ""),
            str(getattr(model, "display_name", "") or ""),
            " ".join(str(a) for a in (getattr(model, "aliases", None) or [])),
        ]
    ).lower()
    for tier in ("thinking", "pro", "flash", "auto"):
        if any(kw in haystack for kw in _TIER_KEYWORDS[tier]):
            return tier
    return None


def _is_transient_network_error(exc: Exception) -> bool:
    """判断异常是否属于可重试 1 次的瞬时网络抖动（绝不重试鉴权/限流/配额/解析类错误）。"""
    if isinstance(exc, GeminiWebMCPError):
        return False

    exc_name = type(exc).__name__
    # 明确不可重试的 gemini_webapi 业务/鉴权/模型异常
    if exc_name in {
        "AuthError",
        "TemporarilyBlockedError",
        "UsageLimitExceededError",
        "ModelInvalidError",
        "ImageGenerationError",
    }:
        return False

    if isinstance(exc, (TimeoutError, asyncio.TimeoutError, ConnectionError, OSError)):
        return True

    if exc_name in {
        "TimeoutError",
        "Timeout",
        "ReadTimeout",
        "ConnectTimeout",
        "SSLError",
        "CurlError",
        "ConnectionError",
        "ProxyError",
        "ChunkedEncodingError",
        "RequestsError",
    }:
        return True

    # 仅对上游 502 / 503 / 504 网关瞬时故障允许重试 1 次
    msg = str(exc)
    if exc_name in {"APIError", "HTTPError"}:
        response = getattr(exc, "response", None)
        status_code = getattr(response, "status_code", None)
        if status_code in (502, 503, 504):
            return True
        if any(code in msg for code in ("Status: 502", "Status: 503", "Status: 504", "status code 502", "status code 503", "status code 504")):
            return True
        if "temporary error (1013)" in msg.lower():
            return True

    return False


class GeminiWebService:
    """管理单个 GeminiClient 生命周期、鉴权隔离、模型路由与会话持久化的核心服务。"""

    def __init__(
        self,
        settings: Settings,
        limiter: RateLimiter,
        redactor: SecretRedactor,
        *,
        client_factory: Callable[..., Any] | None = None,
        retry_delay_seconds: float = 1.0,
        guard: ContentGuard | None = None,
        guard_hook: Callable[[str, list[str] | None], Any] | None = None,
    ) -> None:
        self.settings = settings
        self.limiter = limiter
        self.redactor = redactor
        self._client_factory = client_factory
        self._retry_delay_seconds = max(0.0, retry_delay_seconds)
        self._guard = guard
        self._guard_hook = guard_hook

        self._init_lock = asyncio.Lock()
        self._cookie_write_lock = asyncio.Lock()
        self._sessions_lock = asyncio.Lock()
        self._sessions_io_lock = threading.RLock()
        self._client: Any | None = None
        self._cookie_bundle: CookieBundle | None = None
        self._initialized: bool = False
        self._cookies_file_sig: tuple[int, int, str] | None = None
        self._client_dirty: bool = False
        self._cookie_cache_stale: bool = False
        self._active_requests: int = 0
        self._last_verified_at: str | None = None
        self._last_online_error: dict[str, Any] | None = None

    @contextmanager
    def track_active_request(self) -> Iterator[None]:
        """标记当前存在进行中的上游请求或 Deep Research 任务，防止热重载中途打断。"""
        self._active_requests += 1
        try:
            yield
        finally:
            self._active_requests = max(0, self._active_requests - 1)

    def _clear_all_cookie_caches(self) -> int:
        """清理 `cache_dir` 下全部 `.cached_cookies_*.json`，防止旧缓存覆盖新 Cookie。"""
        removed = 0
        cache_dir = self.settings.cache_dir
        if not cache_dir.is_dir():
            return removed
        for cf in cache_dir.glob(".cached_cookies_*.json"):
            try:
                if cf.is_file():
                    cf.unlink()
                    removed += 1
            except OSError:
                pass
        return removed

    def _has_external_cookies_change(self) -> bool:
        """检查磁盘上的 `cookies.json` 文件签名是否已偏离当前已加载客户端的签名。"""
        if not self._is_client_alive():
            return False
        return compute_file_signature(self.settings.cookies_file) != self._cookies_file_sig

    def _secure_cache_files(self) -> None:
        """对 GEMINI_COOKIE_PATH 缓存目录内落盘文件收紧权限（绝不记录含 1PSID 的文件名）。"""
        cache_dir = self.settings.cache_dir
        if not cache_dir.is_dir():
            return
        for cf in cache_dir.glob(".cached_cookies_*.json"):
            try:
                secure_file(cf)
            except OSError:
                pass

    def _register_client_secrets(self, client: Any) -> None:
        """将客户端运行时持有的全部认证 Cookie 与 SNlM0e access_token 注册到脱敏器。"""
        access_token = getattr(client, "access_token", None)
        if isinstance(access_token, str):
            self.redactor.register(access_token)

        cookies = getattr(client, "cookies", None)
        jar = getattr(cookies, "jar", None)
        if jar is not None:
            for cookie in jar:
                name = getattr(cookie, "name", "")
                val = getattr(cookie, "value", "")
                if name in ALLOWED_GOOGLE_COOKIE_NAMES and isinstance(val, str) and val:
                    self.redactor.register(val)
        elif isinstance(cookies, dict):
            for name, val in cookies.items():
                if name in ALLOWED_GOOGLE_COOKIE_NAMES and isinstance(val, str) and val:
                    self.redactor.register(val)

    def _map_and_record_error(self, exc: Exception, *, context: str = "") -> GeminiWebMCPError:
        """将底层异常精准映射为 7 类结构化错误码，脱敏后写入限流器最近错误记录。"""
        if isinstance(exc, GeminiWebMCPError):
            self.limiter.record_error(exc.error_code.value, exc.message)
            return exc

        exc_name = type(exc).__name__
        raw_msg = self.redactor.redact(str(exc))
        prefix = f"{context}：" if context else ""

        if exc_name == "AuthError":
            err = GeminiWebMCPError(
                ErrorCode.AUTH_EXPIRED,
                f"{prefix}副账号 Cookie 鉴权失败或已过期，请使用 scripts/import_cookies.py 重新导入。",
            )
        elif exc_name == "TemporarilyBlockedError":
            err = GeminiWebMCPError(
                ErrorCode.RATE_LIMITED,
                f"{prefix}上游触发限流或 IP 临时受限（HTTP 429 / 1060），请稍后再试。",
            )
        elif exc_name == "UsageLimitExceededError":
            err = GeminiWebMCPError(
                ErrorCode.QUOTA_EXHAUSTED,
                f"{prefix}指定模型已达上游额度上限（不自动降级），可改由主模型完成或等待重置。",
            )
        elif exc_name == "ModelInvalidError":
            err = GeminiWebMCPError(
                ErrorCode.UPSTREAM_CHANGED,
                f"{prefix}模型选择失效或与会话历史模型不一致（{raw_msg}）。",
            )
        elif isinstance(exc, (TimeoutError, asyncio.TimeoutError)) or exc_name in {
            "TimeoutError",
            "Timeout",
            "ReadTimeout",
            "ConnectTimeout",
        }:
            err = GeminiWebMCPError(
                ErrorCode.TIMEOUT,
                f"{prefix}请求上游超时（{raw_msg or 'timeout'}）。",
            )
        elif exc_name == "HTTPError":
            status_code = getattr(getattr(exc, "response", None), "status_code", None)
            if status_code in (401, 403):
                err = GeminiWebMCPError(
                    ErrorCode.AUTH_EXPIRED,
                    f"{prefix}上游返回 HTTP {status_code}，副账号会话已失效，请重新导入 Cookie。",
                )
            elif status_code == 429:
                err = GeminiWebMCPError(
                    ErrorCode.RATE_LIMITED,
                    f"{prefix}上游返回 HTTP 429 限流，请稍后再试。",
                )
            else:
                err = GeminiWebMCPError(
                    ErrorCode.UPSTREAM_CHANGED,
                    f"{prefix}上游 HTTP 异常（status={status_code}：{raw_msg}）。",
                )
        elif exc_name == "GeminiError":
            lower = raw_msg.lower()
            if "unauthenticated" in lower or "permission denied" in lower:
                err = GeminiWebMCPError(
                    ErrorCode.AUTH_EXPIRED,
                    f"{prefix}副账号未通过鉴权（{raw_msg}），请重新导入 Cookie。",
                )
            else:
                err = GeminiWebMCPError(
                    ErrorCode.UPSTREAM_CHANGED,
                    f"{prefix}Gemini 上游返回异常（{raw_msg}）。",
                )
        elif isinstance(exc, (ConnectionError, OSError)) or exc_name in {
            "CurlError",
            "SSLError",
            "ProxyError",
            "RequestsError",
        }:
            err = GeminiWebMCPError(
                ErrorCode.TIMEOUT,
                f"{prefix}网络连接上游失败（{exc_name}：{raw_msg}）。",
            )
        else:
            err = GeminiWebMCPError(
                ErrorCode.UPSTREAM_CHANGED,
                f"{prefix}上游接口解析或执行失败（{exc_name}：{raw_msg}）。",
            )

        self.limiter.record_error(err.error_code.value, err.message)
        return err

    @contextmanager
    def _guard_upstream_init(self) -> Iterator[dict[str, Any]]:
        """在上游初始化或可能触发 `@running` 自动重连的请求期间安装安全防护并在 finally 还原。

        防护两项阶段 0 实测隐患：
        1. 屏蔽 `get_access_token.load_browser_cookies` 防止无意扫描本机默认浏览器（主账号隔离）。
        2. 拦截 `get_access_token._extract_payload` 拒绝跳转离开 `https://gemini.google.com/` 的响应
           （防护 `gemini-webapi==2.1.1` 上游 Issue #381 `self._lock` 永久死锁）。
        """
        gat_mod = importlib.import_module("gemini_webapi.utils.get_access_token")
        orig_load_browser = gat_mod.load_browser_cookies
        orig_extract_payload = gat_mod._extract_payload
        signin_redirect: dict[str, Any] = {"redirected": False, "final_url_base": None}

        def _safe_extract_payload(response: Any) -> Any:
            final_url = str(getattr(response, "url", ""))
            if final_url and not final_url.startswith("https://gemini.google.com/"):
                signin_redirect["redirected"] = True
                signin_redirect["final_url_base"] = final_url.split("?")[0]
                return None
            payload = orig_extract_payload(response)
            # 若后续凭据组（例如跳过过期 Cache 命中 Base Cookies）在 gemini.google.com 拿到真实 SNlM0e，清除跳转标记
            if payload and payload[0]:
                signin_redirect["redirected"] = False
                signin_redirect["final_url_base"] = None
            return payload

        gat_mod.load_browser_cookies = lambda *a, **kw: {}
        gat_mod._extract_payload = _safe_extract_payload
        try:
            yield signin_redirect
        finally:
            gat_mod.load_browser_cookies = orig_load_browser
            gat_mod._extract_payload = orig_extract_payload

    def _is_client_alive(self) -> bool:
        """检查底层 GeminiClient 是否已完成初始化且仍处于运行态（未被上游内部自动 close）。"""
        return (
            self._initialized
            and self._client is not None
            and bool(getattr(self._client, "_running", True))
        )

    def _clear_client_cookie_cache(self, client: Any) -> None:
        """安全清理当前失效会话对应的落盘缓存文件（绝不打印含 1PSID 的路径）。"""
        try:
            cookies = getattr(client, "cookies", None)
            if cookies is not None:
                rotate_mod = importlib.import_module("gemini_webapi.utils.rotate_1psidts")
                rotate_mod.clear_cookies_cache(cookies, verbose=False)
        except Exception:
            pass

    async def _invalidate_client(self, *, clear_cache: bool = False) -> None:
        """失效并关闭当前客户端，使后续调用能够从最新 cookies.json 热恢复。"""
        if clear_cache and self._client is not None:
            self._clear_client_cookie_cache(self._client)
        await self.close()

    def _precheck_daily_limit(self, category: CallCategory) -> None:
        """在触发任何上游初始化或限流等待前，先快速检查今日本地软上限（零网络、零计数）。"""
        st = self.limiter.get_status()
        if category == CallCategory.ASK_CHAT:
            used = int(st.get("ask_chat_used", 0))
            limit = int(st.get("ask_chat_limit", self.settings.daily_ask_chat_limit))
            label = "ask/chat"
        else:
            used = int(st.get("deep_research_used", 0))
            limit = int(st.get("deep_research_limit", self.settings.daily_deep_research_limit))
            label = "deep_research"

        if used >= limit:
            today = str(st.get("date", ""))
            raise GeminiWebMCPError(
                ErrorCode.LOCAL_LIMIT,
                f"已达到今日本地软上限（{label}：{used}/{limit}，日期 {today}），"
                "为保护副账号安全已拒绝本次调用，请明日再试或调高限流配置。",
                details={
                    "category": category.value,
                    "used": used,
                    "limit": limit,
                    "date": today,
                },
            )

    async def call_upstream(
        self,
        fn: Callable[[], Awaitable[Any]],
        *,
        context: str,
        allow_network_retry: bool = True,
    ) -> Any:
        """执行上游请求：全程开启重连防线、活跃请求计数与单次超时兜底；按需对瞬时网络抖动重试 1 次。"""
        max_attempts = 2 if allow_network_retry else 1
        last_exc: Exception | None = None
        with self.track_active_request():
            for attempt in range(max_attempts):
                try:
                    with self._guard_upstream_init() as signin_redirect:
                        res = await asyncio.wait_for(
                            fn(),
                            timeout=self.settings.request_timeout_seconds,
                        )
                    if signin_redirect["redirected"]:
                        err = GeminiWebMCPError(
                            ErrorCode.AUTH_EXPIRED,
                            f"{context}：上游重连期间被跳转至登录页，副账号 Cookie 已失效，请重新导入。",
                        )
                        self.limiter.record_error(err.error_code.value, err.message)
                        await self._invalidate_client(clear_cache=True)
                        raise err
                    if self._client is not None:
                        self._register_client_secrets(self._client)
                    return res
                except Exception as exc:
                    last_exc = exc
                    if allow_network_retry and attempt == 0 and _is_transient_network_error(exc):
                        if self._retry_delay_seconds > 0:
                            await asyncio.sleep(self._retry_delay_seconds)
                        continue
                    mapped = self._map_and_record_error(exc, context=context)
                    if mapped.error_code == ErrorCode.AUTH_EXPIRED:
                        await self._invalidate_client(clear_cache=True)
                    elif self._client is not None and not bool(getattr(self._client, "_running", True)):
                        # 底层客户端已被上游异常内部自关闭（如 429/1037/非200），清理引用以便下次受保护重建
                        await self._invalidate_client(clear_cache=False)
                    raise mapped from exc
            assert last_exc is not None
            mapped = self._map_and_record_error(last_exc, context=context)
            if mapped.error_code == ErrorCode.AUTH_EXPIRED:
                await self._invalidate_client(clear_cache=True)
            raise mapped

    def guard_upstream_init(self) -> Any:
        """公开重连防线上下文管理器（供 DeepResearchManager 复用）。"""
        return self._guard_upstream_init()

    def precheck_daily_limit(self, category: CallCategory) -> None:
        """公开本地软上限快速预检（供 DeepResearchManager 复用）。"""
        self._precheck_daily_limit(category)

    async def _call_with_network_retry(
        self,
        fn: Callable[[], Awaitable[Any]],
        *,
        context: str,
    ) -> Any:
        """向后兼容包装：对瞬时网络抖动最多重试 1 次。"""
        return await self.call_upstream(fn, context=context, allow_network_retry=True)

    async def initialize(self, *, force: bool = False) -> None:
        """初始化并校验 GeminiClient（含 Issue #381 死锁防护、全浏览器扫描屏蔽与严格鉴权）。"""
        async with self._init_lock:
            if self._is_client_alive() and not force:
                return

            if self._client is not None:
                await self._close_unlocked()

            cache_dir = ensure_secure_dir(self.settings.cache_dir)
            os.environ["GEMINI_COOKIE_PATH"] = str(cache_dir)
            cookies_sig_before = compute_file_signature(self.settings.cookies_file)

            try:
                bundle = load_cookies(self.settings, self.redactor)
            except GeminiWebMCPError as exc:
                self._last_online_error = {
                    "code": exc.error_code.value,
                    "message": exc.message,
                    "at": _now_iso(),
                }
                self.limiter.record_error(exc.error_code.value, exc.message)
                raise

            from gemini_webapi import GeminiClient
            from gemini_webapi.constants import AccountStatus

            factory = self._client_factory or GeminiClient
            client = factory(
                secure_1psid=bundle.secure_1psid,
                secure_1psidts=bundle.secure_1psidts,
                proxy=self.settings.proxy,
            )
            inject_cookies_into_client(client, bundle)

            with self._guard_upstream_init() as signin_redirect:
                try:
                    await asyncio.wait_for(
                        client.init(
                            timeout=self.settings.request_timeout_seconds,
                            auto_close=False,
                            auto_refresh=True,
                            refresh_interval=600,
                            verbose=False,
                        ),
                        timeout=self.settings.init_timeout_seconds,
                    )
                except (TimeoutError, asyncio.TimeoutError) as exc:
                    await self._safe_close_client(client)
                    err = GeminiWebMCPError(
                        ErrorCode.TIMEOUT,
                        (
                            f"初始化超时（>{self.settings.init_timeout_seconds:.0f}s），"
                            "可能是网络异常或触发上游初始化锁死锁（Issue #381）。"
                        ),
                    )
                    self._last_online_error = {
                        "code": err.error_code.value,
                        "message": err.message,
                        "at": _now_iso(),
                    }
                    self.limiter.record_error(err.error_code.value, err.message)
                    raise err from exc
                except Exception as exc:
                    await self._safe_close_client(client)
                    mapped = self._map_and_record_error(exc, context="客户端初始化失败")
                    self._last_online_error = {
                        "code": mapped.error_code.value,
                        "message": mapped.message,
                        "at": _now_iso(),
                    }
                    raise mapped from exc

                self._register_client_secrets(client)
                self._secure_cache_files()

                account_status = getattr(client, "account_status", None)
                cookie_source = str(getattr(client, "_cookie_source", "") or "")
                access_token = getattr(client, "access_token", None)
                build_label = str(getattr(client, "build_label", "") or "")
                is_signin_page = build_label.startswith("boq_identityfrontendauthuiserver")

                is_valid = (
                    account_status == AccountStatus.AVAILABLE
                    and "Guest" not in cookie_source
                    and bool(access_token)
                    and not is_signin_page
                    and not signin_redirect["redirected"]
                )

                if not is_valid:
                    # 清理失效会话缓存，防止下次启动继续命中坏缓存
                    self._clear_client_cookie_cache(client)
                    await self._safe_close_client(client)
                    hint = (
                        "（GET gemini.google.com/app 被跳转至登录页，请确认已用非 DBSC 方式导出包含 OSID/__Secure-OSID 的完整 Cookie。）"
                        if signin_redirect["redirected"] or is_signin_page
                        else "（请重新导出专用副账号的完整 Cookie。）"
                    )
                    status_label = getattr(account_status, "name", str(account_status))
                    err = GeminiWebMCPError(
                        ErrorCode.AUTH_EXPIRED,
                        f"副账号 Cookie 未通过认证（status={status_label}, source={cookie_source or 'unknown'}）。{hint}",
                    )
                    self._last_online_error = {
                        "code": err.error_code.value,
                        "message": err.message,
                        "at": _now_iso(),
                    }
                    self.limiter.record_error(err.error_code.value, err.message)
                    raise err

                self._client = client
                self._cookie_bundle = bundle
                self._initialized = True
                self._cookies_file_sig = cookies_sig_before
                self._client_dirty = False
                self._cookie_cache_stale = False
                self._last_verified_at = _now_iso()
                self._last_online_error = None

    async def ensure_ready(self) -> Any:
        """确保客户端已初始化且处于运行态；支持外部 cookies.json 签名变更与脏位空闲热重载。"""
        alive = self._is_client_alive()
        cookies_changed = self._has_external_cookies_change() if alive else False

        if alive and (cookies_changed or self._client_dirty):
            if self._active_requests > 0:
                # 正在执行请求或 Deep Research：绝不打断，延迟到下次空闲时重建
                self._client_dirty = True
                if cookies_changed:
                    self._cookie_cache_stale = True
                assert self._client is not None
                return self._client

            if cookies_changed or self._cookie_cache_stale:
                self._clear_all_cookie_caches()
            await self.initialize(force=True)
            assert self._client is not None
            return self._client

        if not alive:
            if self._cookie_cache_stale:
                self._clear_all_cookie_caches()
            await self.initialize(force=self._client is not None)

        assert self._client is not None
        return self._client

    async def _safe_close_client(self, client: Any) -> None:
        try:
            close_fn = getattr(client, "close", None)
            if close_fn is not None:
                res = close_fn()
                if asyncio.iscoroutine(res):
                    await res
        except Exception:
            pass
        finally:
            self._secure_cache_files()

    async def _close_unlocked(self) -> None:
        client = self._client
        self._client = None
        self._cookie_bundle = None
        self._initialized = False
        if client is not None:
            await self._safe_close_client(client)

    async def close(self) -> None:
        """优雅关闭底层客户端并确保缓存文件权限收紧。"""
        async with self._init_lock:
            await self._close_unlocked()

    # -----------------------------
    # Cookie 热写入、在线校验、清除与配置分级热生效（v1.2.0）
    # -----------------------------

    def get_cookies_file_status(self) -> dict[str, Any]:
        """零网络读取本地 `cookies.json` 文件状态与完全脱敏摘要。"""
        target = self.settings.cookies_file
        if not target.is_file():
            return {
                "exists": False,
                "path": str(target),
                "valid": False,
                "detected_format": None,
                "summary": None,
                "session_fingerprint": None,
                "warnings": [],
                "error": None,
                "updated_at": None,
                "size_bytes": 0,
            }

        try:
            st = target.stat()
            updated_at = datetime.fromtimestamp(st.st_mtime, tz=timezone.utc).astimezone().isoformat(
                timespec="seconds"
            )
            size_bytes = int(st.st_size)
            raw_text = target.read_text(encoding="utf-8-sig")
        except OSError as exc:
            return {
                "exists": True,
                "path": str(target),
                "valid": False,
                "detected_format": None,
                "summary": None,
                "session_fingerprint": None,
                "warnings": [],
                "error": self.redactor.redact(f"读取 Cookie 文件失败：{exc}"),
                "updated_at": None,
                "size_bytes": 0,
            }

        try:
            detected_format, cookies = parse_cookies_input(raw_text)
            for item in cookies:
                self.redactor.register(item.get("value"))
            summary, warnings_list = validate_and_summarize(cookies, allow_partial=True)
            is_complete = bool(
                summary.get("has_1psid")
                and (summary.get("has_osid") or summary.get("has_secure_osid"))
            )
            return {
                "exists": True,
                "path": str(target),
                "valid": is_complete,
                "detected_format": detected_format,
                "summary": summary,
                "session_fingerprint": summary.get("session_fingerprint"),
                "warnings": warnings_list,
                "error": None,
                "updated_at": updated_at,
                "size_bytes": size_bytes,
            }
        except ValueError as exc:
            return {
                "exists": True,
                "path": str(target),
                "valid": False,
                "detected_format": None,
                "summary": None,
                "session_fingerprint": None,
                "warnings": [],
                "error": self.redactor.redact(str(exc)),
                "updated_at": updated_at,
                "size_bytes": size_bytes,
            }

    def get_cached_online_status(self) -> dict[str, Any]:
        """零网络返回当前已初始化客户端的脱敏诊断快照（供配置面板快速打开使用）。"""
        if self._is_client_alive() and self._client is not None:
            client = self._client
            bundle = self._cookie_bundle
            usage_info = getattr(client, "usage_info", None) or {}
            quotas = getattr(client, "quotas", None) or {}
            abuse_status = getattr(client, "abuse_status", None)
            account_status = getattr(client, "account_status", None)
            return {
                "checked": True,
                "cookie_valid": True,
                "cookie_source": bundle.source if bundle else None,
                "cookie_fingerprint": bundle.fingerprint if bundle else None,
                "session_fingerprint": bundle.session_fingerprint if bundle else None,
                "has_osid": bundle.has_osid if bundle else False,
                "account_status": getattr(account_status, "name", str(account_status)),
                "tier": usage_info.get("tier") if isinstance(usage_info, dict) else None,
                "available_models": self.describe_available_models(),
                "usage_info": usage_info,
                "quotas": quotas,
                "abuse_status": abuse_status,
                "verified_at": self._last_verified_at,
                "pending_reload": bool(self._client_dirty or self._has_external_cookies_change()),
                "active_requests": self._active_requests,
                "error_code": None,
                "error": None,
            }

        return {
            "checked": self._last_online_error is not None,
            "cookie_valid": False,
            "cookie_source": None,
            "cookie_fingerprint": None,
            "session_fingerprint": None,
            "has_osid": False,
            "account_status": None,
            "tier": None,
            "available_models": [],
            "usage_info": {},
            "quotas": {},
            "abuse_status": None,
            "verified_at": self._last_verified_at,
            "pending_reload": bool(self._client_dirty),
            "active_requests": self._active_requests,
            "error_code": self._last_online_error.get("code") if self._last_online_error else None,
            "error": self._last_online_error.get("message") if self._last_online_error else None,
        }

    async def save_and_verify_cookies(
        self,
        raw_text: str,
        *,
        allow_partial: bool = False,
        source_label: str = "panel",
    ) -> dict[str, Any]:
        """解析、脱敏注册、严格校验、原子落盘 Cookie 并尝试立即在线校验。

        设计保证：
        - 解析失败或本地校验不通过时抛出 `ValueError`（消息已脱敏），绝不覆盖现有 `cookies.json`；
        - 只要本地校验通过并原子落盘，`saved` 必为 `True`，即使在线校验失败也明确区分 `saved: True` 与 `online_verified: False`；
        - 写入后立即登记新 `_cookies_file_sig`，避免后续 `ensure_ready()` 自触发二次重载；
        - 若当前存在进行中的请求/Deep Research（`_active_requests > 0`），绝不打断，标记 `_client_dirty = True` 并返回 `verification_deferred: True`。
        """
        async with self._cookie_write_lock:
            try:
                detected_format, cookies = parse_cookies_input(raw_text)
            except ValueError as exc:
                raise ValueError(self.redactor.redact(str(exc))) from None

            for item in cookies:
                self.redactor.register(item.get("value"))

            try:
                summary, warnings_list = validate_and_summarize(cookies, allow_partial=allow_partial)
            except ValueError as exc:
                raise ValueError(self.redactor.redact(str(exc))) from None

            atomic_write_cookies(self.settings.cookies_file, cookies)
            new_sig = compute_file_signature(self.settings.cookies_file)
            # 立即登记自身写入的新签名，防止后续 ensure_ready() 误判为外部变更
            self._cookies_file_sig = new_sig

            online_verified = False
            verification_deferred = False
            online_error: str | None = None

            if self._active_requests > 0:
                self._client_dirty = True
                self._cookie_cache_stale = True
                verification_deferred = True
                warnings_list.append(
                    "当前存在进行中的请求或 Deep Research 任务，新 Cookie 已保存，将在当前请求结束后自动重建生效。"
                )
            else:
                self._clear_all_cookie_caches()
                try:
                    await self.initialize(force=True)
                    online_verified = True
                except GeminiWebMCPError as exc:
                    online_verified = False
                    online_error = self.redactor.redact(exc.message)
                except Exception as exc:
                    mapped = self._map_and_record_error(exc, context="在线校验失败")
                    self._last_online_error = {
                        "code": mapped.error_code.value,
                        "message": mapped.message,
                        "at": _now_iso(),
                    }
                    online_verified = False
                    online_error = mapped.message

            return {
                "ok": True,
                "saved": True,
                "source": source_label,
                "online_verified": online_verified,
                "verification_deferred": verification_deferred,
                "online_error": online_error,
                "detected_format": detected_format,
                "summary": summary,
                "warnings": warnings_list,
                "online_status": self.get_cached_online_status(),
            }

    async def verify_cookies_online(self, *, force: bool = True) -> dict[str, Any]:
        """主动执行在线校验并返回完全脱敏的校验结果与诊断快照。"""
        if self._active_requests > 0 and self._is_client_alive():
            cached = self.get_cached_online_status()
            return {
                "ok": bool(cached.get("cookie_valid")),
                "online_verified": bool(cached.get("cookie_valid")),
                "verification_deferred": True,
                "online_error": None,
                "warning": "当前存在进行中的请求或 Deep Research 任务，已暂缓强制重建并返回当前会话快照。",
                "online_status": cached,
                "cookies_local": self.get_cookies_file_status(),
            }

        if self._cookie_cache_stale or self._has_external_cookies_change():
            self._clear_all_cookie_caches()

        try:
            await self.initialize(force=force)
            return {
                "ok": True,
                "online_verified": True,
                "verification_deferred": False,
                "online_error": None,
                "online_status": self.get_cached_online_status(),
                "cookies_local": self.get_cookies_file_status(),
            }
        except GeminiWebMCPError as exc:
            return {
                "ok": False,
                "online_verified": False,
                "verification_deferred": False,
                "error_code": exc.error_code.value,
                "error": exc.message,
                "online_error": exc.message,
                "online_status": self.get_cached_online_status(),
                "cookies_local": self.get_cookies_file_status(),
            }

    async def clear_cookies(self) -> dict[str, Any]:
        """安全删除 `cookies.json`、清理旧缓存文件、关闭客户端并重置签名状态。"""
        async with self._cookie_write_lock:
            file_removed = clear_cookies_file(self.settings.cookies_file)
            cache_files_removed = self._clear_all_cookie_caches()
            await self.close()
            self._cookies_file_sig = None
            self._client_dirty = False
            self._cookie_cache_stale = False
            self._last_verified_at = None
            self._last_online_error = None
            return {
                "ok": True,
                "cleared": True,
                "file_removed": file_removed,
                "cache_files_removed": cache_files_removed,
                "cookies_local": self.get_cookies_file_status(),
                "online_status": self.get_cached_online_status(),
            }

    def apply_settings(
        self,
        updates: dict[str, Any],
        *,
        bridge_running: bool = False,
        limiter: Any | None = None,
        janitor: Any | None = None,
        tasks: Any | None = None,
    ) -> dict[str, Any]:
        """校验、落盘配置并按三级规则应用热更新。

        分级规则：
        - 即时生效：`min_interval_seconds`、`daily_ask_chat_limit`、`daily_deep_research_limit`、
          `request_timeout_seconds`、`session_ttl_days`（同步至 `service`、`limiter`、`janitor`、`tasks`）；
        - 下次重建客户端生效：`proxy`、`browser_profile`、`init_timeout_seconds`（若有效值变更则设 `_client_dirty = True`）；
        - 桥接条件生效：`bridge_port`（通道关闭时即时生效，运行中需重启通道后生效）。
        """
        old_settings = self.settings
        new_settings, save_info = save_config(old_settings, updates)
        self.settings = new_settings

        target_limiter = limiter if limiter is not None else self.limiter
        if target_limiter is not None and hasattr(target_limiter, "update_settings"):
            target_limiter.update_settings(new_settings)
        if janitor is not None and hasattr(janitor, "update_settings"):
            janitor.update_settings(new_settings)
        if tasks is not None and hasattr(tasks, "update_settings"):
            tasks.update_settings(new_settings)

        saved_keys: list[str] = list(save_info["saved_keys"])
        env_overridden: dict[str, str] = dict(save_info["env_overridden"])

        immediate_applied: list[str] = []
        rebuild_queued: list[str] = []
        restart_required: list[str] = []

        for key in saved_keys:
            if key in env_overridden:
                continue
            if key in _IMMEDIATE_SETTING_KEYS:
                immediate_applied.append(key)
            elif key in _NEXT_REBUILD_SETTING_KEYS:
                if getattr(new_settings, key) != getattr(old_settings, key):
                    self._client_dirty = True
                    rebuild_queued.append(key)
                else:
                    immediate_applied.append(key)
            elif key in _BRIDGE_RESTART_SETTING_KEYS:
                if bridge_running and getattr(new_settings, key) != getattr(old_settings, key):
                    restart_required.append(key)
                else:
                    immediate_applied.append(key)

        return {
            "ok": True,
            "config_file": save_info["config_file"],
            "saved_keys": saved_keys,
            "immediate_applied": immediate_applied,
            "rebuild_queued": rebuild_queued,
            "restart_required": restart_required,
            "env_overridden": env_overridden,
            "settings": new_settings.to_public_dict(),
            "env_overrides": save_info["env_overrides"],
        }

    # -----------------------------
    # 本地化模型映射（严禁自动降级）
    # -----------------------------

    def _get_discovered_models(self) -> list[Any]:
        if self._client is None:
            return []
        list_fn = getattr(self._client, "list_models", None)
        if not callable(list_fn):
            return []
        return list(list_fn() or [])

    def describe_available_models(self) -> list[dict[str, Any]]:
        """返回供 status 工具展示的可用模型列表（附带语义档位映射）。"""
        items: list[dict[str, Any]] = []
        for m in self._get_discovered_models():
            items.append(
                {
                    "semantic_tier": _infer_semantic_tier(m),
                    "model_id": getattr(m, "model_id", ""),
                    "model_name": getattr(m, "model_name", ""),
                    "display_name": getattr(m, "display_name", ""),
                    "is_available": bool(getattr(m, "is_available", True)),
                    "advanced_only": bool(getattr(m, "advanced_only", False)),
                    "aliases": list(getattr(m, "aliases", None) or []),
                }
            )
        return items

    def _find_model_by_tier(self, tier: str, models: list[Any]) -> Any | None:
        # 1) 优先按稳定 model_id 精确匹配（跨任意界面语言）
        target_ids = _TIER_MODEL_IDS.get(tier, frozenset())
        for m in models:
            if str(getattr(m, "model_id", "") or "").lower() in target_ids:
                return m

        # 2) 按内部 model_number 匹配
        target_num = _TIER_MODEL_NUMBERS.get(tier)
        if target_num is not None:
            for m in models:
                if getattr(m, "model_number", None) == target_num:
                    return m

        # 3) 按多语言别名/名称关键词匹配
        keywords = _TIER_KEYWORDS.get(tier, ())
        for m in models:
            haystack = " ".join(
                [
                    str(getattr(m, "model_name", "") or ""),
                    str(getattr(m, "display_name", "") or ""),
                    " ".join(str(a) for a in (getattr(m, "aliases", None) or [])),
                ]
            ).lower()
            if any(kw in haystack for kw in keywords):
                return m

        return None

    def resolve_model_choice(self, requested: str | None) -> tuple[Any | None, bool, str]:
        """解析模型参数为 `(AvailableModel | None, extended_thinking, label)`，绝不自动降级。"""
        if requested is None or not requested.strip() or requested.strip().lower() == "default":
            return None, False, "default"

        raw = requested.strip()
        key = raw.lower()
        models = self._get_discovered_models()

        if key == "thinking":
            # 若上游暴露了专用 thinking 模型则直接使用，否则映射至 Pro 档 + extended_thinking=True
            selected = self._find_model_by_tier("thinking", models) or self._find_model_by_tier("pro", models)
            if selected is None:
                err = GeminiWebMCPError(
                    ErrorCode.UPSTREAM_CHANGED,
                    "当前账号未发现可用的 thinking / pro 档模型（不自动降级到 flash/auto）。",
                )
                self.limiter.record_error(err.error_code.value, err.message)
                raise err
            if not getattr(selected, "is_available", True):
                err = GeminiWebMCPError(
                    ErrorCode.QUOTA_EXHAUSTED,
                    f"模型 `{getattr(selected, 'model_name', 'thinking')}` 当前不可用（不自动降级）。",
                )
                self.limiter.record_error(err.error_code.value, err.message)
                raise err
            return selected, True, f"thinking ({getattr(selected, 'model_name', 'pro')})"

        if key in ("flash", "pro", "auto", "lite"):
            selected = self._find_model_by_tier(key, models)
            if selected is None:
                avail = [str(getattr(m, "model_name", "")) for m in models]
                err = GeminiWebMCPError(
                    ErrorCode.UPSTREAM_CHANGED,
                    f"未在当前账号模型列表中找到 `{key}` 档模型（可用模型：{avail}；不自动降级）。",
                )
                self.limiter.record_error(err.error_code.value, err.message)
                raise err
            if not getattr(selected, "is_available", True):
                err = GeminiWebMCPError(
                    ErrorCode.QUOTA_EXHAUSTED,
                    f"模型 `{key}`（{getattr(selected, 'model_name', '')}）当前不可用（不自动降级）。",
                )
                self.limiter.record_error(err.error_code.value, err.message)
                raise err
            return selected, False, f"{key} ({getattr(selected, 'model_name', key)})"

        # 精确匹配 model_id / model_name / display_name / aliases
        for m in models:
            aliases_lower = {str(a).lower() for a in (getattr(m, "aliases", None) or [])}
            if (
                str(getattr(m, "model_id", "") or "").lower() == key
                or str(getattr(m, "model_name", "") or "").lower() == key
                or str(getattr(m, "display_name", "") or "").lower() == key
                or key in aliases_lower
            ):
                if not getattr(m, "is_available", True):
                    err = GeminiWebMCPError(
                        ErrorCode.QUOTA_EXHAUSTED,
                        f"指定模型 `{raw}` 当前不可用（不自动降级）。",
                    )
                    self.limiter.record_error(err.error_code.value, err.message)
                    raise err
                return m, False, str(getattr(m, "model_name", raw))

        # 最后尝试底层 client.resolve_model
        resolve_fn = getattr(self._client, "resolve_model", None) if self._client else None
        if callable(resolve_fn):
            try:
                selected = resolve_fn(raw)
                if not getattr(selected, "is_available", True):
                    err = GeminiWebMCPError(
                        ErrorCode.QUOTA_EXHAUSTED,
                        f"指定模型 `{raw}` 当前不可用（不自动降级）。",
                    )
                    self.limiter.record_error(err.error_code.value, err.message)
                    raise err
                return selected, False, str(getattr(selected, "model_name", raw))
            except ValueError:
                pass

        avail = [str(getattr(m, "model_name", "")) for m in models]
        err = GeminiWebMCPError(
            ErrorCode.UPSTREAM_CHANGED,
            f"未知模型 `{raw}`（可用模型：{avail}；支持 flash / pro / thinking / auto 或精确模型名/ID）。",
        )
        self.limiter.record_error(err.error_code.value, err.message)
        raise err

    # -----------------------------
    # 会话持久化辅助（sessions.json）
    # -----------------------------

    def _load_sessions_store(self) -> dict[str, dict[str, Any]]:
        with self._sessions_io_lock:
            data = read_json_file(self.settings.sessions_file, default={})
            if isinstance(data, dict) and isinstance(data.get("sessions"), dict):
                return {
                    str(k): dict(v)
                    for k, v in data["sessions"].items()
                    if isinstance(v, dict)
                }
            return {}

    def _save_sessions_store(self, sessions: dict[str, dict[str, Any]]) -> None:
        with self._sessions_io_lock:
            atomic_write_json(
                self.settings.sessions_file,
                {"version": 1, "sessions": sessions},
                secure=True,
            )

    async def _mutate_sessions_store(
        self,
        mutator: Callable[[dict[str, dict[str, Any]]], Any],
    ) -> Any:
        """在异步锁内重载最新 sessions.json、执行合并变更并原子落盘，避免并发丢更新。"""
        async with self._sessions_lock:
            with self._sessions_io_lock:
                sessions = self._load_sessions_store()
                result = mutator(sessions)
                self._save_sessions_store(sessions)
                return result

    def list_expired_sessions(
        self,
        ttl_days: int | None = None,
        *,
        now: datetime | None = None,
    ) -> list[dict[str, Any]]:
        """列出超过 TTL 天数的 chat 会话记录（供阶段 3 SessionJanitor 调用）。"""
        effective_ttl = self.settings.session_ttl_days if ttl_days is None else ttl_days
        cutoff = (now or _now_dt()) - timedelta(days=effective_ttl)
        sessions = self._load_sessions_store()
        expired: list[dict[str, Any]] = []
        for sid, rec in sessions.items():
            ref_dt = _parse_iso(rec.get("updated_at")) or _parse_iso(rec.get("created_at"))
            if ref_dt is not None and ref_dt < cutoff:
                item = dict(rec)
                item.setdefault("session_id", sid)
                expired.append(item)
        return expired

    async def remove_session_record(self, session_id: str) -> bool:
        """在异步锁保护下从最新 sessions.json 中原子移除指定会话条目。"""
        async with self._sessions_lock:
            with self._sessions_io_lock:
                sessions = self._load_sessions_store()
                if session_id not in sessions:
                    return False
                sessions.pop(session_id, None)
                self._save_sessions_store(sessions)
                return True

    async def _safe_delete_chat(self, cid: str) -> bool:
        """尽力删除网页端会话，失败时不阻断主流程（全程受上游重连防线与超时保护）。"""
        if not cid or self._client is None:
            return False
        delete_fn = getattr(self._client, "delete_chat", None)
        if not callable(delete_fn):
            return False
        try:
            with self._guard_upstream_init():
                await asyncio.wait_for(
                    delete_fn(cid),
                    timeout=min(30.0, self.settings.request_timeout_seconds),
                )
            return True
        except Exception:
            return False

    # -----------------------------
    # MCP 核心工具方法
    # -----------------------------

    async def ask(
        self,
        prompt: str,
        model: str | None = None,
        files: list[str] | None = None,
    ) -> dict[str, Any]:
        """单轮无痕问答：使用 temporary=True，若服务端仍生成 cid 则尽力删除，不污染网页历史。"""
        if not prompt or not prompt.strip():
            err = GeminiWebMCPError(ErrorCode.UPSTREAM_CHANGED, "prompt 不能为空。")
            self.limiter.record_error(err.error_code.value, err.message)
            raise err

        validated_files: list[Path] | None = None
        try:
            if self._guard is not None:
                inspected = self._guard.inspect_request(prompt, files, text_source="prompt")
                validated_files = inspected if files else None
            if self._guard_hook is not None:
                self._guard_hook(prompt, files)
        except GeminiWebMCPError as exc:
            self.limiter.record_error(exc.error_code.value, exc.message)
            raise

        if self._guard is None and files:
            validated_files = []
            for raw_path in files:
                p = Path(raw_path).expanduser()
                if not p.is_file():
                    err = GeminiWebMCPError(
                        ErrorCode.BLOCKED_BY_GUARD,
                        f"附件路径不存在或不是常规文件：{p.name}",
                    )
                    self.limiter.record_error(err.error_code.value, err.message)
                    raise err
                validated_files.append(p)

        # 进入限流前先快检本地上限、凭据就绪态与模型合法性，避免无效请求白耗配额与 8s 冷却
        self._precheck_daily_limit(CallCategory.ASK_CHAT)
        await self.ensure_ready()
        self.resolve_model_choice(model)

        async with self.limiter.acquire(CallCategory.ASK_CHAT):
            client = await self.ensure_ready()
            resolved_model, extended_thinking, model_label = self.resolve_model_choice(model)

            with self.track_active_request():
                output = await self._call_with_network_retry(
                    lambda: client.generate_content(
                        prompt,
                        files=validated_files,
                        model=resolved_model,
                        temporary=True,
                        extended_thinking=extended_thinking,
                    ),
                    context="ask 调用失败",
                )

                # 若响应携带 cid，尽力删除网页端会话，双保险确保用完即删
                metadata = getattr(output, "metadata", None) or []
                cid = metadata[0] if isinstance(metadata, list) and metadata else ""
                if isinstance(cid, str) and cid:
                    await self._safe_delete_chat(cid)

            result: dict[str, Any] = {
                "ok": True,
                "text": str(getattr(output, "text", "") or ""),
                "model": model_label,
            }
            thoughts = getattr(output, "thoughts", None)
            if thoughts:
                result["thoughts"] = str(thoughts)
            return result

    async def chat(
        self,
        message: str,
        session_id: str | None = None,
        model: str | None = None,
        reset: bool = False,
    ) -> dict[str, Any]:
        """多轮持久化会话：完整保存 10 槽 metadata 到 sessions.json，支持跨重启续接与 reset 重置。"""
        if not message or not message.strip():
            err = GeminiWebMCPError(ErrorCode.UPSTREAM_CHANGED, "message 不能为空。")
            self.limiter.record_error(err.error_code.value, err.message)
            raise err

        try:
            if self._guard is not None:
                self._guard.inspect_request(message, None, text_source="message")
            if self._guard_hook is not None:
                self._guard_hook(message, None)
        except GeminiWebMCPError as exc:
            self.limiter.record_error(exc.error_code.value, exc.message)
            raise

        # 进入限流前先快检本地上限、凭据就绪态与模型合法性，避免无效请求白耗配额与 8s 冷却
        self._precheck_daily_limit(CallCategory.ASK_CHAT)
        await self.ensure_ready()
        if model is not None:
            self.resolve_model_choice(model)
        elif not reset and session_id and session_id.strip():
            pre_sessions = self._load_sessions_store()
            pre_existing = pre_sessions.get(session_id.strip())
            if pre_existing and pre_existing.get("model") is not None:
                self.resolve_model_choice(pre_existing.get("model"))

        async with self.limiter.acquire(CallCategory.ASK_CHAT):
            client = await self.ensure_ready()
            sid = (session_id or "").strip() or f"s_{uuid.uuid4().hex[:12]}"
            async with self._sessions_lock:
                existing = self._load_sessions_store().get(sid)

            with self.track_active_request():
                # reset=True 时删除旧网页会话并立刻移除旧持久化条目，防止新轮失败后残留悬空 cid
                if reset and existing:
                    old_cid = existing.get("cid")
                    if isinstance(old_cid, str) and old_cid:
                        await self._safe_delete_chat(old_cid)
                    await self.remove_session_record(sid)
                    existing = None

                effective_model = model if model is not None else (existing.get("model") if existing else None)
                resolved_model, extended_thinking, model_label = self.resolve_model_choice(effective_model)

                start_kwargs: dict[str, Any] = {"model": resolved_model}
                if existing:
                    raw_meta = existing.get("metadata")
                    if isinstance(raw_meta, list) and raw_meta:
                        start_kwargs["metadata"] = list(raw_meta)
                    else:
                        if existing.get("cid"):
                            start_kwargs["cid"] = existing["cid"]
                        if existing.get("rid"):
                            start_kwargs["rid"] = existing["rid"]
                        if existing.get("rcid"):
                            start_kwargs["rcid"] = existing["rcid"]

                chat_session = client.start_chat(**start_kwargs)
                output = await self._call_with_network_retry(
                    lambda: chat_session.send_message(
                        message,
                        extended_thinking=extended_thinking,
                    ),
                    context="chat 调用失败",
                )

            now = _now_iso()
            meta_list = list(getattr(chat_session, "metadata", None) or [])
            cid = str(getattr(chat_session, "cid", "") or (meta_list[0] if len(meta_list) > 0 and meta_list[0] else ""))
            rid = str(getattr(chat_session, "rid", "") or (meta_list[1] if len(meta_list) > 1 and meta_list[1] else ""))
            rcid = str(getattr(chat_session, "rcid", "") or (meta_list[2] if len(meta_list) > 2 and meta_list[2] else ""))

            new_session_record = {
                "session_id": sid,
                "cid": cid,
                "rid": rid,
                "rcid": rcid,
                "metadata": meta_list,
                "model": effective_model,
                "resolved_model": model_label,
                "created_at": (existing.get("created_at") if existing else None) or now,
                "updated_at": now,
                "turns": int(existing.get("turns", 0)) + 1 if existing else 1,
            }
            await self._mutate_sessions_store(lambda store: store.__setitem__(sid, new_session_record))

            result: dict[str, Any] = {
                "ok": True,
                "session_id": sid,
                "text": str(getattr(output, "text", "") or ""),
                "model": model_label,
            }
            thoughts = getattr(output, "thoughts", None)
            if thoughts:
                result["thoughts"] = str(thoughts)
            return result

    async def status(
        self,
        *,
        task_counts: dict[str, int] | None = None,
        janitor_status: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """检查 Cookie 有效性、可用模型、上游额度、任务数、janitor 状态与本地限流状态（不消耗每日额度与 8s 间隔）。"""
        local_limits = self.limiter.get_status()
        sessions = self._load_sessions_store()
        active_sessions_count = len(sessions)

        counts = task_counts if task_counts is not None else self._read_task_counts_fallback()
        pending_tasks_count = int(counts.get("pending_tasks_count", 0))
        completed_tasks_count = int(counts.get("completed_tasks_count", 0))

        try:
            await self.ensure_ready()
        except GeminiWebMCPError as exc:
            local_limits = self.limiter.get_status()
            err_payload: dict[str, Any] = {
                "ok": False,
                "cookie_valid": False,
                "error_code": exc.error_code.value,
                "error": exc.message,
                "local_limits": local_limits,
                "last_error": local_limits.get("last_error"),
                "active_sessions_count": active_sessions_count,
                "pending_tasks_count": pending_tasks_count,
                "completed_tasks_count": completed_tasks_count,
            }
            if janitor_status is not None:
                err_payload["janitor"] = janitor_status
            return err_payload

        client = self._client
        bundle = self._cookie_bundle
        usage_info = getattr(client, "usage_info", None) or {}
        quotas = getattr(client, "quotas", None) or {}
        abuse_status = getattr(client, "abuse_status", None)
        account_status = getattr(client, "account_status", None)

        ok_payload: dict[str, Any] = {
            "ok": True,
            "cookie_valid": True,
            "cookie_source": bundle.source if bundle else None,
            "cookie_fingerprint": bundle.fingerprint if bundle else None,
            "session_fingerprint": bundle.session_fingerprint if bundle else None,
            "has_osid": bundle.has_osid if bundle else False,
            "account_status": getattr(account_status, "name", str(account_status)),
            "tier": usage_info.get("tier") if isinstance(usage_info, dict) else None,
            "available_models": self.describe_available_models(),
            "usage_info": usage_info,
            "quotas": quotas,
            "abuse_status": abuse_status,
            "local_limits": local_limits,
            "last_error": local_limits.get("last_error"),
            "active_sessions_count": active_sessions_count,
            "pending_tasks_count": pending_tasks_count,
            "completed_tasks_count": completed_tasks_count,
        }
        if janitor_status is not None:
            ok_payload["janitor"] = janitor_status
        return ok_payload

    def _read_task_counts_fallback(self) -> dict[str, int]:
        """直接从 tasks.json 统计任务数，供未显式传入 task_counts 的调用方兜底。"""
        try:
            data = read_json_file(self.settings.tasks_file, default={})
        except Exception:
            return {"pending_tasks_count": 0, "completed_tasks_count": 0}
        tasks_map = data.get("tasks", {}) if isinstance(data, dict) else {}
        if not isinstance(tasks_map, dict):
            return {"pending_tasks_count": 0, "completed_tasks_count": 0}
        pending = sum(1 for t in tasks_map.values() if isinstance(t, dict) and t.get("status") == "running")
        completed = sum(1 for t in tasks_map.values() if isinstance(t, dict) and t.get("status") == "completed")
        return {"pending_tasks_count": pending, "completed_tasks_count": completed}

    # -----------------------------
    # 阶段 2 (Deep Research) & 阶段 3 (Janitor) 内部复用钩子
    # -----------------------------

    async def get_raw_client(self) -> Any:
        """返回已就绪的底层 GeminiClient（供阶段 2 tasks.py 与阶段 3 janitor.py 复用）。"""
        return await self.ensure_ready()

    async def read_chat(self, cid: str, limit: int = 10) -> Any:
        """按 cid 读取网页端会话历史。"""
        client = await self.ensure_ready()
        return await self._call_with_network_retry(
            lambda: client.read_chat(cid, limit=limit),
            context="read_chat 调用失败",
        )

    async def fetch_latest_chat_response(
        self,
        cid: str,
        limit: int = 10,
        match: Callable[[Any], bool] | None = None,
    ) -> Any:
        """按 cid 拉取最新一条匹配的模型输出（供 Deep Research 跨重启取回报告）。"""
        client = await self.ensure_ready()
        return await self._call_with_network_retry(
            lambda: client.fetch_latest_chat_response(cid, limit=limit, match=match),
            context="fetch_latest_chat_response 调用失败",
        )

    async def delete_chat(self, cid: str) -> None:
        """按 cid 删除网页端会话。"""
        client = await self.ensure_ready()
        await self._call_with_network_retry(
            lambda: client.delete_chat(cid),
            context="delete_chat 调用失败",
        )
