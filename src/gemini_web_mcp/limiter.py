"""本地并发控制、最小调用间隔与每日软上限限流器。

职责：
- 严格串行并发控制（`concurrency = 1`，基于 `asyncio.Semaphore(1)`）；
- 强制两次上游请求之间的最小冷却间隔（默认 8.0 秒）；
- 按本地自然日（`YYYY-MM-DD`）持久化并滚动重置每日软上限计数（`usage.json`）；
- 记录脱敏后的最近一次错误信息（`last_error`），供 `status` 工具透出。
"""

from __future__ import annotations

import asyncio
import copy
import json
import logging
import threading
import time
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from datetime import date, datetime
from enum import Enum
from typing import Any

from gemini_web_mcp.config import (
    ErrorCode,
    GeminiWebMCPError,
    SecretRedactor,
    Settings,
    atomic_write_json,
    read_json_file,
)

logger = logging.getLogger(__name__)


class CallCategory(str, Enum):
    """限流统计分类。"""

    ASK_CHAT = "ask_chat"
    DEEP_RESEARCH = "deep_research"


def _local_today_str() -> str:
    """返回本地时区当日日期字符串（YYYY-MM-DD）。"""
    return date.today().isoformat()


def _now_iso_local() -> str:
    """返回本地时区带偏移的 ISO-8601 时间戳。"""
    return datetime.now().astimezone().isoformat(timespec="seconds")


