import asyncio
from typing import Literal

from fastapi import APIRouter
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field
from sqlalchemy import select

from . import characters, scheduler
from .context import (
    Generation,
    batch_revise_prompt,
    batch_timeline_prompt,
    build,
    encode,
    plan,
    review_source,
)
from .db import (
    ChapterTimeline,
    Draft,
    Entry,
    Memory,
    Project,
    SchedulerSettings,
    Session,
    Task,
    Usage,
    check,
    fields,
    get,
    project_rows,
    write,
)
from .library import Edit, New, create_entry, edit, same_chapter, task_view

lifespan = scheduler.lifespan
router = APIRouter()
router.include_router(characters.router)


@router.post("/generations")
async def generate(g: Generation):
    async with write() as db:
        steps = await plan(db, g)
        if steps[0]["kind"] == "timeline":
            await batch_timeline_prompt(db, g.model_dump())
        elif steps[0]["kind"] == "revise_batch":
            await batch_revise_prompt(db, g.model_dump(), steps[0])
        else:
            await build(db, g, steps[0])
        t = Task(project_id=g.project_id, request=g.model_dump(), steps=steps)
        db.add(t)
        await db.flush()
        await scheduler.register(db, t)
        result = task_view(t)
    scheduler.wake_up()
    return result


@router.get("/tasks/{id}/events")
async def events(id: str):
    async def stream():
        previous = None
        while True:
            async with Session() as db:
                t = await get(db, Task, id)
            progress = task_view(t)
            if progress != previous:
                yield "data: " + encode(progress) + "\n\n"
                previous = progress
            if t.status not in ("queued", "running"):
                break
            await asyncio.sleep(0.18)

    return StreamingResponse(
        stream(), media_type="text/event-stream", headers={"Cache-Control": "no-cache"}
    )


@router.post("/tasks/{id}/actions")
async def action(
    id: str, action: Literal["pause", "cancel", "resume", "retry", "resolve"]
):
    async with write() as db:
        t = await get(db, Task, id)
        valid = {
            "pause": ["running", "queued"],
            "resume": ["paused"],
            "cancel": ["running", "queued", "paused", "failed", "conflict"],
            "retry": ["failed"],
            "resolve": ["conflict"],
        }
        check(t.status in valid[action], "当前状态不支持该操作")
        t.status = {"pause": "paused", "cancel": "cancelled"}.get(
            action, "queued" if t.cursor < len(t.steps) else "done"
        )
        t.error = ""
        if action in ("resolve", "cancel"):
            t.scratch = {
                k: v for k, v in t.scratch.items() if k != "conflict_review"
            }
        await scheduler.control(db, t, action)
        result = task_view(t)
    scheduler.wake_up()
    return result


class Limits(BaseModel):
    concurrency: int = Field(ge=1, le=32)


@router.get("/settings/scheduler")
async def settings():
    async with Session() as db:
        return {"concurrency": await scheduler.limit(db)}


@router.put("/settings/scheduler")
async def configure(data: Limits):
    async with write() as db:
        await db.merge(SchedulerSettings(id=1, concurrency=data.concurrency))
        return data


@router.get("/tasks/{id}/steps")
async def steps(id: str):
    async with Session() as db:
        t = await get(db, Task, id)
        result = []
        saved = await scheduler.records(db, t)
        if not saved:
            saved = [scheduler.step_row(t, i, legacy=True) for i in range(len(t.steps))]
            if t.cursor < len(saved) and t.status == "failed":
                saved[t.cursor].status = "failed"
                saved[t.cursor].error = t.error
        for s in saved:
            spec = t.steps[s.position]
            result.append(
                {k: v for k, v in fields(s).items() if k not in ("token", "result")}
                | {k: spec[k] for k in ("kind", "chunks", "stage") if k in spec}
            )
        return result


class Accept(BaseModel):
    mode: Literal["replace", "insert", "append", "new", "discard"] = "replace"
    text: str | None = None
    offset: int | None = None
    reviewed: bool = False
    story_ids: list[str] = []
    target_rev: int | None = None
    character_id: str = ""
    character_rev: int | None = None
    character_mode: Literal["new", "merge", "fill"] = "new"


