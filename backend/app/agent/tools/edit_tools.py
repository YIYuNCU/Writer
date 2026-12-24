"""Write tools with read-before-edit, locks, protected source and checkpoints."""

from fastapi import HTTPException

from ...db import Entry, Project, rows
from ...library import (
    PARENTS,
    Edit,
    New,
    is_short,
    preserve,
)
from ...library import create_entry as library_create_entry
from ...library import edit as library_edit
from ...timeline import (
    bind_events_to_entry,
    chapter_events,
    format_events,
    invalidate_chapter_timelines,
    normalize_events,
    save_chapter_timeline,
)
from ..checkpoints import ensure_entry_snapshot, ensure_timeline_snapshot
from ..types import (
    ToolContext,
    err_result,
    is_event_line_read,
    is_field_read,
    is_meta_read,
    is_timeline_read,
    ok_result,
    preserve_read_after_write,
    record_read,
)
from . import ToolSpec

CREATABLE_KINDS = (
    "volume",
    "chapter",
    "branch",
    "scene",
    "character",
    "relation",
    "place",
    "group",
    "rule",
    "item",
    "term",
    "event",
    "clue",
    "style",
)


def _record_updated(ctx: ToolContext, entry: Entry) -> None:
    item = {
        "entry_id": entry.id,
        "rev": entry.rev,
        "word_count": entry.word_count,
        "title": entry.title,
        "kind": entry.kind,
    }
    for index, existing in enumerate(ctx.updated_entries):
        if existing.get("entry_id") == entry.id:
            ctx.updated_entries[index] = item
            return
    ctx.updated_entries.append(item)


async def _load_entry(db, ctx: ToolContext, entry_id: str):
    entry = await db.get(Entry, entry_id)
    if entry is None or entry.project_id != ctx.project_id or entry.deleted:
        return None
    return entry


def _read_before_edit_error(ctx: ToolContext, entry: Entry) -> dict | None:
    if not is_meta_read(ctx, entry):
        return err_result(
            "条目未读取或已变更",
            hint="请先调用 read_entry 读取最新内容",
        )
    return None


def _field_read_error(
    ctx: ToolContext,
    entry: Entry,
    field: str,
    *,
    ranges: list[tuple[int, int]] | None = None,
    require_full: bool = False,
    hint: str = "请先调用 read_entry 读取该字段最新内容",
) -> dict | None:
    if not is_field_read(
        ctx, entry, field, ranges=ranges, require_full=require_full
    ):
        return err_result("条目未读取或已变更", hint=hint)
    return None


async def _short_content_error(db, ctx: ToolContext, entry: Entry, field: str):
    if entry.kind != "chapter" or field != "content":
        return None
    project = await db.get(Project, ctx.project_id)
    if project is not None and is_short(project):
        return err_result(
            "短篇的章纲由事件线生成",
            hint="请使用 update_event_line 更新事件线，不要直接编辑章纲",
        )
    return None


def _occurrence_line_ranges(current: str, old_text: str, replace_all: bool):
    ranges = []
    start = 0
    while True:
        index = current.find(old_text, start)
        if index < 0:
            break
        last = index + len(old_text)
        line_start = current[:index].count("\n") + 1
        line_end = current[:last].count("\n") + 1
        ranges.append((line_start, line_end))
        if not replace_all:
            break
        start = index + max(1, len(old_text))
    return ranges


async def _prepare_edit_text(
    db,
    ctx: ToolContext,
    entry_id: str,
    field: str,
    old_text: str,
    new_text: str,
    replace_all: bool,
):
    entry = await _load_entry(db, ctx, entry_id)
    if entry is None:
        return err_result("条目不存在", hint="请先调用 list_entries 确认条目"), None
    if entry.locked:
        return (
            err_result("条目已锁定，无法编辑", hint="请先解锁条目后再修改"),
            None,
        )
    if field not in ("body", "content"):
        return (
            err_result(
                "field 必须为 body 或 content",
                hint="章节正文使用 body，资料/大纲使用 content",
            ),
            None,
        )
    if field == "body" and entry.kind != "chapter":
        return (
            err_result("仅章节可编辑正文", hint="非章节条目请使用 content 字段"),
            None,
        )
    short_error = await _short_content_error(db, ctx, entry, field)
    if short_error is not None:
        return short_error, None
    if not isinstance(old_text, str) or not old_text:
        return err_result("old_text 不能为空", hint="请提供要替换的原文片段"), None
    if not isinstance(new_text, str):
        return err_result("new_text 必须为字符串", hint="请提供替换后的文本"), None
    if old_text == new_text:
        return (
            err_result("替换前后文本相同", hint="new_text 必须与 old_text 不同"),
            None,
        )
    if not is_field_read(ctx, entry, field):
        return (
            err_result(
                "条目未读取或已变更",
                hint="请先调用 read_entry 读取该字段最新内容",
            ),
            None,
        )
    current = getattr(entry, field) or ""
    count = current.count(old_text)
    if count == 0:
        return (
            err_result(
                "未找到要替换的原文",
                hint="请核对原文内容、标点与换行是否完全一致",
            ),
            None,
        )
    if count > 1 and not replace_all:
        return (
            err_result(
                f"原文匹配到 {count} 处，请提供更多上下文或设置 replace_all=true",
                hint="补充上下文使 old_text 唯一匹配，或设置 replace_all=true",
            ),
            None,
        )
    spans = _occurrence_line_ranges(current, old_text, bool(replace_all))
    if not is_field_read(ctx, entry, field, ranges=spans):
        return (
            err_result(
                "条目未读取或已变更",
                hint="待替换内容不在已读取行范围内，请先用 read_entry 读取相关行",
            ),
            None,
        )
    updated = current.replace(old_text, new_text, -1 if replace_all else 1)
    if field == "body":
        try:
            preserve(entry.meta.get("protected", []), updated)
        except HTTPException as exc:
            return (
                err_result(
                    str(exc.detail),
                    hint="请保留原稿保护段落的原文与顺序",
                ),
                None,
            )
    first = current.find(old_text)
    last = current.rfind(old_text) if replace_all else first
    line_start = current[:first].count("\n") + 1
    line_end = current[: last + len(old_text)].count("\n") + 1
    return None, {
        "entry": entry,
        "current": current,
        "updated": updated,
        "replacements": count if replace_all else 1,
        "line_start": line_start,
        "line_end": line_end,
        "fingerprint_before": entry.fingerprint,
        "full_read": is_field_read(ctx, entry, field, require_full=True),
        "newline_delta": updated.count("\n") - current.count("\n"),
    }


