"""配置加载、结构化错误定义、跨平台权限收紧与敏感信息脱敏模块。

安全规范：
- 任何日志、异常与返回结构绝不暴露 Cookie 明文、`SNlM0e` 或含 1PSID 的缓存文件名。
- MCP 采用 stdio 传输，所有日志强制重定向至 `sys.stderr`，绝不写入 `sys.stdout`。
"""

from __future__ import annotations

import getpass
import hashlib
import json
import logging
import os
import re
import subprocess
import sys
import tempfile
import threading
from enum import Enum
from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field, field_validator

# -----------------------------
# 结构化错误码与异常定义
# -----------------------------


class ErrorCode(str, Enum):
    """MCP 工具统一返回的结构化错误码。"""

    AUTH_EXPIRED = "AUTH_EXPIRED"
    RATE_LIMITED = "RATE_LIMITED"
    QUOTA_EXHAUSTED = "QUOTA_EXHAUSTED"
    LOCAL_LIMIT = "LOCAL_LIMIT"
    BLOCKED_BY_GUARD = "BLOCKED_BY_GUARD"
    UPSTREAM_CHANGED = "UPSTREAM_CHANGED"
    TIMEOUT = "TIMEOUT"


# -----------------------------
# 敏感信息脱敏器与 stderr 日志配置
# -----------------------------

# 匹配 gemini_webapi 内部缓存文件名：.cached_cookies_<1PSID>.json
_CACHE_FILENAME_RE = re.compile(r"\.cached_cookies_[^\s\"'\\/]+")

# 匹配含引号的 cookie_header（值内可能包含分号、空格或另一种引号）
_COOKIE_HEADER_DQUOTED_RE = re.compile(
    r"""((?:\\?["'])?cookie_header(?:\\?["'])?\s*[=:]\s*\\?")([^"\r\n]*)(\\?")""",
    re.IGNORECASE,
)
_COOKIE_HEADER_SQUOTED_RE = re.compile(
    r"""((?:\\?["'])?cookie_header(?:\\?["'])?\s*[=:]\s*\\?')([^'\r\n]*)(\\?')""",
    re.IGNORECASE,
)

# 匹配未加引号的 cookie_header 行
_COOKIE_HEADER_LINE_RE = re.compile(
    r"""(?<![A-Za-z0-9_-])(cookie_header\s*[=:]\s*)(?!\\?["'])([^\r\n]+)""",
    re.IGNORECASE,
)

# 匹配原始 HTTP `Cookie: k=v; ...` 请求头行
_RAW_HTTP_COOKIE_HEADER_RE = re.compile(
    r"""(?im)(^\s*cookie\s*:\s*)([^\r\n]*=[^\r\n]*)"""
)

# 所有需按正则兜底脱敏的 Cookie 与令牌字段名
_SENSITIVE_TOKEN_NAMES_PATTERN = (
    r"__Secure-1PSID[A-Za-z0-9_-]*"
    r"|__Secure-3PSID[A-Za-z0-9_-]*"
    r"|__Secure-1PAPISID"
    r"|__Secure-3PAPISID"
    r"|__Secure-OSID"
    r"|OSID"
    r"|SAPISID"
    r"|APISID"
    r"|HSID"
    r"|SSID"
    r"|SIDCC"
    r"|SID"
    r"|NID"
    r"|AEC"
    r"|SOCS"
    r"|SNlM0e"
)

# 匹配 `KEY=VAL`、`"KEY": "VAL"`、`'KEY': 'VAL'`、`\"KEY\":\"VAL\"` 等常见序列化形式
# 前置负向后行断言避免误伤 `has_osid`、`psid_sha256_prefix` 等合法脱敏摘要字段
_SENSITIVE_KV_RE = re.compile(
    rf"""(?<![A-Za-z0-9_-])((?:\\?["'])?(?:{_SENSITIVE_TOKEN_NAMES_PATTERN})(?:\\?["'])?\s*[=:]\s*(?:\\?["'])?)([^\s,;}}"'\[\]\\]+)""",
    re.IGNORECASE,
)

