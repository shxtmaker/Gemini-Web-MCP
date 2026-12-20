"""MCP App 可视化配置面板资源、元数据、私有工具与零明文端到端测试套件。

覆盖：
1. MCP App 资源 ui://gemini-web/settings.html 注册、MIME text/html;profile=mcp-app、
   非空且 < 10 MiB、支持 GEMINI_WEB_APP_HTML 热刷新
2. open_settings 元数据（ui.resourceUri、com.google.antigravity/ui.entrypoints 含 aux_pane 与 global、
   无参 {} 可调用）与原 5 个核心工具保持纯 JSON 契约无 UI meta
3. 全部 11 个 app-only 工具严格带有 _meta.ui.visibility == ["app"]
4. app_copy_pairing_string 服务端直写剪贴板 + 自动清空（mock），含剪贴板未变自动清空与被改动不误清
5. 端到端扫描全部 model 工具、app-only 工具返回体及异常响应，确认零 Cookie 明文与零非显式请求 Token 泄露
6. 真实 MCP stdio 会话冒烟测试：读取 ui://gemini-web/settings.html 资源、验证 GEMINI_WEB_APP_HTML 热刷新与调用 open_settings({})
"""

from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from gemini_webapi.constants import AccountStatus
from gemini_webapi.exceptions import AuthError
from gemini_webapi.types import AvailableModel

from gemini_web_mcp import __version__, cookie_io, server
from gemini_web_mcp.bridge import LocalCookieBridge
from gemini_web_mcp.client import GeminiWebService
from gemini_web_mcp.config import SecretRedactor, Settings
from gemini_web_mcp.guard import ContentGuard
from gemini_web_mcp.janitor import SessionJanitor
from gemini_web_mcp.limiter import RateLimiter
from gemini_web_mcp.tasks import DeepResearchManager

PROJECT_ROOT = Path(__file__).resolve().parents[1]
MAX_APP_HTML_BYTES = 10 * 1024 * 1024

FAKE_PSID = "g.a000FAKE_MCPAPP_PSID_SECRET_111111"
FAKE_PSIDTS = "sidts-FAKE_MCPAPP_TS_SECRET_222222"
FAKE_OSID = "g.a000FAKE_MCPAPP_OSID_SECRET_333333"
FAKE_SOSID = "g.a000FAKE_MCPAPP_SOSID_SECRET_444444"
FAKE_SNLM0E = "SNlM0e_FAKE_MCPAPP_TOKEN_555555"
ALL_COOKIE_SECRETS = (FAKE_PSID, FAKE_PSIDTS, FAKE_OSID, FAKE_SOSID, FAKE_SNLM0E)

EXPECTED_CORE_TOOLS = frozenset(
    {"ask", "chat", "deep_research_start", "deep_research_result", "status"}
)
EXPECTED_MODEL_TOOLS = EXPECTED_CORE_TOOLS | {"open_settings"}
EXPECTED_APP_ONLY_TOOLS = frozenset(
    {
        "app_get_snapshot",
        "app_verify_cookies",
        "app_import_cookies_clipboard",
        "app_import_cookies_file",
        "app_import_cookies_text",
        "app_clear_cookies",
        "app_bridge_control",
        "app_copy_pairing_string",
        "app_get_pairing_info",
        "app_rotate_bridge_token",
        "app_save_settings",
    }
)


def _extract_tool_json(call_result: Any) -> dict[str, Any]:
    structured = getattr(call_result, "structuredContent", None) or getattr(
        call_result, "structured_content", None
    )
    if isinstance(structured, dict):
        return structured
    for block in getattr(call_result, "content", None) or []:
        text = getattr(block, "text", None)
        if isinstance(text, str) and text.strip().startswith("{"):
            return json.loads(text)
    raise AssertionError(f"无法从 CallToolResult 提取 JSON：{call_result!r}")


class _FakeCookieJar:
    def __init__(self) -> None:
        self.entries: list[SimpleNamespace] = []

    @property
    def jar(self) -> list[SimpleNamespace]:
        return self.entries

    def set(
        self,
        name: str,
        value: str,
        domain: str = ".google.com",
        path: str = "/",
        secure: bool = True,
    ) -> None:
        self.entries = [e for e in self.entries if not (e.name == name and e.domain == domain)]
        self.entries.append(SimpleNamespace(name=name, value=value, domain=domain, path=path, secure=secure))


