"""阶段 3 数据安全拦截（ContentGuard）、7 天过期会话自动清理（SessionJanitor）与并发写竞态测试套件。

覆盖：
1. 全部 8 类假密钥文本拦截（私钥块/AWS/GCP/GitHub/第三方 Token/Cookie 凭据/环境变量赋值/高熵字符串）
   均返回 BLOCKED_BY_GUARD 且错误消息与 details 绝不回显密钥明文
2. 敏感文件名白名单拦截（.env/.pem/.key/.p12/.pfx/.jks/.keystore/id_*/credentials*/cookies.json/.cached_cookies_*/.npmrc/.pypirc/.netrc）、
   目录/不存在路径/符号链接指向敏感文件拦截、文本与二进制附件扫描（正常 PNG/PDF 零误杀）
3. 正常中英文 prompt、URL、UUID、纯十六进制哈希、文件路径、占位符与普通 .txt 附件零误杀
4. 接入 ask/chat/deep_research_start 后命中 BLOCKED_BY_GUARD 零配额消耗、零冷却等待、零上游调用
5. SessionJanitor 7 天过期 chat 与 deep_research 清理（8 天前清理且保留本地报告，3 天前保留）、
   无 Cookie（AUTH_EXPIRED）不崩溃、周期调度与优雅关闭、目录/文件权限收紧
6. tasks.json 与 sessions.json 并发写零丢失（修复 #43 竞态）
7. 真实 MCP stdio 子进程集成测试（PYTHONUTF8=1，ask/chat/deep_research_start 传假密钥与 .env 返回 BLOCKED_BY_GUARD，
   status 透出 janitor 状态且零 stderr 异常与零明文泄露）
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
from gemini_web_mcp.config import (
    ErrorCode,
    GeminiWebMCPError,
    SecretRedactor,
    Settings,
)
from gemini_web_mcp.guard import ContentGuard, shannon_entropy
from gemini_web_mcp.janitor import SessionJanitor
from gemini_web_mcp.limiter import RateLimiter
from gemini_web_mcp.tasks import DeepResearchManager

FAKE_PSID = "g.a000FAKE_PHASE3_PSID_SECRET_111111"
FAKE_PSIDTS = "sidts-FAKE_PHASE3_TS_SECRET_222222"
FAKE_OSID = "g.a000FAKE_PHASE3_OSID_SECRET_333333"
FAKE_SNLM0E = "SNlM0e_FAKE_PHASE3_TOKEN_444444"


def _make_zh_models() -> list[AvailableModel]:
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
        AvailableModel(
            model_id="e6fa609c3fa255c0",
            model_name="gemini-neon",
            display_name="更深入的分析",
            description="Pro",
            capacity=2,
            model_number=3,
            is_available=True,
            aliases=["e6fa609c3fa255c0", "gemini-neon", "neon"],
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
        self.entries.append(
            SimpleNamespace(name=name, value=value, domain=domain, path=path, secure=secure)
        )


@dataclass
class FakeChatSession:
    parent: "FakePhase3Client"
    model: Any = None
    metadata: list[str | None] = field(
        default_factory=lambda: ["", "", "", None, None, None, None, None, None, ""]
    )

    @property
    def cid(self) -> str:
        return str(self.metadata[0] or "")

    @property
    def rid(self) -> str:
        return str(self.metadata[1] or "")

    @property
    def rcid(self) -> str:
        return str(self.metadata[2] or "")

    async def send_message(self, prompt: str, **kwargs: Any) -> Any:
        self.parent.chat_calls.append({"prompt": prompt, "model": self.model})
        if callable(self.parent.on_send_message):
            res = self.parent.on_send_message(prompt)
            if asyncio.iscoroutine(res):
                await res
        turn = len(self.parent.chat_calls)
        cid = self.cid or f"c_p3_{turn}"
        self.metadata = [cid, f"r_{turn}", f"rc_{turn}", None, None, None, None, None, None, ""]
        return SimpleNamespace(text=f"reply:{prompt}", thoughts=None, metadata=list(self.metadata))


class FakePhase3Client:
    """支持 ask / chat / deep_research / delete_chat 的综合测试桩。"""

    def __init__(self, **kwargs: Any) -> None:
        self.cookies = FakeCookieJar()
        self.account_status = AccountStatus.AVAILABLE
        self._cookie_source = "Base Cookies"
        self.access_token = FAKE_SNLM0E
        self.build_label = "boq_gemini-web-uiserver_20261218.13_p0"
        self._running = True
        self._models = _make_zh_models()
        self.usage_info = {"tier": {"id": 2, "label": "PRO"}}
        self.quotas: dict[str, Any] = {}
        self.abuse_status: dict[str, Any] = {"is_clean": True}

        self.generate_calls: list[dict[str, Any]] = []
        self.chat_calls: list[dict[str, Any]] = []
        self.plan_calls: list[dict[str, Any]] = []
        self.start_calls: list[dict[str, Any]] = []
        self.fetch_calls: list[str] = []
        self.deleted_cids: list[str] = []
        self.closed = False

        self.on_send_message: Any = None
        self.on_fetch_latest: Any = None
        self.delete_error_for_cid: dict[str, Exception] = {}

    async def init(self, **kwargs: Any) -> None:
        self._running = True

    async def close(self) -> None:
        self.closed = True
        self._running = False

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
    ) -> Any:
        self.generate_calls.append({"prompt": prompt, "files": files, "model": model})
        return SimpleNamespace(text=f"ans:{prompt}", thoughts=None, metadata=["c_ask_1", "r_1"])

    def start_chat(self, **kwargs: Any) -> FakeChatSession:
        meta = kwargs.get("metadata") or ["", "", "", None, None, None, None, None, None, ""]
        if kwargs.get("cid"):
            meta[0] = kwargs["cid"]
        return FakeChatSession(parent=self, model=kwargs.get("model"), metadata=list(meta))

    async def create_deep_research_plan(
        self,
        topic: str,
        chat: Any = None,
        model: Any = None,
    ) -> DeepResearchPlan:
        self.plan_calls.append({"topic": topic, "model": model})
        cid = f"c_dr_p3_{len(self.plan_calls)}"
        if chat is not None:
            chat.metadata[0] = cid
        return DeepResearchPlan(
            cid=cid,
            rid="r_plan",
            rcid="rc_plan",
            title=f"计划：{topic[:20]}",
            steps=["步骤 1", "步骤 2"],
        )

    async def start_deep_research(self, plan: DeepResearchPlan, chat: Any = None) -> Any:
        self.start_calls.append({"cid": plan.cid})
        return SimpleNamespace(text="started", metadata=[plan.cid, "r_start"])

    async def fetch_latest_chat_response(
        self,
        cid: str,
        limit: int = 10,
        match: Any = None,
    ) -> Any:
        self.fetch_calls.append(cid)
        if callable(self.on_fetch_latest):
            res = self.on_fetch_latest(cid)
            if asyncio.iscoroutine(res):
                res = await res
            return res
        doc = DeepResearchDocument(
            title="并发研究报告",
            content="报告正文内容，验证并发落盘。",
            sources=[Citation(id=1, title="Ref", url="https://example.com/ref")],
            ready=True,
        )
        return SimpleNamespace(text="", deep_research_document=doc)

    async def delete_chat(self, cid: str) -> None:
        if cid in self.delete_error_for_cid:
            raise self.delete_error_for_cid[cid]
        self.deleted_cids.append(cid)


def _write_fake_cookies(home_dir: Path) -> Path:
    home_dir.mkdir(parents=True, exist_ok=True)
    cookies_file = home_dir / "cookies.json"
    cookies_file.write_text(
        json.dumps(
            [
                {"name": "__Secure-1PSID", "value": FAKE_PSID, "domain": ".google.com", "path": "/", "secure": True},
                {"name": "__Secure-1PSIDTS", "value": FAKE_PSIDTS, "domain": ".google.com", "path": "/", "secure": True},
                {"name": "OSID", "value": FAKE_OSID, "domain": "gemini.google.com", "path": "/", "secure": True},
            ]
        ),
        encoding="utf-8",
    )
    return cookies_file


def _build_stack(
    tmp_path: Path,
    fake_client: FakePhase3Client | None = None,
    *,
    with_cookies: bool = True,
    min_interval: float = 0.0,
    session_ttl_days: int = 7,
) -> tuple[Settings, RateLimiter, ContentGuard, GeminiWebService, DeepResearchManager, SecretRedactor]:
    if with_cookies:
        _write_fake_cookies(tmp_path)
    else:
        tmp_path.mkdir(parents=True, exist_ok=True)
    settings = Settings(
        home_dir=tmp_path,
        min_interval_seconds=min_interval,
        session_ttl_days=session_ttl_days,
    )
    redactor = SecretRedactor()
    limiter = RateLimiter(settings=settings, redactor=redactor)
    guard = ContentGuard(redactor=redactor)
    client_inst = fake_client or FakePhase3Client()
    service = GeminiWebService(
        settings=settings,
        limiter=limiter,
        redactor=redactor,
        client_factory=lambda **kw: client_inst,
        retry_delay_seconds=0.0,
        guard=guard,
    )
    tasks = DeepResearchManager(
        settings=settings,
        service=service,
        limiter=limiter,
        redactor=redactor,
        guard=guard,
    )
    return settings, limiter, guard, service, tasks, redactor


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


def _s(*parts: str) -> str:
    """运行期拼接合成测试密钥样本，避免静态扫描器（如 GitHub Push Protection）误报。"""
    return "".join(parts)


# -----------------------------
# 1. ContentGuard 文本敏感扫描测试（全部 8 类假密钥 + 零明文回显）
# -----------------------------

_SYNTHETIC_SECRET_CASES: list[tuple[str, str, str, str]] = [
    (
        "rsa_private_key",
        _s("-----BEGIN ", "RSA PRIVATE KEY-----"),
        f"请分析这段证书：\n{_s('-----BEGIN ', 'RSA PRIVATE KEY-----')}\nMIIEowIBAAKCAQEA...",
        "private_key_block",
    ),
    (
        "openssh_private_key",
        _s("-----BEGIN ", "OPENSSH PRIVATE KEY-----"),
        f"{_s('-----BEGIN ', 'OPENSSH PRIVATE KEY-----')}\nb3BlbnNzaC1rZXktdjEAAAAA",
        "private_key_block",
    ),
    (
        "aws_access_key",
        _s("AKIA", "IOSFODNN7EXAMPLE"),
        f"我的配置里写着 {_s('AKIA', 'IOSFODNN7EXAMPLE')} 帮我看看",
        "aws_credentials",
    ),
    (
        "aws_temp_key",
        _s("ASIA", "Q3G7ZEXAMPLE1234"),
        f"临时凭证 {_s('ASIA', 'Q3G7ZEXAMPLE1234')} 怎么刷新",
        "aws_credentials",
    ),
    (
        "aws_secret_assign",
        _s("wJalrXUtnFEMI/", "K7MDENG/", "bPxRfiCYEXAMPLEKEY"),
        f"AWS_SECRET_ACCESS_KEY={_s('wJalrXUtnFEMI/', 'K7MDENG/', 'bPxRfiCYEXAMPLEKEY')}",
        "aws_credentials",
    ),
    (
        "gcp_api_key",
        _s("AIza", "SyD4FakeKey1234567890_AbCdEfGhIjKlM"),
        f"Google key is {_s('AIza', 'SyD4FakeKey1234567890_AbCdEfGhIjKlM')} right?",
        "gcp_credentials",
    ),
    (
        "gcp_service_account_json",
        "fake-sa-key-body-xyz987",
        '{"type": "service_account", "project_id": "demo", "private_key": "fake-sa-key-body-xyz987"}',
        "gcp_credentials",
    ),
    (
        "github_classic_pat",
        _s("ghp_", "AbCdEfGhIjKlMnOpQrStUvWxYz0123456789"),
        f"token: {_s('ghp_', 'AbCdEfGhIjKlMnOpQrStUvWxYz0123456789')}",
        "github_token",
    ),
    (
        "github_fine_grained_pat",
        _s("github_pat_", "11ABCDEFG0123456789_xyz987654321"),
        f"export GH={_s('github_pat_', '11ABCDEFG0123456789_xyz987654321')}",
        "github_token",
    ),
    (
        "openai_proj_key",
        _s("sk-", "proj-", "AbCdEf1234567890GhIjKlMnOpQrStUv"),
        f"OPENAI_KEY={_s('sk-', 'proj-', 'AbCdEf1234567890GhIjKlMnOpQrStUv')}",
        "third_party_api_token",
    ),
    (
        "openai_legacy_key",
        _s("sk-", "FakeOpenAI1234567890abcdefghij"),
        f"key is {_s('sk-', 'FakeOpenAI1234567890abcdefghij')}",
        "third_party_api_token",
    ),
    (
        "anthropic_key",
        _s("sk-", "ant-", "api03-FakeAnthropicKey1234567890abcdef"),
        f"use {_s('sk-', 'ant-', 'api03-FakeAnthropicKey1234567890abcdef')}",
        "third_party_api_token",
    ),
    (
        "slack_bot_token",
        _s("xox", "b-", "123456789012-", "1234567890123-", "FakeSlackTok99"),
        f"slack: {_s('xox', 'b-', '123456789012-', '1234567890123-', 'FakeSlackTok99')}",
        "third_party_api_token",
    ),
    (
        "stripe_live_key",
        _s("sk_", "live_", "51FakeStripeKey1234567890abcdef"),
        f"stripe {_s('sk_', 'live_', '51FakeStripeKey1234567890abcdef')}",
        "third_party_api_token",
    ),
    (
        "huggingface_token",
        _s("hf_", "FakeHuggingFaceToken1234567890ab"),
        f"hf token {_s('hf_', 'FakeHuggingFaceToken1234567890ab')}",
        "third_party_api_token",
    ),
    (
        "google_cookie_1psid",
        _s("g.a000", "Fake1PSIDValue987654321"),
        f"__Secure-1PSID={_s('g.a000', 'Fake1PSIDValue987654321')}; path=/",
        "google_cookie_credential",
    ),
    (
        "google_cookie_1psidts",
        _s("sidts-", "Fake1PSIDTSValue987654321"),
        f"__Secure-1PSIDTS={_s('sidts-', 'Fake1PSIDTSValue987654321')}",
        "google_cookie_credential",
    ),
    (
        "google_cookie_osid",
        _s("g.a000", "FakeOSIDValue987654321"),
        f"__Secure-OSID={_s('g.a000', 'FakeOSIDValue987654321')}",
        "google_cookie_credential",
    ),
    (
        "google_snlm0e",
        _s("AJeL0e2", "FakeToken9876543210"),
        f'"SNlM0e": "{_s("AJeL0e2", "FakeToken9876543210")}"',
        "google_cookie_credential",
    ),
    (
        "env_api_key",
        _s("Xp9!kLm2", "#nQr4@sTv6"),
        f"SERVICE_API_KEY={_s('Xp9!kLm2', '#nQr4@sTv6')}",
        "secret_assignment",
    ),
    (
        "env_db_password",
        _s("P@ssw0rd!", "9xK2mN7qR4"),
        f"DB_PASSWORD={_s('P@ssw0rd!', '9xK2mN7qR4')}",
        "secret_assignment",
    ),
    (
        "env_hex_secret",
        "9f86d081884c7d659a2feaa0c55ad015a3bf4f1b2b0b822cd15d6c15b0f00a08",
        "SECRET_KEY=9f86d081884c7d659a2feaa0c55ad015a3bf4f1b2b0b822cd15d6c15b0f00a08",
        "secret_assignment",
    ),
    (
        "high_entropy_random_token",
        _s("Kj9mP2xQ7vR4nL8w", "Z3cT6bF1hY5dS0gA9eU2iO4k"),
        f"请帮我调试这个令牌 {_s('Kj9mP2xQ7vR4nL8w', 'Z3cT6bF1hY5dS0gA9eU2iO4k')} 的过期时间",
        "high_entropy_secret",
    ),
    (
        "high_entropy_jwt",
        _s("eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.", "eyJzdWIiOiI5ODc2NTQzMjEwIn0.", "SflKxwRJSMeKKF2QT4fwpMeJf36POk6yJV_adQssw5c"),
        f"token {_s('eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.', 'eyJzdWIiOiI5ODc2NTQzMjEwIn0.', 'SflKxwRJSMeKKF2QT4fwpMeJf36POk6yJV_adQssw5c')}",
        "high_entropy_secret",
    ),
]


@pytest.mark.parametrize(
    ("label", "secret", "text", "expected_rule"),
    _SYNTHETIC_SECRET_CASES,
)
def test_guard_blocks_all_secret_patterns_without_echoing(
    label: str,
    secret: str,
    text: str,
    expected_rule: str,
) -> None:
    guard = ContentGuard(redactor=SecretRedactor())
    with pytest.raises(GeminiWebMCPError) as exc_info:
        guard.inspect_request(text, text_source="prompt")

    err = exc_info.value
    assert err.error_code == ErrorCode.BLOCKED_BY_GUARD, label
    assert err.details is not None
    assert err.details["rule"] == expected_rule, label
    assert err.details["source"] == "prompt"

    serialized = json.dumps(err.to_dict(), ensure_ascii=False)
    assert secret not in err.message, f"{label} 泄露了密钥明文到 message"
    assert secret not in serialized, f"{label} 泄露了密钥明文到 to_dict()"


def test_guard_zero_false_positives_on_normal_prompts_urls_uuids_hashes_and_paths(tmp_path: Path) -> None:
    """验证正常中英文、URL、UUID、独立 SHA-256、文件路径、占位符与普通文本/二进制附件均零误杀。"""
    guard = ContentGuard(redactor=SecretRedactor())
    benign_prompts = [
        "请用简体中文对比 Python asyncio.Lock 与 threading.RLock 的适用场景与性能差异。",
        "Explain how Gemini web uses SNlM0e conceptually in a single paragraph without credentials.",
        "参考文档：https://docs.python.org/3/library/asyncio-sync.html?ref=AbCdEf1234567890GhIjKlMnOpQrStUvWxYz",
        "请求追踪 UUID 是 550e8400-e29b-41d4-a716-446655440000，请核对日志格式。",
        "发布包的 SHA-256 校验和为 e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855。",
        r"本地源码路径是 C:\Users\dev\Projects\MyApp\src\components\UserProfileSettingsPanel.tsx",
        "Linux 路径 /usr/local/lib/python3.12/site-packages/gemini_web_mcp/tasks.py 请帮我审查。",
        "Java 类 org.springframework.boot.autoconfigure.jdbc.DataSourceAutoConfiguration 如何自动装配？",
        "配置模板示例：API_KEY=your_api_key_placeholder，DB_PASSWORD=${RUNTIME_DB_PASSWORD}，SECRET_KEY=changeme_example_value",
        "CamelCase 常量 Some_Very_Long_CamelCase_Identifier_For_Documentation_Section 命名规范吗？",
    ]
    for prompt in benign_prompts:
        assert guard.inspect_request(prompt) == []

    # 正常 .txt 附件
    txt_file = tmp_path / "notes.txt"
    txt_file.write_text("这是一段普通项目架构笔记，包含 https://example.com/docs/v2。\n", encoding="utf-8")

    # 正常二进制 PNG（含 NUL 字节与高熵随机压缩载荷）
    png_file = tmp_path / "diagram.png"
    png_file.write_bytes(b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR" + bytes(range(256)) * 8)

    # 正常二进制 PDF
    pdf_file = tmp_path / "spec.pdf"
    pdf_file.write_bytes(b"%PDF-1.7\n%\xe2\xe3\xcf\xd3\n\x00\x01\x02binary-stream-body\n%%EOF\n")

    validated = guard.inspect_request(
        "请阅读这三份普通附件并总结要点。",
        [str(txt_file), str(png_file), str(pdf_file)],
    )
    assert validated == [txt_file.resolve(), png_file.resolve(), pdf_file.resolve()]
    assert shannon_entropy("Kj9mP2xQ7vR4nL8wZ3cT6bF1hY5dS0gA9eU2iO4k") >= 4.3


# -----------------------------
# 2. ContentGuard 敏感文件名、符号链接与附件内容拦截测试
# -----------------------------


@pytest.mark.parametrize(
    "filename",
    [
        ".env",
        ".env.local",
        ".ENV.PRODUCTION",
        "prod.env",
        "server.pem",
        "Server.PEM",
        "tls.key",
        "bundle.p12",
        "client.pfx",
        "truststore.jks",
        "release.keystore",
        "id_rsa",
        "id_ed25519",
        "credentials.json",
        "CREDENTIALS_PROD.yaml",
        "cookies.json",
        ".cached_cookies_g.a000RAWPSID987654321.json",
        ".npmrc",
        ".pypirc",
        ".netrc",
    ],
)
def test_guard_blocks_sensitive_filenames_and_masks_cache_psid(tmp_path: Path, filename: str) -> None:
    guard = ContentGuard(redactor=SecretRedactor())
    f = tmp_path / filename
    f.write_text("harmless content", encoding="utf-8")

    with pytest.raises(GeminiWebMCPError) as exc_info:
        guard.inspect_request("请查看附件", [str(f)])

    err = exc_info.value
    assert err.error_code == ErrorCode.BLOCKED_BY_GUARD
    assert err.details is not None
    assert err.details["rule"] == "sensitive_filename"
    # 确保 .cached_cookies_<1PSID> 中的原始 PSID 绝不泄露
    assert "RAWPSID987654321" not in err.message
    assert "RAWPSID987654321" not in json.dumps(err.to_dict(), ensure_ascii=False)


def test_guard_blocks_directory_missing_file_symlink_and_secret_inside_files(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    guard = ContentGuard(redactor=SecretRedactor())

    # 1. 目录与不存在的文件
    with pytest.raises(GeminiWebMCPError) as e_dir:
        guard.inspect_request("hi", [str(tmp_path)])
    assert e_dir.value.error_code == ErrorCode.BLOCKED_BY_GUARD

    with pytest.raises(GeminiWebMCPError) as e_missing:
        guard.inspect_request("hi", [str(tmp_path / "does_not_exist.txt")])
    assert e_missing.value.error_code == ErrorCode.BLOCKED_BY_GUARD

    # 2. 文本附件内含假密钥（普通文件名，但正文有标准 36 位后缀 GitHub Token）
    secret_txt = tmp_path / "readme.txt"
    fake_gh = _s("ghp_", "FileSecretToken0123456789abcdefghijk")
    secret_txt.write_text(f"token = {fake_gh}\n", encoding="utf-8")
    with pytest.raises(GeminiWebMCPError) as e_txt:
        guard.inspect_request("请审阅", [str(secret_txt)])
    assert e_txt.value.error_code == ErrorCode.BLOCKED_BY_GUARD
    assert e_txt.value.details == {"rule": "github_token", "source": "file:readme.txt"}
    assert fake_gh not in e_txt.value.message

    # 3. 二进制附件内嵌 PEM 私钥头
    evil_bin = tmp_path / "embedded.bin"
    evil_bin.write_bytes(b"\x00\x01\x02" + b"-----BEGIN " + b"EC PRIVATE KEY-----\x00\xff")
    with pytest.raises(GeminiWebMCPError) as e_bin:
        guard.inspect_request("分析文件", [str(evil_bin)])
    assert e_bin.value.error_code == ErrorCode.BLOCKED_BY_GUARD
    assert e_bin.value.details == {"rule": "private_key_block", "source": "file:embedded.bin"}

    # 4a. 敏感原始名指向普通文件（原始路径即被拦截）
    safe_target = tmp_path / "plain_safe.txt"
    safe_target.write_text("普通内容\n", encoding="utf-8")
    sens_alias = tmp_path / "id_rsa"
    try:
        sens_alias.symlink_to(safe_target)
    except OSError:
        sens_alias.write_text("普通内容\n", encoding="utf-8")
    with pytest.raises(GeminiWebMCPError) as e_sym_orig:
        guard.inspect_request("读取敏感名", [str(sens_alias)])
    assert e_sym_orig.value.error_code == ErrorCode.BLOCKED_BY_GUARD
    assert e_sym_orig.value.details is not None
    assert e_sym_orig.value.details["rule"] == "sensitive_filename"

    # 4b. 符号链接指向敏感目标文件（原始名为 safe_alias.txt，但 resolve() 指向 .env）
    env_target = tmp_path / ".env"
    env_target.write_text("APP_NAME=demo\n", encoding="utf-8")
    alias_path = tmp_path / "safe_alias.txt"
    try:
        alias_path.symlink_to(env_target)
        use_real_symlink = True
    except OSError:
        # Windows 未开启开发者模式时可能无创建符号链接权限，用普通文件 + monkeypatch resolve 覆盖同一校验分支
        alias_path.write_text("alias", encoding="utf-8")
        orig_resolve = Path.resolve

        def _fake_resolve(self: Path, strict: bool = False) -> Path:
            if self == alias_path:
                return env_target
            return orig_resolve(self, strict=strict)

        monkeypatch.setattr(Path, "resolve", _fake_resolve)
        use_real_symlink = False

    with pytest.raises(GeminiWebMCPError) as e_sym:
        guard.inspect_request("读取别名文件", [str(alias_path)])
    assert e_sym.value.error_code == ErrorCode.BLOCKED_BY_GUARD
    assert e_sym.value.details is not None
    assert e_sym.value.details["rule"] == "sensitive_filename"
    assert isinstance(use_real_symlink, bool)


# -----------------------------
# 3. 接入 ask / chat / deep_research_start：零配额、零冷却等待验证
# -----------------------------


async def test_guard_blocks_before_limiter_in_ask_chat_and_deep_research(tmp_path: Path) -> None:
    """命中 BLOCKED_BY_GUARD 必须在限流前立即返回，零配额、零 30s 冷却等待、零网络调用。"""
    fake = FakePhase3Client()
    _, limiter, _, service, tasks, _ = _build_stack(tmp_path, fake, min_interval=30.0)

    fake_aws = _s("AKIA", "IOSFODNN7EXAMPLE")
    fake_openai = _s("sk-", "proj-", "AbCdEf1234567890GhIjKlMnOpQrStUv")
    fake_gh = _s("ghp_", "AbCdEfGhIjKlMnOpQrStUvWxYz0123456789")

    t0 = time.monotonic()
    with pytest.raises(GeminiWebMCPError) as e1:
        await service.ask(f"帮我检查 {fake_aws}")
    assert e1.value.error_code == ErrorCode.BLOCKED_BY_GUARD
    assert fake_aws not in e1.value.message

    with pytest.raises(GeminiWebMCPError) as e2:
        await service.chat(f"用这个 key {fake_openai}")
    assert e2.value.error_code == ErrorCode.BLOCKED_BY_GUARD
    assert fake_openai not in e2.value.message

    with pytest.raises(GeminiWebMCPError) as e3:
        await tasks.start(f"调研 {fake_gh} 的安全风险")
    assert e3.value.error_code == ErrorCode.BLOCKED_BY_GUARD
    assert fake_gh not in e3.value.message

    elapsed = time.monotonic() - t0
    assert elapsed < 2.0

    st = limiter.get_status()
    assert st["ask_chat_used"] == 0
    assert st["deep_research_used"] == 0
    assert st["last_error"]["code"] == ErrorCode.BLOCKED_BY_GUARD.value
    assert fake_gh not in st["last_error"]["message"]
    assert fake.generate_calls == []
    assert fake.chat_calls == []
    assert fake.plan_calls == []


# -----------------------------
# 4. SessionJanitor 7 天清理、无 Cookie 容错、周期调度与权限加固测试
# -----------------------------


async def test_janitor_cleans_8d_expired_preserves_3d_and_local_reports_without_quota(
    tmp_path: Path,
) -> None:
    """8 天前 chat 与 deep_research 会话被清理（保留本地报告），3 天前保留，零配额消耗且幂等。"""
    fake = FakePhase3Client()
    settings, limiter, _, service, tasks, redactor = _build_stack(
        tmp_path, fake, min_interval=0.0, session_ttl_days=7
    )

    now = datetime(2026, 12, 20, 12, 0, 0, tzinfo=timezone.utc)
    ts_8d = (now - timedelta(days=8)).isoformat()
    ts_3d = (now - timedelta(days=3)).isoformat()

    # 预置 sessions.json（1 个 8 天前过期 + 1 个 3 天前有效）
    settings.sessions_file.write_text(
        json.dumps(
            {
                "version": 1,
                "sessions": {
                    "s_old_8d": {
                        "session_id": "s_old_8d",
                        "cid": "c_chat_old_8d",
                        "created_at": ts_8d,
                        "updated_at": ts_8d,
                        "turns": 2,
                    },
                    "s_fresh_3d": {
                        "session_id": "s_fresh_3d",
                        "cid": "c_chat_fresh_3d",
                        "created_at": ts_3d,
                        "updated_at": ts_3d,
                        "turns": 1,
                    },
                },
            }
        ),
        encoding="utf-8",
    )

    # 预置 reports 与 tasks.json（1 个 8 天前已完成任务 + 1 个 3 天前任务）
    settings.reports_dir.mkdir(parents=True, exist_ok=True)
    old_report = settings.reports_dir / "dr_old_8d.md"
    old_report.write_text("# 过期会话的本地完整报告\n\n必须保留。\n", encoding="utf-8")

    settings.tasks_file.write_text(
        json.dumps(
            {
                "version": 1,
                "tasks": {
                    "dr_old_8d": {
                        "task_id": "dr_old_8d",
                        "topic": "旧调研",
                        "cid": "c_dr_old_8d",
                        "status": "completed",
                        "created_at": ts_8d,
                        "updated_at": ts_8d,
                        "completed_at": ts_8d,
                        "report_path": str(old_report),
                        "summary": "旧调研摘要",
                        "source_count": 3,
                        "cleaned_at": None,
                    },
                    "dr_fresh_3d": {
                        "task_id": "dr_fresh_3d",
                        "topic": "新调研",
                        "cid": "c_dr_fresh_3d",
                        "status": "running",
                        "created_at": ts_3d,
                        "updated_at": ts_3d,
                        "completed_at": None,
                        "report_path": None,
                        "summary": None,
                        "source_count": 0,
                        "cleaned_at": None,
                    },
                },
            }
        ),
        encoding="utf-8",
    )

    janitor = SessionJanitor(
        settings=settings,
        service=service,
        tasks=tasks,
        limiter=limiter,
        redactor=redactor,
        now_provider=lambda: now,
    )
    st1 = await janitor.run_once(now=now)

    assert st1["runs_count"] == 1
    assert st1["last_cleaned_chat_sessions"] == 1
    assert st1["last_cleaned_research_tasks"] == 1
    assert st1["total_cleaned_chat_sessions"] == 1
    assert st1["total_cleaned_research_tasks"] == 1
    assert st1["last_skipped_reason"] is None
    assert st1["last_error"] is None

    # 校验远端仅删除了 8 天前的两个 cid，未删 3 天前的
    assert fake.deleted_cids == ["c_chat_old_8d", "c_dr_old_8d"]

    # 校验 sessions.json 仅保留 s_fresh_3d
    sessions_after = json.loads(settings.sessions_file.read_text(encoding="utf-8"))["sessions"]
    assert "s_old_8d" not in sessions_after
    assert "s_fresh_3d" in sessions_after

    # 校验 tasks.json 中 dr_old_8d 标记 cleaned_at 且 cid 清空，但本地报告保留且缓存可读
    tasks_after = json.loads(settings.tasks_file.read_text(encoding="utf-8"))["tasks"]
    assert tasks_after["dr_old_8d"]["cleaned_at"] is not None
    assert tasks_after["dr_old_8d"]["cid"] == ""
    assert old_report.is_file()
    assert "必须保留" in old_report.read_text(encoding="utf-8")
    assert tasks_after["dr_fresh_3d"]["cleaned_at"] is None
    assert tasks_after["dr_fresh_3d"]["cid"] == "c_dr_fresh_3d"

    # 清理后仍可零网络读取本地缓存报告
    cached = await tasks.get_result("dr_old_8d")
    assert cached["ok"] is True
    assert cached["status"] == "completed"
    assert cached["report_path"] == str(old_report)
    assert fake.fetch_calls == []

    # 校验零每日配额消耗
    lim = limiter.get_status()
    assert lim["ask_chat_used"] == 0
    assert lim["deep_research_used"] == 0

    # 二次运行幂等：不再重复删除
    st2 = await janitor.run_once(now=now)
    assert st2["runs_count"] == 2
    assert st2["last_cleaned_chat_sessions"] == 0
    assert st2["last_cleaned_research_tasks"] == 0
    assert fake.deleted_cids == ["c_chat_old_8d", "c_dr_old_8d"]

    # status 透出 janitor 状态
    svc_status = await service.status(
        task_counts=tasks.get_task_counts(),
        janitor_status=janitor.get_status(),
    )
    assert svc_status["ok"] is True
    assert svc_status["janitor"]["total_cleaned_chat_sessions"] == 1
    assert svc_status["janitor"]["total_cleaned_research_tasks"] == 1


async def test_janitor_handles_missing_cookies_gracefully_and_schedules_periodically(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """无 Cookie 时 janitor 绝不崩溃且保留待清记录；周期调度与优雅关闭工作正常并触发权限加固。"""
    settings, limiter, _, service, tasks, redactor = _build_stack(
        tmp_path, with_cookies=False, min_interval=0.0, session_ttl_days=7
    )

    now = datetime(2026, 12, 20, 12, 0, 0, tzinfo=timezone.utc)
    ts_9d = (now - timedelta(days=9)).isoformat()
    settings.sessions_file.write_text(
        json.dumps(
            {
                "version": 1,
                "sessions": {
                    "s_wait_login": {
                        "session_id": "s_wait_login",
                        "cid": "c_wait_login",
                        "created_at": ts_9d,
                        "updated_at": ts_9d,
                        "turns": 1,
                    }
                },
            }
        ),
        encoding="utf-8",
    )

    hardened_dirs: list[Path] = []
    hardened_files: list[Path] = []
    import gemini_web_mcp.janitor as janitor_mod

    orig_ensure_dir = janitor_mod.ensure_secure_dir
    orig_secure_file = janitor_mod.secure_file

    def _spy_dir(p: Path) -> Path:
        hardened_dirs.append(Path(p))
        return orig_ensure_dir(p)

    def _spy_file(p: Path) -> None:
        hardened_files.append(Path(p))
        orig_secure_file(p)

    monkeypatch.setattr(janitor_mod, "ensure_secure_dir", _spy_dir)
    monkeypatch.setattr(janitor_mod, "secure_file", _spy_file)

    janitor = SessionJanitor(
        settings=settings,
        service=service,
        tasks=tasks,
        limiter=limiter,
        redactor=redactor,
        interval_seconds=0.05,
        now_provider=lambda: now,
    )
    janitor.start()
    try:
        # 等待至少 2 轮周期运行（含启动立即执行 1 次）
        deadline = time.monotonic() + 3.0
        while janitor.get_status()["runs_count"] < 2 and time.monotonic() < deadline:
            await asyncio.sleep(0.03)
        st = janitor.get_status()
        assert st["running"] is True
        assert st["runs_count"] >= 2
        assert st["last_skipped_reason"] == ErrorCode.AUTH_EXPIRED.value
    finally:
        await janitor.stop()

    assert janitor.get_status()["running"] is False

    # 无 Cookie 时跳过远端删除，本地记录应保留待下次登录补清
    stored = json.loads(settings.sessions_file.read_text(encoding="utf-8"))["sessions"]
    assert "s_wait_login" in stored

    # 验证权限加固覆盖了 3 个核心目录与已有 sessions.json
    assert settings.home_dir in hardened_dirs
    assert settings.cache_dir in hardened_dirs
    assert settings.reports_dir in hardened_dirs
    assert settings.sessions_file in hardened_files

    if os.name == "posix":
        assert (settings.home_dir.stat().st_mode & 0o777) == 0o700
        assert (settings.sessions_file.stat().st_mode & 0o777) == 0o600


# -----------------------------
# 5. 修复 #43 并发写竞态：tasks.json 与 sessions.json 并发写零丢失
# -----------------------------


async def test_tasks_and_sessions_concurrent_writes_lose_no_updates(tmp_path: Path) -> None:
    """验证 get_result 与 mark_cleaned_async 并发、chat 与 remove_session_record 并发时均零丢失更新。"""
    fake = FakePhase3Client()
    settings, _, _, service, tasks, _ = _build_stack(tmp_path, fake, min_interval=0.0)

    # --- 场景 A：tasks.json 并发（get_result 进行中，janitor 同时标记另一过期任务为已清理）---
    now_iso = datetime.now(timezone.utc).isoformat(timespec="seconds")
    old_iso = (datetime.now(timezone.utc) - timedelta(days=10)).isoformat(timespec="seconds")
    settings.tasks_file.write_text(
        json.dumps(
            {
                "version": 1,
                "tasks": {
                    "dr_inflight": {
                        "task_id": "dr_inflight",
                        "topic": "进行中任务",
                        "cid": "c_dr_inflight",
                        "plan_title": "进行中计划",
                        "status": "running",
                        "created_at": now_iso,
                        "updated_at": now_iso,
                        "cleaned_at": None,
                    },
                    "dr_expired": {
                        "task_id": "dr_expired",
                        "topic": "旧任务",
                        "cid": "c_dr_expired",
                        "plan_title": "旧计划",
                        "status": "completed",
                        "created_at": old_iso,
                        "updated_at": old_iso,
                        "cleaned_at": None,
                    },
                },
            }
        ),
        encoding="utf-8",
    )

    entered_fetch = asyncio.Event()
    release_fetch = asyncio.Event()

    async def _slow_fetch(cid: str) -> Any:
        entered_fetch.set()
        await release_fetch.wait()
        doc = DeepResearchDocument(
            title="完成报告",
            content="完整正文内容。",
            sources=[Citation(id=1, title="S1", url="https://example.com/1")],
            ready=True,
        )
        return SimpleNamespace(text="", deep_research_document=doc)

    fake.on_fetch_latest = _slow_fetch

    poll_task = asyncio.create_task(tasks.get_result("dr_inflight"))
    await entered_fetch.wait()
    # 在 get_result 等待上游期间，模拟 janitor 并发标记 dr_expired 已清理
    cleaned_ok = await tasks.mark_cleaned_async("dr_expired")
    assert cleaned_ok is True
    release_fetch.set()
    poll_res = await poll_task
    assert poll_res["ok"] is True
    assert poll_res["status"] == "completed"

    final_tasks = json.loads(settings.tasks_file.read_text(encoding="utf-8"))["tasks"]
    assert final_tasks["dr_inflight"]["status"] == "completed"
    assert final_tasks["dr_expired"]["cleaned_at"] is not None
    assert final_tasks["dr_expired"]["cid"] == ""

    # --- 场景 B：sessions.json 并发（chat 进行中，janitor 同时删除另一过期会话）---
    settings.sessions_file.write_text(
        json.dumps(
            {
                "version": 1,
                "sessions": {
                    "s_expired": {
                        "session_id": "s_expired",
                        "cid": "c_old",
                        "created_at": old_iso,
                        "updated_at": old_iso,
                        "turns": 1,
                    }
                },
            }
        ),
        encoding="utf-8",
    )

    entered_send = asyncio.Event()
    release_send = asyncio.Event()

    async def _slow_send(prompt: str) -> None:
        entered_send.set()
        await release_send.wait()

    fake.on_send_message = _slow_send

    chat_task = asyncio.create_task(service.chat("并发新会话消息", session_id="s_active"))
    await entered_send.wait()
    removed_ok = await service.remove_session_record("s_expired")
    assert removed_ok is True
    release_send.set()
    chat_res = await chat_task
    assert chat_res["ok"] is True

    final_sessions = json.loads(settings.sessions_file.read_text(encoding="utf-8"))["sessions"]
    assert "s_active" in final_sessions
    assert "s_expired" not in final_sessions


# -----------------------------
# 6. 真实 MCP stdio 子进程集成测试（PYTHONUTF8=1）
# -----------------------------


async def test_real_mcp_stdio_guard_blocks_secrets_and_status_exposes_janitor(
    tmp_path: Path,
) -> None:
    """通过真实 stdio 子进程验证 ask/chat/deep_research_start 密钥与敏感文件拦截及 status.janitor。"""
    from mcp import ClientSession, StdioServerParameters, stdio_client

    project_root = Path(__file__).resolve().parents[1]
    isolated_home = tmp_path / "phase3_stdio_home"
    isolated_home.mkdir(parents=True, exist_ok=True)
    stderr_log_path = tmp_path / "phase3_stdio_stderr.log"

    env_file = tmp_path / ".env"
    env_file.write_text("APP_ENV=test\n", encoding="utf-8")

    env = dict(os.environ)
    env["GEMINI_WEB_HOME"] = str(isolated_home)
    env["PYTHONUTF8"] = "1"
    env.pop("GEMINI_WEB_PROFILE", None)

    server_params = StdioServerParameters(
        command="uv",
        args=["run", "--project", str(project_root), "--frozen", "gemini-web-mcp"],
        env=env,
    )

    fake_aws = _s("AKIA", "IOSFODNN7EXAMPLE")
    fake_gh = _s("ghp_", "StdioFakeSecretToken0123456789abcdef")
    fake_pem = _s("-----BEGIN ", "RSA PRIVATE KEY-----\nMIIEowIBAAKCAQEA...")

    with stderr_log_path.open("w+", encoding="utf-8") as errlog:
        async with stdio_client(server_params, errlog=errlog) as (read_stream, write_stream):
            async with ClientSession(read_stream, write_stream) as session:
                init_result = await session.initialize()
                assert init_result.server_info.name == "gemini-web"

                # 1. ask 传入假 AWS Key -> 在 AUTH_EXPIRED 之前被 BLOCKED_BY_GUARD 拦截且不回显明文
                ask_res = _extract_tool_json(
                    await session.call_tool("ask", {"prompt": f"请检查密钥 {fake_aws}"})
                )
                assert ask_res["ok"] is False
                assert ask_res["error_code"] == ErrorCode.BLOCKED_BY_GUARD.value
                assert ask_res["details"]["rule"] == "aws_credentials"
                assert fake_aws not in json.dumps(ask_res, ensure_ascii=False)

                # 2. ask 传入 .env 敏感文件 -> BLOCKED_BY_GUARD
                env_res = _extract_tool_json(
                    await session.call_tool("ask", {"prompt": "读取配置", "files": [str(env_file)]})
                )
                assert env_res["ok"] is False
                assert env_res["error_code"] == ErrorCode.BLOCKED_BY_GUARD.value
                assert env_res["details"]["rule"] == "sensitive_filename"

                # 3. chat 传入假 GitHub Token -> BLOCKED_BY_GUARD 且不回显明文
                chat_res = _extract_tool_json(
                    await session.call_tool("chat", {"message": f"token={fake_gh}"})
                )
                assert chat_res["ok"] is False
                assert chat_res["error_code"] == ErrorCode.BLOCKED_BY_GUARD.value
                assert chat_res["details"]["rule"] == "github_token"
                assert fake_gh not in json.dumps(chat_res, ensure_ascii=False)

                # 4. deep_research_start 传入假私钥块 -> BLOCKED_BY_GUARD 且不回显明文
                dr_res = _extract_tool_json(
                    await session.call_tool("deep_research_start", {"topic": f"分析 {fake_pem}"})
                )
                assert dr_res["ok"] is False
                assert dr_res["error_code"] == ErrorCode.BLOCKED_BY_GUARD.value
                assert dr_res["details"]["rule"] == "private_key_block"
                assert "MIIEowIBAAKCAQEA" not in json.dumps(dr_res, ensure_ascii=False)

                # 5. status 透出 janitor 脱敏状态，且上述拦截零配额消耗
                status_res = _extract_tool_json(await session.call_tool("status", {}))
                assert status_res["ok"] is False
                assert status_res["error_code"] == ErrorCode.AUTH_EXPIRED.value
                assert status_res["local_limits"]["ask_chat_used"] == 0
                assert status_res["local_limits"]["deep_research_used"] == 0
                assert "janitor" in status_res
                assert status_res["janitor"]["session_ttl_days"] == 7
                assert status_res["janitor"]["last_error"] is None

    stderr_text = stderr_log_path.read_text(encoding="utf-8", errors="replace")
    assert "Traceback" not in stderr_text
    assert "UnicodeDecodeError" not in stderr_text
    assert fake_aws not in stderr_text
    assert fake_gh not in stderr_text
    assert "MIIEowIBAAKCAQEA" not in stderr_text