async def edit_entry_text(
    db,
    ctx: ToolContext,
    entry_id: str,
    field: str,
    old_text: str,
    new_text: str,
    replace_all: bool = False,
    reason: str = "",
) -> dict:
    error, info = await _prepare_edit_text(
        db, ctx, entry_id, field, old_text, new_text, bool(replace_all)
    )
    if error:
        return error
    entry = info["entry"]
    await ensure_entry_snapshot(db, ctx, entry, existed=True, label=reason)
    try:
        await library_edit(
            db,
            entry,
            Edit(rev=entry.rev, **{field: info["updated"]}),
            checkpoint=True,
            invalidate_timelines="none",
        )
    except HTTPException as exc:
        return err_result(
            str(exc.detail),
            hint="编辑被拒绝，请核对条目状态与版本",
            data={"status_code": exc.status_code},
        )
    new_lines = (info["updated"] or "").split("\n") if info["updated"] else []
    preserve_read_after_write(
        ctx,
        entry.id,
        info["fingerprint_before"],
        entry.fingerprint,
        updated_field=field,
        full_after=True if info["full_read"] else None,
        clear_updated_field=(
            not info["full_read"] and info["newline_delta"] != 0
        ),
        total_lines=len(new_lines),
    )
    _record_updated(ctx, entry)
    timeline_count = (
        len(await chapter_events(db, ctx.project_id, entry.id))
        if entry.kind == "chapter"
        else 0
    )
    data = {
        "entry_id": entry.id,
        "title": entry.title,
        "kind": entry.kind,
        "field": field,
        "replacements": info["replacements"],
        "line_start": info["line_start"],
        "line_end": info["line_end"],
        "word_count": entry.word_count,
        "rev": entry.rev,
        "reason": reason,
    }
    if timeline_count:
        data["existing_timeline_count"] = timeline_count
    summary = (
        f"已修改「{entry.title}」{field} 第 {info['line_start']}-"
        f"{info['line_end']} 行（{info['replacements']} 处），"
        f"当前 {entry.word_count} 字"
    )
    if timeline_count:
        summary += (
            f"（本章原有 {timeline_count} 条时间线已保留；若变动影响剧情时间/事件，"
            "可用 update_timeline 按需分段销毁或局部更新）"
        )
    return ok_result(data, summary=summary)


async def edit_entry_text_preview(
    db,
    ctx: ToolContext,
    entry_id: str,
    field: str,
    old_text: str,
    new_text: str,
    replace_all: bool = False,
    reason: str = "",
) -> dict:
    error, info = await _prepare_edit_text(
        db, ctx, entry_id, field, old_text, new_text, bool(replace_all)
    )
    if error:
        return error
    entry = info["entry"]
    preview = {
        "entry_id": entry.id,
        "title": entry.title,
        "field": field,
        "before": info["current"],
        "after": info["updated"],
        "line_start": info["line_start"],
        "line_end": info["line_end"],
        "replacements": info["replacements"],
        "summary": reason or "精确文本替换",
    }
    return ok_result(preview, summary=preview["summary"])


async def _prepare_write_entry(
    db,
    ctx: ToolContext,
    entry_id: str,
    field: str,
    mode: str,
    text: str,
):
    entry = await _load_entry(db, ctx, entry_id)
    if entry is None:
        return err_result("条目不存在", hint="请先调用 list_entries 确认条目"), None
    if entry.locked:
        return (
            err_result("条目已锁定，无法写入", hint="请先解锁条目后再修改"),
            None,
        )
    if field not in ("body", "content"):
        return (
            err_result(
                "field 必须为 body 或 content",
                hint="章节正文使用 body，资料/大纲使用 content",
            ),
            None,
        )
    if field == "body" and entry.kind != "chapter":
        return (
            err_result("仅章节可写入正文", hint="非章节条目请使用 content 字段"),
            None,
        )
    short_error = await _short_content_error(db, ctx, entry, field)
    if short_error is not None:
        return short_error, None
    if mode not in ("replace", "append"):
        return (
            err_result("mode 必须为 replace 或 append", hint="请选择替换或追加"),
            None,
        )
    if not isinstance(text, str):
        return err_result("text 必须为字符串", hint="请提供要写入的文本"), None
    current = getattr(entry, field) or ""
    full_read = is_field_read(ctx, entry, field, require_full=True)
    if mode == "replace" and current:
        error = _field_read_error(
            ctx,
            entry,
            field,
            require_full=True,
            hint="请先调用 read_entry 读取完整内容后再整段替换",
        )
        if error:
            return error, None
    if mode == "replace" or not current:
        updated = text
    elif current.endswith("\n"):
        updated = current + text
    else:
        updated = current + "\n" + text
    if updated == current:
        return (
            err_result("写入内容与当前内容相同", hint="无需重复写入"),
            None,
        )
    if field == "body":
        try:
            preserve(entry.meta.get("protected", []), updated)
        except HTTPException as exc:
            return (
                err_result(
                    str(exc.detail),
                    hint="请保留原稿保护段落的原文与顺序",
                ),
                None,
            )
    return None, {
        "entry": entry,
        "current": current,
        "updated": updated,
        "fingerprint_before": entry.fingerprint,
        "full_read": full_read,
        "current_total_lines": (
            len(current.split("\n")) if current else 0
        ),
        "updated_total_lines": (
            len(updated.split("\n")) if updated else 0
        ),
    }


