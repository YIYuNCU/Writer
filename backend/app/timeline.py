"""Structured per-chapter timeline ledger shared across the whole book."""

import re
from typing import Literal

from pydantic import BaseModel, field_validator
from sqlalchemy import select, text

from .db import ChapterTimeline, Entry, Memory, refresh_derived, rows, uid
from .paragraphs import extract_paragraphs
from .textutil import estimate_tokens

WORLD_EVENT_SOURCE = "timeline_ledger"
EVENT_META_KEYS = (
    "time",
    "relative",
    "elapsed",
    "location",
    "characters",
    "evidence",
    "confidence",
    "paragraph_ids",
    "paragraphs",
)


def _text(value):
    if isinstance(value, list):
        return "、".join(str(v) for v in value if v)
    if isinstance(value, dict):
        return str(value)
    return str(value or "").strip()


def _parse_paragraph_numbers(value) -> list[int]:
    """Parse 1-based paragraph indices from ints, lists, or strings like '2-4' / '第2、3段'."""
    nums: list[int] = []
    if isinstance(value, int) and not isinstance(value, bool):
        if value > 0:
            nums.append(value)
    elif isinstance(value, str):
        for token in re.split(r"[、,，;；/|\s]+", value.strip()):
            token = token.strip().lstrip("第").rstrip("段行")
            if not token:
                continue
            range_match = re.match(r"^(\d+)\s*[-~～至到]\s*(\d+)$", token)
            if range_match:
                lo, hi = int(range_match.group(1)), int(range_match.group(2))
                if lo > hi:
                    lo, hi = hi, lo
                if lo > 0 and hi - lo <= 200:
                    nums.extend(range(lo, hi + 1))
                continue
            if token.isdigit() and int(token) > 0:
                nums.append(int(token))
    elif isinstance(value, list):
        for item in value:
            nums.extend(_parse_paragraph_numbers(item))
    seen: set[int] = set()
    ordered: list[int] = []
    for num in sorted(nums):
        if num not in seen:
            seen.add(num)
            ordered.append(num)
    return ordered


def format_paragraph_numbers(numbers: list[int]) -> str:
    """Format sorted 1-based paragraph numbers concisely, e.g. '第2、3段' or '第2-4段'."""
    clean = _parse_paragraph_numbers(numbers)
    if not clean:
        return ""
    ranges: list[tuple[int, int]] = []
    start = prev = clean[0]
    for num in clean[1:]:
        if num == prev + 1:
            prev = num
        else:
            ranges.append((start, prev))
            start = prev = num
    ranges.append((start, prev))
    parts = []
    for lo, hi in ranges:
        if lo == hi:
            parts.append(str(lo))
        elif hi == lo + 1:
            parts.append(f"{lo}、{hi}")
        else:
            parts.append(f"{lo}-{hi}")
    return "第" + "、".join(parts) + "段"


class TimelineEvent(BaseModel):
    order: int = 0
    time: str = ""
    relative: str = ""
    elapsed: str = ""
    location: str = ""
    characters: list[str] = []
    event: str = ""
    evidence: str = ""
    paragraph_ids: list[str] = []
    paragraphs: list[int] = []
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

    @field_validator("paragraph_ids", mode="before")
    @classmethod
    def para_ids(cls, value):
        raw: list[str] = []
        if isinstance(value, str):
            raw = [
                v.strip()
                for v in re.split(r"[、,，;；/|\s]+", value)
                if v.strip()
            ]
        elif isinstance(value, list):
            raw = [str(v).strip() for v in value if str(v).strip()]
        seen: set[str] = set()
        out: list[str] = []
        for item in raw:
            if item not in seen:
                seen.add(item)
                out.append(item)
        return out

    @field_validator("paragraphs", mode="before")
    @classmethod
    def para_numbers(cls, value):
        return _parse_paragraph_numbers(value)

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
        if not (
            item.get("event")
            or item.get("time")
            or item.get("evidence")
            or item.get("paragraph_ids")
            or item.get("paragraphs")
        ):
            continue
        item["order"] = len(result) + 1
        result.append(item)
    return result


