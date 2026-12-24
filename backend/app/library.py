from datetime import datetime, timezone
from typing import Literal

from fastapi import APIRouter
from pydantic import BaseModel, Field
from sqlalchemy import delete, select, text

from .agent.search import delete_project_fts, sync_entry_fts
from .db import (
    AgentApproval,
    AgentCheckpoint,
    AgentMessage,
    AgentSession,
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
from .paragraphs import (
    ensure_doc_ids,
    has_complete_paragraph_ids,
    hydrate_doc,
    reconcile_body_to_doc,
)
from .paragraphs import to_doc as build_doc
from .timeline import (
    EVENT_META_KEYS,
    WORLD_EVENT_SOURCE,
    TimelineUpdate,
    apply_world_event_to_ledger,
    book_ledger,
    chapter_events,
    remove_world_event_from_ledger,
    save_chapter_timeline,
    sync_chapter_world_events,
    sync_project_world_timeline,
)

SNAPSHOT_WINDOW = 300
VERSION_KEEP = 100

router = APIRouter()
PARENTS = {
    "story": {""},
    "volume": {"story"},
    "chapter": {"story", "volume", "branch"},
    "branch": {"chapter"},
    "scene": {"chapter"},
}
GROUPS = {
    "outline": set(PARENTS),
    "characters": {"character", "relation"},
    "world": {"place", "group", "event", "rule", "item", "term", "clue", "style"},
    "templates": {"template"},
}
SHORT_ONLY_ONE = "短篇模式全篇只有一章"


def is_short(book):
    from .short import is_short as shared_is_short

    return shared_is_short(book)


def reject_short(book, msg=SHORT_ONLY_ONE):
    check(not is_short(book), msg, 422)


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


class NewBranch(BaseModel):
    title: str = Field("分支", min_length=1, max_length=500)
    chapter_title: str = Field("分支章节", min_length=1, max_length=500)
    content: str = ""
    body: str = ""
    copy_source: bool = False


class NewBranchWithFork(NewBranch):
    fork_chapter_id: str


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


def branches(entries):
    return [e for e in tree(entries) if e.kind == "branch"]


def chapter_branch(entries, chapter):
    """Return the branch container a chapter belongs to, or None on mainline."""
    parent = next((e for e in entries if e.id == chapter.parent), None)
    return parent if parent is not None and parent.kind == "branch" else None


def mainline_chapters(entries):
    return [c for c in chapters(entries) if chapter_branch(entries, c) is None]


def branch_descendants(entries, chapter):
    """All chapters inside branches forked directly from ``chapter``."""
    result = []
    for branch in sorted(
        (e for e in entries if e.kind == "branch" and e.parent == chapter.id),
        key=lambda e: (e.position, e.created, e.id),
    ):
        for item in tree(entries, branch.id):
            if item.kind == "chapter":
                result.append(item)
    return result


def _dedupe(entries):
    seen = set()
    result = []
    for item in entries:
        if item.id not in seen:
            seen.add(item.id)
            result.append(item)
    return result


def chapter_path(entries, current, include_current=False):
    """Narrative predecessor chapters for ``current`` with branch isolation.

    Mainline chapters see only mainline predecessors. A chapter inside a branch
    sees the fork chapter's full path plus earlier chapters in the same branch;
    alternative branches are excluded from its context and timeline.
    """
    if current is None or current.kind != "chapter":
        return []
    by_id = {e.id: e for e in entries}

    def inclusive(chapter, seen):
        if chapter.id in seen:
            return [chapter]
        seen = seen | {chapter.id}
        parent = by_id.get(chapter.parent)
        if parent is not None and parent.kind == "branch":
            fork = by_id.get(parent.parent)
            prefix = []
            if fork is not None and fork.kind == "chapter":
                prefix = inclusive(fork, seen)
            siblings = sorted(
                (
                    e
                    for e in entries
                    if e.kind == "chapter" and e.parent == parent.id
                ),
                key=lambda e: (e.position, e.created, e.id),
            )
            idx = next((i for i, c in enumerate(siblings) if c.id == chapter.id), -1)
            if idx >= 0:
                return _dedupe(prefix + siblings[: idx + 1])
            return _dedupe(prefix + [chapter])
        main = mainline_chapters(entries)
        idx = next((i for i, c in enumerate(main) if c.id == chapter.id), -1)
        if idx >= 0:
            return main[: idx + 1]
        return [chapter]

    path = inclusive(current, set())
    return path if include_current else path[:-1]


def downstream_chapters(entries, chapter, include_self=False):
    """Chapters narratively downstream of ``chapter`` within its own branch.

    Forking branches inherit their fork chapter as upstream, so edits to a fork
    chapter also mark chapters inside branches forked from it. Sibling branches
    forked from the same chapter stay isolated from each other.
    """
    by_id = {e.id: e for e in entries}
    result = [chapter] if include_self else []
    parent = by_id.get(chapter.parent)
    if parent is not None and parent.kind == "branch":
        siblings = sorted(
            (e for e in entries if e.kind == "chapter" and e.parent == parent.id),
            key=lambda e: (e.position, e.created, e.id),
        )
        idx = next((i for i, c in enumerate(siblings) if c.id == chapter.id), -1)
        later = siblings[idx + 1 :] if idx >= 0 else []
        for c in later:
            result.append(c)
            result.extend(branch_descendants(entries, c))
        result.extend(branch_descendants(entries, chapter))
    else:
        main = mainline_chapters(entries)
        idx = next((i for i, c in enumerate(main) if c.id == chapter.id), -1)
        later = main[idx + 1 :] if idx >= 0 else []
        for c in later:
            result.append(c)
            result.extend(branch_descendants(entries, c))
        result.extend(branch_descendants(entries, chapter))
    return _dedupe(result)


def to_doc(body):
    return build_doc(body)


def _entry_view(e):
    if e.kind == "chapter" and not has_complete_paragraph_ids(e.rich, e.body):
        return fields(e) | {"rich": hydrate_doc(e.rich, e.body, entry_id=e.id)}
    return e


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


async def invalidate(
    db,
    pid,
    ids,
    exclude_task=None,
    keep_memories=False,
    timeline_ids=None,
):
    targets = set(ids or ())
    tl_targets = targets if timeline_ids is None else set(timeline_ids)
    if not targets and not tl_targets:
        return
    if targets:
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
        if not keep_memories:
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
    if tl_targets:
        timelines = await db.scalars(
            select(ChapterTimeline).where(
                ChapterTimeline.project_id == pid,
                ChapterTimeline.chapter_id.in_(tl_targets),
                ChapterTimeline.status != "stale",
            )
        )
        stale_chapters = set()
        for timeline in timelines:
            if exclude_task and timeline.task_id == exclude_task:
                continue
            timeline.status = "stale"
            stale_chapters.add(timeline.chapter_id)
        for chapter_id in stale_chapters:
            chapter = await db.get(Entry, chapter_id)
            if chapter is not None and chapter.project_id == pid:
                events = await chapter_events(db, pid, chapter_id)
                await sync_chapter_world_events(db, pid, chapter, events)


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


async def edit(
    db,
    e,
    patch,
    exclude_task=None,
    checkpoint=False,
    manual=False,
    invalidate_timelines: Literal["self", "cascade", "none"] = "self",
    allow_short_content: bool = False,
):
    check(e.rev == patch.rev)
    values = patch.model_dump(
        exclude_none=True, exclude={"rev", "checkpoint"}
    )
    values = {k: v for k, v in values.items() if getattr(e, k) != v}
    if not values:
        return e
    if e.kind == "chapter" and not allow_short_content:
        book = await get(db, Project, e.project_id)
        if "content" in values:
            reject_short(book, "短篇的章纲由事件线生成")
        if is_short(book) and "meta" in values:
            old_events = (
                (e.meta or {}).get("events") if isinstance(e.meta, dict) else None
            )
            new_events = (
                (values.get("meta") or {}).get("events")
                if isinstance(values.get("meta"), dict)
                else None
            )
            check(
                new_events == old_events,
                "短篇的事件线请通过事件线接口或 update_event_line 更新",
                422,
            )
    check(not e.locked or set(values) <= {"locked", "stale"}, "已锁定，请先解锁")
    old = e.meta.get("protected", [])
    if "meta" in values:
        check(values["meta"].get("protected", []) == old, "不能修改原稿保护范围")
    if "body" in values or "rich" in values:
        check(e.kind == "chapter", "仅章节可编辑正文")
        body = values.get("body", e.body)
        preserve(old, body)
        if not values.get("rich"):
            values["rich"] = reconcile_body_to_doc(
                e.rich, e.body, body, entry_id=e.id
            )
        else:
            try:
                check(plain(values["rich"]) == body, "编辑器正文不一致")
            except (KeyError, TypeError):
                check(False, "正文格式无效", 422)
            values["rich"] = ensure_doc_ids(
                values["rich"], e.rich, e.body, entry_id=e.id
            )
    flags_only = set(values) <= {"locked", "stale"}
    old_meta = dict(e.meta or {})
    if not flags_only:
        await _maybe_snapshot(db, e, checkpoint or patch.checkpoint)
    for k, v in values.items():
        setattr(e, k, v)
    e.rev += 1
    refresh_derived(e)
    if not flags_only:
        await _prune_versions(db, e)
    if e.kind == "event" and (set(values) & {"title", "content", "meta"}):
        meta = e.meta if isinstance(e.meta, dict) else {}
        old_linked = str(old_meta.get("chapter_id") or "").strip()
        new_linked = str(meta.get("chapter_id") or "").strip()
        if old_linked and old_linked != new_linked:
            if isinstance(e.meta, dict):
                e.meta = {
                    k: v
                    for k, v in e.meta.items()
                    if k
                    not in (
                        "order",
                        "chapter_title",
                        "paragraph_ids",
                        "paragraphs",
                    )
                }
                refresh_derived(e)
                meta = e.meta
            await remove_world_event_from_ledger(
                db,
                e.project_id,
                e,
                chapter_id=old_linked,
                order=old_meta.get("order"),
            )
        if new_linked:
            if meta.get("source") != WORLD_EVENT_SOURCE:
                e.meta = {**meta, "source": WORLD_EVENT_SOURCE}
                refresh_derived(e)
            if "title" in values and "content" not in values:
                e.content = e.title
                refresh_derived(e)
            await apply_world_event_to_ledger(db, e.project_id, e)
        elif old_linked and e.meta.get("source") == WORLD_EVENT_SOURCE:
            e.meta = {
                k: v
                for k, v in (e.meta or {}).items()
                if k != "source"
            }
            refresh_derived(e)
    if e.kind == "chapter" and "title" in values:
        events = await chapter_events(db, e.project_id, e.id)
        await sync_chapter_world_events(db, e.project_id, e, events)
    if set(values) - {"stale", "locked", "rich"}:
        entries = await rows(db, Entry, e.project_id)
        affected = {e.id}
        if e.kind == "scene":
            affected.add(e.parent)
        if e.kind in ("story", "volume", "branch") or "content" in values:
            affected.update(i.id for i in tree(entries, e.id))
        if e.kind == "chapter" and ("body" in values or "content" in values):
            affected.update(
                i.id for i in downstream_chapters(entries, e)
            )
        for i in entries:
            if i.id != e.id and i.id in affected and (i.content or i.body):
                i.stale = True
        # Manual edits only flag upstream changes for the editor to review;
        # they do not automatically expire review results. The author decides
        # whether to re-review or complete a manual repair.
        invalid = affected if not manual else {e.id}
        # Never blindly cascade-destroy downstream chapter timelines on edit:
        # default "self" only expires the edited chapter itself; Agent edits
        # pass "none" and let the AI selectively invalidate/patch segments.
        if invalidate_timelines == "none":
            tl_ids = set()
        elif invalidate_timelines == "cascade":
            tl_ids = invalid
        else:
            tl_ids = {e.id} if e.kind == "chapter" else (
                {e.parent} if e.kind == "scene" and e.parent else set()
            )
        await invalidate(
            db,
            e.project_id,
            invalid,
            exclude_task,
            keep_memories=manual,
            timeline_ids=tl_ids,
        )
    await sync_entry_fts(db, e)
    return e


@router.get("/projects")
async def books():
    async with Session() as db:
        return (
            await db.scalars(select(Project).order_by(Project.created.desc()))
        ).all()


@router.post("/projects")
async def create_book(p: Book):
    mode = p.info.get("mode")
    check(mode in (None, "novel", "short"), "不支持的作品模式", 422)
    async with write() as db:
        book = Project(id=uid(), title=p.title, info=p.info)
        db.add(book)
        await db.flush()
        root = Entry(id=uid(), project_id=book.id, title="故事总纲", kind="story")
        refresh_derived(root)
        db.add(root)
        if mode == "short":
            chapter = Entry(
                project_id=book.id,
                title=p.title[:500],
                parent=root.id,
                kind="chapter",
                meta={"events": []},
                rich=to_doc(""),
            )
        else:
            chapter = Entry(
                project_id=book.id,
                title="第一章",
                parent=root.id,
                kind="chapter",
                rich=to_doc(""),
            )
        refresh_derived(chapter)
        db.add(chapter)
        await db.flush()
        await sync_entry_fts(db, root)
        await sync_entry_fts(db, chapter)
        return book


@router.patch("/projects/{pid}")
async def update_book(pid: str, p: Book):
    async with write() as db:
        book = await get(db, Project, pid)
        check(book.rev == p.rev)
        old_info = book.info if isinstance(book.info, dict) else {}
        old_mode = old_info.get("mode") or "novel"
        new_mode = p.info.get("mode") or "novel"
        check(old_mode == new_mode, "创建后不能切换小说模式", 422)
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
            AgentApproval,
            AgentCheckpoint,
            AgentMessage,
            AgentSession,
        ):
            await db.execute(delete(cls).where(cls.project_id == pid))
        await delete_project_fts(db, pid)
        await db.delete(book)
        return {"ok": True}