async def write_entry(
    db,
    ctx: ToolContext,
    entry_id: str,
    field: str,
    mode: str,
    text: str,
    reason: str = "",
) -> dict:
    error, info = await _prepare_write_entry(
        db, ctx, entry_id, field, mode, text
    )
    if error:
        return error
    entry = info["entry"]
    await ensure_entry_snapshot(db, ctx, entry, existed=True, label=reason)
    try:
        await library_edit(
            db,
            entry,
            Edit(rev=entry.rev, **{field: info["updated"]}),
            checkpoint=True,
            invalidate_timelines="none",
        )
    except HTTPException as exc:
        return err_result(
            str(exc.detail),
            hint="写入被拒绝，请核对条目状态与版本",
            data={"status_code": exc.status_code},
        )
    if mode == "replace" or not info["current"]:
        # Full replacement / drafting from blank: the caller now knows the whole field.
        preserve_read_after_write(
            ctx,
            entry.id,
            info["fingerprint_before"],
            entry.fingerprint,
            updated_field=field,
            full_after=True,
            total_lines=info["updated_total_lines"],
            create=True,
        )
    else:
        # Append only keeps pre-existing coverage for unmodified old lines;
        # newly appended text still requires a fresh read before editing.
        keep_lines = info["current_total_lines"] - (
            1 if info["current"].endswith("\n") else 0
        )
        preserve_read_after_write(
            ctx,
            entry.id,
            info["fingerprint_before"],
            entry.fingerprint,
            updated_field=field,
            append_field=True,
            append_keep_lines=keep_lines,
            total_lines=info["updated_total_lines"],
            create=False,
        )
    _record_updated(ctx, entry)
    timeline_count = (
        len(await chapter_events(db, ctx.project_id, entry.id))
        if entry.kind == "chapter"
        else 0
    )
    data = {
        "entry_id": entry.id,
        "title": entry.title,
        "kind": entry.kind,
        "field": field,
        "mode": mode,
        "chars_before": len(info["current"]),
        "chars_after": len(info["updated"]),
        "word_count": entry.word_count,
        "rev": entry.rev,
        "reason": reason,
    }
    if timeline_count:
        data["existing_timeline_count"] = timeline_count
    summary = (
        f"已{'替换' if mode == 'replace' else '追加'}「{entry.title}」"
        f"{field}，当前 {entry.word_count} 字"
    )
    if timeline_count:
        summary += (
            f"（本章原有 {timeline_count} 条时间线已保留；可按需用 update_timeline "
            "分段销毁或增量更新）"
        )
    return ok_result(data, summary=summary)


async def write_entry_preview(
    db,
    ctx: ToolContext,
    entry_id: str,
    field: str,
    mode: str,
    text: str,
    reason: str = "",
) -> dict:
    error, info = await _prepare_write_entry(
        db, ctx, entry_id, field, mode, text
    )
    if error:
        return error
    entry = info["entry"]
    default_summary = "整段替换" if mode == "replace" else "追加内容"
    preview = {
        "entry_id": entry.id,
        "title": entry.title,
        "field": field,
        "mode": mode,
        "before": info["current"],
        "after": info["updated"],
        "summary": reason or default_summary,
    }
    return ok_result(preview, summary=preview["summary"])


async def _resolve_parent(db, ctx: ToolContext, kind: str, parent_id: str):
    parent_id = (parent_id or "").strip()
    entries = await rows(db, Entry, ctx.project_id)
    if kind in ("volume", "chapter") and not parent_id:
        root = next((e for e in entries if e.kind == "story"), None)
        if root is None:
            return "", err_result(
                "未找到故事总纲根条目", hint="作品数据异常，无法自动挂载父节点"
            )
        parent_id = root.id
    if kind in PARENTS:
        parent = next((e for e in entries if e.id == parent_id), None)
        if parent is None:
            return "", err_result(
                "父条目不存在或为空",
                hint="volume 挂在 story 下，chapter 挂在 story/volume/branch 下，"
                "branch 挂在 chapter 下，scene 挂在 chapter 下",
            )
        if parent.kind not in PARENTS[kind]:
            return "", err_result(
                "不允许的大纲层级",
                hint="volume 需挂在 story 下，chapter 挂在 story/volume/branch 下，"
                "branch 挂在 chapter 下，scene 挂在 chapter 下",
            )
        return parent_id, None
    if parent_id:
        return "", err_result(
            "资料条目无需父节点", hint="请将 parent_id 留空"
        )
    return "", None


def _merge_create_meta(meta, from_id="", to_id="", extra=None):
    if meta is None:
        merged = {}
    elif isinstance(meta, dict):
        merged = dict(meta)
    else:
        return None, err_result("meta 必须为对象", hint="请传入键值对象")
    if from_id:
        merged["from"] = from_id
    if to_id:
        merged["to"] = to_id
    for alias, key in (
        ("from_entry_id", "from"),
        ("to_entry_id", "to"),
        ("from", "from"),
        ("to", "to"),
    ):
        value = (extra or {}).get(alias)
        if value:
            merged[key] = str(value)
    return merged, None


