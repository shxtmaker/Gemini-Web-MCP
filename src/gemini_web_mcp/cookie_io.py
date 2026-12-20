"""专用副账号 Cookie 解析、指纹计算、原子落盘与跨平台剪贴板安全 I/O 模块。

设计目标：
- 纯 Python 标准库实现，供服务端（`auth.py` / `client.py` / `server.py` / `bridge.py`）与
  CLI 脚本（`scripts/import_cookies.py`）共同复用，保证解析规则、白名单与域隔离 100% 一致。
- 任何返回值、摘要与异常消息绝不包含 Cookie 明文，仅暴露名称、布尔标志、长度及 SHA-256 前缀。
"""

from __future__ import annotations

import ctypes
import getpass
import hashlib
import hmac
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Mapping
from pathlib import Path
from typing import Any

# host-only Cookie（须严格绑定至 gemini.google.com，避免发往 accounts.google.com/RotateCookies）
GEMINI_HOST_ONLY_COOKIES: frozenset[str] = frozenset({"OSID", "__Secure-OSID"})

# 允许落盘与注入的 Google / Gemini 认证与会话 Cookie 白名单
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

# 兼容扁平 JSON 字典与请求头中的常见别名键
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


# -----------------------------
# 安全辅助函数与指纹计算
# -----------------------------


def sha256_prefix(value: str | None, length: int = 8) -> str | None:
    """仅返回敏感值的 SHA-256 小写十六进制前缀，绝不返回明文。"""
    if not value or length <= 0:
        return None
    return hashlib.sha256(value.encode("utf-8")).hexdigest()[:length]


def compute_session_fingerprint(
    cookies_or_map: list[dict[str, Any]] | Mapping[str, Any] | Any,
) -> str | None:
    """计算稳定会话指纹：`SHA-256(f"{psid}\\n{osid}\\n{secure_osid}")` 前 16 位小写十六进制。

    - 严格排除 `__Secure-1PSIDTS`、`SIDCC` 等高频轮换 Cookie，仅反映登录会话本身变化；
    - 缺少 `__Secure-1PSID` 时返回 `None`；
    - 算法与配套浏览器扩展（Chromium / Firefox）保持字节级一致。
    """
    psid = ""
    osid = ""
    secure_osid = ""

    if isinstance(cookies_or_map, Mapping):
        normalized: dict[str, str] = {}
        for raw_k, raw_v in cookies_or_map.items():
            if not isinstance(raw_v, str):
                continue
            name = _KEY_ALIASES.get(str(raw_k).strip(), str(raw_k).strip())
            val = raw_v.strip()
            if name and val:
                normalized[name] = val
        psid = normalized.get("__Secure-1PSID", "")
        osid = normalized.get("OSID", "")
        secure_osid = normalized.get("__Secure-OSID", "")
    elif isinstance(cookies_or_map, (list, tuple)):
        psid_exact = ""
        psid_fallback = ""
        for item in cookies_or_map:
            if not isinstance(item, Mapping):
                continue
            raw_name = str(item.get("name", "")).strip()
            name = _KEY_ALIASES.get(raw_name, raw_name)
            val = str(item.get("value", "")).strip()
            domain = str(item.get("domain", "")).strip().lower()
            if not name or not val:
                continue
            if name == "__Secure-1PSID":
                if domain == ".google.com":
                    psid_exact = val
                elif not domain or domain == "google.com" or domain.endswith(".google.com"):
                    psid_fallback = val
            elif name == "OSID":
                if not domain or domain.lstrip(".") == "gemini.google.com":
                    osid = val
            elif name == "__Secure-OSID":
                if not domain or domain.lstrip(".") == "gemini.google.com":
                    secure_osid = val
        psid = psid_exact or psid_fallback
    elif hasattr(cookies_or_map, "secure_1psid") and hasattr(cookies_or_map, "gemini_cookies"):
        psid = str(getattr(cookies_or_map, "secure_1psid", "") or "").strip()
        gem_map = getattr(cookies_or_map, "gemini_cookies", None)
        if isinstance(gem_map, Mapping):
            osid = str(gem_map.get("OSID", "") or "").strip()
            secure_osid = str(gem_map.get("__Secure-OSID", "") or "").strip()

    if not psid:
        return None

    payload = f"{psid}\n{osid}\n{secure_osid}".encode("utf-8")
    return hashlib.sha256(payload).hexdigest()[:16]


def default_output_path() -> Path:
    """默认输出路径：优先读取 GEMINI_WEB_HOME，否则 ~/.config/gemini-web-mcp/cookies.json。"""
    home_override = os.environ.get("GEMINI_WEB_HOME", "").strip()
    base = (
        Path(home_override).expanduser()
        if home_override
        else Path.home() / ".config" / "gemini-web-mcp"
    )
    return base / "cookies.json"


