"""本地加固 HTTP Cookie 同步桥接模块（按需开启、仅监听 127.0.0.1、只写不读）。

安全与协议设计：
1. 默认关闭，绝不在 MCP 启动时自动监听端口；仅在用户主动开启时绑定 `127.0.0.1`。
2. 配对令牌为 256-bit `secrets.token_hex(32)`，通过 `atomic_write_json(..., secure=True)`
   持久化于 `bridge.json`（POSIX 0600 / Windows icacls），加载/生成/轮换时立即注册至
   `SecretRedactor`，绝不在日志、状态或错误中泄露明文。
3. 基于纯标准库 `asyncio.start_server` 实现最小 HTTP/1.1 子集并强制安全加固：
   - 读请求头超时 5s、读请求体超时 5s；请求头上限 16 KB、请求体上限 64 KB（超限 413）；
   - 拒绝 `Transfer-Encoding`（含 chunked）及重复安全关键头；
   - `Host` 严格校验为 `127.0.0.1:<port>` 或 `localhost:<port>`（防 DNS Rebinding）；
   - `Origin` 仅允许缺省或 `chrome-extension://` / `moz-extension://` 扩展来源，其他一律 403 且无 CORS 头；
   - 白名单 `OPTIONS` 预检支持 CORS 与 Private Network Access（`Access-Control-Allow-Private-Network`）；
   - `Authorization: Bearer` 使用 `hmac.compare_digest` 恒定时间比对，连续 5 次失败锁定 60 秒（429 + Retry-After）；
   - 所有响应强制带 `Connection: close`、`Cache-Control: no-store`、`X-Content-Type-Options: nosniff` 并立即关闭连接；
   - 严格只写不读：仅暴露 `OPTIONS`、`GET /api/v1/health` 与 `POST /api/v1/cookies/sync`，绝不提供读取 Cookie 的端点。
4. 支持三种关闭模式：`auto_10m`（默认 600 秒自动关闭）、`once`（首次同步落盘并刷出响应后立即关闭）、`manual`（手动常驻）。
"""

from __future__ import annotations

import asyncio
import copy
import errno
import hmac
import json
import logging
import math
import re
import secrets
import time
from collections import deque
from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta, timezone
from http import HTTPStatus
from pathlib import Path
from typing import Any

from gemini_web_mcp import __version__
from gemini_web_mcp.config import (
    GeminiWebMCPError,
    SecretRedactor,
    Settings,
    atomic_write_json,
    read_json_file,
    sha256_prefix,
)

logger = logging.getLogger(__name__)

# 严格仅绑定本机回环地址，绝不暴露至局域网或公网
BRIDGE_HOST = "127.0.0.1"
DEFAULT_BRIDGE_PORT = 18971

VALID_BRIDGE_MODES = frozenset({"auto_10m", "once", "manual"})
DEFAULT_BRIDGE_MODE = "auto_10m"
DEFAULT_AUTO_TIMEOUT_SECONDS = 600.0

HEADER_READ_TIMEOUT_SECONDS = 5.0
BODY_READ_TIMEOUT_SECONDS = 5.0
MAX_HEADER_BYTES = 16 * 1024
MAX_BODY_BYTES = 65_536

MAX_FAILED_AUTH_ATTEMPTS = 5
AUTH_LOCKOUT_SECONDS = 60.0
MAX_SYNC_HISTORY = 20

# 允许的浏览器扩展 Origin 格式：chrome-extension://<id> 或 moz-extension://<uuid>（禁止空白/路径/查询串）
_EXTENSION_ORIGIN_RE = re.compile(r"^(?:chrome|moz)-extension://[A-Za-z0-9._-]+$")
# 合法 HTTP header 名称字符集（RFC 9110 tchar）
_HEADER_NAME_RE = re.compile(r"^[!#$%&'*+\-.^_`|~0-9A-Za-z]+$")
# 严禁重复出现的安全敏感请求头（防止请求走私与解析歧义）
_SINGLETON_HEADERS = frozenset(
    {"host", "origin", "authorization", "content-length", "transfer-encoding"}
)
# 仅允许十六进制或短标识指纹字符，避免日志或历史注入异常字符
_FINGERPRINT_CLEAN_RE = re.compile(r"^[A-Za-z0-9_-]{4,64}$")

SyncCookiesCallback = Callable[..., Awaitable[dict[str, Any]]]


class BridgeError(RuntimeError):
    """本地同步桥接运行异常（携带结构化错误码与脱敏消息）。"""

    def __init__(self, message: str, *, code: str = "BRIDGE_ERROR") -> None:
        self.code = code
        self.message = message
        super().__init__(message)


class BridgePortInUseError(OSError):
    """本地桥接端口被占用异常（兼容 OSError 捕获并提供友好中文指引）。"""

    def __init__(self, port: int, message: str) -> None:
        self.port = port
        self.code = "BRIDGE_PORT_IN_USE"
        self.message = message
        super().__init__(errno.EADDRINUSE, message)

    def __str__(self) -> str:
        return self.message


def _now_dt() -> datetime:
    return datetime.now(timezone.utc).astimezone()


def _now_iso(now: datetime | None = None) -> str:
    return (now or _now_dt()).isoformat(timespec="seconds")


def _extract_settings_port(settings: Settings) -> int:
    """兼容读取 Settings.bridge_port（默认 18971）。"""
    raw = getattr(settings, "bridge_port", DEFAULT_BRIDGE_PORT)
    try:
        port = int(raw)
    except (TypeError, ValueError):
        return DEFAULT_BRIDGE_PORT
    return port if 0 <= port <= 65535 else DEFAULT_BRIDGE_PORT


def _extract_bridge_file(settings: Settings) -> Path:
    """兼容读取 Settings.bridge_file（默认 home_dir/bridge.json）。"""
    path = getattr(settings, "bridge_file", None)
    if isinstance(path, Path):
        return path
    return settings.home_dir / "bridge.json"


def _is_valid_extension_origin(origin: str) -> bool:
    """校验 Origin 是否属于受信任的浏览器扩展协议（严禁空白与控制字符）。"""
    if not origin or any(ch.isspace() or ord(ch) < 0x20 or ord(ch) == 0x7F for ch in origin):
        return False
    return bool(_EXTENSION_ORIGIN_RE.fullmatch(origin))