def task_view(t):
    return {k: v for k, v in fields(t).items() if k not in ("scratch", "steps")} | {
        "total": len(t.steps),
        "progress": t.scratch.get("progress", {}),
        "conflict_review": t.scratch.get("conflict_review", ""),
        "timeline_plan": t.scratch.get("batch_timeline", {}),
        "revise_count": t.scratch.get("revise_count"),
        "split_count": t.scratch.get("split_count"),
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
    async with write() as db:
        await get(db, Project, pid)
        await sync_project_world_timeline(db, pid)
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
            "entries": [_entry_view(e) for e in entries],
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
    async with write() as db:
        await get(db, Project, pid)
        await sync_project_world_timeline(db, pid)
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
        target = await save_chapter_timeline(db, pid, entry, data.events)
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
    if p.kind in {"chapter", "volume", "branch", "scene"}:
        reject_short(await get(db, Project, pid))
    if p.kind == "event":
        meta = dict(p.meta or {})
        chapter_id = str(meta.get("chapter_id") or "").strip()
        if chapter_id:
            chapter = await get(db, Entry, chapter_id, pid)
            check(chapter.kind == "chapter", "时间线条目关联的不是章节", 422)
            events = await chapter_events(db, pid, chapter_id)
            event = {
                "event": (p.content or p.title or "").strip(),
                "confidence": "explicit",
            }
            for key in EVENT_META_KEYS:
                if key in meta and meta.get(key) not in ("", [], None):
                    event[key] = meta[key]
            try:
                order = int(meta.get("order") or 0)
            except (TypeError, ValueError):
                order = 0
            if 1 <= order <= len(events):
                event["order"] = order
                events[order - 1] = event
                target_order = order
            else:
                event["order"] = len(events) + 1
                events.append(event)
                target_order = len(events)
            await save_chapter_timeline(db, pid, chapter, events)
            refreshed = await rows(db, Entry, pid)
            mirror = next(
                (
                    e
                    for e in refreshed
                    if e.kind == "event"
                    and (e.meta or {}).get("source") == WORLD_EVENT_SOURCE
                    and (e.meta or {}).get("chapter_id") == chapter_id
                    and int((e.meta or {}).get("order") or 0) == target_order
                ),
                None,
            )
            if mirror is not None:
                return mirror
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
        rich=to_doc("") if p.kind == "chapter" else {},
        **p.model_dump(),
    )
    refresh_derived(item)
    db.add(item)
    await db.flush()
    await sync_entry_fts(db, item)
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
            by_id = {e.id: e for e in all_entries}
            before = [c.id for c in chapters(all_entries)]
            for n, i in enumerate(items):
                i.position = n
            after = [c.id for c in chapters(all_entries)]
            affected = set()
            for a, b in zip(before, after):
                if a != b and a in by_id:
                    affected.update(
                        c.id
                        for c in downstream_chapters(
                            all_entries, by_id[a], include_self=True
                        )
                    )
            if len(before) != len(after):
                affected.update(set(after) - set(before))
            for c in chapters(all_entries):
                if c.id in affected:
                    c.stale = bool(c.body)
            await invalidate(db, pid, affected, timeline_ids=set())
        else:
            for n, i in enumerate(items):
                i.position = n
        return {"ok": True}


