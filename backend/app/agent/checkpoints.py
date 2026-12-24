"""Per-turn agent checkpoints and atomic rewind support."""

from fastapi import HTTPException
from sqlalchemy import select, text

from ..db import (
    AgentCheckpoint,
    ChapterTimeline,
    Entry,
    Project,
    Version,
    fields,
    refresh_derived,
)
from ..library import invalidate
from ..timeline import chapter_events, sync_chapter_world_events
from .search import sync_entry_fts
from .types import ToolContext

RESTORE_ENTRY_FIELDS = (
    "title",
    "content",
    "body",
    "rich",
    "meta",
    "parent",
    "position",
    "deleted",
)


async def _get_checkpoint(db, ctx: ToolContext, label: str = "") -> AgentCheckpoint:
    checkpoint = await db.scalar(
        select(AgentCheckpoint)
        .where(
            AgentCheckpoint.project_id == ctx.project_id,
            AgentCheckpoint.session_id == ctx.session_id,
            AgentCheckpoint.turn_id == ctx.turn_id,
        )
        .order_by(AgentCheckpoint.created, text("rowid"))
        .limit(1)
    )
    if checkpoint is None:
        checkpoint = AgentCheckpoint(
            project_id=ctx.project_id,
            session_id=ctx.session_id,
            turn_id=ctx.turn_id,
            label=label or "",
            snapshots=[],
            timeline_snapshots=[],
            restored=False,
        )
        db.add(checkpoint)
        await db.flush()
    elif label and not checkpoint.label:
        checkpoint.label = label
    return checkpoint


async def ensure_entry_snapshot(
    db,
    ctx: ToolContext,
    entry: Entry | None,
    *,
    entry_id: str = "",
    existed: bool = True,
    label: str = "",
) -> AgentCheckpoint:
    """Record the first pre-change state of an entry within this turn."""
    checkpoint = await _get_checkpoint(db, ctx, label)
    target_id = entry.id if entry is not None else entry_id
    if not target_id:
        return checkpoint
    snapshots = list(checkpoint.snapshots or [])
    if any(item.get("entry_id") == target_id for item in snapshots):
        return checkpoint
    if existed:
        if entry is None:
            raise HTTPException(422, "缺少待快照条目")
        item = {
            "entry_id": target_id,
            "existed": True,
            "before": fields(entry),
        }
    else:
        item = {"entry_id": target_id, "existed": False, "before": None}
    checkpoint.snapshots = [*snapshots, item]
    if entry is not None and entry.kind == "chapter":
        timelines = list(checkpoint.timeline_snapshots or [])
        if not any(t.get("chapter_id") == entry.id for t in timelines):
            checkpoint.timeline_snapshots = [
                *timelines,
                await _timeline_snapshot(db, ctx.project_id, entry.id),
            ]
    await db.flush()
    return checkpoint


async def _timeline_snapshot(db, project_id: str, chapter_id: str) -> dict:
    records = list(
        await db.scalars(
            select(ChapterTimeline)
            .where(
                ChapterTimeline.project_id == project_id,
                ChapterTimeline.chapter_id == chapter_id,
            )
            .order_by(ChapterTimeline.created, text("rowid"))
        )
    )
    before = [fields(record) for record in records] if records else None
    return {"chapter_id": chapter_id, "before": before}


async def ensure_project_snapshot(
    db, ctx: ToolContext, project: Project, label: str = ""
) -> AgentCheckpoint:
    """Record the project's book info/title before this turn changes it.

    Stored inside the existing snapshots JSON list using a synthetic marker so
    no schema migration is needed; rewind restores it atomically with entries.
    """
    checkpoint = await _get_checkpoint(db, ctx, label)
    snapshots = list(checkpoint.snapshots or [])
    marker = f"__project__:{project.id}"
    if any(item.get("entry_id") == marker for item in snapshots):
        return checkpoint
    checkpoint.snapshots = [
        *snapshots,
        {
            "entry_id": marker,
            "project": True,
            "existed": True,
            "before": {
                "title": project.title,
                "info": dict(project.info or {}),
                "rev": project.rev,
            },
        },
    ]
    await db.flush()
    return checkpoint


async def _restore_project(db, checkpoint: AgentCheckpoint, snap: dict) -> dict:
    marker = str(snap.get("entry_id") or "")
    project_id = marker.split(":", 1)[1] if ":" in marker else checkpoint.project_id
    before = snap.get("before") or {}
    project = await db.get(Project, project_id)
    if project is None or project.id != checkpoint.project_id:
        return {"project_id": project_id, "action": "missing"}
    project.title = before.get("title", project.title)
    project.info = dict(before.get("info") or {})
    project.rev += 1
    await db.flush()
    return {
        "project_id": project.id,
        "action": "restored",
        "title": project.title,
        "rev": project.rev,
    }


