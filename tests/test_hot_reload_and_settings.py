"""Cookie 外部签名热重载、热写入在线校验与参数三级热生效全量测试套件。

覆盖：
1. cookies.json 外部文件签名变化在下次空闲 ensure_ready() 触发重建并清旧 .cached_cookies_*.json 缓存
2. 正在执行的请求 / Deep Research（track_active_request / ask）期间绝不打断，延迟到下次空闲时重建
3. 自身通过 save_and_verify_cookies 写入后登记新签名，后续 ensure_ready() 绝不自触发二次重载
4. save_and_verify_cookies 明确区分「本地保存成功（saved=True）」与「在线校验失败（online_verified=False）」
5. clear_cookies 清理 cookies.json 与 .cached_cookies_*.json 并重置客户端与状态
6. apply_settings 三级生效：
   - immediate 立即同步至 RateLimiter / SessionJanitor / DeepResearchManager / GeminiWebService；
   - next_rebuild 标记脏位在下次空闲时用新参数重建；
   - bridge_port 通道关闭时即时生效、运行中标记 restart_required；
   - home_dir / 未知键 / 布尔充数拒绝编辑；
   - 环境变量覆盖识别与保留
"""

from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass, field
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from gemini_webapi.constants import AccountStatus
from gemini_webapi.exceptions import AuthError
from gemini_webapi.types import AvailableModel

from gemini_web_mcp.client import GeminiWebService
from gemini_web_mcp.config import ErrorCode, SecretRedactor, Settings
from gemini_web_mcp.janitor import SessionJanitor
from gemini_web_mcp.limiter import RateLimiter
from gemini_web_mcp.tasks import DeepResearchManager

PSID_V1 = "g.a000FAKE_HR_PSID_V1_111111"
PSID_V2 = "g.a000FAKE_HR_PSID_V2_222222"
PSID_V3 = "g.a000FAKE_HR_PSID_V3_333333"
PSIDTS_V1 = "sidts-FAKE_HR_TS_V1_444444"
OSID_V1 = "g.a000FAKE_HR_OSID_V1_555555"
OSID_V2 = "g.a000FAKE_HR_OSID_V2_666666"
SOSID_V1 = "g.a000FAKE_HR_SOSID_V1_777777"
SNLM0E_FAKE = "SNlM0e_FAKE_HR_TOKEN_888888"


def _make_models() -> list[AvailableModel]:
    return [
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
            aliases=["56fdd199312815e2", "gemini-氦", "日常帮助"],
        ),
    ]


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
class FakeOutput:
    text: str = "ok"
    thoughts: str | None = None
    metadata: list[str | None] = field(default_factory=lambda: ["c_hr_1", "r_hr_1"])
    rcid: str = "rc_hr_1"


class FakeClient:
    """可控客户端测试桩，记录创建参数、初始化/关闭与并发调用状态。"""

    def __init__(
        self,
        secure_1psid: str | None = None,
        secure_1psidts: str | None = None,
        proxy: str | None = None,
        *,
        init_error: Exception | None = None,
        generate_gate: asyncio.Event | None = None,
        generate_entered: asyncio.Event | None = None,
    ) -> None:
        self.secure_1psid = secure_1psid
        self.secure_1psidts = secure_1psidts
        self.proxy = proxy
        self.cookies = FakeCookieJar()
        if secure_1psid:
            self.cookies.set("__Secure-1PSID", secure_1psid, domain=".google.com")
        if secure_1psidts:
            self.cookies.set("__Secure-1PSIDTS", secure_1psidts, domain=".google.com")

        self._running = False
        self.closed = False
        self.init_calls = 0
        self.init_error = init_error
        self.generate_gate = generate_gate
        self.generate_entered = generate_entered

        self.account_status = AccountStatus.AVAILABLE
        self._cookie_source = "Base Cookies"
        self.access_token = SNLM0E_FAKE
        self.build_label = "boq_gemini-web-uiserver_20261218.13_p0"
        self.usage_info: dict[str, Any] = {"tier": {"id": 2, "label": "PRO"}}
        self.quotas: dict[str, Any] = {}
        self.abuse_status: dict[str, Any] = {"is_clean": True}
        self._models = _make_models()

    async def init(self, **kwargs: Any) -> None:
        self.init_calls += 1
        if self.init_error is not None:
            raise self.init_error
        self._running = True

    async def close(self) -> None:
        self._running = False
        self.closed = True

    def list_models(self) -> list[AvailableModel]:
        return list(self._models)

    async def generate_content(self, prompt: str, **kwargs: Any) -> FakeOutput:
        if self.generate_entered is not None:
            self.generate_entered.set()
        if self.generate_gate is not None:
            await self.generate_gate.wait()
        return FakeOutput(text=f"reply:{prompt}")

    async def delete_chat(self, cid: str) -> None:
        _ = cid