class RateLimiter:
    """本地速率限制与每日配额软上限管理器。"""

    def __init__(
        self,
        settings: Settings,
        redactor: SecretRedactor | None = None,
        *,
        clock: Callable[[], float] | None = None,
        date_provider: Callable[[], str] | None = None,
    ) -> None:
        self._settings = settings
        self._redactor = redactor if redactor is not None else SecretRedactor()
        self._clock: Callable[[], float] = clock or time.monotonic
        self._date_provider: Callable[[], str] = date_provider or _local_today_str
        self._semaphore = asyncio.Semaphore(1)
        self._state_lock = threading.RLock()
        self._last_call_ts: float | None = None
        self._state: dict[str, Any] = self._load_initial_state()

    def update_settings(self, new_settings: Settings) -> None:
        """热更新限流器运行时配置（即时生效最小间隔与每日软上限）。"""
        with self._state_lock:
            self._settings = new_settings

    def _default_state(self, today: str, last_error: dict[str, Any] | None = None) -> dict[str, Any]:
        return {
            "date": today,
            "ask_chat_used": 0,
            "deep_research_used": 0,
            "last_error": copy.deepcopy(last_error),
        }

    def _load_initial_state(self) -> dict[str, Any]:
        """启动时从 `settings.usage_file` 恢复当日计数与最近错误；跨日自动清零计数。"""
        today = self._date_provider()
        try:
            raw = read_json_file(self._settings.usage_file, default=None)
        except (OSError, json.JSONDecodeError) as exc:
            logger.warning(
                "读取限流记录文件 %s 失败，将重置为今日空计数：%s",
                self._settings.usage_file,
                self._redactor.redact(str(exc)),
            )
            return self._default_state(today)

        if not isinstance(raw, dict):
            return self._default_state(today)

        last_error = raw.get("last_error")
        if not isinstance(last_error, dict):
            last_error = None
        else:
            last_error = {
                "code": str(last_error.get("code", "")),
                "message": self._redactor.redact(str(last_error.get("message", ""))),
                "at": str(last_error.get("at", "")),
            }

        saved_date = str(raw.get("date", ""))
        if saved_date != today:
            return self._default_state(today, last_error=last_error)

        return {
            "date": today,
            "ask_chat_used": max(0, int(raw.get("ask_chat_used", 0) or 0)),
            "deep_research_used": max(0, int(raw.get("deep_research_used", 0) or 0)),
            "last_error": last_error,
        }

    def _rollover_if_needed_locked(self) -> bool:
        """在持有 `_state_lock` 时检查本地日期是否已跨日，跨日则自动清零当日计数。"""
        today = self._date_provider()
        if self._state["date"] != today:
            self._state["date"] = today
            self._state["ask_chat_used"] = 0
            self._state["deep_research_used"] = 0
            return True
        return False

    def _limit_for(self, category: CallCategory) -> tuple[str, int, str]:
        if category == CallCategory.ASK_CHAT:
            return "ask_chat_used", self._settings.daily_ask_chat_limit, "ask/chat"
        if category == CallCategory.DEEP_RESEARCH:
            return "deep_research_used", self._settings.daily_deep_research_limit, "deep_research"
        raise ValueError(f"未知的限流分类：{category!r}")

    def _check_daily_limit(self, category: CallCategory) -> None:
        """校验当日软上限，超限时立即抛出 `GeminiWebMCPError(ErrorCode.LOCAL_LIMIT, ...)`。"""
        field_key, limit, label = self._limit_for(category)
        with self._state_lock:
            self._rollover_if_needed_locked()
            used = int(self._state[field_key])
            today = str(self._state["date"])
        if used >= limit:
            raise GeminiWebMCPError(
                ErrorCode.LOCAL_LIMIT,
                f"已达到今日本地软上限（{label}：{used}/{limit}，日期 {today}），"
                "为保护副账号安全已拒绝本次调用，请明日再试或调高限流配置。",
                details={
                    "category": category.value,
                    "used": used,
                    "limit": limit,
                    "date": today,
                },
            )

    def _persist_locked(self) -> None:
        """在持有 `_state_lock` 时将当前状态原子落盘到 `usage.json`。"""
        atomic_write_json(self._settings.usage_file, self._state, secure=True)

    def _increment_and_persist(self, category: CallCategory) -> None:
        """原子递增当日计数并持久化到 `usage.json`。"""
        field_key, limit, label = self._limit_for(category)
        with self._state_lock:
            self._rollover_if_needed_locked()
            used = int(self._state[field_key])
            today = str(self._state["date"])
            if used >= limit:
                raise GeminiWebMCPError(
                    ErrorCode.LOCAL_LIMIT,
                    f"已达到今日本地软上限（{label}：{used}/{limit}，日期 {today}），"
                    "为保护副账号安全已拒绝本次调用。",
                    details={
                        "category": category.value,
                        "used": used,
                        "limit": limit,
                        "date": today,
                    },
                )
            self._state[field_key] = used + 1
            self._persist_locked()

    @asynccontextmanager
    async def acquire(self, category: CallCategory) -> AsyncIterator[None]:
        """获取一次上游调用许可（并发 1 + 最小间隔 + 每日软上限持久化）。"""
        cat = category if isinstance(category, CallCategory) else CallCategory(category)

        # 1. 等待前先检查当日软上限，超限时立即快速失败
        self._check_daily_limit(cat)

        # 2. 获取并发 1 信号量并在锁内二次校验上限与最小冷却间隔
        async with self._semaphore:
            self._check_daily_limit(cat)

            min_interval = self._settings.min_interval_seconds
            if self._last_call_ts is not None and min_interval > 0:
                elapsed = self._clock() - self._last_call_ts
                remaining = min_interval - elapsed
                if remaining > 0:
                    await asyncio.sleep(remaining)

            # 3. 冷却结束并确认真正放行后，递增当日计数并原子持久化
            self._increment_and_persist(cat)

            try:
                yield
            finally:
                # 4. 无论上游调用成功还是异常，均在 finally 记录结束时间以保障冷却间隔
                self._last_call_ts = self._clock()

    @asynccontextmanager
    async def acquire_serial(self) -> AsyncIterator[None]:
        """获取串行与最小间隔保护（占 Semaphore(1) 与冷却，但不消耗每日次数，供 Deep Research 轮询使用）。"""
        async with self._semaphore:
            min_interval = self._settings.min_interval_seconds
            if self._last_call_ts is not None and min_interval > 0:
                elapsed = self._clock() - self._last_call_ts
                remaining = min_interval - elapsed
                if remaining > 0:
                    await asyncio.sleep(remaining)

            try:
                yield
            finally:
                self._last_call_ts = self._clock()

    def record_error(self, error_code: str | ErrorCode, message: str) -> None:
        """记录并原子持久化脱敏后的最近一次错误信息。"""
        code_str = error_code.value if isinstance(error_code, ErrorCode) else str(error_code)
        safe_message = self._redactor.redact(str(message))
        entry = {
            "code": self._redactor.redact(code_str),
            "message": safe_message,
            "at": _now_iso_local(),
        }
        with self._state_lock:
            self._rollover_if_needed_locked()
            self._state["last_error"] = entry
            self._persist_locked()

    def get_status(self) -> dict[str, Any]:
        """返回当日限流使用情况与最近一次错误摘要（绝不消耗额度或触发等待）。"""
        with self._state_lock:
            self._rollover_if_needed_locked()
            return {
                "date": str(self._state["date"]),
                "ask_chat_used": int(self._state["ask_chat_used"]),
                "ask_chat_limit": self._settings.daily_ask_chat_limit,
                "deep_research_used": int(self._state["deep_research_used"]),
                "deep_research_limit": self._settings.daily_deep_research_limit,
                "min_interval_seconds": self._settings.min_interval_seconds,
                "max_concurrency": 1,
                "last_error": copy.deepcopy(self._state["last_error"]),
            }