def _sanitize_fingerprint(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    cleaned = value.strip()
    if not cleaned or not _FINGERPRINT_CLEAN_RE.fullmatch(cleaned):
        return None
    return cleaned


def _sanitize_short_label(value: Any, *, max_len: int = 32) -> str | None:
    if not isinstance(value, str):
        return None
    cleaned = re.sub(r"[\r\n\t\x00-\x1f\x7f]+", " ", value).strip()
    if not cleaned:
        return None
    return cleaned[:max_len]


def _is_port_in_use_oserror(exc: OSError) -> bool:
    """判断 OSError 是否为跨平台端口占用（POSIX EADDRINUSE / Windows 10048）。"""
    if exc.errno in {errno.EADDRINUSE, 10048}:
        return True
    if getattr(exc, "winerror", None) == 10048:
        return True
    return False


class _HttpRequestParseError(Exception):
    """HTTP 请求解析/限流阶段内部异常，直接映射为标准 HTTP 状态码响应。"""

    def __init__(
        self,
        status: int,
        message: str,
        *,
        error_code: str = "BAD_REQUEST",
        extra_headers: dict[str, str] | None = None,
    ) -> None:
        self.status = status
        self.message = message
        self.error_code = error_code
        self.extra_headers = extra_headers or {}
        super().__init__(message)


class LocalCookieBridge:
    """按需开启的本地加固 HTTP Cookie 同步桥接服务。"""

    def __init__(
        self,
        settings: Settings,
        redactor: SecretRedactor,
        *,
        on_sync_cookies: SyncCookiesCallback | None = None,
        mode: str = DEFAULT_BRIDGE_MODE,
        timeout_seconds: float = DEFAULT_AUTO_TIMEOUT_SECONDS,
        header_timeout_seconds: float = HEADER_READ_TIMEOUT_SECONDS,
        body_timeout_seconds: float = BODY_READ_TIMEOUT_SECONDS,
        max_header_bytes: int = MAX_HEADER_BYTES,
        max_body_bytes: int = MAX_BODY_BYTES,
        max_failed_attempts: int = MAX_FAILED_AUTH_ATTEMPTS,
        lockout_seconds: float = AUTH_LOCKOUT_SECONDS,
        clock: Callable[[], float] | None = None,
    ) -> None:
        if mode not in VALID_BRIDGE_MODES:
            raise ValueError(
                f"不支持的桥接关闭模式：{mode!r}，可选值：{sorted(VALID_BRIDGE_MODES)}"
            )
        if timeout_seconds <= 0:
            raise ValueError("timeout_seconds 必须大于 0。")

        self._settings = settings
        self._redactor = redactor
        self._on_sync_cookies = on_sync_cookies
        self._mode: str = mode
        self._timeout_seconds: float = float(timeout_seconds)
        self._header_timeout_seconds: float = max(0.05, float(header_timeout_seconds))
        self._body_timeout_seconds: float = max(0.05, float(body_timeout_seconds))
        self._max_header_bytes: int = max(512, int(max_header_bytes))
        self._max_body_bytes: int = max(256, int(max_body_bytes))
        self._max_failed_attempts: int = max(1, int(max_failed_attempts))
        self._lockout_seconds: float = max(0.1, float(lockout_seconds))
        self._clock: Callable[[], float] = clock or time.monotonic

        self._configured_port: int = _extract_settings_port(settings)
        self._bound_port: int | None = None
        self._bridge_file: Path = _extract_bridge_file(settings)

        self._lifecycle_lock = asyncio.Lock()
        self._server: asyncio.AbstractServer | None = None
        self._running: bool = False
        self._generation: int = 0
        self._auto_close_task: asyncio.Task[None] | None = None
        self._closing_tasks: set[asyncio.Task[Any]] = set()

        self._started_at_iso: str | None = None
        self._expires_at_mono: float | None = None
        self._expires_at_iso: str | None = None

        # Token 内存态（明文仅保存在此私有字段并已向 redactor 注册，绝不进入日志/状态）
        self._token: str | None = None
        self._token_rotated_at: str | None = None

        # 鉴权失败计数与锁定状态
        self._failed_attempts: int = 0
        self._locked_until_mono: float | None = None
        self._locked_until_iso: str | None = None

        # 脱敏同步历史与最近错误
        self._sync_history: deque[dict[str, Any]] = deque(maxlen=MAX_SYNC_HISTORY)
        self._last_sync: dict[str, Any] | None = None
        self._last_synced_fingerprint: str | None = None
        self._last_error: str | None = None

        # 仅尝试加载已有 bridge.json（不主动开启监听，也不强行创建文件）
        self._load_existing_token()

    # -----------------------------
    # 基础属性与配置联动
    # -----------------------------

    @property
    def is_running(self) -> bool:
        return self._running and self._server is not None

    @property
    def bound_port(self) -> int | None:
        return self._bound_port if self.is_running else None

    @property
    def effective_port(self) -> int:
        """运行中返回当前实际绑定端口，未运行时返回配置端口。"""
        if self.is_running and self._bound_port is not None:
            return self._bound_port
        return self._configured_port

    @property
    def mode(self) -> str:
        return self._mode

    def set_sync_callback(self, callback: SyncCookiesCallback) -> None:
        """设置或替换收到 Cookie 同步请求后的异步落盘/校验回调。"""
        self._on_sync_cookies = callback

    def update_settings(self, new_settings: Settings) -> dict[str, Any]:
        """更新桥接配置：未运行时立即采用新 bridge_port，运行中保留当前端口直到下次重启。"""
        old_file = self._bridge_file
        self._settings = new_settings
        self._configured_port = _extract_settings_port(new_settings)
        self._bridge_file = _extract_bridge_file(new_settings)
        if self._bridge_file != old_file:
            self._token = None
            self._token_rotated_at = None
            self._load_existing_token()
        return self.get_status()

    # -----------------------------
    # Token 持久化、脱敏注册与轮换
    # -----------------------------

    def _load_existing_token(self) -> bool:
        """若 bridge.json 已存在且合法，则加载 Token 并立即向 redactor 注册脱敏。"""
        try:
            raw = read_json_file(self._bridge_file, default=None)
        except (OSError, json.JSONDecodeError) as exc:
            safe_err = self._redactor.redact(f"{type(exc).__name__}: {exc}")
            logger.warning("读取桥接令牌文件失败，将在需要时重新生成：%s", safe_err)
            return False

        if not isinstance(raw, dict):
            return False

        token = raw.get("token")
        if not isinstance(token, str) or len(token.strip()) < 32:
            return False

        cleaned = token.strip()
        self._token = cleaned
        self._redactor.register(cleaned)
        rotated_at = raw.get("rotated_at") or raw.get("created_at")
        self._token_rotated_at = str(rotated_at) if isinstance(rotated_at, str) and rotated_at else None
        return True

    def _persist_token(self, token: str, *, created_at: str | None = None, rotated_at: str) -> None:
        """使用 0600/icacls 原子持久化 Token 至 bridge.json，并立即注册脱敏。"""
        self._redactor.register(token)
        payload = {
            "version": 1,
            "token": token,
            "created_at": created_at or rotated_at,
            "rotated_at": rotated_at,
        }
        atomic_write_json(self._bridge_file, payload, secure=True)
        self._token = token
        self._token_rotated_at = rotated_at

    def ensure_token(self) -> str:
        """确保存在持久化 256-bit 配对 Token（若尚未生成则立即生成落盘）。"""
        if self._token:
            self._redactor.register(self._token)
            return self._token
        if self._load_existing_token() and self._token:
            return self._token

        now_iso = _now_iso()
        new_token = secrets.token_hex(32)
        self._persist_token(new_token, created_at=now_iso, rotated_at=now_iso)
        return new_token

    def get_pairing_payload(self) -> dict[str, Any]:
        """生成扩展配对 JSON 载荷（仅限显式配对复制/查看调用，严禁混入常规状态快照）。"""
        token = self.ensure_token()
        return {
            "v": 1,
            "url": f"http://{BRIDGE_HOST}:{self.effective_port}",
            "token": token,
        }

    def rotate_token(self) -> dict[str, Any]:
        """轮换 256-bit 配对 Token，持久化落盘并仅返回脱敏状态字典。"""
        old_token = self._token
        created_at: str | None = None
        try:
            existing = read_json_file(self._bridge_file, default=None)
            if isinstance(existing, dict) and isinstance(existing.get("created_at"), str):
                created_at = existing["created_at"]
        except (OSError, json.JSONDecodeError):
            created_at = None

        new_token = secrets.token_hex(32)
        while new_token == old_token:
            new_token = secrets.token_hex(32)

        now_iso = _now_iso()
        self._persist_token(new_token, created_at=created_at or now_iso, rotated_at=now_iso)
        return self.get_status()

    # -----------------------------
    # 生命周期与三种关闭模式管理
    # -----------------------------

    def _cancel_auto_close_timer(self) -> None:
        task = self._auto_close_task
        self._auto_close_task = None
        self._expires_at_mono = None
        self._expires_at_iso = None
        if task is not None and not task.done():
            task.cancel()

    def _schedule_auto_close_timer(self, timeout_seconds: float, generation: int) -> None:
        self._cancel_auto_close_timer()
        now_mono = self._clock()
        self._expires_at_mono = now_mono + timeout_seconds
        self._expires_at_iso = _now_iso(_now_dt() + timedelta(seconds=timeout_seconds))

        async def _timer_worker() -> None:
            try:
                await asyncio.sleep(timeout_seconds)
            except asyncio.CancelledError:
                return
            # 仅当仍属于同一启动代次且处于 auto_10m 模式时执行自动关闭
            if self._generation == generation and self._running and self._mode == "auto_10m":
                await self.stop(reason="auto_10m_timeout")

        self._auto_close_task = asyncio.create_task(
            _timer_worker(),
            name=f"gemini-web-bridge-auto-close-{generation}",
        )

    async def start(
        self,
        *,
        mode: str | None = None,
        timeout_seconds: float | None = None,
        port: int | None = None,
    ) -> dict[str, Any]:
        """按需启动仅监听 127.0.0.1 的本地同步通道。"""
        if mode is not None and mode not in VALID_BRIDGE_MODES:
            raise ValueError(
                f"不支持的桥接关闭模式：{mode!r}，可选值：{sorted(VALID_BRIDGE_MODES)}"
            )
        if timeout_seconds is not None and timeout_seconds <= 0:
            raise ValueError("timeout_seconds 必须大于 0。")

        async with self._lifecycle_lock:
            if mode is not None:
                self._mode = mode
            effective_timeout = (
                float(timeout_seconds) if timeout_seconds is not None else self._timeout_seconds
            )

            if self.is_running:
                if self._mode == "auto_10m":
                    self._schedule_auto_close_timer(effective_timeout, self._generation)
                else:
                    self._cancel_auto_close_timer()
                return self.get_status()

            # 启动前确保 256-bit Token 已持久化并注册脱敏
            self.ensure_token()

            target_port = self._configured_port if port is None else int(port)
            try:
                server = await asyncio.start_server(
                    self._handle_client,
                    host=BRIDGE_HOST,
                    port=target_port,
                )
            except OSError as exc:
                if _is_port_in_use_oserror(exc):
                    friendly_msg = (
                        f"本地同步通道端口 {target_port} 已被占用"
                        "（可能已由另一个 Antigravity 窗口的 gemini-web MCP 实例开启）。"
                        "建议在已开启通道的对应面板中直接操作，或在「常用运行参数」中调整 bridge_port 后重试。"
                    )
                    self._last_error = self._redactor.redact(friendly_msg)
                    raise BridgePortInUseError(target_port, friendly_msg) from exc

                safe_err = self._redactor.redact(f"{type(exc).__name__}: {exc}")
                friendly_msg = f"无法在 {BRIDGE_HOST}:{target_port} 启动本地同步通道：{safe_err}"
                self._last_error = friendly_msg
                raise BridgeError(friendly_msg, code="BRIDGE_START_FAILED") from exc

            bound_port = target_port
            if server.sockets:
                sockname = server.sockets[0].getsockname()
                if isinstance(sockname, tuple) and len(sockname) >= 2:
                    bound_port = int(sockname[1])

            self._generation += 1
            self._server = server
            self._bound_port = bound_port
            self._running = True
            self._started_at_iso = _now_iso()
            self._last_error = None

            if self._mode == "auto_10m":
                self._schedule_auto_close_timer(effective_timeout, self._generation)
            else:
                self._cancel_auto_close_timer()

            return self.get_status()

    def _begin_close_server_sync(self) -> asyncio.AbstractServer | None:
        """同步立即停止接收新连接并清理运行态（供 once 模式与 stop 复用，避免自等死锁）。"""
        self._generation += 1
        self._cancel_auto_close_timer()
        server = self._server
        self._server = None
        self._running = False
        self._bound_port = None
        self._started_at_iso = None
        if server is not None:
            try:
                server.close()
            except Exception:
                pass
        return server

    def _schedule_server_wait_closed(self, server: asyncio.AbstractServer) -> None:
        """后台等待 server.wait_closed() 完成并跟踪任务，便于 stop() 优雅收尾。"""

        async def _wait_closed() -> None:
            try:
                await server.wait_closed()
            except Exception:
                pass

        task = asyncio.create_task(_wait_closed(), name="gemini-web-bridge-wait-closed")
        self._closing_tasks.add(task)
        task.add_done_callback(self._closing_tasks.discard)

    async def stop(self, *, reason: str | None = None) -> dict[str, Any]:
        """停止本地同步通道并优雅回收监听套接字与定时任务。"""
        _ = reason
        async with self._lifecycle_lock:
            server = self._begin_close_server_sync()
            if server is not None:
                try:
                    await server.wait_closed()
                except Exception:
                    pass
            if self._closing_tasks:
                pending = list(self._closing_tasks)
                await asyncio.gather(*pending, return_exceptions=True)
            return self.get_status()

    def set_mode(
        self,
        mode: str,
        *,
        timeout_seconds: float | None = None,
    ) -> dict[str, Any]:
        """切换通道关闭模式；运行中切换至 auto_10m 时立即重新计时。"""
        if mode not in VALID_BRIDGE_MODES:
            raise ValueError(
                f"不支持的桥接关闭模式：{mode!r}，可选值：{sorted(VALID_BRIDGE_MODES)}"
            )
        if timeout_seconds is not None and timeout_seconds <= 0:
            raise ValueError("timeout_seconds 必须大于 0。")

        self._mode = mode
        if timeout_seconds is not None:
            self._timeout_seconds = float(timeout_seconds)

        if self.is_running:
            if self._mode == "auto_10m":
                self._schedule_auto_close_timer(self._timeout_seconds, self._generation)
            else:
                self._cancel_auto_close_timer()

        return self.get_status()

    # -----------------------------
    # 锁定状态与全脱敏状态快照
    # -----------------------------

    def _refresh_lockout_state(self, now: float | None = None) -> float:
        """刷新锁定状态，返回剩余锁定秒数（未锁定为 0.0）。"""
        current = self._clock() if now is None else now
        if self._locked_until_mono is None:
            return 0.0
        remaining = self._locked_until_mono - current
        if remaining <= 0.0:
            self._locked_until_mono = None
            self._locked_until_iso = None
            self._failed_attempts = 0
            return 0.0
        return remaining

    def get_status(self) -> dict[str, Any]:
        """返回全脱敏通道状态字典（绝不包含 Token 或 Cookie 明文）。"""
        now = self._clock()
        lockout_rem = self._refresh_lockout_state(now)
        lockout_rem_int = int(math.ceil(lockout_rem)) if lockout_rem > 0 else 0

        remaining_seconds: int | None = None
        expires_at: str | None = None
        if self.is_running and self._mode == "auto_10m" and self._expires_at_mono is not None:
            rem = max(0.0, self._expires_at_mono - now)
            remaining_seconds = int(math.ceil(rem))
            expires_at = self._expires_at_iso

        has_token = bool(self._token)
        token_fp = sha256_prefix(self._token, 12) if self._token else None

        safe_last_sync = (
            self._redactor.redact_value(copy.deepcopy(self._last_sync))
            if self._last_sync is not None
            else None
        )
        safe_history = [
            self._redactor.redact_value(copy.deepcopy(item))
            for item in self._sync_history
        ]
        safe_last_error = (
            self._redactor.redact(self._last_error) if self._last_error else None
        )

        port_restart_pending = bool(
            self.is_running
            and self._bound_port is not None
            and self._bound_port != self._configured_port
        )
        effective_port = self.effective_port

        return {
            "running": self.is_running,
            "host": BRIDGE_HOST,
            "port": effective_port,
            "url": f"http://{BRIDGE_HOST}:{effective_port}",
            "configured_port": self._configured_port,
            "port_restart_pending": port_restart_pending,
            "pending_port_change": self._configured_port if port_restart_pending else None,
            "mode": self._mode,
            "started_at": self._started_at_iso if self.is_running else None,
            "expires_at": expires_at,
            "remaining_seconds": remaining_seconds,
            "has_token": has_token,
            "token_fingerprint": token_fp,
            "token_rotated_at": self._token_rotated_at if has_token else None,
            "locked_until": self._locked_until_iso if lockout_rem > 0 else None,
            "failed_attempts": self._failed_attempts,
            "lockout_remaining_seconds": lockout_rem_int,
            "last_sync": safe_last_sync,
            "sync_history": safe_history,
            "last_error": safe_last_error,
        }

    # -----------------------------
    # 加固 HTTP/1.1 协议处理
    # -----------------------------

    async def _read_headers(
        self,
        reader: asyncio.StreamReader,
    ) -> tuple[bytes, bytearray] | None:
        """在严格超时与 16 KB 上限内读取 HTTP 请求头；若对端空连接关闭返回 None。"""
        deadline = self._clock() + self._header_timeout_seconds
        buf = bytearray()

        while True:
            sep_idx = buf.find(b"\r\n\r\n")
            if sep_idx != -1:
                if sep_idx + 4 > self._max_header_bytes:
                    raise _HttpRequestParseError(
                        431,
                        "请求头超过 16 KB 安全上限。",
                        error_code="HEADER_TOO_LARGE",
                    )
                return bytes(buf[:sep_idx]), bytearray(buf[sep_idx + 4 :])

            if len(buf) > self._max_header_bytes:
                raise _HttpRequestParseError(
                    431,
                    "请求头超过 16 KB 安全上限。",
                    error_code="HEADER_TOO_LARGE",
                )

            remaining = deadline - self._clock()
            if remaining <= 0:
                raise _HttpRequestParseError(
                    408,
                    "读取 HTTP 请求头超时。",
                    error_code="HEADER_TIMEOUT",
                )

            try:
                chunk = await asyncio.wait_for(reader.read(4096), timeout=remaining)
            except asyncio.TimeoutError as exc:
                raise _HttpRequestParseError(
                    408,
                    "读取 HTTP 请求头超时。",
                    error_code="HEADER_TIMEOUT",
                ) from exc

            if not chunk:
                if not buf:
                    return None
                raise _HttpRequestParseError(
                    400,
                    "HTTP 请求头不完整。",
                    error_code="INCOMPLETE_REQUEST",
                )

            buf.extend(chunk)

    def _parse_header_block(
        self,
        raw_header_bytes: bytes,
    ) -> tuple[str, str, str, dict[str, str]]:
        """解析请求行与请求头（拒绝重复安全关键头、非法字符与 Transfer-Encoding）。"""
        try:
            text = raw_header_bytes.decode("latin-1")
        except UnicodeDecodeError as exc:
            raise _HttpRequestParseError(400, "请求头编码无效。") from exc

        lines = text.split("\r\n")
        if not lines or not lines[0]:
            raise _HttpRequestParseError(400, "缺少 HTTP 请求行。")

        request_line_parts = lines[0].split(" ")
        if len(request_line_parts) != 3:
            raise _HttpRequestParseError(400, "HTTP 请求行格式无效。")

        method, target, version = request_line_parts
        if not method or not method.isalpha() or not method.isupper():
            raise _HttpRequestParseError(400, "HTTP 方法无效。")

        if version not in {"HTTP/1.1", "HTTP/1.0"}:
            raise _HttpRequestParseError(
                505,
                "仅支持 HTTP/1.1 协议。",
                error_code="HTTP_VERSION_NOT_SUPPORTED",
            )

        if not target.startswith("/") or any(
            ch.isspace() or ord(ch) < 0x20 or ord(ch) == 0x7F for ch in target
        ):
            raise _HttpRequestParseError(400, "请求路径无效。")

        path = target.split("?", 1)[0]

        headers: dict[str, str] = {}
        for line in lines[1:]:
            if not line:
                continue
            if ":" not in line:
                raise _HttpRequestParseError(400, "请求头缺少冒号分隔符。")
            raw_name, raw_value = line.split(":", 1)
            if not _HEADER_NAME_RE.fullmatch(raw_name):
                raise _HttpRequestParseError(400, "请求头名称包含非法字符。")
            if "\r" in raw_value or "\n" in raw_value or "\x00" in raw_value:
                raise _HttpRequestParseError(400, "请求头值包含非法控制字符。")

            name = raw_name.lower()
            value = raw_value.strip(" \t")
            if name in _SINGLETON_HEADERS and name in headers:
                raise _HttpRequestParseError(400, f"禁止重复发送请求头：{name}。")
            if name in headers:
                headers[name] = f"{headers[name]}, {value}"
            else:
                headers[name] = value

        if "transfer-encoding" in headers:
            raise _HttpRequestParseError(
                400,
                "本地同步通道不支持 Transfer-Encoding（含 chunked），请提供固定 Content-Length。",
                error_code="UNSUPPORTED_TRANSFER_ENCODING",
            )

        return method, path, version, headers

    async def _read_body(
        self,
        reader: asyncio.StreamReader,
        leftover: bytearray,
        content_length: int,
    ) -> bytes:
        """在严格超时与 64 KB 上限内读取固定长度请求体。"""
        if content_length > self._max_body_bytes:
            raise _HttpRequestParseError(
                413,
                f"请求体超过 {self._max_body_bytes} 字节上限。",
                error_code="PAYLOAD_TOO_LARGE",
            )

        deadline = self._clock() + self._body_timeout_seconds
        buf = bytearray(leftover[:content_length])

        while len(buf) < content_length:
            remaining = deadline - self._clock()
            if remaining <= 0:
                raise _HttpRequestParseError(
                    408,
                    "读取 HTTP 请求体超时。",
                    error_code="BODY_TIMEOUT",
                )
            to_read = min(8192, content_length - len(buf))
            try:
                chunk = await asyncio.wait_for(reader.read(to_read), timeout=remaining)
            except asyncio.TimeoutError as exc:
                raise _HttpRequestParseError(
                    408,
                    "读取 HTTP 请求体超时。",
                    error_code="BODY_TIMEOUT",
                ) from exc

            if not chunk:
                raise _HttpRequestParseError(
                    400,
                    "HTTP 请求体提前结束，未达到 Content-Length 指定长度。",
                    error_code="INCOMPLETE_BODY",
                )
            buf.extend(chunk)

        return bytes(buf[:content_length])

    def _validate_host_header(self, headers: dict[str, str]) -> bool:
        """严格校验 Host 头，防御 DNS Rebinding。"""
        host = headers.get("host")
        if not host:
            return False
        bound_port = self._bound_port if self._bound_port is not None else self._configured_port
        allowed = {f"127.0.0.1:{bound_port}", f"localhost:{bound_port}"}
        return host.strip().lower() in allowed

    def _validate_origin_header(self, headers: dict[str, str]) -> tuple[bool, str | None]:
        """校验 Origin：允许缺省或扩展白名单；返回 `(是否合法, 合法扩展 Origin)`。"""
        if "origin" not in headers:
            return True, None
        origin = headers["origin"]
        if _is_valid_extension_origin(origin):
            return True, origin
        return False, None

    def _authenticate_bearer(
        self,
        headers: dict[str, str],
    ) -> tuple[bool, int, dict[str, Any], dict[str, str]]:
        """执行 Bearer Token 恒定时间鉴权与连续失败锁定。"""
        now = self._clock()
        lockout_rem = self._refresh_lockout_state(now)
        if lockout_rem > 0:
            retry_after = max(1, int(math.ceil(lockout_rem)))
            return (
                False,
                429,
                {
                    "ok": False,
                    "error_code": "BRIDGE_LOCKED",
                    "error": f"连续鉴权失败次数过多，通道已锁定，请 {retry_after} 秒后再试。",
                    "retry_after": retry_after,
                },
                {"Retry-After": str(retry_after)},
            )

        expected_token = self._token
        auth_header = headers.get("authorization", "")
        provided_token: str | None = None
        if auth_header:
            parts = auth_header.split(" ")
            if len(parts) == 2 and parts[0].lower() == "bearer" and parts[1]:
                provided_token = parts[1]

        if (
            expected_token is not None
            and provided_token is not None
            and hmac.compare_digest(
                provided_token.encode("utf-8"),
                expected_token.encode("utf-8"),
            )
        ):
            # 鉴权成功，清零失败计数与锁定态
            self._failed_attempts = 0
            self._locked_until_mono = None
            self._locked_until_iso = None
            return True, 200, {}, {}

        # 鉴权失败，递增计数并在达到阈值时锁定 60 秒
        self._failed_attempts += 1
        if self._failed_attempts >= self._max_failed_attempts:
            self._locked_until_mono = now + self._lockout_seconds
            self._locked_until_iso = _now_iso(
                _now_dt() + timedelta(seconds=self._lockout_seconds)
            )
            retry_after = max(1, int(math.ceil(self._lockout_seconds)))
            self._last_error = (
                f"连续 {self._failed_attempts} 次 Bearer Token 鉴权失败，"
                f"通道已锁定 {retry_after} 秒。"
            )
        else:
            self._last_error = f"Bearer Token 鉴权失败（连续第 {self._failed_attempts} 次）。"

        return (
            False,
            401,
            {
                "ok": False,
                "error_code": "UNAUTHORIZED",
                "error": "鉴权失败：Bearer Token 缺失或无效。",
            },
            {"WWW-Authenticate": 'Bearer realm="gemini-web-mcp"'},
        )

    def _record_sync_history(self, record: dict[str, Any]) -> None:
        safe_record = self._redactor.redact_value(record)
        self._sync_history.appendleft(safe_record)
        self._last_sync = safe_record

    async def _handle_cookies_sync(
        self,
        body_bytes: bytes,
    ) -> tuple[int, dict[str, Any], bool]:
        """处理 POST /api/v1/cookies/sync，返回 `(status, body_dict, should_close_once)`。"""
        if self._on_sync_cookies is None:
            return (
                503,
                {
                    "ok": False,
                    "error_code": "BRIDGE_NOT_READY",
                    "error": "Cookie 同步处理回调未就绪。",
                },
                False,
            )

        try:
            body_text = body_bytes.decode("utf-8")
        except UnicodeDecodeError:
            return (
                400,
                {
                    "ok": False,
                    "error_code": "INVALID_ENCODING",
                    "error": "请求体必须为有效 UTF-8 编码。",
                },
                False,
            )

        try:
            payload = json.loads(body_text)
        except json.JSONDecodeError:
            return (
                400,
                {
                    "ok": False,
                    "error_code": "INVALID_JSON",
                    "error": "请求体不是合法的 JSON。",
                },
                False,
            )

        trigger = "manual"
        browser = "unknown"
        store_id_hash: str | None = None
        req_new_fp: str | None = None
        req_old_fp: str | None = None
        allow_partial = False
        raw_cookie_text: str

        if isinstance(payload, dict) and "cookies" in payload:
            raw_trigger = _sanitize_short_label(payload.get("trigger"), max_len=16)
            if raw_trigger in {"manual", "auto"}:
                trigger = raw_trigger
            browser = _sanitize_short_label(payload.get("browser"), max_len=32) or "extension"
            store_id_hash = _sanitize_short_label(payload.get("store_id_hash"), max_len=32)
            req_new_fp = _sanitize_fingerprint(payload.get("session_fingerprint"))
            req_old_fp = _sanitize_fingerprint(payload.get("previous_fingerprint"))
            allow_partial = bool(payload.get("allow_partial", False))

            cookies_field = payload["cookies"]
            if isinstance(cookies_field, str):
                raw_cookie_text = cookies_field
            elif isinstance(cookies_field, (list, dict)):
                raw_cookie_text = json.dumps(cookies_field, ensure_ascii=False)
            else:
                return (
                    400,
                    {
                        "ok": False,
                        "error_code": "INVALID_PAYLOAD",
                        "error": "同步信封中的 cookies 字段必须为列表、对象或字符串。",
                    },
                    False,
                )
        elif isinstance(payload, dict) and isinstance(payload.get("raw_text"), str):
            raw_trigger = _sanitize_short_label(payload.get("trigger"), max_len=16)
            if raw_trigger in {"manual", "auto"}:
                trigger = raw_trigger
            browser = _sanitize_short_label(payload.get("browser"), max_len=32) or "direct"
            store_id_hash = _sanitize_short_label(payload.get("store_id_hash"), max_len=32)
            req_new_fp = _sanitize_fingerprint(payload.get("session_fingerprint"))
            req_old_fp = _sanitize_fingerprint(payload.get("previous_fingerprint"))
            allow_partial = bool(payload.get("allow_partial", False))
            raw_cookie_text = payload["raw_text"]
        elif isinstance(payload, (list, dict)):
            # 兼容直接提交 Cookie-Editor 列表或键值对 JSON
            browser = "direct"
            raw_cookie_text = body_text
        else:
            return (
                400,
                {
                    "ok": False,
                    "error_code": "INVALID_PAYLOAD",
                    "error": "请求体必须为 Cookie 同步信封对象或标准 Cookie JSON。",
                },
                False,
            )

        now_iso = _now_iso()
        old_fp = req_old_fp or self._last_synced_fingerprint
        source_label = f"bridge:{browser}:{trigger}"

        try:
            result = await self._on_sync_cookies(
                raw_cookie_text,
                allow_partial=allow_partial,
                source_label=source_label,
            )
        except GeminiWebMCPError as exc:
            err_dict = exc.to_dict(self._redactor)
            safe_err = str(err_dict.get("error", "Cookie 校验或保存失败。"))
            self._last_error = safe_err
            self._record_sync_history(
                {
                    "at": now_iso,
                    "trigger": trigger,
                    "browser": browser,
                    "store_id_hash": store_id_hash,
                    "old_fingerprint": old_fp,
                    "new_fingerprint": req_new_fp,
                    "ok": False,
                    "saved": False,
                    "online_verified": False,
                    "verification_deferred": False,
                    "result": "failed",
                    "error": safe_err,
                }
            )
            return 400, err_dict, False
        except ValueError as exc:
            safe_err = self._redactor.redact(str(exc))
            self._last_error = safe_err
            self._record_sync_history(
                {
                    "at": now_iso,
                    "trigger": trigger,
                    "browser": browser,
                    "store_id_hash": store_id_hash,
                    "old_fingerprint": old_fp,
                    "new_fingerprint": req_new_fp,
                    "ok": False,
                    "saved": False,
                    "online_verified": False,
                    "verification_deferred": False,
                    "result": "failed",
                    "error": safe_err,
                }
            )
            return (
                400,
                {
                    "ok": False,
                    "saved": False,
                    "error_code": "INVALID_COOKIES",
                    "error": safe_err,
                },
                False,
            )
        except Exception as exc:
            safe_err = self._redactor.redact(f"{type(exc).__name__}: {exc}")
            self._last_error = safe_err
            self._record_sync_history(
                {
                    "at": now_iso,
                    "trigger": trigger,
                    "browser": browser,
                    "store_id_hash": store_id_hash,
                    "old_fingerprint": old_fp,
                    "new_fingerprint": req_new_fp,
                    "ok": False,
                    "saved": False,
                    "online_verified": False,
                    "verification_deferred": False,
                    "result": "failed",
                    "error": safe_err,
                }
            )
            return (
                500,
                {
                    "ok": False,
                    "saved": False,
                    "error_code": "SYNC_INTERNAL_ERROR",
                    "error": f"同步处理异常：{safe_err}",
                },
                False,
            )

        if not isinstance(result, dict):
            result = {"ok": False, "saved": False, "error": "同步回调返回格式无效。"}

        saved = bool(result.get("saved", result.get("ok", False)))
        ok_flag = bool(result.get("ok", saved))
        online_verified = bool(result.get("online_verified", False))
        verification_deferred = bool(result.get("verification_deferred", False))
        summary = result.get("summary") if isinstance(result.get("summary"), dict) else {}
        new_fp = (
            _sanitize_fingerprint(summary.get("session_fingerprint"))
            or _sanitize_fingerprint(result.get("session_fingerprint"))
            or req_new_fp
        )
        raw_online_err = result.get("online_error") or (None if saved else result.get("error"))
        safe_online_err = self._redactor.redact(str(raw_online_err)) if raw_online_err else None

        if saved and online_verified:
            outcome = "saved_and_verified"
        elif saved and verification_deferred:
            outcome = "saved_verification_deferred"
        elif saved:
            outcome = "saved_unverified"
        else:
            outcome = "failed"

        self._record_sync_history(
            {
                "at": now_iso,
                "trigger": trigger,
                "browser": browser,
                "store_id_hash": store_id_hash,
                "old_fingerprint": old_fp,
                "new_fingerprint": new_fp,
                "ok": ok_flag,
                "saved": saved,
                "online_verified": online_verified,
                "verification_deferred": verification_deferred,
                "result": outcome,
                "error": safe_online_err,
            }
        )

        if saved:
            if new_fp:
                self._last_synced_fingerprint = new_fp
            self._last_error = None
        elif safe_online_err:
            self._last_error = safe_online_err

        should_close_once = bool(saved and self._mode == "once")
        response_payload: dict[str, Any] = {
            "ok": ok_flag,
            "saved": saved,
            "online_verified": online_verified,
            "verification_deferred": verification_deferred,
            "online_error": safe_online_err,
            "old_fingerprint": old_fp,
            "new_fingerprint": new_fp,
            "session_fingerprint": new_fp,
            "summary": self._redactor.redact_value(summary),
            "warnings": self._redactor.redact_value(list(result.get("warnings") or [])),
            "mode": self._mode,
            "will_close": should_close_once,
        }
        if not saved and safe_online_err:
            response_payload["error"] = safe_online_err

        return (200 if saved else 400), response_payload, should_close_once

    async def _send_response(
        self,
        writer: asyncio.StreamWriter,
        status: int,
        payload: dict[str, Any] | None = None,
        *,
        cors_origin: str | None = None,
        extra_headers: dict[str, str] | None = None,
    ) -> None:
        """发送标准安全加固 HTTP/1.1 响应并刷出缓冲（始终强制 Connection: close）。"""
        try:
            reason = HTTPStatus(status).phrase
        except ValueError:
            reason = "Error"

        body_bytes = b""
        headers_list: list[tuple[str, str]] = [
            ("Connection", "close"),
            ("Cache-Control", "no-store"),
            ("X-Content-Type-Options", "nosniff"),
        ]

        if payload is not None and status != 204:
            safe_payload = self._redactor.redact_value(payload)
            body_bytes = json.dumps(safe_payload, ensure_ascii=False).encode("utf-8")
            headers_list.append(("Content-Type", "application/json; charset=utf-8"))

        headers_list.append(("Content-Length", str(len(body_bytes))))

        if cors_origin is not None:
            headers_list.append(("Access-Control-Allow-Origin", cors_origin))
            headers_list.append(("Vary", "Origin"))

        if extra_headers:
            for k, v in extra_headers.items():
                # 防止重复添加已写入的基础头
                if k.lower() in {
                    "connection",
                    "cache-control",
                    "x-content-type-options",
                    "content-length",
                    "content-type",
                    "access-control-allow-origin",
                    "vary",
                }:
                    continue
                headers_list.append((k, v))

        lines = [f"HTTP/1.1 {status} {reason}"]
        lines.extend(f"{k}: {v}" for k, v in headers_list)
        head_bytes = ("\r\n".join(lines) + "\r\n\r\n").encode("latin-1")

        writer.write(head_bytes)
        if body_bytes:
            writer.write(body_bytes)
        await writer.drain()

    async def _handle_client(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
    ) -> None:
        """单连接 HTTP/1.1 请求处理器（处理完毕立即关闭连接）。"""
        should_close_once = False
        try:
            try:
                header_result = await self._read_headers(reader)
                if header_result is None:
                    return
                raw_header_bytes, leftover = header_result
                method, path, _version, headers = self._parse_header_block(raw_header_bytes)
            except _HttpRequestParseError as exc:
                await self._send_response(
                    writer,
                    exc.status,
                    {
                        "ok": False,
                        "error_code": exc.error_code,
                        "error": exc.message,
                    },
                    extra_headers=exc.extra_headers,
                )
                return

            # 1. Host 严格校验（防 DNS Rebinding）——失败直接 403 且绝不带 CORS 头
            if not self._validate_host_header(headers):
                await self._send_response(
                    writer,
                    403,
                    {
                        "ok": False,
                        "error_code": "FORBIDDEN_HOST",
                        "error": "拒绝非法 Host 请求头。",
                    },
                )
                return

            # 2. Origin 校验——仅允许缺省或扩展协议，其他一律 403 且不带 CORS 头
            origin_ok, cors_origin = self._validate_origin_header(headers)
            if not origin_ok:
                await self._send_response(
                    writer,
                    403,
                    {
                        "ok": False,
                        "error_code": "FORBIDDEN_ORIGIN",
                        "error": "拒绝非受信任扩展来源的跨域请求。",
                    },
                )
                return

            # 3. OPTIONS 预检——仅当 Host 合法且 Origin 属于受信任扩展时返回 204
            if method == "OPTIONS":
                if cors_origin is None:
                    await self._send_response(
                        writer,
                        403,
                        {
                            "ok": False,
                            "error_code": "FORBIDDEN_PREFLIGHT",
                            "error": "预检请求必须提供受信任的浏览器扩展 Origin。",
                        },
                    )
                    return
                if path not in {"/api/v1/health", "/api/v1/cookies/sync"}:
                    await self._send_response(
                        writer,
                        404,
                        {
                            "ok": False,
                            "error_code": "NOT_FOUND",
                            "error": "接口不存在。",
                        },
                        cors_origin=cors_origin,
                    )
                    return

                preflight_headers: dict[str, str] = {
                    "Access-Control-Allow-Methods": "GET, POST, OPTIONS",
                    "Access-Control-Allow-Headers": "Authorization, Content-Type",
                }
                if headers.get("access-control-request-private-network", "").strip().lower() == "true":
                    preflight_headers["Access-Control-Allow-Private-Network"] = "true"

                await self._send_response(
                    writer,
                    204,
                    None,
                    cors_origin=cors_origin,
                    extra_headers=preflight_headers,
                )
                return

            # 4. 严格路由与只写不读校验
            if path == "/api/v1/health":
                if method != "GET":
                    await self._send_response(
                        writer,
                        405,
                        {
                            "ok": False,
                            "error_code": "METHOD_NOT_ALLOWED",
                            "error": "健康检查接口仅支持 GET。",
                        },
                        cors_origin=cors_origin,
                        extra_headers={"Allow": "GET, OPTIONS"},
                    )
                    return
            elif path == "/api/v1/cookies/sync":
                if method != "POST":
                    await self._send_response(
                        writer,
                        405,
                        {
                            "ok": False,
                            "error_code": "METHOD_NOT_ALLOWED",
                            "error": "Cookie 同步通道严格只写不读，仅支持 POST 推送。",
                        },
                        cors_origin=cors_origin,
                        extra_headers={"Allow": "POST, OPTIONS"},
                    )
                    return
            else:
                await self._send_response(
                    writer,
                    404,
                    {
                        "ok": False,
                        "error_code": "NOT_FOUND",
                        "error": "接口不存在。",
                    },
                    cors_origin=cors_origin,
                )
                return

            # 5. POST 请求先验证 Content-Length 合法性与 64 KB 上限（避免读入超大载荷）
            content_length = 0
            if method == "POST":
                cl_raw = headers.get("content-length")
                if cl_raw is None:
                    await self._send_response(
                        writer,
                        411,
                        {
                            "ok": False,
                            "error_code": "LENGTH_REQUIRED",
                            "error": "POST 请求必须提供 Content-Length 头。",
                        },
                        cors_origin=cors_origin,
                    )
                    return
                if not re.fullmatch(r"[0-9]+", cl_raw):
                    await self._send_response(
                        writer,
                        400,
                        {
                            "ok": False,
                            "error_code": "INVALID_CONTENT_LENGTH",
                            "error": "Content-Length 头格式无效。",
                        },
                        cors_origin=cors_origin,
                    )
                    return
                content_length = int(cl_raw)
                if content_length <= 0:
                    await self._send_response(
                        writer,
                        400,
                        {
                            "ok": False,
                            "error_code": "EMPTY_BODY",
                            "error": "同步请求体不能为空。",
                        },
                        cors_origin=cors_origin,
                    )
                    return
                if content_length > self._max_body_bytes:
                    await self._send_response(
                        writer,
                        413,
                        {
                            "ok": False,
                            "error_code": "PAYLOAD_TOO_LARGE",
                            "error": f"请求体超过 {self._max_body_bytes} 字节上限。",
                        },
                        cors_origin=cors_origin,
                    )
                    return

            # 6. Bearer Token 鉴权与失败锁定
            auth_ok, auth_status, auth_body, auth_headers = self._authenticate_bearer(headers)
            if not auth_ok:
                await self._send_response(
                    writer,
                    auth_status,
                    auth_body,
                    cors_origin=cors_origin,
                    extra_headers=auth_headers,
                )
                return

            # 7. 分发受保护端点
            if path == "/api/v1/health":
                await self._send_response(
                    writer,
                    200,
                    {
                        "ok": True,
                        "service": "gemini-web-mcp",
                        "version": __version__,
                        "mode": self._mode,
                        "authenticated": True,
                    },
                    cors_origin=cors_origin,
                )
                return

            # POST /api/v1/cookies/sync
            try:
                body_bytes = await self._read_body(reader, leftover, content_length)
            except _HttpRequestParseError as exc:
                await self._send_response(
                    writer,
                    exc.status,
                    {
                        "ok": False,
                        "error_code": exc.error_code,
                        "error": exc.message,
                    },
                    cors_origin=cors_origin,
                    extra_headers=exc.extra_headers,
                )
                return

            status_code, resp_body, should_close_once = await self._handle_cookies_sync(body_bytes)
            await self._send_response(
                writer,
                status_code,
                resp_body,
                cors_origin=cors_origin,
            )

            # once 模式：已刷出完整 HTTP 响应，立即关闭监听套接字（在释放客户端连接前生效，避免竞态与自等死锁）
            if should_close_once and self.is_running:
                closed_server = self._begin_close_server_sync()
                if closed_server is not None:
                    self._schedule_server_wait_closed(closed_server)
        except (ConnectionResetError, BrokenPipeError, ConnectionAbortedError):
            pass
        except Exception as exc:
            safe_err = self._redactor.redact(f"{type(exc).__name__}: {exc}")
            logger.warning("本地同步桥接连接处理异常：%s", safe_err)
            try:
                await self._send_response(
                    writer,
                    500,
                    {
                        "ok": False,
                        "error_code": "INTERNAL_ERROR",
                        "error": "本地同步通道内部异常。",
                    },
                )
            except Exception:
                pass
        finally:
            try:
                writer.close()
                await writer.wait_closed()
            except Exception:
                pass
