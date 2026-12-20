#!/usr/bin/env python3
"""专用副账号 Cookie 安全导入工具（gemini-web Antigravity 插件）。

用途：
- 桌面端（Windows / Linux / macOS）：默认交互式引导用户从浏览器 DevTools 复制
  `Copy as cURL (bash)` / `Copy as cURL (cmd)` / `Raw Request Headers` / Cookie JSON，
  从剪贴板安全解析、防截断校验、原子写入 `~/.config/gemini-web-mcp/cookies.json`，
  收紧文件权限并默认自动清空剪贴板。
- 无头端（Linux Headless）：支持 `--input-file <path>` 或 `--stdin` 导入由桌面端导出的
  Cookie 文件（JSON 字典 / Cookie-Editor 列表 / cURL / 裸 Cookie 串）。

安全规范：
- 任何情况下绝不在 stdout / stderr / 异常信息中输出任何 Cookie 明文；
  仅输出 Cookie 名称、布尔存在性、长度与 8 位 SHA-256 哈希前缀。
- 检测到 Chrome DevTools 1024 字符省略号截断符（`…` / U+2026）或校验失败时立即拒绝，
  绝不覆盖已有 `cookies.json`。
"""

from __future__ import annotations

import argparse
import ctypes
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

# Windows 控制台强制使用 UTF-8，避免中文提示乱码
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")


# host-only Cookie（须绑定至 gemini.google.com，避免发往 accounts.google.com/RotateCookies）
GEMINI_HOST_ONLY_COOKIES = frozenset({"OSID", "__Secure-OSID"})

# 允许落盘的 Google / Gemini 认证与会话相关 Cookie 白名单（与 verify_phase0.py 保持一致）
ALLOWED_GOOGLE_COOKIE_NAMES = frozenset(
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

# 兼容别名映射（扁平 JSON 字典）
_KEY_ALIASES = {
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


# -----------------------------
# 安全辅助函数
# -----------------------------


def sha256_prefix(value: str | None, length: int = 8) -> str | None:
    """仅返回敏感值的 SHA-256 十六进制前缀，绝不返回明文。"""
    if not value:
        return None
    return hashlib.sha256(value.encode("utf-8")).hexdigest()[:length]


def default_output_path() -> Path:
    """默认输出路径：优先读取 GEMINI_WEB_HOME，否则 ~/.config/gemini-web-mcp/cookies.json。"""
    home_override = os.environ.get("GEMINI_WEB_HOME")
    base = Path(home_override).expanduser() if home_override else Path.home() / ".config" / "gemini-web-mcp"
    return base / "cookies.json"


def default_cookie_domain(name: str) -> str:
    """为扁平键值或请求头中缺失 domain 的 Cookie 分配正确作用域。"""
    return "gemini.google.com" if name in GEMINI_HOST_ONLY_COOKIES else ".google.com"


def secure_directory(path: Path) -> None:
    """创建并收紧目录权限（POSIX 0700；Windows 使用 icacls 去继承仅授权当前用户）。"""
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
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                check=False,
            )


def secure_file(path: Path) -> None:
    """收紧目标文件权限（POSIX 0600；Windows 使用 icacls 去继承仅授权当前用户）。"""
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
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                check=False,
            )


# -----------------------------
# 跨平台剪贴板读写
# -----------------------------


def _win32_read_clipboard() -> str | None:
    """在 Windows 上优先通过 Win32 API 读取 Unicode 剪贴板（零子进程开销、不限长度）。"""
    CF_UNICODETEXT = 13
    user32 = ctypes.windll.user32
    kernel32 = ctypes.windll.kernel32
    user32.OpenClipboard.argtypes = [ctypes.c_void_p]
    user32.OpenClipboard.restype = ctypes.c_bool
    user32.GetClipboardData.argtypes = [ctypes.c_uint]
    user32.GetClipboardData.restype = ctypes.c_void_p
    user32.CloseClipboard.argtypes = []
    user32.CloseClipboard.restype = ctypes.c_bool
    kernel32.GlobalLock.argtypes = [ctypes.c_void_p]
    kernel32.GlobalLock.restype = ctypes.c_void_p
    kernel32.GlobalUnlock.argtypes = [ctypes.c_void_p]
    kernel32.GlobalUnlock.restype = ctypes.c_bool

    if not user32.OpenClipboard(None):
        return None
    try:
        handle = user32.GetClipboardData(CF_UNICODETEXT)
        if not handle:
            return ""
        ptr = kernel32.GlobalLock(handle)
        if not ptr:
            return ""
        try:
            return ctypes.wstring_at(ptr)
        finally:
            kernel32.GlobalUnlock(handle)
    finally:
        user32.CloseClipboard()