def _cookies_json_str(psid: str, osid: str, sosid: str = SOSID_V1, psidts: str = PSIDTS_V1) -> str:
    return json.dumps(
        [
            {"name": "__Secure-1PSID", "value": psid, "domain": ".google.com", "path": "/", "secure": True},
            {"name": "__Secure-1PSIDTS", "value": psidts, "domain": ".google.com", "path": "/", "secure": True},
            {"name": "OSID", "value": osid, "domain": "gemini.google.com", "path": "/", "secure": True},
            {"name": "__Secure-OSID", "value": sosid, "domain": "gemini.google.com", "path": "/", "secure": True},
        ],
        ensure_ascii=False,
    )


def _write_cookies(home_dir: Path, psid: str, osid: str) -> Path:
    home_dir.mkdir(parents=True, exist_ok=True)
    cf = home_dir / "cookies.json"
    cf.write_text(_cookies_json_str(psid, osid), encoding="utf-8")
    return cf


# -----------------------------
# 1. 外部 cookies.json 变更热重载 & 进行中请求绝不打断
# -----------------------------


async def test_external_cookies_change_reloads_when_idle_and_clears_old_cache(tmp_path: Path) -> None:
    """外部修改 cookies.json 后，下次空闲 ensure_ready() 清理旧缓存并重建新客户端。"""
    _write_cookies(tmp_path, PSID_V1, OSID_V1)
    created: list[FakeClient] = []

    def _factory(**kw: Any) -> FakeClient:
        c = FakeClient(**kw)
        created.append(c)
        return c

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

    c1 = await service.ensure_ready()
    assert len(created) == 1
    assert c1.secure_1psid == PSID_V1

    # 放置伪造旧缓存文件 .cached_cookies_*.json
    old_cache = settings.cache_dir / f".cached_cookies_{PSID_V1}.json"
    settings.cache_dir.mkdir(parents=True, exist_ok=True)
    old_cache.write_text('{"stale": true}', encoding="utf-8")

    # 外部进程覆写 cookies.json（例如 CLI import_cookies.py 或另一窗口写入）
    _write_cookies(tmp_path, PSID_V2, OSID_V2)

    # 下次空闲 ensure_ready() 必须清理旧缓存并重建客户端
    c2 = await service.ensure_ready()
    assert len(created) == 2
    assert c1.closed is True
    assert c2.secure_1psid == PSID_V2
    assert not old_cache.exists()

    # 再次空闲 ensure_ready()（文件未再变化）不应重复重建
    c2_again = await service.ensure_ready()
    assert c2_again is c2
    assert len(created) == 2


