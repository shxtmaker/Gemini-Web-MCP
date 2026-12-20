"""Cookie 解析、会话指纹、剪贴板跨平台读写与原子落盘（cookie_io.py）全量单元测试。

覆盖：
1. 多格式解析：Copy as cURL (bash)、Copy as cURL (cmd)、Raw Request Headers、
   裸 Cookie 串、扁平 JSON 字典（含别名）、JSON cookie_header、Cookie-Editor 列表
2. 省略号截断（… / U+2026）拒绝、非 ASCII 控制字符拒绝、误粘贴 PowerShell 拒绝
3. 白名单过滤（剔除无关 Cookie 与非 google.com 域）与 host-only 分域（排除 accounts.google.com 的 OSID）
4. 会话指纹 compute_session_fingerprint：
   - 对 __Secure-1PSID / OSID / __Secure-OSID 变化敏感；
   - 对 __Secure-1PSIDTS / SIDCC / NID 轮换完全不变；
   - 缺 __Secure-1PSID 返回 None；
   - 与浏览器扩展端 SHA-256(f"{psid}\n{osid}\n{secure_osid}")[:16] 字节级一致
5. 跨平台剪贴板 read_clipboard / write_clipboard / clear_clipboard / clear_clipboard_if_unchanged（mock）
6. 原子写盘（UTF-8 无 BOM、LF、不留 .tmp）、权限收紧、clear_cookies_file 与 compute_file_signature
"""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from gemini_web_mcp import cookie_io
from gemini_web_mcp.auth import CookieBundle

FAKE_PSID = "g.a000FAKE_CIO_PSID_111111"
FAKE_PSIDTS = "sidts-FAKE_CIO_TS_222222"
FAKE_OSID = "g.a000FAKE_CIO_OSID_333333"
FAKE_SOSID = "g.a000FAKE_CIO_SOSID_444444"
FAKE_SIDCC = "AKEyXzFAKE_CIO_SIDCC_555555"
ALL_SECRETS = (FAKE_PSID, FAKE_PSIDTS, FAKE_OSID, FAKE_SOSID, FAKE_SIDCC)


# -----------------------------
# 1. 多格式解析与白名单分域
# -----------------------------


