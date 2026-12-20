"""Deep Research 两段式异步任务持久化与跨重启报告落盘管理器。

设计要点（继承阶段 0 实测结论）：
1. stdio MCP 进程随 Antigravity 重启，因此 `deep_research_start` 将任务元数据与网页端会话 ID（`cid`）
   原子持久化至 `~/.config/gemini-web-mcp/tasks.json`；进程重启后，`deep_research_result` 仅凭 `cid`
   调用 `fetch_latest_chat_response(..., match=doc.ready)` 即可取回完整研究报告。
2. 发起任务计入 `CallCategory.DEEP_RESEARCH` 每日软上限（默认 5 次/日）；轮询结果走
   `limiter.acquire_serial()`（串行 + 冷却，不重复扣次数），已完成且本地报告存在时零网络直返缓存。
3. 报告全文原子写入 `reports/<task_id>.md`（UTF-8 无 BOM + 收紧权限），MCP 返回体仅返回精简摘要
   （标题 + <=600 字符摘录 + 字数/来源数）与 `report_path`，绝不把数万字正文塞回主模型上下文。
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import tempfile
import threading
import uuid
from collections.abc import Callable
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from gemini_web_mcp.client import GeminiWebService
from gemini_web_mcp.config import (
    ErrorCode,
    GeminiWebMCPError,
    SecretRedactor,
    Settings,
    atomic_write_json,
    ensure_secure_dir,
    read_json_file,
    secure_file,
)
from gemini_web_mcp.guard import ContentGuard
from gemini_web_mcp.limiter import CallCategory, RateLimiter

logger = logging.getLogger(__name__)

_SUMMARY_EXCERPT_LIMIT = 600
_WHITESPACE_COLLAPSE_RE = re.compile(r"\n{3,}")


def _now_dt() -> datetime:
    return datetime.now(timezone.utc).astimezone()


def _now_iso() -> str:
    return _now_dt().isoformat(timespec="seconds")


def _parse_iso(ts: str | None) -> datetime | None:
    if not ts or not isinstance(ts, str):
        return None
    try:
        dt = datetime.fromisoformat(ts)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt
    except ValueError:
        return None


def _is_ready_research_document(output: Any) -> bool:
    """判断一条 ModelOutput 是否携带已完成的 Deep Research 文档。"""
    doc = getattr(output, "deep_research_document", None)
    if doc is None:
        return False
    ready = getattr(doc, "ready", None)
    if ready is not None:
        return bool(ready)
    content = str(getattr(doc, "content", "") or "")
    return bool(content.strip())


def _render_report_markdown(doc: Any, fallback_title: str) -> tuple[str, str, int]:
    """将 DeepResearchDocument 渲染为完整自包含 Markdown，返回 `(markdown, title, source_count)`。"""
    title = str(getattr(doc, "title", "") or "").strip() or fallback_title
    content = str(getattr(doc, "content", "") or "").strip()
    sources = list(getattr(doc, "sources", None) or [])
    source_count = len(sources)

    doc_markdown = str(getattr(doc, "markdown", "") or "").strip()
    if doc_markdown:
        full_md = doc_markdown
    else:
        lines: list[str] = []
        if title:
            lines.append(f"# {title}")
            lines.append("")
        if content:
            lines.append(content)
        if sources:
            lines.extend(["", "## Sources", ""])
            for idx, src in enumerate(sources, start=1):
                src_id = getattr(src, "id", None) or idx
                src_title = getattr(src, "title", None) or ""
                src_url = getattr(src, "url", None) or ""
                if src_url:
                    lines.append(f"{src_id}. [{src_title or src_url}]({src_url})")
                elif src_title:
                    lines.append(f"{src_id}. {src_title}")
        full_md = "\n".join(lines).strip()

    # 若正文顶部无标题且已获取报告标题，补充一级标题便于阅读
    if title and full_md and not full_md.lstrip().startswith("#"):
        full_md = f"# {title}\n\n{full_md}"

    return full_md + "\n", title, source_count


def _build_compact_summary(title: str, content: str, source_count: int) -> str:
    """生成精简摘要（标题 + <=600 字符摘录 + 字符与来源统计），严禁塞入全文。"""
    clean_body = _WHITESPACE_COLLAPSE_RE.sub("\n\n", content.strip())
    total_chars = len(clean_body)
    if len(clean_body) > _SUMMARY_EXCERPT_LIMIT:
        excerpt = clean_body[:_SUMMARY_EXCERPT_LIMIT].rstrip() + "..."
    else:
        excerpt = clean_body

    parts = [f"标题：{title}"]
    if excerpt:
        parts.append(f"摘要：{excerpt}")
    parts.append(f"统计：正文约 {total_chars} 字符，引用来源 {source_count} 条（完整报告已写入本地文件）。")
    return "\n".join(parts)


def _atomic_write_text(path: Path, text: str) -> Path:
    """以 UTF-8 无 BOM 原子写入文本文件并严格收紧目录与文件权限。"""
    target = Path(path).expanduser()
    ensure_secure_dir(target.parent)

    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{target.name}.",
        suffix=".tmp",
        dir=str(target.parent),
    )
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        if os.name == "posix":
            os.chmod(tmp_path, 0o600)
        os.replace(tmp_path, target)
        secure_file(target)
    except BaseException:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    return target


class DeepResearchManager:
    """管理 Deep Research 两段式异步任务的持久化、轮询取回、报告落盘与清理钩子。"""

    def __init__(
        self,
        settings: Settings,
        service: GeminiWebService,
        limiter: RateLimiter,
        redactor: SecretRedactor,
        *,
        guard: ContentGuard | None = None,
        guard_hook: Callable[[str, list[str] | None], Any] | None = None,
    ) -> None:
        self.settings = settings
        self.service = service
        self.limiter = limiter
        self.redactor = redactor
        self._guard = guard
        self._guard_hook = guard_hook
        self._tasks_lock = asyncio.Lock()
        self._tasks_io_lock = threading.RLock()

    def update_settings(self, new_settings: Settings) -> None:
        """热更新 Deep Research 管理器配置（即时生效 session_ttl_days 等参数）。"""
        with self._tasks_io_lock:
            self.settings = new_settings

    # -----------------------------
    # tasks.json 持久化读写（带锁合并，防止并发覆盖丢失更新）
    # -----------------------------

    def _load_tasks_store(self) -> dict[str, dict[str, Any]]:
        with self._tasks_io_lock:
            try:
                data = read_json_file(self.settings.tasks_file, default={})
            except (OSError, json.JSONDecodeError) as exc:
                logger.warning(
                    "读取任务持久化文件 %s 失败，将回退为空表：%s",
                    self.settings.tasks_file,
                    self.redactor.redact(str(exc)),
                )
                return {}
            if isinstance(data, dict) and isinstance(data.get("tasks"), dict):
                return {
                    str(k): dict(v)
                    for k, v in data["tasks"].items()
                    if isinstance(v, dict)
                }
            return {}

    def _save_tasks_store(self, tasks: dict[str, dict[str, Any]]) -> None:
        with self._tasks_io_lock:
            atomic_write_json(
                self.settings.tasks_file,
                {"version": 1, "tasks": tasks},
                secure=True,
            )

    async def _mutate_tasks_store(
        self,
        mutator: Callable[[dict[str, dict[str, Any]]], Any],
    ) -> Any:
        """在异步锁内重载最新 tasks.json、合并更新并原子落盘，彻底消除并发写竞态。"""
        async with self._tasks_lock:
            with self._tasks_io_lock:
                tasks = self._load_tasks_store()
                result = mutator(tasks)
                self._save_tasks_store(tasks)
                return result

    # -----------------------------
    # 核心两段式异步工具方法
    # -----------------------------

    async def start(
        self,
        topic: str,
        model: str | None = None,
    ) -> dict[str, Any]:
        """阶段 1：发起 Deep Research（生成计划 → 确认启动 → 持久化 cid 至 tasks.json）。"""
        cleaned_topic = (topic or "").strip()
        if not cleaned_topic:
            err = GeminiWebMCPError(ErrorCode.UPSTREAM_CHANGED, "topic 不能为空。")
            self.limiter.record_error(err.error_code.value, err.message)
            raise err

        # 限流前安全扫描（命中 BLOCKED_BY_GUARD 零配额、零冷却等待）
        try:
            if self._guard is not None:
                self._guard.inspect_request(cleaned_topic, None, text_source="topic")
            if self._guard_hook is not None:
                self._guard_hook(cleaned_topic, None)
        except GeminiWebMCPError as exc:
            self.limiter.record_error(exc.error_code.value, exc.message)
            raise

        # 限流前快速预检：本地每日软上限 + 凭据就绪态 + 模型合法性（严禁自动降级）
        self.service.precheck_daily_limit(CallCategory.DEEP_RESEARCH)
        await self.service.ensure_ready()
        self.service.resolve_model_choice(model)

        async with self.limiter.acquire(CallCategory.DEEP_RESEARCH):
            raw_client = await self.service.ensure_ready()
            resolved_model, _extended_thinking, model_label = self.service.resolve_model_choice(model)

            with self.service.track_active_request():
                # 创建共享 ChatSession，确保计划生成与确认启动两轮模型严格一致（避免 ErrorCode 1050）
                dr_chat = raw_client.start_chat(model=resolved_model)

                # 仅计划生成允许对瞬时网络抖动重试 1 次
                plan = await self.service.call_upstream(
                    lambda: raw_client.create_deep_research_plan(
                        cleaned_topic,
                        chat=dr_chat,
                        model=resolved_model,
                    ),
                    context="Deep Research 生成计划失败",
                    allow_network_retry=True,
                )

                # 确认启动绝不盲目重试，避免服务端重复创建消耗额度的研究任务
                await self.service.call_upstream(
                    lambda: raw_client.start_deep_research(plan, chat=dr_chat),
                    context="Deep Research 启动失败",
                    allow_network_retry=False,
                )

            cid = str(getattr(plan, "cid", "") or getattr(dr_chat, "cid", "") or "").strip()
            if not cid:
                err = GeminiWebMCPError(
                    ErrorCode.UPSTREAM_CHANGED,
                    "Deep Research 启动后未获得有效会话 cid，无法持久化跨重启追踪。",
                )
                self.limiter.record_error(err.error_code.value, err.message)
                raise err

            task_id = f"dr_{uuid.uuid4().hex[:12]}"
            plan_title = str(getattr(plan, "title", "") or "").strip() or cleaned_topic[:80]
            steps = getattr(plan, "steps", None) or []
            step_count = len(steps) if isinstance(steps, list) else 0
            now = _now_iso()

            new_record = {
                "task_id": task_id,
                "topic": cleaned_topic,
                "model": model,
                "resolved_model": model_label,
                "cid": cid,
                "plan_title": plan_title,
                "step_count": step_count,
                "status": "running",
                "created_at": now,
                "updated_at": now,
                "completed_at": None,
                "report_path": None,
                "summary": None,
                "source_count": 0,
                "error_code": None,
                "error": None,
                "cleaned_at": None,
            }
            await self._mutate_tasks_store(lambda store: store.__setitem__(task_id, new_record))

            return {
                "ok": True,
                "task_id": task_id,
                "status": "running",
                "plan_title": plan_title,
                "step_count": step_count,
                "model": model_label,
            }

    async def get_result(self, task_id: str) -> dict[str, Any]:
        """阶段 2：按 task_id 查询 Deep Research 进度；完成后原子落盘并返回精简摘要与路径。"""
        tid = (task_id or "").strip()
        async with self._tasks_lock:
            initial_tasks = self._load_tasks_store()
            record = dict(initial_tasks[tid]) if tid and tid in initial_tasks else None

        if not tid or record is None:
            return {
                "ok": False,
                "task_id": tid,
                "status": "not_found",
                "error": f"未找到 Deep Research 任务 `{tid or '(empty)'}`，请确认 task_id 是否正确。",
            }

        # 已完成且本地报告文件仍在：零网络调用直接返回缓存结果
        existing_report = record.get("report_path")
        if (
            record.get("status") == "completed"
            and isinstance(existing_report, str)
            and existing_report
            and Path(existing_report).is_file()
        ):
            return {
                "ok": True,
                "task_id": tid,
                "status": "completed",
                "summary": str(record.get("summary") or ""),
                "report_path": existing_report,
                "source_count": int(record.get("source_count", 0) or 0),
            }

        if record.get("status") == "failed":
            return {
                "ok": False,
                "task_id": tid,
                "status": "failed",
                "error_code": record.get("error_code"),
                "error": record.get("error") or "Deep Research 任务已失败。",
            }

        cid = str(record.get("cid") or "").strip()
        if not cid:
            err_msg = "任务记录缺少有效会话 cid，无法查询结果。"
            fail_now = _now_iso()

            def _mark_missing_cid(store: dict[str, dict[str, Any]]) -> None:
                cur = dict(store.get(tid) or record)
                cur["status"] = "failed"
                cur["error_code"] = ErrorCode.UPSTREAM_CHANGED.value
                cur["error"] = err_msg
                cur["updated_at"] = fail_now
                store[tid] = cur

            await self._mutate_tasks_store(_mark_missing_cid)
            return {
                "ok": False,
                "task_id": tid,
                "status": "failed",
                "error_code": ErrorCode.UPSTREAM_CHANGED.value,
                "error": err_msg,
            }

        # 先确保凭据就绪（若 AUTH_EXPIRED 立即快速失败，不白等冷却间隔）
        await self.service.ensure_ready()

        # 走串行与冷却保护，但不增加 deep_research_used 每日计数
        async with self.limiter.acquire_serial():
            latest = await self.service.fetch_latest_chat_response(
                cid,
                limit=10,
                match=_is_ready_research_document,
            )

        now = _now_iso()
        if latest is None or not _is_ready_research_document(latest):
            created_dt = _parse_iso(record.get("created_at"))
            elapsed_seconds = (
                round(max(0.0, (_now_dt() - created_dt).total_seconds()), 1)
                if created_dt is not None
                else 0.0
            )

            def _touch_running(store: dict[str, dict[str, Any]]) -> None:
                cur = dict(store.get(tid) or record)
                cur["updated_at"] = now
                store[tid] = cur

            await self._mutate_tasks_store(_touch_running)
            return {
                "ok": True,
                "task_id": tid,
                "status": "running",
                "plan_title": record.get("plan_title"),
                "elapsed_seconds": elapsed_seconds,
            }

        # 已完成：完整 Markdown 原子落盘至 reports/<task_id>.md，并仅向 MCP 返回精简摘要
        doc = latest.deep_research_document
        fallback_title = str(record.get("plan_title") or record.get("topic") or tid)
        full_markdown, report_title, source_count = _render_report_markdown(doc, fallback_title)
        body_text = str(getattr(doc, "content", "") or "") or full_markdown

        report_path = _atomic_write_text(self.settings.reports_dir / f"{tid}.md", full_markdown)
        summary = _build_compact_summary(report_title, body_text, source_count)

        def _commit_completed(store: dict[str, dict[str, Any]]) -> None:
            cur = dict(store.get(tid) or record)
            cur["status"] = "completed"
            cur["plan_title"] = report_title
            cur["updated_at"] = now
            cur["completed_at"] = now
            cur["report_path"] = str(report_path)
            cur["summary"] = summary
            cur["source_count"] = source_count
            cur["error_code"] = None
            cur["error"] = None
            store[tid] = cur

        await self._mutate_tasks_store(_commit_completed)

        return {
            "ok": True,
            "task_id": tid,
            "status": "completed",
            "summary": summary,
            "report_path": str(report_path),
            "source_count": source_count,
        }

    # -----------------------------
    # 状态统计与阶段 3 Janitor 清理钩子
    # -----------------------------

    def get_task_counts(self) -> dict[str, int]:
        """返回 Deep Research 任务状态计数（供 status 工具展示）。"""
        tasks = self._load_tasks_store()
        pending = sum(1 for t in tasks.values() if t.get("status") == "running")
        completed = sum(1 for t in tasks.values() if t.get("status") == "completed")
        failed = sum(1 for t in tasks.values() if t.get("status") == "failed")
        return {
            "pending_tasks_count": pending,
            "completed_tasks_count": completed,
            "failed_tasks_count": failed,
            "total_tasks_count": len(tasks),
        }

    def list_expired_tasks(
        self,
        ttl_days: int | None = None,
        *,
        now: datetime | None = None,
    ) -> list[dict[str, Any]]:
        """列出超过 TTL 天数且尚未清理网页会话的 Deep Research 任务（供阶段 3 janitor.py 调用）。"""
        effective_ttl = self.settings.session_ttl_days if ttl_days is None else ttl_days
        cutoff = (now or _now_dt()) - timedelta(days=effective_ttl)
        tasks = self._load_tasks_store()
        expired: list[dict[str, Any]] = []
        for rec in tasks.values():
            if rec.get("cleaned_at") or not rec.get("cid"):
                continue
            ref_dt = _parse_iso(rec.get("updated_at")) or _parse_iso(rec.get("created_at"))
            if ref_dt is not None and ref_dt < cutoff:
                expired.append(dict(rec))
        return expired

    def mark_cleaned(self, task_id: str, *, remove_record: bool = False) -> bool:
        """在网页端会话被 janitor 删除后，标记该任务已清理或移除记录（同步线程安全版本）。"""
        with self._tasks_io_lock:
            tasks = self._load_tasks_store()
            if task_id not in tasks:
                return False
            if remove_record:
                tasks.pop(task_id, None)
            else:
                now = _now_iso()
                tasks[task_id]["cleaned_at"] = now
                tasks[task_id]["updated_at"] = now
                tasks[task_id]["cid"] = ""
            self._save_tasks_store(tasks)
            return True

    async def mark_cleaned_async(self, task_id: str, *, remove_record: bool = False) -> bool:
        """在异步锁保护下重载最新 tasks.json 并标记该任务已清理，避免与 start/get_result 写竞争。"""
        async with self._tasks_lock:
            return self.mark_cleaned(task_id, remove_record=remove_record)
