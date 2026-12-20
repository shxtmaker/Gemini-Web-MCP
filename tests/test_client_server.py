"""阶段 1 核心客户端与 MCP stdio 服务端测试套件。

覆盖：
1. Issue #381 上游 self._lock 死锁防护（URL 跳转拦截 + asyncio.wait_for 初始化超时 + finally 补丁还原）
2. 严格四重鉴权（AccountStatus / 非 Guest / access_token / 非登录页 build_label）与零明文泄露
3. 中文界面本地化模型映射（gemini-自动 / gemini-氦 / gemini-neon -> auto / flash / pro / thinking）与严禁自动降级
4. 仅瞬时网络抖动重试 1 次、7 类结构化错误码精确映射与限流器错误记录
5. ask 无痕调用 + best-effort 删会话、chat 跨重启 10 槽 metadata 续接与 reset=True 删旧会话
6. status 不消耗限流配额、无 Cookie 优雅降级返回 AUTH_EXPIRED
7. 真实 MCP stdio 子进程协议集成测试（`uv run --frozen gemini-web-mcp`：`list_tools`、`status`、`ask`、无 stdout 日志污染）
"""

from __future__ import annotations

import asyncio
import importlib
import json
import os
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from gemini_webapi.constants import AccountStatus
from gemini_webapi.exceptions import (
    APIError,
    AuthError,
    GeminiError,
    ModelInvalidError,
    TemporarilyBlockedError,
    TimeoutError as GeminiTimeoutError,
    UsageLimitExceededError,
)
from gemini_webapi.types import AvailableModel

from gemini_web_mcp.client import GeminiWebService
from gemini_web_mcp.config import (
    ErrorCode,
    GeminiWebMCPError,
    SecretRedactor,
    Settings,
)
from gemini_web_mcp.limiter import RateLimiter

FAKE_PSID = "g.a000FAKE_PHASE1_PSID_SECRET_111111"
FAKE_PSIDTS = "sidts-FAKE_PHASE1_TS_SECRET_222222"
FAKE_OSID = "g.a000FAKE_PHASE1_OSID_SECRET_333333"
FAKE_SOSID = "g.a000FAKE_PHASE1_SOSID_SECRET_444444"
FAKE_SNLM0E = "SNlM0e_FAKE_ACCESS_TOKEN_SECRET_555555"
ALL_SECRETS = (FAKE_PSID, FAKE_PSIDTS, FAKE_OSID, FAKE_SOSID, FAKE_SNLM0E)


def _make_zh_models(*, pro_available: bool = True, include_pro: bool = True) -> list[AvailableModel]:
    """构造与阶段 0 真实 PRO 中文副账号完全一致的 AvailableModel 列表。"""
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
                is_available=pro_available,
                aliases=[
                    "e6fa609c3fa255c0",
                    "gemini-neon",
                    "gemini-更深入的分析",
                    "neon",
                    "更深入的分析",
                ],
            )
        )
    return models


class FakeCookieJar:
    """兼容 curl_cffi.requests.Cookies 的轻量测试桩。"""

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
        self.entries.append(
            SimpleNamespace(name=name, value=value, domain=domain, path=path, secure=secure)
        )


@dataclass
class FakeOutput:
    text: str = "测试回复"
    thoughts: str | None = None
    metadata: list[str | None] = field(default_factory=lambda: ["c_fake_1", "r_fake_1"])
    rcid: str = "rc_fake_1"


class FakeChatSession:
    """模拟 gemini_webapi.ChatSession（完整 10 槽 metadata）。"""

    def __init__(
        self,
        parent: FakeGeminiClient,
        *,
        metadata: list[str | None] | None = None,
        cid: str = "",
        rid: str = "",
        rcid: str = "",
        model: Any = None,
    ) -> None:
        self.parent = parent
        self.model = model
        self.metadata: list[str | None] = (
            list(metadata) if metadata else ["", "", "", None, None, None, None, None, None, ""]
        )
        if cid:
            self.metadata[0] = cid
        if rid:
            self.metadata[1] = rid
        if rcid:
            self.metadata[2] = rcid

    @property
    def cid(self) -> str:
        return str(self.metadata[0] or "")

    @property
    def rid(self) -> str:
        return str(self.metadata[1] or "")

    @property
    def rcid(self) -> str:
        return str(self.metadata[2] or "")

    async def send_message(self, prompt: str, *, extended_thinking: bool = False, **kwargs: Any) -> FakeOutput:
        self.parent.chat_calls.append(
            {
                "prompt": prompt,
                "model": self.model,
                "extended_thinking": extended_thinking,
                "incoming_metadata": list(self.metadata),
            }
        )
        if self.parent.chat_side_effect is not None:
            res = self.parent.chat_side_effect(prompt, self.model, extended_thinking)
            if isinstance(res, Exception):
                raise res
        turn_no = len(self.parent.chat_calls)
        cid = self.cid or f"c_chat_{turn_no}"
        rid = f"r_chat_{turn_no}"
        rcid = f"rc_chat_{turn_no}"
        self.metadata = [cid, rid, rcid, None, None, None, None, None, None, f"ctx_turn_{turn_no}"]
        return FakeOutput(text=f"reply:{prompt}", metadata=list(self.metadata), rcid=rcid)