def test_parse_all_supported_cookie_formats_and_domain_isolation() -> None:
    """校验 7 种输入格式均可准确解析并正确应用白名单与 host-only 分域。"""
    # 1) Copy as cURL (bash)
    curl_bash = (
        "curl 'https://gemini.google.com/app' \\\n"
        "  -H 'accept: text/html' \\\n"
        f"  -b '__Secure-1PSID={FAKE_PSID}; __Secure-1PSIDTS={FAKE_PSIDTS}; "
        f"OSID={FAKE_OSID}; __Secure-OSID={FAKE_SOSID}; TRACKER=drop_me'"
    )
    fmt1, c1 = cookie_io.parse_cookies_input(curl_bash)
    assert fmt1 == "curl_bash"
    m1 = {c["name"]: c for c in c1}
    assert "TRACKER" not in m1
    assert m1["__Secure-1PSID"]["domain"] == ".google.com"
    assert m1["OSID"]["domain"] == "gemini.google.com"
    assert m1["__Secure-OSID"]["domain"] == "gemini.google.com"

    # 2) Copy as cURL (cmd) 含 ^ 转义与续行符
    curl_cmd = (
        'curl ^"https://gemini.google.com/app^" ^\r\n'
        f'  -b ^"__Secure-1PSID={FAKE_PSID}^; __Secure-1PSIDTS={FAKE_PSIDTS}^; '
        f'OSID={FAKE_OSID}^; __Secure-OSID={FAKE_SOSID}^"'
    )
    fmt2, c2 = cookie_io.parse_cookies_input(curl_cmd)
    assert fmt2 == "curl_cmd"
    assert {c["name"]: c["value"] for c in c2} == {
        "__Secure-1PSID": FAKE_PSID,
        "__Secure-1PSIDTS": FAKE_PSIDTS,
        "OSID": FAKE_OSID,
        "__Secure-OSID": FAKE_SOSID,
    }

    # 3) Raw Request Headers
    raw_headers = (
        "GET /app HTTP/2\n"
        "Host: gemini.google.com\n"
        f"Cookie: __Secure-1PSID={FAKE_PSID}; OSID={FAKE_OSID}; OTHER=123\n"
        "User-Agent: Mozilla/5.0\n"
    )
    fmt3, c3 = cookie_io.parse_cookies_input(raw_headers)
    assert fmt3 == "raw_headers"
    assert {c["name"] for c in c3} == {"__Secure-1PSID", "OSID"}

    # 4) 裸 Cookie 串
    raw_str = f"__Secure-1PSID={FAKE_PSID}; __Secure-OSID={FAKE_SOSID}; SIDCC={FAKE_SIDCC}"
    fmt4, c4 = cookie_io.parse_cookies_input(raw_str)
    assert fmt4 == "raw_cookie_string"
    assert {c["name"] for c in c4} == {"__Secure-1PSID", "__Secure-OSID", "SIDCC"}

    # 5) 扁平 JSON 字典（含别名）
    json_dict = json.dumps(
        {
            "secure_1psid": FAKE_PSID,
            "secure_1psidts": FAKE_PSIDTS,
            "osid": FAKE_OSID,
            "secure_osid": FAKE_SOSID,
            "unrelated_key": "ignored",
        }
    )
    fmt5, c5 = cookie_io.parse_cookies_input(json_dict)
    assert fmt5 == "json_dict"
    assert {c["name"]: c["domain"] for c in c5} == {
        "__Secure-1PSID": ".google.com",
        "__Secure-1PSIDTS": ".google.com",
        "OSID": "gemini.google.com",
        "__Secure-OSID": "gemini.google.com",
    }

    # 6) JSON cookie_header 字典
    json_hdr = json.dumps({"cookie_header": f"__Secure-1PSID={FAKE_PSID}; OSID={FAKE_OSID}"})
    fmt6, c6 = cookie_io.parse_cookies_input(json_hdr)
    assert fmt6 == "json_cookie_header"
    assert {c["name"] for c in c6} == {"__Secure-1PSID", "OSID"}

    # 7) Cookie-Editor 列表：严格过滤非 google 域与 accounts.google.com 同名 OSID，优先 .google.com 的 1PSID
    cookie_list = json.dumps(
        [
            {"name": "__Secure-1PSID", "value": "wrong_sub_psid", "domain": "sub.google.com"},
            {"name": "__Secure-1PSID", "value": FAKE_PSID, "domain": ".google.com", "expirationDate": 1890000000},
            {"name": "OSID", "value": "evil_accounts_osid", "domain": "accounts.google.com"},
            {"name": "OSID", "value": FAKE_OSID, "domain": "gemini.google.com"},
            {"name": "__Secure-OSID", "value": FAKE_SOSID, "domain": ".gemini.google.com"},
            {"name": "__Secure-1PSID", "value": "evil_domain", "domain": "evil.com"},
            {"name": "NON_WHITELIST", "value": "x", "domain": ".google.com"},
        ]
    )
    fmt7, c7 = cookie_io.parse_cookies_input(cookie_list)
    assert fmt7 == "json_cookie_list"
    m7 = {c["name"]: c for c in c7}
    assert set(m7.keys()) == {"__Secure-1PSID", "OSID", "__Secure-OSID"}
    assert m7["__Secure-1PSID"]["value"] == FAKE_PSID
    assert m7["__Secure-1PSID"]["expires"] == 1890000000
    assert m7["OSID"]["value"] == FAKE_OSID
    assert m7["OSID"]["domain"] == "gemini.google.com"
    assert m7["__Secure-OSID"]["domain"] == "gemini.google.com"


def test_parse_rejects_ellipsis_truncation_control_chars_and_ps_script() -> None:
    """拒绝 Chrome DevTools 省略号截断（…）、非 ASCII/控制字符及误粘贴 PowerShell 脚本。"""
    # 裸串含 … 截断
    with pytest.raises(ValueError, match="省略号截断"):
        cookie_io.parse_cookies_input(f"__Secure-1PSID={FAKE_PSID}…tail; OSID={FAKE_OSID}")

    # JSON cookie_header 含 … 截断
    with pytest.raises(ValueError, match="省略号截断"):
        cookie_io.parse_cookies_input(json.dumps({"cookie_header": f"__Secure-1PSID={FAKE_PSID}\u2026"}))

    # 含非 ASCII 字符
    with pytest.raises(ValueError, match="非法"):
        cookie_io.parse_cookies_input(f"__Secure-1PSID={FAKE_PSID}中文; OSID={FAKE_OSID}")

    # 误粘贴 PowerShell 剪贴板脚本
    with pytest.raises(ValueError, match="PowerShell"):
        cookie_io.parse_cookies_input("Get-Clipboard -Raw | ConvertTo-Json")

    # validate_and_summarize 缺少 OSID 时默认拒绝，allow_partial=True 时告警放行
    _, only_psid = cookie_io.parse_cookies_input(f"__Secure-1PSID={FAKE_PSID}")
    with pytest.raises(ValueError, match="OSID"):
        cookie_io.validate_and_summarize(only_psid, allow_partial=False)
    summary, warnings = cookie_io.validate_and_summarize(only_psid, allow_partial=True)
    assert summary["has_1psid"] is True
    assert summary["has_osid"] is False
    assert len(warnings) >= 1


