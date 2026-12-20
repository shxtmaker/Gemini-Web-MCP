#!/usr/bin/env python3
"""阶段 0 技术验证脚本（gemini-web Antigravity 插件）。

用途：
1. `--inspect`（默认，完全离线、零网络请求、不接触任何在线账号）：
   - 动态检查 `.venv` 中实际安装的 `gemini_webapi`、`browser_cookie3` 与 `mcp` 版本及真实 API 签名；
   - 检查本机 Chrome / Edge / Chromium / Brave / Firefox 配置文件与 Cookie 读取行为，
     明确识别并捕获 Windows Chrome/Edge 127+ App-Bound Encryption (ABE / v20) 错误；
   - 检查 `~/.config/gemini-web-mcp/cookies.json` 是否已就绪；
   - 输出结构化 JSON 与 Markdown 能力矩阵摘要（严禁输出任何 Cookie 明文）。

2. `--live`（仅在显式提供专用副账号凭据时运行）：
   - 必须通过 `--cookies-file <path>` 或 `--profile <browser:profile> --confirm-secondary-account`
     显式提供专用副账号 Cookie，绝不回退或扫描用户主账号浏览器；
   - 依次验证：登录状态与可用模型/额度、基础问答、附件上传、按 ID 读取会话历史、
     删除会话、临时会话 (`temporary=True`)、Cookie 轮换刷新 (`rotate_1psidts`)、
     以及 Deep Research（计划创建 / 启动 / 跨重启按 `cid` 取回报告）。

安全规范：
- 任何情况下绝不打印、记录或落盘 `__Secure-1PSID` / `__Secure-1PSIDTS` 或任何 Cookie 明文；
  所有诊断信息仅记录布尔存在性与 8 位 SHA-256 哈希前缀。
- 屏蔽并脱敏 `gemini_webapi` 内部可能包含 `.cached_cookies_<1PSID>.json` 路径的日志输出。
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import importlib
import importlib.metadata
import inspect
import json
import os
import platform
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
import warnings
from dataclasses import dataclass
from pathlib import Path
from typing import Any

# 屏蔽 browser_cookie3 间接依赖 wmi.py 在 Python 3.12+ 下的无关 SyntaxWarning
warnings.filterwarnings("ignore", category=SyntaxWarning, module=r"^wmi$")

# Windows 控制台强制使用 UTF-8，避免中文和符号编码异常
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")


# -----------------------------
# 安全与脱敏辅助函数
# -----------------------------

_CACHE_FILENAME_RE = re.compile(r"\.cached_cookies_[^\s\"'\\/]+")
_COOKIE_KV_RE = re.compile(
    r"""(["']?(?:__Secure-[13]P(?:SID(?:TS|CC)?|APISID)|__Secure-OSID|OSID|SAPISID|APISID|HSID|SSID|SID|SNlM0e)["']?\s*[=:]\s*["']?)([^\s,;}"']+)""",
    re.IGNORECASE,
)


def _register_secret(secrets_list: list[str], value: str | None) -> None:
    """将运行时敏感值就地加入脱敏列表（供已注册的 loguru sink 实时生效）。"""
    if value and len(value) >= 8 and value not in secrets_list:
        secrets_list.append(value)


def sha256_prefix(value: str | None, length: int = 8) -> str | None:
    """仅返回敏感值的 SHA-256 十六进制前缀，绝不返回原值。"""
    if not value:
        return None
    return hashlib.sha256(value.encode("utf-8")).hexdigest()[:length]


def redact_text(text: str, extra_secrets: list[str] | None = None) -> str:
    """对日志或异常文本进行脱敏，抹除缓存文件名及潜在 Cookie 明文。"""
    cleaned = _CACHE_FILENAME_RE.sub(".cached_cookies_<REDACTED>", text)
    cleaned = _COOKIE_KV_RE.sub(r"\1<REDACTED>", cleaned)
    if extra_secrets:
        for secret in extra_secrets:
            if secret and len(secret) >= 8:
                cleaned = cleaned.replace(secret, "<REDACTED>")
    return cleaned


def configure_safe_logging(verbose: bool = False, extra_secrets: list[str] | None = None) -> None:
    """配置 loguru 仅输出到 stderr 并强制脱敏，防止污染 stdout 或泄露缓存路径。"""
    try:
        from loguru import logger as loguru_logger
    except ImportError:
        return

    loguru_logger.remove()
    level = "DEBUG" if verbose else "ERROR"

    def _safe_sink(message: Any) -> None:
        sys.stderr.write(redact_text(str(message), extra_secrets=extra_secrets))
        sys.stderr.flush()

    loguru_logger.add(_safe_sink, level=level, colorize=False)


def secure_directory(path: Path) -> None:
    """创建并收紧目录权限（Linux 0700；Windows 使用 icacls 移除继承仅授权当前用户）。"""
    path.mkdir(parents=True, exist_ok=True)
    if os.name == "posix":
        os.chmod(path, 0o700)
    elif os.name == "nt":
        username = os.environ.get("USERNAME")
        if username:
            subprocess.run(
                [
                    "icacls",
                    str(path),
                    "/inheritance:r",
                    "/grant:r",
                    f"{username}:(OI)(CI)F",
                ],
                capture_output=True,
                text=True,
                check=False,
            )


def secure_file(path: Path) -> None:
    """收紧单文件权限（Linux 0600；Windows 使用 icacls 仅授权当前用户）。"""
    if os.name == "posix":
        os.chmod(path, 0o600)
    elif os.name == "nt":
        username = os.environ.get("USERNAME")
        if username:
            subprocess.run(
                [
                    "icacls",
                    str(path),
                    "/inheritance:r",
                    "/grant:r",
                    f"{username}:F",
                ],
                capture_output=True,
                text=True,
                check=False,
            )


# -----------------------------
# 静态源码与依赖检查（--inspect）
# -----------------------------


def _pkg_version(name: str) -> str | None:
    try:
        return importlib.metadata.version(name)
    except importlib.metadata.PackageNotFoundError:
        return None


def _safe_signature(obj: Any) -> str | None:
    try:
        return str(inspect.signature(obj))
    except (TypeError, ValueError):
        return None