async def _validate_create(
    db,
    ctx: ToolContext,
    kind: str,
    title: str,
    parent_id: str,
    content: str,
    body: str,
    meta: dict | None = None,
    branch_id: str = "",
):
    if kind not in CREATABLE_KINDS:
        return (
            err_result(
                f"不支持的条目类型：{kind}",
                hint="可用类型：" + "、".join(CREATABLE_KINDS),
            ),
            None,
            None,
            None,
            None,
        )
    if kind in ("chapter", "volume", "branch", "scene"):
        project = await db.get(Project, ctx.project_id)
        if project is not None and is_short(project):
            return (
                err_result(
                    "短篇模式全篇只有一章",
                    hint="短篇作品只有唯一章节，请通过事件线推进剧情",
                ),
                None,
                None,
                None,
                None,
            )
    title = (title or "").strip()
    if not title:
        return (
            err_result("标题不能为空", hint="请填写条目标题"),
            None,
            None,
            None,
            None,
        )
    if not isinstance(content, str) or not isinstance(body, str):
        return (
            err_result("content 与 body 必须为字符串", hint="请检查参数类型"),
            None,
            None,
            None,
            None,
        )
    if branch_id:
        if kind != "chapter":
            return (
                err_result(
                    "仅章节可指定 branch_id", hint="branch_id 仅用于在分支下新建章节"
                ),
                None,
                None,
                None,
                None,
            )
        parent_id = branch_id
    parent, error = await _resolve_parent(db, ctx, kind, parent_id)
    if error:
        return error, None, None, None, None
    merged = dict(meta or {})
    if kind == "relation":
        from_value = str(merged.get("from") or "").strip()
        to_value = str(merged.get("to") or "").strip()
        if not from_value or not to_value:
            return (
                err_result(
                    "人物关系需要同时指定 from_id 与 to_id（或 meta.from/to）",
                    hint="先调用 list_entries(kind=\"characters\") 获取两个人物档案 ID",
                ),
                None,
                None,
                None,
                None,
            )
        if from_value == to_value:
            return (
                err_result("人物关系需要两个不同的人物", hint="请选择两个不同人物"),
                None,
                None,
                None,
                None,
            )
        entries = await rows(db, Entry, ctx.project_id)
        by_id = {e.id: e for e in entries}
        for label, value in (("from", from_value), ("to", to_value)):
            target = by_id.get(value)
            if target is None or target.kind != "character" or target.deleted:
                return (
                    err_result(
                        f"人物关系 {label} 目标不是有效人物档案：{value}",
                        hint="请先调用 list_entries(kind=\"characters\") 获取人物 ID",
                    ),
                    None,
                    None,
                    None,
                    None,
                )
        merged["from"] = from_value
        merged["to"] = to_value
    return None, kind, title, parent, merged


async def create_entry(
    db,
    ctx: ToolContext,
    kind: str,
    title: str,
    parent_id: str = "",
    content: str = "",
    body: str = "",
    meta: dict | None = None,
    branch_id: str = "",
    from_id: str = "",
    to_id: str = "",
    reason: str = "",
    **extra,
) -> dict:
    meta, meta_error = _merge_create_meta(meta, from_id, to_id, extra)
    if meta_error:
        return meta_error
    error, kind, title, parent_id, meta = await _validate_create(
        db, ctx, kind, title, parent_id, content, body, meta, branch_id
    )
    if error:
        return error
    try:
        if (
            kind == "event"
            and isinstance(meta, dict)
            and meta.get("chapter_id")
        ):
            await ensure_timeline_snapshot(
                db, ctx, str(meta["chapter_id"]), label=reason
            )
        created = await library_create_entry(
            db,
            ctx.project_id,
            New(
                kind=kind,
                title=title,
                content=content or "",
                parent=parent_id or "",
                meta=meta or {},
            ),
        )
        if body and kind == "chapter":
            await library_edit(
                db,
                created,
                Edit(rev=created.rev, body=body),
                checkpoint=True,
            )
    except HTTPException as exc:
        return err_result(
            str(exc.detail),
            hint="创建被拒绝，请检查条目类型与父节点",
            data={"status_code": exc.status_code},
        )
    await ensure_entry_snapshot(
        db, ctx, None, entry_id=created.id, existed=False, label=reason
    )
    record_read(ctx, created.id, created.fingerprint, meta=True)
    record_read(
        ctx,
        created.id,
        created.fingerprint,
        field="body",
        total_lines=len(created.body.split("\n")) if created.body else 0,
        full=True,
    )
    record_read(
        ctx,
        created.id,
        created.fingerprint,
        field="content",
        total_lines=len(created.content.split("\n")) if created.content else 0,
        full=True,
    )
    _record_updated(ctx, created)
    data = {
        "entry_id": created.id,
        "kind": created.kind,
        "title": created.title,
        "parent": created.parent,
        "rev": created.rev,
        "word_count": created.word_count,
        "has_content": bool(created.content),
        "has_body": bool(created.body),
        "meta": created.meta or {},
        "reason": reason,
    }
    return ok_result(data, summary=f"已新建条目「{created.title}」（{created.kind}）")


async def create_entry_preview(
    db,
    ctx: ToolContext,
    kind: str,
    title: str,
    parent_id: str = "",
    content: str = "",
    body: str = "",
    meta: dict | None = None,
    branch_id: str = "",
    from_id: str = "",
    to_id: str = "",
    reason: str = "",
    **extra,
) -> dict:
    meta, meta_error = _merge_create_meta(meta, from_id, to_id, extra)
    if meta_error:
        return meta_error
    error, kind, title, parent_id, meta = await _validate_create(
        db, ctx, kind, title, parent_id, content, body, meta, branch_id
    )
    if error:
        return error
    is_blank = not (content or body)
    preview = {
        "kind": kind,
        "title": title,
        "parent_id": parent_id or "",
        "content": content or "",
        "body": body if kind == "chapter" else "",
        "meta": meta or {},
        "is_blank": is_blank,
        "summary": reason or f"新建{kind}「{title}」",
    }
    return ok_result(preview, summary=preview["summary"])


def _match_event(item: dict, needle: str) -> bool:
    needle = needle.lower()
    for key in ("event", "time", "location", "evidence", "relative"):
        if needle in str(item.get(key) or "").lower():
            return True
    if any(needle in str(pid).lower() for pid in (item.get("paragraph_ids") or [])):
        return True
    return any(needle in str(ch).lower() for ch in (item.get("characters") or []))


def _merge_upsert_events(existing: list[dict], incoming: list[dict]) -> list[dict]:
    merged = [dict(item) for item in existing]
    for raw in incoming:
        order = 0
        has_para_override = False
        if isinstance(raw, dict):
            has_para_override = "paragraph_ids" in raw or "paragraphs" in raw
            try:
                order = int(raw.get("order") or 0)
            except (TypeError, ValueError):
                order = 0
        normalized = normalize_events([raw])
        if not normalized:
            continue
        item = normalized[0]
        if 1 <= order <= len(merged):
            if not has_para_override:
                prev = merged[order - 1]
                item["paragraph_ids"] = list(prev.get("paragraph_ids") or [])
                item["paragraphs"] = (
                    []
                    if item["paragraph_ids"]
                    else list(prev.get("paragraphs") or [])
                )
            item["order"] = order
            merged[order - 1] = item
        else:
            item["order"] = len(merged) + 1
            merged.append(item)
    return normalize_events(merged)


