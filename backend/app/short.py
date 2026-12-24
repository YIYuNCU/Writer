"""短篇小说模式：全篇一章，用事件线代替章纲。

事件线保存在唯一章节的 ``meta["events"]``，章纲 ``content`` 由它渲染得到。
已写事件始终构成事件线的前缀，写作只能从第一个未写事件起顺序追加。
"""

import re

from fastapi import APIRouter
from pydantic import BaseModel

from .db import Entry, Project, check, get, rows, snapshot, uid, write
from .paragraphs import extract_paragraphs
from .timeline import save_chapter_timeline

router = APIRouter()

MAX_EVENTS = 80
WRITTEN = ("written", "stale")
LIMITS = {
    "title": ("标题", 80),
    "summary": ("摘要", 1000),
}
FREE_TEXT = {"time": "时间", "location": "地点", "beat": "作用"}
MARKER = re.compile(r"^\s*【\s*事件\s*([0-9０-９]+)\s*】\s*$")
FULLWIDTH = str.maketrans("０１２３４５６７８９", "0123456789")


def is_short(book) -> bool:
    info = getattr(book, "info", None)
    return isinstance(info, dict) and info.get("mode") == "short"


def _text(item: dict, key: str) -> str:
    label, limit = LIMITS[key]
    value = str(item.get(key) or "").strip()
    check(len(value) <= limit, f"事件{label}不能超过 {limit} 字", 422)
    return value


def _free_text(item: dict, key: str) -> str:
    value = item.get(key)
    return value.strip() if isinstance(value, str) else ""


def _people(value) -> list[str]:
    if isinstance(value, str):
        value = re.split(r"[、,，;；/|\n]", value)
    if not isinstance(value, list):
        return []
    names = []
    for name in value:
        name = name.strip() if isinstance(name, str) else ""
        if name:
            names.append(name)
    return names


def _words(value) -> int:
    try:
        number = int(value or 0)
    except (TypeError, ValueError):
        number = -1
    check(number >= 0, "事件目标字数不能为负数", 422)
    return number


def get_events(chapter) -> list[dict]:
    meta = chapter.meta if isinstance(getattr(chapter, "meta", None), dict) else {}
    raw = meta.get("events")
    if not isinstance(raw, list):
        raw = []
    return normalize_events(raw, previous=raw)


def normalize_events(raw, previous=None) -> list[dict]:
    check(isinstance(raw, list), "事件线格式错误", 422)
    check(len(raw) <= MAX_EVENTS, f"事件最多 {MAX_EVENTS} 个", 422)
    previous = [e for e in (previous or []) if isinstance(e, dict)]
    old = {str(e["id"]): e for e in previous if e.get("id")}
    used: set[str] = set()
    result = []
    for item in raw:
        check(isinstance(item, dict), "事件格式错误", 422)
        event = {key: _text(item, key) for key in LIMITS}
        check(event["title"], "事件标题不能为空", 422)
        for key in FREE_TEXT:
            event[key] = _free_text(item, key)
        event["characters"] = _people(item.get("characters"))
        event["target_words"] = _words(item.get("target_words"))
        eid = str(item.get("id") or "").strip()
        before = old.get(eid) if eid else None
        if before is not None:
            check(eid not in used, "事件 ID 重复", 422)
        else:
            eid = uid()[:8]
            while eid in used or eid in old:
                eid = uid()[:8]
        used.add(eid)
        event["id"] = eid
        if before is not None and before.get("status") in WRITTEN:
            old_title = str(before.get("title") or "").strip()
            old_summary = str(before.get("summary") or "").strip()
            changed = old_title != event["title"] or old_summary != event["summary"]
            event["status"] = (
                "stale" if changed or before.get("status") == "stale" else "written"
            )
            old_ids = before.get("paragraph_ids")
            event["paragraph_ids"] = list(old_ids) if isinstance(old_ids, list) else []
        else:
            event["status"] = "planned"
            event["paragraph_ids"] = []
        result.append(
            {
                "id": event["id"],
                "title": event["title"],
                "summary": event["summary"],
                "time": event["time"],
                "location": event["location"],
                "characters": event["characters"],
                "beat": event["beat"],
                "target_words": event["target_words"],
                "status": event["status"],
                "paragraph_ids": event["paragraph_ids"],
            }
        )
    written_before = [
        e.get("id") for e in previous if e.get("status") in WRITTEN
    ]
    written_after = [e["id"] for e in result if e["status"] in WRITTEN]
    check(written_after == written_before, "已写事件不能删除或后移", 422)
    planned_seen = False
    for event in result:
        if event["status"] == "planned":
            planned_seen = True
        else:
            check(not planned_seen, "已写事件不能删除或后移", 422)
    return result


