from datetime import datetime, timezone
from typing import Literal

from fastapi import APIRouter
from pydantic import BaseModel, Field
from sqlalchemy import delete, select, text

from .db import (
    ChapterTimeline,
    CharacterRun,
    Document,
    Draft,
    Entry,
    Memory,
    Project,
    Session,
    Step,
    Task,
    Usage,
    Version,
    check,
    fields,
    get,
    refresh_derived,
    rows,
    snapshot,
    uid,
    write,
)
from .timeline import TimelineUpdate, book_ledger, normalize_events

SNAPSHOT_WINDOW = 300
VERSION_KEEP = 100

router = APIRouter()
PARENTS = {
    "story": {""},
    "volume": {"story"},
    "chapter": {"story", "volume"},
    "scene": {"chapter"},
}
GROUPS = {
    "outline": set(PARENTS),
    "characters": {"character", "relation"},
    "world": {"place", "group", "event", "rule", "item", "term", "clue", "style"},
    "templates": {"template"},
}


class Book(BaseModel):
    title: str = Field(min_length=1, max_length=200)
    info: dict = {}
    rev: int = 0


class New(BaseModel):
    title: str = Field(min_length=1, max_length=500)
    kind: str
    content: str = ""
    parent: str = ""
    meta: dict = {}


class Edit(BaseModel):
    rev: int
    title: str | None = Field(None, min_length=1)
    body: str | None = None
    rich: dict | None = None
    content: str | None = None
    meta: dict | None = None
    locked: bool | None = None
    stale: Literal[False] | None = None
    checkpoint: bool = False


def tree(entries, parent=""):
    for item in sorted(
        (e for e in entries if e.kind in PARENTS and e.parent == parent),
        key=lambda e: e.position,
    ):
        yield item
        yield from tree(entries, item.id)


def chapters(entries):
    return [e for e in tree(entries) if e.kind == "chapter"]


def to_doc(body):
    return {
        "type": "doc",
        "content": [
            {"type": "paragraph", "content": [{"type": "text", "text": s}] if s else []}
            for s in body.split("\n")
        ],
    }


def plain(doc):
    if doc["type"] == "text":
        return doc["text"]
    if doc["type"] == "hardBreak":
        return "\n"
    return ("\n" if doc["type"] == "doc" else "").join(
        plain(c) for c in doc.get("content", [])
    )


def preserve(old, body):
    # Protected source paragraphs must occur verbatim, in order, including duplicates.
    lines = iter(body.split("\n"))
    for line in old:
        check(line in lines, "原稿段落已锁定，请在段落之间增补或另建章节重写")


async def same_chapter(db, entry, rev, fp=""):
    """A lock or ‘标为已复核’ changes the edit version, not the reviewed text."""
    if entry.rev == rev:
        return True
    if fp:
        return entry.fingerprint == fp
    if rev > entry.rev or entry.kind != "chapter":
        return False
    old = await db.scalar(
        select(Version.snapshot).where(
            Version.project_id == entry.project_id,
            Version.entry_id == entry.id,
            Version.snapshot["rev"].as_integer() == rev,
        )
    )
    return old is not None and all(
        k in {"rev", "locked", "stale", "deleted", "word_count", "fingerprint"}
        or old.get(k) == v
        for k, v in fields(entry).items()
    )


async def invalidate(db, pid, ids, exclude_task=None):
    if not ids:
        return
    targets = set(ids)
    drafts = await db.scalars(
        select(Draft).where(
            Draft.project_id == pid,
            Draft.target.in_(targets),
            Draft.status == "pending",
        )
    )
    for d in drafts:
        if d.task_id != exclude_task:
            d.stale = True
    memories = await db.scalars(
        select(Memory).where(
            Memory.project_id == pid,
            Memory.target.in_(targets),
            Memory.status != "stale",
        )
    )
    for m in memories:
        if exclude_task and m.draft_id:
            d = await db.get(Draft, m.draft_id)
            if d and d.task_id == exclude_task:
                continue
        m.status = "stale"
    timelines = await db.scalars(
        select(ChapterTimeline).where(
            ChapterTimeline.project_id == pid,
            ChapterTimeline.chapter_id.in_(targets),
            ChapterTimeline.status != "stale",
        )
    )
    for timeline in timelines:
        if exclude_task and timeline.task_id == exclude_task:
            continue
        timeline.status = "stale"


