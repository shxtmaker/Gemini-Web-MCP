#!/usr/bin/env python3
"""专用副账号 Cookie 安全导入工具（gemini-web Antigravity 插件）。

本脚本为 `gemini_web_mcp.cookie_io` 的轻量 CLI 薄封装，保留全部原命令行参数与导出符号。

用途：
- 桌面端（Windows / Linux / macOS）：默认交互式引导用户从浏览器 DevTools 复制
  `Copy as cURL (bash)` / `Copy as cURL (cmd)` / `Raw Request Headers` / Cookie JSON，
  从剪贴板安全解析、防截断校验、原子写入 `~/.config/gemini-web-mcp/cookies.json`，
  收紧文件权限并默认自动清空剪贴板。
- 无头端（Linux Headless）：支持 `--input-file <path>` 或 `--stdin` 导入由桌面端导出的
  Cookie 文件（JSON 字典 / Cookie-Editor 列表 / cURL / 裸 Cookie 串）。

安全规范：
- 任何情况下绝不在 stdout / stderr / 异常信息中输出任何 Cookie 明文；
  仅输出 Cookie 名称、布尔存在性、长度与 SHA-256 哈希前缀。
- 检测到 Chrome DevTools 1024 字符省略号截断符（`…` / U+2026）或校验失败时立即拒绝，
  绝不覆盖已有 `cookies.json`。
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

# 允许直接通过 `python scripts/import_cookies.py` 运行（无需强制已安装 editable 包）
_PROJECT_ROOT = Path(__file__).resolve().parents[1]
_SRC_DIR = _PROJECT_ROOT / "src"
if _SRC_DIR.is_dir() and str(_SRC_DIR) not in sys.path:
    sys.path.insert(0, str(_SRC_DIR))

from gemini_web_mcp.cookie_io import (  # noqa: E402
    ALLOWED_GOOGLE_COOKIE_NAMES,
    GEMINI_HOST_ONLY_COOKIES,
    _KEY_ALIASES,
    _extract_cookie_header_from_curl_bash,
    _extract_cookie_header_from_curl_cmd,
    _extract_cookie_header_from_raw_headers,
    _parse_cookie_kv_string,
    _unescape_bash_single_quoted,
    _unescape_cmd_caret,
    atomic_write_cookies,
    clear_clipboard,
    clear_clipboard_if_unchanged,
    clear_cookies_file,
    compute_file_signature,
    compute_session_fingerprint,
    default_cookie_domain,
    default_output_path,
    parse_cookies_input,
    read_clipboard,
    secure_directory,
    secure_file,
    sha256_prefix,
    validate_and_summarize,
    write_clipboard,
)

# Windows 控制台强制使用 UTF-8，避免中文提示乱码
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")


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


__all__ = [
    "ALLOWED_GOOGLE_COOKIE_NAMES",
    "GEMINI_HOST_ONLY_COOKIES",
    "_KEY_ALIASES",
    "_extract_cookie_header_from_curl_bash",
    "_extract_cookie_header_from_curl_cmd",
    "_extract_cookie_header_from_raw_headers",
    "_parse_cookie_kv_string",
    "_unescape_bash_single_quoted",
    "_unescape_cmd_caret",
    "atomic_write_cookies",
    "build_parser",
    "clear_clipboard",
    "clear_clipboard_if_unchanged",
    "clear_cookies_file",
    "compute_file_signature",
    "compute_session_fingerprint",
    "default_cookie_domain",
    "default_output_path",
    "main",
    "parse_cookies_input",
    "read_clipboard",
    "secure_directory",
    "secure_file",
    "sha256_prefix",
    "validate_and_summarize",
    "write_clipboard",
]

if __name__ == "__main__":
    raise SystemExit(main())