class FakeGeminiClient:
    """可控的 GeminiClient 测试桩，用于零网络验证全部逻辑与边界。"""

    def __init__(
        self,
        secure_1psid: str | None = None,
        secure_1psidts: str | None = None,
        proxy: str | None = None,
        **kwargs: Any,
    ) -> None:
        self.cookies = FakeCookieJar()
        if secure_1psid:
            self.cookies.set("__Secure-1PSID", secure_1psid, domain=".google.com")
        if secure_1psidts:
            self.cookies.set("__Secure-1PSIDTS", secure_1psidts, domain=".google.com")
        self.proxy = proxy

        self.account_status = AccountStatus.AVAILABLE
        self._cookie_source = "Base Cookies"
        self.access_token: str | None = FAKE_SNLM0E
        self.build_label: str | None = "boq_gemini-web-uiserver_20261218.13_p0"
        self.usage_info: dict[str, Any] = {
            "tier": {"id": 2, "label": "PRO"},
            "current_5h": {"remaining_credits": 2344, "usage_percentage": 2},
        }
        self.quotas: dict[str, Any] = {"extra": {"default": {"is_blocked": False}}}
        self.abuse_status: dict[str, Any] = {"is_clean": True}

        self._models: list[AvailableModel] = _make_zh_models()
        self.init_hook: Any = None
        self.generate_side_effects: list[Any] = []
        self.generate_calls: list[dict[str, Any]] = []
        self.chat_calls: list[dict[str, Any]] = []
        self.chat_side_effect: Any = None
        self.deleted_cids: list[str] = []
        self.closed: bool = False

    async def init(self, **kwargs: Any) -> None:
        if callable(self.init_hook):
            res = self.init_hook(self, **kwargs)
            if asyncio.iscoroutine(res):
                await res

    async def close(self) -> None:
        self.closed = True

    def list_models(self) -> list[AvailableModel]:
        return list(self._models)

    async def generate_content(
        self,
        prompt: str,
        files: list[Any] | None = None,
        model: Any = None,
        temporary: bool = False,
        extended_thinking: bool = False,
        **kwargs: Any,
    ) -> FakeOutput:
        self.generate_calls.append(
            {
                "prompt": prompt,
                "files": files,
                "model": model,
                "temporary": temporary,
                "extended_thinking": extended_thinking,
            }
        )
        if self.generate_side_effects:
            nxt = self.generate_side_effects.pop(0)
            if isinstance(nxt, Exception):
                raise nxt
            return nxt
        return FakeOutput(
            text=f"ans:{prompt}",
            thoughts="思考链" if extended_thinking else None,
            metadata=["c_temp_99", "r_temp_99"],
        )

    def start_chat(self, **kwargs: Any) -> FakeChatSession:
        return FakeChatSession(self, **kwargs)

    async def delete_chat(self, cid: str) -> None:
        self.deleted_cids.append(cid)

    async def read_chat(self, cid: str, limit: int = 10) -> Any:
        return SimpleNamespace(cid=cid, turns=[])

    async def fetch_latest_chat_response(self, cid: str, limit: int = 10, match: Any = None) -> Any:
        return FakeOutput(text="latest", metadata=[cid, "r_latest"])


def _write_fake_cookies(home_dir: Path) -> Path:
    home_dir.mkdir(parents=True, exist_ok=True)
    cookies_file = home_dir / "cookies.json"
    cookies_file.write_text(
        json.dumps(
            [
                {"name": "__Secure-1PSID", "value": FAKE_PSID, "domain": ".google.com", "path": "/", "secure": True},
                {"name": "__Secure-1PSIDTS", "value": FAKE_PSIDTS, "domain": ".google.com", "path": "/", "secure": True},
                {"name": "OSID", "value": FAKE_OSID, "domain": "gemini.google.com", "path": "/", "secure": True},
                {"name": "__Secure-OSID", "value": FAKE_SOSID, "domain": "gemini.google.com", "path": "/", "secure": True},
            ]
        ),
        encoding="utf-8",
    )
    return cookies_file