async def test_external_cookies_change_never_interrupts_active_request_or_deep_research(
    tmp_path: Path,
) -> None:
    """正在执行 ask 或 Deep Research 期间，外部修改 cookies.json 绝不打断，延迟到空闲后重建。"""
    _write_cookies(tmp_path, PSID_V1, OSID_V1)
    gate = asyncio.Event()
    entered = asyncio.Event()
    created: list[FakeClient] = []

    def _factory(**kw: Any) -> FakeClient:
        c = FakeClient(
            **kw,
            generate_gate=gate if len(created) == 0 else None,
            generate_entered=entered if len(created) == 0 else None,
        )
        created.append(c)
        return c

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

    # 启动一个进行中的 ask 请求并阻塞在 generate_content 内部
    ask_task = asyncio.create_task(service.ask("进行中请求"))
    await asyncio.wait_for(entered.wait(), timeout=2.0)
    assert len(created) == 1
    assert created[0].closed is False

    # 在活跃请求期间，外部修改 cookies.json 且调用 ensure_ready() -> 绝不可关闭/打断 c1！
    old_cache = settings.cache_dir / f".cached_cookies_{PSID_V1}.json"
    old_cache.write_text('{"stale": true}', encoding="utf-8")
    _write_cookies(tmp_path, PSID_V2, OSID_V2)

    mid_client = await service.ensure_ready()
    assert mid_client is created[0]
    assert created[0].closed is False
    assert len(created) == 1
    assert service.get_cached_online_status()["pending_reload"] is True

    # 即使在此期间调用 save_and_verify_cookies，也会落盘但延迟在线重建（verification_deferred=True）
    res_deferred = await service.save_and_verify_cookies(_cookies_json_str(PSID_V3, OSID_V2))
    assert res_deferred["ok"] is True
    assert res_deferred["saved"] is True
    assert res_deferred["verification_deferred"] is True
    assert created[0].closed is False
    assert len(created) == 1

    # 放行进行中的 ask 请求，确认正常完成不受影响
    gate.set()
    ask_res = await ask_task
    assert ask_res["ok"] is True
    assert ask_res["text"] == "reply:进行中请求"

    # 请求完成后处于空闲状态：下次 ensure_ready() 立刻清理旧缓存并重建为最新 PSID_V3
    c_new = await service.ensure_ready()
    assert len(created) == 2
    assert created[0].closed is True
    assert c_new.secure_1psid == PSID_V3
    assert not old_cache.exists()


# -----------------------------
# 2. save_and_verify_cookies 不自触发重载 & 区分本地保存与在线校验 & clear_cookies
# -----------------------------


async def test_save_and_verify_no_self_reload_distinguishes_online_failure_and_clear(
    tmp_path: Path,
) -> None:
    """校验自身写入不自触发二次重载、本地保存与在线校验失败明确分离，以及 clear_cookies 彻底清理。"""
    created: list[FakeClient] = []
    fail_next_init = {"flag": False}

    def _factory(**kw: Any) -> FakeClient:
        err = AuthError("上游会话校验失败") if fail_next_init["flag"] else None
        c = FakeClient(**kw, init_error=err)
        created.append(c)
        return c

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

    # 1. 成功保存并在线校验 -> saved=True, online_verified=True，且不自触发二次重载
    res_ok = await service.save_and_verify_cookies(_cookies_json_str(PSID_V1, OSID_V1))
    assert res_ok["ok"] is True
    assert res_ok["saved"] is True
    assert res_ok["online_verified"] is True
    assert res_ok["verification_deferred"] is False
    assert res_ok["online_error"] is None
    assert len(created) == 1
    assert settings.cookies_file.is_file()
    # 零明文断言
    assert PSID_V1 not in json.dumps(res_ok, ensure_ascii=False)
    assert OSID_V1 not in json.dumps(res_ok, ensure_ascii=False)

    # 紧接着调用 ensure_ready()：因已登记自身写入签名，绝不能自触发第二次 initialize！
    same_client = await service.ensure_ready()
    assert same_client is created[0]
    assert len(created) == 1

    # 2. 在线校验失败但本地校验合法 -> 明确区分 saved=True 与 online_verified=False
    fail_next_init["flag"] = True
    res_offline = await service.save_and_verify_cookies(_cookies_json_str(PSID_V2, OSID_V2))
    assert res_offline["ok"] is True
    assert res_offline["saved"] is True
    assert res_offline["online_verified"] is False
    assert res_offline["online_error"] is not None
    assert PSID_V2 not in json.dumps(res_offline, ensure_ascii=False)
    # 确认磁盘已写入 PSID_V2
    disk_data = json.loads(settings.cookies_file.read_text(encoding="utf-8"))
    assert any(item["name"] == "__Secure-1PSID" and item["value"] == PSID_V2 for item in disk_data)

    # 3. 本地校验失败（如包含省略号截断）-> 抛出脱敏 ValueError 且不覆盖已有 cookies.json
    with pytest.raises(ValueError, match="省略号截断"):
        await service.save_and_verify_cookies(f"__Secure-1PSID={PSID_V3}…; OSID={OSID_V1}")
    disk_after_reject = json.loads(settings.cookies_file.read_text(encoding="utf-8"))
    assert any(item["name"] == "__Secure-1PSID" and item["value"] == PSID_V2 for item in disk_after_reject)

    # 4. clear_cookies：清理 cookies.json 与所有 .cached_cookies_*.json 并重置客户端
    fail_next_init["flag"] = False
    await service.verify_cookies_online(force=True)
    cache_file = settings.cache_dir / f".cached_cookies_{PSID_V2}.json"
    settings.cache_dir.mkdir(parents=True, exist_ok=True)
    cache_file.write_text("{}", encoding="utf-8")

    clear_res = await service.clear_cookies()
    assert clear_res["ok"] is True
    assert clear_res["cleared"] is True
    assert clear_res["file_removed"] is True
    assert clear_res["cache_files_removed"] >= 1
    assert not settings.cookies_file.exists()
    assert not cache_file.exists()
    assert clear_res["cookies_local"]["exists"] is False
    assert clear_res["online_status"]["cookie_valid"] is False


