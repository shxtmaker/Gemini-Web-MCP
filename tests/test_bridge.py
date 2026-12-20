"""本地加固 HTTP Cookie 同步桥接模块（bridge.py）全量单元测试。

覆盖：
1. 默认关闭、按需开启/关闭、三种关闭模式（auto_10m 短超时自动关闭、once 首次成功同步后立即关闭、manual 常驻）
2. bridge.json 256-bit Token 持久化、轮换、POSIX 0600 权限与全链路脱敏
3. 安全加固：Host 白名单防 DNS Rebinding（403）、Origin 扩展白名单（403）、OPTIONS CORS + PNA 预检、
   hmac.compare_digest 恒定时间鉴权、连续 5 次失败锁定 60 秒（429 + Retry-After）、
   64 KB 请求体上限（413）、Transfer-Encoding 拒绝、请求头/请求体超时断开（408）、
   Connection: close 与基础安全响应头
4. 严格只写不读端点约束、EADDRINUSE 友好中文报错与 update_settings 端口热更新策略
5. 全响应、状态快照、同步历史与错误消息零 Cookie/Token 明文扫描
"""

from __future__ import annotations

import asyncio
import hmac
import json
import os
import socket
from pathlib import Path
from typing import Any

import pytest

from gemini_web_mcp import __version__
from gemini_web_mcp.bridge import (
    BRIDGE_HOST,
    MAX_BODY_BYTES,
    BridgePortInUseError,
    LocalCookieBridge,
)
from gemini_web_mcp.config import ErrorCode, GeminiWebMCPError, SecretRedactor, Settings

FAKE_PSID = "g.a000FAKE_BRIDGE_PSID_SECRET_111111"
FAKE_PSIDTS = "sidts-FAKE_BRIDGE_TS_SECRET_222222"
FAKE_OSID = "g.a000FAKE_BRIDGE_OSID_SECRET_333333"
FAKE_SOSID = "g.a000FAKE_BRIDGE_SOSID_SECRET_444444"
FAKE_SNLM0E = "SNlM0e_FAKE_BRIDGE_TOKEN_555555"
ALL_FAKE_COOKIES = (FAKE_PSID, FAKE_PSIDTS, FAKE_OSID, FAKE_SOSID, FAKE_SNLM0E)


async def _raw_http_request(
    port: int,
    raw_bytes: bytes,
    *,
    timeout: float = 3.0,
) -> tuple[int, dict[str, str], bytes, bool]:
    """通过原始 TCP 连接发送精确 HTTP/1.1 报文，返回 `(status, headers_lower, body, eof_after_response)`。"""
    reader, writer = await asyncio.wait_for(
        asyncio.open_connection(BRIDGE_HOST, port),
        timeout=timeout,
    )
    try:
        writer.write(raw_bytes)
        await writer.drain()
        data = await asyncio.wait_for(reader.read(), timeout=timeout)
        eof_reached = reader.at_eof()
    finally:
        writer.close()
        try:
            await writer.wait_closed()
        except Exception:
            pass

    assert b"\r\n\r\n" in data, f"响应缺少 HTTP 头分隔符：{data!r}"
    head_bytes, body = data.split(b"\r\n\r\n", 1)
    lines = head_bytes.decode("latin-1").split("\r\n")
    status_line = lines[0]
    parts = status_line.split(" ", 2)
    assert len(parts) >= 2 and parts[0] == "HTTP/1.1", f"非法状态行：{status_line!r}"
    status = int(parts[1])
    headers: dict[str, str] = {}
    for line in lines[1:]:
        if ":" in line:
            k, v = line.split(":", 1)
            headers[k.strip().lower()] = v.strip()
    return status, headers, body, eof_reached


def _build_http_request(
    method: str,
    path: str,
    *,
    headers: dict[str, str] | None = None,
    body: bytes = b"",
) -> bytes:
    hdrs = dict(headers or {})
    if body and not any(k.lower() == "content-length" for k in hdrs):
        hdrs["Content-Length"] = str(len(body))
    lines = [f"{method} {path} HTTP/1.1"]
    for k, v in hdrs.items():
        lines.append(f"{k}: {v}")
    return ("\r\n".join(lines) + "\r\n\r\n").encode("latin-1") + body