async def _maybe_snapshot(db, e, checkpoint):
    latest = await db.scalar(
        select(Version)
        .where(Version.project_id == e.project_id, Version.entry_id == e.id)
        .order_by(Version.created.desc(), text("rowid desc"))
        .limit(1)
    )
    if latest and not checkpoint:
        try:
            then = datetime.fromisoformat(latest.created)
            if then.tzinfo is None:
                then = then.replace(tzinfo=timezone.utc)
            if (datetime.now(timezone.utc) - then).total_seconds() < SNAPSHOT_WINDOW:
                return
        except ValueError:
            pass
    db.add(Version(project_id=e.project_id, entry_id=e.id, snapshot=fields(e)))


async def _prune_versions(db, e):
    # Only prune when no legacy draft/review relies on old Version snapshots.
    legacy = await db.scalar(
        select(Draft.id)
        .where(Draft.target == e.id, Draft.fingerprint == "")
        .limit(1)
    ) or await db.scalar(
        select(Memory.id)
        .where(Memory.target == e.id, Memory.fingerprint == "")
        .limit(1)
    )
    if legacy:
        return
    old = list(
        await db.scalars(
            select(Version)
            .where(Version.project_id == e.project_id, Version.entry_id == e.id)
            .order_by(Version.created.desc(), text("rowid desc"))
            .offset(VERSION_KEEP)
        )
    )
    for version in old:
        await db.delete(version)


async def edit(db, e, patch, exclude_task=None, checkpoint=False):
    check(e.rev == patch.rev)
    values = patch.model_dump(
        exclude_none=True, exclude={"rev", "checkpoint"}
    )
    values = {k: v for k, v in values.items() if getattr(e, k) != v}
    if not values:
        return e
    check(not e.locked or set(values) <= {"locked", "stale"}, "已锁定，请先解锁")
    old = e.meta.get("protected", [])
    if "meta" in values:
        check(values["meta"].get("protected", []) == old, "不能修改原稿保护范围")
    if "body" in values or "rich" in values:
        check(e.kind == "chapter", "仅章节可编辑正文")
        body = values.get("body", e.body)
        preserve(old, body)
        if not values.get("rich"):
            values["rich"] = to_doc(body)
        try:
            check(plain(values["rich"]) == body, "编辑器正文不一致")
        except (KeyError, TypeError):
            check(False, "正文格式无效", 422)
    flags_only = set(values) <= {"locked", "stale"}
    if not flags_only:
        await _maybe_snapshot(db, e, checkpoint or patch.checkpoint)
    for k, v in values.items():
        setattr(e, k, v)
    e.rev += 1
    refresh_derived(e)
    if not flags_only:
        await _prune_versions(db, e)
    if set(values) - {"stale", "locked", "rich"}:
        entries = await rows(db, Entry, e.project_id)
        affected = {e.id}
        if e.kind == "scene":
            affected.add(e.parent)
        if e.kind in ("story", "volume") or "content" in values:
            affected.update(i.id for i in tree(entries, e.id))
        if e.kind == "chapter" and ("body" in values or "content" in values):
            ordered = chapters(entries)
            if e in ordered:
                affected.update(i.id for i in ordered[ordered.index(e) + 1 :])
        for i in entries:
            if i.id != e.id and i.id in affected and (i.content or i.body):
                i.stale = True
        await invalidate(db, e.project_id, affected, exclude_task)
    return e


@router.get("/projects")
async def books():
    async with Session() as db:
        return (
            await db.scalars(select(Project).order_by(Project.created.desc()))
        ).all()


@router.post("/projects")
async def create_book(p: Book):
    async with write() as db:
        book = Project(id=uid(), title=p.title, info=p.info)
        db.add(book)
        await db.flush()
        root = Entry(id=uid(), project_id=book.id, title="故事总纲", kind="story")
        refresh_derived(root)
        db.add(root)
        chapter = Entry(
            project_id=book.id, title="第一章", parent=root.id, kind="chapter"
        )
        refresh_derived(chapter)
        db.add(chapter)
        return book


