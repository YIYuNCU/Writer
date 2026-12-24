import asyncio
import re
from typing import Literal

from fastapi import APIRouter, HTTPException
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field
from sqlalchemy import select

from . import characters, scheduler, short
from .context import (
    CHAT_ACTION_NAMES,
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
    Document,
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
    now,
    project_rows,
    refresh_derived,
    rows,
    write,
)
from .documents import merge_document_into_project, replace_document_chunks
from .library import (
    Edit,
    New,
    chapters,
    create_entry,
    downstream_chapters,
    edit,
    invalidate,
    same_chapter,
    task_view,
)
from .splitting import (
    chapters_to_chunks,
    document_digest,
    document_text,
    ranges_to_chapters,
)
from .timeline import (
    bind_events_to_entry,
    chapter_events,
    normalize_events,
    save_chapter_timeline,
    sync_chapter_world_events,
)

lifespan = scheduler.lifespan
router = APIRouter()
router.include_router(characters.router)


async def queue_review_task(db, project_id, target_id):
    g = Generation(project_id=project_id, kind="review", target=target_id)
    steps = await plan(db, g)
    task = Task(project_id=project_id, request=g.model_dump(), steps=steps)
    db.add(task)
    await db.flush()
    await scheduler.register(db, task)
    return task.id


def _chat_ordered(entries):
    story = next(
        (e for e in entries if e.kind == "story" and not e.deleted), None
    )
    ordered = chapters(entries)
    return story, ordered


def _resolve_chat_target(entries, current, action, hint):
    hint = str(hint or "").strip()
    story, ordered = _chat_ordered(entries)
    if not hint or hint.lower() in ("current", "当前", "当前条目"):
        if action in ("story", "extract_timeline"):
            return story or current
        if action == "extract" and current.kind not in ("story", "volume"):
            return story or current
        return current
    text = hint.strip().strip("《》\"'“”")
    by_id = {e.id: e for e in entries}
    if text in by_id:
        return by_id[text]
    exact = next((e for e in entries if e.title.strip() == text), None)
    if exact:
        return exact
    if text in ("总纲", "故事总纲", "故事", "story"):
        return story
    if action == "extract_timeline" and current.kind == "story":
        return current
    prefix = [e for e in ordered if e.title.strip().startswith(text)]
    if len(prefix) == 1:
        return prefix[0]
    match = re.fullmatch(
        r"(?:第|chapter\s*)?\s*(\d+)\s*章?", text, re.IGNORECASE
    )
    if match:
        index = int(match.group(1))
        if 1 <= index <= len(ordered):
            return ordered[index - 1]
    return None


def _unresolved_indices(issues):
    return [
        index
        for index, item in enumerate(issues or [])
        if not (
            isinstance(item, dict)
            and (item.get("resolved") or item.get("cleared"))
        )
    ]


async def _chat_review_for(db, project_id, target):
    memories = [
        m for m in await rows(db, Memory, project_id) if m.target == target.id
    ]
    for memory in reversed(memories):
        if memory.status not in ("pending", "confirmed", "stale"):
            continue
        groom = _unresolved_indices(memory.issues)
        if not groom:
            continue
        if not await same_chapter(
            db, target, memory.rev, memory.fingerprint
        ):
            continue
        return memory, groom
    return None, []