def render_event_line(events, start=1) -> str:
    labels = {"planned": "待写", "written": "已写", "stale": "需复核"}
    lines = []
    for number, event in enumerate(events or [], start):
        facts = "｜".join(
            part
            for part in (
                event.get("time"),
                event.get("location"),
                "、".join(event.get("characters") or []),
            )
            if part
        )
        line = f"{number}. [{labels.get(event.get('status'), '待写')}] {event.get('title', '')}"
        if facts:
            line += f"（{facts}）"
        if event.get("summary"):
            line += "：" + event["summary"]
        if event.get("beat"):
            line += " ｜ 作用：" + event["beat"]
        lines.append(line)
    return "\n".join(lines)


def next_index(events) -> int:
    for index, event in enumerate(events or []):
        if event.get("status") == "planned":
            return index
    return len(events or [])


def check_run(events, ids) -> list[dict]:
    ids = list(ids or [])
    check(ids, "请选择要写作的事件", 422)
    check(len(set(ids)) == len(ids), "事件选择重复", 422)
    positions = {e["id"]: i for i, e in enumerate(events)}
    check(all(i in positions for i in ids), "所选事件不在事件线中", 422)
    start = next_index(events)
    check(start < len(events), "事件线已全部写完", 422)
    check(
        start + len(ids) <= len(events)
        and ids
        == [events[i]["id"] for i in range(start, start + len(ids))],
        "请从第一个未写事件起，按顺序选择连续的事件",
        422,
    )
    return [events[positions[i]] for i in ids]


def _paragraph_lines(lines) -> list[str]:
    return [line.strip() for line in lines if line.strip()]


def split_segments(text, ids) -> tuple[str, list[dict], bool]:
    """解析 ``【事件k】`` 标记，返回 (正文, 各事件段落数, 是否回退)。"""
    ids = list(ids)
    head: list[str] = []
    blocks: list[list] = []
    for line in str(text or "").replace("\r\n", "\n").split("\n"):
        match = MARKER.match(line)
        if match:
            blocks.append([int(match[1].translate(FULLWIDTH)), []])
        elif blocks:
            blocks[-1][1].append(line)
        else:
            head.append(line)
    head_paras = _paragraph_lines(head)
    block_paras = [(k, _paragraph_lines(lines)) for k, lines in blocks]
    paragraphs = head_paras + [p for _, ps in block_paras for p in ps]
    body = "\n".join(paragraphs)
    shared = [{"event_id": i, "paragraphs": len(paragraphs)} for i in ids]
    if not blocks:
        return body, shared, len(ids) > 1
    valid = (
        [k for k, _ in block_paras] == list(range(1, len(ids) + 1))
        and not head_paras
        and all(ps for _, ps in block_paras)
    )
    if not valid:
        return body, shared, True
    segments = [
        {"event_id": ids[k - 1], "paragraphs": len(ps)} for k, ps in block_paras
    ]
    return body, segments, False


async def short_chapter(db, pid: str) -> Entry:
    book = await get(db, Project, pid)
    check(is_short(book), "该作品不是短篇模式", 422)
    chapter = next(
        (e for e in await rows(db, Entry, pid) if e.kind == "chapter"), None
    )
    check(chapter is not None, "短篇作品缺少唯一章节", 409)
    return chapter


async def save_events(
    db, chapter, events, *, rev=None, body=None, exclude_task=None, normalized=False
):
    from .library import Edit, edit

    if rev is not None:
        check(chapter.rev == rev)
    check(isinstance(events, list), "事件线格式错误", 422)
    check(bool(events), "事件线不能为空", 422)
    if not normalized:
        events = normalize_events(events, get_events(chapter))
    patch = {
        "meta": {**(chapter.meta or {}), "events": events},
        "content": render_event_line(events),
    }
    if body is not None:
        patch["body"] = body
    return await edit(
        db,
        chapter,
        Edit(rev=chapter.rev, **patch),
        exclude_task=exclude_task,
        checkpoint=True,
        invalidate_timelines="none",
        allow_short_content=True,
    )


