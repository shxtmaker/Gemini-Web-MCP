"""阶段 2 Deep Research 两段式异步任务与跨重启报告落盘测试套件。

覆盖：
1. RateLimiter.acquire_serial() 串行与冷却保护且不扣减每日计数
2. DeepResearchManager.start() 持久化 tasks.json、共享 dr_chat 保持模型一致、中文模型映射与禁止降级
3. 每日软上限 (LOCAL_LIMIT)、guard_hook 拦截 (BLOCKED_BY_GUARD)、仅计划生成允许重试 1 次而启动绝不重试
4. 跨进程/跨重启取回验收：实例 1 启动后关闭 → 实例 2 仅凭 tasks.json 轮询（不扣次数）→
   完整 Markdown 报告原子落盘 reports/<task_id>.md（UTF-8 无 BOM）且返回体仅含精简摘要 → 二次查询零网络直返缓存
5. 未知 task_id 返回 not_found、status 暴露任务统计、janitor 7 天过期筛选与标记钩子
6. 真实 MCP stdio 子进程集成测试（验证全部 5 个工具、dr_missing 返回 not_found、PYTHONUTF8=1 零 stdout 污染）
"""

from __future__ import annotations

import asyncio
import json
import os
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from gemini_webapi.constants import AccountStatus
from gemini_webapi.types import AvailableModel, Citation, DeepResearchDocument, DeepResearchPlan

from gemini_web_mcp.client import GeminiWebService
from gemini_web_mcp.config import ErrorCode, GeminiWebMCPError, SecretRedactor, Settings
from gemini_web_mcp.limiter import CallCategory, RateLimiter
from gemini_web_mcp.tasks import DeepResearchManager

FAKE_PSID = "g.a000FAKE_PHASE2_PSID_SECRET_111111"
FAKE_PSIDTS = "sidts-FAKE_PHASE2_TS_SECRET_222222"
FAKE_OSID = "g.a000FAKE_PHASE2_OSID_SECRET_333333"
FAKE_SNLM0E = "SNlM0e_FAKE_PHASE2_TOKEN_444444"


def _make_zh_models(*, include_pro: bool = True) -> list[AvailableModel]:
    models = [
        AvailableModel(
            model_id="8c46e95b1a07cecc",
            model_name="gemini-自动",
            display_name="自动",
            description="Auto",
            capacity=2,
            model_number=6,
            is_available=True,
            aliases=["8c46e95b1a07cecc", "gemini-自动", "自动"],
        ),
        AvailableModel(
            model_id="56fdd199312815e2",
            model_name="gemini-氦",
            display_name="日常帮助",
            description="Flash",
            capacity=2,
            model_number=1,
            is_available=True,
            aliases=["56fdd199312815e2", "gemini-日常帮助", "gemini-氦", "日常帮助", "氦"],
        ),
    ]
    if include_pro:
        models.append(
            AvailableModel(
                model_id="e6fa609c3fa255c0",
                model_name="gemini-neon",
                display_name="更深入的分析",
                description="Pro",
                capacity=2,
                model_number=3,
                is_available=True,
                aliases=["e6fa609c3fa255c0", "gemini-neon", "neon", "更深入的分析"],
            )
        )
    return models


class FakeCookieJar:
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


@dataclass
class FakeDRChatSession:
    model: Any = None
    cid: str = ""