# 匹配 Cookie-Editor 风格对象：`{"name": "__Secure-1PSID", ..., "value": "..."}`
_COOKIE_OBJECT_VALUE_RE = re.compile(
    rf"""(["']name["']\s*:\s*["'](?:{_SENSITIVE_TOKEN_NAMES_PATTERN})["'][^}}\r\n]*?["']value["']\s*:\s*["'])([^"']+)(["'])""",
    re.IGNORECASE,
)

# 递归脱敏字典时，命中以下敏感键名则直接将整个对应值替换为 <REDACTED>
_SENSITIVE_DICT_KEY_RE = re.compile(
    rf"""^(?:{_SENSITIVE_TOKEN_NAMES_PATTERN}|cookie_header|cookie|access_token|secure_1psid|secure_1psidts|secure_osid|secure_1psidcc)$""",
    re.IGNORECASE,
)


def sha256_prefix(value: str, length: int = 8) -> str:
    """计算敏感值的 SHA-256 十六进制前缀，仅用于日志/状态指纹，绝不返回原文。"""
    if length <= 0:
        return ""
    return hashlib.sha256(value.encode("utf-8")).hexdigest()[:length]


class SecretRedactor:
    """线程安全的敏感信息脱敏器。

    支持：
    - 运行时动态注册明文密钥（Cookie 值、`SNlM0e` 等）并按长度降序精确抹除；
    - 兜底正则脱敏 `.cached_cookies_<PSID>.json`、`cookie_header`、所有 Google/Gemini 敏感 Cookie 及 `SNlM0e`；
    - 递归脱敏嵌套字典/列表结构（供结构化错误 `details` 使用）。
    """

    # 避免把极短的常见词（如 "ok"、"1"）误注册为全局脱敏替换串
    _MIN_SECRET_LENGTH = 6

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._secrets: set[str] = set()
        self._sorted_secrets: tuple[str, ...] = ()

    def register(self, secret: str | None) -> None:
        """线程安全地注册一个待脱敏的敏感明文值。"""
        if not secret or not isinstance(secret, str):
            return
        cleaned = secret.strip()
        if len(cleaned) < self._MIN_SECRET_LENGTH:
            return
        with self._lock:
            if cleaned not in self._secrets:
                self._secrets.add(cleaned)
                # 按长度降序排列，避免较短子串破坏较长密钥的完整替换
                self._sorted_secrets = tuple(sorted(self._secrets, key=len, reverse=True))

    def redact(self, text: str) -> str:
        """对输入文本执行全量敏感信息脱敏。"""
        if not text:
            return text
        if not isinstance(text, str):
            text = str(text)

        cleaned = text
        # 1. 优先精确替换已注册的运行时敏感值
        with self._lock:
            secrets_snapshot = self._sorted_secrets
        for secret in secrets_snapshot:
            if secret in cleaned:
                cleaned = cleaned.replace(secret, "<REDACTED>")

        # 2. 抹除含明文 1PSID 的缓存文件名
        cleaned = _CACHE_FILENAME_RE.sub(".cached_cookies_<REDACTED>", cleaned)

        # 3. 抹除整段 cookie_header 与原始 HTTP Cookie 头
        cleaned = _COOKIE_HEADER_DQUOTED_RE.sub(r"\1<REDACTED>\3", cleaned)
        cleaned = _COOKIE_HEADER_SQUOTED_RE.sub(r"\1<REDACTED>\3", cleaned)
        cleaned = _COOKIE_HEADER_LINE_RE.sub(r"\1<REDACTED>", cleaned)
        cleaned = _RAW_HTTP_COOKIE_HEADER_RE.sub(r"\1<REDACTED>", cleaned)

        # 4. 抹除 Cookie-Editor 对象形式的 value
        cleaned = _COOKIE_OBJECT_VALUE_RE.sub(r"\1<REDACTED>\3", cleaned)

        # 5. 抹除各敏感 Cookie / SNlM0e 键值对
        cleaned = _SENSITIVE_KV_RE.sub(r"\1<REDACTED>", cleaned)
        return cleaned

    def redact_value(self, value: Any) -> Any:
        """递归脱敏任意 JSON 友好对象（字符串、字典、列表、元组）。"""
        if isinstance(value, str):
            return self.redact(value)
        if isinstance(value, dict):
            redacted_dict: dict[Any, Any] = {}
            for k, v in value.items():
                key_str = str(k)
                if _SENSITIVE_DICT_KEY_RE.match(key_str):
                    redacted_dict[k] = "<REDACTED>"
                else:
                    redacted_dict[k] = self.redact_value(v)
            return redacted_dict
        if isinstance(value, list):
            return [self.redact_value(item) for item in value]
        if isinstance(value, tuple):
            return [self.redact_value(item) for item in value]
        return value


