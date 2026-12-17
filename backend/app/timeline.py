"""Structured per-chapter timeline ledger shared across the whole book."""

import re
from typing import Literal

from pydantic import BaseModel, Field, field_validator
from sqlalchemy import select, text

from .db import ChapterTimeline, Memory
from .textutil import estimate_tokens


def _text(value):
    if isinstance(value, list):
        return "、".join(str(v) for v in value if v)
    if isinstance(value, dict):
        return str(value)
    return str(value or "").strip()


class TimelineEvent(BaseModel):
    order: int = 0
    time: str = ""
    relative: str = ""
    elapsed: str = ""
    location: str = ""
    characters: list[str] = []
    event: str = ""
    evidence: str = ""
    confidence: Literal["explicit", "inferred", "uncertain"] = "explicit"

    @field_validator(
        "time",
        "relative",
        "elapsed",
        "location",
        "event",
        "evidence",
        mode="before",
    )
    @classmethod
    def strings(cls, value):
        return _text(value)

    @field_validator("order", mode="before")
    @classmethod
    def integer(cls, value):
        try:
            return int(value)
        except (TypeError, ValueError):
            return 0

    @field_validator("characters", mode="before")
    @classmethod
    def people(cls, value):
        if isinstance(value, str):
            return [
                v.strip()
                for v in re.split(r"[、,，;；/|\n]", value)
                if v.strip()
            ]
        if isinstance(value, list):
            return [str(v).strip() for v in value if str(v).strip()]
        return []

    @field_validator("confidence", mode="before")
    @classmethod
    def confidence_value(cls, value):
        label = str(value or "").strip().lower()
        if label in ("explicit", "明确"):
            return "explicit"
        if label in ("uncertain", "不确定", "推测"):
            return "uncertain"
        return "inferred"


class ChapterPlan(BaseModel):
    title: str = ""
    events: list[TimelineEvent] = []

    @field_validator("title", mode="before")
    @classmethod
    def title_text(cls, value):
        return _text(value)


class BatchTimeline(BaseModel):
    chapters: list[ChapterPlan] = []


class TimelineUpdate(BaseModel):
    events: list[TimelineEvent] = []


def normalize_events(events):
    result = []
    items = []
    for event in events or []:
        if isinstance(event, TimelineEvent):
            items.append(event.model_dump())
        elif isinstance(event, dict):
            try:
                items.append(TimelineEvent.model_validate(event).model_dump())
            except Exception:
                continue
    if items and any(item.get("order", 0) > 0 for item in items):
        items.sort(key=lambda item: item.get("order") or 10**9)
    for item in items:
        if not (item.get("event") or item.get("time") or item.get("evidence")):
            continue
        item["order"] = len(result) + 1
        result.append(item)
    return result


def format_events(events, compact=False) -> str:
    lines = []
    for index, event in enumerate(normalize_events(events), 1):
        time = event.get("time") or "时间未注明"
        parts = [f"{index}. 时间：{time}"]
        if event.get("relative") and not compact:
            parts.append("相对：" + event["relative"])
        if event.get("elapsed") and not compact:
            parts.append("间隔：" + event["elapsed"])
        if event.get("location"):
            parts.append("地点：" + event["location"])
        if event.get("characters"):
            parts.append("人物：" + "、".join(event["characters"]))
        parts.append("事件：" + event.get("event", ""))
        if event.get("evidence") and not compact:
            parts.append("依据：" + event["evidence"])
        if (
            event.get("confidence")
            and event["confidence"] != "explicit"
            and not compact
        ):
            parts.append("置信：" + event["confidence"])
        lines.append("｜".join(parts))
    return "\n".join(lines)


def _key_events(events):
    events = normalize_events(events)
    if len(events) <= 2:
        return events
    return [events[0], events[-1]]


def _clip_tokens(text, max_tokens):
    if max_tokens <= 0:
        return ""
    if estimate_tokens(text) <= max_tokens:
        return text
    low, high = 0, len(text)
    while low < high:
        mid = (low + high + 1) // 2
        if estimate_tokens(text[:mid] + "…") <= max_tokens:
            low = mid
        else:
            high = mid - 1
    return text[:low].rstrip() + "…"