def _make_sample_sync_envelope(
    *,
    trigger: str = "manual",
    browser: str = "chromium",
    old_fp: str | None = None,
    new_fp: str = "0123456789abcdef",
) -> bytes:
    payload: dict[str, Any] = {
        "cookies": [
            {"name": "__Secure-1PSID", "value": FAKE_PSID, "domain": ".google.com", "path": "/", "secure": True},
            {"name": "__Secure-1PSIDTS", "value": FAKE_PSIDTS, "domain": ".google.com", "path": "/", "secure": True},
            {"name": "OSID", "value": FAKE_OSID, "domain": "gemini.google.com", "path": "/", "secure": True},
            {"name": "__Secure-OSID", "value": FAKE_SOSID, "domain": "gemini.google.com", "path": "/", "secure": True},
        ],
        "trigger": trigger,
        "browser": browser,
        "store_id_hash": "store_abc123",
        "session_fingerprint": new_fp,
        "previous_fingerprint": old_fp,
        "allow_partial": False,
    }
    return json.dumps(payload, ensure_ascii=False).encode("utf-8")


def _assert_base_security_headers(headers: dict[str, str]) -> None:
    assert headers.get("connection", "").lower() == "close"
    assert headers.get("cache-control", "").lower() == "no-store"
    assert headers.get("x-content-type-options", "").lower() == "nosniff"


# -----------------------------
# 1. 默认关闭与三种关闭模式测试
# -----------------------------


async def test_bridge_default_off_and_manual_mode_lifecycle(tmp_path: Path) -> None:
    """默认构造不监听端口也不创建 bridge.json；manual 模式连续多次同步后仍保持开启直至手动停止。"""
    settings = Settings(home_dir=tmp_path)
    redactor = SecretRedactor()
    sync_calls: list[dict[str, Any]] = []

    async def _on_sync(raw_text: str, *, allow_partial: bool = False, source_label: str = "") -> dict[str, Any]:
        sync_calls.append({"raw_text": raw_text, "allow_partial": allow_partial, "source_label": source_label})
        return {
            "ok": True,
            "saved": True,
            "online_verified": True,
            "verification_deferred": False,
            "summary": {"session_fingerprint": "1111222233334444"},
            "warnings": [],
        }

    bridge = LocalCookieBridge(settings=settings, redactor=redactor, on_sync_cookies=_on_sync)
    assert bridge.is_running is False
    st0 = bridge.get_status()
    assert st0["running"] is False
    assert st0["host"] == BRIDGE_HOST
    assert st0["has_token"] is False
    assert not (tmp_path / "bridge.json").exists()

    st_start = await bridge.start(mode="manual", port=0)
    try:
        assert bridge.is_running is True
        assert st_start["running"] is True
        assert st_start["mode"] == "manual"
        assert st_start["remaining_seconds"] is None
        port = bridge.bound_port
        assert port is not None and port > 0
        token = bridge.get_pairing_payload()["token"]

        # 连续同步两次，manual 模式下通道始终保持运行
        for i in range(2):
            body = _make_sample_sync_envelope(new_fp=f"aaaa0000bbbb000{i}")
            req = _build_http_request(
                "POST",
                "/api/v1/cookies/sync",
                headers={
                    "Host": f"127.0.0.1:{port}",
                    "Authorization": f"Bearer {token}",
                    "Content-Type": "application/json",
                },
                body=body,
            )
            status, hdrs, resp_body, eof = await _raw_http_request(port, req)
            assert status == 200
            _assert_base_security_headers(hdrs)
            assert eof is True
            resp_json = json.loads(resp_body.decode("utf-8"))
            assert resp_json["ok"] is True
            assert resp_json["saved"] is True
            assert resp_json["will_close"] is False
            assert bridge.is_running is True

        assert len(sync_calls) == 2
        assert sync_calls[0]["source_label"] == "bridge:chromium:manual"
    finally:
        st_stop = await bridge.stop()

    assert st_stop["running"] is False
    assert bridge.is_running is False
    # 停止后端口拒绝连接
    with pytest.raises((ConnectionRefusedError, OSError)):
        await asyncio.wait_for(asyncio.open_connection(BRIDGE_HOST, port), timeout=1.0)