async def chat_proposal_generation(db, chat_task, chat_draft, proposal):
    pid = chat_task.project_id
    base = chat_task.request or {}
    entries = await rows(db, Entry, pid)
    current = await get(db, Entry, chat_draft.target, pid)
    action = str(proposal.get("action") or "").strip()
    check(action in CHAT_ACTION_NAMES, "不支持的功能建议", 422)
    target = _resolve_chat_target(
        entries, current, action, proposal.get("target") or ""
    )
    check(
        target is not None and not target.deleted,
        f"找不到建议功能的目标条目：{proposal.get('target') or '未指定'}",
        422,
    )
    instruction = str(proposal.get("instruction") or "").strip() or str(
        base.get("instruction") or ""
    ).strip()
    request = {
        "project_id": pid,
        "kind": action,
        "target": target.id,
        "instruction": instruction,
        "include": base.get("include") or ["outline", "lore", "memory", "style"],
        "style": base.get("style") or "",
        "copies": 1,
    }
    if action == "edit_selection":
        check(
            target.id == chat_draft.target,
            "编辑选区只能针对发送对话时的当前章节选区",
            422,
        )
        selection = str(base.get("selection") or "")
        offset = base.get("offset")
        check(
            selection and offset is not None,
            "编辑选区需要先在正文中选择要修改的文字",
            422,
        )
        request.update(
            selection=selection,
            offset=offset,
            mode=proposal.get("mode") or "rewrite",
            web_search=bool(proposal.get("web_search")),
        )
    elif action == "revise":
        scope = str(proposal.get("scope") or "current")
        check(scope in ("current", "selected", "all"), "修改章节范围无效", 422)
        if scope == "selected":
            batch = [
                str(value)
                for value in (base.get("batch") or [])
                if isinstance(value, str)
            ]
            if batch:
                request["batch"] = batch
            else:
                scope = "current"
        request["scope"] = scope
    elif action == "split_outline":
        level = str(proposal.get("level") or "")
        if not level:
            level = "scene" if current.kind == "chapter" else "chapter"
        request["level"] = level
    elif action == "story":
        mode = str(proposal.get("mode") or "")
        if mode not in ("", "extract"):
            mode = ""
        request["mode"] = mode
        if mode == "extract":
            request["document"] = str(base.get("document") or "")
            request["chunks"] = base.get("chunks") or []
    elif action in ("extract", "extract_timeline", "style"):
        request["document"] = str(base.get("document") or "")
        request["chunks"] = base.get("chunks") or []
    elif action == "ai_split":
        request["document"] = str(base.get("document") or "")
        request["chunks"] = []
    elif action == "character":
        if base.get("document") and base.get("chunks"):
            request["document"] = base.get("document")
            request["chunks"] = base.get("chunks") or []
    elif action == "repair":
        review = None
        groom = []
        hint_review = str(proposal.get("review_id") or "").strip()
        if hint_review:
            try:
                review = await get(db, Memory, hint_review, pid)
            except HTTPException:
                review = None
            if review is not None and review.target == target.id:
                groom = _unresolved_indices(review.issues)
                if not groom:
                    review = None
            else:
                review = None
        if review is None:
            review, groom = await _chat_review_for(db, pid, target)
        check(review is not None, "目标章节没有可用的审校问题可供修复", 422)
        raw_indices = proposal.get("issue_indices")
        if not raw_indices:
            indices = list(groom)
        else:
            indices = []
            for value in raw_indices:
                try:
                    number = int(value)
                except (TypeError, ValueError):
                    continue
                if number in groom and number not in indices:
                    indices.append(number)
            check(indices, "所选审校问题无效或已处理", 422)
        request["review_id"] = review.id
        request["issue_indices"] = sorted(indices)
    gen = Generation(**request)
    steps = await plan(db, gen)
    return gen, steps, target


@router.post("/generations")
async def generate(g: Generation):
    async with write() as db:
        steps = await plan(db, g)
        if steps[0]["kind"] == "timeline":
            await batch_timeline_prompt(db, g.model_dump())
        elif steps[0]["kind"] == "revise" and g.scope in ("selected", "all"):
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
    title: str | None = None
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


