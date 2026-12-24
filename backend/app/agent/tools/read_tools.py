"""Read-only context tools for the agent."""

import json

from sqlalchemy import select, text

from ...db import Entry, Memory, Project, rows
from ...library import GROUPS, tree
from ...paragraphs import extract_paragraphs
from ...timeline import book_ledger, format_events
from ..search import search_entries
from ..types import (
    ToolContext,
    err_result,
    ok_result,
    record_read,
)
from . import ToolSpec

DEFAULT_READ_LINES = 200
READ_FIELD_MAX_CHARS = 6000
READ_ALL_FIELD_MAX_CHARS = 3200
TIMELINE_READ_MAX_CHARS = 6000
TIMELINE_MAX_EVENTS_PER_CHAPTER = 80


def _numbered_lines(
    text_value, start, end, *, char_limit: int = READ_FIELD_MAX_CHARS
):
    text_value = text_value or ""
    all_lines = text_value.split("\n") if text_value else []
    total = len(all_lines)
    try:
        req_start = max(1, int(start or 1))
    except (TypeError, ValueError):
        req_start = 1
    try:
        req_end = int(end or 0)
    except (TypeError, ValueError):
        req_end = 0
    if req_end <= 0:
        req_end = req_start + DEFAULT_READ_LINES - 1
    if total == 0:
        truncated = req_start != 1
        return {
            "shown": "",
            "total": 0,
            "start": req_start,
            "end": 0,
            "truncated": truncated,
            "full": not truncated,
            "next_start_line": req_start if truncated else None,
            "line_clipped": False,
            "char_truncated": False,
            "count": 0,
        }
    if req_start > total:
        return {
            "shown": "",
            "total": total,
            "start": req_start,
            "end": total,
            "truncated": True,
            "full": False,
            "next_start_line": None,
            "line_clipped": False,
            "char_truncated": False,
            "count": 0,
        }
    last_line = min(req_end, total)
    if last_line < req_start:
        return {
            "shown": "",
            "total": total,
            "start": req_start,
            "end": req_start - 1,
            "truncated": True,
            "full": False,
            "next_start_line": req_start,
            "line_clipped": False,
            "char_truncated": False,
            "count": 0,
        }
    budget = max(200, int(char_limit or READ_FIELD_MAX_CHARS))
    out: list[str] = []
    used = 0
    actual_end = req_start - 1
    line_clipped = False
    char_truncated = False
    for index in range(req_start, last_line + 1):
        line = all_lines[index - 1]
        prefix = f"{index}: "
        raw = prefix + line
        sep = 1 if out else 0
        if used + sep + len(raw) <= budget:
            out.append(raw)
            used += sep + len(raw)
            actual_end = index
            continue
        if not out:
            available = max(1, budget - len(prefix) - 1)
            clipped = line[:available] + "…"
            out.append(prefix + clipped)
            actual_end = index
            line_clipped = True
            char_truncated = True
        else:
            char_truncated = True
        break
    shown = "\n".join(out)
    count = actual_end - req_start + 1 if actual_end >= req_start else 0
    full = (
        req_start == 1
        and actual_end >= total
        and count > 0
        and not line_clipped
        and not char_truncated
    )
    truncated = not full
    next_start = actual_end + 1 if actual_end < total else None
    return {
        "shown": shown,
        "total": total,
        "start": req_start,
        "end": actual_end if actual_end >= req_start else 0,
        "truncated": truncated,
        "full": full,
        "next_start_line": next_start,
        "line_clipped": line_clipped,
        "char_truncated": char_truncated,
        "count": count,
    }


def _is_timeline_mirror(item) -> bool:
    return (
        item.kind == "event"
        and isinstance(item.meta, dict)
        and item.meta.get("source") == "timeline_ledger"
    )