def default_cookie_domain(name: str) -> str:
    """为扁平键值或请求头中缺失 domain 的 Cookie 分配正确作用域。"""
    return "gemini.google.com" if name in GEMINI_HOST_ONLY_COOKIES else ".google.com"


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
    """在 Windows 上调用 icacls 移除继承权限并仅授予当前用户完全控制权。"""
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
        pass


def secure_directory(path: Path) -> None:
    """创建并收紧目录权限（POSIX 0700；Windows 使用 icacls 去继承仅授权当前用户）。"""
    target = Path(path).expanduser()
    target.mkdir(parents=True, exist_ok=True)
    if os.name == "posix":
        os.chmod(target, 0o700)
    elif os.name == "nt":
        _run_windows_icacls(target, "(OI)(CI)F")


def secure_file(path: Path) -> None:
    """收紧目标文件权限（POSIX 0600；Windows 使用 icacls 去继承仅授权当前用户）。"""
    target = Path(path).expanduser()
    if not target.exists():
        return
    if os.name == "posix":
        os.chmod(target, 0o600)
    elif os.name == "nt":
        _run_windows_icacls(target, "F")


def compute_file_signature(path: Path) -> tuple[int, int, str] | None:
    """计算文件签名 `(st_mtime_ns, st_size, sha256_hex)`；文件不存在返回 `None`。"""
    target = Path(path).expanduser()
    try:
        if not target.is_file():
            return None
        st = target.stat()
        digest = hashlib.sha256(target.read_bytes()).hexdigest()
        return (st.st_mtime_ns, st.st_size, digest)
    except OSError:
        return None


def clear_cookies_file(output_path: Path) -> bool:
    """安全删除目标 `cookies.json` 文件；文件原本存在且删除成功返回 True，不存在返回 False。"""
    target = Path(output_path).expanduser()
    if not target.exists() and not target.is_symlink():
        return False
    try:
        if target.is_file() and not target.is_symlink():
            try:
                size = target.stat().st_size
                if 0 < size <= 1024 * 1024:
                    with target.open("r+b") as fh:
                        fh.write(b"\x00" * size)
                        fh.flush()
            except OSError:
                pass
        target.unlink()
        return True
    except FileNotFoundError:
        return False


# -----------------------------
# 跨平台剪贴板读写与安全清空
# -----------------------------


def _win32_read_clipboard() -> str | None:
    """在 Windows 上优先通过 Win32 API 读取 Unicode 剪贴板（零子进程开销、不限长度）。"""
    CF_UNICODETEXT = 13
    try:
        user32 = ctypes.windll.user32
        kernel32 = ctypes.windll.kernel32
    except AttributeError:
        return None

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


def _win32_write_clipboard(text: str) -> bool:
    """在 Windows 上优先通过 Win32 API 写入 Unicode 剪贴板（CF_UNICODETEXT）。"""
    CF_UNICODETEXT = 13
    GMEM_MOVEABLE = 0x0002
    try:
        user32 = ctypes.windll.user32
        kernel32 = ctypes.windll.kernel32
    except AttributeError:
        return False

    user32.OpenClipboard.argtypes = [ctypes.c_void_p]
    user32.OpenClipboard.restype = ctypes.c_bool
    user32.EmptyClipboard.argtypes = []
    user32.EmptyClipboard.restype = ctypes.c_bool
    user32.SetClipboardData.argtypes = [ctypes.c_uint, ctypes.c_void_p]
    user32.SetClipboardData.restype = ctypes.c_void_p
    user32.CloseClipboard.argtypes = []
    user32.CloseClipboard.restype = ctypes.c_bool

    kernel32.GlobalAlloc.argtypes = [ctypes.c_uint, ctypes.c_size_t]
    kernel32.GlobalAlloc.restype = ctypes.c_void_p
    kernel32.GlobalLock.argtypes = [ctypes.c_void_p]
    kernel32.GlobalLock.restype = ctypes.c_void_p
    kernel32.GlobalUnlock.argtypes = [ctypes.c_void_p]
    kernel32.GlobalUnlock.restype = ctypes.c_bool
    kernel32.GlobalFree.argtypes = [ctypes.c_void_p]
    kernel32.GlobalFree.restype = ctypes.c_void_p

    raw_bytes = text.encode("utf-16-le") + b"\x00\x00"
    h_mem = kernel32.GlobalAlloc(GMEM_MOVEABLE, len(raw_bytes))
    if not h_mem:
        return False

    ptr = kernel32.GlobalLock(h_mem)
    if not ptr:
        kernel32.GlobalFree(h_mem)
        return False
    try:
        ctypes.memmove(ptr, raw_bytes, len(raw_bytes))
    finally:
        kernel32.GlobalUnlock(h_mem)

    if not user32.OpenClipboard(None):
        kernel32.GlobalFree(h_mem)
        return False

    try:
        if not user32.EmptyClipboard():
            kernel32.GlobalFree(h_mem)
            return False
        if not user32.SetClipboardData(CF_UNICODETEXT, h_mem):
            kernel32.GlobalFree(h_mem)
            return False
        # SetClipboardData 成功后由系统接管该内存句柄，绝不可再 GlobalFree
        return True
    finally:
        user32.CloseClipboard()