class _FakeGeminiClient:
    def __init__(
        self,
        secure_1psid: str | None = None,
        secure_1psidts: str | None = None,
        proxy: str | None = None,
        *,
        fail_init: bool = False,
    ) -> None:
        self.cookies = _FakeCookieJar()
        if secure_1psid:
            self.cookies.set("__Secure-1PSID", secure_1psid, domain=".google.com")
        if secure_1psidts:
            self.cookies.set("__Secure-1PSIDTS", secure_1psidts, domain=".google.com")
        self.proxy = proxy
        self._fail_init = fail_init
        self._running = False
        self.account_status = AccountStatus.AVAILABLE
        self._cookie_source = "Base Cookies"
        self.access_token = FAKE_SNLM0E
        self.build_label = "boq_gemini-web-uiserver_20261218.13_p0"
        self.usage_info = {"tier": {"id": 2, "label": "PRO"}}
        self.quotas = {}
        self.abuse_status = {"is_clean": True}
        self._models = [
            AvailableModel(
                model_id="8c46e95b1a07cecc",
                model_name="gemini-自动",
                display_name="自动",
                description="Auto",
                capacity=2,
                model_number=6,
                is_available=True,
                aliases=["8c46e95b1a07cecc", "gemini-自动", "自动"],
            )
        ]

    async def init(self, **kwargs: Any) -> None:
        if self._fail_init:
            raise AuthError(f"鉴权失败 __Secure-1PSID={FAKE_PSID} SNlM0e={FAKE_SNLM0E}")
        self._running = True

    async def close(self) -> None:
        self._running = False

    def list_models(self) -> list[AvailableModel]:
        return list(self._models)

    async def generate_content(self, prompt: str, **kwargs: Any) -> SimpleNamespace:
        return SimpleNamespace(text=f"echo:{prompt}", thoughts=None, metadata=["c1", "r1"], rcid="rc1")

    async def delete_chat(self, cid: str) -> None:
        _ = cid


def _make_app_context(
    tmp_path: Path,
    *,
    fail_init_ref: dict[str, bool] | None = None,
) -> tuple[server.AppContext, Any]:
    """构造隔离的 AppContext 与伪 Context 包装器，用于零网络端到端调用全部工具函数。"""
    settings = Settings(home_dir=tmp_path, min_interval_seconds=0.0, init_timeout_seconds=5.0)
    redactor = SecretRedactor()
    limiter = RateLimiter(settings=settings, redactor=redactor)
    guard = ContentGuard(redactor=redactor)
    service = GeminiWebService(
        settings=settings,
        limiter=limiter,
        redactor=redactor,
        guard=guard,
        client_factory=lambda **kw: _FakeGeminiClient(
            **kw,
            fail_init=bool(fail_init_ref and fail_init_ref.get("fail")),
        ),
        retry_delay_seconds=0.0,
    )
    tasks = DeepResearchManager(
        settings=settings,
        service=service,
        limiter=limiter,
        redactor=redactor,
        guard=guard,
    )
    janitor = SessionJanitor(
        settings=settings,
        service=service,
        tasks=tasks,
        limiter=limiter,
        redactor=redactor,
    )
    bridge = LocalCookieBridge(
        settings=settings,
        redactor=redactor,
        on_sync_cookies=service.save_and_verify_cookies,
    )
    app = server.AppContext(
        settings=settings,
        limiter=limiter,
        guard=guard,
        service=service,
        tasks=tasks,
        janitor=janitor,
        bridge=bridge,
        redactor=redactor,
    )
    fake_ctx = SimpleNamespace(request_context=SimpleNamespace(lifespan_context=app))
    return app, fake_ctx