def _win32_clear_clipboard() -> bool:
    """在 Windows 上通过 Win32 API 清空剪贴板。"""
    user32 = ctypes.windll.user32
    user32.OpenClipboard.argtypes = [ctypes.c_void_p]
    user32.OpenClipboard.restype = ctypes.c_bool
    user32.EmptyClipboard.argtypes = []
    user32.EmptyClipboard.restype = ctypes.c_bool
    user32.CloseClipboard.argtypes = []
    user32.CloseClipboard.restype = ctypes.c_bool
    if not user32.OpenClipboard(None):
        return False
    try:
        return bool(user32.EmptyClipboard())
    finally:
        user32.CloseClipboard()


def read_clipboard() -> str:
    """跨平台读取系统剪贴板文本。"""
    if sys.platform == "win32":
        win_text = _win32_read_clipboard()
        if win_text is not None:
            return win_text
        for ps_bin in ("pwsh", "powershell"):
            if shutil.which(ps_bin):
                proc = subprocess.run(
                    [ps_bin, "-NoProfile", "-Command", "Get-Clipboard -Raw"],
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    check=False,
                )
                if proc.returncode == 0:
                    return proc.stdout
        raise RuntimeError("无法在 Windows 上读取剪贴板，请改用 --input-file 或 --stdin。")

    if sys.platform == "darwin":
        proc = subprocess.run(
            ["pbpaste"], capture_output=True, text=True, encoding="utf-8", errors="replace", check=False
        )
        if proc.returncode == 0:
            return proc.stdout
        raise RuntimeError("无法通过 pbpaste 读取剪贴板，请改用 --input-file 或 --stdin。")

    # Linux / BSD：按 Wayland -> X11 顺序尝试
    for cmd in (
        ["wl-paste", "--no-newline"],
        ["xclip", "-selection", "clipboard", "-o"],
        ["xsel", "--clipboard", "--output"],
    ):
        if shutil.which(cmd[0]):
            proc = subprocess.run(
                cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", check=False
            )
            if proc.returncode == 0:
                return proc.stdout
    raise RuntimeError(
        "Linux 剪贴板不可用（未找到 wl-paste / xclip / xsel 或处于无头环境）；"
        "请改用 --input-file <path> 或 --stdin。"
    )


def clear_clipboard() -> bool:
    """跨平台清空系统剪贴板，避免敏感 Cookie 残留。"""
    if sys.platform == "win32":
        if _win32_clear_clipboard():
            return True
        for ps_bin in ("pwsh", "powershell"):
            if shutil.which(ps_bin):
                proc = subprocess.run(
                    [ps_bin, "-NoProfile", "-Command", "Set-Clipboard -Value ''"],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    check=False,
                )
                if proc.returncode == 0:
                    return True
        return False

    if sys.platform == "darwin":
        proc = subprocess.run(["pbcopy"], input="", text=True, capture_output=True, check=False)
        return proc.returncode == 0

    for cmd, stdin_val in (
        (["wl-copy", "--clear"], None),
        (["xclip", "-selection", "clipboard", "-i"], ""),
        (["xsel", "--clipboard", "--clear"], None),
    ):
        if shutil.which(cmd[0]):
            proc = subprocess.run(cmd, input=stdin_val, text=True, capture_output=True, check=False)
            if proc.returncode == 0:
                return True
    return False


# -----------------------------
# 多格式 Cookie 解析器
# -----------------------------


def _unescape_cmd_caret(text: str) -> str:
    """还原 Windows `Copy as cURL (cmd)` 中的 `^` 字符转义（如 `^^`、`^%`、`^&`、`^;`）。"""
    return re.sub(r"\^(.)", r"\1", text)


def _unescape_bash_single_quoted(text: str) -> str:
    """还原 bash 单引号字符串中的 `'\\''` 转义。"""
    return text.replace("'\\''", "'")


