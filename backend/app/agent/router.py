"""Agent REST + SSE API and in-memory runtime event hub."""

import asyncio
import json
import logging
from collections.abc import Callable
from typing import Literal

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field
from sqlalchemy import delete, func, select, text

from ..db import (
    AgentApproval,
    AgentCheckpoint,
    AgentMessage,
    AgentSession,
    Profile,
    Project,
    fields,
    now,
    snapshot,
    uid,
    write,
)
from ..providers import normalize_reasoning_effort
from .checkpoints import rewind_checkpoint
from .compact import compact_session
from .loop import (
    DEFAULT_COMPACT_RATIO,
    MAX_CONTEXT_LIMIT,
    MIN_CONTEXT_LIMIT,
    AgentRunner,
    build_stats_snapshot,
    compute_session_stats,
    decide_approval,
    normalize_compact_ratio,
    normalize_context_limit,
    reconcile_cancelled_turn,
    resolve_agent_provider,
)
from .prompts import build_turn_context_note
from .types import DEFAULT_MAX_STEPS

router = APIRouter()
logger = logging.getLogger(__name__)


async def _next_seq(db, session_id: str) -> int:
    max_seq = await db.scalar(
        select(func.max(AgentMessage.seq)).where(
            AgentMessage.session_id == session_id
        )
    )
    return int(max_seq if max_seq is not None else -1) + 1


async def _pending_approval_count(db, session_id: str) -> int:
    count = await db.scalar(
        select(func.count())
        .select_from(AgentApproval)
        .where(
            AgentApproval.session_id == session_id,
            AgentApproval.status == "pending",
        )
    )
    return int(count or 0)


class SessionHub:
    """Track active agent turns and fan out SSE events per session."""

    def __init__(self):
        self.subscribers: dict[str, set[asyncio.Queue]] = {}
        self.running: dict[str, tuple[asyncio.Task, asyncio.Event]] = {}
        self.provider_factory: Callable | None = None

    def subscribe(self, session_id: str) -> asyncio.Queue:
        queue: asyncio.Queue = asyncio.Queue(maxsize=256)
        self.subscribers.setdefault(session_id, set()).add(queue)
        return queue

    def unsubscribe(self, session_id: str, queue: asyncio.Queue) -> None:
        queues = self.subscribers.get(session_id)
        if not queues:
            return
        queues.discard(queue)
        if not queues:
            self.subscribers.pop(session_id, None)

    async def publish(self, session_id: str, event: dict) -> None:
        for queue in list(self.subscribers.get(session_id, ())):
            try:
                queue.put_nowait(event)
            except asyncio.QueueFull:
                try:
                    queue.get_nowait()
                except asyncio.QueueEmpty:
                    pass
                try:
                    queue.put_nowait(event)
                except asyncio.QueueFull:
                    pass

    def _release(self, session_id: str, task: asyncio.Task | None) -> None:
        if task is None:
            return
        current = self.running.get(session_id)
        if current is not None and current[0] is task:
            self.running.pop(session_id, None)

    def start_turn(
        self,
        session_id: str,
        runner: AgentRunner,
        cancel_event: asyncio.Event,
    ) -> asyncio.Task:
        holder: dict[str, asyncio.Task | None] = {"task": None}

        async def execute() -> None:
            try:
                await runner.run()
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - background turn errors go to DB/SSE
                message = str(exc) or type(exc).__name__
                try:
                    async with write() as db:
                        session = await db.get(AgentSession, session_id)
                        if session is not None:
                            session.status = "failed"
                            session.updated = now()
                except Exception:
                    logger.exception("记录 Agent 会话失败状态时出错")
                await self.publish(
                    session_id, {"type": "error", "message": message}
                )
            finally:
                self._release(session_id, holder["task"])

        task = asyncio.create_task(execute())
        holder["task"] = task
        self.running[session_id] = (task, cancel_event)
        task.add_done_callback(
            lambda done, sid=session_id: self._release(sid, done)
        )
        return task

    async def stop_session(self, session_id: str) -> None:
        entry = self.running.get(session_id)
        task = entry[0] if entry is not None else None
        if entry is not None:
            entry[1].set()
        if task is not None and not task.done():
            task.cancel()
            try:
                await asyncio.wait_for(
                    asyncio.gather(task, return_exceptions=True), timeout=2.0
                )
            except (asyncio.TimeoutError, asyncio.CancelledError, Exception):
                pass
        async with write() as db:
            session = await db.get(AgentSession, session_id)
            await reconcile_cancelled_turn(db, session)

    async def shutdown_all(self) -> None:
        entries = list(self.running.items())
        for _session_id, (_task, cancel_event) in entries:
            cancel_event.set()
        tasks = [
            task
            for _session_id, (task, _cancel_event) in entries
            if not task.done()
        ]
        if tasks:
            done, pending = await asyncio.wait(tasks, timeout=0.5)
            for task in pending:
                task.cancel()
            if pending:
                await asyncio.gather(*pending, return_exceptions=True)
            for task in done:
                if not task.cancelled():
                    task.exception()
        self.running.clear()