def _make_service(
    tmp_path: Path,
    fake_client: FakeGeminiClient,
    *,
    init_timeout: float = 5.0,
    min_interval: float = 0.0,
    daily_limit: int = 150,
) -> tuple[GeminiWebService, Settings, RateLimiter, SecretRedactor]:
    _write_fake_cookies(tmp_path)
    settings = Settings(
        home_dir=tmp_path,
        min_interval_seconds=min_interval,
        daily_ask_chat_limit=daily_limit,
        init_timeout_seconds=init_timeout,
    )
    redactor = SecretRedactor()
    limiter = RateLimiter(settings=settings, redactor=redactor)

    def _factory(**kwargs: Any) -> FakeGeminiClient:
        return fake_client

    service = GeminiWebService(
        settings=settings,
        limiter=limiter,
        redactor=redactor,
        client_factory=_factory,
        retry_delay_seconds=0.0,
    )
    return service, settings, limiter, redactor


# -----------------------------
# 1. 初始化、死锁防护与鉴权测试
# -----------------------------


async def test_initialize_guards_issue381_redirect_and_restores_patches(tmp_path: Path) -> None:
    """验证跳转 accounts.google.com 时 _safe_extract_payload 拦截成功、报 AUTH_EXPIRED 且还原补丁。"""
    gat_mod = importlib.import_module("gemini_webapi.utils.get_access_token")
    orig_bc3 = gat_mod.load_browser_cookies
    orig_extract = gat_mod._extract_payload
    observed: dict[str, Any] = {}

    fake = FakeGeminiClient()

    async def _init_hook(client: FakeGeminiClient, **kwargs: Any) -> None:
        # 确认 load_browser_cookies 已被屏蔽为返回空字典
        observed["bc3_result"] = gat_mod.load_browser_cookies(domain_name="google.com")
        # 模拟 GET /app 被 302 跳往 accounts.google.com 登录页，即使 HTML 含 SNlM0e 也不得提取
        fake_resp = SimpleNamespace(
            url="https://accounts.google.com/v3/signin/identifier?continue=https://gemini.google.com/app",
            text='"SNlM0e":"SIGNIN_TOKEN","cfb2h":"boq_identityfrontendauthuiserver_2026"',
        )
        observed["signin_extracted"] = gat_mod._extract_payload(fake_resp)
        # 模拟上游随后降级为 Guest
        client.account_status = AccountStatus.UNAUTHENTICATED
        client._cookie_source = "Guest"
        client.access_token = None

    fake.init_hook = _init_hook
    service, _, limiter, _ = _make_service(tmp_path, fake)

    with pytest.raises(GeminiWebMCPError) as exc_info:
        await service.initialize()

    assert exc_info.value.error_code == ErrorCode.AUTH_EXPIRED
    assert observed["bc3_result"] == {}
    assert observed["signin_extracted"] is None
    assert fake.closed is True
    # 确认 finally 完整还原模块属性
    assert gat_mod.load_browser_cookies is orig_bc3
    assert gat_mod._extract_payload is orig_extract
    assert limiter.get_status()["last_error"]["code"] == ErrorCode.AUTH_EXPIRED.value


async def test_initialize_timeout_guards_deadlock(tmp_path: Path) -> None:
    """模拟上游 self._lock 永久挂起，确认 asyncio.wait_for 快速超时返回 TIMEOUT。"""
    fake = FakeGeminiClient()

    async def _hang_forever(client: FakeGeminiClient, **kwargs: Any) -> None:
        await asyncio.sleep(10.0)

    fake.init_hook = _hang_forever
    service, _, _, _ = _make_service(tmp_path, fake, init_timeout=0.05)

    with pytest.raises(GeminiWebMCPError) as exc_info:
        await service.initialize()

    assert exc_info.value.error_code == ErrorCode.TIMEOUT
    assert fake.closed is True


@pytest.mark.parametrize(
    "status_val,cookie_source,access_token,build_label",
    [
        (AccountStatus.UNAUTHENTICATED, "Base Cookies", FAKE_SNLM0E, "boq_gemini-web-uiserver"),
        (AccountStatus.AVAILABLE, "Guest", FAKE_SNLM0E, "boq_gemini-web-uiserver"),
        (AccountStatus.AVAILABLE, "Base Cookies", None, "boq_gemini-web-uiserver"),
        (AccountStatus.AVAILABLE, "Base Cookies", FAKE_SNLM0E, "boq_identityfrontendauthuiserver_2026"),
    ],
)
async def test_quadruple_auth_checks(
    tmp_path: Path,
    status_val: AccountStatus,
    cookie_source: str,
    access_token: str | None,
    build_label: str,
) -> None:
    """四重鉴权任一项不满足均必须拒绝并返回 AUTH_EXPIRED。"""
    fake = FakeGeminiClient()
    fake.account_status = status_val
    fake._cookie_source = cookie_source
    fake.access_token = access_token
    fake.build_label = build_label

    service, _, _, _ = _make_service(tmp_path, fake)
    with pytest.raises(GeminiWebMCPError) as exc_info:
        await service.initialize()
    assert exc_info.value.error_code == ErrorCode.AUTH_EXPIRED