# -----------------------------
# 3. apply_settings 三级生效、禁止编辑项与环境变量覆盖
# -----------------------------


async def test_apply_settings_three_tiers_env_overrides_and_rejection(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """验证 apply_settings 的三级生效机制、各子组件即时联动、home_dir 拒绝与环境变量覆盖保留。"""
    _write_cookies(tmp_path, PSID_V1, OSID_V1)
    # 先清理可能干扰本用例的宿主机环境变量
    for env_key in (
        "GEMINI_WEB_HOME",
        "GEMINI_WEB_PROFILE",
        "GEMINI_WEB_PROXY",
        "GEMINI_WEB_MIN_INTERVAL",
        "GEMINI_WEB_DAILY_ASK_CHAT_LIMIT",
        "GEMINI_WEB_DAILY_DR_LIMIT",
        "GEMINI_WEB_TIMEOUT",
        "GEMINI_WEB_INIT_TIMEOUT",
        "GEMINI_WEB_SESSION_TTL_DAYS",
        "GEMINI_WEB_BRIDGE_PORT",
    ):
        monkeypatch.delenv(env_key, raising=False)

    created: list[FakeClient] = []

    def _factory(**kw: Any) -> FakeClient:
        c = FakeClient(**kw)
        created.append(c)
        return c

    settings = Settings(home_dir=tmp_path, min_interval_seconds=8.0, daily_ask_chat_limit=150)
    redactor = SecretRedactor()
    limiter = RateLimiter(settings=settings, redactor=redactor)
    service = GeminiWebService(
        settings=settings,
        limiter=limiter,
        redactor=redactor,
        client_factory=_factory,
        retry_delay_seconds=0.0,
    )
    tasks = DeepResearchManager(settings=settings, service=service, limiter=limiter, redactor=redactor)
    janitor = SessionJanitor(
        settings=settings, service=service, tasks=tasks, limiter=limiter, redactor=redactor
    )

    await service.ensure_ready()
    assert len(created) == 1
    assert created[0].proxy is None

    # 1. 拒绝编辑 home_dir、未知键与布尔充数
    with pytest.raises(ValueError, match="home_dir"):
        service.apply_settings({"home_dir": str(tmp_path / "other")})
    with pytest.raises(ValueError, match="不支持的配置键"):
        service.apply_settings({"unknown_knob": 42})
    with pytest.raises(ValueError, match="布尔值"):
        service.apply_settings({"daily_ask_chat_limit": True})

    # 2. Tier 1（immediate）：立即同步至 RateLimiter / SessionJanitor / DeepResearchManager / Service
    res_imm = service.apply_settings(
        {
            "min_interval_seconds": 2.5,
            "daily_ask_chat_limit": 200,
            "daily_deep_research_limit": 9,
            "request_timeout_seconds": 95.0,
            "session_ttl_days": 14,
        },
        bridge_running=False,
        limiter=limiter,
        janitor=janitor,
        tasks=tasks,
    )
    assert res_imm["ok"] is True
    assert set(res_imm["immediate_applied"]) == {
        "min_interval_seconds",
        "daily_ask_chat_limit",
        "daily_deep_research_limit",
        "request_timeout_seconds",
        "session_ttl_days",
    }
    assert res_imm["rebuild_queued"] == []
    assert res_imm["restart_required"] == []
    assert limiter.get_status()["min_interval_seconds"] == 2.5
    assert limiter.get_status()["ask_chat_limit"] == 200
    assert limiter.get_status()["deep_research_limit"] == 9
    assert janitor.get_status()["session_ttl_days"] == 14
    assert tasks.settings.request_timeout_seconds == 95.0
    assert service.settings.session_ttl_days == 14
    # 立即生效项不标记重建
    await service.ensure_ready()
    assert len(created) == 1

    # 3. Tier 2（next_rebuild）：修改 proxy / init_timeout_seconds 标记脏位，在下次空闲 ensure_ready() 重建
    res_reb = service.apply_settings(
        {"proxy": "http://127.0.0.1:7890", "init_timeout_seconds": 45.0},
        bridge_running=False,
        limiter=limiter,
        janitor=janitor,
        tasks=tasks,
    )
    assert set(res_reb["rebuild_queued"]) == {"proxy", "init_timeout_seconds"}
    assert len(created) == 1  # 尚未重建
    c_rebuilt = await service.ensure_ready()
    assert len(created) == 2
    assert created[0].closed is True
    assert c_rebuilt.proxy == "http://127.0.0.1:7890"

    # 4. Tier 3（bridge_port）：通道关闭时即时生效，通道运行中标记 restart_required
    res_port_stopped = service.apply_settings({"bridge_port": 18981}, bridge_running=False)
    assert res_port_stopped["immediate_applied"] == ["bridge_port"]
    assert res_port_stopped["restart_required"] == []
    assert service.settings.bridge_port == 18981

    res_port_running = service.apply_settings({"bridge_port": 18982}, bridge_running=True)
    assert res_port_running["restart_required"] == ["bridge_port"]
    assert res_port_running["immediate_applied"] == []
    assert service.settings.bridge_port == 18982

    # 5. 环境变量覆盖识别与保留：config.json 写入新值但环境变量覆盖值仍生效
    monkeypatch.setenv("GEMINI_WEB_MIN_INTERVAL", "12.0")
    overrides = Settings.env_overrides()
    assert overrides == {"min_interval_seconds": "GEMINI_WEB_MIN_INTERVAL"}

    res_env = service.apply_settings(
        {"min_interval_seconds": 1.0},
        limiter=limiter,
        janitor=janitor,
        tasks=tasks,
    )
    assert res_env["env_overridden"] == {"min_interval_seconds": "GEMINI_WEB_MIN_INTERVAL"}
    assert res_env["immediate_applied"] == []
    # 生效配置与 limiter 必须仍保持环境变量指定的 12.0
    assert service.settings.min_interval_seconds == 12.0
    assert limiter.get_status()["min_interval_seconds"] == 12.0
    # config.json 磁盘持久化则保留了用户提交的 1.0（便于移除环境变量后生效）
    cfg_on_disk = json.loads(settings.config_file.read_text(encoding="utf-8"))
    assert cfg_on_disk["min_interval_seconds"] == 1.0