hub = SessionHub()


def _emitter(session_id: str):
    async def emit(event: dict) -> None:
        await hub.publish(session_id, event)

    return emit


ReasoningEffort = Literal["", "none", "low", "medium", "high"]


def _validate_context_limit(value: int | None) -> int | None:
    if value is None:
        return None
    if value < 0 or value > MAX_CONTEXT_LIMIT:
        raise HTTPException(422, f"模型上下文长度须在 0 或 {MIN_CONTEXT_LIMIT}～{MAX_CONTEXT_LIMIT} 之间")
    if 0 < value < MIN_CONTEXT_LIMIT:
        raise HTTPException(422, f"模型上下文长度不能小于 {MIN_CONTEXT_LIMIT} tokens")
    return int(value)


async def _default_context_limit(db, session: AgentSession) -> int:
    limit = 32768
    project = await db.get(Project, session.project_id)
    info = (
        project.info
        if project is not None and isinstance(project.info, dict)
        else {}
    )
    routes = info.get("routes") or {}
    profile_id = (
        session.profile_id
        or routes.get("chat")
        or info.get("default")
        or ""
    )
    if profile_id:
        profile = await db.get(Profile, profile_id)
        if profile is not None and isinstance(profile.settings, dict):
            try:
                limit = int(profile.settings.get("context") or 32768)
            except (TypeError, ValueError):
                limit = 32768
    return limit if limit > 0 else 32768


def _apply_session_meta_options(
    meta: dict,
    *,
    reasoning_effort: str | None = None,
    context_limit: int | None = None,
    compact_ratio: float | None = None,
    default_context_limit: int = 32768,
) -> dict:
    updated = dict(meta or {})
    if reasoning_effort is not None:
        effort = normalize_reasoning_effort(reasoning_effort)
        if effort:
            updated["reasoning_effort"] = effort
        else:
            updated.pop("reasoning_effort", None)
    if context_limit is not None:
        validated = _validate_context_limit(context_limit)
        if validated:
            updated["context_limit"] = validated
        else:
            updated.pop("context_limit", None)
    if compact_ratio is not None:
        ratio = normalize_compact_ratio(compact_ratio)
        if abs(ratio - DEFAULT_COMPACT_RATIO) < 1e-6:
            updated.pop("compact_ratio", None)
        else:
            updated["compact_ratio"] = ratio
    if isinstance(updated.get("stats"), dict) and (
        context_limit is not None or compact_ratio is not None
    ):
        cur_stats = dict(updated["stats"])
        eff_limit = updated.get("context_limit") or default_context_limit
        eff_ratio = normalize_compact_ratio(updated.get("compact_ratio"))
        updated["stats"] = build_stats_snapshot(
            cur_stats,
            context_limit=eff_limit,
            compact_ratio=eff_ratio,
        )
    return updated


def _session_view(session: AgentSession) -> dict:
    data = fields(session)
    meta = session.meta if isinstance(session.meta, dict) else {}
    data["reasoning_effort"] = normalize_reasoning_effort(
        meta.get("reasoning_effort")
    )
    data["context_limit"] = normalize_context_limit(meta.get("context_limit"))
    data["compact_ratio"] = normalize_compact_ratio(meta.get("compact_ratio"))
    return data


class CreateSession(BaseModel):
    title: str = "新会话"
    mode: Literal["plan", "ask", "auto"] = "ask"
    active_entry_id: str = ""
    profile_id: str = ""
    reasoning_effort: ReasoningEffort = ""
    context_limit: int = Field(0, ge=0, le=MAX_CONTEXT_LIMIT)
    compact_ratio: float | None = Field(None, ge=0.5, le=0.95)


class UpdateSession(BaseModel):
    title: str | None = None
    mode: Literal["plan", "ask", "auto"] | None = None
    active_entry_id: str | None = None
    profile_id: str | None = None
    archived: bool | None = None
    reasoning_effort: ReasoningEffort | None = None
    context_limit: int | None = Field(None, ge=0, le=MAX_CONTEXT_LIMIT)
    compact_ratio: float | None = Field(None, ge=0.5, le=0.95)