async def accept_story(db, task, entry, draft, options):
    check(
        entry.kind == "story" and options.mode in ("append", "replace"),
        "请选择追加或替换总纲",
        422,
    )
    ids = options.story_ids or [draft.id]
    check(draft.id in ids and len(set(ids)) == len(ids), "总纲草稿选择无效", 422)
    if len(ids) > 1:
        check(task.request.get("copies", 1) == 1, "不同候选方案不能自动合并", 422)
    parts = list(
        await db.scalars(
            project_rows(Draft, entry.project_id).where(
                Draft.task_id == task.id,
                Draft.target == entry.id,
                Draft.kind == "story",
                Draft.rev == draft.rev,
                Draft.status == "pending",
                Draft.id.in_(ids),
            )
        )
    )
    check(len(parts) == len(ids), "总纲草稿已处理或不属于同一份总纲")
    if len(parts) > 1:
        check(
            not any(p.meta.get("story_parts") for p in parts),
            "请选择同一批旧版分项草稿",
            422,
        )
    check(options.reviewed or not any(p.stale for p in parts), "请先复核当前总纲")
    text = options.text
    if text is None:
        text = (
            draft.content
            if len(parts) == 1
            else "\n\n".join(f"【{p.meta['title']}】\n{p.content}" for p in parts)
        )
    check(text.strip(), "总纲不能为空", 422)
    if options.mode == "append" and entry.content:
        text = entry.content + "\n\n" + text
    rev = draft.rev
    if options.mode == "append" and options.reviewed and options.target_rev is not None:
        rev = options.target_rev
    await edit(db, entry, Edit(rev=rev, content=text), checkpoint=True)
    for part in parts:
        part.status = "accepted"
        part.stale = False
    return entry


@router.post("/drafts/{id}/accept")
async def accept(id: str, a: Accept):
    async with write() as db:
        d = await get(db, Draft, id)
        check(d.status == "pending", "候选已处理")
        t = await get(db, Task, d.task_id, d.project_id)
        e = await get(db, Entry, d.target, d.project_id)
        memories = (await db.scalars(select(Memory).where(Memory.draft_id == id))).all()
        if a.mode == "discard":
            d.status = "discarded"
            for m in memories:
                m.status = "stale"
            timelines = await db.scalars(
                select(ChapterTimeline).where(
                    ChapterTimeline.project_id == d.project_id,
                    ChapterTimeline.draft_id == id,
                )
            )
            for timeline in timelines:
                if timeline.status == "pending":
                    timeline.status = "stale"
            return d
        check(
            not d.stale or a.reviewed or a.mode == "new", "前文已变化，请复核后再采纳"
        )
        if d.kind == "story":
            return await accept_story(db, t, e, d, a)
        source = None
        same = False
        if d.kind == "repair":
            check(not d.stale, "修复稿已过期，请重新审校")
            check(a.mode in ("replace", "new"), "修复稿只能替换整章或另建章节", 422)
            review, _, _ = await review_source(db, Generation(**t.request), e)
            check(
                await same_chapter(db, e, d.rev, d.fingerprint),
                "章节已变化，请重新审校",
            )
            if review.draft_id:
                source = await get(db, Draft, review.draft_id, d.project_id)
        text = a.text if a.text is not None else d.content
        check(text.strip(), "候选不能为空", 422)
        kind = d.kind
        if kind == "character":
            e = await characters.accept(db, d, a, text)
        elif kind in ("volume", "chapter", "scene", "style", "extract"):
            if kind == "extract":
                kind = "chapter"
            e = await create_entry(
                db,
                d.project_id,
                New(
                    title=d.meta["title"],
                    content=text,
                    kind=kind,
                    parent=e.id if kind in ("volume", "chapter", "scene") else "",
                    meta={"source": d.meta["source"], "chunks": d.meta["chunks"]},
                ),
            )
        elif kind == "revise":
            check(e.kind == "chapter", "仅章节可修改章纲", 422)
            rev = e.rev if d.stale and a.reviewed else d.rev
            await edit(
                db,
                e,
                Edit(rev=rev, content=text),
                exclude_task=d.task_id,
                checkpoint=True,
            )
        elif kind == "expand":
            await edit(db, e, Edit(rev=d.rev, content=text), checkpoint=True)
        elif a.mode == "new":
            check(e.kind == "chapter", "需要选择章节")
            e = await create_entry(
                db,
                d.project_id,
                New(
                    title=e.title + "（重写）",
                    kind="chapter",
                    parent=e.parent,
                    content=e.content,
                ),
            )
            await edit(db, e, Edit(rev=e.rev, body=text), checkpoint=True)
        else:
            # Repairs already validated the source and any flag-only version change.
            rev = e.rev if kind == "repair" else d.rev
            check(e.rev == rev)
            body = text
            if a.mode == "append":
                body = e.body + ("\n" if e.body else "") + text
            elif a.mode == "insert":
                pos = a.offset if a.offset is not None else t.request.get("offset")
                check(
                    pos is not None and 0 <= pos <= len(e.body), "请选择插入位置", 422
                )
                left, right = e.body[:pos], e.body[pos:]
                if e.meta.get("protected"):
                    if left and not left.endswith("\n"):
                        left += "\n"
                    if right and not right.startswith("\n"):
                        right = "\n" + right
                body = left + text + right
            elif t.request.get("selection") and kind != "write":
                pos = t.request["offset"]
                old = t.request["selection"]
                check(pos is not None and e.body[pos : pos + len(old)] == old)
                body = e.body[:pos] + text + e.body[pos + len(old) :]
            same = body == d.content and kind == "write"
            if same:
                check(
                    t.status in ("done", "conflict", "cancelled", "failed") or memories,
                    "请等待当前章审校完成",
                )
            await edit(
                db,
                e,
                Edit(rev=rev, body=body),
                d.task_id if same else None,
                checkpoint=True,
            )
            if same:
                e.stale = False
        if source and source.status == "pending" and a.mode == "replace":
            source.status = "superseded"
            review.status = "stale"
        d.status = "accepted"
        d.stale = False
        for m in memories:
            if e.id == d.target and e.body == d.content:
                m.rev = e.rev
            else:
                m.status = "stale"
        if d.kind == "write":
            timelines = list(
                await db.scalars(
                    select(ChapterTimeline).where(
                        ChapterTimeline.project_id == d.project_id,
                        ChapterTimeline.chapter_id == d.target,
                    )
                )
            )
            if same and e.id == d.target:
                for timeline in timelines:
                    if timeline.status == "stale":
                        continue
                    if timeline.draft_id == d.id:
                        timeline.status = "confirmed"
                        timeline.task_id = ""
                        timeline.draft_id = ""
                        timeline.rev = e.rev
                        timeline.fingerprint = e.fingerprint
                    else:
                        timeline.status = "stale"
            else:
                for timeline in timelines:
                    if timeline.draft_id == d.id and timeline.status == "pending":
                        timeline.status = "stale"
        return e