def source_chapter_matches(entry, source, chapter):
    if not source or chapter is None:
        return False
    meta = entry.meta or {}
    sources = {meta.get("source")} | {
        ref.get("source")
        for ref in meta.get("sources", [])
        if isinstance(ref, dict)
    }
    if source not in sources:
        return False
    return any(
        meta.get(key) is not None and str(meta.get(key)) == str(chapter)
        for key in ("source_chapter", "chapter")
    )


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
            stale_chapters = set()
            for timeline in timelines:
                if timeline.status == "pending":
                    timeline.status = "stale"
                    stale_chapters.add(timeline.chapter_id)
            for chapter_id in stale_chapters:
                chapter = await db.get(Entry, chapter_id)
                if chapter is not None and chapter.project_id == d.project_id:
                    events = await chapter_events(db, d.project_id, chapter_id)
                    await sync_chapter_world_events(
                        db, d.project_id, chapter, events
                    )
            return d
        check(
            not d.stale or a.reviewed or a.mode == "new", "前文已变化，请复核后再采纳"
        )
        if d.kind == "story":
            return await accept_story(db, t, e, d, a)
        if d.kind in ("event_line", "write_events"):
            check(e.kind == "chapter", "仅章节可采纳", 422)
            if d.kind == "write_events" and "mode" not in a.model_fields_set:
                a.mode = "append"
            handler = (
                short.accept_event_line
                if d.kind == "event_line"
                else short.accept_write_events
            )
            result = await handler(db, d, e, a)
            d.status = "accepted"
            d.stale = False
            return result
        source = None
        same = False
        result = None
        response_extra = {}
        cross_targets = []
        if d.kind == "repair":
            check(not d.stale, "修复稿已过期，请重新审校")
            check(a.mode in ("replace", "new"), "修复稿只能替换整章或另建章节", 422)
            review, _, _ = await review_source(db, Generation(**t.request), e)
            check(
                await same_chapter(db, e, d.rev, d.fingerprint),
                "章节已变化，请重新审校",
            )
            if a.mode == "replace":
                other_changes = [
                    dict(item)
                    for item in (d.meta.get("other_changes") or [])
                    if isinstance(item, dict)
                ]
                check(
                    not any(item.get("status") == "checking" for item in other_changes),
                    "请等待其他章节的一致性审校完成后再采纳",
                    409,
                )
                for item in other_changes:
                    if item.get("status") != "allowed":
                        continue
                    other = await get(
                        db, Entry, str(item.get("chapter_id") or ""), d.project_id
                    )
                    check(other.kind == "chapter", "跨章修改目标不是章节", 422)
                    try:
                        other_rev = int(item.get("rev") or 0)
                    except (TypeError, ValueError):
                        other_rev = 0
                    check(
                        await same_chapter(
                            db,
                            other,
                            other_rev,
                            str(item.get("fingerprint") or ""),
                        ),
                        "被修改的其他章节已发生变化，请重新生成修复稿",
                    )
                    cross_targets.append((other, item))
            if review.draft_id:
                source = await get(db, Draft, review.draft_id, d.project_id)
        text = a.text if a.text is not None else d.content
        check(text.strip(), "候选不能为空", 422)
        kind = d.kind
        if kind == "character":
            e = await characters.accept(db, d, a, text)
        elif kind in ("volume", "chapter", "scene", "style", "extract"):
            existing = None
            source_chapter = d.meta.get("source_chapter")
            if kind == "extract":
                entries = await rows(db, Entry, d.project_id)
                existing = next(
                    (
                        c
                        for c in entries
                        if c.kind == "chapter"
                        and source_chapter_matches(
                            c, d.meta.get("source", ""), source_chapter
                        )
                    ),
                    None,
                )
            if existing:
                e = await edit(
                    db,
                    existing,
                    Edit(rev=existing.rev, content=text),
                    exclude_task=d.task_id,
                    checkpoint=True,
                )
            else:
                out_kind = "chapter" if kind == "extract" else kind
                meta = {"source": d.meta["source"], "chunks": d.meta["chunks"]}
                if kind == "extract" and source_chapter is not None:
                    meta["source_chapter"] = source_chapter
                e = await create_entry(
                    db,
                    d.project_id,
                    New(
                        title=d.meta["title"],
                        content=text,
                        kind=out_kind,
                        parent=e.id if out_kind in ("volume", "chapter", "scene") else "",
                        meta=meta,
                    ),
                )
        elif kind == "revise":
            check(e.kind == "chapter", "仅章节可修改", 422)
            action = d.meta.get("action") or "revise"
            title = (
                a.title if a.title is not None else d.meta.get("title", "")
            ).strip()
            if action in ("insert", "append"):
                title = title or "新增章节"
                anchor_id = d.meta.get("insert_after") or e.id
                entries = await rows(db, Entry, d.project_id)
                ordered = chapters(entries)
                anchor = next((c for c in ordered if c.id == anchor_id), None)
                check(anchor is not None, "插入位置的章节已不存在，请重新生成", 409)
                new_entry = await create_entry(
                    db,
                    d.project_id,
                    New(
                        title=title,
                        content=text,
                        kind="chapter",
                        parent=anchor.parent,
                    ),
                )
                siblings = list(
                    await db.scalars(
                        select(Entry).where(
                            Entry.project_id == d.project_id,
                            Entry.parent == anchor.parent,
                            Entry.deleted.is_(False),
                        )
                    )
                )
                siblings = sorted(
                    (c for c in siblings if c.id != new_entry.id),
                    key=lambda c: c.position,
                )
                anchor_index = next(
                    i for i, c in enumerate(siblings) if c.id == anchor_id
                )
                order = int(d.meta.get("insert_order") or 0)
                position = anchor_index + 1
                while position < len(siblings):
                    sibling = siblings[position]
                    sibling_meta = sibling.meta or {}
                    if (
                        sibling_meta.get("inserted_task") == d.task_id
                        and sibling_meta.get("insert_after") == anchor_id
                    ):
                        try:
                            previous_order = int(
                                sibling_meta.get("insert_order") or 0
                            )
                        except (TypeError, ValueError):
                            previous_order = 0
                        if previous_order < order:
                            position += 1
                            continue
                    break
                previous_position = (
                    siblings[position - 1].position if position > 0 else 0
                )
                next_position = (
                    siblings[position].position
                    if position < len(siblings)
                    else None
                )
                new_position = previous_position + 1
                if next_position is not None and next_position <= new_position:
                    for sibling in siblings[position:]:
                        sibling.position += 1
                new_entry.position = new_position
                new_entry.meta = {
                    **(new_entry.meta or {}),
                    "inserted_task": d.task_id,
                    "insert_after": anchor_id,
                    "insert_order": order,
                }
                refresh_derived(new_entry)
                all_entries = await rows(db, Entry, d.project_id)
                downstream = downstream_chapters(all_entries, new_entry)
                later = [c.id for c in downstream]
                if later:
                    for chapter in downstream:
                        if chapter.content or chapter.body:
                            chapter.stale = True
                    await invalidate(
                        db,
                        d.project_id,
                        set(later),
                        exclude_task=d.task_id,
                        timeline_ids=set(),
                    )
                e = new_entry
            else:
                title = title or e.title
                rev = e.rev if d.stale and a.reviewed else d.rev
                await edit(
                    db,
                    e,
                    Edit(rev=rev, title=title, content=text),
                    exclude_task=d.task_id,
                    checkpoint=True,
                )
        elif kind in ("expand", "expand_outline"):
            await edit(db, e, Edit(rev=d.rev, content=text), checkpoint=True)
        elif kind == "timeline":
            events = normalize_events(d.meta.get("events") or [])
            check(events, "未提取到可写入的时间线事件", 422)
            doc_source = d.meta.get("source") or t.request.get("document", "")
            source_chapter = d.meta.get("source_chapter")
            entries = await rows(db, Entry, d.project_id)
            matches = [
                c
                for c in entries
                if c.kind == "chapter"
                and source_chapter_matches(c, doc_source, source_chapter)
            ]
            if not matches and e.kind == "chapter":
                matches = [e]
            check(
                matches,
                "请先采纳该原文对应的章纲或锁定原文建卷，再写入时间线",
                422,
            )
            e = matches[0]
            await save_chapter_timeline(db, d.project_id, e, events)
        elif kind == "ai_split":
            doc = await get(db, Document, d.meta.get("source", ""), d.project_id)
            check(
                document_digest(doc) == d.meta.get("base"),
                "原稿已变化，请重新生成 AI 拆分方案",
            )
            full, _regions = document_text(doc)
            split_chapters = ranges_to_chapters(full, d.meta.get("ranges") or [])
            check(split_chapters, "拆分方案为空，请重新生成", 422)
            chunks = chapters_to_chunks(split_chapters)
            check(chunks, "拆分方案为空，请重新生成", 422)
            result = await replace_document_chunks(db, doc, chunks)
            volume = await merge_document_into_project(db, doc)
            result["volume_id"] = volume.id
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
        if kind == "repair" and a.mode == "replace":
            if source and source.status == "pending":
                source.status = "superseded"
            review.status = "stale"
            cleared = []
            for item in review.issues or []:
                entry_issue = dict(item) if isinstance(item, dict) else {}
                entry_issue["cleared"] = True
                entry_issue["cleared_by"] = "ai_repair"
                cleared.append(entry_issue)
            review.issues = cleared
            modified_ids = [e.id]
            for other, change in cross_targets:
                content = str(change.get("content") or "").strip()
                if not content:
                    continue
                other_title = (
                    str(change.get("proposed_title") or "").strip() or other.title
                )
                await edit(
                    db,
                    other,
                    Edit(rev=other.rev, title=other_title, body=content),
                    checkpoint=True,
                )
                modified_ids.append(other.id)
            e.stale = False
            review_task_ids = []
            for chapter_id in modified_ids:
                try:
                    review_task_ids.append(
                        await queue_review_task(db, d.project_id, chapter_id)
                    )
                except HTTPException:
                    # Keep the repair accepted even if a re-review cannot start;
                    # the author can run review manually from the chapter.
                    continue
            response_extra = {
                "modified_chapter_ids": modified_ids,
                "review_task_ids": review_task_ids,
            }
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
                        timeline.events = bind_events_to_entry(timeline.events, e)
                        timeline.status = "confirmed"
                        timeline.task_id = ""
                        timeline.draft_id = ""
                        timeline.rev = e.rev
                        timeline.fingerprint = e.fingerprint
                        await sync_chapter_world_events(
                            db, d.project_id, e, timeline.events
                        )
                    else:
                        timeline.status = "stale"
            else:
                for timeline in timelines:
                    if timeline.draft_id == d.id and timeline.status == "pending":
                        timeline.status = "stale"
            events = await chapter_events(db, d.project_id, e.id)
            await sync_chapter_world_events(db, d.project_id, e, events)
        if response_extra:
            return {**fields(e), **response_extra}
        return result if result is not None else e