def bind_events_to_entry(events, entry) -> list[dict]:
    """Bind event `paragraph_ids` / `paragraphs` to `entry`'s stable paragraph IDs."""
    normalized = normalize_events(events)
    if entry is None:
        return normalized
    paras = extract_paragraphs(entry.rich, entry.body, entry_id=entry.id)
    has_text = bool((entry.body or "").strip())
    id_to_index = {p["id"]: p["index"] for p in paras if p["id"]}
    index_to_id = {p["index"]: p["id"] for p in paras if p["id"]}

    bound = []
    for item in normalized:
        ids: list[str] = []
        seen: set[str] = set()
        for raw_id in item.get("paragraph_ids") or []:
            pid = str(raw_id or "").strip()
            if not pid:
                continue
            if pid not in id_to_index and pid.isdigit():
                mapped = index_to_id.get(int(pid))
                if mapped:
                    pid = mapped
            if pid not in seen:
                seen.add(pid)
                ids.append(pid)
        # Only map 1-based `paragraphs` indices when `paragraph_ids` were not
        # already supplied, so stale numbers from before an edit never overwrite
        # or pollute canonical `paragraph_ids`.
        if not ids and (has_text or paras):
            for num in item.get("paragraphs") or []:
                mapped = index_to_id.get(num)
                if mapped and mapped not in seen:
                    seen.add(mapped)
                    ids.append(mapped)

        # Sort valid IDs by current chapter paragraph order; preserve unknown IDs after.
        ids.sort(key=lambda pid: (0, id_to_index[pid]) if pid in id_to_index else (1, 0))
        resolved_nums = sorted(id_to_index[pid] for pid in ids if pid in id_to_index)
        item["paragraph_ids"] = ids
        item["paragraphs"] = resolved_nums if ids else (item["paragraphs"] if not has_text else [])
        bound.append(item)
    return bound


def resolve_events_for_entry(events, entry) -> list[dict]:
    """Resolve stored `paragraph_ids` against `entry`'s current paragraphs for display/reading."""
    normalized = normalize_events(events)
    if entry is None:
        return normalized
    paras = extract_paragraphs(entry.rich, entry.body, entry_id=entry.id)
    id_to_index = {p["id"]: p["index"] for p in paras if p["id"]}
    max_index = len(paras)

    resolved = []
    for item in normalized:
        pids = list(item.get("paragraph_ids") or [])
        if pids:
            current_nums = sorted(
                id_to_index[pid] for pid in pids if pid in id_to_index
            )
            missing = [pid for pid in pids if pid not in id_to_index]
            item["paragraphs"] = current_nums
            if missing:
                item["missing_paragraph_ids"] = missing
        else:
            item["paragraphs"] = [
                n for n in (item.get("paragraphs") or []) if 1 <= n <= max_index
            ]
        resolved.append(item)
    return resolved


def format_events(events, compact=False) -> str:
    lines = []
    raw_list = list(events or [])
    normalized = normalize_events(raw_list)
    missing_by_order = {}
    for idx, raw in enumerate(raw_list, 1):
        if isinstance(raw, dict) and raw.get("missing_paragraph_ids"):
            key = int(raw.get("order") or idx)
            missing_by_order[key] = list(raw["missing_paragraph_ids"])
    for index, event in enumerate(normalized, 1):
        time = event.get("time") or "时间未注明"
        parts = [f"{index}. 时间：{time}"]
        para_label = format_paragraph_numbers(event.get("paragraphs") or [])
        if para_label:
            parts.append("段落：" + para_label)
        elif missing_by_order.get(index) and not compact:
            parts.append("段落：原绑定段落已删除")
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