def _extract_cookie_header_from_curl_cmd(text: str) -> str | None:
    """解析 Chrome/Edge DevTools `Copy as cURL (cmd)` 格式中的 Cookie 串。"""
    if '^"' not in text:
        return None
    # 合并 Windows cmd 行尾续行符 `^`
    joined = re.sub(r"\^\r?\n\s*", " ", text)
    # 匹配 -b ^"..."^ 或 --cookie ^"..."^ 或 -H ^"cookie: ...^"
    for pattern in (
        r'(?:^|\s)(?:-b|--cookie)\s+\^"((?:(?!\^").)*)\^"',
        r'(?i)(?:^|\s)(?:-H|--header)\s+\^"cookie\s*:\s*((?:(?!\^").)*)\^"',
    ):
        match = re.search(pattern, joined, flags=re.DOTALL)
        if match:
            return _unescape_cmd_caret(match.group(1)).strip()
    return None


def _extract_cookie_header_from_curl_bash(text: str) -> str | None:
    """解析 DevTools `Copy as cURL (bash)` / POSIX cURL 格式中的 Cookie 串。"""
    if not re.match(r"^\s*curl(?:\.exe)?\s+", text, flags=re.IGNORECASE):
        return None
    # 合并 bash 反斜杠续行符 `\` 以及 Firefox Copy as cURL (Windows) 的 `^` 续行符
    joined = re.sub(r"[\\^]\r?\n\s*", " ", text)

    # 1) 单引号形式：支持 -b '...' / --cookie '...' / -b $'...'，兼容 '\'' 内部单引号
    single_q_body = r"((?:[^'\\]|\\.|'\\'')*)"
    for pattern in (
        rf"(?:^|\s)(?:-b|--cookie)\s+\$?'{single_q_body}'",
        rf"(?i)(?:^|\s)(?:-H|--header)\s+\$?'cookie\s*:\s*{single_q_body}'",
    ):
        match = re.search(pattern, joined, flags=re.DOTALL)
        if match:
            return _unescape_bash_single_quoted(match.group(1)).strip()

    # 2) 双引号形式：-b "..." / -H "cookie: ..."
    double_q_body = r'((?:[^"\\]|\\.)*)'
    for pattern in (
        rf'(?:^|\s)(?:-b|--cookie)\s+"{double_q_body}"',
        rf'(?i)(?:^|\s)(?:-H|--header)\s+"cookie\s*:\s*{double_q_body}"',
    ):
        match = re.search(pattern, joined, flags=re.DOTALL)
        if match:
            return match.group(1).replace('\\"', '"').strip()

    return None


def _extract_cookie_header_from_raw_headers(text: str) -> str | None:
    """从 DevTools `Raw Request Headers` 多行文本中提取 `cookie:` 行。"""
    match = re.search(r"(?im)^\s*cookie\s*:\s*(.+?)\s*$", text)
    if match:
        return match.group(1).strip()
    return None


def _parse_cookie_kv_string(cookie_str: str) -> list[dict[str, Any]]:
    """将分号分隔的 `k=v; k2=v2` 字符串规范化为白名单 Cookie 列表。"""
    cleaned = cookie_str.strip()
    if cleaned.lower().startswith("cookie:"):
        cleaned = cleaned.split(":", 1)[1].strip()

    by_name: dict[str, dict[str, Any]] = {}
    for segment in cleaned.split(";"):
        segment = segment.strip()
        if "=" not in segment:
            continue
        raw_name, raw_val = segment.split("=", 1)
        name = _KEY_ALIASES.get(raw_name.strip(), raw_name.strip())
        val = raw_val.strip()
        if not name or not val or name not in ALLOWED_GOOGLE_COOKIE_NAMES:
            continue
        # 若白名单 Cookie 值含非 ASCII 或控制字符（典型为截断/粘贴损坏），直接报错
        if any(ord(ch) < 0x20 or ord(ch) > 0x7E for ch in val):
            raise ValueError(
                f"Cookie 字段 `{name}` 包含非法控制字符或非 ASCII 字符，疑似复制损坏或被截断。"
            )
        by_name[name] = {
            "name": name,
            "value": val,
            "domain": default_cookie_domain(name),
            "path": "/",
            "secure": True,
        }
    return [by_name[k] for k in sorted(by_name.keys())]