async def create_branch(db, pid, fork_chapter_id, p: NewBranch):
    reject_short(await get(db, Project, pid))
    fork = await get(db, Entry, fork_chapter_id, pid)
    check(fork.kind == "chapter", "只能在章节后创建分支", 422)
    entries = await rows(db, Entry, pid)
    branch = Entry(
        id=uid(),
        project_id=pid,
        kind="branch",
        title=p.title,
        parent=fork.id,
        position=max([i.position for i in entries] + [0]) + 1,
        rich={},
    )
    refresh_derived(branch)
    db.add(branch)
    await db.flush()
    await sync_entry_fts(db, branch)
    chapter = await create_entry(
        db,
        pid,
        New(
            kind="chapter",
            title=p.chapter_title,
            parent=branch.id,
            content=fork.content if p.copy_source and not p.content else p.content,
            meta={},
        ),
    )
    if p.copy_source and fork.body:
        await edit(
            db,
            chapter,
            Edit(rev=chapter.rev, body=fork.body),
            checkpoint=True,
        )
    elif p.body:
        await edit(
            db,
            chapter,
            Edit(rev=chapter.rev, body=p.body),
            checkpoint=True,
        )
    await db.flush()
    return {"branch": branch, "chapter": chapter}


@router.get("/projects/{pid}/branches")
async def list_branches(pid: str):
    async with Session() as db:
        await get(db, Project, pid)
        entries = await rows(db, Entry, pid)
        result = []
        for branch in branches(entries):
            fork = next((e for e in entries if e.id == branch.parent), None)
            result.append(
                {
                    **fields(branch),
                    "fork_chapter_id": branch.parent,
                    "fork_chapter_title": fork.title if fork else "",
                    "chapters": [
                        {
                            "id": e.id,
                            "title": e.title,
                            "rev": e.rev,
                            "word_count": e.word_count,
                            "position": e.position,
                        }
                        for e in sorted(
                            (
                                x
                                for x in entries
                                if x.kind == "chapter" and x.parent == branch.id
                            ),
                            key=lambda x: (x.position, x.created, x.id),
                        )
                    ],
                }
            )
        return result