def inspect_installed_packages() -> dict[str, Any]:
    """检查 .venv 中已安装核心包及其真实源码暴露的能力。"""
    import browser_cookie3 as bc3
    import gemini_webapi
    from gemini_webapi import ChatSession, GeminiClient
    from gemini_webapi.constants import GRPC, AccountStatus, ErrorCode, Field, Model
    from gemini_webapi.types import (
        AvailableModel,
        ChatHistory,
        ChatInfo,
        DeepResearchDocument,
        DeepResearchPlan,
        DeepResearchResult,
        ModelOutput,
    )
    from gemini_webapi.utils import (
        get_access_token,
        load_browser_cookies,
        rotate_1psidts,
        upload_file,
    )

    # 检查 mcp v2 API 变化
    mcp_info: dict[str, Any] = {
        "version": _pkg_version("mcp"),
        "has_mcpserver": False,
        "has_legacy_fastmcp": False,
        "mcpserver_init_signature": None,
        "mcpserver_run_signature": None,
    }
    try:
        mcpserver_mod = importlib.import_module("mcp.server.mcpserver")
        mcp_cls = getattr(mcpserver_mod, "MCPServer", None)
        mcp_info["has_mcpserver"] = mcp_cls is not None
        if mcp_cls is not None:
            mcp_info["mcpserver_init_signature"] = _safe_signature(mcp_cls.__init__)
            mcp_info["mcpserver_run_signature"] = _safe_signature(mcp_cls.run)
    except Exception as exc:
        mcp_info["import_error"] = redact_text(f"{type(exc).__name__}: {exc}")

    try:
        importlib.import_module("mcp.server.fastmcp")
        mcp_info["has_legacy_fastmcp"] = True
    except ModuleNotFoundError:
        mcp_info["has_legacy_fastmcp"] = False

    # 检查 browser_cookie3 源码是否含 Chrome 127+ ABE (v20 / app_bound_encrypted_key) 支持
    bc3_decrypt_src = inspect.getsource(bc3.ChromiumBased._decrypt)
    bc3_init_src = inspect.getsource(bc3.ChromiumBased)
    bc3_supports_abe_v20 = (
        "app_bound_encrypted_key" in bc3_init_src or "v20" in bc3_decrypt_src
    )

    # 检查 gemini_webapi 源码关键安全细节
    rotate_src = inspect.getsource(rotate_1psidts)
    rotate_module_src = inspect.getsource(inspect.getmodule(rotate_1psidts))  # type: ignore[arg-type]
    get_token_src = inspect.getsource(get_access_token)
    load_bc_src = inspect.getsource(load_browser_cookies)

    # 收集 6 项核心能力的源码级核验结果
    capabilities = {
        "1_basic_qa_models_files": {
            "supported_in_source": all(
                hasattr(GeminiClient, attr)
                for attr in (
                    "generate_content",
                    "generate_content_stream",
                    "list_models",
                    "resolve_model",
                    "start_chat",
                )
            ),
            "signatures": {
                "GeminiClient.__init__": _safe_signature(GeminiClient.__init__),
                "GeminiClient.init": _safe_signature(GeminiClient.init),
                "GeminiClient.generate_content": _safe_signature(GeminiClient.generate_content),
                "GeminiClient.generate_content_stream": _safe_signature(
                    GeminiClient.generate_content_stream
                ),
                "GeminiClient.list_models": _safe_signature(GeminiClient.list_models),
                "GeminiClient.resolve_model": _safe_signature(GeminiClient.resolve_model),
                "GeminiClient.start_chat": _safe_signature(GeminiClient.start_chat),
                "ChatSession.__init__": _safe_signature(ChatSession.__init__),
                "ChatSession.send_message": _safe_signature(ChatSession.send_message),
                "upload_file": _safe_signature(upload_file),
            },
            "deprecated_static_model_enum_members": [m.name for m in Model],
            "dynamic_model_discovery": {
                "rpc_id": str(GRPC.GET_USER_STATUS),
                "model_type": AvailableModel.__name__,
                "fields": list(AvailableModel.model_fields.keys()),
                "supports_temporary_chat": "temporary"
                in inspect.signature(GeminiClient.generate_content).parameters,
                "supports_extended_thinking": "extended_thinking"
                in inspect.signature(GeminiClient.generate_content).parameters,
            },
            "model_output_properties": [
                name
                for name in (
                    "text",
                    "thoughts",
                    "metadata",
                    "rcid",
                    "citations",
                    "deep_research_plan",
                    "deep_research_document",
                )
                if hasattr(ModelOutput, name) or name in ModelOutput.model_fields
            ],
            "account_telemetry_properties": [
                p
                for p in ("account_status", "usage_info", "quotas", "abuse_status")
                if hasattr(GeminiClient, p)
            ],
        },
        "2_read_chat_history_by_id": {
            "supported_in_source": all(
                hasattr(GeminiClient, attr)
                for attr in ("read_chat", "fetch_latest_chat_response", "list_chats")
            ),
            "signatures": {
                "GeminiClient.read_chat": _safe_signature(GeminiClient.read_chat),
                "GeminiClient.fetch_latest_chat_response": _safe_signature(
                    GeminiClient.fetch_latest_chat_response
                ),
                "GeminiClient.list_chats": _safe_signature(GeminiClient.list_chats),
                "ChatSession.read_history": _safe_signature(ChatSession.read_history),
            },
            "rpc_ids": {
                "LIST_CONVERSATION_TURNS": str(GRPC.LIST_CONVERSATION_TURNS),
                "LIST_CONVERSATIONS": str(GRPC.LIST_CONVERSATIONS),
            },
            "types": {
                "ChatHistory_fields": list(ChatHistory.model_fields.keys()),
                "ChatInfo_fields": list(ChatInfo.model_fields.keys()),
            },
        },
        "3_delete_chat_session": {
            "supported_in_source": hasattr(GeminiClient, "delete_chat"),
            "signatures": {
                "GeminiClient.delete_chat": _safe_signature(GeminiClient.delete_chat),
            },
            "rpc_ids": {
                "DELETE_CONVERSATION": str(GRPC.DELETE_CONVERSATION),
                "GET_TASKS_IN_CONVERSATION": str(GRPC.GET_TASKS_IN_CONVERSATION),
            },
        },
        "4_deep_research": {
            "supported_in_source": all(
                hasattr(GeminiClient, attr)
                for attr in (
                    "create_deep_research_plan",
                    "start_deep_research",
                    "wait_for_deep_research",
                    "deep_research",
                )
            ),
            "signatures": {
                "create_deep_research_plan": _safe_signature(
                    GeminiClient.create_deep_research_plan
                ),
                "start_deep_research": _safe_signature(GeminiClient.start_deep_research),
                "wait_for_deep_research": _safe_signature(GeminiClient.wait_for_deep_research),
                "deep_research": _safe_signature(GeminiClient.deep_research),
            },
            "types": {
                "DeepResearchPlan_fields": list(DeepResearchPlan.model_fields.keys()),
                "DeepResearchDocument_fields": list(DeepResearchDocument.model_fields.keys()),
                "DeepResearchDocument_has_ready_and_markdown": hasattr(
                    DeepResearchDocument, "ready"
                )
                and hasattr(DeepResearchDocument, "markdown"),
                "DeepResearchResult_fields": list(DeepResearchResult.model_fields.keys()),
            },
            "jspb_fields": {
                "RESEARCH_PLAN": int(Field.RESEARCH_PLAN),
                "RESEARCH_PLAN_ALT": int(Field.RESEARCH_PLAN_ALT),
                "RESEARCH_PLAN_STATE": int(Field.RESEARCH_PLAN_STATE),
                "CITATIONS": int(Field.CITATIONS),
            },
            "restart_recovery_handle": "plan.cid + client.fetch_latest_chat_response(cid, limit=10, match=doc.ready)",
        },
        "5_cookie_auto_refresh": {
            "supported_in_source": hasattr(GeminiClient, "start_auto_refresh")
            and callable(rotate_1psidts),
            "signatures": {
                "GeminiClient.start_auto_refresh": _safe_signature(
                    GeminiClient.start_auto_refresh
                ),
                "GeminiClient.close": _safe_signature(GeminiClient.close),
                "rotate_1psidts": _safe_signature(rotate_1psidts),
            },
            "cache_env_var": "GEMINI_COOKIE_PATH",
            "security_and_isolation_caveats": {
                "cache_filename_contains_raw_1psid": ".cached_cookies_{secure_1psid}.json"
                in rotate_module_src,
                "clear_cookies_cache_logs_path": "Cleared cached cookies at {path}"
                in rotate_module_src,
                "guest_silent_fallback_on_expired_cookies": '"Guest"' in get_token_src,
                "scans_all_local_browsers_in_get_access_token": "load_browser_cookies("
                in get_token_src,
                "load_browser_cookies_swallows_BrowserCookieError": "except bc3.BrowserCookieError:"
                in load_bc_src,
                "rotate_uses_60s_mtime_cooldown": "<= 60" in rotate_src,
            },
            "account_status_enum": {s.name: int(s.value) for s in AccountStatus},
            "server_error_codes": {e.name: int(e.value) for e in ErrorCode},
        },
        "6_chrome_127_abe_cookie_reading": {
            "browser_cookie3_version": _pkg_version("browser-cookie3"),
            "browser_cookie3_supports_windows_abe_v20": bc3_supports_abe_v20,
            "windows_chrome_edge_v127_plus_supported": False,
            "windows_firefox_supported": True,
            "linux_desktop_chrome_firefox_supported": True,
            "linux_headless_strategy": "export_cookies -> scp -> import_cookies (~/.config/gemini-web-mcp/cookies.json)",
        },
    }

    return {
        "python": platform.python_version(),
        "platform": platform.platform(),
        "packages": {
            "gemini-webapi": _pkg_version("gemini-webapi"),
            "browser-cookie3": _pkg_version("browser-cookie3"),
            "mcp": _pkg_version("mcp"),
            "curl-cffi": _pkg_version("curl-cffi"),
            "pydantic": _pkg_version("pydantic"),
            "loguru": _pkg_version("loguru"),
            "orjson": _pkg_version("orjson"),
        },
        "gemini_webapi_file": str(Path(gemini_webapi.__file__).resolve()),
        "mcp_sdk": mcp_info,
        "capabilities": capabilities,
    }


# -----------------------------
# 本地浏览器与 ABE 检查（零网络、零明文）
# -----------------------------


@dataclass(frozen=True)
class ChromiumBrowserSpec:
    name: str
    user_data_dir: Path
    bc3_fn_name: str


def _discover_chromium_browsers() -> list[ChromiumBrowserSpec]:
    """发现当前系统常见的 Chromium 系浏览器 User Data 目录。"""
    specs: list[ChromiumBrowserSpec] = []
    if sys.platform == "win32":
        local_app = Path(os.environ.get("LOCALAPPDATA", ""))
        candidates = [
            ("chrome", local_app / "Google" / "Chrome" / "User Data", "chrome"),
            ("edge", local_app / "Microsoft" / "Edge" / "User Data", "edge"),
            (
                "brave",
                local_app / "BraveSoftware" / "Brave-Browser" / "User Data",
                "brave",
            ),
            ("chromium", local_app / "Chromium" / "User Data", "chromium"),
        ]
    elif sys.platform.startswith("linux"):
        home = Path.home()
        candidates = [
            ("chrome", home / ".config" / "google-chrome", "chrome"),
            ("chromium", home / ".config" / "chromium", "chromium"),
            ("edge", home / ".config" / "microsoft-edge", "edge"),
            ("brave", home / ".config" / "BraveSoftware" / "Brave-Browser", "brave"),
        ]
    else:
        home = Path.home()
        candidates = [
            (
                "chrome",
                home / "Library" / "Application Support" / "Google" / "Chrome",
                "chrome",
            ),
            (
                "edge",
                home / "Library" / "Application Support" / "Microsoft Edge",
                "edge",
            ),
        ]

    for name, ud_dir, fn_name in candidates:
        specs.append(ChromiumBrowserSpec(name=name, user_data_dir=ud_dir, bc3_fn_name=fn_name))
    return specs


