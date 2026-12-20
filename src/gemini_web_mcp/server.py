"""gemini-web Antigravity 插件 MCP stdio 服务端入口（基于 mcp==2.4.0 MCPServer）。

安全与协议约束：
- 启动最优先配置 loguru 与 stdlib logging 仅输出脱敏日志至 sys.stderr，严禁向 sys.stdout 写入任何非 JSON-RPC 内容。
- 所有工具统一返回结构化 JSON 字典，并捕获全部异常为脱敏错误码响应，绝不暴露原始 Cookie 或堆栈敏感信息。
"""

from __future__ import annotations

import argparse
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any

from gemini_web_mcp import __version__
from gemini_web_mcp.config import (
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

from gemini_web_mcp.client import GeminiWebService  # noqa: E402
from gemini_web_mcp.guard import ContentGuard  # noqa: E402
from gemini_web_mcp.janitor import SessionJanitor  # noqa: E402
from gemini_web_mcp.limiter import RateLimiter  # noqa: E402
from gemini_web_mcp.tasks import DeepResearchManager  # noqa: E402


@dataclass
class AppContext:
    """MCPServer lifespan 托管的服务上下文。"""

    settings: Settings
    limiter: RateLimiter
    guard: ContentGuard
    service: GeminiWebService
    tasks: DeepResearchManager
    janitor: SessionJanitor
    redactor: SecretRedactor


@asynccontextmanager
async def app_lifespan(_server: MCPServer[AppContext]) -> AsyncIterator[AppContext]:
    """初始化配置、限流器、安全拦截器、核心服务、任务管理与后台清理器，退出时优雅关闭。"""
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
    ctx = AppContext(
        settings=settings,
        limiter=limiter,
        guard=guard,
        service=service,
        tasks=tasks,
        janitor=janitor,
        redactor=_redactor,
    )
    janitor.start()
    try:
        yield ctx
    finally:
        await janitor.stop()
        await service.close()


# log_level=None 防止 MCP SDK 内部 configure_logging 覆盖我们的脱敏 stderr 配置
mcp: MCPServer[AppContext] = MCPServer(
    name="gemini-web",
    version=__version__,
    instructions=(
        "通过专用副账号访问网页端 Gemini（gemini.google.com）的轻量工具服务。"
        "提供单轮无痕问答 ask、多轮持久化会话 chat、两段式异步深度调研 "
        "deep_research_start / deep_research_result 以及状态与额度查询 status。"
    ),
    lifespan=app_lifespan,
    log_level=None,
)


def _get_app_context(ctx: Context[AppContext, Any]) -> AppContext:
    return ctx.request_context.lifespan_context


def _handle_tool_exception(exc: Exception, app: AppContext) -> dict[str, Any]:
    """统一捕获工具异常，输出脱敏后的结构化错误字典。"""
    if isinstance(exc, GeminiWebMCPError):
        return exc.to_dict()
    safe_msg = app.redactor.redact(f"{type(exc).__name__}: {exc}")
    app.limiter.record_error(ErrorCode.UPSTREAM_CHANGED.value, safe_msg)
    return GeminiWebMCPError(
        ErrorCode.UPSTREAM_CHANGED,
        f"工具执行发生未预期异常：{safe_msg}",
    ).to_dict()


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