@router.post("/projects/{pid}/branches")
async def add_branch(pid: str, p: NewBranchWithFork):
    async with write() as db:
        await get(db, Project, pid)
        result = await create_branch(db, pid, p.fork_chapter_id, p)
        return {
            "branch": _entry_view(result["branch"]),
            "chapter": _entry_view(result["chapter"]),
            "branch_id": result["branch"].id,
            "chapter_id": result["chapter"].id,
        }


@router.post("/projects/{pid}/chapters/{chapter_id}/branches")
async def add_chapter_branch(pid: str, chapter_id: str, p: NewBranch):
    async with write() as db:
        await get(db, Project, pid)
        result = await create_branch(db, pid, chapter_id, p)
        return {
            "branch": _entry_view(result["branch"]),
            "chapter": _entry_view(result["chapter"]),
            "branch_id": result["branch"].id,
            "chapter_id": result["chapter"].id,
        }


@router.get("/projects/{pid}/{group}")
async def entries(pid: str, group: str):
    if group == "world":
        async with write() as db:
            await get(db, Project, pid)
            await sync_project_world_timeline(db, pid)
            return [
                e
                for e in await rows(db, Entry, pid)
                if e.kind in GROUPS.get(group, set())
            ]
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
        return _entry_view(await get(db, Entry, id))