class StartTurn(BaseModel):
    prompt: str = Field(min_length=1)
    active_entry_id: str = ""
    selection: str = ""
    offset: int | None = None
    mode: Literal["", "plan", "ask", "auto"] = ""
    reasoning_effort: ReasoningEffort | None = None
    context_limit: int | None = Field(None, ge=0, le=MAX_CONTEXT_LIMIT)
    compact_ratio: float | None = Field(None, ge=0.5, le=0.95)
    max_steps: int = DEFAULT_MAX_STEPS


class ContinueTurn(BaseModel):
    extra_steps: int = Field(10, ge=1, le=30)


class DecideApproval(BaseModel):
    decision: Literal["approve", "reject", "approve_all_turn"]
    note: str = ""


@router.get("/projects/{pid}/agent/sessions")
async def list_sessions(pid: str, include_archived: bool = False):
    async with snapshot() as db:
        project = await db.get(Project, pid)
        if project is None:
            raise HTTPException(404, "作品不存在")
        query = select(AgentSession).where(AgentSession.project_id == pid)
        if not include_archived:
            query = query.where(AgentSession.archived.is_(False))
        sessions = list(
            await db.scalars(
                query.order_by(
                    AgentSession.updated.desc(),
                    AgentSession.created.desc(),
                    text("rowid DESC"),
                )
            )
        )
        return [_session_view(session) for session in sessions]


@router.post("/projects/{pid}/agent/sessions")
async def create_session(pid: str, data: CreateSession):
    async with write() as db:
        project = await db.get(Project, pid)
        if project is None:
            raise HTTPException(404, "作品不存在")
        meta = _apply_session_meta_options(
            {},
            reasoning_effort=data.reasoning_effort,
            context_limit=data.context_limit,
            compact_ratio=data.compact_ratio,
        )
        session = AgentSession(
            id=uid(),
            project_id=pid,
            title=data.title,
            mode=data.mode,
            status="idle",
            active_entry_id=data.active_entry_id,
            profile_id=data.profile_id,
            meta=meta,
            updated=now(),
        )
        db.add(session)
        await db.flush()
        return _session_view(session)


@router.patch("/agent/sessions/{sid}")
async def update_session(sid: str, data: UpdateSession):
    async with write() as db:
        session = await db.get(AgentSession, sid)
        if session is None:
            raise HTTPException(404, "会话不存在")
        if data.title is not None:
            session.title = data.title
        if data.mode is not None:
            session.mode = data.mode
        if data.active_entry_id is not None:
            session.active_entry_id = data.active_entry_id
        if data.profile_id is not None:
            session.profile_id = data.profile_id
        if data.archived is not None:
            session.archived = data.archived
        if (
            data.reasoning_effort is not None
            or data.context_limit is not None
            or data.compact_ratio is not None
        ):
            default_limit = await _default_context_limit(db, session)
            session.meta = _apply_session_meta_options(
                session.meta or {},
                reasoning_effort=data.reasoning_effort,
                context_limit=data.context_limit,
                compact_ratio=data.compact_ratio,
                default_context_limit=default_limit,
            )
        session.updated = now()
        await db.flush()
        return _session_view(session)


@router.delete("/agent/sessions/{sid}")
async def delete_session(sid: str):
    async with snapshot() as db:
        session = await db.get(AgentSession, sid)
        if session is None:
            raise HTTPException(404, "会话不存在")
        active = session.status in ("running", "awaiting_approval")
    if active or sid in hub.running:
        await hub.stop_session(sid)
    async with write() as db:
        for cls in (AgentApproval, AgentCheckpoint, AgentMessage):
            await db.execute(delete(cls).where(cls.session_id == sid))
        session = await db.get(AgentSession, sid)
        if session is not None:
            await db.delete(session)
    return {"ok": True}


@router.get("/agent/sessions/{sid}/messages")
async def session_messages(sid: str):
    async with snapshot() as db:
        session = await db.get(AgentSession, sid)
        if session is None:
            raise HTTPException(404, "会话不存在")
        messages = list(
            await db.scalars(
                select(AgentMessage)
                .where(AgentMessage.session_id == sid)
                .order_by(
                    AgentMessage.seq,
                    AgentMessage.created,
                    text("rowid"),
                )
            )
        )
        approvals = list(
            await db.scalars(
                select(AgentApproval)
                .where(
                    AgentApproval.session_id == sid,
                    AgentApproval.status == "pending",
                )
                .order_by(AgentApproval.created, text("rowid"))
            )
        )
        checkpoints = list(
            await db.scalars(
                select(AgentCheckpoint)
                .where(AgentCheckpoint.session_id == sid)
                .order_by(AgentCheckpoint.created, text("rowid"))
            )
        )
        stats = await compute_session_stats(db, session, messages)
        return {
            "session": _session_view(session),
            "messages": [fields(message) for message in messages],
            "pending_approvals": [fields(item) for item in approvals],
            "checkpoints": [fields(item) for item in checkpoints],
            "stats": stats,
        }