class FakeDRClient:
    """支持 Deep Research 全流程的可控测试桩。"""

    def __init__(self, secure_1psid: str | None = None, secure_1psidts: str | None = None, **kwargs: Any) -> None:
        self.cookies = FakeCookieJar()
        if secure_1psid:
            self.cookies.set("__Secure-1PSID", secure_1psid, domain=".google.com")
        if secure_1psidts:
            self.cookies.set("__Secure-1PSIDTS", secure_1psidts, domain=".google.com")
        self._running = True
        self.account_status = AccountStatus.AVAILABLE
        self._cookie_source = "Base Cookies"
        self.access_token = FAKE_SNLM0E
        self.build_label = "boq_gemini-web-uiserver_20261218.13_p0"
        self.usage_info: dict[str, Any] = {"tier": {"id": 2, "label": "PRO"}}
        self.quotas: dict[str, Any] = {}
        self.abuse_status: dict[str, Any] = {"is_clean": True}
        self._models: list[AvailableModel] = _make_zh_models()

        self.plan_calls: list[dict[str, Any]] = []
        self.start_calls: list[dict[str, Any]] = []
        self.fetch_calls: list[dict[str, Any]] = []
        self.plan_side_effects: list[Any] = []
        self.start_side_effects: list[Any] = []
        self.fetch_side_effects: list[Any] = []
        self.closed = False

    async def init(self, **kwargs: Any) -> None:
        self._running = True

    async def close(self) -> None:
        self._running = False
        self.closed = True

    def list_models(self) -> list[AvailableModel]:
        return list(self._models)

    def start_chat(self, *, model: Any = None, **kwargs: Any) -> FakeDRChatSession:
        return FakeDRChatSession(model=model)

    async def create_deep_research_plan(
        self,
        prompt: str,
        chat: Any = None,
        model: Any = None,
    ) -> DeepResearchPlan:
        self.plan_calls.append({"prompt": prompt, "chat": chat, "model": model})
        if self.plan_side_effects:
            nxt = self.plan_side_effects.pop(0)
            if isinstance(nxt, Exception):
                raise nxt
            return nxt
        cid = f"c_dr_{len(self.plan_calls)}"
        if chat is not None:
            chat.cid = cid
        return DeepResearchPlan(
            title=f"研究计划：{prompt[:20]}",
            steps=["步骤 1：检索", "步骤 2：对比", "步骤 3：总结"],
            eta_text="约需几分钟",
            confirm_prompt="开始研究",
            cid=cid,
        )

    async def start_deep_research(
        self,
        plan: DeepResearchPlan,
        chat: Any = None,
        confirm_prompt: str | None = None,
    ) -> Any:
        self.start_calls.append({"plan": plan, "chat": chat, "confirm_prompt": confirm_prompt})
        if self.start_side_effects:
            nxt = self.start_side_effects.pop(0)
            if isinstance(nxt, Exception):
                raise nxt
            return nxt
        return SimpleNamespace(text="研究已启动")

    async def fetch_latest_chat_response(
        self,
        cid: str,
        limit: int = 10,
        match: Any = None,
    ) -> Any:
        self.fetch_calls.append({"cid": cid, "limit": limit, "match": match})
        if self.fetch_side_effects:
            nxt = self.fetch_side_effects.pop(0)
            if isinstance(nxt, Exception):
                raise nxt
            return nxt
        return None


def _write_fake_cookies(home_dir: Path) -> Path:
    home_dir.mkdir(parents=True, exist_ok=True)
    cf = home_dir / "cookies.json"
    cf.write_text(
        json.dumps(
            [
                {"name": "__Secure-1PSID", "value": FAKE_PSID, "domain": ".google.com", "path": "/", "secure": True},
                {"name": "__Secure-1PSIDTS", "value": FAKE_PSIDTS, "domain": ".google.com", "path": "/", "secure": True},
                {"name": "OSID", "value": FAKE_OSID, "domain": "gemini.google.com", "path": "/", "secure": True},
            ]
        ),
        encoding="utf-8",
    )
    return cf


def _build_stack(
    home_dir: Path,
    fake_client: FakeDRClient,
    *,
    dr_limit: int = 5,
    min_interval: float = 0.0,
    guard_hook: Any = None,
) -> tuple[DeepResearchManager, GeminiWebService, RateLimiter, Settings]:
    _write_fake_cookies(home_dir)
    settings = Settings(
        home_dir=home_dir,
        daily_deep_research_limit=dr_limit,
        min_interval_seconds=min_interval,
        init_timeout_seconds=5.0,
    )
    redactor = SecretRedactor()
    limiter = RateLimiter(settings=settings, redactor=redactor)
    service = GeminiWebService(
        settings=settings,
        limiter=limiter,
        redactor=redactor,
        client_factory=lambda **kw: fake_client,
        retry_delay_seconds=0.0,
    )
    manager = DeepResearchManager(
        settings=settings,
        service=service,
        limiter=limiter,
        redactor=redactor,
        guard_hook=guard_hook,
    )
    return manager, service, limiter, settings