@router.patch("/chapters/{id}")
@router.patch("/entries/{id}")
async def patch(id: str, p: Edit):
    async with write() as db:
        return await edit(db, await get(db, Entry, id), p, manual=True)


@router.delete("/entries/{id}")
async def remove_entry(id: str):
    async with write() as db:
        e = await get(db, Entry, id)
        check(e.kind != "story", "故事总纲不能删除", 422)
        check(
            not (e.kind == "chapter" and is_short(await db.get(Project, e.project_id))),
            "短篇模式必须保留唯一章节",
            422,
        )
        entries = await rows(db, Entry, e.project_id)
        affected = [e] + list(tree(entries, e.id))
        ids = {i.id for i in affected}
        linked_events = [
            i
            for i in affected
            if i.kind == "event"
            and isinstance(i.meta, dict)
            and i.meta.get("chapter_id")
        ]
        for item in linked_events:
            await remove_world_event_from_ledger(db, e.project_id, item)
        for i in affected:
            if not i.deleted:
                i.deleted = True
                i.rev += 1
                await sync_entry_fts(db, i)
        for i in affected:
            if i.kind == "chapter":
                await sync_chapter_world_events(db, e.project_id, i, [])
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
        await sync_entry_fts(db, e)
        if e.kind == "chapter":
            events = await chapter_events(db, e.project_id, e.id)
            await sync_chapter_world_events(db, e.project_id, e, events)
        elif (
            e.kind == "event"
            and isinstance(e.meta, dict)
            and e.meta.get("chapter_id")
        ):
            await apply_world_event_to_ledger(db, e.project_id, e)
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
            manual=True,
        )