# 无状态兜底脱敏器（当未显式传入 SecretRedactor 时仍可套用全部正则规则）
_STATELESS_REDACTOR = SecretRedactor()
# 由 configure_stderr_logging 绑定的进程级活动脱敏器，供无参 GeminiWebMCPError.to_dict() 联动脱敏
_ACTIVE_REDACTOR: SecretRedactor | None = None


class _RedactingStderrHandler(logging.Handler):
    """将 stdlib logging 记录脱敏后强制写入当前 `sys.stderr` 的处理器。"""

    def __init__(self, redactor: SecretRedactor) -> None:
        super().__init__()
        self._redactor = redactor

    def emit(self, record: logging.LogRecord) -> None:
        try:
            rendered = self.format(record)
            safe_text = self._redactor.redact(rendered)
            stream = sys.stderr
            if stream is not None:
                stream.write(safe_text + "\n")
                stream.flush()
        except Exception:
            self.handleError(record)


def _resolve_log_level(level: str | int | None = None) -> tuple[str, int]:
    """解析日志级别（优先参数，其次 GEMINI_WEB_LOG_LEVEL，默认 WARNING）。"""
    raw = level if level is not None else os.environ.get("GEMINI_WEB_LOG_LEVEL", "WARNING")
    if isinstance(raw, int):
        name = logging.getLevelName(raw)
        return (name if isinstance(name, str) else "WARNING"), raw
    upper = str(raw).strip().upper() or "WARNING"
    numeric = getattr(logging, upper, logging.WARNING)
    if not isinstance(numeric, int):
        return "WARNING", logging.WARNING
    return upper, numeric


def configure_stderr_logging(
    redactor: SecretRedactor,
    *,
    level: str | int | None = None,
) -> None:
    """强制将 `loguru` 与标准库 `logging` 全部定向到 `sys.stderr` 并开启脱敏。

    严禁向 `sys.stdout` 输出任何日志，以免污染 MCP stdio JSON-RPC 通道。
    """
    global _ACTIVE_REDACTOR
    _ACTIVE_REDACTOR = redactor
    level_name, numeric_level = _resolve_log_level(level)

    # 1. 配置 loguru（移除所有已有 sink，仅添加脱敏 stderr sink）
    try:
        from loguru import logger as loguru_logger

        loguru_logger.remove()

        def _redacted_stderr_sink(message: Any) -> None:
            safe_msg = redactor.redact(str(message))
            stream = sys.stderr
            if stream is not None:
                stream.write(safe_msg)
                stream.flush()

        loguru_logger.add(_redacted_stderr_sink, level=level_name, colorize=False)
    except ImportError:
        pass

    # 2. 配置标准库 root logger（清除一切旧 handler，防止任何 handler 写入 sys.stdout）
    root_logger = logging.getLogger()
    for existing in list(root_logger.handlers):
        root_logger.removeHandler(existing)

    handler = _RedactingStderrHandler(redactor)
    handler.setLevel(numeric_level)
    handler.setFormatter(
        logging.Formatter("%(asctime)s | %(levelname)s | %(name)s | %(message)s")
    )
    root_logger.addHandler(handler)
    root_logger.setLevel(numeric_level)

    # 3. 清理已有子 logger 上误挂的 stdout StreamHandler
    for obj in list(logging.root.manager.loggerDict.values()):
        if isinstance(obj, logging.Logger):
            for h in list(obj.handlers):
                if isinstance(h, logging.StreamHandler) and getattr(h, "stream", None) is sys.stdout:
                    obj.removeHandler(h)