# -----------------------------
# 1. acquire_serial 限流测试
# -----------------------------


async def test_acquire_serial_enforces_concurrency_and_cooldown_without_charging_quota(tmp_path: Path) -> None:
    """acquire_serial 强制并发 1 与冷却间隔，但绝不增加 ask_chat_used / deep_research_used。"""
    settings = Settings(home_dir=tmp_path, min_interval_seconds=0.05)
    limiter = RateLimiter(settings=settings)

    active = 0
    max_active = 0
    timestamps: list[float] = []

    async def _worker() -> None:
        nonlocal active, max_active
        async with limiter.acquire_serial():
            active += 1
            max_active = max(max_active, active)
            timestamps.append(time.monotonic())
            await asyncio.sleep(0.02)
            active -= 1

    await asyncio.gather(_worker(), _worker())
    assert max_active == 1
    assert len(timestamps) == 2
    assert (timestamps[1] - timestamps[0]) >= 0.05
    st = limiter.get_status()
    assert st["ask_chat_used"] == 0
    assert st["deep_research_used"] == 0


# -----------------------------
# 2. start() 持久化、共享会话、限流与重试策略
# -----------------------------


async def test_deep_research_start_persists_task_and_shares_chat_model(tmp_path: Path) -> None:
    """验证 start() 持久化 tasks.json、共享 dr_chat 保持模型一致且映射中文 pro 档。"""
    fake = FakeDRClient()
    manager, _, limiter, settings = _build_stack(tmp_path, fake)

    res = await manager.start("2026 Python 包管理工具对比", model="pro")
    assert res["ok"] is True
    assert res["status"] == "running"
    assert res["task_id"].startswith("dr_")
    assert res["step_count"] == 3
    assert "pro" in res["model"]

    # 验证计划与启动复用同一个 dr_chat，且携带中文 Pro 模型 ID
    assert len(fake.plan_calls) == 1 and len(fake.start_calls) == 1
    assert fake.plan_calls[0]["chat"] is fake.start_calls[0]["chat"]
    assert fake.plan_calls[0]["chat"].model.model_id == "e6fa609c3fa255c0"
    assert fake.plan_calls[0]["model"].model_id == "e6fa609c3fa255c0"

    # 验证 tasks.json 完整落盘
    stored = json.loads(settings.tasks_file.read_text(encoding="utf-8"))
    rec = stored["tasks"][res["task_id"]]
    assert rec["cid"] == "c_dr_1"
    assert rec["status"] == "running"
    assert rec["topic"] == "2026 Python 包管理工具对比"
    assert rec["step_count"] == 3
    assert rec["report_path"] is None
    assert limiter.get_status()["deep_research_used"] == 1


async def test_deep_research_start_daily_limit_no_downgrade_and_guard_hook(tmp_path: Path) -> None:
    """验证每日软上限 LOCAL_LIMIT、缺 Pro 不降级、以及 guard_hook 拦截均不白扣配额。"""
    # 场景 A：guard_hook 拦截
    def _deny_secret(text: str, files: list[str] | None) -> None:
        if "PRIVATE_KEY" in text:
            raise GeminiWebMCPError(ErrorCode.BLOCKED_BY_GUARD, "检测到敏感凭据，已拦截。")

    fake = FakeDRClient()
    manager, _, limiter, _ = _build_stack(tmp_path / "g", fake, dr_limit=1, guard_hook=_deny_secret)
    with pytest.raises(GeminiWebMCPError) as e_guard:
        await manager.start("请帮我查 PRIVATE_KEY")
    assert e_guard.value.error_code == ErrorCode.BLOCKED_BY_GUARD
    assert limiter.get_status()["deep_research_used"] == 0

    # 场景 B：缺 Pro 时绝不降级
    fake_no_pro = FakeDRClient()
    fake_no_pro._models = _make_zh_models(include_pro=False)
    mgr_no_pro, _, lim_no_pro, _ = _build_stack(tmp_path / "np", fake_no_pro)
    with pytest.raises(GeminiWebMCPError) as e_np:
        await mgr_no_pro.start("研究主题", model="pro")
    assert e_np.value.error_code == ErrorCode.UPSTREAM_CHANGED
    assert lim_no_pro.get_status()["deep_research_used"] == 0

    # 场景 C：超每日软上限立即报 LOCAL_LIMIT 且不触碰网络
    r1 = await manager.start("合法主题 1")
    assert r1["ok"] is True
    with pytest.raises(GeminiWebMCPError) as e_lim:
        await manager.start("合法主题 2")
    assert e_lim.value.error_code == ErrorCode.LOCAL_LIMIT
    assert len(fake.plan_calls) == 1