# -----------------------------
# 2. 中文界面本地化模型映射与禁止自动降级
# -----------------------------


async def test_localized_chinese_model_mapping(tmp_path: Path) -> None:
    """验证中文模型名（gemini-自动/gemini-氦/gemini-neon）准确映射到 auto/flash/pro/thinking。"""
    fake = FakeGeminiClient()
    service, _, _, _ = _make_service(tmp_path, fake)
    await service.initialize()

    # flash -> gemini-氦 (56fdd199312815e2)
    m_flash, ext_flash, label_flash = service.resolve_model_choice("flash")
    assert m_flash.model_id == "56fdd199312815e2" and ext_flash is False and "flash" in label_flash

    # pro -> gemini-neon (e6fa609c3fa255c0)
    m_pro, ext_pro, _ = service.resolve_model_choice("pro")
    assert m_pro.model_id == "e6fa609c3fa255c0" and ext_pro is False

    # thinking -> Pro 档 + extended_thinking=True
    m_think, ext_think, _ = service.resolve_model_choice("thinking")
    assert m_think.model_id == "e6fa609c3fa255c0" and ext_think is True

    # auto -> gemini-自动 (8c46e95b1a07cecc)
    m_auto, ext_auto, _ = service.resolve_model_choice("auto")
    assert m_auto.model_id == "8c46e95b1a07cecc" and ext_auto is False

    # 精确别名与 None 默认
    m_exact, _, _ = service.resolve_model_choice("氦")
    assert m_exact.model_id == "56fdd199312815e2"
    m_def, ext_def, label_def = service.resolve_model_choice(None)
    assert m_def is None and ext_def is False and label_def == "default"


async def test_no_silent_model_downgrade(tmp_path: Path) -> None:
    """Pro 缺失或不可用时，请求 pro / thinking 严禁自动降级至 flash/auto。"""
    fake_missing = FakeGeminiClient()
    fake_missing._models = _make_zh_models(include_pro=False)
    svc1, _, _, _ = _make_service(tmp_path / "m1", fake_missing)
    await svc1.initialize()

    with pytest.raises(GeminiWebMCPError) as e1:
        svc1.resolve_model_choice("pro")
    assert e1.value.error_code == ErrorCode.UPSTREAM_CHANGED

    with pytest.raises(GeminiWebMCPError) as e2:
        svc1.resolve_model_choice("thinking")
    assert e2.value.error_code == ErrorCode.UPSTREAM_CHANGED

    fake_unavail = FakeGeminiClient()
    fake_unavail._models = _make_zh_models(pro_available=False)
    svc2, _, _, _ = _make_service(tmp_path / "m2", fake_unavail)
    await svc2.initialize()

    with pytest.raises(GeminiWebMCPError) as e3:
        svc2.resolve_model_choice("pro")
    assert e3.value.error_code == ErrorCode.QUOTA_EXHAUSTED


# -----------------------------
# 3. 重试策略与 7 类错误码映射
# -----------------------------


async def test_transient_network_retry_once_and_recover(tmp_path: Path) -> None:
    """瞬时网络抖动仅重试 1 次并在第 2 次成功时恢复。"""
    fake = FakeGeminiClient()
    fake.generate_side_effects = [
        ConnectionResetError("connection reset by peer"),
        FakeOutput(text="recovered_ok", metadata=["c_rec", "r_rec"]),
    ]
    service, _, _, _ = _make_service(tmp_path, fake)
    res = await service.ask("hello")
    assert res["ok"] is True and res["text"] == "recovered_ok"
    assert len(fake.generate_calls) == 2


async def test_transient_network_fails_after_single_retry(tmp_path: Path) -> None:
    """两次均超时时不再无限重试，直接返回 TIMEOUT。"""
    fake = FakeGeminiClient()
    fake.generate_side_effects = [
        GeminiTimeoutError("read timeout 1"),
        GeminiTimeoutError("read timeout 2"),
    ]
    service, _, _, _ = _make_service(tmp_path, fake)
    with pytest.raises(GeminiWebMCPError) as exc_info:
        await service.ask("hello")
    assert exc_info.value.error_code == ErrorCode.TIMEOUT
    assert len(fake.generate_calls) == 2