class GeminiWebMCPError(Exception):
    """gemini-web MCP 统一业务异常，携带结构化错误码与可安全序列化的脱敏详情。"""

    def __init__(
        self,
        error_code: ErrorCode,
        message: str,
        *,
        details: dict[str, Any] | None = None,
    ) -> None:
        self.error_code = (
            error_code if isinstance(error_code, ErrorCode) else ErrorCode(error_code)
        )
        active = _ACTIVE_REDACTOR or _STATELESS_REDACTOR
        self.message = active.redact(message)
        self.details: dict[str, Any] | None = dict(details) if details else None
        super().__init__(self.message)

    def to_dict(self, redactor: SecretRedactor | None = None) -> dict[str, Any]:
        """转换为统一结构化错误响应字典，始终强制脱敏。"""
        active = redactor or _ACTIVE_REDACTOR or _STATELESS_REDACTOR
        payload: dict[str, Any] = {
            "ok": False,
            "error_code": self.error_code.value,
            "error": active.redact(self.message),
        }
        if self.details:
            payload["details"] = active.redact_value(self.details)
        return payload


# -----------------------------
# 跨平台权限收紧与原子 JSON I/O
# -----------------------------


def _windows_current_principal() -> str | None:
    """获取当前 Windows 账户标识（用于 icacls 仅授权当前用户）。"""
    username = os.environ.get("USERNAME")
    if not username:
        try:
            username = getpass.getuser()
        except Exception:
            return None
    username = username.strip()
    if not username:
        return None
    domain = os.environ.get("USERDOMAIN", "").strip()
    if domain and "\\" not in username:
        return f"{domain}\\{username}"
    return username


def _run_windows_icacls(path: Path, grant_spec: str) -> None:
    """在 Windows 上安全调用 icacls 移除继承权限并仅授予当前用户访问权。"""
    principal = _windows_current_principal()
    if not principal:
        return
    try:
        proc = subprocess.run(
            [
                "icacls",
                str(path),
                "/inheritance:r",
                "/grant:r",
                f"{principal}:{grant_spec}",
            ],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
        )
        # 若含域名格式失败，回退尝试仅用户名
        if proc.returncode != 0 and "\\" in principal:
            bare_user = principal.split("\\", 1)[1]
            subprocess.run(
                [
                    "icacls",
                    str(path),
                    "/inheritance:r",
                    "/grant:r",
                    f"{bare_user}:{grant_spec}",
                ],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                check=False,
            )
    except OSError:
        # icacls 不可用时静默跳过，避免阻断非标准受限环境
        pass


def ensure_secure_dir(path: Path) -> Path:
    """创建目录并收紧权限（POSIX 设为 0700；Windows 使用 icacls 去继承仅授权当前用户）。"""
    resolved = Path(path).expanduser()
    resolved.mkdir(parents=True, exist_ok=True)
    if os.name == "posix":
        os.chmod(resolved, 0o700)
    elif os.name == "nt":
        _run_windows_icacls(resolved, "(OI)(CI)F")
    return resolved


def secure_file(path: Path) -> None:
    """收紧文件权限（POSIX 设为 0600；Windows 使用 icacls 去继承仅授权当前用户）。"""
    target = Path(path).expanduser()
    if not target.exists():
        return
    if os.name == "posix":
        os.chmod(target, 0o600)
    elif os.name == "nt":
        _run_windows_icacls(target, "F")


def atomic_write_json(path: Path, data: Any, *, secure: bool = True) -> None:
    """以原子方式写入 UTF-8（无 BOM）JSON 文件并按需收紧权限。"""
    target = Path(path).expanduser()
    if secure:
        ensure_secure_dir(target.parent)
    else:
        target.parent.mkdir(parents=True, exist_ok=True)

    payload = json.dumps(data, ensure_ascii=False, indent=2) + "\n"
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{target.name}.",
        suffix=".tmp",
        dir=str(target.parent),
    )
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(payload)
            fh.flush()
            os.fsync(fh.fileno())
        if secure and os.name == "posix":
            os.chmod(tmp_path, 0o600)
        os.replace(tmp_path, target)
        if secure:
            secure_file(target)
    except BaseException:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def read_json_file(path: Path, default: Any = None) -> Any:
    """读取 UTF-8（兼容 utf-8-sig BOM）JSON 文件；文件不存在时返回 `default`。"""
    target = Path(path).expanduser()
    if not target.is_file():
        return default
    raw_text = target.read_text(encoding="utf-8-sig")
    return json.loads(raw_text)