async def test_bridge_auto_10m_mode_auto_closes_and_set_mode_reschedules(tmp_path: Path) -> None:
    """auto_10m 模式在短超时后自动关闭；切换至 manual 取消计时，切回 auto_10m 重新计时。"""
    settings = Settings(home_dir=tmp_path)
    redactor = SecretRedactor()
    bridge = LocalCookieBridge(settings=settings, redactor=redactor, timeout_seconds=0.25)

    try:
        st = await bridge.start(mode="auto_10m", timeout_seconds=0.25, port=0)
        port = bridge.bound_port
        assert port is not None
        assert st["running"] is True
        assert st["mode"] == "auto_10m"
        assert st["remaining_seconds"] is not None and st["remaining_seconds"] >= 1

        # 切换到 manual，超过原 0.25s 后仍保持运行
        st_manual = bridge.set_mode("manual")
        assert st_manual["mode"] == "manual"
        assert st_manual["remaining_seconds"] is None
        await asyncio.sleep(0.32)
        assert bridge.is_running is True

        # 切回 auto_10m（短超时 0.2s），超时后应自动关闭
        st_auto = bridge.set_mode("auto_10m", timeout_seconds=0.2)
        assert st_auto["mode"] == "auto_10m"
        assert st_auto["remaining_seconds"] is not None

        for _ in range(25):
            if not bridge.is_running:
                break
            await asyncio.sleep(0.05)

        assert bridge.is_running is False
        assert bridge.get_status()["running"] is False
        with pytest.raises((ConnectionRefusedError, OSError)):
            await asyncio.wait_for(asyncio.open_connection(BRIDGE_HOST, port), timeout=1.0)
    finally:
        await bridge.stop()


async def test_bridge_once_mode_closes_only_after_first_successful_sync(tmp_path: Path) -> None:
    """once 模式：失败同步不关闭通道，首次成功落盘并刷出完整 HTTP 响应后立即关闭监听。"""
    settings = Settings(home_dir=tmp_path)
    redactor = SecretRedactor()
    attempt = 0

    async def _on_sync(raw_text: str, *, allow_partial: bool = False, source_label: str = "") -> dict[str, Any]:
        nonlocal attempt
        attempt += 1
        if attempt == 1:
            raise ValueError("缺少必填 __Secure-1PSID")
        return {
            "ok": True,
            "saved": True,
            "online_verified": False,
            "verification_deferred": False,
            "online_error": "离线网络超时",
            "summary": {"session_fingerprint": "fedcba9876543210"},
            "warnings": [],
        }

    bridge = LocalCookieBridge(settings=settings, redactor=redactor, on_sync_cookies=_on_sync)
    try:
        await bridge.start(mode="once", port=0)
        port = bridge.bound_port
        assert port is not None
        token = bridge.get_pairing_payload()["token"]

        # 第 1 次同步失败 -> 返回 400，通道保持运行
        req1 = _build_http_request(
            "POST",
            "/api/v1/cookies/sync",
            headers={
                "Host": f"127.0.0.1:{port}",
                "Authorization": f"Bearer {token}",
                "Content-Type": "application/json",
            },
            body=_make_sample_sync_envelope(),
        )
        status1, _, resp1_bytes, _ = await _raw_http_request(port, req1)
        assert status1 == 400
        assert json.loads(resp1_bytes.decode("utf-8"))["saved"] is False
        assert bridge.is_running is True

        # 第 2 次同步落盘成功（即使在线校验失败）-> 刷出 200 响应且通道立即关闭
        req2 = _build_http_request(
            "POST",
            "/api/v1/cookies/sync",
            headers={
                "Host": f"127.0.0.1:{port}",
                "Authorization": f"Bearer {token}",
                "Content-Type": "application/json",
            },
            body=_make_sample_sync_envelope(new_fp="fedcba9876543210"),
        )
        status2, hdrs2, resp2_bytes, eof2 = await _raw_http_request(port, req2)
        assert status2 == 200
        _assert_base_security_headers(hdrs2)
        assert eof2 is True
        resp2 = json.loads(resp2_bytes.decode("utf-8"))
        assert resp2["saved"] is True
        assert resp2["online_verified"] is False
        assert resp2["will_close"] is True

        # 验证已立即关闭
        for _ in range(20):
            if not bridge.is_running:
                break
            await asyncio.sleep(0.02)
        assert bridge.is_running is False
        with pytest.raises((ConnectionRefusedError, OSError)):
            await asyncio.wait_for(asyncio.open_connection(BRIDGE_HOST, port), timeout=1.0)
    finally:
        await bridge.stop()


# -----------------------------
# 2. bridge.json Token 持久化、轮换、权限与脱敏
# -----------------------------