@pytest.mark.parametrize(
    "raised_exc,expected_code",
    [
        (AuthError("expired"), ErrorCode.AUTH_EXPIRED),
        (TemporarilyBlockedError("429 blocked"), ErrorCode.RATE_LIMITED),
        (UsageLimitExceededError("1037 limit"), ErrorCode.QUOTA_EXHAUSTED),
        (ModelInvalidError("1052 invalid"), ErrorCode.UPSTREAM_CHANGED),
        (APIError("parse failed"), ErrorCode.UPSTREAM_CHANGED),
        (GeminiError("Permission denied. Account status: UNAUTHENTICATED"), ErrorCode.AUTH_EXPIRED),
        (GeminiWebMCPError(ErrorCode.BLOCKED_BY_GUARD, "命中私钥"), ErrorCode.BLOCKED_BY_GUARD),
    ],
)
async def test_non_transient_errors_never_retried_and_mapped_accurately(
    tmp_path: Path,
    raised_exc: Exception,
    expected_code: ErrorCode,
) -> None:
    """鉴权/限流/配额/解析/拦截类错误绝不重试，且精确映射到对应结构化错误码。"""
    fake = FakeGeminiClient()
    fake.generate_side_effects = [raised_exc]
    service, _, limiter, _ = _make_service(tmp_path, fake)
    with pytest.raises(GeminiWebMCPError) as exc_info:
        await service.ask("hello")
    assert exc_info.value.error_code == expected_code
    assert len(fake.generate_calls) == 1
    assert limiter.get_status()["last_error"]["code"] == expected_code.value


async def test_local_limit_maps_without_calling_upstream(tmp_path: Path) -> None:
    """达到本地每日软上限时立即返回 LOCAL_LIMIT，绝不触发上游调用。"""
    fake = FakeGeminiClient()
    service, _, _, _ = _make_service(tmp_path, fake, daily_limit=1)

    r1 = await service.ask("first")
    assert r1["ok"] is True
    assert len(fake.generate_calls) == 1

    with pytest.raises(GeminiWebMCPError) as exc_info:
        await service.ask("second")
    assert exc_info.value.error_code == ErrorCode.LOCAL_LIMIT
    assert len(fake.generate_calls) == 1


# -----------------------------
# 4. ask / chat / status 业务行为
# -----------------------------


async def test_ask_uses_temporary_deletes_cid_and_passes_files(tmp_path: Path) -> None:
    """验证 ask 启用 temporary=True、支持附件路径并在存在 cid 时 best-effort 删会话。"""
    fake = FakeGeminiClient()
    service, _, _, _ = _make_service(tmp_path, fake)

    sample_file = tmp_path / "note.txt"
    sample_file.write_text("hello world", encoding="utf-8")

    res = await service.ask("请总结", model="thinking", files=[str(sample_file)])
    assert res["ok"] is True
    assert res["text"] == "ans:请总结"
    assert res["thoughts"] == "思考链"
    assert len(fake.generate_calls) == 1
    call = fake.generate_calls[0]
    assert call["temporary"] is True
    assert call["extended_thinking"] is True
    assert call["model"].model_id == "e6fa609c3fa255c0"
    assert call["files"] == [sample_file]
    assert fake.deleted_cids == ["c_temp_99"]

    # 不存在的附件路径被拦截为 BLOCKED_BY_GUARD
    with pytest.raises(GeminiWebMCPError) as exc_info:
        await service.ask("请总结", files=[str(tmp_path / "missing.txt")])
    assert exc_info.value.error_code == ErrorCode.BLOCKED_BY_GUARD


async def test_chat_persists_10_slot_metadata_across_restart_and_reset(tmp_path: Path) -> None:
    """验证 chat 保存完整 10 槽 metadata 到 sessions.json、跨重启续接，以及 reset=True 删旧会话。"""
    fake1 = FakeGeminiClient()
    svc1, settings, _, _ = _make_service(tmp_path, fake1)

    r1 = await svc1.chat("第一轮", model="flash")
    assert r1["ok"] is True
    sid = r1["session_id"]

    # 验证 sessions.json 保存了完整 10 槽 metadata
    saved = json.loads(settings.sessions_file.read_text(encoding="utf-8"))
    rec = saved["sessions"][sid]
    assert len(rec["metadata"]) == 10
    assert rec["metadata"][9] == "ctx_turn_1"
    assert rec["cid"] == "c_chat_1"

    # 模拟进程重启：构造全新的 GeminiWebService 实例并续接同一 session_id
    fake2 = FakeGeminiClient()
    svc2, _, _, _ = _make_service(tmp_path, fake2)
    r2 = await svc2.chat("第二轮", session_id=sid)
    assert r2["ok"] is True and r2["session_id"] == sid
    assert len(fake2.chat_calls) == 1
    assert fake2.chat_calls[0]["incoming_metadata"][0] == "c_chat_1"
    assert fake2.chat_calls[0]["incoming_metadata"][9] == "ctx_turn_1"
    # 未显式传 model 时应沿用持久化的 flash 模型（56fdd199312815e2）
    assert fake2.chat_calls[0]["model"].model_id == "56fdd199312815e2"

    # reset=True 应删除旧网页会话并清空续接 metadata
    r3 = await svc2.chat("重开会话", session_id=sid, reset=True)
    assert r3["ok"] is True and r3["session_id"] == sid
    assert "c_chat_1" in fake2.deleted_cids
    assert fake2.chat_calls[1]["incoming_metadata"][0] == ""


