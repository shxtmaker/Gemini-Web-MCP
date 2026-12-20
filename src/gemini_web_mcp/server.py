"""gemini-web Antigravity 插件 MCP stdio 服务端入口（基于 mcp==2.4.0 MCPServer）。

安全与协议约束：
- 启动最优先配置 loguru 与 stdlib logging 仅输出脱敏日志至 sys.stderr，严禁向 sys.stdout 写入任何非 JSON-RPC 内容。
- 原 5 个核心工具（ask / chat / deep_research_start / deep_research_result / status）保持 100% 纯 JSON 契约向后兼容，不附加 UI 元数据。
- 新增可视化配置面板 MCP App 资源（ui://gemini-web/settings.html）、model 入口工具 open_settings 与 11 个严格隔离的 app-only 私有工具（_meta.ui.visibility == ["app"]）。
- 任何模型可见工具、常规快照、状态与错误响应均强制脱敏，绝不泄露 Cookie 或桥接 Token 明文。
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from pydantic import ValidationError

from gemini_web_mcp import __version__
from gemini_web_mcp.config import (
    SETTINGS_METADATA,
    ErrorCode,
    GeminiWebMCPError,
    SecretRedactor,
    Settings,
    configure_stderr_logging,
)

# 必须在导入/构造 MCPServer 与 gemini_webapi 前最先将日志重定向至脱敏 stderr
_redactor = SecretRedactor()
configure_stderr_logging(_redactor)

from mcp.server.mcpserver import Context, MCPServer  # noqa: E402

from gemini_web_mcp import cookie_io  # noqa: E402
from gemini_web_mcp.bridge import (  # noqa: E402
    BridgeError,
    BridgePortInUseError,
    LocalCookieBridge,
)
from gemini_web_mcp.client import GeminiWebService  # noqa: E402
from gemini_web_mcp.guard import ContentGuard  # noqa: E402
from gemini_web_mcp.janitor import SessionJanitor  # noqa: E402
from gemini_web_mcp.limiter import RateLimiter  # noqa: E402
from gemini_web_mcp.tasks import DeepResearchManager  # noqa: E402

logger = logging.getLogger(__name__)

# -----------------------------
# MCP App 资源与工具元数据契约
# -----------------------------

APP_URI = "ui://gemini-web/settings.html"
APP_MIME_TYPE = "text/html;profile=mcp-app"
APP_RESOURCE_META: dict[str, Any] = {"ui": {"prefersBorder": False}}

OPEN_SETTINGS_META: dict[str, Any] = {
    "ui": {"resourceUri": APP_URI},
    "com.google.antigravity/ui": {
        "entrypoints": [
            {"type": "aux_pane", "title": "Gemini Web 配置"},
            {"type": "global", "title": "Gemini Web 配置"},
        ]
    },
}

APP_ONLY_META: dict[str, Any] = {"ui": {"visibility": ["app"]}}

_DEFAULT_APP_HTML_PATH = Path(__file__).resolve().parent / "ui" / "app.html"
_MAX_IMPORT_FILE_BYTES = 1024 * 1024  # 1 MiB 导入文件安全上限
_PAIRING_CLIPBOARD_CLEAR_SECONDS = 60.0

# 基于 Step 1 审计结论：MCP App 的 tools/call 保持可审计，须引导用户优先使用服务端直读路径
_AUDIT_NOTICE_TEXT = (
    "安全提示：Antigravity 中 MCP App 发起的 tools/call 参数保持可审计并可能被宿主记录。"
    "导入 Cookie 请优先使用「从本机剪贴板安全导入」「本地文件路径直读」或「浏览器扩展本地桥接」"
    "（明文均不经面板 iframe 与工具参数）；手动粘贴文本仅作次选兜底。"
    "配对串复制同样由服务端直写系统剪贴板，并在 60 秒后若内容未变动时自动清空。"
)

_PLACEHOLDER_APP_HTML = """<!doctype html>
<html lang="zh-CN">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>Gemini Web 配置面板</title>
</head>
<body style="font-family:var(--font-sans, system-ui, sans-serif);background:var(--color-background-primary, #fff);color:var(--color-text-primary, #1f1f1f);padding:24px;line-height:1.6;">
  <h2>Gemini Web 配置面板尚未构建</h2>
  <p>未找到预构建面板文件 <code>src/gemini_web_mcp/ui/app.html</code>。</p>
  <p>请在仓库根目录运行 <code>npm --prefix frontend run build</code>，或通过环境变量 <code>GEMINI_WEB_APP_HTML</code> 指定本地 HTML 路径后重新打开面板。</p>