@router.post("/agent/sessions/{sid}/turns")
async def start_turn(sid: str, data: StartTurn):
    async with snapshot() as db:
        session = await db.get(AgentSession, sid)
        if session is None:
            raise HTTPException(404, "会话不存在")
        project = await db.get(Project, session.project_id)
        if project is None:
            raise HTTPException(404, "作品不存在")
        if session.status == "running" or sid in hub.running:
            raise HTTPException(409, "当前会话正在执行或等待审批")
        if await _pending_approval_count(db, sid):
            raise HTTPException(409, "当前会话正在执行或等待审批")
        await resolve_agent_provider(db, project, session, hub.provider_factory)

    async with write() as db:
        session = await db.get(AgentSession, sid)
        if session is None:
            raise HTTPException(404, "会话不存在")
        if session.status == "running" or sid in hub.running:
            raise HTTPException(409, "当前会话正在执行或等待审批")
        if await _pending_approval_count(db, sid):
            raise HTTPException(409, "当前会话正在执行或等待审批")
        if data.mode:
            session.mode = data.mode
        if data.active_entry_id:
            session.active_entry_id = data.active_entry_id
        if (
            data.reasoning_effort is not None
            or data.context_limit is not None
            or data.compact_ratio is not None
        ):
            default_limit = await _default_context_limit(db, session)
            session.meta = _apply_session_meta_options(
                session.meta or {},
                reasoning_effort=data.reasoning_effort,
                context_limit=data.context_limit,
                compact_ratio=data.compact_ratio,
                default_context_limit=default_limit,
            )
        if session.title == "新会话" and int(session.turn_count or 0) == 0:
            auto_title = data.prompt.strip()[:24]
            if auto_title:
                session.title = auto_title
        turn_id = uid()
        seq = await _next_seq(db, sid)
        meta: dict = {}
        if data.selection:
            meta["selection"] = data.selection
            meta["offset"] = data.offset
        if session.active_entry_id:
            meta["active_entry_id"] = session.active_entry_id
        context_note = await build_turn_context_note(
            db,
            session.project_id,
            active_entry_id=session.active_entry_id or "",
            selection=data.selection,
            offset=data.offset,
        )
        if context_note:
            meta["context_note"] = context_note
        db.add(
            AgentMessage(
                project_id=session.project_id,
                session_id=sid,
                seq=seq,
                turn_id=turn_id,
                role="user",
                content=data.prompt,
                meta=meta,
            )
        )
        session.status = "running"
        session.turn_count = int(session.turn_count or 0) + 1
        session.updated = now()
        await db.flush()
        session_view = _session_view(session)

    cancel_event = asyncio.Event()
    runner = AgentRunner(
        sid,
        turn_id,
        emit=_emitter(sid),
        cancel_event=cancel_event,
        provider_factory=hub.provider_factory,
        max_steps=data.max_steps,
        selection=data.selection,
        offset=data.offset,
    )
    hub.start_turn(sid, runner, cancel_event)
    return {"turn_id": turn_id, "status": "running", "session": session_view}