async def list_entries(
    db, ctx: ToolContext, kind: str = "", include_deleted: bool = False
) -> dict:
    entries = await rows(db, Entry, ctx.project_id)
    if include_deleted:
        visible = await rows(db, Entry, ctx.project_id, include_deleted=True)
        deleted = [item for item in visible if item.deleted]
        entries = [*entries, *deleted]
    # Auto-mirrored world timeline events duplicate the chapter ledger and can
    # explode the list; timeline work goes through read_timeline instead.
    entries = [item for item in entries if not _is_timeline_mirror(item)]
    outline = list(tree(entries))
    in_tree = {item.id for item in outline}
    ordered = outline + [item for item in entries if item.id not in in_tree]
    if kind:
        allowed = GROUPS.get(kind, {kind})
        ordered = [item for item in ordered if item.kind in allowed]
    if not include_deleted:
        ordered = [item for item in ordered if not item.deleted]
    by_id = {item.id: item for item in entries}
    items = []
    for item in ordered:
        parent = by_id.get(item.parent)
        row = {
            "entry_id": item.id,
            "kind": item.kind,
            "title": item.title,
            "parent": item.parent,
            "word_count": item.word_count,
            "locked": item.locked,
            "stale": item.stale,
            "deleted": item.deleted,
            "has_body": bool(item.body),
        }
        if item.kind == "branch":
            row["fork_chapter_id"] = item.parent
        elif parent is not None and parent.kind == "branch":
            row["branch_id"] = parent.id
            row["branch_title"] = parent.title
            row["fork_chapter_id"] = parent.parent
        items.append(row)
    return ok_result(
        {"entries": items, "count": len(items)},
        summary=f"共 {len(items)} 个条目",
    )


async def read_entry(
    db,
    ctx: ToolContext,
    entry_id: str,
    field: str = "all",
    start_line: int = 1,
    end_line: int = 0,
) -> dict:
    if field not in ("all", "body", "content"):
        return err_result(
            "field 必须为 all、body 或 content",
            hint="章节正文使用 body，资料内容使用 content",
        )
    entry = await db.get(Entry, entry_id)
    if (
        entry is None
        or entry.project_id != ctx.project_id
        or entry.deleted
    ):
        return err_result("条目不存在", hint="请先调用 list_entries 确认条目")
    start = max(1, int(start_line or 1))
    end = int(end_line or 0)
    data = {
        "entry_id": entry.id,
        "kind": entry.kind,
        "title": entry.title,
        "parent": entry.parent,
        "meta": dict(entry.meta or {}),
        "field": field,
        "rev": entry.rev,
        "fingerprint": entry.fingerprint,
        "locked": entry.locked,
        "stale": entry.stale,
        "word_count": entry.word_count,
        "start_line": start,
        "truncated": False,
        "total_lines": {},
    }
    field_budget = (
        READ_ALL_FIELD_MAX_CHARS if field == "all" else READ_FIELD_MAX_CHARS
    )
    if field in ("all", "content"):
        res = _numbered_lines(
            entry.content, start, end, char_limit=field_budget
        )
        data["content"] = res["shown"]
        data["content_total_lines"] = res["total"]
        data["content_truncated"] = res["truncated"]
        data["content_end_line"] = res["end"]
        data["content_char_truncated"] = res["char_truncated"]
        if res["next_start_line"] is not None:
            data["content_next_start_line"] = res["next_start_line"]
        data["total_lines"]["content"] = res["total"]
        data["truncated"] = data["truncated"] or res["truncated"]
        record_read(
            ctx,
            entry.id,
            entry.fingerprint,
            field="content",
            start=res["start"],
            end=res["end"],
            total_lines=res["total"],
            full=res["full"],
            field_covered=res["count"] > 0 and not res["line_clipped"],
            meta=True,
        )
    if field in ("all", "body"):
        res = _numbered_lines(
            entry.body, start, end, char_limit=field_budget
        )
        data["body"] = res["shown"]
        data["body_total_lines"] = res["total"]
        data["body_truncated"] = res["truncated"]
        data["body_end_line"] = res["end"]
        data["body_char_truncated"] = res["char_truncated"]
        if res["next_start_line"] is not None:
            data["body_next_start_line"] = res["next_start_line"]
        data["total_lines"]["body"] = res["total"]
        data["truncated"] = data["truncated"] or res["truncated"]
        if entry.kind == "chapter":
            all_paras = extract_paragraphs(
                entry.rich, entry.body, entry_id=entry.id
            )
            spans = []
            line_cursor = 1
            for para in all_paras:
                para_lines = (para.get("text") or "").count("\n") + 1
                para_start = line_cursor
                para_end = line_cursor + para_lines - 1
                spans.append((para, para_start, para_end))
                line_cursor = para_end + 1
            shown_start = res["start"]
            shown_end = res["end"]
            if shown_end >= shown_start and res["count"] > 0:
                data["body_paragraphs"] = [
                    {
                        "index": para["index"],
                        "id": para["id"],
                        "start_line": para_start,
                        "end_line": para_end,
                    }
                    for para, para_start, para_end in spans
                    if para_start <= shown_end and para_end >= shown_start
                ]
            else:
                data["body_paragraphs"] = []
        record_read(
            ctx,
            entry.id,
            entry.fingerprint,
            field="body",
            start=res["start"],
            end=res["end"],
            total_lines=res["total"],
            full=res["full"],
            field_covered=res["count"] > 0 and not res["line_clipped"],
            meta=True,
        )
    if entry.id:
        ctx.active_entry_id = entry.id
    summary = f"已读取「{entry.title}」（{field}"
    if data["truncated"]:
        summary += "，内容已截断，可用 start_line/end_line 继续读取"
    summary += "）"
    return ok_result(data, summary=summary)