class ChatActions(BaseModel):
    indices: list[int] | None = None


@router.post("/drafts/{id}/chat-actions")
async def run_chat_actions(id: str, data: ChatActions):
    built = []
    async with write() as db:
        d = await get(db, Draft, id)
        check(d.kind == "chat", "仅自由对话候选支持确认执行建议功能", 422)
        check(d.status == "pending", "该对话候选已处理", 409)
        t = await get(db, Task, d.task_id, d.project_id)
        meta = dict(d.meta or {})
        proposals = [
            dict(item) if isinstance(item, dict) else {}
            for item in (meta.get("proposals") or [])
        ]
        if data.indices is None:
            indices = [
                i
                for i, proposal in enumerate(proposals)
                if proposal.get("status") == "proposed"
            ]
        else:
            check(
                data.indices and len(set(data.indices)) == len(data.indices),
                "请选择要执行的功能建议",
                422,
            )
            indices = []
            for value in data.indices:
                if (
                    isinstance(value, int)
                    and 0 <= value < len(proposals)
                    and value not in indices
                ):
                    indices.append(value)
            check(len(indices) == len(data.indices), "请选择有效的功能建议", 422)
        check(indices, "没有可执行的功能建议", 422)
        for index in indices:
            check(
                proposals[index].get("status") == "proposed",
                "该功能建议已执行或不可重复执行",
                409,
            )
        for index in indices:
            gen, steps, target = await chat_proposal_generation(
                db, t, d, proposals[index]
            )
            task = Task(
                project_id=d.project_id,
                request=gen.model_dump(),
                steps=steps,
            )
            db.add(task)
            await db.flush()
            await scheduler.register(db, task)
            proposal = dict(proposals[index])
            proposal["status"] = "queued"
            proposal["task_ids"] = [task.id]
            proposal["target_id"] = target.id
            proposal["target_title"] = target.title
            proposals[index] = proposal
            built.append(task)
        meta["proposals"] = proposals
        d.meta = meta
        result = {
            "draft": fields(d),
            "tasks": [task_view(task) for task in built],
        }
    scheduler.wake_up()
    return result