# -----------------------------
# 插件全局配置模型
# -----------------------------

_DEFAULT_HOME_DIR = Path.home() / ".config" / "gemini-web-mcp"

_CONFIG_ALLOWED_KEYS = frozenset(
    {
        "home_dir",
        "browser_profile",
        "min_interval_seconds",
        "daily_ask_chat_limit",
        "daily_deep_research_limit",
        "request_timeout_seconds",
        "init_timeout_seconds",
        "session_ttl_days",
        "proxy",
        "bridge_port",
    }
)

# 全部 10 个支持环境变量覆盖的配置项映射（field_name -> ENV_VAR）
_ENV_OVERRIDE_MAP: tuple[tuple[str, str], ...] = (
    ("home_dir", "GEMINI_WEB_HOME"),
    ("browser_profile", "GEMINI_WEB_PROFILE"),
    ("proxy", "GEMINI_WEB_PROXY"),
    ("min_interval_seconds", "GEMINI_WEB_MIN_INTERVAL"),
    ("daily_ask_chat_limit", "GEMINI_WEB_DAILY_ASK_CHAT_LIMIT"),
    ("daily_deep_research_limit", "GEMINI_WEB_DAILY_DR_LIMIT"),
    ("request_timeout_seconds", "GEMINI_WEB_TIMEOUT"),
    ("init_timeout_seconds", "GEMINI_WEB_INIT_TIMEOUT"),
    ("session_ttl_days", "GEMINI_WEB_SESSION_TTL_DAYS"),
    ("bridge_port", "GEMINI_WEB_BRIDGE_PORT"),
)