def _discover_firefox_profiles() -> list[Path]:
    """发现当前系统的 Firefox Profile 目录（仅元数据路径）。"""
    roots: list[Path] = []
    if sys.platform == "win32":
        appdata = Path(os.environ.get("APPDATA", ""))
        roots.append(appdata / "Mozilla" / "Firefox" / "Profiles")
    elif sys.platform.startswith("linux"):
        home = Path.home()
        roots.append(home / ".mozilla" / "firefox")
        roots.append(home / "snap" / "firefox" / "common" / ".mozilla" / "firefox")
    else:
        roots.append(Path.home() / "Library" / "Application Support" / "Firefox" / "Profiles")

    profiles: list[Path] = []
    for root in roots:
        if not root.is_dir():
            continue
        for child in sorted(root.iterdir()):
            if child.is_dir() and (child / "cookies.sqlite").is_file():
                profiles.append(child)
    return profiles


def _find_chromium_cookie_db(profile_dir: Path) -> Path | None:
    """定位 Chromium 某个 Profile 的 Cookies SQLite 文件。"""
    for rel in (Path("Network") / "Cookies", Path("Cookies")):
        candidate = profile_dir / rel
        if candidate.is_file():
            return candidate
    return None


def _classify_cipher_prefix(plain_len: Any, prefix_bytes: Any) -> str:
    """仅根据明文长度与密文前 3 字节判断加密方案（绝不接触完整密文或明文）。"""
    if plain_len and plain_len > 0:
        return "plaintext"
    if isinstance(prefix_bytes, (bytes, bytearray)) and len(prefix_bytes) >= 3:
        try:
            decoded = bytes(prefix_bytes).decode("ascii")
            return decoded if decoded in ("v10", "v11", "v20") else "dpapi_or_other"
        except UnicodeDecodeError:
            return "dpapi_or_other"
    return "empty"


def _probe_sqlite_cipher_prefixes(cookie_db: Path) -> dict[str, Any]:
    """只读检查 Cookies SQLite 中 google.com 记录的加密前缀（如 v20 / v10 / v11），不解密任何值。"""
    result: dict[str, Any] = {
        "readable_without_elevation": False,
        "google_cookie_rows": 0,
        "google_auth_cookie_names_present": [],
        "cipher_prefixes": {},
        "error": None,
    }
    tmp_path: Path | None = None
    try:
        # 先尝试直接复制到临时文件，避免接触浏览器锁，且不触发需要管理员权限的 VSS shadowcopy
        with tempfile.NamedTemporaryFile(suffix=".sqlite", delete=False) as tf:
            tmp_path = Path(tf.name)
        shutil.copyfile(cookie_db, tmp_path)
        con = sqlite3.connect(f"file:{tmp_path.as_posix()}?mode=ro", uri=True)
        sample_rows: list[tuple[Any, Any]] = []
        try:
            cur = con.cursor()
            rows = cur.execute(
                "SELECT name, length(value), substr(encrypted_value, 1, 3) "
                "FROM cookies WHERE host_key LIKE '%google.com%';"
            ).fetchall()
            # 若该 Profile 尚未保存 google.com Cookie，额外采样最多 50 行任意域名的加密前缀（仅 3 字节算法版本标记），
            # 用于核实该浏览器整体是否启用了 Chrome/Edge 127+ v20 ABE。
            if not rows:
                sample_rows = cur.execute(
                    "SELECT length(value), substr(encrypted_value, 1, 3) FROM cookies LIMIT 50;"
                ).fetchall()
        finally:
            con.close()

        result["readable_without_elevation"] = True
        result["google_cookie_rows"] = len(rows)
        prefixes: dict[str, int] = {}
        auth_names: set[str] = set()
        for name, plain_len, prefix_bytes in rows:
            if name in ("__Secure-1PSID", "__Secure-1PSIDTS"):
                auth_names.add(name)
            key = _classify_cipher_prefix(plain_len, prefix_bytes)
            prefixes[key] = prefixes.get(key, 0) + 1
        result["cipher_prefixes"] = prefixes
        result["google_auth_cookie_names_present"] = sorted(auth_names)

        if not rows and sample_rows:
            sample_prefixes: dict[str, int] = {}
            for plain_len, prefix_bytes in sample_rows:
                key = _classify_cipher_prefix(plain_len, prefix_bytes)
                sample_prefixes[key] = sample_prefixes.get(key, 0) + 1
            result["sample_all_domains_cipher_prefixes"] = sample_prefixes
    except PermissionError as exc:
        result["error"] = f"PermissionError (file locked by running browser): {exc.errno}"
    except Exception as exc:
        result["error"] = redact_text(f"{type(exc).__name__}: {exc}")
    finally:
        if tmp_path and tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass
    return result


def _extract_google_auth_from_jar(jar: Any) -> tuple[int, str | None, str | None]:
    """从 CookieJar 提取未过期的 Google 认证 Cookie（优先精确域名 .google.com）。"""
    exact_map: dict[str, str] = {}
    fallback_map: dict[str, str] = {}
    total_valid = 0
    for cookie in jar:
        if cookie.is_expired():
            continue
        total_valid += 1
        domain = (cookie.domain or "").lower()
        name = cookie.name or ""
        value = cookie.value or ""
        if name not in ("__Secure-1PSID", "__Secure-1PSIDTS") or not value:
            continue
        if domain == ".google.com":
            exact_map[name] = value
        elif domain == "google.com" or domain.endswith(".google.com"):
            fallback_map[name] = value
    psid = exact_map.get("__Secure-1PSID") or fallback_map.get("__Secure-1PSID")
    psidts = exact_map.get("__Secure-1PSIDTS") or fallback_map.get("__Secure-1PSIDTS")
    return total_valid, psid, psidts


def _probe_bc3_on_profile(
    browser_name: str,
    bc3_fn_name: str,
    cookie_db: Path,
    local_state: Path | None,
    sqlite_readable: bool,
) -> dict[str, Any]:
    """安全调用 browser_cookie3 测试解密结果，仅记录状态/异常/哈希前缀，绝不泄露明文。"""
    import browser_cookie3 as bc3

    # 如果文件已被运行中的浏览器独占锁死，在 Windows 上直接调用 browser_cookie3 会落入 WMI shadowcopy
    # （非管理员必失败且耗时较长），因此明确标记跳过或捕获。
    if sys.platform == "win32" and not sqlite_readable:
        return {
            "status": "locked_by_running_browser",
            "detail": "Cookies SQLite 文件正被运行中的浏览器独占锁定；非管理员进程无法通过 VSS shadowcopy 复制。",
            "has_1psid": False,
            "has_1psidts": False,
            "psid_sha256_prefix": None,
            "psidts_sha256_prefix": None,
        }

    fn = getattr(bc3, bc3_fn_name)
    kwargs: dict[str, Any] = {
        "cookie_file": str(cookie_db),
        "domain_name": "google.com",
    }
    if local_state is not None and browser_name != "firefox":
        kwargs["key_file"] = str(local_state)

    try:
        jar = fn(**kwargs)
        total_google_cookies, psid_val, psidts_val = _extract_google_auth_from_jar(jar)
        # 立即丢弃明文引用，只保留布尔值与哈希前缀
        has_psid = bool(psid_val)
        has_psidts = bool(psidts_val)
        psid_hash = sha256_prefix(psid_val)
        psidts_hash = sha256_prefix(psidts_val)
        del psid_val, psidts_val, jar

        return {
            "status": (
                "decrypted_ok"
                if total_google_cookies > 0
                else "no_google_cookies_to_decrypt"
            ),
            "total_google_cookies_decrypted": total_google_cookies,
            "has_1psid": has_psid,
            "has_1psidts": has_psidts,
            "psid_sha256_prefix": psid_hash,
            "psidts_sha256_prefix": psidts_hash,
        }
    except bc3.BrowserCookieError as exc:
        msg = redact_text(str(exc))
        is_abe = "Unable to get key for cookie decryption" in msg
        return {
            "status": "abe_decryption_failed" if is_abe else "browser_cookie_error",
            "error_type": "BrowserCookieError",
            "error_message": msg,
            "has_1psid": False,
            "has_1psidts": False,
            "psid_sha256_prefix": None,
            "psidts_sha256_prefix": None,
        }
    except Exception as exc:
        return {
            "status": "error",
            "error_type": type(exc).__name__,
            "error_message": redact_text(str(exc)),
            "has_1psid": False,
            "has_1psidts": False,
            "psid_sha256_prefix": None,
            "psidts_sha256_prefix": None,
        }