async def read_project(db, ctx: ToolContext) -> dict:
    """Read current book metadata without putting volatile data in system blocks."""
    project = await db.get(Project, ctx.project_id)
    if project is None:
        return err_result("作品不存在", hint="请刷新作品列表")
    info = project.info if isinstance(project.info, dict) else {}
    public_info = {
        key: value
        for key, value in info.items()
        if key not in ("routes", "default", "agent_rules")
    }
    return ok_result(
        {
            "project_id": project.id,
            "title": project.title,
            "rev": project.rev,
            "info": public_info,
            "style_entries": [
                {
                    "entry_id": item.id,
                    "title": item.title,
                }
                for item in await rows(db, Entry, ctx.project_id)
                if item.kind == "style"
            ],
        },
        summary=f"作品《{project.title}》信息",
    )


async def search_book(
    db,
    ctx: ToolContext,
    query: str,
    kind: str = "",
    before_chapter_id: str = "",
    limit: int = 10,
) -> dict:
    query = (query or "").strip()
    if not query:
        return err_result("搜索关键词不能为空", hint="请输入要查找的词句")
    try:
        limit = max(1, min(int(limit or 10), 50))
    except (TypeError, ValueError):
        limit = 10
    boundary = (before_chapter_id or "").strip()
    if boundary:
        chapter = await db.get(Entry, boundary)
        if (
            chapter is None
            or chapter.project_id != ctx.project_id
            or chapter.deleted
            or chapter.kind != "chapter"
        ):
            return err_result(
                "因果边界章节不存在或不是有效章节",
                hint="请先调用 list_entries 确认章节 ID，或省略 before_chapter_id",
            )
    results = await search_entries(
        db,
        ctx.project_id,
        query,
        kind=kind,
        before_chapter_id=boundary,
        limit=limit,
    )
    return ok_result(
        {"query": query, "results": results, "count": len(results)},
        summary=f"检索到 {len(results)} 个条目",
    )


DEFAULT_TIMELINE_PAGE = 20