# 面板可编辑的 9 个参数元数据（刻意排除 home_dir）
SETTINGS_METADATA: tuple[dict[str, Any], ...] = (
    {
        "key": "min_interval_seconds",
        "label": "最小调用间隔（秒）",
        "type": "float",
        "effect_tier": "immediate",
        "effect_label": "即时生效",
        "env_var": "GEMINI_WEB_MIN_INTERVAL",
        "min": 0.0,
        "max": 3600.0,
        "description": "两次上游请求之间的最小冷却间隔（秒），用于降低副账号触发风控的概率。",
    },
    {
        "key": "daily_ask_chat_limit",
        "label": "每日问答/对话软上限",
        "type": "integer",
        "effect_tier": "immediate",
        "effect_label": "即时生效",
        "env_var": "GEMINI_WEB_DAILY_ASK_CHAT_LIMIT",
        "min": 0,
        "max": 10000,
        "description": "按本地自然日统计的 ask 与 chat 合计调用软上限，超限后本地拒绝以保护副账号。",
    },
    {
        "key": "daily_deep_research_limit",
        "label": "每日 Deep Research 软上限",
        "type": "integer",
        "effect_tier": "immediate",
        "effect_label": "即时生效",
        "env_var": "GEMINI_WEB_DAILY_DR_LIMIT",
        "min": 0,
        "max": 1000,
        "description": "按本地自然日统计的 Deep Research 发起次数软上限（轮询结果不消耗该配额）。",
    },
    {
        "key": "request_timeout_seconds",
        "label": "单次请求超时（秒）",
        "type": "float",
        "effect_tier": "immediate",
        "effect_label": "即时生效",
        "env_var": "GEMINI_WEB_TIMEOUT",
        "min": 1.0,
        "max": 3600.0,
        "description": "单次上游问答、对话或轮询请求的超时时长（秒），必须大于 0。",
    },
    {
        "key": "session_ttl_days",
        "label": "会话保留天数（TTL）",
        "type": "integer",
        "effect_tier": "immediate",
        "effect_label": "即时生效",
        "env_var": "GEMINI_WEB_SESSION_TTL_DAYS",
        "min": 1,
        "max": 365,
        "description": "网页端历史会话自动清理周期（天），超期后由后台 Janitor 清理远端会话（保留本地报告）。",
    },
    {
        "key": "proxy",
        "label": "网络代理地址",
        "type": "string",
        "effect_tier": "next_rebuild",
        "effect_label": "下次重建客户端生效",
        "env_var": "GEMINI_WEB_PROXY",
        "min": None,
        "max": None,
        "description": "可选 HTTP/SOCKS 代理地址（如 http://127.0.0.1:7890），留空表示直连。",
    },
    {
        "key": "browser_profile",
        "label": "专用浏览器 Profile",
        "type": "string",
        "effect_tier": "next_rebuild",
        "effect_label": "下次重建客户端生效",
        "env_var": "GEMINI_WEB_PROFILE",
        "min": None,
        "max": None,
        "description": "可选显式副账号浏览器 Profile（格式 <browser>:<profile>，如 firefox:secondary），留空仅读 cookies.json。",
    },
    {
        "key": "init_timeout_seconds",
        "label": "客户端初始化超时（秒）",
        "type": "float",
        "effect_tier": "next_rebuild",
        "effect_label": "下次重建客户端生效",
        "env_var": "GEMINI_WEB_INIT_TIMEOUT",
        "min": 1.0,
        "max": 600.0,
        "description": "初始化 Gemini 客户端与鉴权检查的最长等待时间（秒），变更后在下次重建客户端时生效。",
    },
    {
        "key": "bridge_port",
        "label": "扩展同步桥接端口",
        "type": "integer",
        "effect_tier": "bridge_restart",
        "effect_label": "通道关闭时即时生效，运行中需重启通道",
        "env_var": "GEMINI_WEB_BRIDGE_PORT",
        "min": 1024,
        "max": 65535,
        "description": "本地 127.0.0.1 浏览器扩展 Cookie 同步桥接端口（1024–65535，默认 18971）。",
    },
)

_EDITABLE_CONFIG_KEYS: frozenset[str] = frozenset(item["key"] for item in SETTINGS_METADATA)
_NUMERIC_EDITABLE_KEYS: frozenset[str] = frozenset(
    item["key"] for item in SETTINGS_METADATA if item["type"] in ("integer", "float")
)


def _apply_env_overrides(merged: dict[str, Any], *, pin_home: bool = False) -> None:
    """按统一优先级将环境变量覆盖写入候选配置字典。"""
    env_home = os.environ.get("GEMINI_WEB_HOME", "").strip()
    if not pin_home and "GEMINI_WEB_HOME" in os.environ and env_home:
        merged["home_dir"] = Path(env_home).expanduser()

    if "GEMINI_WEB_PROFILE" in os.environ:
        merged["browser_profile"] = os.environ["GEMINI_WEB_PROFILE"].strip() or None

    if "GEMINI_WEB_PROXY" in os.environ:
        merged["proxy"] = os.environ["GEMINI_WEB_PROXY"].strip() or None

    numeric_env_map: tuple[tuple[str, str], ...] = (
        ("GEMINI_WEB_MIN_INTERVAL", "min_interval_seconds"),
        ("GEMINI_WEB_DAILY_ASK_CHAT_LIMIT", "daily_ask_chat_limit"),
        ("GEMINI_WEB_DAILY_DR_LIMIT", "daily_deep_research_limit"),
        ("GEMINI_WEB_TIMEOUT", "request_timeout_seconds"),
        ("GEMINI_WEB_INIT_TIMEOUT", "init_timeout_seconds"),
        ("GEMINI_WEB_SESSION_TTL_DAYS", "session_ttl_days"),
        ("GEMINI_WEB_BRIDGE_PORT", "bridge_port"),
    )
    for env_key, field_name in numeric_env_map:
        raw_val = os.environ.get(env_key)
        if raw_val is not None and raw_val.strip() != "":
            merged[field_name] = raw_val.strip()