def render_ledger_blocks(blocks, max_tokens=None):
    """Render chapter timeline blocks with progressive compression.

    Levels: full -> recent chapters full + older first/last key events ->
    recent chapters only last event -> only latest chapter -> clipped text.
    The most recent chapter (at least the previous chapter) is always kept.
    """
    blocks = [(title, normalize_events(events)) for title, events in blocks if events]
    if not blocks:
        return ""

    def render(full_recent, mode):
        lines = []
        total = len(blocks)
        for index, (title, events) in enumerate(blocks):
            rank = total - 1 - index
            if rank < full_recent:
                lines.append(f"【{title}】")
                lines.append(format_events(events))
                continue
            if mode == "ends":
                kept = _key_events(events)
            elif mode == "last":
                kept = events[-1:]
            else:
                continue
            if not kept:
                continue
            lines.append(f"【{title}】（已压缩，共 {len(events)} 条）")
            lines.append(format_events(kept, compact=True))
        return "\n".join(lines)

    full = render(len(blocks), "full")
    if max_tokens is None or estimate_tokens(full) <= max_tokens:
        return full
    levels = [
        (5, "ends"),
        (3, "ends"),
        (3, "last"),
        (1, "last"),
        (0, "last"),
    ]
    for full_recent, mode in levels:
        text = render(full_recent, mode)
        if text and estimate_tokens(text) <= max_tokens:
            return text
    # Extreme fallback: latest chapter's last event only, clipped if needed.
    latest_title, latest_events = blocks[-1]
    text = f"【{latest_title}】\n" + format_events(latest_events[-1:], compact=True)
    if estimate_tokens(text) <= max_tokens:
        return text
    return _clip_tokens(text, max_tokens)


async def timeline_records(db, pid):
    return list(
        await db.scalars(
            select(ChapterTimeline)
            .where(ChapterTimeline.project_id == pid)
            .order_by(ChapterTimeline.created, text("rowid"))
        )
    )


def _pick(records, chapter_id, task_id="", allow_pending=False):
    candidates = [
        r
        for r in records
        if r.chapter_id == chapter_id and r.status != "stale"
    ]
    if task_id:
        pending = [
            r for r in candidates if r.task_id == task_id and r.status == "pending"
        ]
        if pending:
            return pending[-1]
    confirmed = [r for r in candidates if r.status == "confirmed"]
    if confirmed:
        return confirmed[-1]
    if allow_pending:
        pending = [r for r in candidates if r.status == "pending"]
        if pending:
            return pending[-1]
    return None


async def chapter_events(db, pid, chapter_id, task_id=""):
    records = await timeline_records(db, pid)
    record = _pick(records, chapter_id, task_id)
    if record and record.events:
        return normalize_events(record.events)
    return await memory_events(db, pid, chapter_id)


async def memory_events(db, pid, chapter_id):
    memory = await db.scalar(
        select(Memory)
        .where(
            Memory.project_id == pid,
            Memory.target == chapter_id,
            Memory.status == "confirmed",
        )
        .order_by(Memory.created.desc(), text("rowid desc"))
        .limit(1)
    )
    if not memory or not isinstance(memory.details, dict):
        return []
    events = memory.details.get("events")
    if events:
        return normalize_events(events)
    timeline = memory.details.get("timeline") or []
    return normalize_events(
        [{"event": str(line), "confidence": "inferred"} for line in timeline if line]
    )


async def ledger_for_prompt(
    db,
    entries,
    current_id,
    task=None,
    include_current=False,
    exclude_ids=None,
    max_tokens=None,
):
    from .library import chapters

    ordered = chapters(entries)
    index = next((i for i, c in enumerate(ordered) if c.id == current_id), len(ordered))
    selected = ordered[: index + (1 if include_current else 0)]
    excluded = set(exclude_ids or ())
    records = await timeline_records(db, entries[0].project_id if entries else "")
    blocks = []
    for chapter in selected:
        if chapter.id in excluded:
            continue
        record = _pick(records, chapter.id, task.id if task else "")
        events = record.events if record else []
        if not events:
            events = await memory_events(db, chapter.project_id, chapter.id)
        if events:
            blocks.append((chapter.title, events))
    if not blocks and selected:
        last = selected[-1]
        return f"上一章（{last.title}）暂无时间线记录，请依据章纲与前情保持时间连续。"
    return render_ledger_blocks(blocks, max_tokens=max_tokens)


async def book_ledger(db, pid, entries=None):
    from .library import chapters
    from .db import Entry, rows

    if entries is None:
        entries = await rows(db, Entry, pid)
    ordered = chapters(entries)
    records = await timeline_records(db, pid)
    output = []
    for chapter in ordered:
        record = _pick(records, chapter.id, allow_pending=True)
        events = record.events if record else []
        if not events:
            events = await memory_events(db, pid, chapter.id)
        output.append(
            {
                "chapter_id": chapter.id,
                "title": chapter.title,
                "status": record.status if record else ("memory" if events else ""),
                "rev": record.rev if record else chapter.rev,
                "fingerprint": record.fingerprint if record else "",
                "events": normalize_events(events),
                "updated": record.created if record else "",
            }
        )
    return output