async def test_status_does_not_consume_quota_and_never_leaks_secrets(tmp_path: Path) -> None:
    """status 不消耗每日配额和最小间隔，且返回内容中严禁出现 Cookie 或 SNlM0e 明文。"""
    fake = FakeGeminiClient()
    service, _, limiter, _ = _make_service(tmp_path, fake, min_interval=30.0)

    s1 = await service.status()
    s2 = await service.status()
    assert s1["ok"] is True and s1["cookie_valid"] is True and s1["has_osid"] is True
    assert s2["ok"] is True
    assert limiter.get_status()["ask_chat_used"] == 0

    serialized = json.dumps(s1, ensure_ascii=False)
    for secret in ALL_SECRETS:
        assert secret not in serialized, f"敏感凭据泄露于 status 输出：{secret}"

    # 验证可用模型列表包含语义档位映射
    tiers = {m["semantic_tier"] for m in s1["available_models"]}
    assert {"auto", "flash", "pro"}.issubset(tiers)


async def test_status_gracefully_reports_auth_expired_without_cookies(tmp_path: Path) -> None:
    """缺少 cookies.json 时 status 不崩溃，优雅返回 cookie_valid=False 与 AUTH_EXPIRED。"""
    settings = Settings(home_dir=tmp_path)
    redactor = SecretRedactor()
    limiter = RateLimiter(settings=settings, redactor=redactor)
    service = GeminiWebService(settings=settings, limiter=limiter, redactor=redactor)

    st = await service.status()
    assert st["ok"] is False
    assert st["cookie_valid"] is False
    assert st["error_code"] == ErrorCode.AUTH_EXPIRED.value


async def test_running_false_rebuilds_safely_and_guards_mid_request_reconnect(tmp_path: Path) -> None:
    """验证上游请求期间始终安装重连防线，且底层 _running=False 时 ensure_ready/status 自动安全重建。"""
    gat_mod = importlib.import_module("gemini_webapi.utils.get_access_token")
    orig_bc3 = gat_mod.load_browser_cookies
    orig_extract = gat_mod._extract_payload
    observed: dict[str, Any] = {}

    created_clients: list[FakeGeminiClient] = []

    def _multi_factory(**kwargs: Any) -> FakeGeminiClient:
        c = FakeGeminiClient(**kwargs)
        c._running = True
        created_clients.append(c)
        return c

    _write_fake_cookies(tmp_path)
    settings = Settings(home_dir=tmp_path, min_interval_seconds=0.0, init_timeout_seconds=5.0)
    redactor = SecretRedactor()
    limiter = RateLimiter(settings=settings, redactor=redactor)
    service = GeminiWebService(
        settings=settings,
        limiter=limiter,
        redactor=redactor,
        client_factory=_multi_factory,
        retry_delay_seconds=0.0,
    )

    await service.initialize()
    assert len(created_clients) == 1
    first_client = created_clients[0]

    # 1) 正常请求期间 load_browser_cookies 被屏蔽为 {}，请求正常完成且 finally 还原补丁
    orig_gen = first_client.generate_content

    async def _checking_bc3_gen(*args: Any, **kwargs: Any) -> FakeOutput:
        observed["mid_bc3"] = gat_mod.load_browser_cookies(domain_name="google.com")
        return await orig_gen(*args, **kwargs)

    first_client.generate_content = _checking_bc3_gen  # type: ignore[method-assign]
    r1 = await service.ask("check guard")
    assert r1["ok"] is True
    assert observed["mid_bc3"] == {}
    assert gat_mod.load_browser_cookies is orig_bc3
    assert gat_mod._extract_payload is orig_extract

    # 2) 若上游自动重连期间被 302 跳转至 accounts.google.com 登录页，_safe_extract_payload 返回 None，
    #    并立即判 AUTH_EXPIRED 且失效旧客户端、还原补丁
    async def _signin_redirect_gen(*args: Any, **kwargs: Any) -> FakeOutput:
        observed["mid_extract_signin"] = gat_mod._extract_payload(
            SimpleNamespace(url="https://accounts.google.com/ServiceLogin", text='"SNlM0e":"TOK"')
        )
        return await orig_gen(*args, **kwargs)

    first_client.generate_content = _signin_redirect_gen  # type: ignore[method-assign]
    with pytest.raises(GeminiWebMCPError) as exc_redir:
        await service.ask("trigger mid redirect")
    assert exc_redir.value.error_code == ErrorCode.AUTH_EXPIRED
    assert observed["mid_extract_signin"] is None
    assert first_client.closed is True
    assert gat_mod.load_browser_cookies is orig_bc3
    assert gat_mod._extract_payload is orig_extract

    # 3) 重建后若底层客户端再次被上游内部自关闭（_running = False），status/ensure_ready 自动安全重建
    st_rebuild = await service.status()
    assert st_rebuild["ok"] is True and len(created_clients) == 2
    second_client = created_clients[1]
    second_client._running = False
    st_after_close = await service.status()
    assert st_after_close["ok"] is True and st_after_close["cookie_valid"] is True
    assert len(created_clients) == 3
    assert second_client.closed is True