async def ensure_timeline_snapshot(
    db, ctx: ToolContext, chapter_id: str, label: str = ""
) -> AgentCheckpoint:
    """Record a chapter's ChapterTimeline records before this turn changes them."""
    checkpoint = await _get_checkpoint(db, ctx, label)
    snapshots = list(checkpoint.timeline_snapshots or [])
    if any(item.get("chapter_id") == chapter_id for item in snapshots):
        return checkpoint
    checkpoint.timeline_snapshots = [
        *snapshots,
        await _timeline_snapshot(db, ctx.project_id, chapter_id),
    ]
    await db.flush()
    return checkpoint


async def _restore_entry(db, checkpoint: AgentCheckpoint, snap: dict) -> dict:
    entry_id = snap["entry_id"]
    existed = bool(snap.get("existed"))
    entry = await db.get(Entry, entry_id)
    if entry is not None and entry.project_id != checkpoint.project_id:
        entry = None
    if existed:
        before = snap.get("before") or {}
        if entry is None:
            return {
                "entry_id": entry_id,
                "action": "missing",
                "kind": before.get("kind", ""),
                "title": before.get("title", ""),
            }
        db.add(
            Version(
                project_id=entry.project_id,
                entry_id=entry.id,
                snapshot=fields(entry),
            )
        )
        for name in RESTORE_ENTRY_FIELDS:
            if name in before:
                setattr(entry, name, before[name])
        entry.rev += 1
        refresh_derived(entry)
        await sync_entry_fts(db, entry)
        await invalidate(db, entry.project_id, {entry.id})
        await db.flush()
        return {
            "entry_id": entry.id,
            "action": "restored",
            "kind": entry.kind,
            "title": entry.title,
            "rev": entry.rev,
            "word_count": entry.word_count,
        }
    if entry is not None and not entry.deleted:
        entry.deleted = True
        entry.rev += 1
        await sync_entry_fts(db, entry)
        await db.flush()
        return {
            "entry_id": entry.id,
            "action": "deleted",
            "kind": entry.kind,
            "title": entry.title,
            "rev": entry.rev,
        }
    return {
        "entry_id": entry_id,
        "action": "skipped",
        "kind": getattr(entry, "kind", ""),
        "title": getattr(entry, "title", ""),
    }


TIMELINE_RESTORE_FIELDS = (
    "task_id",
    "chapter_id",
    "draft_id",
    "rev",
    "fingerprint",
    "status",
    "events",
)


async def _restore_timeline(db, checkpoint: AgentCheckpoint, snap: dict) -> dict:
    chapter_id = snap["chapter_id"]
    before_records = snap.get("before") or []
    before_ids = {record["id"] for record in before_records}
    current = list(
        await db.scalars(
            select(ChapterTimeline).where(
                ChapterTimeline.project_id == checkpoint.project_id,
                ChapterTimeline.chapter_id == chapter_id,
            )
        )
    )
    removed = 0
    for record in current:
        if record.id not in before_ids:
            await db.delete(record)
            removed += 1
    restored = 0
    for saved in before_records:
        record = await db.get(ChapterTimeline, saved["id"])
        if record is None:
            columns = {c.name for c in ChapterTimeline.__table__.columns}
            db.add(
                ChapterTimeline(
                    **{k: v for k, v in saved.items() if k in columns}
                )
            )
        else:
            for name in TIMELINE_RESTORE_FIELDS:
                if name in saved:
                    setattr(record, name, saved[name])
            record.events = list(saved.get("events") or [])
        restored += 1
    await db.flush()
    chapter = await db.get(Entry, chapter_id)
    if chapter is not None and chapter.project_id == checkpoint.project_id:
        if chapter.deleted:
            await sync_chapter_world_events(
                db, checkpoint.project_id, chapter, []
            )
        else:
            events = await chapter_events(db, checkpoint.project_id, chapter_id)
            await sync_chapter_world_events(
                db, checkpoint.project_id, chapter, events
            )
    return {
        "chapter_id": chapter_id,
        "removed": removed,
        "restored": restored,
    }


async def rewind_checkpoint(
    db, checkpoint_id: str, project_id: str | None = None
) -> dict:
    """Atomically restore all entries/timelines recorded by a checkpoint."""
    checkpoint = await db.get(AgentCheckpoint, checkpoint_id)
    if checkpoint is None or (
        project_id is not None and checkpoint.project_id != project_id
    ):
        raise HTTPException(404, "检查点不存在")
    if checkpoint.restored:
        raise HTTPException(409, "检查点已回滚，不能重复恢复")

    restored_entries = []
    restored_projects = []
    for snap in reversed(list(checkpoint.snapshots or [])):
        if snap.get("project"):
            restored_projects.append(
                await _restore_project(db, checkpoint, snap)
            )
        else:
            restored_entries.append(await _restore_entry(db, checkpoint, snap))

    restored_timelines = []
    for snap in reversed(list(checkpoint.timeline_snapshots or [])):
        restored_timelines.append(await _restore_timeline(db, checkpoint, snap))

    checkpoint.restored = True
    await db.flush()
    return {
        "ok": True,
        "checkpoint_id": checkpoint.id,
        "restored_entries": restored_entries,
        "restored_timelines": restored_timelines,
        "restored_projects": restored_projects,
    }