def inspect_local_browsers() -> dict[str, Any]:
    """检测本机浏览器、Local State ABE 标记及 browser_cookie3 实测结果（零明文）。"""
    browsers_report: dict[str, Any] = {}

    for spec in _discover_chromium_browsers():
        if not spec.user_data_dir.is_dir():
            browsers_report[spec.name] = {"installed": False}
            continue

        local_state = spec.user_data_dir / "Local State"
        local_state_meta: dict[str, Any] = {
            "exists": local_state.is_file(),
            "has_encrypted_key": False,
            "has_app_bound_encrypted_key": False,
        }
        if local_state.is_file():
            try:
                raw_ls = json.loads(local_state.read_text(encoding="utf-8"))
                os_crypt = raw_ls.get("os_crypt", {})
                if isinstance(os_crypt, dict):
                    local_state_meta["has_encrypted_key"] = bool(os_crypt.get("encrypted_key"))
                    local_state_meta["has_app_bound_encrypted_key"] = bool(
                        os_crypt.get("app_bound_encrypted_key")
                    )
            except Exception as exc:
                local_state_meta["parse_error"] = redact_text(f"{type(exc).__name__}: {exc}")

        # 扫描 Profile 目录（忽略 System Profile / Guest Profile 以聚焦用户 Profile）
        profiles_info: list[dict[str, Any]] = []
        probed_with_google_cookies = False
        probed_empty_fallback = False
        for child in sorted(spec.user_data_dir.iterdir()):
            if not child.is_dir():
                continue
            if child.name in ("System Profile", "Guest Profile"):
                continue
            cookie_db = _find_chromium_cookie_db(child)
            if cookie_db is None:
                continue

            sqlite_probe = _probe_sqlite_cipher_prefixes(cookie_db)
            entry: dict[str, Any] = {
                "profile_dir": child.name,
                "cookie_db_exists": True,
                "sqlite_probe": sqlite_probe,
                "browser_cookie3_probe": None,
            }

            # 优先探测首个含 google.com Cookie 的可读 Profile（若先前只遇到空 Profile，不阻断后续含 Cookie 的探测）；
            # 若首个 Profile 被运行中浏览器锁死，也记录一次锁状态以便诊断。
            if sqlite_probe["readable_without_elevation"]:
                has_google_rows = sqlite_probe["google_cookie_rows"] > 0
                if has_google_rows and not probed_with_google_cookies:
                    entry["browser_cookie3_probe"] = _probe_bc3_on_profile(
                        browser_name=spec.name,
                        bc3_fn_name=spec.bc3_fn_name,
                        cookie_db=cookie_db,
                        local_state=local_state if local_state.is_file() else None,
                        sqlite_readable=True,
                    )
                    probed_with_google_cookies = True
                elif not has_google_rows and not probed_with_google_cookies and not probed_empty_fallback:
                    entry["browser_cookie3_probe"] = _probe_bc3_on_profile(
                        browser_name=spec.name,
                        bc3_fn_name=spec.bc3_fn_name,
                        cookie_db=cookie_db,
                        local_state=local_state if local_state.is_file() else None,
                        sqlite_readable=True,
                    )
                    probed_empty_fallback = True
            elif len(profiles_info) == 0:
                entry["browser_cookie3_probe"] = _probe_bc3_on_profile(
                    browser_name=spec.name,
                    bc3_fn_name=spec.bc3_fn_name,
                    cookie_db=cookie_db,
                    local_state=local_state if local_state.is_file() else None,
                    sqlite_readable=False,
                )

            profiles_info.append(entry)

        browsers_report[spec.name] = {
            "installed": True,
            "user_data_dir_exists": True,
            "local_state": local_state_meta,
            "profile_count": len(profiles_info),
            "profiles": profiles_info,
        }

    # Firefox 检查
    ff_profiles = _discover_firefox_profiles()
    if not ff_profiles:
        browsers_report["firefox"] = {"installed": False, "profile_count": 0, "profiles": []}
    else:
        ff_entries = []
        for prof in ff_profiles:
            cookie_db = prof / "cookies.sqlite"
            bc3_probe = _probe_bc3_on_profile(
                browser_name="firefox",
                bc3_fn_name="firefox",
                cookie_db=cookie_db,
                local_state=None,
                sqlite_readable=True,
            )
            ff_entries.append(
                {
                    "profile_dir": prof.name,
                    "cookie_db_exists": True,
                    "browser_cookie3_probe": bc3_probe,
                }
            )
        browsers_report["firefox"] = {
            "installed": True,
            "profile_count": len(ff_entries),
            "profiles": ff_entries,
        }

    return browsers_report


def inspect_local_config() -> dict[str, Any]:
    """检查 ~/.config/gemini-web-mcp/ 与 ~/.gemini/config/plugins/ 状态（不读取任何密钥内容）。"""
    home = Path.home()
    cfg_dir = home / ".config" / "gemini-web-mcp"
    cookies_file = cfg_dir / "cookies.json"
    plugins_dir = home / ".gemini" / "config" / "plugins"

    existing_plugins: list[str] = []
    if plugins_dir.is_dir():
        existing_plugins = sorted(p.name for p in plugins_dir.iterdir() if p.is_dir())

    return {
        "gemini_web_mcp_dir": str(cfg_dir),
        "gemini_web_mcp_dir_exists": cfg_dir.is_dir(),
        "default_secondary_cookies_file": str(cookies_file),
        "default_secondary_cookies_file_exists": cookies_file.is_file(),
        "antigravity_plugins_dir": str(plugins_dir),
        "antigravity_plugins_dir_exists": plugins_dir.is_dir(),
        "plugin_name_collision_gemini_web": "gemini-web" in existing_plugins,
        "installed_plugin_count": len(existing_plugins),
    }


def render_inspect_markdown(report: dict[str, Any]) -> str:
    """将 --inspect 检查结果渲染为简明 Markdown 能力矩阵。"""
    pkgs = report["packages"]
    caps = report["capabilities"]
    browsers = report["local_browsers"]
    cfg = report["local_config"]

    # 汇总本机 Chrome/Edge ABE 实测结果
    abe_notes: list[str] = []
    for bname in ("chrome", "edge", "chromium", "brave", "firefox"):
        binfo = browsers.get(bname, {})
        if not binfo.get("installed"):
            abe_notes.append(f"{bname}: 未安装")
            continue
        if bname == "firefox":
            abe_notes.append(f"firefox: 已安装 ({binfo.get('profile_count', 0)} 个 Profile)")
            continue
        ls = binfo.get("local_state", {})
        has_abe_key = ls.get("has_app_bound_encrypted_key", False)
        statuses = []
        v20_total = 0
        sample_v20_total = 0
        for p in binfo.get("profiles", []):
            sp = p.get("sqlite_probe") or {}
            v20_total += int((sp.get("cipher_prefixes") or {}).get("v20", 0))
            sample_v20_total += int(
                (sp.get("sample_all_domains_cipher_prefixes") or {}).get("v20", 0)
            )
            bp = p.get("browser_cookie3_probe")
            if bp:
                statuses.append(f"{p['profile_dir']}={bp.get('status')}")
        v20_label = (
            f"v20_google_rows={v20_total}"
            if v20_total > 0 or sample_v20_total == 0
            else f"v20_google_rows=0(sample_other_v20={sample_v20_total})"
        )
        abe_notes.append(
            f"{bname}: {binfo.get('profile_count', 0)} Profiles, "
            f"ABE_key={has_abe_key}, {v20_label}, probe=[{', '.join(statuses) or 'none'}]"
        )

    caveats = caps["5_cookie_auto_refresh"]["security_and_isolation_caveats"]
    lines = [
        "# Phase 0 技术验证报告（`--inspect` 离线核验）",
        "",
        f"- **运行环境**：Python `{report['python']}` / `{report['platform']}`",
        f"- **锁定依赖**：`gemini-webapi=={pkgs['gemini-webapi']}`, `browser-cookie3=={pkgs['browser-cookie3']}`, `mcp=={pkgs['mcp']}`, `curl-cffi=={pkgs['curl-cffi']}`, `pydantic=={pkgs['pydantic']}`",
        f"- **MCP SDK v2 检查**：`MCPServer` 可用=`{report['mcp_sdk']['has_mcpserver']}`，旧 `FastMCP` 存在=`{report['mcp_sdk']['has_legacy_fastmcp']}`",
        f"- **插件目录检查**：`gemini-web` 命名冲突=`{cfg['plugin_name_collision_gemini_web']}`；默认副账号 Cookie 文件存在=`{cfg['default_secondary_cookies_file_exists']}`",
        "",
        "## 6 项核心能力矩阵（源码核验 + 本机 ABE 实测）",
        "",
        "| # | 能力 | 源码/离线结论 | 关键证据与备注 |",
        "|---|---|---|---|",
        f"| 1 | 基础问答 + 模型 + 附件 | {'✅ 原生支持' if caps['1_basic_qa_models_files']['supported_in_source'] else '❌ 不支持'} | `generate_content(..., temporary=True, extended_thinking=...)` + `list_models()` / `resolve_model()` 动态发现（`Model` 枚举已弃用）+ `upload_file()`；待副账号实测 |",
        f"| 2 | 按 ID 读取会话历史 | {'✅ 原生支持' if caps['2_read_chat_history_by_id']['supported_in_source'] else '❌ 不支持'} | `read_chat(cid, limit)` (`hNvQHb`) + `fetch_latest_chat_response(cid, limit, match)` + `list_chats()` (`MaZiqc`)；待副账号实测 |",
        f"| 3 | 删除会话 | {'✅ 原生支持' if caps['3_delete_chat_session']['supported_in_source'] else '❌ 不支持'} | `delete_chat(cid)` (`GzXR5e` + `qWymEb`)；另支持 `temporary=True` 不入历史；待副账号实测 |",
        f"| 4 | Deep Research | {'✅ 原生支持两段式异步' if caps['4_deep_research']['supported_in_source'] else '❌ 不支持'} | `create_deep_research_plan` → `start_deep_research` → 跨重启按 `plan.cid` 调 `fetch_latest_chat_response(..., match=doc.ready)` 取回 `DeepResearchDocument.markdown`；待副账号实测 |",
        f"| 5 | 自动刷新 Cookie | {'✅ 原生支持（需防护陷阱）' if caps['5_cookie_auto_refresh']['supported_in_source'] else '❌ 不支持'} | `start_auto_refresh()` + `rotate_1psidts()` + `GEMINI_COOKIE_PATH`；⚠️ 缓存文件名含明文 1PSID (`{caveats['cache_filename_contains_raw_1psid']}`)、过期静默降级 Guest (`{caveats['guest_silent_fallback_on_expired_cookies']}`)、`get_access_token` 会扫描全浏览器 (`{caveats['scans_all_local_browsers_in_get_access_token']}`) |",
        f"| 6 | 读取 Chrome 127+ Cookie (ABE) | ❌ Windows Chrome/Edge 不支持 / ✅ Firefox & Linux 支持 | `browser-cookie3=={pkgs['browser-cookie3']}` 不含 `v20`/`app_bound_encrypted_key` 解密逻辑；本机实测：{'; '.join(abe_notes)} |",
        "",
    ]
    return "\n".join(lines)