@router.patch("/projects/{pid}")
async def update_book(pid: str, p: Book):
    async with write() as db:
        book = await get(db, Project, pid)
        check(book.rev == p.rev)
        book.title = p.title
        book.info = p.info
        book.rev += 1
        return book


@router.delete("/projects/{pid}")
async def remove_book(pid: str):
    async with write() as db:
        book = await get(db, Project, pid)
        for cls in (
            Step,
            CharacterRun,
            Draft,
            Memory,
            ChapterTimeline,
            Usage,
            Task,
            Version,
            Document,
            Entry,
        ):
            await db.execute(delete(cls).where(cls.project_id == pid))
        await db.delete(book)
        return {"ok": True}


def task_view(t):
    return {k: v for k, v in fields(t).items() if k not in ("scratch", "steps")} | {
        "total": len(t.steps),
        "progress": t.scratch.get("progress", {}),
        "conflict_review": t.scratch.get("conflict_review", ""),
        "timeline_plan": t.scratch.get("batch_timeline", {}),
        "revise_count": t.scratch.get("revise_count"),
        "organization": {
            k: t.scratch[k]
            for k in ("organized", "originals", "groups", "origin", "undone")
            if k in t.scratch
        },
    }


def token_totals(records):
    totals = {
        "count": 0,
        "input_tokens": 0,
        "output_tokens": 0,
        "total_tokens": 0,
        "cache_read_tokens": 0,
        "cache_write_tokens": 0,
    }
    for record in records:
        totals["count"] += 1
        tokens = record.tokens or {}
        inp = tokens.get("input_tokens")
        if inp is None:
            inp = tokens.get("prompt_tokens", tokens.get("promptTokenCount", 0))
        out = tokens.get("output_tokens")
        if out is None:
            out = tokens.get(
                "completion_tokens", tokens.get("candidatesTokenCount", 0)
            )
        total = tokens.get("total_tokens", tokens.get("totalTokenCount"))
        if total is None:
            total = (inp or 0) + (out or 0)
        cache_read = tokens.get("cache_read_tokens")
        if cache_read is None:
            cache_read = tokens.get("cache_read_input_tokens")
        if cache_read is None:
            cache_read = tokens.get("cachedContentTokenCount")
        if cache_read is None:
            cache_read = tokens.get("prompt_cache_hit_tokens", 0)
        if cache_read is None:
            details = tokens.get("prompt_tokens_details") or {}
            cache_read = details.get("cached_tokens", 0)
        cache_write = tokens.get("cache_write_tokens")
        if cache_write is None:
            cache_write = tokens.get("cache_creation_input_tokens", 0)
        totals["input_tokens"] += inp or 0
        totals["output_tokens"] += out or 0
        totals["total_tokens"] += total or 0
        totals["cache_read_tokens"] += cache_read or 0
        totals["cache_write_tokens"] += cache_write or 0
    return totals


async def _review_view(db, row, by_id, compatible):
    if isinstance(row, Draft) and (row.kind != "repair" or row.stale):
        return row
    entry = by_id.get(row.target)
    if (
        not entry
        or row.rev == entry.rev
        or row.status not in ("pending", "confirmed")
    ):
        return row
    key = (entry.id, row.rev, getattr(row, "fingerprint", ""))
    if key not in compatible:
        compatible[key] = await same_chapter(
            db, entry, row.rev, getattr(row, "fingerprint", "")
        )
    return fields(row) | {"usable_rev": entry.rev} if compatible[key] else row


def _clone(row):
    return dict(row) if isinstance(row, dict) else fields(row)