class Settings(BaseModel):
    """gemini-web MCP 运行时配置（支持 config.json 默认值 + 环境变量覆盖）。"""

    home_dir: Path = Field(
        default_factory=lambda: (Path.home() / ".config" / "gemini-web-mcp").expanduser()
    )
    browser_profile: str | None = None
    min_interval_seconds: float = Field(default=8.0, ge=0.0)
    daily_ask_chat_limit: int = Field(default=150, ge=0)
    daily_deep_research_limit: int = Field(default=5, ge=0)
    request_timeout_seconds: float = Field(default=120.0, gt=0.0)
    init_timeout_seconds: float = Field(default=60.0, gt=0.0)
    session_ttl_days: int = Field(default=7, ge=1)
    proxy: str | None = None
    bridge_port: int = Field(default=18971, ge=1024, le=65535)

    @field_validator("home_dir", mode="before")
    @classmethod
    def _expand_home_dir(cls, value: Any) -> Path:
        if value is None or (isinstance(value, str) and not value.strip()):
            return (Path.home() / ".config" / "gemini-web-mcp").expanduser()
        return Path(value).expanduser()

    @field_validator("browser_profile", "proxy", mode="before")
    @classmethod
    def _normalize_optional_str(cls, value: Any) -> str | None:
        if value is None:
            return None
        cleaned = str(value).strip()
        return cleaned if cleaned else None

    @property
    def cookies_file(self) -> Path:
        return self.home_dir / "cookies.json"

    @property
    def cache_dir(self) -> Path:
        return self.home_dir / "cache"

    @property
    def sessions_file(self) -> Path:
        return self.home_dir / "sessions.json"

    @property
    def tasks_file(self) -> Path:
        return self.home_dir / "tasks.json"

    @property
    def usage_file(self) -> Path:
        return self.home_dir / "usage.json"

    @property
    def reports_dir(self) -> Path:
        return self.home_dir / "reports"

    @property
    def config_file(self) -> Path:
        return self.home_dir / "config.json"

    @property
    def bridge_file(self) -> Path:
        return self.home_dir / "bridge.json"

    @classmethod
    def env_overrides(cls) -> dict[str, str]:
        """返回当前被非空环境变量覆盖的 `{field_name: ENV_VAR}` 映射。"""
        overrides: dict[str, str] = {}
        for field_name, env_var in _ENV_OVERRIDE_MAP:
            raw_val = os.environ.get(env_var)
            if raw_val is not None and raw_val.strip() != "":
                overrides[field_name] = env_var
        return overrides

    def to_public_dict(self) -> dict[str, Any]:
        """返回 JSON 友好的公开配置字典（供配置面板与工具诊断展示）。"""
        return {
            "home_dir": str(self.home_dir),
            "browser_profile": self.browser_profile,
            "proxy": self.proxy,
            "min_interval_seconds": self.min_interval_seconds,
            "daily_ask_chat_limit": self.daily_ask_chat_limit,
            "daily_deep_research_limit": self.daily_deep_research_limit,
            "request_timeout_seconds": self.request_timeout_seconds,
            "init_timeout_seconds": self.init_timeout_seconds,
            "session_ttl_days": self.session_ttl_days,
            "bridge_port": self.bridge_port,
        }

    @classmethod
    def load(cls, *, home_dir: Path | None = None) -> "Settings":
        """加载配置：先读取 `home_dir/config.json`（若存在），再用环境变量覆盖。"""
        pin_home = home_dir is not None
        env_home = os.environ.get("GEMINI_WEB_HOME", "").strip()
        if pin_home:
            base_home = Path(home_dir).expanduser()
        else:
            base_home = (
                Path(env_home).expanduser()
                if env_home
                else (Path.home() / ".config" / "gemini-web-mcp").expanduser()
            )

        merged: dict[str, Any] = {"home_dir": base_home}

        # 读取可选的 config.json 默认值
        cfg_path = base_home / "config.json"
        if cfg_path.is_file():
            try:
                file_data = read_json_file(cfg_path, default={})
                if isinstance(file_data, dict):
                    for key, val in file_data.items():
                        if key in _CONFIG_ALLOWED_KEYS:
                            if key == "home_dir":
                                # 仅在未显式固定 home_dir 且未设置 GEMINI_WEB_HOME 时尊重文件中的 home_dir
                                if not pin_home and not env_home and val:
                                    merged["home_dir"] = Path(str(val)).expanduser()
                            else:
                                merged[key] = val
            except (OSError, json.JSONDecodeError) as exc:
                logging.getLogger(__name__).warning(
                    "读取可选配置文件 %s 失败，已忽略并回退默认配置：%s",
                    cfg_path,
                    _STATELESS_REDACTOR.redact(str(exc)),
                )

        _apply_env_overrides(merged, pin_home=pin_home)
        return cls(**merged)