def _win32_clear_clipboard() -> bool:
    """在 Windows 上通过 Win32 API 清空剪贴板。"""
    try:
        user32 = ctypes.windll.user32
    except AttributeError:
        return False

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


def write_clipboard(text: str) -> bool:
    """跨平台写入系统剪贴板文本（避免将敏感内容通过命令行参数暴露）。"""
    if sys.platform == "win32":
        if _win32_write_clipboard(text):
            return True
        for ps_bin in ("pwsh", "powershell"):
            if shutil.which(ps_bin):
                proc = subprocess.run(
                    [
                        ps_bin,
                        "-NoProfile",
                        "-Command",
                        "[Console]::InputEncoding = [System.Text.Encoding]::UTF8; "
                        "$val = [Console]::In.ReadToEnd(); Set-Clipboard -Value $val",
                    ],
                    input=text,
                    text=True,
                    encoding="utf-8",
                    capture_output=True,
                    check=False,
                )
                if proc.returncode == 0:
                    return True
        return False

    if sys.platform == "darwin":
        if not shutil.which("pbcopy"):
            return False
        proc = subprocess.run(
            ["pbcopy"],
            input=text,
            text=True,
            encoding="utf-8",
            capture_output=True,
            check=False,
        )
        return proc.returncode == 0

    # Linux / BSD：按 Wayland -> X11 顺序尝试
    for cmd in (
        ["wl-copy"],
        ["xclip", "-selection", "clipboard", "-i"],
        ["xsel", "--clipboard", "--input"],
    ):
        if shutil.which(cmd[0]):
            proc = subprocess.run(
                cmd,
                input=text,
                text=True,
                encoding="utf-8",
                capture_output=True,
                check=False,
            )
            if proc.returncode == 0:
                return True
    return False


def clear_clipboard() -> bool:
    """跨平台清空系统剪贴板，避免敏感 Cookie 或配对 Token 残留。"""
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
        if not shutil.which("pbcopy"):
            return False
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


def clear_clipboard_if_unchanged(expected_text: str) -> bool:
    """仅当当前剪贴板内容的 SHA-256 与 `expected_text` 一致时清空剪贴板，返回是否执行了清空。"""
    try:
        current = read_clipboard()
    except Exception:
        return False

    expected_digest = hashlib.sha256(expected_text.encode("utf-8")).digest()
    current_digest = hashlib.sha256(current.encode("utf-8")).digest()
    if not hmac.compare_digest(current_digest, expected_digest):
        return False
    return clear_clipboard()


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
                name = _KEY_ALIASES.get(
                    str(item.get("name", "")).strip(), str(item.get("name", "")).strip()
                )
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
                if name in GEMINI_HOST_ONLY_COOKIES:
                    if domain.lstrip(".") != "gemini.google.com":
                        continue
                    domain = "gemini.google.com"
                entry: dict[str, Any] = {
                    "name": name,
                    "value": val,
                    "domain": domain,
                    "path": path_val,
                    "secure": secure_flag,
                }
                if isinstance(expires_val, (int, float)) and not isinstance(expires_val, bool) and expires_val > 0:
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
    """校验必需字段并生成零明文摘要（含 16 位 `session_fingerprint`）与告警列表。"""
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
        "session_fingerprint": compute_session_fingerprint(cookies),
    }
    return summary, warnings_list


def atomic_write_cookies(output_path: Path, cookies: list[dict[str, Any]]) -> None:
    """原子写入 UTF-8 无 BOM JSON 文件，并严格收紧目录与文件权限。"""
    target = Path(output_path).expanduser()
    secure_directory(target.parent)
    payload = json.dumps(cookies, ensure_ascii=False, indent=2) + "\n"

    fd, tmp_name = tempfile.mkstemp(
        prefix=".cookies_import_",
        suffix=".tmp",
        dir=str(target.parent),
    )
    tmp_path = Path(tmp_name)
    fd_owned = True
    try:
        if os.name == "posix":
            os.chmod(tmp_path, 0o600)
        fd_owned = False
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(payload)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, target)
        secure_file(target)
    except BaseException:
        if fd_owned:
            try:
                os.close(fd)
            except OSError:
                pass
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


__all__ = [
    "ALLOWED_GOOGLE_COOKIE_NAMES",
    "GEMINI_HOST_ONLY_COOKIES",
    "_KEY_ALIASES",
    "atomic_write_cookies",
    "clear_clipboard",
    "clear_clipboard_if_unchanged",
    "clear_cookies_file",
    "compute_file_signature",
    "compute_session_fingerprint",
    "default_cookie_domain",
    "default_output_path",
    "parse_cookies_input",
    "read_clipboard",
    "secure_directory",
    "secure_file",
    "sha256_prefix",
    "validate_and_summarize",
    "write_clipboard",
]