def parse_cookies_input(raw_text: str) -> tuple[str, list[dict[str, Any]]]:
    """自动识别并解析多种 Cookie 输入格式，返回 `(检测格式名, 规范化白名单 Cookie 列表)`。"""
    text = raw_text.lstrip("\ufeff").strip()
    if not text:
        raise ValueError("输入内容为空，未读取到任何 Cookie 数据。")

    if "\u2026" in text:
        raise ValueError(
            "检测到省略号截断符（…，通常由 Chrome DevTools 折叠视图在 1024 字符处中间截断引起）。\n"
            "请改用 DevTools -> Network -> 右键 `app` 请求 -> `Copy` -> `Copy as cURL (bash)` "
            "（或开启 `Request Headers` 右上角 `Raw` 开关后复制）。"
        )

    # 识别误粘贴 PowerShell 脚本本身的常见失误
    if "Get-Clipboard" in text or "ConvertTo-Json" in text or "Set-Content" in text:
        raise ValueError(
            "检测到剪贴板内容似乎是 PowerShell 命令本身而非浏览器 Cookie；"
            "请先在浏览器 DevTools 中执行 Copy as cURL (bash) 后再按回车。"
        )

    # 1) JSON 输入（对象字典 / cookie_header / Cookie-Editor 列表）
    if text[0] in ("{", "["):
        try:
            data = json.loads(text)
        except json.JSONDecodeError as exc:
            raise ValueError(f"输入以 `{text[0]}` 开头但不是合法 JSON（位置 {exc.pos}）。") from None

        if isinstance(data, list):
            exact_auth: dict[str, dict[str, Any]] = {}
            fallback_auth: dict[str, dict[str, Any]] = {}
            others: dict[tuple[str, str], dict[str, Any]] = {}
            for item in data:
                if not isinstance(item, dict):
                    continue
                name = _KEY_ALIASES.get(str(item.get("name", "")).strip(), str(item.get("name", "")).strip())
                val = str(item.get("value", "")).strip()
                domain = str(item.get("domain", "")).strip().lower()
                path_val = str(item.get("path", "/") or "/")
                secure_flag = bool(item.get("secure", True))
                expires_val = item.get("expires", item.get("expirationDate"))
                if not name or not val or name not in ALLOWED_GOOGLE_COOKIE_NAMES:
                    continue
                if any(ord(ch) < 0x20 or ord(ch) > 0x7E for ch in val):
                    raise ValueError(f"Cookie 列表中 `{name}` 包含非法字符。")
                if not domain:
                    domain = default_cookie_domain(name)
                is_google = domain in (".google.com", "google.com") or domain.endswith(".google.com")
                if not is_google:
                    continue
                if name in GEMINI_HOST_ONLY_COOKIES and domain.lstrip(".") != "gemini.google.com":
                    continue
                entry: dict[str, Any] = {
                    "name": name,
                    "value": val,
                    "domain": domain,
                    "path": path_val,
                    "secure": secure_flag,
                }
                if isinstance(expires_val, (int, float)) and expires_val > 0:
                    entry["expires"] = int(expires_val)
                if name in ("__Secure-1PSID", "__Secure-1PSIDTS"):
                    if domain == ".google.com":
                        exact_auth[name] = entry
                    else:
                        fallback_auth[name] = entry
                else:
                    others[(name, domain)] = entry

            merged: list[dict[str, Any]] = []
            for key in ("__Secure-1PSID", "__Secure-1PSIDTS"):
                chosen = exact_auth.get(key) or fallback_auth.get(key)
                if chosen:
                    merged.append(chosen)
            merged.extend(others.values())
            merged.sort(key=lambda c: (c["name"], c["domain"]))
            return "json_cookie_list", merged

        if isinstance(data, dict):
            by_name: dict[str, dict[str, Any]] = {}
            header_val = data.get("cookie_header") or data.get("cookie") or data.get("Cookie")
            if isinstance(header_val, str) and header_val.strip():
                if "\u2026" in header_val:
                    raise ValueError("JSON 中 `cookie_header` 包含省略号截断符（…），已拒绝导入。")
                for item in _parse_cookie_kv_string(header_val):
                    by_name[item["name"]] = item
            for raw_k, raw_v in data.items():
                if raw_k in ("cookie_header", "cookie", "Cookie"):
                    continue
                if not isinstance(raw_v, str) or not raw_v.strip():
                    continue
                name = _KEY_ALIASES.get(raw_k.strip(), raw_k.strip())
                val = raw_v.strip()
                if name not in ALLOWED_GOOGLE_COOKIE_NAMES:
                    continue
                if any(ord(ch) < 0x20 or ord(ch) > 0x7E for ch in val):
                    raise ValueError(f"JSON 字段 `{name}` 包含非法字符。")
                by_name[name] = {
                    "name": name,
                    "value": val,
                    "domain": default_cookie_domain(name),
                    "path": "/",
                    "secure": True,
                }
            fmt = "json_cookie_header" if header_val else "json_dict"
            return fmt, [by_name[k] for k in sorted(by_name.keys())]

        raise ValueError("JSON 顶层结构不支持，须为对象字典或 Cookie 列表。")

    # 2) Copy as cURL (cmd)
    cmd_cookie = _extract_cookie_header_from_curl_cmd(text)
    if cmd_cookie is not None:
        return "curl_cmd", _parse_cookie_kv_string(cmd_cookie)

    # 3) Copy as cURL (bash / POSIX)
    bash_cookie = _extract_cookie_header_from_curl_bash(text)
    if bash_cookie is not None:
        return "curl_bash", _parse_cookie_kv_string(bash_cookie)

    # 4) Raw Request Headers（含多行 HTTP 头，且存在 `cookie:` 行）
    if "\n" in text:
        raw_hdr = _extract_cookie_header_from_raw_headers(text)
        if raw_hdr is not None:
            return "raw_headers", _parse_cookie_kv_string(raw_hdr)

    # 5) 裸 Cookie 字符串（单行 `k=v; k2=v2` 或 `cookie: k=v; ...`）
    if "=" in text:
        return "raw_cookie_string", _parse_cookie_kv_string(text)

    raise ValueError(
        "无法识别输入格式。支持：Copy as cURL (bash/cmd)、Raw Request Headers、裸 Cookie 串、JSON 字典或 Cookie-Editor 列表。"
    )


