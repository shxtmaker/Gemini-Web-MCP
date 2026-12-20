"""阶段 1 核心基础设施单元测试：config、auth、limiter 与 import_cookies 非 ASCII 边界修复。

同时兼容 `python -m unittest` 与 `pytest`。
"""

from __future__ import annotations

import asyncio
import contextlib
import importlib.util
import io
import json
import logging
import os
import subprocess
import sys
import tempfile
import threading
import time
import types
import unittest
from http.cookiejar import Cookie
from pathlib import Path
from unittest import mock

# 确保在 package=false（尚未安装可编辑包）阶段也能从 src/ 导入
_REPO_ROOT = Path(__file__).resolve().parents[1]
_SRC_DIR = _REPO_ROOT / "src"
if str(_SRC_DIR) not in sys.path:
    sys.path.insert(0, str(_SRC_DIR))

from curl_cffi.requests import Cookies as CurlCookies  # noqa: E402

from gemini_web_mcp.auth import (  # noqa: E402
    ALLOWED_GOOGLE_COOKIE_NAMES,
    GEMINI_HOST_ONLY_COOKIES,
    CookieBundle,
    inject_cookies_into_client,
    load_cookies,
)
from gemini_web_mcp.config import (  # noqa: E402
    ErrorCode,
    GeminiWebMCPError,
    SecretRedactor,
    Settings,
    atomic_write_json,
    configure_stderr_logging,
    ensure_secure_dir,
    read_json_file,
    secure_file,
    sha256_prefix,
)
from gemini_web_mcp.limiter import CallCategory, RateLimiter  # noqa: E402