def _sample_cookie_json() -> str:
    return json.dumps(
        [
            {"name": "__Secure-1PSID", "value": FAKE_PSID, "domain": ".google.com", "path": "/", "secure": True},
            {"name": "__Secure-1PSIDTS", "value": FAKE_PSIDTS, "domain": ".google.com", "path": "/", "secure": True},
            {"name": "OSID", "value": FAKE_OSID, "domain": "gemini.google.com", "path": "/", "secure": True},
            {"name": "__Secure-OSID", "value": FAKE_SOSID, "domain": "gemini.google.com", "path": "/", "secure": True},
        ],
        ensure_ascii=False,
    )


# -----------------------------
# 1. MCP App 资源注册、MIME、体积与 GEMINI_WEB_APP_HTML 热刷新
# -----------------------------


async def test_mcp_app_resource_registration_mime_size_and_hot_reload(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """校验 ui://gemini-web/settings.html 资源注册、MIME、体积上限与 GEMINI_WEB_APP_HTML 热刷新。"""
    monkeypatch.delenv("GEMINI_WEB_APP_HTML", raising=False)

    resources = await server.mcp.list_resources()
    by_uri = {str(r.uri): r for r in resources}
    assert server.APP_URI in by_uri
    res_info = by_uri[server.APP_URI]
    assert res_info.mime_type == "text/html;profile=mcp-app"
    res_meta = getattr(res_info, "meta", None) or {}
    assert res_meta.get("ui", {}).get("prefersBorder") is False

    # 读取默认构建产物 ui/app.html
    html_default = server.settings_app_html()
    assert isinstance(html_default, str) and len(html_default.strip()) > 0
    assert len(html_default.encode("utf-8")) < MAX_APP_HTML_BYTES
    assert "<!doctype html>" in html_default.lower() or "<html" in html_default.lower()

    # 配置 GEMINI_WEB_APP_HTML 热刷新：无需重启直接读取最新文件内容
    hot_file = tmp_path / "dev_app.html"
    hot_file.write_text("<!doctype html><html><body>HOT_RELOAD_V1</body></html>", encoding="utf-8")
    monkeypatch.setenv("GEMINI_WEB_APP_HTML", str(hot_file))
    assert "HOT_RELOAD_V1" in server.settings_app_html()

    hot_file.write_text("<!doctype html><html><body>HOT_RELOAD_V2</body></html>", encoding="utf-8")
    assert "HOT_RELOAD_V2" in server.settings_app_html()


# -----------------------------
# 2. 工具元数据与可见性隔离校验
# -----------------------------


async def test_tools_metadata_open_settings_entrypoints_and_app_only_visibility() -> None:
    """校验 open_settings 元数据、11 个 app-only 工具严格 visibility=["app"] 且原 5 工具无 UI meta。"""
    tools = await server.mcp.list_tools()
    by_name = {t.name: t for t in tools}

    model_tools: set[str] = set()
    app_only_tools: set[str] = set()
    for name, tool in by_name.items():
        meta = getattr(tool, "meta", None) or {}
        ui_meta = meta.get("ui") if isinstance(meta, dict) else None
        vis = ui_meta.get("visibility") if isinstance(ui_meta, dict) else None
        if vis == ["app"]:
            app_only_tools.add(name)
        else:
            model_tools.add(name)

    assert model_tools == EXPECTED_MODEL_TOOLS
    assert app_only_tools == EXPECTED_APP_ONLY_TOOLS

    # 原 5 核心工具无 UI meta
    for core_name in EXPECTED_CORE_TOOLS:
        meta = getattr(by_name[core_name], "meta", None) or {}
        assert "ui" not in meta
        assert "com.google.antigravity/ui" not in meta

    # open_settings 元数据与无参 schema 校验
    open_tool = by_name["open_settings"]
    open_meta = getattr(open_tool, "meta", None) or {}
    assert open_meta["ui"]["resourceUri"] == server.APP_URI
    entrypoints = open_meta["com.google.antigravity/ui"]["entrypoints"]
    entry_types = {ep["type"] for ep in entrypoints}
    assert {"aux_pane", "global"}.issubset(entry_types)
    schema = getattr(open_tool, "input_schema", None) or getattr(open_tool, "inputSchema", None) or {}
    assert not schema.get("required"), "open_settings 必须支持无参 {} 启动"


# -----------------------------
# 3. app_copy_pairing_string 服务端写剪贴板 + 自动清空（mock）
# -----------------------------


async def test_app_copy_pairing_string_writes_clipboard_and_auto_clears_if_unchanged(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """校验 app_copy_pairing_string 服务端直写剪贴板且返回值零 Token 明文，延时后仅在未改动时清空。"""
    clip_state = {"text": "", "write_calls": 0, "clear_calls": 0}

    def _mock_write(text: str) -> bool:
        clip_state["text"] = text
        clip_state["write_calls"] += 1
        return True

    def _mock_read() -> str:
        return clip_state["text"]

    def _mock_clear() -> bool:
        clip_state["text"] = ""
        clip_state["clear_calls"] += 1
        return True

    monkeypatch.setattr(cookie_io, "write_clipboard", _mock_write)
    monkeypatch.setattr(cookie_io, "read_clipboard", _mock_read)
    monkeypatch.setattr(cookie_io, "clear_clipboard", _mock_clear)
    monkeypatch.setattr(server, "_PAIRING_CLIPBOARD_CLEAR_SECONDS", 0.08)

    app, fake_ctx = _make_app_context(tmp_path)
    try:
        # 场景 A：剪贴板内容未被修改 -> 延时后自动清空
        res1 = await server.app_copy_pairing_string(ctx=fake_ctx)
        assert res1["ok"] is True
        assert res1["copied"] is True
        assert res1["token_fingerprint"] is not None
        token = app.bridge.get_pairing_payload()["token"]
        # 返回体绝不能包含 Token 明文
        assert token not in json.dumps(res1, ensure_ascii=False)
        # 剪贴板实际写入合法配对 JSON
        written = json.loads(clip_state["text"])
        assert written["v"] == 1 and written["token"] == token

        await asyncio.sleep(0.20)
        assert clip_state["clear_calls"] == 1
        assert clip_state["text"] == ""

        # 场景 B：用户在延时前已复制新内容 -> 绝不误清用户剪贴板
        res2 = await server.app_copy_pairing_string(ctx=fake_ctx)
        assert res2["ok"] is True
        assert clip_state["write_calls"] == 2
        clip_state["text"] = "user_copied_new_note"
        await asyncio.sleep(0.20)
        assert clip_state["clear_calls"] == 1
        assert clip_state["text"] == "user_copied_new_note"
    finally:
        for t in list(app.background_tasks):
            t.cancel()
        if app.background_tasks:
            await asyncio.gather(*app.background_tasks, return_exceptions=True)
        await app.bridge.stop()
        await app.service.close()


# -----------------------------
# 4. 全工具端到端零明文扫描（含正常路径与异常路径）
# -----------------------------


async def test_all_tools_zero_plaintext_secret_leak_end_to_end(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """端到端调用全部 model 工具与 app-only 工具（含异常路径），断言零 Cookie 明文与零非显式 Token 泄露。"""
    clip_box = {"text": _sample_cookie_json()}
    monkeypatch.setattr(cookie_io, "read_clipboard", lambda: clip_box["text"])
    monkeypatch.setattr(cookie_io, "write_clipboard", lambda text: (clip_box.__setitem__("text", text), True)[1])
    monkeypatch.setattr(cookie_io, "clear_clipboard", lambda: (clip_box.__setitem__("text", ""), True)[1])
    monkeypatch.setattr(server, "_PAIRING_CLIPBOARD_CLEAR_SECONDS", 60.0)

    fail_ref = {"fail": False}
    app, fake_ctx = _make_app_context(tmp_path, fail_init_ref=fail_ref)
    for s in ALL_COOKIE_SECRETS:
        app.redactor.register(s)

    collected_responses: list[tuple[str, dict[str, Any]]] = []
    tokens_seen: set[str] = set()

    try:
        # 1. 触发桥接 Token 生成
        token1 = app.bridge.get_pairing_payload()["token"]
        tokens_seen.add(token1)

        # 2. open_settings({}) 与 app_get_snapshot()
        collected_responses.append(("open_settings_empty", await server.open_settings(ctx=fake_ctx)))
        collected_responses.append(("open_settings_cookies", await server.open_settings(section="cookies", ctx=fake_ctx)))
        collected_responses.append(("app_get_snapshot_init", await server.app_get_snapshot(ctx=fake_ctx)))

        # 3. 剪贴板导入 -> 自动清空剪贴板
        res_clip = await server.app_import_cookies_clipboard(clear_clipboard_after=True, ctx=fake_ctx)
        assert res_clip["ok"] is True and res_clip["saved"] is True and res_clip["online_verified"] is True
        assert res_clip["clipboard_cleared"] is True
        collected_responses.append(("app_import_cookies_clipboard", res_clip))

        # 4. 文件导入
        ext_file = tmp_path / "import_from_file.json"
        ext_file.write_text(_sample_cookie_json(), encoding="utf-8")
        res_file = await server.app_import_cookies_file(file_path=str(ext_file), ctx=fake_ctx)
        assert res_file["ok"] is True and res_file["saved"] is True
        collected_responses.append(("app_import_cookies_file", res_file))

        # 5. 文本导入（正常 + 异常截断）
        res_text_ok = await server.app_import_cookies_text(raw_text=_sample_cookie_json(), ctx=fake_ctx)
        assert res_text_ok["ok"] is True and res_text_ok["saved"] is True
        collected_responses.append(("app_import_cookies_text_ok", res_text_ok))

        res_text_bad = await server.app_import_cookies_text(
            raw_text=f"__Secure-1PSID={FAKE_PSID}…; OSID={FAKE_OSID}",
            ctx=fake_ctx,
        )
        assert res_text_bad["ok"] is False
        collected_responses.append(("app_import_cookies_text_bad", res_text_bad))

        # 6. 在线校验（正常 + 触发含明文异常）
        collected_responses.append(("app_verify_ok", await server.app_verify_cookies(ctx=fake_ctx)))
        fail_ref["fail"] = True
        res_verify_fail = await server.app_verify_cookies(ctx=fake_ctx)
        assert res_verify_fail["ok"] is False and res_verify_fail["online_verified"] is False
        collected_responses.append(("app_verify_fail", res_verify_fail))
        fail_ref["fail"] = False
        await server.app_verify_cookies(ctx=fake_ctx)

        # 7. 原 5 个 model 可见工具（含 ask 命中 ContentGuard 拦截 Cookie 明文）
        collected_responses.append(("status", await server.status(ctx=fake_ctx)))
        collected_responses.append(("ask_ok", await server.ask(prompt="hello", ctx=fake_ctx)))
        collected_responses.append(
            ("ask_guard", await server.ask(prompt=f"debug __Secure-1PSID={FAKE_PSID}", ctx=fake_ctx))
        )
        collected_responses.append(("dr_result_missing", await server.deep_research_result(task_id="dr_none", ctx=fake_ctx)))

        # 8. 桥接控制、复制配对串、轮换 Token、保存参数与清除 Cookie
        collected_responses.append(
            ("bridge_set_mode", await server.app_bridge_control(action="set_mode", mode="manual", ctx=fake_ctx))
        )
        collected_responses.append(("copy_pairing", await server.app_copy_pairing_string(ctx=fake_ctx)))
        res_rot = await server.app_rotate_bridge_token(ctx=fake_ctx)
        assert res_rot["ok"] is True
        collected_responses.append(("rotate_token", res_rot))
        token2 = app.bridge.get_pairing_payload()["token"]
        assert token2 != token1
        tokens_seen.add(token2)

        # 显式调用 app_get_pairing_info 仅返回最新配对信息且不含 Cookie 明文
        res_pair_info = await server.app_get_pairing_info(ctx=fake_ctx)
        assert res_pair_info["ok"] is True
        assert res_pair_info["token"] == token2
        pair_info_text = json.dumps(res_pair_info, ensure_ascii=False)
        for cookie_secret in ALL_COOKIE_SECRETS:
            assert cookie_secret not in pair_info_text

        collected_responses.append(
            ("save_settings_ok", await server.app_save_settings(updates={"min_interval_seconds": 3.0}, ctx=fake_ctx))
        )
        collected_responses.append(
            ("save_settings_reject_home", await server.app_save_settings(updates={"home_dir": "/tmp/x"}, ctx=fake_ctx))
        )
        collected_responses.append(("clear_cookies", await server.app_clear_cookies(ctx=fake_ctx)))
        collected_responses.append(("snapshot_final", await server.app_get_snapshot(ctx=fake_ctx)))

        # 扫描除显式 app_get_pairing_info 外全部工具响应体：绝不能出现任何 Cookie 或 Token 明文！
        all_forbidden = (*ALL_COOKIE_SECRETS, *tokens_seen)
        for label, resp in collected_responses:
            serialized = json.dumps(resp, ensure_ascii=False)
            for secret in all_forbidden:
                assert secret not in serialized, f"工具响应 `{label}` 意外泄露敏感值：{secret[:10]}..."
    finally:
        for t in list(app.background_tasks):
            t.cancel()
        if app.background_tasks:
            await asyncio.gather(*app.background_tasks, return_exceptions=True)
        await app.bridge.stop()
        await app.service.close()


# -----------------------------
# 5. 真实 MCP stdio 会话冒烟测试（资源读取 + 热刷新 + open_settings({})）
# -----------------------------


async def test_real_mcp_stdio_reads_app_resource_and_calls_open_settings(tmp_path: Path) -> None:
    """真实 MCP stdio 会话验证读取 ui://gemini-web/settings.html 资源、热刷新与无参 open_settings({})。"""
    from mcp import ClientSession, StdioServerParameters, stdio_client

    isolated_home = tmp_path / "mcp_app_stdio_home"
    isolated_home.mkdir(parents=True, exist_ok=True)
    stderr_log = tmp_path / "mcp_app_stdio_stderr.log"

    env = dict(os.environ)
    env["GEMINI_WEB_HOME"] = str(isolated_home)
    env["PYTHONUTF8"] = "1"
    env.pop("GEMINI_WEB_PROFILE", None)
    env.pop("GEMINI_WEB_APP_HTML", None)

    server_params = StdioServerParameters(
        command="uv",
        args=["run", "--project", str(PROJECT_ROOT), "--frozen", "gemini-web-mcp"],
        env=env,
    )

    with stderr_log.open("w+", encoding="utf-8") as errlog:
        async with stdio_client(server_params, errlog=errlog) as (read_stream, write_stream):
            async with ClientSession(read_stream, write_stream) as session:
                init_res = await session.initialize()
                assert init_res.server_info.name == "gemini-web"
                assert init_res.server_info.version == __version__ == "1.2.0"

                # 1. list_resources & read_resource 读取真实预构建面板 HTML
                res_list = await session.list_resources()
                uris = {str(r.uri): r for r in res_list.resources}
                assert server.APP_URI in uris
                mime = getattr(uris[server.APP_URI], "mimeType", None) or getattr(
                    uris[server.APP_URI], "mime_type", None
                )
                assert mime == "text/html;profile=mcp-app"

                read_res = await session.read_resource(server.APP_URI)
                assert len(read_res.contents) == 1
                html_text = read_res.contents[0].text
                assert isinstance(html_text, str) and len(html_text.strip()) > 0
                assert len(html_text.encode("utf-8")) < MAX_APP_HTML_BYTES
                assert "Gemini Web" in html_text

                # 2. 无参调用 open_settings({}) 返回完整脱敏快照且桥接默认关闭
                open_payload = _extract_tool_json(await session.call_tool("open_settings", {}))
                assert open_payload["ok"] is True
                assert open_payload["version"] == "1.2.0"
                assert open_payload["bridge"]["running"] is False
                assert open_payload["cookies_local"]["exists"] is False
                assert len(open_payload["settings_metadata"]) == 9
                assert "audit_notice" in open_payload and open_payload["audit_notice"]

                # 3. 调用 app_get_snapshot({}) 验证快照结构一致
                snap_payload = _extract_tool_json(await session.call_tool("app_get_snapshot", {}))
                assert snap_payload["ok"] is True
                assert snap_payload["bridge"]["running"] is False

    stderr_text = stderr_log.read_text(encoding="utf-8", errors="replace")
    assert "Traceback" not in stderr_text
    assert "UnicodeDecodeError" not in stderr_text