def validate_and_summarize(
    cookies: list[dict[str, Any]],
    allow_partial: bool = False,
) -> tuple[dict[str, Any], list[str]]:
    """校验必需字段并生成零明文摘要与告警列表。"""
    by_name = {c["name"]: c["value"] for c in cookies}
    psid = by_name.get("__Secure-1PSID")
    psidts = by_name.get("__Secure-1PSIDTS")
    osid = by_name.get("OSID")
    secure_osid = by_name.get("__Secure-OSID")
    psidcc = by_name.get("__Secure-1PSIDCC")

    if not psid:
        raise ValueError(
            "未解析到必需的 `__Secure-1PSID`（请确认已登录专用副账号进入 https://gemini.google.com/app，"
            "并在 DevTools -> Network 右键 `app` 请求选择 `Copy -> Copy as cURL (bash)`）。"
        )

    warnings_list: list[str] = []
    has_any_osid = bool(osid or secure_osid)
    if not has_any_osid:
        msg = (
            "未检测到 `OSID` 或 `__Secure-OSID`（Google 现已对 gemini.google.com/app 强制校验 host-only OSID，"
            "缺少该 Cookie 会被 302 跳转至 ServiceLogin?osid=1）。"
        )
        if not allow_partial:
            raise ValueError(f"{msg} 若确需强制写入，可附加 --allow-partial。")
        warnings_list.append(msg)

    if not psidts:
        warnings_list.append(
            "未检测到 `__Secure-1PSIDTS`（部分账号登录初期可能暂缺；如后续鉴权失败，请刷新页面或发一句 hi 后重新复制）。"
        )

    summary = {
        "cookie_count": len(cookies),
        "cookie_names": sorted(by_name.keys()),
        "total_value_bytes": sum(len(v.encode("utf-8")) for v in by_name.values()),
        "has_1psid": True,
        "has_1psidts": bool(psidts),
        "has_osid": bool(osid),
        "has_secure_osid": bool(secure_osid),
        "has_1psidcc": bool(psidcc),
        "psid_sha256_prefix": sha256_prefix(psid),
        "psidts_sha256_prefix": sha256_prefix(psidts),
        "osid_sha256_prefix": sha256_prefix(osid),
        "secure_osid_sha256_prefix": sha256_prefix(secure_osid),
    }
    return summary, warnings_list


def atomic_write_cookies(output_path: Path, cookies: list[dict[str, Any]]) -> None:
    """原子写入 UTF-8 无 BOM JSON 文件，并严格收紧目录与文件权限。"""
    secure_directory(output_path.parent)
    payload = json.dumps(cookies, ensure_ascii=False, indent=2) + "\n"

    fd, tmp_name = tempfile.mkstemp(
        prefix=".cookies_import_",
        suffix=".tmp",
        dir=str(output_path.parent),
    )
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(payload)
            fh.flush()
            os.fsync(fh.fileno())
        if os.name == "posix":
            os.chmod(tmp_path, 0o600)
        os.replace(tmp_path, output_path)
        secure_file(output_path)
    except BaseException:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