def _compact_event(item: dict) -> dict:
    out = {}
    for key in (
        "order",
        "time",
        "relative",
        "elapsed",
        "location",
        "characters",
        "event",
        "paragraph_ids",
        "paragraphs",
        "missing_paragraph_ids",
        "evidence",
        "confidence",
    ):
        val = item.get(key)
        if key == "confidence" and val == "explicit":
            continue
        if val in ("", [], None):
            continue
        out[key] = val
    return out


async def read_timeline(
    db,
    ctx: ToolContext,
    start_chapter: int = 1,
    end_chapter: int = 0,
    chapter_id: str = "",
    compact: bool = True,
) -> dict:
    ledger = await book_ledger(db, ctx.project_id)
    total = len(ledger)
    target_id = (chapter_id or "").strip()
    explicit_truncated = False
    if target_id:
        match = next(
            (
                (idx + 1, item)
                for idx, item in enumerate(ledger)
                if item.get("chapter_id") == target_id
            ),
            None,
        )
        if match is None:
            return err_result(
                "未找到该章节的时间线",
                hint="请先调用 list_entries 确认章节 ID",
            )
        start = end = match[0]
        selected = [match[1]]
    else:
        try:
            start = max(1, int(start_chapter or 1))
            req_end = int(end_chapter or 0)
        except (TypeError, ValueError):
            start, req_end = 1, 0
        if total == 0:
            end = start
            selected = []
        elif start > total:
            end = start
            selected = []
        elif req_end > 0:
            if req_end < start:
                return err_result(
                    "结束章节不能小于起始章节",
                    hint="请传入 start_chapter <= end_chapter 的有效范围",
                )
            end = min(req_end, total)
            explicit_truncated = req_end > total
            selected = ledger[start - 1 : end]
        else:
            end = min(total, start + DEFAULT_TIMELINE_PAGE - 1)
            explicit_truncated = end < total
            selected = ledger[start - 1 : end]

    selected_ids = [item.get("chapter_id", "") for item in selected]
    chapters_by_id = {}
    if selected_ids:
        for row in await db.scalars(
            select(Entry).where(
                Entry.project_id == ctx.project_id,
                Entry.id.in_([cid for cid in selected_ids if cid]),
            )
        ):
            chapters_by_id[row.id] = row

    def build_entry(offset, item, events_list, omitted_events=0):
        rendered_events = (
            [_compact_event(ev) for ev in events_list]
            if compact
            else events_list
        )
        entry = {
            "index": start + offset,
            "chapter_id": item.get("chapter_id", ""),
            "title": item.get("title", ""),
            "branch_id": item.get("branch_id", ""),
            "branch": item.get("branch", ""),
            "fork_chapter_id": item.get("fork_chapter_id", ""),
            "status": item.get("status", ""),
            "rev": item.get("rev", 0),
            "events": rendered_events,
        }
        if omitted_events:
            entry["omitted_events"] = omitted_events
        if not compact:
            entry["text"] = (
                format_events(events_list, compact=False) if events_list else ""
            )
        if not entry["branch_id"]:
            entry.pop("branch_id")
            entry.pop("branch")
            entry.pop("fork_chapter_id")
        return entry

    chapters = []
    omitted_any = False
    used_chars = 2
    effective_end = start - 1
    for offset, item in enumerate(selected):
        raw_events = list(item.get("events") or [])
        events_slice = raw_events
        omitted = 0
        if len(events_slice) > TIMELINE_MAX_EVENTS_PER_CHAPTER:
            omitted = len(events_slice) - TIMELINE_MAX_EVENTS_PER_CHAPTER
            events_slice = events_slice[:TIMELINE_MAX_EVENTS_PER_CHAPTER]
        entry = build_entry(offset, item, events_slice, omitted)
        size = len(json.dumps(entry, ensure_ascii=False, separators=(",", ":")))
        if chapters and used_chars + size > TIMELINE_READ_MAX_CHARS:
            break
        if not chapters and size > TIMELINE_READ_MAX_CHARS:
            trimmed = list(events_slice)
            while trimmed:
                drop = max(1, len(trimmed) // 4)
                trimmed = trimmed[: max(0, len(trimmed) - drop)]
                omitted += drop
                entry = build_entry(offset, item, trimmed, omitted)
                size = len(
                    json.dumps(entry, ensure_ascii=False, separators=(",", ":"))
                )
                if size <= TIMELINE_READ_MAX_CHARS:
                    break
            omitted_any = omitted > 0
        if omitted > 0:
            omitted_any = True
        chapters.append(entry)
        used_chars += size + 1
        effective_end = start + offset
    budget_cut = len(chapters) < len(selected)
    truncated = explicit_truncated or budget_cut or omitted_any
    effective_end_value = (
        effective_end
        if chapters
        else (start if (not total or start > total) else max(start, end))
    )
    payload = {
        "total_chapters": total,
        "start_chapter": start,
        "end_chapter": effective_end_value,
        "truncated": truncated,
        "chapters": chapters,
    }
    if chapters and effective_end < total:
        payload["next_start_chapter"] = effective_end + 1
    elif not chapters and start <= total and end < total and end >= start:
        payload["next_start_chapter"] = end + 1
    if total and start > total:
        summary = f"起始章节 {start} 超出范围（共 {total} 章）"
    elif total:
        summary = (
            f"已读取第 {start}-{payload['end_chapter']} 章时间线（共 {total} 章"
            + (
                "，仍有后续章节，请分段翻页"
                if truncated and payload.get("next_start_chapter")
                else ""
            )
            + (
                "，部分内容因预算截断"
                if truncated and not payload.get("next_start_chapter")
                else ""
            )
            + "）"
        )
    else:
        summary = "作品暂无章节"
    for entry in chapters:
        if entry.get("omitted_events"):
            continue
        chapter = chapters_by_id.get(entry["chapter_id"])
        if chapter is not None:
            record_read(
                ctx,
                chapter.id,
                chapter.fingerprint,
                timeline=True,
            )
    return ok_result(payload, summary=summary)


async def read_event_line(db, ctx: ToolContext) -> dict:
    from ...short import WRITTEN, get_events, is_short, next_index

    project = await db.get(Project, ctx.project_id)
    if project is None:
        return err_result("作品不存在", hint="请刷新作品列表")
    if not is_short(project):
        return err_result("该作品不是短篇模式", hint="事件线仅用于短篇作品")
    chapter = next(
        (
            e
            for e in await rows(db, Entry, ctx.project_id)
            if e.kind == "chapter" and not e.deleted
        ),
        None,
    )
    if chapter is None:
        return err_result("短篇作品缺少唯一章节", hint="请刷新作品数据")
    events = get_events(chapter)
    record_read(ctx, chapter.id, chapter.fingerprint, event_line=True)
    ctx.active_entry_id = chapter.id
    index = next_index(events)
    written = sum(1 for e in events if e["status"] in WRITTEN)
    data = {
        "chapter_id": chapter.id,
        "title": chapter.title,
        "rev": chapter.rev,
        "fingerprint": chapter.fingerprint,
        "locked": chapter.locked,
        "events": events,
        "next_index": index,
        "written": written,
        "total": len(events),
    }
    next_label = str(index + 1) if index < len(events) else "（全部已写）"
    return ok_result(
        data,
        summary=f"已读取事件线（共 {len(events)} 个事件，已写 {written} 个，下一个待写序号 {next_label}）",
    )


async def read_reviews(db, ctx: ToolContext, entry_id: str) -> dict:
    entry = await db.get(Entry, entry_id)
    if (
        entry is None
        or entry.project_id != ctx.project_id
        or entry.deleted
    ):
        return err_result("条目不存在", hint="请先调用 list_entries 确认条目")
    memory = await db.scalar(
        select(Memory)
        .where(
            Memory.project_id == ctx.project_id,
            Memory.target == entry_id,
            Memory.status != "stale",
        )
        .order_by(Memory.created.desc(), text("rowid desc"))
        .limit(1)
    )
    base = {
        "entry_id": entry.id,
        "title": entry.title,
        "kind": entry.kind,
        "found": memory is not None,
    }
    if memory is None:
        base.update(
            {
                "memory_id": "",
                "status": "",
                "rev": 0,
                "summary": "",
                "issues": [],
                "unresolved_issues": [],
                "unresolved_count": 0,
                "details": {},
            }
        )
        return ok_result(base, summary="该条目暂无有效审校记录")
    issues = list(memory.issues or [])
    unresolved = [
        issue
        for issue in issues
        if not (
            isinstance(issue, dict)
            and (issue.get("resolved") or issue.get("cleared"))
        )
    ]
    details = memory.details if isinstance(memory.details, dict) else {}
    review_summary = ""
    for key in ("summary", "overall", "conclusion", "review", "overview"):
        value = details.get(key)
        if isinstance(value, str) and value.strip():
            review_summary = value.strip()
            break
    if not review_summary and details.get("timeline"):
        lines = details.get("timeline")
        if isinstance(lines, list):
            review_summary = "\n".join(str(line) for line in lines if line)
    compact_details = {
        k: v
        for k, v in details.items()
        if k not in ("summary", "events", "timeline") and v not in ("", [], {}, None)
    }
    base.update(
        {
            "memory_id": memory.id,
            "status": memory.status,
            "rev": memory.rev,
            "created": memory.created,
            "summary": review_summary,
            "unresolved_issues": unresolved,
            "unresolved_count": len(unresolved),
            "resolved_count": len(issues) - len(unresolved),
        }
    )
    if compact_details:
        base["details"] = compact_details
    return ok_result(
        base,
        summary=f"审校状态：{memory.status}，未解决问题 {len(unresolved)} 条",
    )


async def web_search(
    db, ctx: ToolContext, query: str, limit: int = 5
) -> dict:
    query = (query or "").strip()
    if not query:
        return err_result("搜索内容不能为空", hint="请输入要联网检索的主题")
    try:
        limit = max(1, min(int(limit or 5), 10))
    except (TypeError, ValueError):
        limit = 5
    from ...providers import ModelError
    from ...websearch import search_web

    try:
        payload = await search_web(db, query)
    except ModelError as exc:
        return err_result(
            str(exc), hint="请在设置→联网搜索中检查搜索服务配置"
        )
    except Exception as exc:  # noqa: BLE001 - report network/provider failures
        return err_result(
            f"联网搜索失败：{exc}", hint="请检查网络或搜索服务配置"
        )
    results = []
    for item in (payload.get("results") or [])[:limit]:
        if not isinstance(item, dict):
            continue
        results.append(
            {
                "title": str(item.get("title") or ""),
                "url": str(item.get("url") or ""),
                "snippet": str(item.get("snippet") or ""),
                "date": str(item.get("date") or ""),
                "site_name": str(item.get("site_name") or ""),
            }
        )
    return ok_result(
        {
            "query": payload.get("query") or query,
            "provider": payload.get("provider") or "",
            "results": results,
            "count": len(results),
        },
        summary=f"联网搜索返回 {len(results)} 条结果",
    )


SPECS = [
    ToolSpec(
        name="list_entries",
        permission="read",
        description=(
            "列出当前作品的全部条目（按目录树顺序及资料卡），"
            "返回条目 ID、类型、标题、父级、字数、锁定、删除标记与是否有正文；"
            "include_deleted=true 可查看回收站条目以配合 restore_entry。"
        ),
        parameters={
            "type": "object",
            "properties": {
                "kind": {
                    "type": "string",
                    "description": "可选过滤：outline/characters/world 或具体 kind（如 branch/event/clue/relation）",
                },
                "include_deleted": {
                    "type": "boolean",
                    "description": "是否包含回收站中的已删除条目，默认 false",
                },
            },
            "required": [],
        },
        handler=list_entries,
    ),
    ToolSpec(
        name="read_project",
        permission="read",
        description=(
            "读取当前作品信息（书名、创意、类型、主题、目标读者、视角、基调、"
            "预计总字数、章节数量、单章字数、创作限制、默认风格条目等），"
            "用于修改作品信息前核对当前字段。"
        ),
        parameters={"type": "object", "properties": {}, "required": []},
        handler=read_project,
    ),
    ToolSpec(
        name="read_entry",
        permission="read",
        description=(
            "读取条目内容，带 1 起始段落行号（章节正文同时返回 body_paragraphs 稳定段落 ID，"
            "可用于时间线事件绑定）。field=body 读章节正文，content 读资料/大纲，all 同时读取。"
            "编辑前必须先调用本工具。"
        ),
        parameters={
            "type": "object",
            "properties": {
                "entry_id": {"type": "string", "description": "条目 ID"},
                "field": {
                    "type": "string",
                    "enum": ["all", "body", "content"],
                    "description": "读取字段，默认 all",
                },
                "start_line": {
                    "type": "integer",
                    "description": "起始行号（1 起始），默认 1",
                },
                "end_line": {
                    "type": "integer",
                    "description": "结束行号，0 表示默认最多 200 行",
                },
            },
            "required": ["entry_id"],
        },
        handler=read_entry,
    ),
    ToolSpec(
        name="search_book",
        permission="read",
        description="在当前作品内检索条目标题、大纲与正文，支持按类型与因果边界过滤。",
        parameters={
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "检索词"},
                "kind": {
                    "type": "string",
                    "description": "可选过滤：outline/characters/world 或具体 kind",
                },
                "before_chapter_id": {
                    "type": "string",
                    "description": "可选：仅检索该章节之前的已确认内容",
                },
                "limit": {
                    "type": "integer",
                    "description": "最多返回条目数，默认 10",
                },
            },
            "required": ["query"],
        },
        handler=search_book,
    ),
    ToolSpec(
        name="read_timeline",
        permission="read",
        description=(
            "分段读取作品时间线事件：优先传 chapter_id 读单章，或传 start_chapter/end_chapter 按小范围读取"
            "（默认每次最多 20 章，避免全篇重读）。"
        ),
        parameters={
            "type": "object",
            "properties": {
                "chapter_id": {
                    "type": "string",
                    "description": "可选：只读取指定章节 ID 的时间线",
                },
                "start_chapter": {
                    "type": "integer",
                    "description": "起始章节序号（1 起始），默认 1",
                },
                "end_chapter": {
                    "type": "integer",
                    "description": "结束章节序号，0 或省略表示从 start_chapter 起最多读 20 章",
                },
                "compact": {
                    "type": "boolean",
                    "description": "是否使用紧凑格式（默认 true，节省上下文）",
                },
            },
            "required": [],
        },
        handler=read_timeline,
    ),
    ToolSpec(
        name="read_event_line",
        permission="read",
        description=(
            "读取短篇作品的事件线（事件列表、next_index、章节 ID、rev 与指纹）。"
            "更新事件线前必须先调用本工具；只能用于短篇作品。"
        ),
        parameters={"type": "object", "properties": {}, "required": []},
        handler=read_event_line,
    ),
    ToolSpec(
        name="read_reviews",
        permission="read",
        description="读取条目最新有效审校记录、摘要与未解决 issues。",
        parameters={
            "type": "object",
            "properties": {
                "entry_id": {"type": "string", "description": "条目 ID"}
            },
            "required": ["entry_id"],
        },
        handler=read_reviews,
    ),
    ToolSpec(
        name="web_search",
        permission="read",
        description="联网搜索资料，返回标题、链接、摘要、日期与站点名。",
        parameters={
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "联网检索关键词"},
                "limit": {
                    "type": "integer",
                    "description": "返回结果数量上限，默认 5，最大 10",
                },
            },
            "required": ["query"],
        },
        handler=web_search,
    ),
]