async def test_bridge_token_persistence_rotation_permissions_and_redaction(tmp_path: Path) -> None:
    """校验 256-bit Token 持久化、跨实例加载、轮换后旧 Token 失效、POSIX 0600 与零明文暴露。"""
    settings = Settings(home_dir=tmp_path)
    redactor = SecretRedactor()
    bridge1 = LocalCookieBridge(settings=settings, redactor=redactor)

    pairing1 = bridge1.get_pairing_payload()
    token1 = pairing1["token"]
    assert pairing1["v"] == 1
    assert pairing1["url"].startswith("http://127.0.0.1:")
    assert len(token1) == 64
    int(token1, 16)  # 必须为合法 256-bit 十六进制串

    bridge_file = tmp_path / "bridge.json"
    assert bridge_file.is_file()
    if os.name == "posix":
        assert (bridge_file.stat().st_mode & 0o777) == 0o600

    # 新实例加载同一 Token
    redactor2 = SecretRedactor()
    bridge2 = LocalCookieBridge(settings=settings, redactor=redactor2)
    assert bridge2.get_status()["has_token"] is True
    assert bridge2.get_pairing_payload()["token"] == token1
    assert token1 not in json.dumps(bridge2.get_status(), ensure_ascii=False)
    assert token1 not in redactor2.redact(f"leaked bearer {token1}")

    # 启动后执行轮换：返回脱敏状态，旧 Token 立即 401，新 Token 200
    try:
        await bridge2.start(mode="manual", port=0)
        port = bridge2.bound_port
        assert port is not None

        rotated_status = bridge2.rotate_token()
        token2 = bridge2.get_pairing_payload()["token"]
        assert token2 != token1
        assert len(token2) == 64
        int(token2, 16)
        assert token1 not in json.dumps(rotated_status, ensure_ascii=False)
        assert token2 not in json.dumps(rotated_status, ensure_ascii=False)
        assert rotated_status["token_fingerprint"] != bridge1.get_status()["token_fingerprint"]

        # 旧 Token 鉴权失败（401）
        req_old = _build_http_request(
            "GET",
            "/api/v1/health",
            headers={"Host": f"127.0.0.1:{port}", "Authorization": f"Bearer {token1}"},
        )
        st_old, _, body_old, _ = await _raw_http_request(port, req_old)
        assert st_old == 401
        assert token1 not in body_old.decode("utf-8")
        assert token2 not in body_old.decode("utf-8")

        # 新 Token 鉴权成功（200）
        req_new = _build_http_request(
            "GET",
            "/api/v1/health",
            headers={"Host": f"127.0.0.1:{port}", "Authorization": f"Bearer {token2}"},
        )
        st_new, _, body_new, _ = await _raw_http_request(port, req_new)
        assert st_new == 200
        health = json.loads(body_new.decode("utf-8"))
        assert health["ok"] is True
        assert health["authenticated"] is True
        assert health["version"] == __version__
        assert token2 not in body_new.decode("utf-8")
    finally:
        await bridge2.stop()


# -----------------------------
# 3. Host / Origin / OPTIONS CORS & PNA 安全加固
# -----------------------------