async def test_runtime_auth_expired_invalidates_client_and_hot_reloads_cookies(tmp_path: Path) -> None:
    """运行时触发 AUTH_EXPIRED 后立即失效旧客户端，更新 cookies.json 可免重启热恢复。"""
    from gemini_web_mcp.config import sha256_prefix

    new_psid = "g.a000HOT_RELOADED_PSID_SECRET_999999"
    created: list[FakeGeminiClient] = []

    def _factory(**kwargs: Any) -> FakeGeminiClient:
        c = FakeGeminiClient(**kwargs)
        c._running = True
        created.append(c)
        return c

    cookies_file = _write_fake_cookies(tmp_path)
    settings = Settings(home_dir=tmp_path, min_interval_seconds=0.0, init_timeout_seconds=5.0)
    redactor = SecretRedactor()
    limiter = RateLimiter(settings=settings, redactor=redactor)
    service = GeminiWebService(
        settings=settings,
        limiter=limiter,
        redactor=redactor,
        client_factory=_factory,
        retry_delay_seconds=0.0,
    )

    st1 = await service.status()
    assert st1["ok"] is True and st1["cookie_fingerprint"] == sha256_prefix(FAKE_PSID, 8)
    assert len(created) == 1

    # 模拟运行时 Cookie 失效
    created[0].generate_side_effects = [AuthError("session expired")]
    with pytest.raises(GeminiWebMCPError) as exc_info:
        await service.ask("trigger expire")
    assert exc_info.value.error_code == ErrorCode.AUTH_EXPIRED
    assert created[0].closed is True

    # 删除 cookies.json 后调用 status，不得误报旧的 cookie_valid=True
    cookies_file.unlink()
    st_expired = await service.status()
    assert st_expired["ok"] is False
    assert st_expired["cookie_valid"] is False
    assert st_expired["error_code"] == ErrorCode.AUTH_EXPIRED.value

    # 写入新副账号 cookies.json，免重启直接热恢复
    cookies_file.write_text(
        json.dumps(
            [
                {"name": "__Secure-1PSID", "value": new_psid, "domain": ".google.com", "path": "/", "secure": True},
                {"name": "__Secure-1PSIDTS", "value": FAKE_PSIDTS, "domain": ".google.com", "path": "/", "secure": True},
                {"name": "OSID", "value": FAKE_OSID, "domain": "gemini.google.com", "path": "/", "secure": True},
            ]
        ),
        encoding="utf-8",
    )
    st_reloaded = await service.status()
    assert st_reloaded["ok"] is True
    assert st_reloaded["cookie_valid"] is True
    assert st_reloaded["cookie_fingerprint"] == sha256_prefix(new_psid, 8)
    assert len(created) == 2


async def test_missing_cookies_and_invalid_model_do_not_consume_quota_or_cooldown(tmp_path: Path) -> None:
    """缺少 cookies.json 或模型无效时，绝不消耗 ask_chat_used 配额，也不触发 8s/30s 冷却等待。"""
    import time

    # 场景 A：无 cookies.json 连续调 ask -> chat，零配额消耗且零冷却等待
    empty_dir = tmp_path / "no_cookies"
    settings_empty = Settings(home_dir=empty_dir, min_interval_seconds=30.0)
    redactor_empty = SecretRedactor()
    limiter_empty = RateLimiter(settings=settings_empty, redactor=redactor_empty)
    svc_empty = GeminiWebService(settings=settings_empty, limiter=limiter_empty, redactor=redactor_empty)

    t0 = time.monotonic()
    with pytest.raises(GeminiWebMCPError) as e_ask:
        await svc_empty.ask("hello")
    assert e_ask.value.error_code == ErrorCode.AUTH_EXPIRED
    with pytest.raises(GeminiWebMCPError) as e_chat:
        await svc_empty.chat("hello")
    assert e_chat.value.error_code == ErrorCode.AUTH_EXPIRED
    assert (time.monotonic() - t0) < 2.0
    assert limiter_empty.get_status()["ask_chat_used"] == 0

    # 场景 B：已鉴权但传入未知模型，同样零配额消耗且零冷却等待
    fake = FakeGeminiClient()
    svc_valid, _, limiter_valid, _ = _make_service(tmp_path / "valid", fake, min_interval=30.0)
    t1 = time.monotonic()
    with pytest.raises(GeminiWebMCPError) as e_m1:
        await svc_valid.ask("hello", model="unknown-model-xyz")
    assert e_m1.value.error_code == ErrorCode.UPSTREAM_CHANGED
    with pytest.raises(GeminiWebMCPError) as e_m2:
        await svc_valid.chat("hello", model="unknown-model-xyz")
    assert e_m2.value.error_code == ErrorCode.UPSTREAM_CHANGED
    assert (time.monotonic() - t1) < 2.0
    assert limiter_valid.get_status()["ask_chat_used"] == 0