@router.get("/agent/sessions/{sid}/events")
async def session_events(sid: str, request: Request):
    async with snapshot() as db:
        session = await db.get(AgentSession, sid)
        if session is None:
            raise HTTPException(404, "会话不存在")
        status = session.status

    queue = hub.subscribe(sid)

    async def stream():
        try:
            connected = {
                "type": "connected",
                "session_id": sid,
                "status": status,
            }
            yield "data: " + json.dumps(connected, ensure_ascii=False) + "\n\n"
            while True:
                if await request.is_disconnected():
                    break
                try:
                    event = await asyncio.wait_for(queue.get(), timeout=15.0)
                except TimeoutError:
                    yield ": ping\n\n"
                    continue
                yield "data: " + json.dumps(event, ensure_ascii=False) + "\n\n"
        finally:
            hub.unsubscribe(sid, queue)

    return StreamingResponse(
        stream(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache"},
    )


@router.post("/agent/sessions/{sid}/stop")
async def stop_session(sid: str):
    async with snapshot() as db:
        session = await db.get(AgentSession, sid)
        if session is None:
            raise HTTPException(404, "会话不存在")
    await hub.stop_session(sid)
    await hub.publish(sid, {"type": "turn_done", "status": "cancelled"})
    return {"ok": True, "status": "cancelled"}


@router.post("/agent/sessions/{sid}/continue")
async def continue_session(sid: str, data: ContinueTurn):
    async with write() as db:
        session = await db.get(AgentSession, sid)
        if session is None:
            raise HTTPException(404, "会话不存在")
        if session.status not in ("paused", "idle") or sid in hub.running:
            raise HTTPException(409, "当前会话正在执行或等待审批")
        if await _pending_approval_count(db, sid):
            raise HTTPException(409, "当前会话正在执行或等待审批")
        last = await db.scalar(
            select(AgentMessage)
            .where(AgentMessage.session_id == sid)
            .order_by(
                AgentMessage.seq.desc(),
                AgentMessage.created.desc(),
                text("rowid DESC"),
            )
            .limit(1)
        )
        turn_id = (last.turn_id if last is not None and last.turn_id else "") or uid()
        session.status = "running"
        session.updated = now()
    cancel_event = asyncio.Event()
    runner = AgentRunner(
        sid,
        turn_id,
        emit=_emitter(sid),
        cancel_event=cancel_event,
        provider_factory=hub.provider_factory,
        max_steps=data.extra_steps,
    )
    hub.start_turn(sid, runner, cancel_event)
    return {"turn_id": turn_id, "status": "running"}


@router.post("/agent/sessions/{sid}/compact")
async def compact(sid: str):
    async with snapshot() as db:
        session = await db.get(AgentSession, sid)
        if session is None:
            raise HTTPException(404, "会话不存在")
        if session.status == "running" or sid in hub.running:
            raise HTTPException(409, "当前会话正在执行")
        project = await db.get(Project, session.project_id)
        if project is None:
            raise HTTPException(404, "作品不存在")
        _profile, provider = await resolve_agent_provider(
            db, project, session, hub.provider_factory
        )
    result = await compact_session(sid, provider, reason="manual")
    if result is None:
        return {"ok": True, "skipped": True, "saved_tokens": 0}
    async with write() as db:
        session = await db.get(AgentSession, sid)
        stats = (
            await compute_session_stats(db, session)
            if session is not None
            else None
        )
        if session is not None and stats is not None:
            meta = dict(session.meta or {})
            meta["stats"] = stats
            session.meta = meta
    await hub.publish(
        sid, {"type": "compact_boundary", **result, "stats": stats}
    )
    if stats is not None:
        await hub.publish(sid, {"type": "stats", "stats": stats})
    return {"ok": True, **result, "stats": stats}


@router.post("/agent/approvals/{aid}/decide")
async def approval_decide(aid: str, data: DecideApproval):
    async with snapshot() as db:
        approval = await db.get(AgentApproval, aid)
        if approval is None:
            raise HTTPException(404, "审批记录不存在")
        session_id = approval.session_id
        turn_id = approval.turn_id
        session = await db.get(AgentSession, session_id)
        if session is None:
            raise HTTPException(404, "会话不存在")
    decision_result = await decide_approval(
        session_id,
        aid,
        data.decision,
        note=data.note,
        emit=_emitter(session_id),
        provider_factory=hub.provider_factory,
    )
    turn_id = decision_result.get("turn_id") or turn_id
    ready = bool(decision_result.get("ready_to_resume"))
    if ready:
        async with write() as db:
            session = await db.get(AgentSession, session_id)
            if session is not None:
                session.status = "running"
                session.updated = now()
        cancel_event = asyncio.Event()
        runner = AgentRunner(
            session_id,
            turn_id,
            emit=_emitter(session_id),
            cancel_event=cancel_event,
            provider_factory=hub.provider_factory,
            auto_approve_turn=(data.decision == "approve_all_turn"),
        )
        hub.start_turn(session_id, runner, cancel_event)
    return {
        "ok": True,
        "ready_to_resume": ready,
        "decision": data.decision,
        "results": decision_result.get("results", []),
    }


@router.post("/agent/checkpoints/{cid}/rewind")
async def checkpoint_rewind(cid: str):
    async with write() as db:
        checkpoint = await db.get(AgentCheckpoint, cid)
        if checkpoint is None:
            raise HTTPException(404, "检查点不存在")
        session_id = checkpoint.session_id
        result = await rewind_checkpoint(db, cid)
    await hub.publish(
        session_id,
        {
            "type": "checkpoint_rewound",
            "checkpoint_id": cid,
            "restored_entries": result.get("restored_entries", []),
        },
    )
    for item in result.get("restored_entries") or []:
        await hub.publish(session_id, {"type": "entry_updated", **item})
    return result
