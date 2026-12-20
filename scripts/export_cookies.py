#!/usr/bin/env python3
"""专用副账号 Cookie 安全导出与迁移脚本（桌面端 -> 无头 Linux 机）。

用途：
1. 从本机已导入的 `~/.config/gemini-web-mcp/cookies.json`（或 `--input-file` 指定文件）打包
   标准化、分域隔离（`.google.com` / `gemini.google.com`）的白名单 Cookie JSON 文件；
2. 或从用户**显式指定**的专用副账号浏览器 Profile（`--profile <browser:profile>`，如
   `firefox:<profile>` 或 Linux `chrome:<profile>` / `chromium:<profile>`）提取并导出。

安全规范：
- 严禁在未指定 `--profile` 时扫描本机默认浏览器（保障主账号隔离）。
- 任何情况下绝不在 stdout / stderr / 异常信息中输出任何 Cookie 明文；
  仅输出 Cookie 名称、布尔存在性与 8 位 SHA-256 哈希前缀。
- 输出文件以 UTF-8 无 BOM 原子写入，并立即收紧权限（POSIX `0600` / Windows `icacls`）。
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
from pathlib import Path
from typing import Any

# 允许直接通过 `python scripts/export_cookies.py` 运行（无需强制已安装 editable 包）
_PROJECT_ROOT = Path(__file__).resolve().parents[1]
_SRC_DIR = _PROJECT_ROOT / "src"
if _SRC_DIR.is_dir() and str(_SRC_DIR) not in sys.path:
    sys.path.insert(0, str(_SRC_DIR))

from gemini_web_mcp.auth import (  # noqa: E402
    CookieBundle,
    _load_from_cookies_file,
    _load_from_explicit_browser_profile,
)
from gemini_web_mcp.config import (  # noqa: E402
    GeminiWebMCPError,
    SecretRedactor,
    ensure_secure_dir,
    secure_file,
)

# Windows 控制台强制使用 UTF-8，避免中文输出乱码
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")


def default_input_cookies_path() -> Path:
    """默认源文件路径：优先读取 GEMINI_WEB_HOME，否则 ~/.config/gemini-web-mcp/cookies.json。"""
    home_override = os.environ.get("GEMINI_WEB_HOME", "").strip()
    base = Path(home_override).expanduser() if home_override else Path.home() / ".config" / "gemini-web-mcp"
    return base / "cookies.json"


def bundle_to_normalized_cookie_list(bundle: CookieBundle) -> list[dict[str, Any]]:
    """将 CookieBundle 转换为与 import_cookies.py 完全兼容的标准分域 JSON Cookie 列表。"""
    items: list[dict[str, Any]] = []
    for name, value, domain in bundle.to_cookie_entries():
        items.append(
            {
                "name": name,
                "value": value,
                "domain": domain,
                "path": "/",
                "secure": True,
            }
        )
    items.sort(key=lambda c: (c["name"], c["domain"]))
    return items


def atomic_write_export_file(output_path: Path, cookies: list[dict[str, Any]]) -> Path:
    """原子写入 UTF-8 无 BOM 导出文件，并全程收紧目标文件权限（绝不篡改已存在的父目录权限）。"""
    target = Path(output_path).expanduser().resolve()
    # 仅在父目录原本不存在（由本次新建）时收紧父目录权限，避免误改当前目录 / $HOME / /tmp 权限
    if not target.parent.exists():
        ensure_secure_dir(target.parent)
    payload = json.dumps(cookies, ensure_ascii=False, indent=2) + "\n"

    fd, tmp_name = tempfile.mkstemp(
        prefix=".cookies_export_",
        suffix=".tmp",
        dir=str(target.parent),
    )
    tmp_path = Path(tmp_name)
    fd_owned = True
    try:
        # 写入敏感 Cookie 正文之前即先收紧临时文件权限（POSIX 0600 / Windows icacls）
        secure_file(tmp_path)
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
    return target


def _is_windows_abe_error(exc: Exception) -> bool:
    raw = f"{type(exc).__name__}: {exc}"
    return (
        type(exc).__name__ == "BrowserCookieError"
        or "Unable to get key for cookie decryption" in raw
        or "App-Bound" in raw
    )


def export_cookies(
    *,
    output_path: Path,
    input_file: Path | None = None,
    profile: str | None = None,
    allow_partial: bool = False,
    redactor: SecretRedactor | None = None,
) -> dict[str, Any]:
    """执行专用副账号 Cookie 标准化导出并返回零明文摘要字典。"""
    active_redactor = redactor if redactor is not None else SecretRedactor()

    if profile is not None:
        cleaned_profile = profile.strip()
        if not cleaned_profile or ":" not in cleaned_profile:
            raise ValueError(
                "参数 --profile 格式须为 `<browser>:<profile>`（例如 `firefox:secondary` 或 "
                "`chrome:Profile 2`），本脚本绝不无参扫描本机默认浏览器。"
            )
        try:
            bundle = _load_from_explicit_browser_profile(cleaned_profile)
        except Exception as exc:
            if _is_windows_abe_error(exc):
                raise RuntimeError(
                    f"从浏览器 Profile `{cleaned_profile}` 解密失败（Windows Chrome/Edge 127+ 启用了 "
                    "App-Bound Encryption 保护，第三方库无法直接读取 v20 加密 Cookie）。\n"
                    "请改用以下两种可靠方式之一：\n"
                    "  1. 先在非无痕的专用副账号浏览器窗口打开 https://gemini.google.com/app，"
                    "用 `uv run --frozen python scripts/import_cookies.py` 导入至本机 cookies.json，再不带 --profile 执行本导出脚本；\n"
                    "  2. 或改用非无痕专用 Firefox Profile（`--profile firefox:<profile>`）导出。"
                ) from None
            raise RuntimeError(
                f"从显式浏览器 Profile `{cleaned_profile}` 读取 Cookie 失败："
                f"{active_redactor.redact(f'{type(exc).__name__}: {exc}')}"
            ) from None
    else:
        src_path = Path(input_file).expanduser() if input_file is not None else default_input_cookies_path()
        try:
            bundle = _load_from_cookies_file(src_path)
        except GeminiWebMCPError as exc:
            raise FileNotFoundError(
                f"无法从源文件（{src_path}）加载副账号 Cookie：{active_redactor.redact(exc.message)}\n"
                "提示：如需从专用副账号浏览器 Profile 直接导出，请显式传入 `--profile <browser>:<profile>`"
                "（绝不会自动扫描默认浏览器）。"
            ) from None

    bundle.register_secrets(active_redactor)

    warnings_list: list[str] = []
    if not bundle.has_osid:
        msg = (
            "未检测到 `OSID` 或 `__Secure-OSID`（Google 现对 gemini.google.com/app 强制校验 host-only OSID，"
            "缺失会被 302 跳转至 ServiceLogin?osid=1）。"
        )
        if not allow_partial:
            raise ValueError(f"{msg} 如确需强制导出，请附加 --allow-partial。")
        warnings_list.append(msg)

    if not bundle.secure_1psidts:
        warnings_list.append(
            "未检测到 `__Secure-1PSIDTS`（若目标无头机鉴权失败，请在副账号浏览器刷新页面后重新导入再导出）。"
        )

    normalized_cookies = bundle_to_normalized_cookie_list(bundle)
    written_path = atomic_write_export_file(output_path, normalized_cookies)

    return {
        "ok": True,
        "source": bundle.source,
        "output_path": str(written_path),
        "warnings": warnings_list,
        "summary": bundle.summary(),
    }


def _format_transfer_guide(export_path: Path) -> str:
    remote_tmp = f"/tmp/{export_path.name}"
    return (
        "\n=== 无头 Linux 机迁移与安全清理指引 ===\n"
        "1. 将导出文件加密传输至目标无头 Linux 机（切勿通过聊天工具或明文剪贴板发送）：\n"
        f"   scp \"{export_path}\" <user>@<host>:{remote_tmp}\n"
        "2. 登录目标无头 Linux 机，收紧临时文件权限并导入至 ~/.config/gemini-web-mcp/cookies.json：\n"
        f"   chmod 600 {remote_tmp}\n"
        f"   uv run --frozen python scripts/import_cookies.py --input-file {remote_tmp}\n"
        "3. 导入成功后，务必**立即删除**目标机与本机的临时导出文件：\n"
        f"   # 目标 Linux 机：rm -f {remote_tmp}\n"
        f"   # 本机（Windows PowerShell）：Remove-Item -Force \"{export_path}\"\n"
        f"   # 本机（Linux/macOS）：rm -f \"{export_path}\"\n"
    )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "将专用副账号的 Gemini Cookie 打包导出为受限权限 JSON（用于桌面端向无头 Linux 机安全迁移，绝不输出明文）。"
        )
    )
    src = parser.add_mutually_exclusive_group()
    src.add_argument(
        "--input-file",
        type=str,
        default=None,
        help="从指定 Cookie 文件读取并标准化导出（默认读取 $GEMINI_WEB_HOME/cookies.json 或 ~/.config/gemini-web-mcp/cookies.json）。",
    )
    src.add_argument(
        "--profile",
        type=str,
        default=None,
        help=(
            "显式指定专用副账号浏览器 Profile（格式 `<browser>:<profile>`，例如 `firefox:secondary` 或 "
            "Linux `chrome:Profile 2` / `chromium:Secondary`）。绝不无参扫描本机默认浏览器。"
        ),
    )
    parser.add_argument(
        "-o",
        "--output",
        type=str,
        default="gemini-web-cookies-export.json",
        help="导出目标文件路径（默认：./gemini-web-cookies-export.json，写入后自动收紧权限为 0600 / icacls）。",
    )
    parser.add_argument(
        "--allow-partial",
        action="store_true",
        help="允许缺少 OSID/__Secure-OSID 时仍导出（默认严格要求同时包含 1PSID 与 OSID）。",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    redactor = SecretRedactor()

    try:
        result = export_cookies(
            output_path=Path(args.output),
            input_file=Path(args.input_file) if args.input_file else None,
            profile=args.profile,
            allow_partial=args.allow_partial,
            redactor=redactor,
        )
        print(json.dumps(result, ensure_ascii=False, indent=2))
        print(_format_transfer_guide(Path(result["output_path"])), file=sys.stderr)
        return 0
    except Exception as exc:
        safe_msg = redactor.redact(f"{type(exc).__name__}: {exc}")
        print(f"[导出失败] {safe_msg}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