async def test_deep_research_plan_retries_once_but_start_never_retries(tmp_path: Path) -> None:
    """create_deep_research_plan 允许瞬时网络抖动重试 1 次；start_deep_research 绝不重试避免重复发起。"""
    fake = FakeDRClient()
    fake.plan_side_effects = [
        ConnectionResetError("transient plan jitter"),
        DeepResearchPlan(title="恢复后的计划", steps=["s1"], cid="c_dr_retry"),
    ]
    fake.start_side_effects = [
        ConnectionResetError("transient start error - must NOT retry"),
    ]
    manager, _, _, _ = _build_stack(tmp_path, fake)

    with pytest.raises(GeminiWebMCPError) as exc_info:
        await manager.start("测试重试策略")

    assert exc_info.value.error_code == ErrorCode.TIMEOUT
    assert len(fake.plan_calls) == 2
    assert len(fake.start_calls) == 1


async def test_deep_research_missing_cid_raises_upstream_changed(tmp_path: Path) -> None:
    """若计划与会话均未返回有效 cid，必须报 UPSTREAM_CHANGED。"""
    fake = FakeDRClient()
    fake.plan_side_effects = [DeepResearchPlan(title="无 CID 计划", steps=["s1"], cid=None)]
    manager, _, _, _ = _build_stack(tmp_path, fake)

    with pytest.raises(GeminiWebMCPError) as exc_info:
        await manager.start("测试缺失 cid")
    assert exc_info.value.error_code == ErrorCode.UPSTREAM_CHANGED


# -----------------------------
# 3. 跨重启取回、报告原子落盘、精简摘要与缓存命中
# -----------------------------


async def test_deep_research_cross_restart_recovery_report_persistence_and_cache_hit(tmp_path: Path) -> None:
    """核心验收：实例 1 启动后关闭 → 新实例 2 跨重启读取 tasks.json 轮询并原子落盘完整 Markdown 报告。"""
    # 实例 1：发起 Deep Research 并关闭销毁
    fake1 = FakeDRClient()
    mgr1, svc1, lim1, _ = _build_stack(tmp_path, fake1)
    started = await mgr1.start("uv 与 Poetry 依赖锁定机制对比", model="pro")
    task_id = started["task_id"]
    assert lim1.get_status()["deep_research_used"] == 1
    await svc1.close()
    del mgr1, svc1, lim1

    # 实例 2：模拟 Antigravity 重启后的全新进程实例，仅通过磁盘上的 tasks.json 恢复追踪
    fake2 = FakeDRClient()
    long_body = ("# 深度对比正文\n\n" + "这是一段非常详尽的技术分析内容。" * 260).strip()
    assert len(long_body) > 3000
    sources = [
        Citation(id=1, title="uv Docs", url="https://docs.astral.sh/uv/"),
        Citation(id=2, title="Poetry Docs", url="https://python-poetry.org/docs/"),
    ]
    ready_doc = DeepResearchDocument(
        id="doc_123",
        title="2026 年 uv 与 Poetry 深度对比",
        content=long_body,
        sources=sources,
    )
    not_ready_doc = DeepResearchDocument(id="doc_123", title="", content="", sources=[])
    fake2.fetch_side_effects = [
        SimpleNamespace(deep_research_document=not_ready_doc),  # 第 1 次轮询：仍在生成
        SimpleNamespace(deep_research_document=ready_doc),  # 第 2 次轮询：报告就绪
    ]

    mgr2, _, lim2, settings2 = _build_stack(tmp_path, fake2)

    # 第 1 次查询：返回 running，且不增加 deep_research_used 计数
    r_running = await mgr2.get_result(task_id)
    assert r_running["ok"] is True
    assert r_running["status"] == "running"
    assert r_running["task_id"] == task_id
    assert isinstance(r_running["elapsed_seconds"], float)
    assert lim2.get_status()["deep_research_used"] == 1
    assert len(fake2.fetch_calls) == 1
    assert fake2.fetch_calls[0]["cid"] == "c_dr_1"

    # 第 2 次查询：报告就绪，落盘 reports/<task_id>.md，且 MCP 返回仅含精简摘要
    r_done = await mgr2.get_result(task_id)
    assert r_done["ok"] is True
    assert r_done["status"] == "completed"
    assert r_done["source_count"] == 2
    report_path = Path(r_done["report_path"])
    assert report_path == settings2.reports_dir / f"{task_id}.md"
    assert report_path.is_file()

    # 校验落盘报告为 UTF-8 无 BOM 且含完整正文与 Sources
    raw_bytes = report_path.read_bytes()
    assert not raw_bytes.startswith(b"\xef\xbb\xbf")
    report_text = raw_bytes.decode("utf-8")
    assert long_body in report_text
    assert "## Sources" in report_text
    assert "https://docs.astral.sh/uv/" in report_text

    # 校验返回体 summary 精简（严禁把整篇 3000+ 字符长报告塞进 MCP 返回体）
    assert len(r_done["summary"]) < 900
    assert "2026 年 uv 与 Poetry 深度对比" in r_done["summary"]
    assert "2 条" in r_done["summary"]
    assert lim2.get_status()["deep_research_used"] == 1

    # 第 3 次查询：已完成且报告文件存在，零网络直返缓存（fetch_calls 保持 2）
    r_cached = await mgr2.get_result(task_id)
    assert r_cached == r_done
    assert len(fake2.fetch_calls) == 2