async def test_chat_reset_clears_old_cid_even_when_new_turn_fails(tmp_path: Path) -> None:
    """reset=True 删完旧会话后应立即移除旧条目落盘，即使新轮发送失败也不残留悬空 cid。"""
    fake = FakeGeminiClient()
    service, settings, _, _ = _make_service(tmp_path, fake)

    r1 = await service.chat("第一轮")
    sid = r1["session_id"]
    assert json.loads(settings.sessions_file.read_text(encoding="utf-8"))["sessions"][sid]["cid"] == "c_chat_1"

    fake.chat_side_effect = lambda *a, **kw: GeminiTimeoutError("upstream failed after reset")
    with pytest.raises(GeminiWebMCPError) as exc_info:
        await service.chat("重开但失败", session_id=sid, reset=True)
    assert exc_info.value.error_code == ErrorCode.TIMEOUT
    assert "c_chat_1" in fake.deleted_cids
    # 确认 sessions.json 中旧悬空 cid 已被移除
    stored = json.loads(settings.sessions_file.read_text(encoding="utf-8"))["sessions"]
    assert sid not in stored


# -----------------------------
# 5. 真实 MCP stdio 协议子进程集成测试
# -----------------------------


def test_cli_help_flag() -> None:
    """验证 `uv run --frozen gemini-web-mcp --help` 正常退出。"""
    project_root = Path(__file__).resolve().parents[1]
    proc = subprocess.run(
        ["uv", "run", "--project", str(project_root), "--frozen", "gemini-web-mcp", "--help"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
        timeout=30,
    )
    assert proc.returncode == 0, proc.stderr
    assert "gemini-web-mcp" in proc.stdout


async def test_real_mcp_stdio_handshake_tools_and_auth_expired(tmp_path: Path) -> None:
    """通过真实 stdio 子进程启动 `uv run --frozen gemini-web-mcp`，验证 MCP 协议握手、工具列表与无 stdout 污染。"""
    from mcp import ClientSession, StdioServerParameters, stdio_client

    project_root = Path(__file__).resolve().parents[1]
    isolated_home = tmp_path / "empty_gemini_web_home"
    isolated_home.mkdir(parents=True, exist_ok=True)

    env = dict(os.environ)
    env["GEMINI_WEB_HOME"] = str(isolated_home)
    env.pop("GEMINI_WEB_PROFILE", None)

    server_params = StdioServerParameters(
        command="uv",
        args=["run", "--project", str(project_root), "--frozen", "gemini-web-mcp"],
        env=env,
    )

    async with stdio_client(server_params) as (read_stream, write_stream):
        async with ClientSession(read_stream, write_stream) as session:
            init_result = await session.initialize()
            assert init_result.server_info.name == "gemini-web"

            tools_result = await session.list_tools()
            tool_names = {t.name for t in tools_result.tools}
            assert {"ask", "chat", "status"}.issubset(tool_names)

            # 无 cookies.json 调用 status：精确返回 AUTH_EXPIRED（且 stdout JSON-RPC 帧零污染）
            status_call = await session.call_tool("status", {})
            status_payload = _extract_tool_json(status_call)
            assert status_payload["ok"] is False
            assert status_payload["cookie_valid"] is False
            assert status_payload["error_code"] == ErrorCode.AUTH_EXPIRED.value

            # 无 cookies.json 调用 ask：精确返回 AUTH_EXPIRED
            ask_call = await session.call_tool("ask", {"prompt": "hello"})
            ask_payload = _extract_tool_json(ask_call)
            assert ask_payload["ok"] is False
            assert ask_payload["error_code"] == ErrorCode.AUTH_EXPIRED.value

            # 无 cookies.json 调用 chat：精确返回 AUTH_EXPIRED
            chat_call = await session.call_tool("chat", {"message": "hello"})
            chat_payload = _extract_tool_json(chat_call)
            assert chat_payload["ok"] is False
            assert chat_payload["error_code"] == ErrorCode.AUTH_EXPIRED.value


def _extract_tool_json(call_result: Any) -> dict[str, Any]:
    """从 mcp==2.4.0 CallToolResult 提取结构化 JSON（兼容 structuredContent 与 TextContent）。"""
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