async def test_bridge_host_origin_and_options_cors_pna_security(tmp_path: Path) -> None:
    """验证 Host 防 DNS Rebinding（403）、Origin 白名单（403）与 OPTIONS CORS/PNA 预检。"""
    settings = Settings(home_dir=tmp_path)
    redactor = SecretRedactor()
    bridge = LocalCookieBridge(settings=settings, redactor=redactor)

    try:
        await bridge.start(mode="manual", port=0)
        port = bridge.bound_port
        assert port is not None
        token = bridge.get_pairing_payload()["token"]

        # 合法 Host：127.0.0.1:<port> 与 localhost:<port>（大小写无关）
        for valid_host in (f"127.0.0.1:{port}", f"localhost:{port}", f"LOCALHOST:{port}"):
            req = _build_http_request(
                "GET",
                "/api/v1/health",
                headers={"Host": valid_host, "Authorization": f"Bearer {token}"},
            )
            status, hdrs, _, _ = await _raw_http_request(port, req)
            assert status == 200, f"合法 Host 被误拒：{valid_host}"
            assert "access-control-allow-origin" not in hdrs

        # 非法 Host（DNS Rebinding / 缺 Host / 错误端口）-> 403 且不带 CORS 头
        for bad_host in (
            None,
            f"evil.example:{port}",
            f"127.0.0.1:{port + 1}",
            f"127.0.0.1.evil.com:{port}",
            "localhost",
        ):
            hdr_map = {
                "Origin": "chrome-extension://abcdefghijklmnop",
                "Authorization": f"Bearer {token}",
            }
            if bad_host is not None:
                hdr_map["Host"] = bad_host
            req = _build_http_request("GET", "/api/v1/health", headers=hdr_map)
            status, hdrs, body, _ = await _raw_http_request(port, req)
            assert status == 403, f"非法 Host 未返回 403：{bad_host!r}"
            assert json.loads(body.decode("utf-8"))["error_code"] == "FORBIDDEN_HOST"
            assert "access-control-allow-origin" not in hdrs

        # 合法 Origin（chrome-extension:// 与 moz-extension://）-> 200 并精确回显 ACAO + Vary: Origin
        for ext_origin in (
            "chrome-extension://abcdefghijklmnop1234567890",
            "moz-extension://12345678-1234-4321-abcd-1234567890ab",
        ):
            req = _build_http_request(
                "GET",
                "/api/v1/health",
                headers={
                    "Host": f"127.0.0.1:{port}",
                    "Origin": ext_origin,
                    "Authorization": f"Bearer {token}",
                },
            )
            status, hdrs, _, _ = await _raw_http_request(port, req)
            assert status == 200
            assert hdrs.get("access-control-allow-origin") == ext_origin
            assert hdrs.get("vary") == "Origin"

        # 非法 Origin（网页恶意域名 / 本地其它网页 / 含路径或空白的畸形 Origin）-> 403 且无 CORS 头
        for bad_origin in (
            "https://evil.com",
            "http://127.0.0.1:8080",
            "null",
            "chrome-extension://abc/evil",
            "moz-extension://abc def",
        ):
            req = _build_http_request(
                "GET",
                "/api/v1/health",
                headers={
                    "Host": f"127.0.0.1:{port}",
                    "Origin": bad_origin,
                    "Authorization": f"Bearer {token}",
                },
            )
            status, hdrs, body, _ = await _raw_http_request(port, req)
            assert status == 403, f"非法 Origin 未返回 403：{bad_origin!r}"
            assert json.loads(body.decode("utf-8"))["error_code"] == "FORBIDDEN_ORIGIN"
            assert "access-control-allow-origin" not in hdrs

        # OPTIONS CORS + Private Network Access 预检（合法扩展 Origin）-> 204
        ext_origin = "chrome-extension://abcdefghijklmnop"
        req_opt_pna = _build_http_request(
            "OPTIONS",
            "/api/v1/cookies/sync",
            headers={
                "Host": f"127.0.0.1:{port}",
                "Origin": ext_origin,
                "Access-Control-Request-Method": "POST",
                "Access-Control-Request-Headers": "Authorization, Content-Type",
                "Access-Control-Request-Private-Network": "true",
            },
        )
        st_opt, hdrs_opt, body_opt, _ = await _raw_http_request(port, req_opt_pna)
        assert st_opt == 204
        assert body_opt == b""
        _assert_base_security_headers(hdrs_opt)
        assert hdrs_opt.get("access-control-allow-origin") == ext_origin
        assert hdrs_opt.get("access-control-allow-methods") == "GET, POST, OPTIONS"
        assert hdrs_opt.get("access-control-allow-headers") == "Authorization, Content-Type"
        assert hdrs_opt.get("access-control-allow-private-network") == "true"
        assert hdrs_opt.get("vary") == "Origin"

        # OPTIONS 缺少 Origin -> 403
        req_opt_no_origin = _build_http_request(
            "OPTIONS",
            "/api/v1/cookies/sync",
            headers={"Host": f"127.0.0.1:{port}"},
        )
        st_no_orig, hdrs_no_orig, _, _ = await _raw_http_request(port, req_opt_no_origin)
        assert st_no_orig == 403
        assert "access-control-allow-origin" not in hdrs_no_orig

        # OPTIONS 非法 Origin -> 403 无 CORS 头
        req_opt_evil = _build_http_request(
            "OPTIONS",
            "/api/v1/cookies/sync",
            headers={"Host": f"127.0.0.1:{port}", "Origin": "https://evil.com"},
        )
        st_evil_opt, hdrs_evil_opt, _, _ = await _raw_http_request(port, req_opt_evil)
        assert st_evil_opt == 403
        assert "access-control-allow-origin" not in hdrs_evil_opt
    finally:
        await bridge.stop()


# -----------------------------
# 4. Bearer 鉴权（hmac.compare_digest）与连续 5 次失败锁定 60 秒
# -----------------------------