async def test_deep_research_result_not_found_and_fallback_markdown_rendering(tmp_path: Path) -> None:
    """未知 task_id 零网络返回 not_found；无 doc.markdown 属性时兜底拼装标题/正文/来源。"""
    fake = FakeDRClient()
    manager, _, limiter, settings = _build_stack(tmp_path, fake)

    missing = await manager.get_result("dr_does_not_exist")
    assert missing["ok"] is False
    assert missing["status"] == "not_found"
    assert len(fake.fetch_calls) == 0
    assert limiter.get_status()["deep_research_used"] == 0

    started = await manager.start("兜底渲染测试")
    tid = started["task_id"]
    # 模拟不含 .markdown 属性的精简对象
    fake_doc = SimpleNamespace(
        title="自定义标题",
        content="正文第一段",
        sources=[SimpleNamespace(id=1, title="Ref1", url="https://example.com/1")],
        ready=True,
    )
    fake.fetch_side_effects = [SimpleNamespace(deep_research_document=fake_doc)]
    res = await manager.get_result(tid)
    assert res["ok"] is True and res["status"] == "completed" and res["source_count"] == 1
    md = Path(res["report_path"]).read_text(encoding="utf-8")
    assert "# 自定义标题" in md and "正文第一段" in md and "https://example.com/1" in md


async def test_task_counts_status_integration_and_janitor_expiration_hooks(tmp_path: Path) -> None:
    """验证 status 暴露 pending/completed 任务计数，以及 janitor 7 天过期筛选与 mark_cleaned。"""
    fake = FakeDRClient()
    manager, service, _, settings = _build_stack(tmp_path, fake)

    s1 = await manager.start("任务 1")
    tid1 = s1["task_id"]
    st_running = await service.status(task_counts=manager.get_task_counts())
    assert st_running["pending_tasks_count"] == 1
    assert st_running["completed_tasks_count"] == 0

    # 手工将任务 1 的时间戳拨回 10 天前，验证 list_expired_tasks(ttl_days=7) 精准检出
    raw_tasks = json.loads(settings.tasks_file.read_text(encoding="utf-8"))
    old_ts = (datetime.now(timezone.utc) - timedelta(days=10)).isoformat()
    raw_tasks["tasks"][tid1]["created_at"] = old_ts
    raw_tasks["tasks"][tid1]["updated_at"] = old_ts
    settings.tasks_file.write_text(json.dumps(raw_tasks), encoding="utf-8")

    expired = manager.list_expired_tasks(ttl_days=7)
    assert len(expired) == 1 and expired[0]["task_id"] == tid1 and expired[0]["cid"] == "c_dr_1"

    assert manager.mark_cleaned(tid1) is True
    assert manager.list_expired_tasks(ttl_days=7) == []