</body>
</html>
"""


def _load_settings_app_html() -> str:
    """加载 MCP App 单文件 HTML（优先支持 GEMINI_WEB_APP_HTML 热刷新，缺失时返回清晰占位页）。"""
    env_override = os.environ.get("GEMINI_WEB_APP_HTML", "").strip()
    if env_override:
        override_path = Path(env_override).expanduser()
        if override_path.is_file():
            try:
                content = override_path.read_text(encoding="utf-8")
                if content.strip():
                    return content
            except OSError as exc:
                safe_err = _redactor.redact(str(exc))
                logger.warning("读取 GEMINI_WEB_APP_HTML 失败：%s", safe_err)
        else:
            logger.warning("GEMINI_WEB_APP_HTML 指定的文件不存在：%s", override_path.name)

    if _DEFAULT_APP_HTML_PATH.is_file():
        try:
            content = _DEFAULT_APP_HTML_PATH.read_text(encoding="utf-8")
            if content.strip():
                return content
        except OSError as exc:
            safe_err = _redactor.redact(str(exc))
            logger.warning("读取内置面板 HTML 失败：%s", safe_err)

    return _PLACEHOLDER_APP_HTML


@dataclass
class AppContext:
    """MCPServer lifespan 托管的服务上下文。"""

    settings: Settings
    limiter: RateLimiter
    guard: ContentGuard
    service: GeminiWebService
    tasks: DeepResearchManager
    janitor: SessionJanitor
    bridge: LocalCookieBridge
    redactor: SecretRedactor
    background_tasks: set[asyncio.Task[Any]] = field(default_factory=set)
    clipboard_clear_task: asyncio.Task[Any] | None = None


@asynccontextmanager
async def app_lifespan(_server: MCPServer[AppContext]) -> AsyncIterator[AppContext]:
    """初始化配置、限流器、安全拦截器、核心服务、任务管理、后台清理器与本地桥接器（默认关闭）。"""
    configure_stderr_logging(_redactor)
    settings = Settings.load()
    limiter = RateLimiter(settings=settings, redactor=_redactor)
    guard = ContentGuard(redactor=_redactor)
    service = GeminiWebService(
        settings=settings,
        limiter=limiter,
        redactor=_redactor,
        guard=guard,
    )
    tasks = DeepResearchManager(
        settings=settings,
        service=service,
        limiter=limiter,
        redactor=_redactor,
        guard=guard,
    )
    janitor = SessionJanitor(
        settings=settings,
        service=service,
        tasks=tasks,
        limiter=limiter,
        redactor=_redactor,
    )
    # 本地同步通道默认关闭，绝不在启动时自动监听端口
    bridge = LocalCookieBridge(
        settings=settings,
        redactor=_redactor,
        on_sync_cookies=service.save_and_verify_cookies,
    )
    ctx = AppContext(
        settings=settings,
        limiter=limiter,
        guard=guard,
        service=service,
        tasks=tasks,
        janitor=janitor,
        bridge=bridge,
        redactor=_redactor,
    )
    janitor.start()
    try:
        yield ctx
    finally:
        # 优先取消并等待未完成的剪贴板清空等后台任务
        pending_bg = [t for t in list(ctx.background_tasks) if not t.done()]
        for task in pending_bg:
            task.cancel()
        if pending_bg:
            await asyncio.gather(*pending_bg, return_exceptions=True)
        ctx.background_tasks.clear()
        ctx.clipboard_clear_task = None

        await bridge.stop(reason="server_shutdown")
        await janitor.stop()
        await service.close()


# log_level=None 防止 MCP SDK 内部 configure_logging 覆盖我们的脱敏 stderr 配置
mcp: MCPServer[AppContext] = MCPServer(
    name="gemini-web",
    version=__version__,
    instructions=(
        "通过专用副账号访问网页端 Gemini（gemini.google.com）的轻量工具服务。"
        "提供单轮无痕问答 ask、多轮持久化会话 chat、两段式异步深度调研 "
        "deep_research_start / deep_research_result、状态与额度查询 status，"
        "以及可视化配置与 Cookie 同步面板入口 open_settings。"
    ),
    lifespan=app_lifespan,
    log_level=None,
)


def _get_app_context(ctx: Context[AppContext, Any]) -> AppContext:
    return ctx.request_context.lifespan_context


def _handle_tool_exception(exc: Exception, app: AppContext) -> dict[str, Any]:
    """统一捕获工具异常，输出脱敏后的结构化错误字典。"""
    if isinstance(exc, GeminiWebMCPError):
        return exc.to_dict(app.redactor)
    safe_msg = app.redactor.redact(f"{type(exc).__name__}: {exc}")
    app.limiter.record_error(ErrorCode.UPSTREAM_CHANGED.value, safe_msg)
    return GeminiWebMCPError(
        ErrorCode.UPSTREAM_CHANGED,
        f"工具执行发生未预期异常：{safe_msg}",
    ).to_dict(app.redactor)


def _build_panel_snapshot(
    app: AppContext,
    *,
    section: str | None = None,
) -> dict[str, Any]:
    """构造零网络、全脱敏的配置面板快照字典（绝不包含任何 Cookie 或 Token 明文）。"""
    local_limits = dict(app.limiter.get_status())
    local_limits["ask_chat_remaining"] = max(
        0,
        int(local_limits.get("ask_chat_limit", 0)) - int(local_limits.get("ask_chat_used", 0)),
    )
    local_limits["deep_research_remaining"] = max(
        0,
        int(local_limits.get("deep_research_limit", 0))
        - int(local_limits.get("deep_research_used", 0)),
    )

    task_counts = app.tasks.get_task_counts()
    active_sessions_count = len(app.service._load_sessions_store())

    online_status = dict(app.service.get_cached_online_status())
    online_status["client_dirty"] = bool(online_status.get("pending_reload", False))
    online_status["checked_at"] = online_status.get("verified_at")

    snapshot: dict[str, Any] = {
        "ok": True,
        "version": __version__,
        "home_dir": str(app.settings.home_dir),
        "cookies_file": str(app.settings.cookies_file),
        "cookies_local": app.service.get_cookies_file_status(),
        "online_status": online_status,
        "local_limits": local_limits,
        "active_sessions_count": active_sessions_count,
        "pending_tasks_count": int(task_counts.get("pending_tasks_count", 0)),
        "completed_tasks_count": int(task_counts.get("completed_tasks_count", 0)),
        "janitor": app.janitor.get_status(),
        "bridge": app.bridge.get_status(),
        "settings": app.settings.to_public_dict(),
        "env_overrides": app.settings.env_overrides(),
        "settings_metadata": [dict(item) for item in SETTINGS_METADATA],
        "audit_notice": _AUDIT_NOTICE_TEXT,
    }
    if section is not None:
        cleaned_section = section.strip()
        if cleaned_section:
            snapshot["section"] = cleaned_section
    return app.redactor.redact_value(snapshot)


def _cancel_clipboard_clear_task(app: AppContext) -> None:
    """取消已存在的配对串剪贴板定时清空任务（用于轮换 Token 或重新复制）。"""
    prev = app.clipboard_clear_task
    app.clipboard_clear_task = None
    if prev is not None and not prev.done():
        prev.cancel()


def _schedule_clipboard_auto_clear(
    app: AppContext,
    expected_text: str,
    delay_seconds: float,
) -> asyncio.Task[None]:
    """创建受管后台任务：延迟指定秒数后若系统剪贴板未被新内容覆盖则自动清空。"""
    _cancel_clipboard_clear_task(app)

    async def _worker() -> None:
        try:
            await asyncio.sleep(max(0.0, delay_seconds))
            await asyncio.to_thread(cookie_io.clear_clipboard_if_unchanged, expected_text)
        except asyncio.CancelledError:
            return
        except Exception as exc:
            safe_err = app.redactor.redact(f"{type(exc).__name__}: {exc}")
            logger.warning("配对串剪贴板自动清空失败：%s", safe_err)

    task = asyncio.create_task(_worker(), name="gemini-web-pairing-clipboard-clear")
    app.clipboard_clear_task = task
    app.background_tasks.add(task)

    def _cleanup(done_task: asyncio.Task[Any]) -> None:
        app.background_tasks.discard(done_task)
        if app.clipboard_clear_task is done_task:
            app.clipboard_clear_task = None

    task.add_done_callback(_cleanup)
    return task


# -----------------------------
# MCP App UI 资源
# -----------------------------


@mcp.resource(
    APP_URI,
    name="Gemini Web Settings",
    title="Gemini Web 配置面板",
    description="Gemini Web MCP 可视化配置与 Cookie 同步管理面板（单文件内联 HTML）。",
    mime_type=APP_MIME_TYPE,
    meta=APP_RESOURCE_META,
)
def settings_app_html() -> str:
    """提供 MCP App 配置面板单文件 HTML 资源（支持 GEMINI_WEB_APP_HTML 热刷新）。"""
    return _load_settings_app_html()


# -----------------------------
# 原有 5 个核心 MCP 工具（100% 保持纯 JSON 契约，不附带 UI meta）
# -----------------------------


@mcp.tool()
async def ask(
    prompt: str,
    model: str | None = None,
    files: list[str] | None = None,
    ctx: Context[AppContext, Any] | None = None,
) -> dict[str, Any]:
    """向网页端 Gemini 发起单轮无痕问答（用完即删，不污染网页端历史）。

    Args:
        prompt: 提问内容（严禁拼入源码密钥或凭据）。
        model: 可选模型档位，支持 "flash"、"pro"、"thinking"、"auto" 或精确模型名/ID；省略则使用副账号默认模型。
        files: 可选附件路径列表（仅限用户明确点名的本地文件路径）。
    """
    assert ctx is not None
    app = _get_app_context(ctx)
    try:
        return await app.service.ask(prompt=prompt, model=model, files=files)
    except Exception as exc:
        return _handle_tool_exception(exc, app)


@mcp.tool()
async def chat(
    message: str,
    session_id: str | None = None,
    model: str | None = None,
    reset: bool = False,
    ctx: Context[AppContext, Any] | None = None,
) -> dict[str, Any]:
    """与网页端 Gemini 进行多轮持久化对话（支持跨重启按 session_id 续接）。

    Args:
        message: 本轮发送的消息内容。
        session_id: 可选会话 ID；省略则创建新会话并返回新 session_id。
        model: 可选模型档位（"flash" / "pro" / "thinking" / "auto" 或精确模型名/ID）。
        reset: 为 True 时删除该 session_id 对应的旧网页会话并重新开始。
    """
    assert ctx is not None
    app = _get_app_context(ctx)
    try:
        return await app.service.chat(
            message=message,
            session_id=session_id,
            model=model,
            reset=reset,
        )
    except Exception as exc:
        return _handle_tool_exception(exc, app)


@mcp.tool()
async def deep_research_start(
    topic: str,
    model: str | None = None,
    ctx: Context[AppContext, Any] | None = None,
) -> dict[str, Any]:
    """发起两段式异步 Deep Research 研究任务并持久化追踪句柄（支持 MCP 重启后取回报告）。

    Args:
        topic: 研究主题或调研问题（严禁拼入源码密钥或凭据）。
        model: 可选模型档位（"flash" / "pro" / "thinking" / "auto" 或精确模型名/ID）。
    """
    assert ctx is not None
    app = _get_app_context(ctx)
    try:
        return await app.tasks.start(topic=topic, model=model)
    except Exception as exc:
        return _handle_tool_exception(exc, app)


@mcp.tool()
async def deep_research_result(
    task_id: str,
    ctx: Context[AppContext, Any] | None = None,
) -> dict[str, Any]:
    """查询 Deep Research 任务进度；完成后将完整 Markdown 报告落盘本地并仅返回精简摘要与路径。

    Args:
        task_id: 由 deep_research_start 返回的任务 ID（如 "dr_..."）。
    """
    assert ctx is not None
    app = _get_app_context(ctx)
    try:
        return await app.tasks.get_result(task_id=task_id)
    except Exception as exc:
        return _handle_tool_exception(exc, app)


@mcp.tool()
async def status(
    ctx: Context[AppContext, Any] | None = None,
) -> dict[str, Any]:
    """查询副账号 Cookie 有效性、可用模型、上游额度、任务数、今日本地限流用量及最近错误（不消耗配额）。"""
    assert ctx is not None
    app = _get_app_context(ctx)
    try:
        return await app.service.status(
            task_counts=app.tasks.get_task_counts(),
            janitor_status=app.janitor.get_status(),
        )
    except Exception as exc:
        return _handle_tool_exception(exc, app)


# -----------------------------
# Model 可见配置面板入口工具（支持 aux_pane 与 global 零参启动）
# -----------------------------


@mcp.tool(
    name="open_settings",
    title="Gemini Web 配置",
    meta=OPEN_SETTINGS_META,
)
async def open_settings(
    section: str | None = None,
    ctx: Context[AppContext, Any] | None = None,
) -> dict[str, Any]:
    """打开 Gemini Web 可视化配置面板（Cookie 导入/校验、浏览器扩展桥接配对、运行参数编辑）。

    Args:
        section: 可选初始分区，支持 "diagnostics"、"cookies"、"bridge"、"settings"；省略则默认展示诊断页。
    """
    assert ctx is not None
    app = _get_app_context(ctx)
    try:
        return _build_panel_snapshot(app, section=section)
    except Exception as exc:
        return _handle_tool_exception(exc, app)


# -----------------------------
# App-Only 私有工具组（严格声明 visibility: ["app"]，主模型不可见）
# -----------------------------


@mcp.tool(meta=APP_ONLY_META)
async def app_get_snapshot(
    ctx: Context[AppContext, Any] | None = None,
) -> dict[str, Any]:
    """【仅面板调用】获取完整脱敏面板快照（零网络请求，不含任何 Cookie 或 Token 明文）。"""
    assert ctx is not None
    app = _get_app_context(ctx)
    try:
        return _build_panel_snapshot(app)
    except Exception as exc:
        return _handle_tool_exception(exc, app)


@mcp.tool(meta=APP_ONLY_META)
async def app_verify_cookies(
    ctx: Context[AppContext, Any] | None = None,
) -> dict[str, Any]:
    """【仅面板调用】主动在线校验当前副账号 Cookie 有效性，并返回脱敏结果与最新运行状态。"""
    assert ctx is not None
    app = _get_app_context(ctx)
    try:
        result = await app.service.verify_cookies_online(force=True)
        payload = dict(result)
        payload["cookie_valid"] = bool(result.get("online_verified", False))
        payload["snapshot"] = _build_panel_snapshot(app)
        return app.redactor.redact_value(payload)
    except Exception as exc:
        return _handle_tool_exception(exc, app)


@mcp.tool(meta=APP_ONLY_META)
async def app_import_cookies_clipboard(
    allow_partial: bool = False,
    clear_clipboard_after: bool = True,
    ctx: Context[AppContext, Any] | None = None,
) -> dict[str, Any]:
    """【仅面板调用】服务端直接读取本机系统剪贴板导入 Cookie（明文不经面板与工具参数），可选成功后清空剪贴板。"""
    assert ctx is not None
    app = _get_app_context(ctx)
    try:
        try:
            raw_text = await asyncio.to_thread(cookie_io.read_clipboard)
        except (RuntimeError, OSError) as exc:
            return {
                "ok": False,
                "saved": False,
                "clipboard_cleared": False,
                "error_code": "CLIPBOARD_UNAVAILABLE",
                "error": app.redactor.redact(str(exc)),
            }

        if not raw_text or not raw_text.strip():
            return {
                "ok": False,
                "saved": False,
                "clipboard_cleared": False,
                "error_code": "CLIPBOARD_EMPTY",
                "error": "系统剪贴板为空，请先复制 Cookie（支持 cURL / Raw Headers / Cookie-Editor JSON / 裸串）后重试。",
            }

        try:
            res = await app.service.save_and_verify_cookies(
                raw_text,
                allow_partial=allow_partial,
                source_label="clipboard",
            )
        except ValueError as exc:
            return {
                "ok": False,
                "saved": False,
                "clipboard_cleared": False,
                "error_code": "INVALID_COOKIES",
                "error": app.redactor.redact(str(exc)),
            }

        clipboard_cleared = False
        if res.get("saved") and clear_clipboard_after:
            try:
                clipboard_cleared = await asyncio.to_thread(
                    cookie_io.clear_clipboard_if_unchanged,
                    raw_text,
                )
            except Exception:
                clipboard_cleared = False

        payload = dict(res)
        payload["clipboard_cleared"] = clipboard_cleared
        payload["snapshot"] = _build_panel_snapshot(app)
        return app.redactor.redact_value(payload)
    except Exception as exc:
        return _handle_tool_exception(exc, app)


@mcp.tool(meta=APP_ONLY_META)
async def app_import_cookies_file(
    file_path: str,
    allow_partial: bool = False,
    ctx: Context[AppContext, Any] | None = None,
) -> dict[str, Any]:
    """【仅面板调用】服务端按本地文件路径直读导入 Cookie（明文不经面板与工具参数）。"""
    assert ctx is not None
    app = _get_app_context(ctx)
    try:
        cleaned_path = (file_path or "").strip()
        if not cleaned_path:
            return {
                "ok": False,
                "saved": False,
                "error_code": "INVALID_PATH",
                "error": "请提供有效的本地 Cookie 文件路径。",
            }

        target = Path(cleaned_path).expanduser()
        if not target.is_file():
            return {
                "ok": False,
                "saved": False,
                "error_code": "FILE_NOT_FOUND",
                "error": f"目标文件不存在或不是常规文件：{target.name}",
            }

        try:
            file_size = target.stat().st_size
        except OSError as exc:
            return {
                "ok": False,
                "saved": False,
                "error_code": "FILE_READ_ERROR",
                "error": app.redactor.redact(f"无法读取文件信息：{exc}"),
            }

        if file_size > _MAX_IMPORT_FILE_BYTES:
            return {
                "ok": False,
                "saved": False,
                "error_code": "FILE_TOO_LARGE",
                "error": "Cookie 导入文件超过 1 MiB 安全上限，请确认选择的是正确的导出文件。",
            }

        try:
            raw_text = await asyncio.to_thread(target.read_text, encoding="utf-8-sig")
        except (OSError, UnicodeDecodeError) as exc:
            return {
                "ok": False,
                "saved": False,
                "error_code": "FILE_READ_ERROR",
                "error": app.redactor.redact(f"读取文件失败：{exc}"),
            }

        try:
            res = await app.service.save_and_verify_cookies(
                raw_text,
                allow_partial=allow_partial,
                source_label="file",
            )
        except ValueError as exc:
            return {
                "ok": False,
                "saved": False,
                "error_code": "INVALID_COOKIES",
                "error": app.redactor.redact(str(exc)),
            }

        payload = dict(res)
        payload["file_path"] = str(target)
        payload["snapshot"] = _build_panel_snapshot(app)
        return app.redactor.redact_value(payload)
    except Exception as exc:
        return _handle_tool_exception(exc, app)


@mcp.tool(meta=APP_ONLY_META)
async def app_import_cookies_text(
    raw_text: str,
    allow_partial: bool = False,
    ctx: Context[AppContext, Any] | None = None,
) -> dict[str, Any]:
    """【仅面板调用】文本粘贴次选导入 Cookie（不回显任何原始输入或明文）。"""
    assert ctx is not None
    app = _get_app_context(ctx)
    try:
        if not raw_text or not raw_text.strip():
            return {
                "ok": False,
                "saved": False,
                "error_code": "EMPTY_INPUT",
                "error": "Cookie 文本不能为空。",
            }

        try:
            res = await app.service.save_and_verify_cookies(
                raw_text,
                allow_partial=allow_partial,
                source_label="panel_text",
            )
        except ValueError as exc:
            return {
                "ok": False,
                "saved": False,
                "error_code": "INVALID_COOKIES",
                "error": app.redactor.redact(str(exc)),
            }

        payload = dict(res)
        payload["snapshot"] = _build_panel_snapshot(app)
        return app.redactor.redact_value(payload)
    except Exception as exc:
        return _handle_tool_exception(exc, app)


@mcp.tool(meta=APP_ONLY_META)
async def app_clear_cookies(
    ctx: Context[AppContext, Any] | None = None,
) -> dict[str, Any]:
    """【仅面板调用】清除本地 cookies.json 与缓存文件并重置底层客户端。"""
    assert ctx is not None
    app = _get_app_context(ctx)
    try:
        res = await app.service.clear_cookies()
        payload = dict(res)
        payload["deleted_cookies_file"] = bool(res.get("file_removed", False))
        payload["deleted_cache_count"] = int(res.get("cache_files_removed", 0))
        payload["message"] = "已清除本地 cookies.json 与缓存文件并重置客户端。"
        payload["snapshot"] = _build_panel_snapshot(app)
        return app.redactor.redact_value(payload)
    except Exception as exc:
        return _handle_tool_exception(exc, app)


@mcp.tool(meta=APP_ONLY_META)
async def app_bridge_control(
    action: str,
    mode: str | None = None,
    ctx: Context[AppContext, Any] | None = None,
) -> dict[str, Any]:
    """【仅面板调用】控制本地 127.0.0.1 扩展同步通道（start / stop / set_mode）。"""
    assert ctx is not None
    app = _get_app_context(ctx)
    try:
        act = (action or "").strip().lower()
        if act == "start":
            bridge_status = await app.bridge.start(mode=mode)
            msg = f"扩展同步通道已开启（仅监听 127.0.0.1:{bridge_status['port']}）。"
        elif act == "stop":
            bridge_status = await app.bridge.stop(reason="panel_stop")
            msg = "扩展同步通道已关闭。"
        elif act == "set_mode":
            if not mode or not mode.strip():
                return {
                    "ok": False,
                    "error_code": "INVALID_MODE",
                    "error": "切换关闭模式时必须指定 mode（auto_10m / once / manual）。",
                    "bridge": app.bridge.get_status(),
                }
            bridge_status = app.bridge.set_mode(mode.strip())
            msg = f"通道关闭模式已更新为 {bridge_status['mode']}。"
        else:
            return {
                "ok": False,
                "error_code": "INVALID_ACTION",
                "error": f"不支持的桥接操作：{action!r}，可选值：start、stop、set_mode。",
                "bridge": app.bridge.get_status(),
            }

        return app.redactor.redact_value(
            {
                "ok": True,
                "action": act,
                "message": msg,
                "bridge": bridge_status,
            }
        )
    except BridgePortInUseError as exc:
        return app.redactor.redact_value(
            {
                "ok": False,
                "error_code": exc.code,
                "error": str(exc),
                "port": exc.port,
                "bridge": app.bridge.get_status(),
            }
        )
    except (BridgeError, ValueError) as exc:
        return app.redactor.redact_value(
            {
                "ok": False,
                "error_code": getattr(exc, "code", "INVALID_ARGUMENT"),
                "error": app.redactor.redact(str(exc)),
                "bridge": app.bridge.get_status(),
            }
        )
    except Exception as exc:
        return _handle_tool_exception(exc, app)


@mcp.tool(meta=APP_ONLY_META)
async def app_copy_pairing_string(
    ctx: Context[AppContext, Any] | None = None,
) -> dict[str, Any]:
    """【仅面板调用】服务端直接将扩展配对 JSON 写入本机剪贴板，并在 60 秒后未变动时自动清空（返回值零 Token 明文）。"""
    assert ctx is not None
    app = _get_app_context(ctx)
    try:
        pairing = app.bridge.get_pairing_payload()
        pairing_text = json.dumps(pairing, ensure_ascii=False, separators=(",", ":"))

        try:
            copied = await asyncio.to_thread(cookie_io.write_clipboard, pairing_text)
        except Exception:
            copied = False

        bridge_status = app.bridge.get_status()
        if not copied:
            return app.redactor.redact_value(
                {
                    "ok": False,
                    "copied": False,
                    "error_code": "CLIPBOARD_UNAVAILABLE",
                    "error": (
                        "无法写入本机系统剪贴板（可能处于无头或受限环境），"
                        "请展开下方「无头/远程兜底：临时查看配对串」手动复制。"
                    ),
                    "bridge": bridge_status,
                }
            )

        clear_delay = float(_PAIRING_CLIPBOARD_CLEAR_SECONDS)
        _schedule_clipboard_auto_clear(app, pairing_text, clear_delay)
        auto_clear_int = max(1, int(round(clear_delay)))

        return app.redactor.redact_value(
            {
                "ok": True,
                "copied": True,
                "auto_clear_seconds": auto_clear_int,
                "url": pairing["url"],
                "token_fingerprint": bridge_status.get("token_fingerprint"),
                "bridge": bridge_status,
                "message": (
                    f"配对串已由服务端安全写入本机剪贴板，若剪贴板未被新内容覆盖，"
                    f"将在 {auto_clear_int} 秒后自动清空。"
                ),
            }
        )
    except Exception as exc:
        return _handle_tool_exception(exc, app)


@mcp.tool(meta=APP_ONLY_META)
async def app_get_pairing_info(
    ctx: Context[AppContext, Any] | None = None,
) -> dict[str, Any]:
    """【仅面板调用】无头/剪贴板不可用时的显式次选兜底：仅在用户主动点击时返回配对 JSON。"""
    assert ctx is not None
    app = _get_app_context(ctx)
    try:
        pairing = app.bridge.get_pairing_payload()
        pairing_text = json.dumps(pairing, ensure_ascii=False, separators=(",", ":"))
        bridge_status = app.bridge.get_status()
        return {
            "ok": True,
            "pairing_string": pairing_text,
            "payload": pairing,
            "url": pairing["url"],
            "token": pairing["token"],
            "token_fingerprint": bridge_status.get("token_fingerprint"),
            "bridge": bridge_status,
            "warning": (
                "配对串包含高权限本地同步令牌，请仅粘贴至本机浏览器扩展设置页，"
                "切勿分享给他人或发送到对话中；复制后请立即点击隐藏。"
            ),
        }
    except Exception as exc:
        return _handle_tool_exception(exc, app)


@mcp.tool(meta=APP_ONLY_META)
async def app_rotate_bridge_token(
    ctx: Context[AppContext, Any] | None = None,
) -> dict[str, Any]:
    """【仅面板调用】轮换 256-bit 扩展配对令牌并持久化，仅返回脱敏桥接状态（零 Token 明文）。"""
    assert ctx is not None
    app = _get_app_context(ctx)
    try:
        _cancel_clipboard_clear_task(app)
        bridge_status = app.bridge.rotate_token()
        return app.redactor.redact_value(
            {
                "ok": True,
                "bridge": bridge_status,
                "message": "配对令牌已轮换，旧令牌立即失效，请重新复制配对串并在浏览器扩展设置页更新。",
            }
        )
    except Exception as exc:
        return _handle_tool_exception(exc, app)


@mcp.tool(meta=APP_ONLY_META)
async def app_save_settings(
    updates: dict[str, Any],
    ctx: Context[AppContext, Any] | None = None,
) -> dict[str, Any]:
    """【仅面板调用】校验并保存常用运行参数至 config.json，并按分级规则热同步至各子模块。"""
    assert ctx is not None
    app = _get_app_context(ctx)
    try:
        try:
            result = app.service.apply_settings(
                updates,
                bridge_running=app.bridge.is_running,
                limiter=app.limiter,
                janitor=app.janitor,
                tasks=app.tasks,
            )
        except (ValueError, ValidationError) as exc:
            return {
                "ok": False,
                "error_code": "INVALID_SETTINGS",
                "error": app.redactor.redact(str(exc)),
            }

        # 同步最新有效配置至上下文与本地桥接器（未运行即时改端口，运行中保留旧绑定端口）
        app.settings = app.service.settings
        bridge_status = app.bridge.update_settings(app.service.settings)

        summary_parts: list[str] = []
        if result.get("immediate_applied"):
            summary_parts.append(f"已即时生效：{', '.join(result['immediate_applied'])}")
        if result.get("rebuild_queued"):
            summary_parts.append(f"将在下次重建客户端生效：{', '.join(result['rebuild_queued'])}")
        if result.get("restart_required"):
            summary_parts.append(f"需重启同步通道后生效：{', '.join(result['restart_required'])}")
        if result.get("env_overridden"):
            overridden_keys = list(result["env_overridden"].keys())
            summary_parts.append(f"已写入文件但当前被环境变量覆盖：{', '.join(overridden_keys)}")

        payload = dict(result)
        payload["bridge"] = bridge_status
        payload["message"] = "参数已保存。" + ("；".join(summary_parts) + "。" if summary_parts else "")
        payload["snapshot"] = _build_panel_snapshot(app)
        return app.redactor.redact_value(payload)
    except Exception as exc:
        return _handle_tool_exception(exc, app)


def build_cli_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="gemini-web-mcp",
        description="Antigravity gemini-web MCP stdio 服务端（专用副账号隔离模式）。",
    )
    parser.add_argument(
        "--version",
        action="version",
        version=f"%(prog)s {__version__}",
    )
    return parser


def main(argv: list[str] | None = None) -> None:
    """CLI 入口：解析 --help/--version 后以 stdio 模式运行 MCPServer。"""
    configure_stderr_logging(_redactor)
    parser = build_cli_parser()
    parser.parse_args(argv)
    mcp.run(transport="stdio")


if __name__ == "__main__":
    main()