async def test_bridge_hmac_compare_digest_and_five_failures_lockout_429(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """校验使用 hmac.compare_digest、连续 5 次鉴权失败触发 60 秒锁定（429 + Retry-After）及解锁恢复。"""
    now_box = [1000.0]
    compare_calls = 0
    real_compare = hmac.compare_digest

    def _spy_compare(a: Any, b: Any) -> bool:
        nonlocal compare_calls
        compare_calls += 1
        return real_compare(a, b)

    monkeypatch.setattr(hmac, "compare_digest", _spy_compare)

    settings = Settings(home_dir=tmp_path)
    redactor = SecretRedactor()
    bridge = LocalCookieBridge(
        settings=settings,
        redactor=redactor,
        max_failed_attempts=5,
        lockout_seconds=60.0,
        clock=lambda: now_box[0],
    )

    try:
        await bridge.start(mode="manual", port=0)
        port = bridge.bound_port
        assert port is not None
        valid_token = bridge.get_pairing_payload()["token"]

        # 连续 5 次错误 Token -> 均返 401，第 5 次触发 60s 锁定
        for idx in range(5):
            req = _build_http_request(
                "GET",
                "/api/v1/health",
                headers={
                    "Host": f"127.0.0.1:{port}",
                    "Authorization": f"Bearer wrong_token_{idx:02d}_" + "a" * 32,
                },
            )
            st, hdrs, _, _ = await _raw_http_request(port, req)
            assert st == 401
            assert "www-authenticate" in hdrs

        assert compare_calls >= 5
        st_locked = bridge.get_status()
        assert st_locked["failed_attempts"] == 5
        assert st_locked["locked_until"] is not None
        assert st_locked["lockout_remaining_seconds"] == 60
        assert st_locked["last_error"] is not None and "锁定" in st_locked["last_error"]
        assert valid_token not in json.dumps(st_locked, ensure_ascii=False)

        # 锁定期内即使传入正确 Token 也必须返回 429 + Retry-After
        now_box[0] += 10.0
        req_during_lock = _build_http_request(
            "GET",
            "/api/v1/health",
            headers={"Host": f"127.0.0.1:{port}", "Authorization": f"Bearer {valid_token}"},
        )
        st_429, hdrs_429, body_429, _ = await _raw_http_request(port, req_during_lock)
        assert st_429 == 429
        assert int(hdrs_429["retry-after"]) == 50
        payload_429 = json.loads(body_429.decode("utf-8"))
        assert payload_429["error_code"] == "BRIDGE_LOCKED"
        assert valid_token not in body_429.decode("utf-8")

        # 超过 60 秒后解锁，正确 Token 鉴权成功并清零失败计数
        now_box[0] += 51.0
        req_after_unlock = _build_http_request(
            "GET",
            "/api/v1/health",
            headers={"Host": f"127.0.0.1:{port}", "Authorization": f"Bearer {valid_token}"},
        )
        st_ok, _, _, _ = await _raw_http_request(port, req_after_unlock)
        assert st_ok == 200
        st_clean = bridge.get_status()
        assert st_clean["failed_attempts"] == 0
        assert st_clean["locked_until"] is None
        assert st_clean["lockout_remaining_seconds"] == 0
    finally:
        await bridge.stop()


# -----------------------------
# 5. 64 KB 限长（413）、chunked 拒绝、超时断开（408）与只写不读
# -----------------------------


async def test_bridge_body_limit_chunked_timeouts_and_write_only(tmp_path: Path) -> None:
    """校验 64 KB 限长（413）、拒绝 Transfer-Encoding: chunked、头/体超时（408）及严格只写不读。"""
    settings = Settings(home_dir=tmp_path)
    redactor = SecretRedactor()
    bridge = LocalCookieBridge(
        settings=settings,
        redactor=redactor,
        header_timeout_seconds=0.15,
        body_timeout_seconds=0.15,
    )

    try:
        await bridge.start(mode="manual", port=0)
        port = bridge.bound_port
        assert port is not None
        token = bridge.get_pairing_payload()["token"]

        # 1. 请求体超 64 KB -> 413 PAYLOAD_TOO_LARGE
        req_too_large = _build_http_request(
            "POST",
            "/api/v1/cookies/sync",
            headers={
                "Host": f"127.0.0.1:{port}",
                "Authorization": f"Bearer {token}",
                "Content-Type": "application/json",
                "Content-Length": str(MAX_BODY_BYTES + 1),
            },
        )
        st_413, hdrs_413, body_413, eof_413 = await _raw_http_request(port, req_too_large)
        assert st_413 == 413
        _assert_base_security_headers(hdrs_413)
        assert eof_413 is True
        assert json.loads(body_413.decode("utf-8"))["error_code"] == "PAYLOAD_TOO_LARGE"

        # 2. Transfer-Encoding: chunked -> 400 UNSUPPORTED_TRANSFER_ENCODING
        req_chunked = _build_http_request(
            "POST",
            "/api/v1/cookies/sync",
            headers={
                "Host": f"127.0.0.1:{port}",
                "Authorization": f"Bearer {token}",
                "Transfer-Encoding": "chunked",
            },
        )
        st_chunked, _, body_chunked, _ = await _raw_http_request(port, req_chunked)
        assert st_chunked == 400
        assert json.loads(body_chunked.decode("utf-8"))["error_code"] == "UNSUPPORTED_TRANSFER_ENCODING"

        # 3. 严格只写不读：GET /api/v1/cookies/sync -> 405，GET /api/v1/cookies -> 404，POST /api/v1/health -> 405
        for method, path, expected_status in (
            ("GET", "/api/v1/cookies/sync", 405),
            ("DELETE", "/api/v1/cookies/sync", 405),
            ("GET", "/api/v1/cookies", 404),
            ("GET", "/cookies.json", 404),
            ("POST", "/api/v1/health", 405),
        ):
            req = _build_http_request(
                method,
                path,
                headers={"Host": f"127.0.0.1:{port}", "Authorization": f"Bearer {token}"},
            )
            st, hdrs, _, _ = await _raw_http_request(port, req)
            assert st == expected_status, f"{method} {path} 期望 {expected_status}，实际 {st}"
            _assert_base_security_headers(hdrs)

        # 4. 读取请求头超时 -> 408 HEADER_TIMEOUT 并主动断开连接
        reader1, writer1 = await asyncio.open_connection(BRIDGE_HOST, port)
        try:
            writer1.write(b"GET /api/v1/health HTTP/1.1\r\nHost: 127.0.0.1")
            await writer1.drain()
            raw_timeout_hdr = await asyncio.wait_for(reader1.read(), timeout=2.0)
            assert reader1.at_eof() is True
            assert b"HTTP/1.1 408" in raw_timeout_hdr
            assert b"HEADER_TIMEOUT" in raw_timeout_hdr
            assert b"Connection: close" in raw_timeout_hdr
        finally:
            writer1.close()
            try:
                await writer1.wait_closed()
            except Exception:
                pass

        # 5. 读取请求体超时 -> 408 BODY_TIMEOUT 并主动断开连接
        reader2, writer2 = await asyncio.open_connection(BRIDGE_HOST, port)
        try:
            partial_post = (
                f"POST /api/v1/cookies/sync HTTP/1.1\r\n"
                f"Host: 127.0.0.1:{port}\r\n"
                f"Authorization: Bearer {token}\r\n"
                f"Content-Type: application/json\r\n"
                f"Content-Length: 200\r\n"
                f"\r\n"
                f"{{\"cookies\":"
            ).encode("latin-1")
            writer2.write(partial_post)
            await writer2.drain()
            raw_timeout_body = await asyncio.wait_for(reader2.read(), timeout=2.0)
            assert reader2.at_eof() is True
            assert b"HTTP/1.1 408" in raw_timeout_body
            assert b"BODY_TIMEOUT" in raw_timeout_body
            assert b"Connection: close" in raw_timeout_body
        finally:
            writer2.close()
            try:
                await writer2.wait_closed()
            except Exception:
                pass
    finally:
        await bridge.stop()


# -----------------------------
# 6. 端口冲突友好报错与 update_settings
# -----------------------------


async def test_bridge_port_in_use_friendly_error_and_update_settings(tmp_path: Path) -> None:
    """端口已被占用时抛出 BridgePortInUseError 友好中文指引；update_settings 按运行态区分即时/待重启。"""
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind((BRIDGE_HOST, 0))
    sock.listen(1)
    occupied_port = sock.getsockname()[1]

    settings = Settings(home_dir=tmp_path)
    redactor = SecretRedactor()
    bridge = LocalCookieBridge(settings=settings, redactor=redactor)

    try:
        with pytest.raises(BridgePortInUseError) as exc_info:
            await bridge.start(mode="manual", port=occupied_port)
        msg = str(exc_info.value)
        assert str(occupied_port) in msg
        assert "bridge_port" in msg
        assert "占用" in msg
        assert bridge.get_status()["last_error"] is not None
    finally:
        sock.close()

    # 未运行时 update_settings 立即更新配置端口；运行中更新端口则标记 port_restart_pending
    settings_alt = Settings(home_dir=tmp_path, bridge_port=19991)
    st_stopped = bridge.update_settings(settings_alt)
    assert st_stopped["port"] == 19991
    assert st_stopped["port_restart_pending"] is False

    try:
        await bridge.start(mode="manual", port=0)
        bound = bridge.bound_port
        assert bound is not None
        new_port = 19992 if bound != 19992 else 19993
        settings_next = Settings(home_dir=tmp_path, bridge_port=new_port)
        st_running = bridge.update_settings(settings_next)
        assert st_running["port"] == bound
        assert st_running["configured_port"] == new_port
        assert st_running["port_restart_pending"] is True
    finally:
        await bridge.stop()


# -----------------------------
# 7. 全链路零明文泄露扫描与指纹变更历史
# -----------------------------


async def test_bridge_zero_plaintext_leak_and_fingerprint_history(tmp_path: Path) -> None:
    """验证同步成功/失败/异常路径下，HTTP 响应、状态快照、历史记录与错误均零 Cookie/Token 明文泄露。"""
    settings = Settings(home_dir=tmp_path)
    redactor = SecretRedactor()
    for secret in ALL_FAKE_COOKIES:
        redactor.register(secret)

    mode_flag = {"step": 0}

    async def _on_sync(raw_text: str, *, allow_partial: bool = False, source_label: str = "") -> dict[str, Any]:
        mode_flag["step"] += 1
        step = mode_flag["step"]
        if step == 1:
            return {
                "ok": True,
                "saved": True,
                "online_verified": True,
                "verification_deferred": False,
                "summary": {
                    "session_fingerprint": "1111111111111111",
                    "has_1psid": True,
                    "leaked_field_attempt": f"__Secure-1PSID={FAKE_PSID}",
                },
                "warnings": [f"warn {FAKE_OSID}"],
            }
        if step == 2:
            return {
                "ok": True,
                "saved": True,
                "online_verified": False,
                "verification_deferred": False,
                "online_error": f"上游校验失败 SNlM0e={FAKE_SNLM0E} {FAKE_PSIDTS}",
                "summary": {"session_fingerprint": "2222222222222222"},
                "warnings": [],
            }
        raise GeminiWebMCPError(
            ErrorCode.AUTH_EXPIRED,
            f"校验拒绝：__Secure-1PSID={FAKE_PSID} __Secure-OSID={FAKE_SOSID}",
        )

    bridge = LocalCookieBridge(settings=settings, redactor=redactor, on_sync_cookies=_on_sync)
    try:
        await bridge.start(mode="manual", port=0)
        port = bridge.bound_port
        assert port is not None
        token = bridge.get_pairing_payload()["token"]
        forbidden_secrets = (*ALL_FAKE_COOKIES, token)

        all_outputs: list[str] = []

        # 第 1 次：手动同步成功（无旧指纹 -> 1111...）
        req1 = _build_http_request(
            "POST",
            "/api/v1/cookies/sync",
            headers={
                "Host": f"127.0.0.1:{port}",
                "Authorization": f"Bearer {token}",
                "Content-Type": "application/json",
            },
            body=_make_sample_sync_envelope(trigger="manual", browser="firefox", new_fp="1111111111111111"),
        )
        st1, _, b1, _ = await _raw_http_request(port, req1)
        assert st1 == 200
        all_outputs.append(b1.decode("utf-8"))

        # 第 2 次：自动同步（旧指纹 1111... -> 新指纹 2222...，本地保存成功但在线校验失败含敏感错误）
        req2 = _build_http_request(
            "POST",
            "/api/v1/cookies/sync",
            headers={
                "Host": f"127.0.0.1:{port}",
                "Authorization": f"Bearer {token}",
                "Content-Type": "application/json",
            },
            body=_make_sample_sync_envelope(
                trigger="auto",
                browser="firefox",
                old_fp="1111111111111111",
                new_fp="2222222222222222",
            ),
        )
        st2, _, b2, _ = await _raw_http_request(port, req2)
        assert st2 == 200
        p2 = json.loads(b2.decode("utf-8"))
        assert p2["old_fingerprint"] == "1111111111111111"
        assert p2["new_fingerprint"] == "2222222222222222"
        assert p2["saved"] is True and p2["online_verified"] is False
        all_outputs.append(b2.decode("utf-8"))

        # 第 3 次：回调抛出含敏感信息的 GeminiWebMCPError
        req3 = _build_http_request(
            "POST",
            "/api/v1/cookies/sync",
            headers={
                "Host": f"127.0.0.1:{port}",
                "Authorization": f"Bearer {token}",
                "Content-Type": "application/json",
            },
            body=_make_sample_sync_envelope(trigger="auto", browser="chromium", new_fp="3333333333333333"),
        )
        st3, _, b3, _ = await _raw_http_request(port, req3)
        assert st3 == 400
        all_outputs.append(b3.decode("utf-8"))

        status_snap = bridge.get_status()
        all_outputs.append(json.dumps(status_snap, ensure_ascii=False))

        # 验证同步历史顺序与旧->新指纹记录
        history = status_snap["sync_history"]
        assert len(history) == 3
        assert history[0]["result"] == "failed"
        assert history[1]["old_fingerprint"] == "1111111111111111"
        assert history[1]["new_fingerprint"] == "2222222222222222"
        assert history[1]["trigger"] == "auto"
        assert history[2]["new_fingerprint"] == "1111111111111111"

        # 扫描所有输出，绝不能出现任何 Cookie 或 Token 明文
        combined = "\n".join(all_outputs)
        for secret in forbidden_secrets:
            assert secret not in combined, f"发现明文泄露：{secret[:10]}..."
    finally:
        await bridge.stop()