def save_config(
    settings: Settings,
    updates: dict[str, Any],
) -> tuple[Settings, dict[str, Any]]:
    """校验、合并并原子写入 `config.json`，返回 `(有效 Settings, 保存详情)`。

    安全约束：
    - 严禁通过此接口修改 `home_dir` 或写入未知键；
    - 写入前执行完整 Pydantic 校验；
    - 原子落盘并收紧文件权限（`secure=True`）；
    - 重新应用当前环境变量覆盖，确保返回值准确反映生效配置。
    """
    if not isinstance(updates, dict):
        raise ValueError("配置更新参数 `updates` 必须为 JSON 对象字典。")

    if "home_dir" in updates:
        raise ValueError("不允许编辑 `home_dir`（如需修改数据目录，请通过环境变量 GEMINI_WEB_HOME 指定）。")

    unknown_keys = sorted(set(updates.keys()) - _EDITABLE_CONFIG_KEYS)
    if unknown_keys:
        raise ValueError(f"包含不支持的配置键：{', '.join(unknown_keys)}。")

    for key, val in updates.items():
        if key in _NUMERIC_EDITABLE_KEYS and isinstance(val, bool):
            raise ValueError(f"配置项 `{key}` 必须为数字，不接受布尔值。")

    # 读取已有 config.json（损坏或非字典时以空字典起步）
    existing_file_data: dict[str, Any] = {}
    if settings.config_file.is_file():
        try:
            raw_existing = read_json_file(settings.config_file, default={})
            if isinstance(raw_existing, dict):
                for key, val in raw_existing.items():
                    if key in _CONFIG_ALLOWED_KEYS:
                        existing_file_data[key] = val
        except (OSError, json.JSONDecodeError):
            existing_file_data = {}

    # 构造候选配置并执行 Pydantic 严格校验
    candidate: dict[str, Any] = settings.model_dump()
    candidate["home_dir"] = settings.home_dir
    for key, val in existing_file_data.items():
        if key in _EDITABLE_CONFIG_KEYS:
            candidate[key] = val
    for key, val in updates.items():
        candidate[key] = val

    validated = Settings(**candidate)

    # 将校验规范化后的更新键合并写回 config.json
    new_file_data = dict(existing_file_data)
    saved_keys = sorted(updates.keys())
    for key in saved_keys:
        new_file_data[key] = getattr(validated, key)

    atomic_write_json(settings.config_file, new_file_data, secure=True)

    # 合并落盘配置与当前环境变量覆盖，计算真正生效的 Settings（保留未落盘的内存配置值）
    effective_merged: dict[str, Any] = settings.model_dump()
    effective_merged["home_dir"] = settings.home_dir
    for key, val in new_file_data.items():
        if key in _EDITABLE_CONFIG_KEYS:
            effective_merged[key] = val
    _apply_env_overrides(effective_merged, pin_home=True)
    effective_settings = Settings(**effective_merged)

    env_overrides = Settings.env_overrides()
    env_overridden = {k: env_overrides[k] for k in saved_keys if k in env_overrides}

    info: dict[str, Any] = {
        "config_file": str(settings.config_file),
        "saved_keys": saved_keys,
        "persisted_values": {k: getattr(validated, k) for k in saved_keys},
        "effective_values": {k: getattr(effective_settings, k) for k in saved_keys},
        "env_overrides": env_overrides,
        "env_overridden": env_overridden,
    }
    return effective_settings, info