async def _prepare_timeline(
    db,
    ctx: ToolContext,
    chapter_id: str,
    events: list | None = None,
    *,
    mode: str = "replace",
    remove_orders: list | None = None,
    remove_match: str = "",
    chapter_ids: list | None = None,
):
    mode = (mode or "replace").strip().lower()
    if mode not in ("replace", "remove", "upsert", "invalidate"):
        return (
            err_result(
                "mode 必须为 replace、remove、upsert 或 invalidate",
                hint="局部删除事件用 remove，增量修改用 upsert，分段销毁章节时间线用 invalidate",
            ),
            None,
        )

    if mode == "invalidate":
        raw_ids = list(chapter_ids or [])
        if chapter_id:
            raw_ids.insert(0, chapter_id)
        unique_ids: list[str] = []
        for raw_id in raw_ids:
            cid = str(raw_id or "").strip()
            if cid and cid not in unique_ids:
                unique_ids.append(cid)
        if not unique_ids:
            return (
                err_result(
                    "请至少提供一个要销毁时间线的章节 ID",
                    hint="传入 chapter_id 或 chapter_ids（分段销毁，不影响其他章节）",
                ),
                None,
            )
        entries = []
        before_map = {}
        for cid in unique_ids:
            entry = await _load_entry(db, ctx, cid)
            if entry is None:
                return (
                    err_result(
                        f"章节不存在：{cid}",
                        hint="请先调用 list_entries 确认章节 ID",
                    ),
                    None,
                )
            if entry.kind != "chapter":
                return (
                    err_result(
                        f"仅章节可维护时间线：{entry.title}",
                        hint="请选择 chapter 类型条目",
                    ),
                    None,
                )
            if not is_timeline_read(ctx, entry):
                return (
                    err_result(
                        "章节未读取或已变更",
                        hint="请先调用 read_timeline 或 read_entry 读取该章节最新内容",
                    ),
                    None,
                )
            if entry.locked:
                return (
                    err_result(
                        f"条目已锁定，无法销毁时间线：{entry.title}",
                        hint="请先解锁章节",
                    ),
                    None,
                )
            entries.append(entry)
            before_map[entry.id] = await chapter_events(db, ctx.project_id, entry.id)
        return None, {
            "mode": "invalidate",
            "entry": entries[0],
            "entries": entries,
            "before_map": before_map,
        }

    entry = await _load_entry(db, ctx, chapter_id)
    if entry is None:
        return err_result(
            "章节不存在", hint="请先调用 list_entries 确认章节 ID"
        ), None
    if entry.kind != "chapter":
        return (
            err_result("仅章节可维护时间线", hint="请选择 chapter 类型条目"),
            None,
        )
    if not is_timeline_read(ctx, entry):
        return (
            err_result(
                "章节未读取或已变更",
                hint="请先调用 read_timeline 或 read_entry 读取该章节最新内容",
            ),
            None,
        )
    if entry.locked:
        return (
            err_result("条目已锁定，无法更新时间线", hint="请先解锁章节"),
            None,
        )

    before_events = await chapter_events(db, ctx.project_id, chapter_id)
    if mode == "remove":
        order_set: set[int] = set()
        for value in remove_orders or []:
            try:
                num = int(value)
                if num > 0:
                    order_set.add(num)
            except (TypeError, ValueError):
                continue
        needle = str(remove_match or "").strip()
        if not order_set and not needle:
            return (
                err_result(
                    "remove 模式需提供 remove_orders 或 remove_match",
                    hint="例如 remove_orders=[2, 3] 或 remove_match='灯塔'",
                ),
                None,
            )
        kept = []
        removed = []
        for idx, item in enumerate(before_events, 1):
            order = int(item.get("order") or idx)
            if order in order_set or (needle and _match_event(item, needle)):
                removed.append(item)
            else:
                kept.append(item)
        if not removed:
            return (
                err_result(
                    "未匹配到要移除的时间线事件",
                    hint="请先调用 read_timeline 核对本章事件序号或关键词",
                ),
                None,
            )
        # Re-sequence orders cleanly starting from 1.
        cleaned = [{k: v for k, v in item.items() if k != "order"} for item in kept]
        normalized = normalize_events(cleaned)
        return None, {
            "mode": "remove",
            "entry": entry,
            "events": normalized,
            "before_events": before_events,
            "removed_count": len(removed),
        }

    if not isinstance(events, list):
        return (
            err_result("events 必须为事件对象数组", hint="请传入事件列表"),
            None,
        )
    if mode == "upsert":
        if not events:
            return (
                err_result("upsert 模式的 events 不能为空", hint="请传入要更新或追加的事件"),
                None,
            )
        normalized = bind_events_to_entry(_merge_upsert_events(before_events, events), entry)
    else:
        normalized = bind_events_to_entry(events, entry)
    return None, {
        "mode": mode,
        "entry": entry,
        "events": normalized,
        "before_events": before_events,
    }