async def _ai_state(db, pid):
    entries = await rows(db, Entry, pid)
    by_id = {e.id: e for e in entries}
    compatible = {}
    drafts = []
    for d in await rows(db, Draft, pid):
        item = _clone(await _review_view(db, d, by_id, compatible))
        if d.status not in ("pending", "organizing"):
            item["content"] = ""
        drafts.append(item)
    memories = [
        _clone(await _review_view(db, m, by_id, compatible))
        for m in await rows(db, Memory, pid)
    ]
    tasks = [task_view(t) for t in await rows(db, Task, pid)]
    usage = await rows(db, Usage, pid)
    return {
        "tasks": tasks,
        "drafts": drafts,
        "memory": memories,
        "usage_summary": token_totals(usage),
    }


@router.get("/projects/{pid}")
async def workspace(pid: str):
    async with snapshot() as db:
        book = await get(db, Project, pid)
        docs = (
            (
                await db.execute(
                    select(Document.id, Document.name).where(Document.project_id == pid)
                )
            )
            .mappings()
            .all()
        )
        entries = await rows(db, Entry, pid)
        by_id = {e.id: e for e in entries}
        compatible = {}
        usage = await rows(db, Usage, pid)
        return {
            "book": book,
            "entries": entries,
            "documents": docs,
            "drafts": [
                await _review_view(db, d, by_id, compatible)
                for d in await rows(db, Draft, pid)
            ],
            "memory": [
                await _review_view(db, m, by_id, compatible)
                for m in await rows(db, Memory, pid)
            ],
            "tasks": [task_view(t) for t in await rows(db, Task, pid)],
            "usage": usage,
            "usage_summary": token_totals(usage),
        }


@router.get("/projects/{pid}/bootstrap")
async def bootstrap(pid: str):
    async with snapshot() as db:
        book = await get(db, Project, pid)
        docs = (
            (
                await db.execute(
                    select(Document.id, Document.name).where(Document.project_id == pid)
                )
            )
            .mappings()
            .all()
        )
        entries = []
        for e in await rows(db, Entry, pid):
            item = fields(e)
            item["has_body"] = bool(e.body)
            item["body"] = ""
            item["rich"] = {}
            entries.append(item)
        return {"book": book, "entries": entries, "documents": docs}


@router.get("/projects/{pid}/ai-state")
async def ai_state(pid: str):
    async with snapshot() as db:
        await get(db, Project, pid)
        return await _ai_state(db, pid)


@router.get("/projects/{pid}/timeline")
async def timeline(pid: str):
    async with snapshot() as db:
        await get(db, Project, pid)
        return {"chapters": await book_ledger(db, pid)}


@router.put("/projects/{pid}/timeline/{chapter_id}")
async def save_timeline(pid: str, chapter_id: str, data: TimelineUpdate):
    async with write() as db:
        entry = await get(db, Entry, chapter_id, pid)
        check(entry.kind == "chapter", "仅章节可维护时间线", 422)
        events = normalize_events(data.events)
        records = list(
            await db.scalars(
                select(ChapterTimeline)
                .where(
                    ChapterTimeline.project_id == pid,
                    ChapterTimeline.chapter_id == chapter_id,
                    ChapterTimeline.status != "stale",
                )
                .order_by(ChapterTimeline.created, text("rowid"))
            )
        )
        target = next(
            (r for r in reversed(records) if r.status == "confirmed"),
            records[-1] if records else None,
        )
        for record in records:
            if record is not target:
                record.status = "stale"
        if target:
            target.events = events
            target.status = "confirmed"
            target.task_id = ""
            target.draft_id = ""
            target.rev = entry.rev
            target.fingerprint = entry.fingerprint
        else:
            target = ChapterTimeline(
                id=uid(),
                project_id=pid,
                task_id="",
                chapter_id=chapter_id,
                draft_id="",
                rev=entry.rev,
                fingerprint=entry.fingerprint,
                status="confirmed",
                events=events,
            )
            db.add(target)
        await db.flush()
        return fields(target)


@router.get("/projects/{pid}/trash")
async def trash(pid: str):
    async with Session() as db:
        await get(db, Project, pid)
        deleted = await rows(db, Entry, pid, include_deleted=True)
        return [
            {
                k: getattr(e, k)
                for k in (
                    "id",
                    "kind",
                    "title",
                    "parent",
                    "position",
                    "rev",
                    "created",
                )
            }
            for e in deleted
            if e.deleted
        ]