class ManualRepair(BaseModel):
    indices: list[int] = []


@router.post("/memory-changes/{id}/manual-repair")
async def manual_repair(id: str, data: ManualRepair):
    async with write() as db:
        m = await get(db, Memory, id)
        e = await get(db, Entry, m.target, m.project_id)
        check(e.kind == "chapter", "仅章节审校支持人工校对修复", 422)
        check(e.body.strip(), "章节正文为空", 422)
        issues = [
            dict(item) if isinstance(item, dict) else {} for item in (m.issues or [])
        ]
        unresolved = [
            i
            for i, item in enumerate(issues)
            if not item.get("resolved") and not item.get("cleared")
        ]
        indices = data.indices or unresolved
        check(
            indices and all(i in unresolved for i in indices),
            "请选择尚未人工修复的审校问题",
            422,
        )
        stamp = now()
        for i in sorted(set(indices)):
            item = dict(issues[i])
            item["resolved"] = True
            item["manual"] = True
            item["resolved_at"] = stamp
            item["resolved_rev"] = e.rev
            issues[i] = item
        m.issues = issues
        m.rev = e.rev
        m.fingerprint = e.fingerprint
        m.status = (
            "pending"
            if any(not item.get("resolved") for item in issues)
            else "confirmed"
        )
        await db.flush()
        return fields(m)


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