def _load_import_cookies_module() -> types.ModuleType:
    """动态加载 scripts/import_cookies.py 用于回归测试。"""
    script_path = _REPO_ROOT / "scripts" / "import_cookies.py"
    spec = importlib.util.spec_from_file_location("import_cookies_script", script_path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _make_cookie(
    name: str,
    value: str,
    domain: str,
    *,
    expires: int | None = None,
    secure: bool = True,
) -> Cookie:
    """构造标准 http.cookiejar.Cookie 用于模拟 browser_cookie3 输出。"""
    return Cookie(
        version=0,
        name=name,
        value=value,
        port=None,
        port_specified=False,
        domain=domain,
        domain_specified=bool(domain),
        domain_initial_dot=domain.startswith("."),
        path="/",
        path_specified=True,
        secure=secure,
        expires=expires,
        discard=expires is None,
        comment=None,
        comment_url=None,
        rest={},
        rfc2109=False,
    )


class TestConfigAndRedaction(unittest.TestCase):
    """验证 ErrorCode、GeminiWebMCPError、Settings、权限收紧、原子 I/O 与脱敏器。"""

    def test_error_codes_exact_set(self) -> None:
        expected = {
            "AUTH_EXPIRED",
            "RATE_LIMITED",
            "QUOTA_EXHAUSTED",
            "LOCAL_LIMIT",
            "BLOCKED_BY_GUARD",
            "UPSTREAM_CHANGED",
            "TIMEOUT",
        }
        self.assertEqual({e.value for e in ErrorCode}, expected)

    def test_error_to_dict_redacts_message_and_details(self) -> None:
        redactor = SecretRedactor()
        raw_secret = "opaque_super_secret_token_987654"
        redactor.register(raw_secret)

        err_plain = GeminiWebMCPError(ErrorCode.TIMEOUT, "请求超时")
        self.assertEqual(
            err_plain.to_dict(),
            {"ok": False, "error_code": "TIMEOUT", "error": "请求超时"},
        )

        err_secret = GeminiWebMCPError(
            ErrorCode.AUTH_EXPIRED,
            f"鉴权失败 __Secure-1PSID=psid_leak_111 {raw_secret}",
            details={
                "OSID": "osid_leak_222",
                "cookie_header": "__Secure-1PSID=a; OSID=b",
                "nested": [f"SNlM0e=snlm_leak_333", {"info": f"token={raw_secret}"}],
                "safe_flag": True,
            },
        )
        dumped = err_secret.to_dict(redactor=redactor)
        serialized = json.dumps(dumped, ensure_ascii=False)
        self.assertFalse(dumped["ok"])
        self.assertEqual(dumped["error_code"], "AUTH_EXPIRED")
        for forbidden in ("psid_leak_111", "osid_leak_222", "snlm_leak_333", raw_secret):
            self.assertNotIn(forbidden, serialized)
        self.assertEqual(dumped["details"]["OSID"], "<REDACTED>")
        self.assertEqual(dumped["details"]["cookie_header"], "<REDACTED>")
        self.assertTrue(dumped["details"]["safe_flag"])

    def test_secret_redactor_all_patterns_and_thread_safety(self) -> None:
        redactor = SecretRedactor()
        registered_psid = "g.a000_LONG_REGISTERED_PSID_VALUE_XYZ"
        registered_sub = "REGISTERED_PSID"
        redactor.register(registered_psid)
        redactor.register(registered_sub)

        sample = (
            f"cache=.cached_cookies_{registered_psid}.json "
            "__Secure-1PSID=val_1psid; __Secure-1PSIDTS=val_1psidts; __Secure-1PSIDCC=val_1psidcc; "
            "__Secure-3PSID=val_3psid; __Secure-3PSIDTS=val_3psidts; __Secure-3PSIDCC=val_3psidcc; "
            "OSID=val_osid; __Secure-OSID=val_sosid; SID=val_sid; HSID=val_hsid; SSID=val_ssid; "
            "APISID=val_apisid; SAPISID=val_sapisid; NID=511=val_nid_body; SIDCC=val_sidcc; "
            '{"SNlM0e":"AJvSecretToken:1700000000", "cookie_header": "a=1; b=2; c=secret_hdr_tail"} '
            '{"name": "__Secure-1PSID", "domain": ".google.com", "value": "cookie_editor_secret_99"} '
            f"raw={registered_psid} "
            "has_osid=true has_1psid=true psid_sha256_prefix=245e0ef1 osid_sha256_prefix=7d62bf67"
        )
        redacted = redactor.redact(sample)

        must_not_appear = [
            registered_psid,
            registered_sub,
            "val_1psid",
            "val_1psidts",
            "val_1psidcc",
            "val_3psid",
            "val_3psidts",
            "val_3psidcc",
            "val_osid",
            "val_sosid",
            "val_sid",
            "val_hsid",
            "val_ssid",
            "val_apisid",
            "val_sapisid",
            "val_nid_body",
            "val_sidcc",
            "AJvSecretToken:1700000000",
            "secret_hdr_tail",
            "cookie_editor_secret_99",
        ]
        for secret in must_not_appear:
            self.assertNotIn(secret, redacted, f"脱敏遗漏：{secret}")

        # 确认合法的非敏感脱敏指纹字段未被误伤
        self.assertIn("has_osid=true", redacted)
        self.assertIn("has_1psid=true", redacted)
        self.assertIn("psid_sha256_prefix=245e0ef1", redacted)
        self.assertIn("osid_sha256_prefix=7d62bf67", redacted)
        self.assertIn(".cached_cookies_<REDACTED>", redacted)

        # 多线程并发注册与脱敏无竞争异常
        errors: list[Exception] = []

        def _worker(idx: int) -> None:
            try:
                tok = f"thread_secret_token_{idx:04d}_abcdef"
                redactor.register(tok)
                out = redactor.redact(f"msg {tok} SNlM0e=tok_{idx}")
                if tok in out or f"tok_{idx}" in out:
                    raise AssertionError(f"线程 {idx} 脱敏失败")
            except Exception as exc:  # pragma: no cover
                errors.append(exc)

        threads = [threading.Thread(target=_worker, args=(i,)) for i in range(16)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(errors, [])

    def test_configure_stderr_logging_never_touches_stdout(self) -> None:
        from loguru import logger as loguru_logger

        redactor = SecretRedactor()
        secret = "ultra_secret_log_payload_999"
        redactor.register(secret)

        # 预先在 root 与子 logger 上挂一个误指向 stdout 的 handler，验证会被彻底清除
        root = logging.getLogger()
        orig_handlers = list(root.handlers)
        orig_level = root.level
        bad_handler = logging.StreamHandler(sys.stdout)
        root.addHandler(bad_handler)

        try:
            configure_stderr_logging(redactor, level="DEBUG")

            stdout_buf = io.StringIO()
            stderr_buf = io.StringIO()
            with contextlib.redirect_stdout(stdout_buf), contextlib.redirect_stderr(stderr_buf):
                logging.getLogger("gemini_web_mcp.test").warning(
                    "stdlib 警告 __Secure-1PSID=leak_stdlib %s", secret
                )
                loguru_logger.warning(f"loguru 警告 SNlM0e=leak_loguru {secret}")

            self.assertEqual(stdout_buf.getvalue(), "", "stdout 绝不允许输出任何日志")
            err_text = stderr_buf.getvalue()
            self.assertIn("stdlib 警告", err_text)
            self.assertIn("loguru 警告", err_text)
            self.assertNotIn(secret, err_text)
            self.assertNotIn("leak_stdlib", err_text)
            self.assertNotIn("leak_loguru", err_text)

            # 同时验证无参 GeminiWebMCPError.to_dict() 联动活动脱敏器
            err = GeminiWebMCPError(ErrorCode.TIMEOUT, f"包含注册密钥 {secret}")
            self.assertNotIn(secret, err.to_dict()["error"])
            self.assertNotIn(secret, str(err))
        finally:
            for h in list(root.handlers):
                root.removeHandler(h)
            for h in orig_handlers:
                root.addHandler(h)
            root.setLevel(orig_level)

    def test_settings_load_precedence_and_expanduser(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg_home = Path(tmp) / "custom_home"
            cfg_home.mkdir(parents=True, exist_ok=True)
            (cfg_home / "config.json").write_text(
                json.dumps(
                    {
                        "min_interval_seconds": 12.5,
                        "daily_ask_chat_limit": 200,
                        "daily_deep_research_limit": 8,
                        "browser_profile": "firefox:secondary",
                        "proxy": "http://127.0.0.1:7890",
                    }
                ),
                encoding="utf-8",
            )

            env = {
                "GEMINI_WEB_HOME": str(cfg_home),
                "GEMINI_WEB_MIN_INTERVAL": "4.5",
                "GEMINI_WEB_DAILY_DR_LIMIT": "3",
                "GEMINI_WEB_TIMEOUT": "90",
                "GEMINI_WEB_INIT_TIMEOUT": "45",
                "GEMINI_WEB_SESSION_TTL_DAYS": "14",
                # 空字符串显式清空 config.json 中的 browser_profile
                "GEMINI_WEB_PROFILE": "",
            }
            with mock.patch.dict(os.environ, env, clear=False):
                # 移除可能残留的 GEMINI_WEB_DAILY_ASK_CHAT_LIMIT / GEMINI_WEB_PROXY 干扰
                os.environ.pop("GEMINI_WEB_DAILY_ASK_CHAT_LIMIT", None)
                os.environ.pop("GEMINI_WEB_PROXY", None)
                settings = Settings.load()

            self.assertEqual(settings.home_dir, cfg_home)
            self.assertEqual(settings.cookies_file, cfg_home / "cookies.json")
            self.assertEqual(settings.cache_dir, cfg_home / "cache")
            self.assertEqual(settings.sessions_file, cfg_home / "sessions.json")
            self.assertEqual(settings.tasks_file, cfg_home / "tasks.json")
            self.assertEqual(settings.usage_file, cfg_home / "usage.json")
            self.assertEqual(settings.reports_dir, cfg_home / "reports")
            self.assertEqual(settings.min_interval_seconds, 4.5)
            self.assertEqual(settings.daily_ask_chat_limit, 200)
            self.assertEqual(settings.daily_deep_research_limit, 3)
            self.assertEqual(settings.request_timeout_seconds, 90.0)
            self.assertEqual(settings.init_timeout_seconds, 45.0)
            self.assertEqual(settings.session_ttl_days, 14)
            self.assertIsNone(settings.browser_profile)
            self.assertEqual(settings.proxy, "http://127.0.0.1:7890")

        # 验证 ~ 路径展开
        with mock.patch.dict(os.environ, {"GEMINI_WEB_HOME": "~/.config/test-gemini-web"}, clear=False):
            s_tilde = Settings.load()
            self.assertFalse(str(s_tilde.home_dir).startswith("~"))
            self.assertEqual(s_tilde.home_dir, (Path.home() / ".config" / "test-gemini-web").expanduser())

    def test_atomic_write_json_permissions_and_bom_read(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            sec_dir = ensure_secure_dir(Path(tmp) / "sec_dir")
            target = sec_dir / "state.json"
            atomic_write_json(target, {"hello": "中文", "count": 42}, secure=True)

            raw_bytes = target.read_bytes()
            self.assertFalse(raw_bytes.startswith(b"\xef\xbb\xbf"), "原子写入不应包含 UTF-8 BOM")
            self.assertEqual(read_json_file(target), {"hello": "中文", "count": 42})
            self.assertEqual(read_json_file(sec_dir / "missing.json", default={"x": 1}), {"x": 1})

            # 读取带 UTF-8 BOM 的文件
            bom_file = sec_dir / "bom.json"
            bom_file.write_bytes(b"\xef\xbb\xbf" + b'{"ok": true}')
            self.assertEqual(read_json_file(bom_file), {"ok": True})

            # 在当前操作系统上验证真实权限收紧
            if os.name == "nt":
                dir_acl = subprocess.run(
                    ["icacls", str(sec_dir)], capture_output=True, check=False
                )
                file_acl = subprocess.run(
                    ["icacls", str(target)], capture_output=True, check=False
                )
                self.assertEqual(dir_acl.returncode, 0)
                self.assertEqual(file_acl.returncode, 0)
                dir_acl_out = dir_acl.stdout.decode("mbcs", errors="replace")
                file_acl_out = file_acl.stdout.decode("mbcs", errors="replace")
                username = os.environ.get("USERNAME", "")
                if username:
                    self.assertIn(username.lower(), dir_acl_out.lower())
                    self.assertIn("(OI)(CI)(F)", dir_acl_out)
                    self.assertIn(username.lower(), file_acl_out.lower())
                    self.assertIn("(F)", file_acl_out)
                    # 确认无继承标记 (I)
                    self.assertNotIn("(I)", file_acl_out)
            elif os.name == "posix":
                self.assertEqual(sec_dir.stat().st_mode & 0o777, 0o700)
                self.assertEqual(target.stat().st_mode & 0o777, 0o600)

            # 模拟 POSIX 分支确认 chmod 0o700 / 0o600 被调用
            with mock.patch("gemini_web_mcp.config.os.name", "posix"), mock.patch(
                "gemini_web_mcp.config.os.chmod"
            ) as mock_chmod:
                ensure_secure_dir(sec_dir)
                secure_file(target)
                calls = [(str(c.args[0]).replace("\\", "/"), c.args[1]) for c in mock_chmod.call_args_list]
                self.assertIn((str(sec_dir).replace("\\", "/"), 0o700), calls)
                self.assertIn((str(target).replace("\\", "/"), 0o600), calls)

    def test_settings_load_corrupt_config_json_falls_back(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg_home = Path(tmp)
            (cfg_home / "config.json").write_text("{broken json", encoding="utf-8")
            with mock.patch.dict(os.environ, {"GEMINI_WEB_HOME": str(cfg_home)}, clear=False):
                os.environ.pop("GEMINI_WEB_MIN_INTERVAL", None)
                with self.assertLogs("gemini_web_mcp.config", level="WARNING"):
                    settings = Settings.load()
            self.assertEqual(settings.min_interval_seconds, 8.0)
            self.assertEqual(settings.daily_ask_chat_limit, 150)

    def test_icacls_under_pythonutf8_subprocess_no_stderr_decode_error(self) -> None:
        """回归测试：中文 Windows + PYTHONUTF8=1 下调用 ensure_secure_dir / atomic_write_json 无 stderr 异常。"""
        with tempfile.TemporaryDirectory() as tmp:
            child_code = (
                "from pathlib import Path\n"
                "from gemini_web_mcp.config import atomic_write_json, ensure_secure_dir, secure_file\n"
                f"base = Path({tmp!r}) / 'utf8_acl_test'\n"
                "ensure_secure_dir(base)\n"
                "target = base / 'usage.json'\n"
                "atomic_write_json(target, {'ok': True}, secure=True)\n"
                "secure_file(target)\n"
            )
            env = dict(os.environ)
            env["PYTHONUTF8"] = "1"
            existing_pp = env.get("PYTHONPATH", "")
            env["PYTHONPATH"] = (
                f"{_SRC_DIR}{os.pathsep}{existing_pp}" if existing_pp else str(_SRC_DIR)
            )
            proc = subprocess.run(
                [sys.executable, "-c", child_code],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                env=env,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, f"子进程失败：{proc.stderr}")
            self.assertEqual(proc.stderr, "", f"PYTHONUTF8=1 下 stderr 出现污染：{proc.stderr}")
            self.assertNotIn("UnicodeDecodeError", proc.stderr)


class TestAuthAndCookieLoading(unittest.TestCase):
    """验证 CookieBundle 安全表示、3 种文件格式、OSID 域隔离、截断拦截、ABE 回退与客户端注入。"""

    def test_cookie_bundle_repr_str_and_summary_never_leak(self) -> None:
        psid = "raw_psid_secret_value_AAAA1111"
        psidts = "raw_psidts_secret_value_BBBB2222"
        osid = "raw_osid_secret_value_CCCC3333"
        sosid = "raw_sosid_secret_value_DDDD4444"
        sid = "raw_sid_secret_value_EEEE5555"

        bundle = CookieBundle(
            source="file:cookies.json",
            google_cookies={
                "__Secure-1PSID": psid,
                "__Secure-1PSIDTS": psidts,
                "SID": sid,
                # 故意混入一个 OSID，校验归一化器会自动隔离至 gemini_cookies
                "OSID": osid,
            },
            gemini_cookies={"__Secure-OSID": sosid},
            secure_1psid=psid,
            secure_1psidts=psidts,
            fingerprint=sha256_prefix(psid),
            has_osid=True,
        )

        self.assertNotIn("OSID", bundle.google_cookies)
        self.assertEqual(bundle.gemini_cookies["OSID"], osid)
        self.assertTrue(bundle.has_osid)

        combined_safe_outputs = (
            repr(bundle) + "\n" + str(bundle) + "\n" + json.dumps(bundle.summary(), ensure_ascii=False)
        )
        for secret in (psid, psidts, osid, sosid, sid):
            self.assertNotIn(secret, combined_safe_outputs)

        summary = bundle.summary()
        self.assertEqual(summary["fingerprint"], sha256_prefix(psid))
        self.assertTrue(summary["has_osid"])
        self.assertTrue(summary["has_secure_osid"])

        entries = bundle.to_cookie_entries()
        domain_by_name = {name: domain for name, _val, domain in entries}
        self.assertEqual(domain_by_name["__Secure-1PSID"], ".google.com")
        self.assertEqual(domain_by_name["SID"], ".google.com")
        self.assertEqual(domain_by_name["OSID"], "gemini.google.com")
        self.assertEqual(domain_by_name["__Secure-OSID"], "gemini.google.com")

    def test_load_cookies_format_1_cookie_header_with_non_ascii_third_party(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            settings = Settings(home_dir=Path(tmp))
            # 写入带 UTF-8 BOM 的 cookie_header，并包含非白名单中文第三方 Cookie
            payload = {
                "cookie_header": (
                    "Cookie: third_party_city=北京; "
                    "__Secure-1PSID=psid_hdr_123456; "
                    "__Secure-1PSIDTS=psidts_hdr_654321; "
                    "OSID=osid_hdr_777777; "
                    "__Secure-OSID=sosid_hdr_888888; "
                    "NID=511=nid_hdr_999999"
                )
            }
            settings.cookies_file.write_bytes(
                b"\xef\xbb\xbf" + json.dumps(payload, ensure_ascii=False).encode("utf-8")
            )

            redactor = SecretRedactor()
            bundle = load_cookies(settings, redactor=redactor)

            self.assertEqual(bundle.secure_1psid, "psid_hdr_123456")
            self.assertEqual(bundle.secure_1psidts, "psidts_hdr_654321")
            self.assertTrue(bundle.has_osid)
            self.assertEqual(bundle.gemini_cookies["OSID"], "osid_hdr_777777")
            self.assertEqual(bundle.gemini_cookies["__Secure-OSID"], "sosid_hdr_888888")
            self.assertEqual(bundle.google_cookies["NID"], "511=nid_hdr_999999")
            self.assertNotIn("third_party_city", bundle.google_cookies)
            self.assertNotIn("OSID", bundle.google_cookies)
            # 验证已自动注册到 redactor
            self.assertNotIn("psid_hdr_123456", redactor.redact("leaked psid_hdr_123456"))
            self.assertNotIn("osid_hdr_777777", redactor.redact("leaked osid_hdr_777777"))

    def test_load_cookies_format_2_flat_dict_and_aliases(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            settings = Settings(home_dir=Path(tmp))
            atomic_write_json(
                settings.cookies_file,
                {
                    "secure_1psid": "psid_flat_111111",
                    "secure_1psidts": "psidts_flat_222222",
                    "osid": "osid_flat_333333",
                    "SID": "sid_flat_444444",
                    "remark": "专用副账号，切勿外传",
                },
            )
            bundle = load_cookies(settings)
            self.assertEqual(bundle.secure_1psid, "psid_flat_111111")
            self.assertEqual(bundle.secure_1psidts, "psidts_flat_222222")
            self.assertEqual(bundle.gemini_cookies, {"OSID": "osid_flat_333333"})
            self.assertEqual(bundle.google_cookies["SID"], "sid_flat_444444")
            self.assertNotIn("remark", bundle.google_cookies)
            self.assertTrue(bundle.has_osid)

    def test_load_cookies_format_3_cookie_editor_list_and_osid_isolation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            settings = Settings(home_dir=Path(tmp))
            atomic_write_json(
                settings.cookies_file,
                [
                    {"name": "__Secure-1PSID", "value": "wrong_evil_psid", "domain": ".evil.com"},
                    {
                        "name": "__Secure-1PSID",
                        "value": "sub_accounts_psid",
                        "domain": "accounts.google.com",
                    },
                    {"name": "__Secure-1PSID", "value": "exact_root_psid", "domain": ".google.com"},
                    {"name": "__Secure-1PSIDTS", "value": "exact_root_ts", "domain": ".google.com"},
                    {"name": "OSID", "value": "wrong_mail_osid", "domain": "mail.google.com"},
                    {"name": "OSID", "value": "wrong_dot_google_osid", "domain": ".google.com"},
                    {"name": "OSID", "value": "right_gemini_osid", "domain": "gemini.google.com"},
                    {
                        "name": "__Secure-OSID",
                        "value": "right_gemini_sosid",
                        "domain": "gemini.google.com",
                    },
                    {"name": "OTHER_TRACKER", "value": "ignored", "domain": ".google.com"},
                ],
            )
            bundle = load_cookies(settings)
            self.assertEqual(bundle.secure_1psid, "exact_root_psid")
            self.assertEqual(bundle.secure_1psidts, "exact_root_ts")
            self.assertEqual(bundle.gemini_cookies["OSID"], "right_gemini_osid")
            self.assertEqual(bundle.gemini_cookies["__Secure-OSID"], "right_gemini_sosid")
            self.assertNotIn("OSID", bundle.google_cookies)
            self.assertNotIn("OTHER_TRACKER", bundle.google_cookies)

    def test_load_cookies_rejects_ellipsis_truncation_and_missing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            settings = Settings(home_dir=Path(tmp))

            # 1) 缺失文件 -> AUTH_EXPIRED
            with self.assertRaises(GeminiWebMCPError) as ctx_missing:
                load_cookies(settings)
            self.assertEqual(ctx_missing.exception.error_code, ErrorCode.AUTH_EXPIRED)

            # 2) 字面量省略号截断符 `…` -> AUTH_EXPIRED
            settings.cookies_file.write_text(
                '{"__Secure-1PSID": "g.a000…truncated", "OSID": "ok_osid"}',
                encoding="utf-8",
            )
            with self.assertRaises(GeminiWebMCPError) as ctx_ellip:
                load_cookies(settings)
            self.assertEqual(ctx_ellip.exception.error_code, ErrorCode.AUTH_EXPIRED)
            self.assertIn("省略号", ctx_ellip.exception.message)

            # 3) JSON 转义形式 `\u2026` -> AUTH_EXPIRED
            settings.cookies_file.write_text(
                '{"__Secure-1PSID": "g.a000\\u2026truncated", "OSID": "ok_osid"}',
                encoding="utf-8",
            )
            with self.assertRaises(GeminiWebMCPError) as ctx_esc:
                load_cookies(settings)
            self.assertEqual(ctx_esc.exception.error_code, ErrorCode.AUTH_EXPIRED)

            # 4) 缺少 __Secure-1PSID -> AUTH_EXPIRED
            atomic_write_json(settings.cookies_file, {"OSID": "only_osid_here"})
            with self.assertRaises(GeminiWebMCPError) as ctx_no_psid:
                load_cookies(settings)
            self.assertEqual(ctx_no_psid.exception.error_code, ErrorCode.AUTH_EXPIRED)

            # 5) 损坏的 JSON -> AUTH_EXPIRED
            settings.cookies_file.write_text("{not valid json", encoding="utf-8")
            with self.assertRaises(GeminiWebMCPError) as ctx_bad_json:
                load_cookies(settings)
            self.assertEqual(ctx_bad_json.exception.error_code, ErrorCode.AUTH_EXPIRED)

    def test_browser_profile_explicit_firefox_and_abe_fallback(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            # 构造模拟 Firefox Profile 目录
            ff_prof = tmp_path / "abc123.secondary"
            ff_prof.mkdir()
            (ff_prof / "cookies.sqlite").write_bytes(b"SQLite format 3\x00")

            future_exp = int(time.time()) + 3600
            past_exp = int(time.time()) - 3600
            fake_jar = [
                _make_cookie("__Secure-1PSID", "ff_psid_valid_1234", ".google.com", expires=future_exp),
                _make_cookie("__Secure-1PSIDTS", "ff_ts_expired", ".google.com", expires=past_exp),
                _make_cookie("OSID", "ff_osid_gemini_5678", "gemini.google.com", expires=future_exp),
                _make_cookie("OSID", "ff_osid_mail_bad", "mail.google.com", expires=future_exp),
            ]

            fake_bc3 = types.SimpleNamespace(
                firefox=mock.MagicMock(return_value=fake_jar),
                chrome=mock.MagicMock(side_effect=AssertionError("绝不应扫描默认 Chrome")),
            )

            settings_ff = Settings(home_dir=tmp_path / "home", browser_profile="firefox:secondary")
            with mock.patch.dict(sys.modules, {"browser_cookie3": fake_bc3}), mock.patch(
                "gemini_web_mcp.auth._firefox_profile_roots", return_value=[tmp_path]
            ):
                bundle = load_cookies(settings_ff)

            self.assertEqual(bundle.source, "profile:firefox:secondary")
            self.assertEqual(bundle.secure_1psid, "ff_psid_valid_1234")
            self.assertIsNone(bundle.secure_1psidts)  # 过期项已被过滤
            self.assertEqual(bundle.gemini_cookies, {"OSID": "ff_osid_gemini_5678"})
            fake_bc3.firefox.assert_called_once()
            fake_bc3.chrome.assert_not_called()

            # 测试 Windows Chrome ABE 解密失败后记录脱敏警告并平滑回退至 cookies.json
            class BrowserCookieError(Exception):
                pass

            home_fallback = tmp_path / "home_fallback"
            settings_abe = Settings(home_dir=home_fallback, browser_profile="chrome:Profile 2")
            atomic_write_json(
                settings_abe.cookies_file,
                {"__Secure-1PSID": "fallback_psid_9999", "OSID": "fallback_osid_8888"},
            )

            fake_chrome_db = tmp_path / "Profile 2" / "Network" / "Cookies"
            fake_chrome_db.parent.mkdir(parents=True)
            fake_chrome_db.write_bytes(b"")

            fake_bc3_abe = types.SimpleNamespace(
                BrowserCookieError=BrowserCookieError,
                chrome=mock.MagicMock(
                    side_effect=BrowserCookieError(
                        "Unable to get key for cookie decryption (SID=should_be_redacted_123)"
                    )
                ),
            )
            with mock.patch.dict(sys.modules, {"browser_cookie3": fake_bc3_abe}), mock.patch(
                "gemini_web_mcp.auth._resolve_chromium_cookie_db",
                return_value=("chrome", fake_chrome_db, None),
            ), self.assertLogs("gemini_web_mcp.auth", level="WARNING") as log_ctx:
                fb_bundle = load_cookies(settings_abe)

            self.assertEqual(fb_bundle.secure_1psid, "fallback_psid_9999")
            self.assertEqual(fb_bundle.gemini_cookies["OSID"], "fallback_osid_8888")
            joined_logs = "\n".join(log_ctx.output)
            self.assertIn("ABE", joined_logs)
            self.assertNotIn("should_be_redacted_123", joined_logs)

            # 若浏览器 Profile 失败且 cookies.json 也缺失 -> 抛出脱敏 AUTH_EXPIRED
            settings_both_fail = Settings(home_dir=tmp_path / "empty_home", browser_profile="chrome:Profile 2")
            with mock.patch.dict(sys.modules, {"browser_cookie3": fake_bc3_abe}), mock.patch(
                "gemini_web_mcp.auth._resolve_chromium_cookie_db",
                return_value=("chrome", fake_chrome_db, None),
            ), self.assertLogs("gemini_web_mcp.auth", level="WARNING"):
                with self.assertRaises(GeminiWebMCPError) as ctx_both:
                    load_cookies(settings_both_fail)
            self.assertEqual(ctx_both.exception.error_code, ErrorCode.AUTH_EXPIRED)
            dumped_both = json.dumps(ctx_both.exception.to_dict(), ensure_ascii=False)
            self.assertNotIn("should_be_redacted_123", dumped_both)

    def test_inject_cookies_into_curl_cffi_and_dict_mock(self) -> None:
        bundle = CookieBundle(
            source="test",
            google_cookies={
                "__Secure-1PSID": "inj_psid_1234",
                "__Secure-1PSIDTS": "inj_ts_5678",
                "SID": "inj_sid_9012",
            },
            gemini_cookies={
                "OSID": "inj_osid_3456",
                "__Secure-OSID": "inj_sosid_7890",
            },
            secure_1psid="inj_psid_1234",
            secure_1psidts="inj_ts_5678",
        )

        # 1) 真实 curl_cffi.requests.Cookies
        real_client = types.SimpleNamespace(cookies=CurlCookies())
        inject_cookies_into_client(real_client, bundle)
        jar_map = {c.name: (c.value, c.domain, c.domain_initial_dot, c.secure) for c in real_client.cookies.jar}
        self.assertEqual(jar_map["__Secure-1PSID"], ("inj_psid_1234", ".google.com", True, True))
        self.assertEqual(jar_map["__Secure-1PSIDTS"], ("inj_ts_5678", ".google.com", True, True))
        self.assertEqual(jar_map["SID"], ("inj_sid_9012", ".google.com", True, True))
        self.assertEqual(jar_map["OSID"], ("inj_osid_3456", "gemini.google.com", False, True))
        self.assertEqual(jar_map["__Secure-OSID"], ("inj_sosid_7890", "gemini.google.com", False, True))

        # 2) dict-like mock
        dict_client = types.SimpleNamespace(cookies={})
        inject_cookies_into_client(dict_client, bundle)
        self.assertEqual(dict_client.cookies["__Secure-1PSID"], "inj_psid_1234")
        self.assertEqual(dict_client.cookies["OSID"], "inj_osid_3456")

        # 3) 轻量自定义 .set(name, value, domain=...) mock
        recorded: list[tuple[str, str, str]] = []

        class MinimalCookies:
            def set(self, name: str, value: str, domain: str = "") -> None:
                recorded.append((name, value, domain))

        min_client = types.SimpleNamespace(cookies=MinimalCookies())
        inject_cookies_into_client(min_client, bundle)
        self.assertIn(("OSID", "inj_osid_3456", "gemini.google.com"), recorded)
        self.assertIn(("__Secure-1PSID", "inj_psid_1234", ".google.com"), recorded)

    def test_cookie_whitelist_matches_import_cookies_script(self) -> None:
        mod = _load_import_cookies_module()
        self.assertEqual(ALLOWED_GOOGLE_COOKIE_NAMES, mod.ALLOWED_GOOGLE_COOKIE_NAMES)
        self.assertEqual(GEMINI_HOST_ONLY_COOKIES, mod.GEMINI_HOST_ONLY_COOKIES)


class TestRateLimiter(unittest.IsolatedAsyncioTestCase):
    """验证 RateLimiter 并发 1、最小冷却间隔、每日软上限、跨日滚动与脱敏错误持久化。"""

    async def test_concurrency_one_and_min_interval(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            settings = Settings(
                home_dir=Path(tmp),
                min_interval_seconds=0.12,
                daily_ask_chat_limit=10,
                daily_deep_research_limit=2,
            )
            limiter = RateLimiter(settings)

            in_flight = 0
            max_in_flight = 0
            events: list[tuple[str, float]] = []

            async def _task(idx: int) -> None:
                nonlocal in_flight, max_in_flight
                async with limiter.acquire(CallCategory.ASK_CHAT):
                    in_flight += 1
                    max_in_flight = max(max_in_flight, in_flight)
                    events.append((f"start_{idx}", time.monotonic()))
                    await asyncio.sleep(0.03)
                    events.append((f"end_{idx}", time.monotonic()))
                    in_flight -= 1

            await asyncio.gather(_task(0), _task(1), _task(2))

            self.assertEqual(max_in_flight, 1, "并发上限必须严格为 1")
            # 检查每次结束到下一次开始之间满足 min_interval_seconds
            end_times = [ts for tag, ts in events if tag.startswith("end_")]
            start_times = [ts for tag, ts in events if tag.startswith("start_")]
            self.assertEqual(len(end_times), 3)
            for prev_end, next_start in zip(end_times[:-1], start_times[1:]):
                self.assertGreaterEqual(next_start - prev_end, 0.10)

            status = limiter.get_status()
            self.assertEqual(status["ask_chat_used"], 3)
            self.assertEqual(status["max_concurrency"], 1)

    async def test_daily_limit_fails_immediately_before_waiting_and_persists(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            settings = Settings(
                home_dir=Path(tmp),
                min_interval_seconds=5.0,  # 设大冷却时间以验证超限时不会先 sleep
                daily_ask_chat_limit=1,
                daily_deep_research_limit=1,
            )
            limiter = RateLimiter(settings)

            async with limiter.acquire(CallCategory.ASK_CHAT):
                pass

            # 第 2 次应立即抛出 LOCAL_LIMIT（无需等待 5 秒）
            t0 = time.monotonic()
            with self.assertRaises(GeminiWebMCPError) as ctx:
                async with limiter.acquire(CallCategory.ASK_CHAT):
                    pass
            elapsed = time.monotonic() - t0
            self.assertEqual(ctx.exception.error_code, ErrorCode.LOCAL_LIMIT)
            self.assertLess(elapsed, 0.5, "达到每日软上限时应在等待冷却前立即失败")

            # DEEP_RESEARCH 分类独立计数，应可放行（使用另一限流器间隔为 0 的配置不干扰）
            persisted = read_json_file(settings.usage_file)
            self.assertEqual(persisted["ask_chat_used"], 1)
            self.assertEqual(persisted["deep_research_used"], 0)

            # 模拟进程重启：新建实例从 usage.json 恢复计数
            limiter_restarted = RateLimiter(settings)
            self.assertEqual(limiter_restarted.get_status()["ask_chat_used"], 1)
            with self.assertRaises(GeminiWebMCPError) as ctx2:
                async with limiter_restarted.acquire(CallCategory.ASK_CHAT):
                    pass
            self.assertEqual(ctx2.exception.error_code, ErrorCode.LOCAL_LIMIT)

    async def test_concurrent_race_respects_daily_limit_inside_lock(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            settings = Settings(
                home_dir=Path(tmp),
                min_interval_seconds=0.0,
                daily_ask_chat_limit=1,
            )
            limiter = RateLimiter(settings)
            results: list[str] = []

            async def _caller() -> None:
                try:
                    async with limiter.acquire(CallCategory.ASK_CHAT):
                        await asyncio.sleep(0.02)
                        results.append("ok")
                except GeminiWebMCPError as exc:
                    results.append(exc.error_code.value)

            await asyncio.gather(_caller(), _caller())
            self.assertEqual(sorted(results), ["LOCAL_LIMIT", "ok"])
            self.assertEqual(limiter.get_status()["ask_chat_used"], 1)

    async def test_exception_inside_acquire_still_records_timestamp_and_releases(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            settings = Settings(
                home_dir=Path(tmp),
                min_interval_seconds=0.1,
                daily_ask_chat_limit=5,
            )
            limiter = RateLimiter(settings)

            with self.assertRaises(RuntimeError):
                async with limiter.acquire(CallCategory.ASK_CHAT):
                    raise RuntimeError("模拟上游异常")

            t_after_err = time.monotonic()
            async with limiter.acquire(CallCategory.ASK_CHAT):
                t_second_start = time.monotonic()

            self.assertGreaterEqual(t_second_start - t_after_err, 0.08)
            self.assertEqual(limiter.get_status()["ask_chat_used"], 2)

    async def test_local_date_rollover_and_redacted_last_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            current_day = ["2026-12-20"]
            settings = Settings(
                home_dir=Path(tmp),
                min_interval_seconds=0.0,
                daily_ask_chat_limit=1,
                daily_deep_research_limit=1,
            )
            redactor = SecretRedactor()
            redactor.register("secret_err_token_777")
            limiter = RateLimiter(
                settings,
                redactor=redactor,
                date_provider=lambda: current_day[0],
            )

            async with limiter.acquire(CallCategory.ASK_CHAT):
                pass
            async with limiter.acquire(CallCategory.DEEP_RESEARCH):
                pass

            limiter.record_error(
                ErrorCode.AUTH_EXPIRED,
                "登录失效 __Secure-1PSID=raw_psid_err secret_err_token_777",
            )
            status_day1 = limiter.get_status()
            self.assertEqual(status_day1["date"], "2026-12-20")
            self.assertEqual(status_day1["ask_chat_used"], 1)
            self.assertEqual(status_day1["deep_research_used"], 1)
            self.assertEqual(status_day1["ask_chat_limit"], 1)
            self.assertEqual(status_day1["deep_research_limit"], 1)
            self.assertEqual(status_day1["min_interval_seconds"], 0.0)
            self.assertEqual(status_day1["max_concurrency"], 1)
            self.assertIsNotNone(status_day1["last_error"])
            self.assertEqual(status_day1["last_error"]["code"], "AUTH_EXPIRED")
            self.assertNotIn("raw_psid_err", status_day1["last_error"]["message"])
            self.assertNotIn("secret_err_token_777", status_day1["last_error"]["message"])
            self.assertTrue(status_day1["last_error"]["at"])

            # 跨日滚动：计数清零，last_error 保留，且新一天可重新放行
            current_day[0] = "2026-12-21"
            status_day2 = limiter.get_status()
            self.assertEqual(status_day2["date"], "2026-12-21")
            self.assertEqual(status_day2["ask_chat_used"], 0)
            self.assertEqual(status_day2["deep_research_used"], 0)
            self.assertIsNotNone(status_day2["last_error"])

            async with limiter.acquire(CallCategory.ASK_CHAT):
                pass
            self.assertEqual(limiter.get_status()["ask_chat_used"], 1)
            persisted = read_json_file(settings.usage_file)
            self.assertEqual(persisted["date"], "2026-12-21")
            self.assertEqual(persisted["ask_chat_used"], 1)
            self.assertNotIn("raw_psid_err", json.dumps(persisted, ensure_ascii=False))

    async def test_corrupt_usage_json_resets_safely(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            settings = Settings(home_dir=Path(tmp), min_interval_seconds=0.0)
            settings.usage_file.write_text("{corrupt usage json", encoding="utf-8")
            with self.assertLogs("gemini_web_mcp.limiter", level="WARNING"):
                limiter = RateLimiter(settings)
            status = limiter.get_status()
            self.assertEqual(status["ask_chat_used"], 0)
            self.assertEqual(status["deep_research_used"], 0)
            self.assertIsNone(status["last_error"])


class TestImportCookiesNonAsciiFix(unittest.TestCase):
    """回归测试 scripts/import_cookies.py：非白名单 Cookie 含非 ASCII 不应误拒导入。"""

    def test_stray_non_ascii_third_party_cookie_ignored_in_header_and_json_dict(self) -> None:
        mod = _load_import_cookies_module()

        # 1) cURL / 裸 Cookie 串含非 ASCII 第三方字段
        raw_header = (
            "curl 'https://gemini.google.com/app' "
            "-b 'locale_city=上海; __Secure-1PSID=psid_ok_12345; OSID=osid_ok_67890; pref=日本語'"
        )
        fmt, cookies = mod.parse_cookies_input(raw_header)
        self.assertEqual(fmt, "curl_bash")
        names = {c["name"]: c["value"] for c in cookies}
        self.assertEqual(names, {"__Secure-1PSID": "psid_ok_12345", "OSID": "osid_ok_67890"})

        # 2) JSON 扁平字典含非 ASCII 备注字段
        raw_json = json.dumps(
            {
                "note": "专用副账号导出",
                "__Secure-1PSID": "psid_json_12345",
                "OSID": "osid_json_67890",
            },
            ensure_ascii=False,
        )
        fmt2, cookies2 = mod.parse_cookies_input(raw_json)
        self.assertEqual(fmt2, "json_dict")
        names2 = {c["name"]: c["value"] for c in cookies2}
        self.assertEqual(names2, {"__Secure-1PSID": "psid_json_12345", "OSID": "osid_json_67890"})

    def test_whitelisted_cookie_with_non_ascii_or_ellipsis_still_rejected(self) -> None:
        mod = _load_import_cookies_module()

        with self.assertRaises(ValueError):
            mod.parse_cookies_input("__Secure-1PSID=非法值; OSID=osid_ok_67890")

        with self.assertRaises(ValueError):
            mod.parse_cookies_input(
                json.dumps({"__Secure-1PSID": "非法值", "OSID": "osid_ok_67890"}, ensure_ascii=False)
            )

        with self.assertRaises(ValueError):
            mod.parse_cookies_input("__Secure-1PSID=abc…xyz; OSID=osid_ok_67890")


if __name__ == "__main__":
    unittest.main()