# -----------------------------
# 副账号实测辅助（--live）
# -----------------------------

# host-only Cookie（须绑定到 gemini.google.com，避免发往 accounts.google.com/RotateCookies）
_GEMINI_HOST_ONLY_COOKIES = frozenset({"OSID", "__Secure-OSID"})

# 允许从全量导出中保留的 Google/Gemini 认证与会话相关 Cookie 白名单（避免杂项第三方 Cookie 干扰 RotateCookies）
_ALLOWED_GOOGLE_COOKIE_NAMES = frozenset(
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


@dataclass
class CookieBundle:
    """专用副账号 Cookie 集合（支持基础 1PSID/1PSIDTS 及 OSID / 全量 Cookie）。"""

    psid: str
    psidts: str | None = None
    extra_cookies: list[dict[str, Any]] | None = None

    def all_secret_values(self) -> list[str]:
        vals: list[str] = [self.psid]
        if self.psidts:
            vals.append(self.psidts)
        for item in self.extra_cookies or []:
            v = str(item.get("value", ""))
            if v:
                vals.append(v)
        return vals

    def fingerprint(self) -> dict[str, Any]:
        extra_map = {str(c["name"]): str(c["value"]) for c in (self.extra_cookies or [])}
        return {
            "has_1psid": True,
            "has_1psidts": bool(self.psidts),
            "has_osid": bool(extra_map.get("OSID")),
            "has_secure_osid": bool(extra_map.get("__Secure-OSID")),
            "has_1psidcc": bool(extra_map.get("__Secure-1PSIDCC")),
            "extra_cookie_names": sorted(extra_map.keys()),
            "psid_sha256_prefix": sha256_prefix(self.psid),
            "psidts_sha256_prefix": sha256_prefix(self.psidts),
            "osid_sha256_prefix": sha256_prefix(extra_map.get("OSID")),
            "secure_osid_sha256_prefix": sha256_prefix(extra_map.get("__Secure-OSID")),
        }


def _default_cookie_domain(name: str) -> str:
    return "gemini.google.com" if name in _GEMINI_HOST_ONLY_COOKIES else ".google.com"


def _parse_cookie_header_string(header_str: str) -> dict[str, str]:
    """解析浏览器 DevTools 复制的 `Cookie:` 请求头字符串为键值映射。"""
    if "\u2026" in header_str:
        raise ValueError(
            "检测到省略号截断符（…，通常由 Chrome DevTools 视图在 1024 字符处中间截断引起）；"
            "请改用 Network 右键 `Copy -> Copy as cURL (bash)` 或开启 `Raw` 视图后重新复制。"
        )
    parsed: dict[str, str] = {}
    cleaned = header_str.strip()
    if cleaned.lower().startswith("cookie:"):
        cleaned = cleaned.split(":", 1)[1].strip()
    for part in cleaned.split(";"):
        part = part.strip()
        if "=" not in part:
            continue
        k, v = part.split("=", 1)
        k = k.strip()
        v = v.strip()
        if k and v:
            parsed[k] = v
    return parsed


def load_cookie_bundle_from_file(path: Path) -> CookieBundle:
    """从显式指定的 JSON 文件读取专用副账号 Cookie（兼容 UTF-8 BOM、字典、cookie_header 与 Cookie 列表）。"""
    if not path.is_file():
        raise FileNotFoundError(f"Cookie 文件不存在：{path}")

    raw = json.loads(path.read_text(encoding="utf-8-sig"))
    psid: str | None = None
    psidts: str | None = None
    extra_cookies: list[dict[str, Any]] = []

    if isinstance(raw, dict):
        # 兼容 {"cookie_header": "__Secure-1PSID=...; OSID=...; ..."} 单行粘贴格式
        kv_source: dict[str, str] = {}
        header_val = raw.get("cookie_header") or raw.get("cookie") or raw.get("Cookie")
        if isinstance(header_val, str) and header_val.strip():
            kv_source.update(_parse_cookie_header_string(header_val))
        for k, v in raw.items():
            if k in ("cookie_header", "cookie", "Cookie"):
                continue
            if isinstance(v, str) and v.strip():
                kv_source[k.strip()] = v.strip()

        psid = (
            kv_source.get("__Secure-1PSID")
            or kv_source.get("secure_1psid")
            or kv_source.get("SECURE_1PSID")
        )
        psidts = (
            kv_source.get("__Secure-1PSIDTS")
            or kv_source.get("secure_1psidts")
            or kv_source.get("SECURE_1PSIDTS")
        )
        for name, val in kv_source.items():
            if name in (
                "__Secure-1PSID",
                "secure_1psid",
                "SECURE_1PSID",
                "__Secure-1PSIDTS",
                "secure_1psidts",
                "SECURE_1PSIDTS",
            ):
                continue
            if name in _ALLOWED_GOOGLE_COOKIE_NAMES:
                extra_cookies.append(
                    {
                        "name": name,
                        "value": val,
                        "domain": _default_cookie_domain(name),
                        "path": "/",
                        "secure": True,
                    }
                )
    elif isinstance(raw, list):
        # 优先匹配精确域名 .google.com（1PSID/1PSIDTS）与 gemini.google.com（OSID/__Secure-OSID）
        exact_map: dict[str, str] = {}
        fallback_map: dict[str, str] = {}
        extras_by_key: dict[tuple[str, str], dict[str, Any]] = {}
        for item in raw:
            if not isinstance(item, dict):
                continue
            name = str(item.get("name", "")).strip()
            value = str(item.get("value", "")).strip()
            domain = str(item.get("domain", "")).strip().lower()
            path_val = str(item.get("path", "/") or "/")
            secure_flag = bool(item.get("secure", True))
            if not name or not value:
                continue
            is_google = domain in (".google.com", "google.com") or domain.endswith(".google.com")
            if not is_google:
                continue
            if name in ("__Secure-1PSID", "__Secure-1PSIDTS"):
                if domain == ".google.com":
                    exact_map[name] = value
                else:
                    fallback_map[name] = value
            elif name in _ALLOWED_GOOGLE_COOKIE_NAMES:
                # 若是 OSID/__Secure-OSID，仅接受 gemini.google.com（避免混入其他 Google 子域的 OSID）
                if name in _GEMINI_HOST_ONLY_COOKIES and domain.lstrip(".") != "gemini.google.com":
                    continue
                extras_by_key[(name, domain)] = {
                    "name": name,
                    "value": value,
                    "domain": domain,
                    "path": path_val,
                    "secure": secure_flag,
                }
        psid = exact_map.get("__Secure-1PSID") or fallback_map.get("__Secure-1PSID")
        psidts = exact_map.get("__Secure-1PSIDTS") or fallback_map.get("__Secure-1PSIDTS")
        extra_cookies = list(extras_by_key.values())
    else:
        raise ValueError("Cookie JSON 格式不支持：需为对象字典或 Cookie 列表。")

    if not psid or not psid.strip():
        raise ValueError("Cookie 文件中缺少有效的 __Secure-1PSID。")

    return CookieBundle(
        psid=psid.strip(),
        psidts=psidts.strip() if psidts and psidts.strip() else None,
        extra_cookies=extra_cookies,
    )


def load_cookies_from_file(path: Path) -> tuple[str, str | None]:
    """向后兼容辅助：仅返回 (__Secure-1PSID, __Secure-1PSIDTS)。"""
    bundle = load_cookie_bundle_from_file(path)
    return bundle.psid, bundle.psidts


def load_cookie_bundle_from_explicit_profile(profile_spec: str) -> CookieBundle:
    """仅从用户显式指定的单个 `<browser>:<profile>` 读取副账号 Cookie（含 gemini.google.com 的 OSID）。"""
    import browser_cookie3 as bc3

    if ":" not in profile_spec:
        raise ValueError(
            "参数 --profile 格式须为 `<browser>:<profile>`，例如 `firefox:<profile_dir>` 或 `chrome:Profile 13`。"
        )
    browser_name, profile_name = profile_spec.split(":", 1)
    browser_name = browser_name.strip().lower()
    profile_name = profile_name.strip()

    cookie_db: Path | None = None
    local_state: Path | None = None

    if browser_name == "firefox":
        for prof in _discover_firefox_profiles():
            if prof.name == profile_name:
                cookie_db = prof / "cookies.sqlite"
                break
        if cookie_db is None:
            raise FileNotFoundError(f"未找到 Firefox Profile：{profile_name}")
        jar = bc3.firefox(cookie_file=str(cookie_db), domain_name="google.com")
    else:
        matched_spec = next(
            (s for s in _discover_chromium_browsers() if s.name == browser_name), None
        )
        if matched_spec is None or not matched_spec.user_data_dir.is_dir():
            raise FileNotFoundError(f"未找到浏览器目录：{browser_name}")
        profile_dir = matched_spec.user_data_dir / profile_name
        cookie_db = _find_chromium_cookie_db(profile_dir)
        if cookie_db is None:
            raise FileNotFoundError(
                f"在 {browser_name} Profile `{profile_name}` 中未找到 Cookies 数据库。"
            )
        ls_path = matched_spec.user_data_dir / "Local State"
        local_state = ls_path if ls_path.is_file() else None
        fn = getattr(bc3, matched_spec.bc3_fn_name)
        kwargs: dict[str, Any] = {
            "cookie_file": str(cookie_db),
            "domain_name": "google.com",
        }
        if local_state is not None:
            kwargs["key_file"] = str(local_state)
        jar = fn(**kwargs)

    _, psid, psidts = _extract_google_auth_from_jar(jar)
    extra_cookies: list[dict[str, Any]] = []
    for cookie in jar:
        if cookie.is_expired() or not cookie.value:
            continue
        name = cookie.name or ""
        domain = (cookie.domain or "").lower()
        if name in ("__Secure-1PSID", "__Secure-1PSIDTS"):
            continue
        if name not in _ALLOWED_GOOGLE_COOKIE_NAMES:
            continue
        if name in _GEMINI_HOST_ONLY_COOKIES and domain.lstrip(".") != "gemini.google.com":
            continue
        if domain in (".google.com", "google.com") or domain.endswith(".google.com"):
            extra_cookies.append(
                {
                    "name": name,
                    "value": cookie.value,
                    "domain": domain,
                    "path": cookie.path or "/",
                    "secure": bool(cookie.secure),
                }
            )
    del jar

    if not psid:
        raise ValueError(
            f"从 {profile_spec} 未读取到 .google.com 的 __Secure-1PSID（请确认已在该 Profile 登录副账号，或 Windows Chrome/Edge 受 ABE 限制需改用 --cookies-file）。"
        )
    return CookieBundle(psid=psid, psidts=psidts, extra_cookies=extra_cookies)


async def run_live_verification(args: argparse.Namespace) -> dict[str, Any]:
    """针对专用副账号执行端到端实测验证。"""
    if not args.cookies_file and not args.profile:
        raise SystemExit(
            "[拒绝执行] --live 模式必须显式指定专用副账号来源："
            "--cookies-file <path> 或 --profile <browser:profile> --confirm-secondary-account。\n"
            "为防止误用主 Google 账号，脚本严禁自动扫描本地默认浏览器。"
        )

    if args.profile and not args.confirm_secondary_account:
        raise SystemExit(
            "[拒绝执行] 使用 --profile 读取本地浏览器时，必须同时传入 --confirm-secondary-account，"
            "以明确确认该 Profile 仅登录了专用副账号而非主账号。"
        )

    if args.cookies_file:
        source_label = f"cookies_file:{Path(args.cookies_file).expanduser().name}"
        try:
            bundle = load_cookie_bundle_from_file(Path(args.cookies_file).expanduser())
        except Exception as exc:
            msg = redact_text(f"{type(exc).__name__}: {exc}")
            raise SystemExit(f"[读取 Cookie 文件失败] {msg}") from None
    else:
        source_label = f"profile:{args.profile}"
        try:
            bundle = load_cookie_bundle_from_explicit_profile(args.profile)
        except Exception as exc:
            msg = redact_text(f"{type(exc).__name__}: {exc}")
            raise SystemExit(
                f"[读取浏览器 Profile 失败] {msg}\n"
                "提示：Windows Chrome/Edge 127+ 启用了 App-Bound Encryption (v20)，"
                "browser-cookie3 无法解密；请改用专用 Firefox Profile 或导出 cookies.json 后使用 --cookies-file。"
            ) from None

    secrets_to_redact = bundle.all_secret_values()
    configure_safe_logging(verbose=args.verbose, extra_secrets=secrets_to_redact)

    # 隔离缓存目录到 ~/.config/gemini-web-mcp/cache（或用户指定目录），绝不落盘到系统公共 /tmp
    cache_dir = Path(args.cache_dir).expanduser()
    secure_directory(cache_dir)
    os.environ["GEMINI_COOKIE_PATH"] = str(cache_dir)

    # 深度隔离：通过 importlib 获取真实子模块（避免 gemini_webapi.utils.__init__ 的同名函数遮蔽），
    # 屏蔽 get_access_token 中的全浏览器扫描，防止触碰本机主账号。
    gat_mod = importlib.import_module("gemini_webapi.utils.get_access_token")
    rotate_mod = importlib.import_module("gemini_webapi.utils.rotate_1psidts")
    from gemini_webapi import GeminiClient
    from gemini_webapi.constants import AccountStatus

    _extract_cookie_value = rotate_mod._extract_cookie_value
    _get_cookies_cache_path = rotate_mod._get_cookies_cache_path
    rotate_1psidts = rotate_mod.rotate_1psidts

    original_load_browser_cookies = gat_mod.load_browser_cookies
    original_extract_payload = gat_mod._extract_payload
    signin_redirect_info: dict[str, Any] = {"redirected": False, "final_url_base": None}

    def _safe_extract_payload(response: Any) -> Any:
        # 防护 gemini-webapi==2.1.1 上游缺陷：GET /app 302 跳转至 accounts.google.com 登录页时，
        # 登录页 HTML 同样含 SNlM0e，若错误提取会导致 batchexecute 返回 401 并触发 init() 内部
        # self._lock 不可重入死锁。凡跳转离开 gemini.google.com 的响应一律视为未认证。
        final_url = str(getattr(response, "url", ""))
        if final_url and not final_url.startswith("https://gemini.google.com/"):
            signin_redirect_info["redirected"] = True
            signin_redirect_info["final_url_base"] = final_url.split("?")[0]
            return None
        return original_extract_payload(response)

    gat_mod.load_browser_cookies = lambda *a, **kw: {}
    gat_mod._extract_payload = _safe_extract_payload

    def _progress(msg: str) -> None:
        ts = time.strftime("%H:%M:%S")
        sys.stderr.write(f"[live {ts}] {msg}\n")
        sys.stderr.flush()

    result: dict[str, Any] = {
        "mode": "live",
        "credential_source": source_label,
        "credentials_fingerprint": bundle.fingerprint(),
        "init": {},
        "tests": {},
    }

    client = GeminiClient(secure_1psid=bundle.psid, secure_1psidts=bundle.psidts, proxy=args.proxy)
    for item in bundle.extra_cookies or []:
        client.cookies.set(
            item["name"],
            item["value"],
            domain=item["domain"],
            path=item.get("path", "/"),
            secure=bool(item.get("secure", True)),
        )
    created_cids: list[str] = []

    try:
        _progress("1/6 正在初始化 GeminiClient 并校验登录态...")
        try:
            # 显式加 60s 超时防线，防止上游 gemini_webapi==2.1.1 _init_rpc 401/5xx 触发 self._lock 死锁
            await asyncio.wait_for(
                client.init(
                    timeout=120,
                    auto_close=False,
                    auto_refresh=True,
                    refresh_interval=600,
                    verbose=args.verbose,
                ),
                timeout=60,
            )
        except TimeoutError:
            result["init"] = {
                "authenticated": False,
                "error_type": "TimeoutError",
                "error_message": (
                    "client.init() 超过 60s 未返回（疑似触发 gemini-webapi==2.1.1 在 _init_rpc 失败重试时的 "
                    "asyncio.Lock 死锁或网络超时）。"
                ),
                "redirected_to_signin": signin_redirect_info["redirected"],
                "signin_final_url_base": signin_redirect_info["final_url_base"],
            }
            result["error_code"] = "INIT_TIMEOUT_OR_LOCK_DEADLOCK"
            return result
        except Exception as exc:
            result["init"] = {
                "authenticated": False,
                "error_type": type(exc).__name__,
                "error_message": redact_text(str(exc), secrets_to_redact),
                "redirected_to_signin": signin_redirect_info["redirected"],
                "signin_final_url_base": signin_redirect_info["final_url_base"],
            }
            result["error_code"] = (
                "AUTH_EXPIRED" if type(exc).__name__ == "AuthError" else "INIT_FAILED"
            )
            return result

        # 将 init() 实际加载到的全部认证 Cookie 及 SNlM0e access_token 纳入脱敏列表
        for c in client.cookies.jar:
            if c.name in _ALLOWED_GOOGLE_COOKIE_NAMES and c.value:
                _register_secret(secrets_to_redact, str(c.value))
        _register_secret(secrets_to_redact, client.access_token)

        cookie_source = getattr(client, "_cookie_source", "unknown")
        has_access_token = bool(client.access_token)
        build_label = client.build_label or ""
        is_signin_page = build_label.startswith("boq_identityfrontendauthuiserver")
        is_authenticated = (
            client.account_status == AccountStatus.AVAILABLE
            and "Guest" not in cookie_source
            and has_access_token
            and not is_signin_page
        )
        discovered_models = client.list_models() or []

        result["init"] = {
            "authenticated": is_authenticated,
            "account_status": client.account_status.name,
            "has_access_token": has_access_token,
            "build_label": build_label or None,
            "cookie_source": cookie_source,
            "redirected_to_signin": signin_redirect_info["redirected"],
            "signin_final_url_base": signin_redirect_info["final_url_base"],
            "model_count": len(discovered_models),
            "models": [
                {
                    "model_name": m.model_name,
                    "display_name": m.display_name,
                    "model_id": m.model_id,
                    "is_available": m.is_available,
                    "advanced_only": m.advanced_only,
                    "aliases": m.aliases,
                }
                for m in discovered_models
            ],
            "usage_info": client.usage_info,
            "quotas": client.quotas,
            "abuse_status": client.abuse_status,
            "refresh_task_running": bool(client.refresh_task and not client.refresh_task.done()),
        }

        if not is_authenticated:
            # 清理当前失效会话可能残留的旧缓存文件，避免下次继续命中失效缓存
            rotate_mod.clear_cookies_cache(client.cookies, verbose=False)
            result["error_code"] = "AUTH_EXPIRED"
            hint = (
                "（GET gemini.google.com/app 被 302 跳转至 accounts.google.com/ServiceLogin?osid=1 登录页。"
                "若 RotateCookies 可成功轮换但 /app 仍 302，通常说明 Google 已强制要求 gemini.google.com 的 "
                "host-only Cookie `OSID` / `__Secure-OSID`（或完整会话 Cookie）；请在 cookies.json 中补充 "
                "`OSID`、`__Secure-OSID`（或粘贴 DevTools `gemini.google.com/app` 请求的完整 `cookie_header`）。）"
                if signin_redirect_info["redirected"]
                else "请重新导出副账号 Cookie。"
            )
            result["error_message"] = (
                f"副账号未通过认证（account_status={client.account_status.name}, "
                f"cookie_source={cookie_source}, has_access_token={has_access_token}）。{hint}"
            )
            return result

        _progress("2/6 鉴权通过，执行基础问答与附件上传测试...")

        # Test 1: 基础问答（使用普通会话以获取 cid，供后续读历史/删会话验证）
        test_marker = f"PHASE0_PING_{int(time.time())}"
        try:
            chat = client.start_chat(model=args.model)
            out = await chat.send_message(
                f"请仅回复以下标记字符串，不要附加其他解释：{test_marker}"
            )
            cid = chat.cid
            if cid:
                created_cids.append(cid)
            result["tests"]["basic_qa"] = {
                "ok": bool(out.text and test_marker in out.text),
                "has_cid": bool(cid),
                "cid_prefix": cid[:10] if cid else None,
                "reply_length": len(out.text or ""),
                "marker_echoed": test_marker in (out.text or ""),
                "metadata_len": len(chat.metadata),
            }
        except Exception as exc:
            cid = ""
            result["tests"]["basic_qa"] = {
                "ok": False,
                "error": redact_text(f"{type(exc).__name__}: {exc}", secrets_to_redact),
            }

        # Test 1b: 附件上传验证（上传一个极小的临时纯文本文件）
        if not args.skip_file_upload:
            tmp_upload: Path | None = None
            try:
                with tempfile.NamedTemporaryFile(
                    mode="w", suffix=".txt", encoding="utf-8", delete=False
                ) as tf:
                    tf.write("gemini-web phase0 harmless upload test token: HELLO_UPLOAD_42\n")
                    tmp_upload = Path(tf.name)
                up_out = await client.generate_content(
                    "请说出附件中的 token 名称（仅回复 token）。",
                    files=[tmp_upload],
                    model=args.model,
                    temporary=True,
                )
                result["tests"]["file_upload_and_temporary"] = {
                    "ok": "HELLO_UPLOAD_42" in (up_out.text or ""),
                    "reply_length": len(up_out.text or ""),
                    "token_echoed": "HELLO_UPLOAD_42" in (up_out.text or ""),
                }
            except Exception as exc:
                result["tests"]["file_upload_and_temporary"] = {
                    "ok": False,
                    "error": redact_text(f"{type(exc).__name__}: {exc}", secrets_to_redact),
                }
            finally:
                if tmp_upload and tmp_upload.exists():
                    tmp_upload.unlink(missing_ok=True)

        # Test 2: 按 ID 读取会话历史
        _progress("3/6 测试按 ID 读取会话历史与删除会话...")
        if cid:
            try:
                history = await client.read_chat(cid, limit=5)
                latest = await client.fetch_latest_chat_response(cid, limit=5)
                turn_roles = [t.role for t in history.turns] if history else []
                result["tests"]["read_chat_by_id"] = {
                    "ok": bool(history and history.turns and latest and latest.text),
                    "turn_count": len(turn_roles),
                    "turn_roles": turn_roles,
                    "latest_has_marker": bool(latest and test_marker in (latest.text or "")),
                }
            except Exception as exc:
                result["tests"]["read_chat_by_id"] = {
                    "ok": False,
                    "error": redact_text(f"{type(exc).__name__}: {exc}", secrets_to_redact),
                }
        else:
            result["tests"]["read_chat_by_id"] = {
                "ok": False,
                "skipped_reason": "basic_qa 未返回有效 cid",
            }

        # Test 3: 删除会话
        if cid:
            try:
                await client.delete_chat(cid)
                after_del = await client.read_chat(cid, limit=5)
                created_cids = [c for c in created_cids if c != cid]
                result["tests"]["delete_chat"] = {
                    "ok": True,
                    "read_after_delete_empty": after_del is None or len(after_del.turns) == 0,
                }
            except Exception as exc:
                result["tests"]["delete_chat"] = {
                    "ok": False,
                    "error": redact_text(f"{type(exc).__name__}: {exc}", secrets_to_redact),
                }
        else:
            result["tests"]["delete_chat"] = {
                "ok": False,
                "skipped_reason": "basic_qa 未返回有效 cid",
            }

        # Test 4: Cookie 轮换刷新检查（rotate_1psidts）
        _progress("4/6 测试 Cookie 轮换刷新 (rotate_1psidts)...")
        try:
            before_ts = _extract_cookie_value(client.cookies, "__Secure-1PSIDTS")
            cache_path = _get_cookies_cache_path(client._live_client.cookies)
            skipped_by_cooldown = bool(
                cache_path
                and cache_path.is_file()
                and (time.time() - cache_path.stat().st_mtime) <= 60
            )
            rotated_ts = await rotate_1psidts(client._live_client, verbose=args.verbose)
            after_ts = _extract_cookie_value(client.cookies, "__Secure-1PSIDTS")
            _register_secret(secrets_to_redact, rotated_ts)
            _register_secret(secrets_to_redact, after_ts)
            # 对缓存目录中的新建缓存文件也收紧权限（绝不记录其含 1PSID 的文件名）
            cache_files = list(cache_dir.glob(".cached_cookies_*.json"))
            for cf in cache_files:
                secure_file(cf)
            result["tests"]["cookie_auto_refresh"] = {
                "ok": bool(rotated_ts or after_ts),
                "skipped_by_60s_cooldown": skipped_by_cooldown,
                "before_1psidts_sha256_prefix": sha256_prefix(before_ts),
                "after_1psidts_sha256_prefix": sha256_prefix(after_ts),
                "value_changed": bool(before_ts and after_ts and before_ts != after_ts),
                "cache_file_persisted_count": len(cache_files),
            }
        except Exception as exc:
            result["tests"]["cookie_auto_refresh"] = {
                "ok": False,
                "error": redact_text(f"{type(exc).__name__}: {exc}", secrets_to_redact),
            }

        # Test 5: Deep Research 验证
        _progress("5/6 测试 Deep Research...")
        if args.skip_deep_research:
            result["tests"]["deep_research"] = {
                "ok": None,
                "skipped": True,
                "reason": "用户传入 --skip-deep-research",
            }
        else:
            dr_cid: str | None = None
            try:
                # 显式共享 ChatSession，确保 --model 在计划创建与确认启动两轮之间保持一致（避免 ErrorCode 1050）
                dr_chat = client.start_chat(model=args.model)
                plan = await client.create_deep_research_plan(
                    args.dr_topic,
                    chat=dr_chat,
                )
                dr_cid = plan.cid or dr_chat.cid
                if dr_cid:
                    created_cids.append(dr_cid)
                dr_info: dict[str, Any] = {
                    "plan_created": True,
                    "has_cid": bool(dr_cid),
                    "title": plan.title,
                    "step_count": len(plan.steps),
                    "eta_text": plan.eta_text,
                    "confirm_prompt": plan.confirm_prompt,
                }
                if not args.dr_plan_only:
                    _progress("6/6 已生成研究计划，启动 Deep Research 并按 cid 轮询报告...")
                    await client.start_deep_research(plan, chat=dr_chat)
                    dr_cid = plan.cid or dr_chat.cid or dr_cid
                    if dr_cid and dr_cid not in created_cids:
                        created_cids.append(dr_cid)
                    dr_info["has_cid"] = bool(dr_cid)
                    dr_info["started"] = True
                    if not dr_cid:
                        raise RuntimeError("Deep Research 启动后未获得有效会话 cid，无法轮询报告。")
                    # 模拟跨重启：仅凭 dr_cid 通过 fetch_latest_chat_response 轮询取回报告
                    start_t = time.time()
                    doc = None
                    while (time.time() - start_t) < args.dr_timeout:
                        latest = await client.fetch_latest_chat_response(
                            dr_cid,
                            limit=10,
                            match=lambda o: bool(
                                o.deep_research_document and o.deep_research_document.ready
                            ),
                        )
                        if (
                            latest
                            and latest.deep_research_document
                            and latest.deep_research_document.ready
                        ):
                            doc = latest.deep_research_document
                            break
                        await asyncio.sleep(args.dr_poll_interval)
                    dr_info["completed"] = doc is not None
                    dr_info["elapsed_seconds"] = round(time.time() - start_t, 1)
                    if doc is not None:
                        dr_info["report_title"] = doc.title
                        dr_info["report_chars"] = len(doc.content)
                        dr_info["source_count"] = len(doc.sources)
                        dr_info["markdown_chars"] = len(doc.markdown)
                    dr_info["ok"] = doc is not None
                else:
                    dr_info["started"] = False
                    dr_info["ok"] = True
                result["tests"]["deep_research"] = dr_info
            except Exception as exc:
                result["tests"]["deep_research"] = {
                    "ok": False,
                    "error": redact_text(f"{type(exc).__name__}: {exc}", secrets_to_redact),
                }
            finally:
                if dr_cid and not args.keep_chats:
                    try:
                        await client.delete_chat(dr_cid)
                        created_cids = [c for c in created_cids if c != dr_cid]
                        if isinstance(result["tests"].get("deep_research"), dict):
                            result["tests"]["deep_research"]["cleaned_up"] = True
                    except Exception:
                        pass

        # 清理任何残留测试会话
        if not args.keep_chats and created_cids:
            for leftover_cid in list(created_cids):
                try:
                    await client.delete_chat(leftover_cid)
                except Exception:
                    pass

        return result
    finally:
        gat_mod.load_browser_cookies = original_load_browser_cookies
        gat_mod._extract_payload = original_extract_payload
        await client.close()
        # 收紧 close() 可能写入的缓存文件权限
        for cf in cache_dir.glob(".cached_cookies_*.json"):
            secure_file(cf)


# -----------------------------
# CLI 入口
# -----------------------------


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="阶段 0 技术验证脚本：默认 --inspect 离线核验，--live 需显式提供专用副账号凭据。"
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--inspect",
        action="store_true",
        help="离线核验模式（默认）：零网络请求，检查已安装库 API 与本机浏览器 ABE 行为。",
    )
    mode.add_argument(
        "--live",
        action="store_true",
        help="副账号在线实测模式：必须配合 --cookies-file 或 --profile 使用。",
    )
    parser.add_argument(
        "--format",
        choices=("both", "json", "markdown"),
        default="both",
        help="输出格式（默认 both：同时打印 Markdown 摘要与结构化 JSON）。",
    )
    parser.add_argument(
        "--cookies-file",
        type=str,
        default=None,
        help="[--live] 专用副账号 Cookie JSON 文件路径（如 ~/.config/gemini-web-mcp/cookies.json）。",
    )
    parser.add_argument(
        "--profile",
        type=str,
        default=None,
        help="[--live] 显式指定专用副账号浏览器 Profile，格式 `<browser>:<profile>`（如 `firefox:xxx.secondary`）。",
    )
    parser.add_argument(
        "--confirm-secondary-account",
        action="store_true",
        help="[--live] 使用 --profile 时必须传入此确认标记，确保不是主账号。",
    )
    parser.add_argument(
        "--cache-dir",
        type=str,
        default="~/.config/gemini-web-mcp/cache",
        help="[--live] GEMINI_COOKIE_PATH 专用缓存目录（默认 ~/.config/gemini-web-mcp/cache）。",
    )
    parser.add_argument(
        "--model",
        type=str,
        default=None,
        help="[--live] 可选：指定测试模型名或别名（默认使用副账号默认模型）。",
    )
    parser.add_argument(
        "--proxy",
        type=str,
        default=None,
        help="[--live] 可选：HTTP/SOCKS 代理地址。",
    )
    parser.add_argument(
        "--skip-file-upload",
        action="store_true",
        help="[--live] 跳过附件上传与 temporary 会话测试。",
    )
    parser.add_argument(
        "--skip-deep-research",
        action="store_true",
        help="[--live] 跳过 Deep Research 测试。",
    )
    parser.add_argument(
        "--dr-plan-only",
        action="store_true",
        help="[--live] Deep Research 仅测试创建计划，不启动长耗时研究。",
    )
    parser.add_argument(
        "--dr-topic",
        type=str,
        default="简要对比 Python uv 与 Poetry 在 2026 年的依赖锁定机制与性能差异",
        help="[--live] Deep Research 测试主题。",
    )
    parser.add_argument(
        "--dr-timeout",
        type=float,
        default=600.0,
        help="[--live] Deep Research 轮询超时秒数（默认 600）。",
    )
    parser.add_argument(
        "--dr-poll-interval",
        type=float,
        default=15.0,
        help="[--live] Deep Research 轮询间隔秒数（默认 15）。",
    )
    parser.add_argument(
        "--keep-chats",
        action="store_true",
        help="[--live] 保留 Deep Research 等测试会话不自动删除。",
    )
    parser.add_argument(
        "--verbose",
        action="store_true",
        help="输出脱敏后的调试日志到 stderr。",
    )
    return parser


def main() -> int:
    parser = build_parser()
    args = parser.parse_args()
    configure_safe_logging(verbose=args.verbose)

    if args.live:
        live_report = asyncio.run(run_live_verification(args))
        print(json.dumps(live_report, ensure_ascii=False, indent=2))
        return 0 if live_report.get("init", {}).get("authenticated") else 2

    # 默认执行 --inspect
    report = inspect_installed_packages()
    report["mode"] = "inspect"
    report["local_browsers"] = inspect_local_browsers()
    report["local_config"] = inspect_local_config()

    if args.format in ("both", "markdown"):
        print(render_inspect_markdown(report))
    if args.format == "both":
        print("## 结构化 JSON 输出\n")
        print("```json")
        print(json.dumps(report, ensure_ascii=False, indent=2))
        print("```")
    elif args.format == "json":
        print(json.dumps(report, ensure_ascii=False, indent=2))

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