async def create_entry(db, pid, p):
    entries = await rows(db, Entry, pid)
    if p.kind in PARENTS:
        parent = await get(db, Entry, p.parent, pid)
        check(parent.kind in PARENTS[p.kind], "不允许的大纲层级", 422)
    else:
        check(not p.parent, "资料无需父节点", 422)
    item = Entry(
        id=uid(),
        project_id=pid,
        position=max([i.position for i in entries] + [0]) + 1,
        **p.model_dump(),
    )
    refresh_derived(item)
    db.add(item)
    await db.flush()
    return item


@router.post("/projects/{pid}/reorder")
async def reorder(pid: str, ids: list[str]):
    async with write() as db:
        items = [await get(db, Entry, i, pid) for i in ids]
        check(
            len(set(ids)) == len(ids) and len({i.parent for i in items}) == 1,
            "仅可在同级排序",
        )
        if items and items[0].kind in PARENTS:
            all_entries = await rows(db, Entry, pid)
            before = [c.id for c in chapters(all_entries)]
            for n, i in enumerate(items):
                i.position = n
            after = [c.id for c in chapters(all_entries)]
            first = next(
                (n for n, (a, b) in enumerate(zip(before, after)) if a != b),
                min(len(before), len(after)),
            )
            affected = set(after[first:])
            for c in chapters(all_entries):
                if c.id in affected:
                    c.stale = bool(c.body)
            await invalidate(db, pid, affected)
        else:
            for n, i in enumerate(items):
                i.position = n
        return {"ok": True}


@router.get("/projects/{pid}/{group}")
async def entries(pid: str, group: str):
    async with Session() as db:
        return [
            e for e in await rows(db, Entry, pid) if e.kind in GROUPS.get(group, set())
        ]


@router.post("/projects/{pid}/{group}")
async def add(pid: str, group: str, p: New):
    async with write() as db:
        await get(db, Project, pid)
        check(
            p.kind in GROUPS.get(group, set()) and p.kind != "story",
            "资料类型错误",
            422,
        )
        return await create_entry(db, pid, p)


@router.get("/chapters/{id}")
@router.get("/entries/{id}")
async def read(id: str):
    async with Session() as db:
        return await get(db, Entry, id)


@router.patch("/chapters/{id}")
@router.patch("/entries/{id}")
async def patch(id: str, p: Edit):
    async with write() as db:
        return await edit(db, await get(db, Entry, id), p)


@router.delete("/entries/{id}")
async def remove_entry(id: str):
    async with write() as db:
        e = await get(db, Entry, id)
        check(e.kind != "story", "故事总纲不能删除", 422)
        entries = await rows(db, Entry, e.project_id)
        affected = [e] + list(tree(entries, e.id))
        ids = {i.id for i in affected}
        for i in affected:
            i.deleted = True
            i.rev += 1
        await invalidate(db, e.project_id, ids)
        return {"deleted": sorted(ids)}


@router.post("/entries/{id}/restore")
async def restore_entry(id: str):
    async with write() as db:
        e = await get(db, Entry, id, allow_deleted=True)
        check(e.deleted, "条目未删除")
        if e.parent:
            parent = await get(db, Entry, e.parent, e.project_id, allow_deleted=True)
            check(not parent.deleted, "请先恢复上级条目")
        e.deleted = False
        e.rev += 1
        return e


@router.get("/chapters/{id}/versions")
async def versions(id: str):
    async with Session() as db:
        return (
            await db.scalars(
                select(Version)
                .where(Version.entry_id == id)
                .order_by(Version.created.desc(), text("rowid desc"))
            )
        ).all()


@router.post("/entries/{id}/restore/{vid}")
async def restore(id: str, vid: str, rev: int):
    async with write() as db:
        v = await get(db, Version, vid)
        check(v.entry_id == id)
        s = v.snapshot
        return await edit(
            db,
            await get(db, Entry, id),
            Edit(**(s | {"rev": rev, "locked": False, "stale": None})),
            checkpoint=True,
        )