async def update_timeline(
    db,
    ctx: ToolContext,
    chapter_id: str = "",
    events: list[dict] | None = None,
    reason: str = "",
    mode: str = "replace",
    remove_orders: list[int] | None = None,
    remove_match: str = "",
    chapter_ids: list[str] | None = None,
) -> dict:
    error, info = await _prepare_timeline(
        db,
        ctx,
        chapter_id,
        events,
        mode=mode,
        remove_orders=remove_orders,
        remove_match=remove_match,
        chapter_ids=chapter_ids,
    )
    if error:
        return error

    if info["mode"] == "invalidate":
        entries = info["entries"]
        for entry in entries:
            await ensure_timeline_snapshot(db, ctx, entry.id, label=reason)
        affected = await invalidate_chapter_timelines(
            db, ctx.project_id, [entry.id for entry in entries]
        )
        for entry in entries:
            _record_updated(ctx, entry)
        titles = [entry.title for entry in entries]
        return ok_result(
            {
                "mode": "invalidate",
                "chapter_ids": [entry.id for entry in entries],
                "invalidated_chapter_ids": affected,
                "titles": titles,
                "count": len(affected),
                "reason": reason,
            },
            summary=f"已分段销毁 {len(affected)}/{len(entries)} 章时间线（{'、'.join(titles)}），其余章节不受影响",
        )

    entry = info["entry"]
    await ensure_timeline_snapshot(db, ctx, entry.id, label=reason)
    try:
        target = await save_chapter_timeline(
            db, ctx.project_id, entry, info["events"]
        )
    except HTTPException as exc:
        return err_result(
            str(exc.detail),
            hint="时间线保存被拒绝，请检查事件格式",
            data={"status_code": exc.status_code},
        )
    _record_updated(ctx, entry)
    for item in await rows(db, Entry, ctx.project_id):
        if (
            item.kind == "event"
            and isinstance(item.meta, dict)
            and item.meta.get("source") == "timeline_ledger"
            and item.meta.get("chapter_id") == entry.id
        ):
            _record_updated(ctx, item)
    data = {
        "mode": info["mode"],
        "chapter_id": entry.id,
        "title": entry.title,
        "status": target.status,
        "rev": target.rev,
        "count": len(target.events or []),
        "text": format_events(target.events or [], compact=True),
        "reason": reason,
    }
    if info["mode"] == "remove":
        data["removed_count"] = info["removed_count"]
        summary = (
            f"已从「{entry.title}」分段移除 {info['removed_count']} 条时间线事件，"
            f"保留其余 {data['count']} 条"
        )
    elif info["mode"] == "upsert":
        summary = f"已增量更新「{entry.title}」时间线，当前共 {data['count']} 条事件"
    else:
        summary = f"已更新「{entry.title}」时间线，共 {data['count']} 条事件"
    return ok_result(data, summary=summary)


async def update_timeline_preview(
    db,
    ctx: ToolContext,
    chapter_id: str = "",
    events: list[dict] | None = None,
    reason: str = "",
    mode: str = "replace",
    remove_orders: list[int] | None = None,
    remove_match: str = "",
    chapter_ids: list[str] | None = None,
) -> dict:
    error, info = await _prepare_timeline(
        db,
        ctx,
        chapter_id,
        events,
        mode=mode,
        remove_orders=remove_orders,
        remove_match=remove_match,
        chapter_ids=chapter_ids,
    )
    if error:
        return error
    if info["mode"] == "invalidate":
        entries = info["entries"]
        before_parts = []
        for entry in entries:
            evs = info["before_map"].get(entry.id) or []
            rendered = format_events(evs, compact=True) if evs else "（无时间线）"
            before_parts.append(f"【{entry.title}】\n{rendered}")
        preview = {
            "mode": "invalidate",
            "chapter_id": entries[0].id,
            "chapter_ids": [entry.id for entry in entries],
            "title": "、".join(entry.title for entry in entries),
            "before": "\n\n".join(before_parts),
            "after": "（已分段标记上述章节时间线为待重建，其他章节保持不变）",
            "summary": reason or f"分段销毁 {len(entries)} 章时间线",
        }
        return ok_result(preview, summary=preview["summary"])

    entry = info["entry"]
    before_text = format_events(info["before_events"]) if info["before_events"] else ""
    after_text = format_events(info["events"]) if info["events"] else ""
    preview = {
        "mode": info["mode"],
        "chapter_id": entry.id,
        "title": entry.title,
        "before": before_text,
        "before_events": info["before_events"],
        "after": after_text,
        "after_events": info["events"],
        "summary": reason or "更新时间线",
    }
    return ok_result(preview, summary=preview["summary"])


_EVENT_SCHEMA = {
    "type": "object",
    "properties": {
        "order": {"type": "integer", "description": "事件顺序，可省略"},
        "time": {"type": "string", "description": "账本客观时间（不要求行文显式报时）"},
        "relative": {"type": "string", "description": "相对前文的时间描述"},
        "elapsed": {"type": "string", "description": "距上一事件的客观时长"},
        "location": {"type": "string", "description": "地点"},
        "characters": {
            "type": "array",
            "items": {"type": "string"},
            "description": "涉及人物",
        },
        "event": {"type": "string", "description": "事件内容"},
        "paragraph_ids": {
            "type": "array",
            "items": {"type": "string"},
            "description": "该事件绑定的正文段落稳定 ID 列表（可从 read_entry 的 body_paragraphs 获取）",
        },
        "paragraphs": {
            "type": "array",
            "items": {"type": "integer"},
            "description": "该事件对应的 1 起始段落序号列表（保存时会自动解析并绑定到对应 paragraph_ids）",
        },
        "evidence": {"type": "string", "description": "可选：简短剧情依据（无需摘录报时句）"},
        "confidence": {
            "type": "string",
            "enum": ["explicit", "inferred", "uncertain"],
            "description": "置信度",
        },
    },
}

_EVENT_LINE_ITEM_SCHEMA = {
    "type": "object",
    "properties": {
        "id": {
            "type": "string",
            "description": "已有事件的 8 位十六进制 ID；新增事件可省略，服务端会生成",
        },
        "title": {"type": "string", "description": "事件标题（必填，≤80 字）"},
        "summary": {"type": "string", "description": "事件经过（≤1000 字）"},
        "time": {"type": "string", "description": "故事内时间，可空"},
        "location": {"type": "string", "description": "地点，可空"},
        "characters": {
            "type": "array",
            "items": {"type": "string"},
            "description": "人物名列表",
        },
        "beat": {"type": "string", "description": "叙事作用或冲突转折，可空"},
        "target_words": {"type": "integer", "description": "目标字数"},
    },
    "required": ["title"],
}