# -----------------------------
# 2. 会话指纹（与扩展端算法字节级一致）
# -----------------------------


def test_compute_session_fingerprint_sensitivity_stability_and_extension_parity() -> None:
    """验证会话指纹对 1PSID/OSID/__Secure-OSID 敏感，对 1PSIDTS/SIDCC 轮换不变，且与扩展端规则完全一致。"""
    expected = hashlib.sha256(
        f"{FAKE_PSID}\n{FAKE_OSID}\n{FAKE_SOSID}".encode("utf-8")
    ).hexdigest()[:16]

    base_list = [
        {"name": "__Secure-1PSID", "value": FAKE_PSID, "domain": ".google.com"},
        {"name": "__Secure-1PSIDTS", "value": FAKE_PSIDTS, "domain": ".google.com"},
        {"name": "OSID", "value": FAKE_OSID, "domain": "gemini.google.com"},
        {"name": "__Secure-OSID", "value": FAKE_SOSID, "domain": "gemini.google.com"},
        {"name": "SIDCC", "value": FAKE_SIDCC, "domain": ".google.com"},
    ]
    fp_list = cookie_io.compute_session_fingerprint(base_list)
    assert fp_list == expected
    assert len(fp_list) == 16
    assert fp_list == fp_list.lower()

    # 扁平字典与 CookieBundle 输入得到完全一致的指纹
    fp_dict = cookie_io.compute_session_fingerprint(
        {
            "secure_1psid": FAKE_PSID,
            "osid": FAKE_OSID,
            "secure_osid": FAKE_SOSID,
            "__Secure-1PSIDTS": "rotated_ts_value_999",
        }
    )
    assert fp_dict == expected

    bundle = CookieBundle(
        source="file:test",
        google_cookies={"__Secure-1PSID": FAKE_PSID, "__Secure-1PSIDTS": "another_ts"},
        gemini_cookies={"OSID": FAKE_OSID, "__Secure-OSID": FAKE_SOSID},
        secure_1psid=FAKE_PSID,
        secure_1psidts="another_ts",
    )
    assert bundle.session_fingerprint == expected
    assert bundle.summary()["session_fingerprint"] == expected
    assert cookie_io.compute_session_fingerprint(bundle) == expected

    # validate_and_summarize 摘要包含 session_fingerprint 且零明文
    summary, _ = cookie_io.validate_and_summarize(base_list)
    assert summary["session_fingerprint"] == expected
    dumped_summary = json.dumps(summary, ensure_ascii=False)
    for secret in ALL_SECRETS:
        assert secret not in dumped_summary

    # 轮换 __Secure-1PSIDTS、SIDCC、NID：指纹必须完全不变！
    rotated_list = [
        {"name": "__Secure-1PSID", "value": FAKE_PSID, "domain": ".google.com"},
        {"name": "__Secure-1PSIDTS", "value": "sidts-NEW_ROTATED_VALUE_999", "domain": ".google.com"},
        {"name": "OSID", "value": FAKE_OSID, "domain": "gemini.google.com"},
        {"name": "__Secure-OSID", "value": FAKE_SOSID, "domain": "gemini.google.com"},
        {"name": "SIDCC", "value": "NEW_SIDCC_ROTATED_888", "domain": ".google.com"},
        {"name": "NID", "value": "511=NEW_NID_777", "domain": ".google.com"},
    ]
    assert cookie_io.compute_session_fingerprint(rotated_list) == expected

    # 改变 __Secure-1PSID、OSID、__Secure-OSID 任一项：指纹必须立即变化！
    diff_psid = [{**c, "value": "g.a000NEW_PSID"} if c["name"] == "__Secure-1PSID" else c for c in base_list]
    diff_osid = [{**c, "value": "g.a000NEW_OSID"} if c["name"] == "OSID" else c for c in base_list]
    diff_sosid = [{**c, "value": "g.a000NEW_SOSID"} if c["name"] == "__Secure-OSID" else c for c in base_list]
    assert cookie_io.compute_session_fingerprint(diff_psid) != expected
    assert cookie_io.compute_session_fingerprint(diff_osid) != expected
    assert cookie_io.compute_session_fingerprint(diff_sosid) != expected

    # 缺少 __Secure-1PSID 返回 None
    no_psid = [c for c in base_list if c["name"] != "__Secure-1PSID"]
    assert cookie_io.compute_session_fingerprint(no_psid) is None

    # accounts.google.com 的同名 OSID 绝不参与 gemini 会话指纹计算
    with_other_domain_osid = [
        {"name": "__Secure-1PSID", "value": FAKE_PSID, "domain": ".google.com"},
        {"name": "OSID", "value": "accounts_osid_should_ignore", "domain": "accounts.google.com"},
    ]
    expected_no_osid = hashlib.sha256(f"{FAKE_PSID}\n\n".encode("utf-8")).hexdigest()[:16]
    assert cookie_io.compute_session_fingerprint(with_other_domain_osid) == expected_no_osid