def state_view(chapter) -> dict:
    events = get_events(chapter)
    return {
        "chapter_id": chapter.id,
        "rev": chapter.rev,
        "events": events,
        "next_index": next_index(events),
        "written": sum(1 for e in events if e["status"] in WRITTEN),
        "total": len(events),
        "words": chapter.word_count,
    }


class EventsUpdate(BaseModel):
    rev: int
    events: list[dict]


@router.get("/projects/{pid}/short/state")
async def short_state(pid: str):
    async with snapshot() as db:
        return state_view(await short_chapter(db, pid))


@router.put("/projects/{pid}/short/events")
async def put_events(pid: str, data: EventsUpdate):
    async with write() as db:
        chapter = await short_chapter(db, pid)
        chapter = await save_events(db, chapter, data.events, rev=data.rev)
        return state_view(chapter)


async def accept_event_line(db, draft, chapter, options):
    check(is_short(await db.get(Project, draft.project_id)), "该作品不是短篇模式", 422)
    current = get_events(chapter)
    written = [e for e in current if e["status"] in WRITTEN]
    check(
        len(written) == int(draft.meta.get("written", 0)),
        "事件线已变化，请重新生成",
    )
    fresh = [
        {k: v for k, v in e.items() if k not in ("id", "status", "paragraph_ids")}
        for e in draft.meta.get("events") or []
    ]
    check(fresh, "草稿没有可写入的事件", 422)
    events = normalize_events(written + fresh, current)
    await save_events(db, chapter, events, rev=chapter.rev, normalized=True)
    return chapter


async def accept_write_events(db, draft, chapter, options):
    check(is_short(await db.get(Project, draft.project_id)), "该作品不是短篇模式", 422)
    check(options.mode == "append", "按事件写作只能追加到正文末尾", 422)
    current = get_events(chapter)
    ids = list(draft.meta.get("events") or [])
    check(
        next_index(current) == int(draft.meta.get("start", -1)),
        "事件线已变化，请重新生成",
    )
    run = check_run(current, ids)
    edited = options.text is not None and options.text != draft.content
    text = options.text if options.text is not None else draft.content
    lines = _paragraph_lines(text.replace("\r\n", "\n").split("\n"))
    check(lines, "候选不能为空", 422)
    text = "\n".join(lines)
    segments = draft.meta.get("segments") or []
    # 作者改过文本或标记不完整时，段落数对不上，各事件共享全部新增段落。
    exact = (
        not edited
        and len(segments) == len(ids)
        and all(int(s["paragraphs"]) > 0 for s in segments)
        and sum(int(s["paragraphs"]) for s in segments) == len(lines)
    )
    from .library import Edit, edit

    old = chapter.body or ""
    await edit(
        db,
        chapter,
        Edit(rev=chapter.rev, body=old + ("\n" if old else "") + text),
        exclude_task=draft.task_id,
        checkpoint=True,
        invalidate_timelines="none",
    )
    added = [
        p["id"]
        for p in extract_paragraphs(chapter.rich, chapter.body, entry_id=chapter.id)
    ][-len(lines):]
    by_event = {}
    cursor = 0
    for index, event_id in enumerate(ids):
        if exact:
            count = int(segments[index]["paragraphs"])
            by_event[event_id] = added[cursor : cursor + count]
            cursor += count
        else:
            by_event[event_id] = list(added)
    done = {e["id"] for e in run}
    events = []
    for event in current:
        if event["id"] in done:
            event = {
                **event,
                "status": "written",
                "paragraph_ids": by_event[event["id"]],
            }
        events.append(event)
    chapter = await save_events(
        db, chapter, events, rev=chapter.rev, normalized=True
    )
    ledger = [
        {
            "order": number,
            "time": event["time"],
            "location": event["location"],
            "characters": event["characters"],
            "event": event["title"]
            + ("：" + event["summary"] if event["summary"] else ""),
            "paragraph_ids": event["paragraph_ids"],
            "confidence": "explicit",
        }
        for number, event in enumerate(
            (e for e in events if e["status"] in WRITTEN), 1
        )
    ]
    await save_chapter_timeline(db, draft.project_id, chapter, ledger)
    return chapter