async def _prepare_event_line(
    db,
    ctx: ToolContext,
    events: list[dict] | None,
    chapter_id: str = "",
):
    from ... import short

    project = await db.get(Project, ctx.project_id)
    if project is None:
        return err_result("作品不存在", hint="请刷新作品列表"), None
    if not short.is_short(project):
        return err_result("该作品不是短篇模式", hint="事件线仅用于短篇作品"), None
    chapter = None
    if (chapter_id or "").strip():
        chapter = await _load_entry(db, ctx, chapter_id.strip())
    else:
        chapter = next(
            (
                e
                for e in await rows(db, Entry, ctx.project_id)
                if e.kind == "chapter" and not e.deleted
            ),
            None,
        )
    if chapter is None:
        return err_result(
            "短篇作品缺少唯一章节", hint="请先调用 read_event_line 确认章节 ID"
        ), None
    if chapter.kind != "chapter":
        return err_result("事件线只能更新短篇的唯一章节", hint="请先调用 read_event_line 确认章节 ID"), None
    if not is_event_line_read(ctx, chapter):
        return err_result(
            "条目未读取或已变更",
            hint="请先调用 read_event_line 读取最新事件线",
        ), None
    if chapter.locked:
        return err_result("章节已锁定，无法更新事件线", hint="请先解锁章节"), None
    if not isinstance(events, list):
        return err_result("events 必须为事件对象数组", hint="请传入完整事件线列表"), None
    if not events:
        return err_result("事件线不能为空", hint="请至少提供一个事件"), None
    before = short.get_events(chapter)
    try:
        after = short.normalize_events(events, before)
    except HTTPException as exc:
        return err_result(
            str(exc.detail),
            hint="请检查事件字段与已写事件前缀规则",
            data={"status_code": exc.status_code},
        ), None
    before_by_id = {e["id"]: e for e in before}
    after_ids = {e["id"] for e in after}
    added = [e for e in after if e["id"] not in before_by_id]
    removed = [e for e in before if e["id"] not in after_ids]
    compare_keys = (
        "title",
        "summary",
        "time",
        "location",
        "characters",
        "beat",
        "target_words",
        "status",
    )
    modified = [
        {
            "id": e["id"],
            "before": {
                k: before_by_id[e["id"]].get(k) for k in compare_keys
            },
            "after": {k: e.get(k) for k in compare_keys},
        }
        for e in after
        if e["id"] in before_by_id
        and any(before_by_id[e["id"]].get(k) != e.get(k) for k in compare_keys)
    ]
    return None, {
        "chapter": chapter,
        "before": before,
        "after": after,
        "added": added,
        "modified": modified,
        "removed": removed,
    }


async def update_event_line(
    db,
    ctx: ToolContext,
    events: list[dict] | None = None,
    reason: str = "",
    chapter_id: str = "",
) -> dict:
    from ... import short

    error, info = await _prepare_event_line(db, ctx, events, chapter_id)
    if error:
        return error
    chapter = info["chapter"]
    old_fingerprint = chapter.fingerprint
    await ensure_entry_snapshot(db, ctx, chapter, existed=True, label=reason)
    try:
        updated = await short.save_events(
            db, chapter, info["after"], rev=chapter.rev, normalized=True
        )
    except HTTPException as exc:
        return err_result(
            str(exc.detail),
            hint="更新被拒绝，请核对版本与事件线规则",
            data={"status_code": exc.status_code},
        )
    preserve_read_after_write(
        ctx,
        updated.id,
        old_fingerprint,
        updated.fingerprint,
        updated_field="content",
        clear_updated_field=True,
        set_event_line=True,
        create=True,
    )
    _record_updated(ctx, updated)
    after = short.get_events(updated)
    index = short.next_index(after)
    next_label = str(index + 1) if index < len(after) else "（全部已写）"
    data = {
        "entry_id": updated.id,
        "title": updated.title,
        "rev": updated.rev,
        "events": after,
        "next_index": index,
        "written": sum(1 for e in after if e["status"] in short.WRITTEN),
        "total": len(after),
        "added": len(info["added"]),
        "modified": len(info["modified"]),
        "removed": len(info["removed"]),
        "reason": reason,
    }
    return ok_result(
        data,
        summary=(
            f"已更新事件线（新增 {len(info['added'])}、修改 {len(info['modified'])}、"
            f"删除 {len(info['removed'])}，共 {len(after)} 个事件，下一个待写序号 {next_label}）"
        ),
    )


def _format_event_line_preview(events: list[dict] | None) -> str:
    lines = []
    for index, item in enumerate(events or [], 1):
        if not isinstance(item, dict):
            continue
        title = str(item.get("title") or "未命名事件")
        meta_bits = []
        if item.get("id"):
            meta_bits.append(f"#{item['id']}")
        if item.get("status"):
            meta_bits.append(str(item["status"]))
        if item.get("time"):
            meta_bits.append("时间：" + str(item["time"]))
        if item.get("location"):
            meta_bits.append("地点：" + str(item["location"]))
        characters = item.get("characters")
        if isinstance(characters, list) and characters:
            meta_bits.append("人物：" + "、".join(str(c) for c in characters))
        if item.get("beat"):
            meta_bits.append("作用：" + str(item["beat"]))
        if item.get("target_words"):
            meta_bits.append(f"目标 {item['target_words']} 字")
        lines.append(f"{index}. {title}" + (f"（{'；'.join(meta_bits)}）" if meta_bits else ""))
        if item.get("summary"):
            lines.append("   摘要：" + str(item["summary"]))
    return "\n".join(lines) or "（无事件）"


async def update_event_line_preview(
    db,
    ctx: ToolContext,
    events: list[dict] | None = None,
    reason: str = "",
    chapter_id: str = "",
) -> dict:
    from ... import short

    error, info = await _prepare_event_line(db, ctx, events, chapter_id)
    if error:
        return error
    chapter = info["chapter"]
    after = info["after"]
    index = short.next_index(after)
    summary = reason or (
        f"更新事件线（新增 {len(info['added'])}、修改 {len(info['modified'])}、"
        f"删除 {len(info['removed'])}）"
    )
    preview = {
        "entry_id": chapter.id,
        "title": chapter.title,
        "before": _format_event_line_preview(info["before"]),
        "after": _format_event_line_preview(after),
        "before_events": info["before"],
        "after_events": after,
        "added": info["added"],
        "modified": info["modified"],
        "removed": info["removed"],
        "next_index": index,
        "written": sum(1 for e in after if e["status"] in short.WRITTEN),
        "total": len(after),
        "summary": summary,
    }
    return ok_result(preview, summary=summary)