# -----------------------------
# CLI 入口
# -----------------------------


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="将专用副账号的 Gemini Cookie 安全导入至 ~/.config/gemini-web-mcp/cookies.json（绝不输出明文）。"
    )
    src = parser.add_mutually_exclusive_group()
    src.add_argument(
        "--interactive",
        action="store_true",
        help="交互模式（默认）：提示并暂停，等待复制后从系统剪贴板读取。",
    )
    src.add_argument(
        "--from-clipboard",
        action="store_true",
        help="直接读取当前系统剪贴板（不暂停等待回车）。",
    )
    src.add_argument(
        "--input-file",
        type=str,
        default=None,
        help="从指定文本/JSON 文件读取（适合无头 Linux 导入 export_cookies 产物）。",
    )
    src.add_argument(
        "--stdin",
        action="store_true",
        help="从标准输入读取（适合管道或无头机导入）。",
    )
    parser.add_argument(
        "--output",
        type=str,
        default=None,
        help="目标文件路径（默认 $GEMINI_WEB_HOME/cookies.json 或 ~/.config/gemini-web-mcp/cookies.json）。",
    )
    parser.add_argument(
        "--allow-partial",
        action="store_true",
        help="允许缺少 OSID/__Secure-OSID 时仍写入（默认严格要求含 1PSID 与 OSID）。",
    )
    parser.add_argument(
        "--clear-clipboard",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="剪贴板模式下写入成功后自动清空剪贴板（默认开启，可用 --no-clear-clipboard 关闭）。",
    )
    return parser


def main() -> int:
    parser = build_parser()
    args = parser.parse_args()
    output_path = Path(args.output).expanduser() if args.output else default_output_path()

    used_clipboard = False
    try:
        if args.input_file:
            in_path = Path(args.input_file).expanduser()
            if not in_path.is_file():
                raise FileNotFoundError(f"输入文件不存在：{in_path}")
            raw_text = in_path.read_text(encoding="utf-8-sig")
        elif args.stdin:
            raw_text = sys.stdin.read()
        elif args.from_clipboard:
            used_clipboard = True
            raw_text = read_clipboard()
        else:
            # 默认 --interactive
            used_clipboard = True
            print(
                "=== gemini-web 专用副账号 Cookie 安全导入 ===\n"
                "请按以下步骤操作（仅使用专用副账号，切勿使用主账号）：\n"
                "  1. 在非 DBSC 浏览器窗口（Firefox 隐私窗口，或禁用 DBSC 的独立 Chrome 无痕窗口）登录副账号并打开 https://gemini.google.com/app\n"
                "  2. 按 F12 打开 DevTools -> 切到 Network（网络）-> 刷新页面\n"
                "  3. 右键点击最上方的 `app` 文档请求 -> 选择 `Copy` -> `Copy as cURL (bash)`（Windows 下选 `Copy as cURL (cmd)` 或 `Raw` 请求头同样支持）\n"
                "  4. 复制完成后，回到本终端按【回车】继续...\n",
                flush=True,
            )
            try:
                input("已复制好 Cookie / cURL 后请按 Enter 键（Ctrl+C 取消）：")
            except (EOFError, KeyboardInterrupt):
                print("\n已取消导入，未修改任何文件。", file=sys.stderr)
                return 130
            raw_text = read_clipboard()

        detected_format, cookies = parse_cookies_input(raw_text)
        summary, warnings_list = validate_and_summarize(cookies, allow_partial=args.allow_partial)
        atomic_write_cookies(output_path, cookies)

        clipboard_cleared = False
        if used_clipboard and args.clear_clipboard:
            clipboard_cleared = clear_clipboard()

        result = {
            "ok": True,
            "output_path": str(output_path),
            "detected_format": detected_format,
            "clipboard_cleared": clipboard_cleared,
            "warnings": warnings_list,
            "summary": summary,
        }
        print(json.dumps(result, ensure_ascii=False, indent=2))
        if used_clipboard:
            print(
                "\n提示：请现在**直接关闭**刚才的副账号浏览器窗口（切勿点击“退出登录 / Sign out”）。",
                file=sys.stderr,
            )
        return 0
    except Exception as exc:
        # 绝不将任何可能含明文的原始文本带入异常打印
        print(f"[导入失败] {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