async def save_chapter_timeline(db, pid, entry, events):
    events = bind_events_to_entry(events, entry)
    records = list(
        await db.scalars(
            select(ChapterTimeline)
            .where(
                ChapterTimeline.project_id == pid,
                ChapterTimeline.chapter_id == entry.id,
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
            chapter_id=entry.id,
            draft_id="",
            rev=entry.rev,
            fingerprint=entry.fingerprint,
            status="confirmed",
            events=events,
        )
        db.add(target)
    await db.flush()
    await sync_chapter_world_events(db, pid, entry, target.events)
    return target


def _event_entry_fields(chapter, event, order):
    text_value = str(event.get("event") or event.get("time") or "时间线事件").strip()
    title = text_value or "时间线事件"
    meta = {
        "source": WORLD_EVENT_SOURCE,
        "chapter_id": chapter.id,
        "chapter_title": chapter.title,
        "order": order,
    }
    for key in EVENT_META_KEYS:
        value = event.get(key)
        if value not in ("", [], None):
            meta[key] = value
    return title, text_value, meta


async def sync_chapter_world_events(db, pid, chapter, events):
    """Mirror a chapter's structured timeline events into world timeline entries.

    World settings' “时间线” and the book timeline ledger share one source of
    truth: entries with meta.source == timeline_ledger are kept in sync with
    the chapter's effective ledger events, without touching standalone world
    events the author created manually.
    """
    from .agent.search import sync_entry_fts

    normalized = [] if chapter.deleted else normalize_events(events or [])
    entries = await rows(db, Entry, pid, include_deleted=True)
    linked = [
        e
        for e in entries
        if e.kind == "event"
        and isinstance(e.meta, dict)
        and e.meta.get("source") == WORLD_EVENT_SOURCE
        and e.meta.get("chapter_id") == chapter.id
    ]
    by_order: dict[int, list[Entry]] = {}
    for item in linked:
        try:
            order = int((item.meta or {}).get("order") or 0)
        except (TypeError, ValueError):
            order = 0
        by_order.setdefault(order, []).append(item)
    max_position = max([e.position for e in entries] + [0])
    changed = []
    used_ids = set()
    for index, event in enumerate(normalized, 1):
        title, content, meta = _event_entry_fields(chapter, event, index)
        # Prefer matching by event text so removing/inserting an event keeps
        # the other mirror entries' identity instead of shifting and deleting
        # the wrong entry.
        target = next(
            (
                c
                for c in linked
                if c.id not in used_ids and (c.content or "").strip() == content
            ),
            None,
        )
        if target is None:
            candidates = by_order.get(index) or []
            target = next((c for c in candidates if c.id not in used_ids), None)
        if target is None:
            target = next(
                (
                    c
                    for c in linked
                    if c.id not in used_ids and not (c.meta or {}).get("order")
                ),
                None,
            )
        if target is None:
            max_position += 1
            target = Entry(
                id=uid(),
                project_id=pid,
                kind="event",
                title=title,
                content=content,
                parent="",
                position=max_position,
                meta=meta,
                rich={},
                rev=1,
            )
            refresh_derived(target)
            db.add(target)
            await db.flush()
            await sync_entry_fts(db, target)
            changed.append(target)
            used_ids.add(target.id)
            continue
        used_ids.add(target.id)
        if (
            target.deleted
            or target.title != title
            or target.content != content
            or target.meta != meta
        ):
            target.deleted = False
            target.title = title
            target.content = content
            target.meta = meta
            target.rev += 1
            refresh_derived(target)
            await sync_entry_fts(db, target)
            changed.append(target)
    for item in linked:
        if item.id in used_ids:
            continue
        if not item.deleted:
            item.deleted = True
            item.rev += 1
            refresh_derived(item)
            await sync_entry_fts(db, item)
            changed.append(item)
    await db.flush()
    return changed


async def sync_project_world_timeline(db, pid):
    """Reconcile all chapter timeline mirrors with the current book ledger."""
    from .agent.search import sync_entry_fts
    from .library import chapters

    entries = await rows(db, Entry, pid)
    ordered = chapters(entries)
    records = await timeline_records(db, pid)
    chapter_ids = set()
    for chapter in ordered:
        chapter_ids.add(chapter.id)
        # Only confirmed ledger events are mirrored to world timeline; pending
        # candidate drafts must not pollute the shared timeline before acceptance.
        record = _pick(records, chapter.id)
        events = record.events if record else []
        if not events:
            events = await memory_events(db, pid, chapter.id)
        await sync_chapter_world_events(
            db,
            pid,
            chapter,
            resolve_events_for_entry(events, chapter),
        )
    all_entries = await rows(db, Entry, pid, include_deleted=True)
    for entry in all_entries:
        if (
            entry.kind == "event"
            and isinstance(entry.meta, dict)
            and entry.meta.get("source") == WORLD_EVENT_SOURCE
            and entry.meta.get("chapter_id")
            and entry.meta.get("chapter_id") not in chapter_ids
            and not entry.deleted
        ):
            entry.deleted = True
            entry.rev += 1
            refresh_derived(entry)
            await sync_entry_fts(db, entry)
    await db.flush()


def _event_from_world_entry(entry):
    meta = entry.meta if isinstance(entry.meta, dict) else {}
    event = {
        "event": (entry.content or entry.title or "").strip(),
        "confidence": "explicit",
    }
    for key in EVENT_META_KEYS:
        if key in meta and meta.get(key) not in ("", [], None):
            event[key] = meta[key]
    return event


async def apply_world_event_to_ledger(db, pid, entry):
    """Propagate an edited/created world timeline entry back into its chapter ledger."""
    meta = entry.meta if isinstance(entry.meta, dict) else {}
    chapter_id = str(meta.get("chapter_id") or "").strip()
    if not chapter_id:
        return None
    chapter = await db.get(Entry, chapter_id)
    if (
        chapter is None
        or chapter.project_id != pid
        or chapter.kind != "chapter"
        or chapter.deleted
    ):
        return None
    events = await chapter_events(db, pid, chapter_id)
    try:
        order = int(meta.get("order") or 0)
    except (TypeError, ValueError):
        order = 0
    event = _event_from_world_entry(entry)
    if 1 <= order <= len(events):
        event["order"] = order
        events[order - 1] = event
    else:
        event["order"] = len(events) + 1
        events.append(event)
    return await save_chapter_timeline(db, pid, chapter, events)


async def remove_world_event_from_ledger(
    db, pid, entry, *, chapter_id=None, order=None
):
    meta = entry.meta if isinstance(entry.meta, dict) else {}
    chapter_id = str(
        chapter_id if chapter_id is not None else (meta.get("chapter_id") or "")
    ).strip()
    if not chapter_id:
        return None
    chapter = await db.get(Entry, chapter_id)
    if (
        chapter is None
        or chapter.project_id != pid
        or chapter.kind != "chapter"
        or chapter.deleted
    ):
        return None
    events = await chapter_events(db, pid, chapter_id)
    if order is None:
        try:
            order = int(meta.get("order") or 0)
        except (TypeError, ValueError):
            order = 0
    if 1 <= order <= len(events):
        events.pop(order - 1)
        return await save_chapter_timeline(db, pid, chapter, events)
    return None


async def invalidate_chapter_timelines(db, pid, chapter_ids):
    """Selectively mark timelines for the given chapter IDs as stale."""
    targets = {str(cid) for cid in (chapter_ids or ()) if str(cid)}
    if not targets:
        return []
    records = list(
        await db.scalars(
            select(ChapterTimeline).where(
                ChapterTimeline.project_id == pid,
                ChapterTimeline.chapter_id.in_(targets),
                ChapterTimeline.status != "stale",
            )
        )
    )
    affected = []
    for record in records:
        record.status = "stale"
        if record.chapter_id not in affected:
            affected.append(record.chapter_id)
    await db.flush()
    for cid in affected:
        chapter = await db.get(Entry, cid)
        if chapter is not None and chapter.project_id == pid:
            events = await chapter_events(db, pid, cid)
            await sync_chapter_world_events(db, pid, chapter, events)
    return affected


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
    from .library import chapters, chapter_path

    ordered = chapters(entries)
    current = next((c for c in ordered if c.id == current_id), None)
    if current is not None:
        selected = chapter_path(entries, current, include_current=include_current)
    else:
        index = len(ordered)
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
            blocks.append((chapter.title, resolve_events_for_entry(events, chapter)))
    if not blocks and selected:
        last = selected[-1]
        return f"上一章（{last.title}）暂无时间线记录，请依据章纲与前情保持时间连续。"
    return render_ledger_blocks(blocks, max_tokens=max_tokens)


async def book_ledger(db, pid, entries=None):
    from .library import chapters
    from .db import Entry, rows

    if entries is None:
        entries = await rows(db, Entry, pid)
    by_id = {e.id: e for e in entries}
    ordered = chapters(entries)
    records = await timeline_records(db, pid)
    output = []
    for chapter in ordered:
        record = _pick(records, chapter.id, allow_pending=True)
        events = record.events if record else []
        if not events:
            events = await memory_events(db, pid, chapter.id)
        paras = extract_paragraphs(chapter.rich, chapter.body, entry_id=chapter.id)
        chapter_paragraphs = [
            {
                "index": p["index"],
                "id": p["id"],
                "preview": (
                    p["text"].strip()[:48].rstrip() + "…"
                    if len(p["text"].strip()) > 48
                    else p["text"].strip()
                ),
            }
            for p in paras
        ]
        branch = by_id.get(chapter.parent)
        if branch is None or branch.kind != "branch":
            branch = None
        output.append(
            {
                "chapter_id": chapter.id,
                "title": chapter.title,
                "branch_id": branch.id if branch else "",
                "branch": branch.title if branch else "",
                "fork_chapter_id": branch.parent if branch else "",
                "status": record.status if record else ("memory" if events else ""),
                "rev": record.rev if record else chapter.rev,
                "fingerprint": record.fingerprint if record else "",
                "paragraphs": chapter_paragraphs,
                "events": resolve_events_for_entry(events, chapter),
                "updated": record.created if record else "",
            }
        )
    return output
