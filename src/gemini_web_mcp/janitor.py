"""7 天过期会话自动清理器与目录/文件权限周期加固守护模块。

职责：
1. 清理超过 `settings.session_ttl_days`（默认 7 天）的 `chat` 会话（`sessions.json`）与
   `deep_research` 任务会话（`tasks.json` 中存在 `cid` 且 `cleaned_at is None` 的记录）：
   - 远端删除经 `limiter.acquire_serial()` 执行（串行 + 冷却，绝不扣减每日配额）；
   - `chat` 删除成功后原子移除 `sessions.json` 过期项；`deep_research` 删除成功后调用
     `tasks.mark_cleaned_async(task_id)` 标记已清理，保留本地 `reports/<task_id>.md` 报告；
   - 若当前无有效 Cookie（`AUTH_EXPIRED`），绝不阻断或拖垮服务启动，记录脱敏状态并保留记录待下次登录再清。
2. 每次运行同步加固 `home_dir`、`cache_dir`、`reports_dir` 及已有数据文件权限
   （POSIX `0700`/`0600`；Windows `icacls` 移除继承仅授权当前用户），并在后台线程执行避免阻塞事件循环。
3. 启动时以非阻塞后台 `asyncio.Task` 立即执行一次，随后每 24 小时（默认 86400s，支持单测注入短间隔）
   周期运行，在 `app_lifespan` 退出时优雅取消。
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from datetime import datetime, timezone
from typing import Any

from gemini_web_mcp.client import GeminiWebService
from gemini_web_mcp.config import (
    ErrorCode,
    GeminiWebMCPError,
    SecretRedactor,
    Settings,
    ensure_secure_dir,
    secure_file,
)
from gemini_web_mcp.limiter import RateLimiter
from gemini_web_mcp.tasks import DeepResearchManager

logger = logging.getLogger(__name__)


def _now_dt() -> datetime:
    return datetime.now(timezone.utc).astimezone()


def _now_iso(now: datetime | None = None) -> str:
    return (now or _now_dt()).isoformat(timespec="seconds")


class SessionJanitor:
    """后台过期会话清理与权限加固调度器。"""

    def __init__(
        self,
        settings: Settings,
        service: GeminiWebService,
        tasks: DeepResearchManager,
        limiter: RateLimiter,
        redactor: SecretRedactor,
        *,
        interval_seconds: float = 86400.0,
        now_provider: Callable[[], datetime] | None = None,
    ) -> None:
        self.settings = settings
        self.service = service
        self.tasks = tasks
        self.limiter = limiter
        self.redactor = redactor
        self._interval_seconds = max(0.01, float(interval_seconds))
        self._now_provider: Callable[[], datetime] = now_provider or _now_dt

        self._run_lock = asyncio.Lock()
        self._task: asyncio.Task[None] | None = None

        # 脱敏运行状态统计（供 status 工具展示）
        self._runs_count: int = 0
        self._last_run_at: str | None = None
        self._last_cleaned_chat_sessions: int = 0
        self._last_cleaned_research_tasks: int = 0
        self._total_cleaned_chat_sessions: int = 0
        self._total_cleaned_research_tasks: int = 0
        self._last_skipped_reason: str | None = None
        self._last_error: str | None = None

    def update_settings(self, new_settings: Settings) -> None:
        """热更新后台清理器配置（即时生效 session_ttl_days 等参数）。"""
        self.settings = new_settings

    def _harden_storage_permissions_sync(self) -> int:
        """同步加固核心目录与已有数据文件权限（绝不记录含 1PSID 的缓存文件名）。"""
        hardened = 0
        for directory in (
            self.settings.home_dir,
            self.settings.cache_dir,
            self.settings.reports_dir,
        ):
            try:
                ensure_secure_dir(directory)
                hardened += 1
            except OSError:
                pass

        known_files = (
            self.settings.cookies_file,
            self.settings.sessions_file,
            self.settings.tasks_file,
            self.settings.usage_file,
            self.settings.config_file,
            self.settings.bridge_file,
        )
        for fp in known_files:
            if fp.is_file():
                try:
                    secure_file(fp)
                    hardened += 1
                except OSError:
                    pass

        if self.settings.cache_dir.is_dir():
            for cf in self.settings.cache_dir.glob(".cached_cookies_*.json"):
                if cf.is_file():
                    try:
                        secure_file(cf)
                        hardened += 1
                    except OSError:
                        pass

        if self.settings.reports_dir.is_dir():
            for rf in self.settings.reports_dir.glob("*.md"):
                if rf.is_file():
                    try:
                        secure_file(rf)
                        hardened += 1
                    except OSError:
                        pass

        return hardened

    async def run_once(self, *, now: datetime | None = None) -> dict[str, Any]:
        """执行单次权限加固与过期会话清理（并发安全，绝不抛出未捕获异常拖垮宿主）。"""
        async with self._run_lock:
            current_now = now or self._now_provider()
            cleaned_chats = 0
            cleaned_research = 0
            skipped_reason: str | None = None
            error_msg: str | None = None

            # 1. 在线程中加固目录与已有文件权限，避免 Windows icacls 阻塞事件循环
            try:
                await asyncio.to_thread(self._harden_storage_permissions_sync)
            except Exception as exc:
                safe = self.redactor.redact(f"{type(exc).__name__}: {exc}")
                error_msg = f"权限加固异常：{safe}"
                logger.warning("janitor %s", error_msg)

            # 2. 筛选过期 chat 会话与过期 deep_research 会话
            expired_chats = self.service.list_expired_sessions(now=current_now)
            expired_tasks = self.tasks.list_expired_tasks(now=current_now)

            # 2a. 先本地移除无 cid 的过期 chat 记录（无需访问远端）
            remote_chats: list[dict[str, Any]] = []
            for rec in expired_chats:
                sid = str(rec.get("session_id") or "").strip()
                cid = str(rec.get("cid") or "").strip()
                if not cid:
                    if sid and await self.service.remove_session_record(sid):
                        cleaned_chats += 1
                else:
                    remote_chats.append(rec)

            # 3. 仅在存在待清理远端 cid 时尝试确保客户端已登录（避免无过期项时触发无谓初始化）
            if remote_chats or expired_tasks:
                client_ready = False
                try:
                    await self.service.ensure_ready()
                    client_ready = True
                except GeminiWebMCPError as exc:
                    skipped_reason = exc.error_code.value
                    if exc.error_code == ErrorCode.AUTH_EXPIRED:
                        logger.info(
                            "janitor 跳过远端会话清理（当前未登录或 Cookie 已过期，待下次登录后自动补清）"
                        )
                    else:
                        safe = self.redactor.redact(exc.message)
                        error_msg = f"远端清理初始化失败（{exc.error_code.value}）：{safe}"
                        logger.warning("janitor %s", error_msg)
                except Exception as exc:
                    skipped_reason = ErrorCode.UPSTREAM_CHANGED.value
                    safe = self.redactor.redact(f"{type(exc).__name__}: {exc}")
                    error_msg = f"远端清理初始化异常：{safe}"
                    logger.warning("janitor %s", error_msg)

                if client_ready:
                    auth_aborted = False

                    # 3a. 清理过期 chat 网页端会话（经 acquire_serial，不扣每日配额）
                    for rec in remote_chats:
                        if auth_aborted:
                            break
                        sid = str(rec.get("session_id") or "").strip()
                        cid = str(rec.get("cid") or "").strip()
                        if not sid or not cid:
                            continue
                        try:
                            async with self.limiter.acquire_serial():
                                await self.service.delete_chat(cid)
                            if await self.service.remove_session_record(sid):
                                cleaned_chats += 1
                        except GeminiWebMCPError as exc:
                            if exc.error_code == ErrorCode.AUTH_EXPIRED:
                                skipped_reason = ErrorCode.AUTH_EXPIRED.value
                                auth_aborted = True
                                logger.info("janitor 清理中途遇到 AUTH_EXPIRED，已暂停剩余远端清理")
                                break
                            skipped_reason = exc.error_code.value
                            error_msg = self.redactor.redact(exc.message)
                            logger.warning(
                                "janitor 清理过期 chat 会话失败（%s）：%s",
                                exc.error_code.value,
                                error_msg,
                            )
                        except Exception as exc:
                            skipped_reason = ErrorCode.UPSTREAM_CHANGED.value
                            error_msg = self.redactor.redact(f"{type(exc).__name__}: {exc}")
                            logger.warning("janitor 清理过期 chat 会话异常：%s", error_msg)

                    # 3b. 清理过期 deep_research 网页端会话（保留本地 reports/<task_id>.md）
                    for rec in expired_tasks:
                        if auth_aborted:
                            break
                        tid = str(rec.get("task_id") or "").strip()
                        cid = str(rec.get("cid") or "").strip()
                        if not tid or not cid:
                            continue
                        try:
                            async with self.limiter.acquire_serial():
                                await self.service.delete_chat(cid)
                            if await self.tasks.mark_cleaned_async(tid):
                                cleaned_research += 1
                        except GeminiWebMCPError as exc:
                            if exc.error_code == ErrorCode.AUTH_EXPIRED:
                                skipped_reason = ErrorCode.AUTH_EXPIRED.value
                                auth_aborted = True
                                logger.info("janitor 清理中途遇到 AUTH_EXPIRED，已暂停剩余远端清理")
                                break
                            skipped_reason = exc.error_code.value
                            error_msg = self.redactor.redact(exc.message)
                            logger.warning(
                                "janitor 清理过期 Deep Research 会话失败（%s）：%s",
                                exc.error_code.value,
                                error_msg,
                            )
                        except Exception as exc:
                            skipped_reason = ErrorCode.UPSTREAM_CHANGED.value
                            error_msg = self.redactor.redact(f"{type(exc).__name__}: {exc}")
                            logger.warning("janitor 清理过期 Deep Research 会话异常：%s", error_msg)

            # 4. 更新脱敏状态快照
            self._runs_count += 1
            self._last_run_at = _now_iso(current_now)
            self._last_cleaned_chat_sessions = cleaned_chats
            self._last_cleaned_research_tasks = cleaned_research
            self._total_cleaned_chat_sessions += cleaned_chats
            self._total_cleaned_research_tasks += cleaned_research
            self._last_skipped_reason = skipped_reason
            self._last_error = self.redactor.redact(error_msg) if error_msg else None

            return self.get_status()

    async def _loop(self) -> None:
        """后台调度循环：启动后立即跑一次，其后按 interval_seconds 周期执行。"""
        try:
            await self.run_once()
            while True:
                await asyncio.sleep(self._interval_seconds)
                await self.run_once()
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            safe = self.redactor.redact(f"{type(exc).__name__}: {exc}")
            self._last_error = f"后台调度循环异常：{safe}"
            logger.warning("janitor %s", self._last_error)

    def start(self) -> None:
        """非阻塞启动后台清理任务（幂等）。"""
        if self._task is not None and not self._task.done():
            return
        self._task = asyncio.create_task(self._loop(), name="gemini-web-session-janitor")

    async def stop(self) -> None:
        """优雅停止并等待后台清理任务退出。"""
        task = self._task
        self._task = None
        if task is None:
            return
        if not task.done():
            task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
        except Exception:
            pass

    def get_status(self) -> dict[str, Any]:
        """返回脱敏后的 janitor 状态字典（供 status 工具透出）。"""
        return {
            "running": bool(self._task is not None and not self._task.done()),
            "interval_seconds": self._interval_seconds,
            "session_ttl_days": self.settings.session_ttl_days,
            "runs_count": self._runs_count,
            "last_run_at": self._last_run_at,
            "last_cleaned_chat_sessions": self._last_cleaned_chat_sessions,
            "last_cleaned_research_tasks": self._last_cleaned_research_tasks,
            "total_cleaned_chat_sessions": self._total_cleaned_chat_sessions,
            "total_cleaned_research_tasks": self._total_cleaned_research_tasks,
            "last_skipped_reason": self._last_skipped_reason,
            "last_error": self._last_error,
        }