# -----------------------------
# 3. 跨平台剪贴板读写与条件清空（mock）
# -----------------------------


def test_clipboard_cross_platform_mock_read_write_clear_and_clear_if_unchanged(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """使用 mock 覆盖 Windows / macOS / Linux 剪贴板读写清空与 clear_clipboard_if_unchanged。"""
    # A. Windows Win32 优先路径与 PowerShell 回退路径
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(cookie_io, "_win32_read_clipboard", lambda: "win32_payload")
    monkeypatch.setattr(cookie_io, "_win32_write_clipboard", lambda text: text == "pairing_json")
    monkeypatch.setattr(cookie_io, "_win32_clear_clipboard", lambda: True)
    assert cookie_io.read_clipboard() == "win32_payload"
    assert cookie_io.write_clipboard("pairing_json") is True
    assert cookie_io.clear_clipboard() is True

    # Windows Win32 失败时回退 pwsh（通过 stdin 传入，不放命令行参数）
    monkeypatch.setattr(cookie_io, "_win32_write_clipboard", lambda _text: False)
    monkeypatch.setattr(cookie_io, "_win32_clear_clipboard", lambda: False)
    monkeypatch.setattr(cookie_io.shutil, "which", lambda name: "/bin/pwsh" if name == "pwsh" else None)
    captured_cmds: list[dict[str, Any]] = []

    def _fake_run(cmd: list[str], **kwargs: Any) -> SimpleNamespace:
        captured_cmds.append({"cmd": cmd, "input": kwargs.get("input")})
        return SimpleNamespace(returncode=0, stdout="ps_clip_text")

    monkeypatch.setattr(subprocess, "run", _fake_run)
    assert cookie_io.write_clipboard("secret_pairing_payload") is True
    assert captured_cmds[-1]["cmd"][0] == "pwsh"
    assert captured_cmds[-1]["input"] == "secret_pairing_payload"
    # 敏感文本不得出现在命令行参数中
    assert all("secret_pairing_payload" not in arg for arg in captured_cmds[-1]["cmd"])
    assert cookie_io.clear_clipboard() is True

    # B. macOS pbcopy / pbpaste
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr(cookie_io.shutil, "which", lambda name: f"/usr/bin/{name}" if name in {"pbcopy", "pbpaste"} else None)
    assert cookie_io.read_clipboard() == "ps_clip_text"
    assert cookie_io.write_clipboard("mac_payload") is True
    assert captured_cmds[-1]["cmd"] == ["pbcopy"]
    assert captured_cmds[-1]["input"] == "mac_payload"
    assert cookie_io.clear_clipboard() is True

    # C. Linux Wayland / X11 回退顺序
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(cookie_io.shutil, "which", lambda name: "/usr/bin/xclip" if name == "xclip" else None)
    assert cookie_io.read_clipboard() == "ps_clip_text"
    assert captured_cmds[-1]["cmd"] == ["xclip", "-selection", "clipboard", "-o"]
    assert cookie_io.write_clipboard("linux_payload") is True
    assert captured_cmds[-1]["cmd"] == ["xclip", "-selection", "clipboard", "-i"]
    assert captured_cmds[-1]["input"] == "linux_payload"
    assert cookie_io.clear_clipboard() is True

    # Linux 无工具时 read 抛异常，write/clear 返回 False
    monkeypatch.setattr(cookie_io.shutil, "which", lambda _name: None)
    with pytest.raises(RuntimeError, match="Linux 剪贴板不可用"):
        cookie_io.read_clipboard()
    assert cookie_io.write_clipboard("x") is False
    assert cookie_io.clear_clipboard() is False

    # D. clear_clipboard_if_unchanged：内容一致时清空，已被用户改动时不清空
    clip_state = {"val": "pairing_v1_token", "cleared": 0}

    def _mock_read() -> str:
        return clip_state["val"]

    def _mock_clear() -> bool:
        clip_state["cleared"] += 1
        clip_state["val"] = ""
        return True

    monkeypatch.setattr(cookie_io, "read_clipboard", _mock_read)
    monkeypatch.setattr(cookie_io, "clear_clipboard", _mock_clear)

    # 用户已复制其它内容 -> 绝不误清
    clip_state["val"] = "user_copied_something_else"
    assert cookie_io.clear_clipboard_if_unchanged("pairing_v1_token") is False
    assert clip_state["cleared"] == 0

    # 内容未变 -> 执行清空
    clip_state["val"] = "pairing_v1_token"
    assert cookie_io.clear_clipboard_if_unchanged("pairing_v1_token") is True
    assert clip_state["cleared"] == 1
    assert clip_state["val"] == ""


# -----------------------------
# 4. 原子写盘、权限收紧、文件签名与清除
# -----------------------------


def test_atomic_write_permissions_signature_and_clear(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """校验 atomic_write_cookies 无 BOM/LF/无残留 tmp/调用权限收紧，以及文件签名与安全删除。"""
    target = tmp_path / "secure_home" / "cookies.json"
    sec_dirs: list[Path] = []
    sec_files: list[Path] = []
    orig_sec_dir = cookie_io.secure_directory
    orig_sec_file = cookie_io.secure_file

    monkeypatch.setattr(
        cookie_io,
        "secure_directory",
        lambda p: (sec_dirs.append(Path(p)), orig_sec_dir(p))[1],
    )
    monkeypatch.setattr(
        cookie_io,
        "secure_file",
        lambda p: (sec_files.append(Path(p)), orig_sec_file(p))[1],
    )

    assert cookie_io.compute_file_signature(target) is None
    assert cookie_io.clear_cookies_file(target) is False

    cookies = [
        {"name": "__Secure-1PSID", "value": FAKE_PSID, "domain": ".google.com", "path": "/", "secure": True},
        {"name": "OSID", "value": FAKE_OSID, "domain": "gemini.google.com", "path": "/", "secure": True},
    ]
    cookie_io.atomic_write_cookies(target, cookies)
    assert target.is_file()
    raw = target.read_bytes()
    assert not raw.startswith(b"\xef\xbb\xbf")
    assert b"\r\n" not in raw
    assert json.loads(raw.decode("utf-8")) == cookies
    assert list(target.parent.glob("*.tmp")) == []
    assert target.parent in sec_dirs
    assert target in sec_files
    if os.name == "posix":
        assert (target.stat().st_mode & 0o777) == 0o600
        assert (target.parent.stat().st_mode & 0o777) == 0o700

    sig1 = cookie_io.compute_file_signature(target)
    assert sig1 is not None and len(sig1) == 3 and len(sig1[2]) == 64

    # 内容变化导致签名变化
    cookies2 = [*cookies, {"name": "__Secure-OSID", "value": FAKE_SOSID, "domain": "gemini.google.com", "path": "/", "secure": True}]
    cookie_io.atomic_write_cookies(target, cookies2)
    sig2 = cookie_io.compute_file_signature(target)
    assert sig2 is not None and sig2 != sig1

    # clear_cookies_file 彻底删除文件并清空签名
    assert cookie_io.clear_cookies_file(target) is True
    assert not target.exists()
    assert cookie_io.compute_file_signature(target) is None
    assert cookie_io.clear_cookies_file(target) is False