@router.post("/memory-changes/{id}/confirm")
async def confirm(id: str):
    async with write() as db:
        m = await get(db, Memory, id)
        e = await get(db, Entry, m.target, m.project_id)
        check(
            m.status == "pending"
            and await same_chapter(db, e, m.rev, m.fingerprint),
            "章节已变化，请重新审校",
        )
        if m.draft_id:
            check(
                (await get(db, Draft, m.draft_id, m.project_id)).status == "accepted",
                "请先采纳对应正文",
            )
        m.status = "confirmed"
        return m


@router.delete("/projects/{pid}/usage")
async def clear_usage(pid: str):
    from sqlalchemy import delete

    async with write() as db:
        await get(db, Project, pid)
        await db.execute(delete(Usage).where(Usage.project_id == pid))
        return {"ok": True}


@router.get("/drafts/{id}")
async def read_draft(id: str):
    async with Session() as db:
        return await get(db, Draft, id)


@router.post("/drafts/{id}/restore")
async def restore_draft(id: str):
    async with write() as db:
        d = await get(db, Draft, id)
        check(d.status == "discarded", "只有已丢弃的候选可以恢复")
        await get(db, Entry, d.target, d.project_id)
        d.status = "pending"
        return d


@router.post("/tasks/{id}/archive")
async def archive_task(id: str, archived: bool = True):
    async with write() as db:
        t = await get(db, Task, id)
        check(t.status not in ("queued", "running"), "进行中的任务不能归档")
        t.archived = archived
        return task_view(t)


@router.get("/tasks/{id}/usage")
async def task_usage(id: str):
    async with Session() as db:
        t = await get(db, Task, id)
        records = list(
            await db.scalars(
                select(Usage)
                .where(Usage.task_id == t.id)
                .order_by(Usage.created, Usage.position)
            )
        )
        return [fields(r) for r in records]


@router.get("/projects/{pid}/task-events")
async def project_events(pid: str, ids: str):
    watched = ids.split(",")

    async def stream():
        previous = {}
        while True:
            async with Session() as db:
                tasks = await db.scalars(
                    select(Task).where(Task.project_id == pid, Task.id.in_(watched))
                )
                current = {t.id: task_view(t) for t in tasks}
            changed = []
            for key, view in current.items():
                old = previous.get(key)
                if old == view:
                    continue
                item = dict(view)
                if old is not None:
                    before = old.get("partial") or ""
                    after = view.get("partial") or ""
                    if after.startswith(before) and len(after) > len(before):
                        item.pop("partial", None)
                        item["partial_delta"] = after[len(before) :]
                changed.append(item)
            if changed:
                yield "data: " + encode(changed) + "\n\n"
                previous = current
            if not any(v["status"] in ("queued", "running") for v in current.values()):
                break
            await asyncio.sleep(0.2)

    return StreamingResponse(
        stream(), media_type="text/event-stream", headers={"Cache-Control": "no-cache"}
    )