# -----------------------------
# 4. 真实 MCP stdio 子进程协议集成测试（全部 5 个工具）
# -----------------------------


async def test_real_mcp_stdio_all_five_tools_and_dr_not_found(tmp_path: Path) -> None:
    """真实启动 `uv run --frozen gemini-web-mcp`（PYTHONUTF8=1），验证 5 个工具注册与 not_found 响应。"""
    from mcp import ClientSession, StdioServerParameters, stdio_client

    project_root = Path(__file__).resolve().parents[1]
    isolated_home = tmp_path / "empty_phase2_home"
    isolated_home.mkdir(parents=True, exist_ok=True)

    env = dict(os.environ)
    env["GEMINI_WEB_HOME"] = str(isolated_home)
    env["PYTHONUTF8"] = "1"
    env.pop("GEMINI_WEB_PROFILE", None)

    server_params = StdioServerParameters(
        command="uv",
        args=["run", "--project", str(project_root), "--frozen", "gemini-web-mcp"],
        env=env,
    )

    async with stdio_client(server_params) as (read_stream, write_stream):
        async with ClientSession(read_stream, write_stream) as session:
            init_res = await session.initialize()
            assert init_res.server_info.name == "gemini-web"
            assert init_res.server_info.version == "1.2.0"

            tools_res = await session.list_tools()
            tools_by_name = {t.name: t for t in tools_res.tools}
            expected_core_tools = {
                "ask",
                "chat",
                "deep_research_start",
                "deep_research_result",
                "status",
            }
            expected_model_tools = expected_core_tools | {"open_settings"}
            expected_app_only_tools = {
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

            model_visible_names: set[str] = set()
            app_only_names: set[str] = set()
            for name, tool in tools_by_name.items():
                meta = getattr(tool, "meta", None) or {}
                ui_meta = meta.get("ui") if isinstance(meta, dict) else None
                visibility = ui_meta.get("visibility") if isinstance(ui_meta, dict) else None
                if visibility == ["app"]:
                    app_only_names.add(name)
                else:
                    model_visible_names.add(name)

            assert model_visible_names == expected_model_tools
            assert app_only_names == expected_app_only_tools
            for core_name in expected_core_tools:
                core_meta = getattr(tools_by_name[core_name], "meta", None) or {}
                assert "ui" not in core_meta, f"核心工具 {core_name} 不应附带 UI meta"

            # 确认全部工具的 input_schema 正确隐藏内部 ctx 参数
            for name, tool in tools_by_name.items():
                props = (getattr(tool, "input_schema", None) or getattr(tool, "inputSchema", None) or {}).get("properties", {})
                assert "ctx" not in props, f"工具 {name} 意外暴露了 ctx 参数"

            # 查询不存在的任务：零网络返回结构化 not_found
            dr_missing_call = await session.call_tool("deep_research_result", {"task_id": "dr_missing"})
            dr_missing = _extract_tool_json(dr_missing_call)
            assert dr_missing["ok"] is False
            assert dr_missing["task_id"] == "dr_missing"
            assert dr_missing["status"] == "not_found"

            # 无 cookies.json 调用 status：返回 AUTH_EXPIRED 且附带任务统计
            st_call = await session.call_tool("status", {})
            st = _extract_tool_json(st_call)
            assert st["ok"] is False
            assert st["error_code"] == ErrorCode.AUTH_EXPIRED.value
            assert st["pending_tasks_count"] == 0
            assert st["completed_tasks_count"] == 0

            # 无 cookies.json 调用 deep_research_start：返回 AUTH_EXPIRED
            dr_start_call = await session.call_tool("deep_research_start", {"topic": "hello"})
            dr_start = _extract_tool_json(dr_start_call)
            assert dr_start["ok"] is False
            assert dr_start["error_code"] == ErrorCode.AUTH_EXPIRED.value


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