SPECS = [
    ToolSpec(
        name="edit_entry_text",
        permission="write",
        description=(
            "精确替换条目文本中的一段原文（old_text → new_text）。"
            "修改前必须先用 read_entry 读取；章节正文禁止破坏受保护原稿段落。"
        ),
        parameters={
            "type": "object",
            "properties": {
                "entry_id": {"type": "string", "description": "条目 ID"},
                "field": {
                    "type": "string",
                    "enum": ["body", "content"],
                    "description": "body 为章节正文，content 为资料/大纲",
                },
                "old_text": {
                    "type": "string",
                    "description": "要替换的原文片段，需唯一匹配（或 replace_all）",
                },
                "new_text": {"type": "string", "description": "替换后的文本"},
                "replace_all": {
                    "type": "boolean",
                    "description": "是否替换所有匹配，默认 false",
                },
                "reason": {"type": "string", "description": "修改原因说明"},
            },
            "required": ["entry_id", "field", "old_text", "new_text"],
        },
        handler=edit_entry_text,
        preview_handler=edit_entry_text_preview,
    ),
    ToolSpec(
        name="write_entry",
        permission="write",
        description=(
            "整段替换或追加条目文本。替换非空内容前必须先 read_entry；"
            "空白章节起草可直接写入。"
        ),
        parameters={
            "type": "object",
            "properties": {
                "entry_id": {"type": "string", "description": "条目 ID"},
                "field": {
                    "type": "string",
                    "enum": ["body", "content"],
                    "description": "body 为章节正文，content 为资料/大纲",
                },
                "mode": {
                    "type": "string",
                    "enum": ["replace", "append"],
                    "description": "replace 整段替换，append 在末尾追加段落",
                },
                "text": {"type": "string", "description": "写入文本"},
                "reason": {"type": "string", "description": "写入原因说明"},
            },
            "required": ["entry_id", "field", "mode", "text"],
        },
        handler=write_entry,
        preview_handler=write_entry_preview,
    ),
    ToolSpec(
        name="create_entry",
        permission="write",
        description=(
            "新建卷、章节、分支、场景或人物/关系/伏笔/世界观/风格等资料条目。"
            "卷和章节未指定 parent_id 时自动挂到故事总纲下；"
            "人物关系用 from_id/to_id（或 meta.from/to）指定两个人物；"
            "伏笔使用 kind=clue；在已有分支下新建章节可传 branch_id。"
        ),
        parameters={
            "type": "object",
            "properties": {
                "kind": {
                    "type": "string",
                    "enum": list(CREATABLE_KINDS),
                    "description": "条目类型",
                },
                "title": {"type": "string", "description": "条目标题"},
                "parent_id": {
                    "type": "string",
                    "description": "父条目 ID；卷/章可省略，branch 必填章节 ID，scene 必填章节 ID",
                },
                "branch_id": {
                    "type": "string",
                    "description": "可选：在指定 branch 条目下新建章节（等同于 parent_id=branch_id）",
                },
                "content": {
                    "type": "string",
                    "description": "资料内容、伏笔说明或章节大纲",
                },
                "body": {
                    "type": "string",
                    "description": "仅 chapter 可用：新建章节正文",
                },
                "meta": {
                    "type": "object",
                    "description": "可选：资料结构化字段，如人物细节、伏笔状态、时间线章节绑定",
                },
                "from_id": {
                    "type": "string",
                    "description": "人物关系起点人物条目 ID（kind=relation 时必填）",
                },
                "to_id": {
                    "type": "string",
                    "description": "人物关系终点人物条目 ID（kind=relation 时必填）",
                },
                "reason": {"type": "string", "description": "新建原因说明"},
            },
            "required": ["kind", "title"],
        },
        handler=create_entry,
        preview_handler=create_entry_preview,
    ),
    ToolSpec(
        name="update_timeline",
        permission="write",
        description=(
            "分段维护章节时间线：支持 remove（按序号/关键词仅销毁受影响的事件）、"
            "upsert（按 order 增量更新/追加单条事件）、invalidate（仅将指定章节时间线标记过期）、"
            "replace（整章替换）。优先用 remove/upsert 局部处理，避免全篇重读。"
        ),
        parameters={
            "type": "object",
            "properties": {
                "chapter_id": {"type": "string", "description": "章节条目 ID"},
                "mode": {
                    "type": "string",
                    "enum": ["replace", "remove", "upsert", "invalidate"],
                    "description": "操作模式，默认 replace；局部删事件用 remove，局部改用 upsert，分段销毁整章用 invalidate",
                },
                "events": {
                    "type": "array",
                    "items": _EVENT_SCHEMA,
                    "description": "replace/upsert 模式下的事件列表",
                },
                "remove_orders": {
                    "type": "array",
                    "items": {"type": "integer"},
                    "description": "remove 模式：要销毁的事件 1-based 序号列表",
                },
                "remove_match": {
                    "type": "string",
                    "description": "remove 模式：按关键词匹配要销毁的事件",
                },
                "chapter_ids": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "invalidate 模式：要分段销毁的多个章节 ID",
                },
                "reason": {"type": "string", "description": "更新或销毁原因说明"},
            },
            "required": [],
        },
        handler=update_timeline,
        preview_handler=update_timeline_preview,
    ),
    ToolSpec(
        name="update_event_line",
        permission="write",
        description=(
            "更新短篇作品的事件线（整体替换事件列表，规则同 PUT /short/events）。"
            "修改前必须先调用 read_event_line 读取最新事件线；已写事件不能删除或后移；"
            "章纲 content 会由事件线自动生成，不要直接编辑章纲。"
        ),
        parameters={
            "type": "object",
            "properties": {
                "events": {
                    "type": "array",
                    "items": _EVENT_LINE_ITEM_SCHEMA,
                    "description": "完整的新事件线列表（按发生顺序）",
                },
                "chapter_id": {
                    "type": "string",
                    "description": "可选：短篇唯一章节 ID（省略时自动定位）",
                },
                "reason": {"type": "string", "description": "修改原因说明"},
            },
            "required": ["events"],
        },
        handler=update_event_line,
        preview_handler=update_event_line_preview,
    ),
]
