"""Reusable project/entry/branch management tools for the agent."""

import json

from fastapi import HTTPException

from ...db import Entry, Project, refresh_derived, rows
from ...library import (
    PARENTS,
    Edit,
    NewBranch,
    create_branch as library_create_branch,
    downstream_chapters,
    edit as library_edit,
    invalidate,
    is_short,
    tree,
)
from ...timeline import (
    apply_world_event_to_ledger,
    chapter_events,
    remove_world_event_from_ledger,
    sync_chapter_world_events,
)
from ..checkpoints import (
    ensure_entry_snapshot,
    ensure_project_snapshot,
    ensure_timeline_snapshot,
)
from ..search import sync_entry_fts
from ..types import (
    ToolContext,
    err_result,
    ok_result,
    preserve_read_after_write,
    record_read,
)
from . import ToolSpec
from .edit_tools import (
    _load_entry,
    _read_before_edit_error,
    _record_updated,
)

PROTECTED_INFO_KEYS = {"routes", "default", "agent_rules", "sample"}
INFO_FIELDS = (
    "idea",
    "genre",
    "theme",
    "reader",
    "pov",
    "tone",
    "goal",
    "number",
    "words",
    "constraints",
    "style",
)
NUMERIC_INFO_FIELDS = {"goal", "number", "words"}


def _dump(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, indent=2)


def _project_snapshot_view(project: Project) -> dict:
    return {
        "title": project.title,
        "info": dict(project.info or {}),
    }


def _prepare_project_update(project, title=None, info=None, extra=None, reason=""):
    changes = {}
    if title is not None:
        value = str(title).strip()
        if not value:
            return err_result("书名不能为空", hint="请填写有效书名"), None
        if len(value) > 200:
            return err_result("书名不能超过 200 字", hint="请缩短书名"), None
        if value != project.title:
            changes["title"] = value
    patch = {}
    if info is not None:
        if not isinstance(info, dict):
            return err_result("info 必须为对象", hint="请传入键值对象"), None
        patch.update(info)
    for key in INFO_FIELDS:
        if extra and key in extra and extra[key] is not None:
            patch[key] = extra[key]
    if patch:
        blocked = sorted(PROTECTED_INFO_KEYS & set(patch))
        if blocked:
            return (
                err_result(
                    "作品信息不能通过该工具修改模型路由或内部字段："
                    + "、".join(blocked),
                    hint="模型服务与路由请在设置中手动配置",
                ),
                None,
            )
        if "mode" in patch:
            raw_mode = patch["mode"]
            if raw_mode not in (None, "novel", "short"):
                return (
                    err_result("不支持的作品模式", hint="作品模式创建后不可修改"),
                    None,
                )
            old_mode = (project.info or {}).get("mode") or "novel"
            new_mode = raw_mode or "novel"
            if old_mode != new_mode:
                return (
                    err_result("创建后不能切换小说模式", hint="作品模式创建后不可修改"),
                    None,
                )
        current = dict(project.info or {})
        info_changes = {}
        for key, raw in patch.items():
            key = str(key)
            if key.startswith("_") or key in PROTECTED_INFO_KEYS:
                continue
            if raw is None:
                if key in current:
                    current.pop(key)
                    info_changes[key] = None
                continue
            if key in NUMERIC_INFO_FIELDS and raw != "":
                try:
                    number = int(raw)
                except (TypeError, ValueError):
                    return (
                        err_result(f"{key} 必须为正整数", hint="请传入正整数"),
                        None,
                    )
                if number <= 0:
                    return (
                        err_result(f"{key} 必须为正整数", hint="请传入正整数"),
                        None,
                    )
                raw = number
            if current.get(key) != raw:
                current[key] = raw
                info_changes[key] = raw
        if info_changes:
            changes["info"] = current
            changes["info_changes"] = info_changes
    if not changes:
        return err_result("没有可更新的作品信息", hint="请提供新的书名或信息字段"), None
    before = _project_snapshot_view(project)
    after = {
        "title": changes.get("title", project.title),
        "info": dict(changes.get("info", project.info or {})),
    }
    return None, {
        "project": project,
        "changes": changes,
        "before": before,
        "after": after,
        "reason": reason,
    }


async def update_project(
    db,
    ctx: ToolContext,
    title: str | None = None,
    info: dict | None = None,
    reason: str = "",
    **extra,
) -> dict:
    project = await db.get(Project, ctx.project_id)
    if project is None:
        return err_result("作品不存在", hint="请刷新作品列表")
    error, prepared = _prepare_project_update(
        project, title=title, info=info, extra=extra, reason=reason
    )
    if error:
        return error
    changes = prepared["changes"]
    await ensure_project_snapshot(db, ctx, project, label=reason)
    if "title" in changes:
        project.title = changes["title"]
    if "info" in changes:
        project.info = changes["info"]
    project.rev += 1
    await db.flush()
    ctx.updated_entries.append(
        {
            "entry_id": "",
            "kind": "project",
            "title": project.title,
            "rev": project.rev,
        }
    )
    changed_keys = sorted(
        (["title"] if "title" in changes else [])
        + list((changes.get("info_changes") or {}).keys())
    )
    return ok_result(
        {
            "project_id": project.id,
            "title": project.title,
            "info": dict(project.info or {}),
            "rev": project.rev,
            "changed": changed_keys,
            "reason": reason,
        },
        summary=f"已更新作品信息（{'、'.join(changed_keys)}）",
    )


async def update_project_preview(
    db,
    ctx: ToolContext,
    title: str | None = None,
    info: dict | None = None,
    reason: str = "",
    **extra,
) -> dict:
    project = await db.get(Project, ctx.project_id)
    if project is None:
        return err_result("作品不存在", hint="请刷新作品列表")
    error, prepared = _prepare_project_update(
        project, title=title, info=info, extra=extra, reason=reason
    )
    if error:
        return error
    preview = {
        "entry_id": "",
        "title": prepared["after"]["title"],
        "before": _dump(prepared["before"]),
        "after": _dump(prepared["after"]),
        "changes": prepared["changes"].get("info_changes") or {},
        "summary": reason or "修改作品信息",
    }
    return ok_result(preview, summary=preview["summary"])


def _prepare_entry_update(
    ctx: ToolContext,
    entry: Entry,
    title: str | None = None,
    meta: dict | None = None,
    meta_remove: list | None = None,
    locked: bool | None = None,
    reason: str = "",
    characters: dict[str, Entry] | None = None,
    is_short_project: bool = False,
):
    if entry.kind == "event":
        meta = dict(meta or {})
    if title is None and meta is None and not meta_remove and locked is None:
        return (
            err_result(
                "请至少提供 title、meta、meta_remove 或 locked 之一",
                hint="修改章节名用 title，修改结构化字段用 meta",
            ),
            None,
        )
    read_error = _read_before_edit_error(ctx, entry)
    if read_error:
        return read_error, None
    if entry.locked and any(
        value is not None for value in (title, meta, meta_remove)
    ) or (entry.locked and locked is True):
        return (
            err_result("条目已锁定，无法修改", hint="请先解锁条目后再修改"),
            None,
        )
    changes = {}
    new_title = entry.title
    if title is not None:
        value = str(title).strip()
        if not value:
            return err_result("标题不能为空", hint="请填写有效标题"), None
        if len(value) > 500:
            return err_result("标题不能超过 500 字", hint="请缩短标题"), None
        if value != entry.title:
            changes["title"] = value
            new_title = value
    new_meta = dict(entry.meta or {})
    meta_changed = False
    if meta is not None:
        if not isinstance(meta, dict):
            return err_result("meta 必须为对象", hint="请传入键值对象"), None
        if "protected" in meta and meta.get("protected") != new_meta.get("protected"):
            return (
                err_result("不能修改原稿保护范围", hint="原稿保护范围由导入流程维护"),
                None,
            )
        for key, value in meta.items():
            if key == "protected":
                continue
            if value is None:
                if key in new_meta:
                    new_meta.pop(key)
                    meta_changed = True
            elif new_meta.get(key) != value:
                new_meta[key] = value
                meta_changed = True
    if meta_remove:
        if not isinstance(meta_remove, list):
            return err_result("meta_remove 必须为字符串数组", hint="请传入键名列表"), None
        for key in meta_remove:
            key = str(key)
            if key == "protected":
                return err_result("不能修改原稿保护范围", hint="请移除其他键"), None
            if key in new_meta:
                new_meta.pop(key)
                meta_changed = True
    if meta_changed:
        if (
            entry.kind == "chapter"
            and is_short_project
            and new_meta.get("events") != (entry.meta or {}).get("events")
        ):
            return (
                err_result(
                    "短篇的事件线请通过事件线接口或 update_event_line 更新",
                    hint="请使用 update_event_line 修改短篇事件线",
                ),
                None,
            )
        changes["meta"] = new_meta
        if entry.kind == "relation":
            from_value = str(new_meta.get("from") or "").strip()
            to_value = str(new_meta.get("to") or "").strip()
            if not from_value or not to_value:
                return (
                    err_result(
                        "人物关系需要同时保留有效的 from 与 to",
                        hint="请提供两个人物档案 ID",
                    ),
                    None,
                )
            if from_value == to_value:
                return (
                    err_result("人物关系需要两个不同的人物", hint="请选择两个不同人物"),
                    None,
                )
            by_id = characters or {}
            for label, value in (("from", from_value), ("to", to_value)):
                target = by_id.get(value)
                if target is None or target.kind != "character" or target.deleted:
                    return (
                        err_result(
                            f"人物关系 {label} 目标不是有效人物档案：{value}",
                            hint="请先调用 list_entries(kind=\"characters\") 获取人物 ID",
                        ),
                        None,
                    )
    locked_changed = locked is not None and bool(locked) != bool(entry.locked)
    if locked_changed:
        changes["locked"] = bool(locked)
    if not changes:
        return err_result("内容未发生变化", hint="无需重复更新"), None
    before = {"title": entry.title, "meta": dict(entry.meta or {}), "locked": entry.locked}
    after = {
        "title": new_title,
        "meta": new_meta if meta_changed else dict(entry.meta or {}),
        "locked": bool(locked) if locked_changed else entry.locked,
    }
    return None, {
        "entry": entry,
        "changes": changes,
        "before": before,
        "after": after,
        "new_title": new_title,
        "new_meta": new_meta,
        "locked_changed": locked_changed,
        "reason": reason,
    }


def _entry_diff_text(state, changes):
    lines = [f"标题：{state['title']}"]
    if "meta" in changes:
        lines.append("结构化字段：" + _dump(state["meta"]))
    if "locked" in changes:
        lines.append("锁定：" + ("是" if state["locked"] else "否"))
    return "\n".join(lines)


async def update_entry(
    db,
    ctx: ToolContext,
    entry_id: str,
    title: str | None = None,
    meta: dict | None = None,
    meta_remove: list | None = None,
    locked: bool | None = None,
    reason: str = "",
) -> dict:
    entry = await _load_entry(db, ctx, entry_id)
    if entry is None:
        return err_result("条目不存在", hint="请先调用 list_entries 确认条目")
    entries = await rows(db, Entry, ctx.project_id)
    characters = {e.id: e for e in entries if e.kind == "character"}
    project = await db.get(Project, ctx.project_id)
    error, info = _prepare_entry_update(
        ctx,
        entry,
        title=title,
        meta=meta,
        meta_remove=meta_remove,
        locked=locked,
        reason=reason,
        characters=characters,
        is_short_project=bool(project is not None and is_short(project)),
    )
    if error:
        return error
    old_fingerprint = entry.fingerprint
    if entry.kind == "event":
        old_meta = entry.meta if isinstance(entry.meta, dict) else {}
        new_meta = info["new_meta"] if isinstance(info["new_meta"], dict) else {}
        chapter_ids = {
            str(cid)
            for cid in (
                old_meta.get("chapter_id"),
                new_meta.get("chapter_id"),
            )
            if cid
        }
        for cid in chapter_ids:
            await ensure_timeline_snapshot(db, ctx, cid, label=reason)
    await ensure_entry_snapshot(db, ctx, entry, existed=True, label=reason)
    patch = {"rev": entry.rev}
    if "title" in info["changes"]:
        patch["title"] = info["new_title"]
    if "meta" in info["changes"]:
        patch["meta"] = info["new_meta"]
    if "locked" in info["changes"]:
        patch["locked"] = info["changes"]["locked"]
    try:
        await library_edit(
            db,
            entry,
            Edit(**patch),
            checkpoint=True,
            invalidate_timelines="none",
        )
    except HTTPException as exc:
        return err_result(
            str(exc.detail),
            hint="更新被拒绝，请核对条目状态",
            data={"status_code": exc.status_code},
        )
    preserve_read_after_write(
        ctx,
        entry.id,
        old_fingerprint,
        entry.fingerprint,
        set_meta=True,
        create=True,
    )
    _record_updated(ctx, entry)
    data = {
        "entry_id": entry.id,
        "kind": entry.kind,
        "title": entry.title,
        "rev": entry.rev,
        "meta": dict(entry.meta or {}),
        "locked": entry.locked,
        "changed": sorted(info["changes"].keys()),
        "reason": reason,
    }
    return ok_result(data, summary=f"已更新「{entry.title}」的属性")


async def update_entry_preview(
    db,
    ctx: ToolContext,
    entry_id: str,
    title: str | None = None,
    meta: dict | None = None,
    meta_remove: list | None = None,
    locked: bool | None = None,
    reason: str = "",
) -> dict:
    entry = await _load_entry(db, ctx, entry_id)
    if entry is None:
        return err_result("条目不存在", hint="请先调用 list_entries 确认条目")
    entries = await rows(db, Entry, ctx.project_id)
    characters = {e.id: e for e in entries if e.kind == "character"}
    project = await db.get(Project, ctx.project_id)
    error, info = _prepare_entry_update(
        ctx,
        entry,
        title=title,
        meta=meta,
        meta_remove=meta_remove,
        locked=locked,
        reason=reason,
        characters=characters,
        is_short_project=bool(project is not None and is_short(project)),
    )
    if error:
        return error
    before = _dump(info["before"])
    after = _dump(info["after"])
    preview = {
        "entry_id": entry.id,
        "title": info["new_title"],
        "before": before,
        "after": after,
        "changed": sorted(info["changes"].keys()),
        "summary": reason or "更新条目属性",
    }
    return ok_result(preview, summary=preview["summary"])


def _delete_preview_text(entry: Entry):
    if entry.kind == "chapter" and entry.body:
        return entry.body
    return entry.content or ""


async def delete_entry(
    db, ctx: ToolContext, entry_id: str, reason: str = ""
) -> dict:
    entry = await _load_entry(db, ctx, entry_id)
    if entry is None:
        return err_result("条目不存在", hint="请先调用 list_entries 确认条目")
    if entry.kind == "story":
        return err_result("故事总纲不能删除", hint="请保留故事总纲根条目")
    if entry.kind == "chapter" and is_short(await db.get(Project, ctx.project_id)):
        return err_result(
            "短篇模式必须保留唯一章节", hint="短篇作品全篇只有一章，不能删除"
        )
    read_error = _read_before_edit_error(ctx, entry)
    if read_error:
        return read_error
    if entry.locked:
        return err_result("条目已锁定，无法删除", hint="请先解锁条目后再删除")
    entries = await rows(db, Entry, ctx.project_id)
    affected = [entry] + list(tree(entries, entry.id))
    ids = {item.id for item in affected}
    for item in affected:
        await ensure_entry_snapshot(db, ctx, item, existed=True, label=reason)
        if item.kind == "chapter":
            await ensure_timeline_snapshot(db, ctx, item.id, label=reason)
    linked_events = [
        item
        for item in affected
        if item.kind == "event"
        and isinstance(item.meta, dict)
        and item.meta.get("chapter_id")
    ]
    for item in linked_events:
        await ensure_timeline_snapshot(
            db, ctx, str(item.meta.get("chapter_id")), label=reason
        )
        await remove_world_event_from_ledger(db, ctx.project_id, item)
    for item in affected:
        if not item.deleted:
            item.deleted = True
            item.rev += 1
            await sync_entry_fts(db, item)
    for item in affected:
        if item.kind == "chapter":
            await sync_chapter_world_events(db, ctx.project_id, item, [])
    await invalidate(db, ctx.project_id, ids)
    for item in affected:
        ctx.read_tracker.pop(item.id, None)
        ctx.read_scopes.pop(item.id, None)
    _record_updated(ctx, entry)
    return ok_result(
        {
            "entry_id": entry.id,
            "title": entry.title,
            "kind": entry.kind,
            "deleted_ids": sorted(ids),
            "count": len(ids),
            "reason": reason,
        },
        summary=f"已将「{entry.title}」及 {len(ids) - 1} 个下级条目移入回收站",
    )


async def delete_entry_preview(
    db, ctx: ToolContext, entry_id: str, reason: str = ""
) -> dict:
    entry = await _load_entry(db, ctx, entry_id)
    if entry is None:
        return err_result("条目不存在", hint="请先调用 list_entries 确认条目")
    if entry.kind == "story":
        return err_result("故事总纲不能删除", hint="请保留故事总纲根条目")
    if entry.kind == "chapter" and is_short(await db.get(Project, ctx.project_id)):
        return err_result(
            "短篇模式必须保留唯一章节", hint="短篇作品全篇只有一章，不能删除"
        )
    read_error = _read_before_edit_error(ctx, entry)
    if read_error:
        return read_error
    if entry.locked:
        return err_result("条目已锁定，无法删除", hint="请先解锁条目后再删除")
    entries = await rows(db, Entry, ctx.project_id)
    affected = [entry] + list(tree(entries, entry.id))
    preview = {
        "entry_id": entry.id,
        "title": entry.title,
        "before": _delete_preview_text(entry),
        "after": "",
        "deleted_ids": sorted(item.id for item in affected),
        "summary": reason or f"移入回收站（含 {len(affected)} 个条目）",
    }
    return ok_result(preview, summary=preview["summary"])


async def _prepare_restore(db, ctx: ToolContext, entry_id: str):
    entry = await _load_entry(db, ctx, entry_id)
    if entry is None:
        candidate = await db.get(Entry, entry_id)
        if candidate is None or candidate.project_id != ctx.project_id:
            return err_result("条目不存在", hint="请先在回收站确认条目"), None
        entry = candidate
    if not entry.deleted:
        return err_result("条目未删除", hint="只有回收站中的条目可以恢复"), None
    if entry.parent:
        parent = await db.get(Entry, entry.parent)
        if (
            parent is None
            or parent.project_id != ctx.project_id
            or parent.deleted
        ):
            return err_result("请先恢复上级条目", hint="先恢复父级分支/卷/章节"), None
    return None, {"entry": entry}


async def restore_entry(
    db, ctx: ToolContext, entry_id: str, reason: str = ""
) -> dict:
    error, info = await _prepare_restore(db, ctx, entry_id)
    if error:
        return error
    entry = info["entry"]
    fingerprint_before = entry.fingerprint
    await ensure_entry_snapshot(db, ctx, entry, existed=True, label=reason)
    if entry.kind == "chapter":
        await ensure_timeline_snapshot(db, ctx, entry.id, label=reason)
    elif (
        entry.kind == "event"
        and isinstance(entry.meta, dict)
        and entry.meta.get("chapter_id")
    ):
        await ensure_timeline_snapshot(
            db, ctx, str(entry.meta.get("chapter_id")), label=reason
        )
    entry.deleted = False
    entry.rev += 1
    await sync_entry_fts(db, entry)
    if entry.kind == "chapter":
        events = await chapter_events(db, ctx.project_id, entry.id)
        await sync_chapter_world_events(db, ctx.project_id, entry, events)
    elif (
        entry.kind == "event"
        and isinstance(entry.meta, dict)
        and entry.meta.get("chapter_id")
    ):
        await apply_world_event_to_ledger(db, ctx.project_id, entry)
    preserve_read_after_write(
        ctx,
        entry.id,
        fingerprint_before,
        entry.fingerprint,
        set_meta=True,
        create=True,
    )
    _record_updated(ctx, entry)
    return ok_result(
        {
            "entry_id": entry.id,
            "title": entry.title,
            "kind": entry.kind,
            "rev": entry.rev,
            "reason": reason,
        },
        summary=f"已从回收站恢复「{entry.title}」",
    )


async def restore_entry_preview(
    db, ctx: ToolContext, entry_id: str, reason: str = ""
) -> dict:
    error, info = await _prepare_restore(db, ctx, entry_id)
    if error:
        return error
    entry = info["entry"]
    preview = {
        "entry_id": entry.id,
        "title": entry.title,
        "before": _delete_preview_text(entry),
        "after": _delete_preview_text(entry),
        "summary": reason or "从回收站恢复条目",
    }
    return ok_result(preview, summary=preview["summary"])


def _move_target_siblings(entries, entry, parent_id):
    if entry.kind in PARENTS:
        siblings = sorted(
            (
                e
                for e in entries
                if e.parent == parent_id and e.kind in PARENTS and e.id != entry.id
            ),
            key=lambda e: (e.position, e.created, e.id),
        )
    else:
        if parent_id:
            return None, err_result("资料条目无需父节点", hint="请将 parent_id 留空")
        siblings = sorted(
            (
                e
                for e in entries
                if not e.parent
                and e.kind == entry.kind
                and e.id != entry.id
            ),
            key=lambda e: (e.position, e.created, e.id),
        )
    return siblings, None


async def _prepare_move(
    db,
    ctx: ToolContext,
    entry_id: str,
    parent_id: str = "",
    before_id: str = "",
    after_id: str = "",
    position: int = 0,
):
    entry = await _load_entry(db, ctx, entry_id)
    if entry is None:
        return err_result("条目不存在", hint="请先调用 list_entries 确认条目"), None
    read_error = _read_before_edit_error(ctx, entry)
    if read_error:
        return read_error, None
    if entry.locked:
        return err_result("条目已锁定，无法移动", hint="请先解锁条目后再移动"), None
    entries = await rows(db, Entry, ctx.project_id)
    by_id = {e.id: e for e in entries}
    new_parent = entry.parent
    if entry.kind in PARENTS:
        if parent_id:
            new_parent = parent_id
        elif entry.kind in ("volume", "chapter") and entry.parent:
            new_parent = entry.parent
        if entry.kind in ("volume", "chapter") and not new_parent:
            root = next((e for e in entries if e.kind == "story"), None)
            if root is None:
                return err_result("未找到故事总纲根条目", hint="作品数据异常"), None
            new_parent = root.id
        if new_parent == entry.id or new_parent in {
            item.id for item in tree(entries, entry.id)
        }:
            return err_result("不能移动到自身或下级条目之下", hint="请选择其他父条目"), None
        parent = by_id.get(new_parent)
        if parent is None or parent.deleted:
            return err_result("父条目不存在", hint="请先调用 list_entries 确认条目"), None
        if parent.kind not in PARENTS[entry.kind]:
            return (
                err_result(
                    "不允许的大纲层级",
                    hint="volume 挂在 story 下，chapter 挂在 story/volume/branch 下，branch 挂在 chapter 下",
                ),
                None,
            )
    elif parent_id:
        return err_result("资料条目无需父节点", hint="请将 parent_id 留空"), None
    siblings, sibling_error = _move_target_siblings(entries, entry, new_parent)
    if sibling_error:
        return sibling_error, None
    if before_id and after_id:
        return err_result("before_id 与 after_id 不能同时提供", hint="请二选一"), None
    if before_id:
        idx = next((i for i, e in enumerate(siblings) if e.id == before_id), -1)
        if idx < 0:
            return err_result("before_id 不在目标同级条目中", hint="请先确认同级条目"), None
        insert_at = idx
    elif after_id:
        idx = next((i for i, e in enumerate(siblings) if e.id == after_id), -1)
        if idx < 0:
            return err_result("after_id 不在目标同级条目中", hint="请先确认同级条目"), None
        insert_at = idx + 1
    else:
        try:
            pos_value = int(position or 0)
        except (TypeError, ValueError):
            return err_result("position 必须为正整数", hint="请传入 1 起始的位置序号"), None
        if pos_value > 0:
            insert_at = max(0, min(pos_value - 1, len(siblings)))
        else:
            insert_at = len(siblings)
    old_chapters = [c.id for c in tree(entries) if c.kind == "chapter"]
    ordered = list(siblings)
    ordered.insert(insert_at, entry)
    return None, {
        "entry": entry,
        "entries": entries,
        "by_id": by_id,
        "new_parent": new_parent,
        "insert_at": insert_at,
        "ordered": ordered,
        "old_chapters": old_chapters,
    }


async def move_entry(
    db,
    ctx: ToolContext,
    entry_id: str,
    parent_id: str = "",
    before_id: str = "",
    after_id: str = "",
    position: int = 0,
    reason: str = "",
) -> dict:
    error, info = await _prepare_move(
        db, ctx, entry_id, parent_id, before_id, after_id, position
    )
    if error:
        return error
    entry = info["entry"]
    entries = info["entries"]
    by_id = info["by_id"]
    new_parent = info["new_parent"]
    ordered = info["ordered"]
    old_chapters = info["old_chapters"]
    fingerprint_before = entry.fingerprint
    await ensure_entry_snapshot(db, ctx, entry, existed=True, label=reason)
    for index, item in enumerate(ordered):
        if item.id != entry.id and item.position != index:
            await ensure_entry_snapshot(
                db, ctx, item, existed=True, label=reason
            )
    for index, item in enumerate(ordered):
        if item.position != index:
            item.position = index
            refresh_derived(item)
    if entry.parent != new_parent:
        entry.parent = new_parent
        refresh_derived(entry)
    new_chapters = [c.id for c in tree(entries) if c.kind == "chapter"]
    before_map = {e.id: e for e in entries}
    affected = set()
    for a, b in zip(old_chapters, new_chapters):
        if a != b and a in before_map and before_map[a].kind == "chapter":
            affected.update(
                c.id
                for c in downstream_chapters(
                    entries, before_map[a], include_self=True
                )
            )
    if len(old_chapters) != len(new_chapters):
        affected.update(set(new_chapters) - set(old_chapters))
    for item in affected:
        target = by_id.get(item)
        if target is not None and target.kind == "chapter":
            target.stale = bool(target.body)
    if affected:
        await invalidate(db, ctx.project_id, affected, timeline_ids=set())
    await db.flush()
    preserve_read_after_write(
        ctx,
        entry.id,
        fingerprint_before,
        entry.fingerprint,
        set_meta=True,
        create=True,
    )
    _record_updated(ctx, entry)
    return ok_result(
        {
            "entry_id": entry.id,
            "title": entry.title,
            "parent": entry.parent,
            "position": entry.position,
            "reason": reason,
        },
        summary=f"已移动「{entry.title}」到第 {entry.position + 1} 位",
    )


async def move_entry_preview(
    db,
    ctx: ToolContext,
    entry_id: str,
    parent_id: str = "",
    before_id: str = "",
    after_id: str = "",
    position: int = 0,
    reason: str = "",
) -> dict:
    error, info = await _prepare_move(
        db, ctx, entry_id, parent_id, before_id, after_id, position
    )
    if error:
        return error
    entry = info["entry"]
    by_id = info["by_id"]
    new_parent = info["new_parent"]

    def parent_label(pid):
        if not pid:
            return "（无）"
        parent = by_id.get(pid)
        return f"{parent.title}（{pid}）" if parent is not None else pid

    new_position = info["insert_at"] + 1
    preview = {
        "entry_id": entry.id,
        "title": entry.title,
        "parent_id": new_parent,
        "before_id": before_id,
        "after_id": after_id,
        "position": new_position,
        "before": f"父条目：{parent_label(entry.parent)} · 位置：{entry.position + 1}",
        "after": f"父条目：{parent_label(new_parent)} · 位置：{new_position}",
        "summary": reason or "移动条目顺序",
    }
    return ok_result(preview, summary=preview["summary"])


async def _validate_branch(
    db, ctx: ToolContext, fork_chapter_id, chapter_id, title, chapter_title
):
    fork_id = (fork_chapter_id or chapter_id or "").strip()
    fork = await _load_entry(db, ctx, fork_id)
    if fork is None:
        return (
            err_result("分支起点章节不存在", hint="请先调用 list_entries 确认章节 ID"),
            None,
        )
    if fork.kind != "chapter":
        return err_result("只能在章节后创建分支", hint="请选择 chapter 类型条目"), None
    title = (title or "").strip()
    chapter_title = (chapter_title or "").strip()
    if not title or not chapter_title:
        return err_result("分支名与分支章节标题不能为空", hint="请提供标题"), None
    project = await db.get(Project, ctx.project_id)
    if project is not None and is_short(project):
        return (
            err_result(
                "短篇模式全篇只有一章",
                hint="短篇作品只有唯一章节，无法创建分支",
            ),
            None,
        )
    return None, {
        "fork": fork,
        "fork_id": fork_id,
        "title": title,
        "chapter_title": chapter_title,
    }


async def create_branch(
    db,
    ctx: ToolContext,
    fork_chapter_id: str = "",
    chapter_id: str = "",
    title: str = "分支",
    chapter_title: str = "分支章节",
    content: str = "",
    body: str = "",
    copy_source: bool = False,
    reason: str = "",
) -> dict:
    error, info = await _validate_branch(
        db, ctx, fork_chapter_id, chapter_id, title, chapter_title
    )
    if error:
        return error
    fork = info["fork"]
    fork_id = info["fork_id"]
    title = info["title"]
    chapter_title = info["chapter_title"]
    try:
        result = await library_create_branch(
            db,
            ctx.project_id,
            fork_id,
            NewBranch(
                title=title,
                chapter_title=chapter_title,
                content=content or "",
                body="" if copy_source else (body or ""),
                copy_source=bool(copy_source),
            ),
        )
    except HTTPException as exc:
        return err_result(
            str(exc.detail),
            hint="创建分支被拒绝，请检查起点章节",
            data={"status_code": exc.status_code},
        )
    branch = result["branch"]
    chapter = result["chapter"]
    await ensure_entry_snapshot(
        db, ctx, None, entry_id=branch.id, existed=False, label=reason
    )
    await ensure_entry_snapshot(
        db, ctx, None, entry_id=chapter.id, existed=False, label=reason
    )
    for item in (branch, chapter):
        record_read(ctx, item.id, item.fingerprint, meta=True)
        record_read(
            ctx,
            item.id,
            item.fingerprint,
            field="body",
            total_lines=len(item.body.split("\n")) if item.body else 0,
            full=True,
        )
        record_read(
            ctx,
            item.id,
            item.fingerprint,
            field="content",
            total_lines=len(item.content.split("\n")) if item.content else 0,
            full=True,
        )
    _record_updated(ctx, branch)
    _record_updated(ctx, chapter)
    data = {
        "branch_id": branch.id,
        "branch_title": branch.title,
        "fork_chapter_id": fork.id,
        "fork_chapter_title": fork.title,
        "chapter_id": chapter.id,
        "chapter_title": chapter.title,
        "entry_id": chapter.id,
        "rev": chapter.rev,
        "reason": reason,
    }
    return ok_result(
        data,
        summary=f"已在「{fork.title}」后创建分支「{branch.title}」及章节「{chapter.title}」",
    )


async def create_branch_preview(
    db,
    ctx: ToolContext,
    fork_chapter_id: str = "",
    chapter_id: str = "",
    title: str = "分支",
    chapter_title: str = "分支章节",
    content: str = "",
    body: str = "",
    copy_source: bool = False,
    reason: str = "",
) -> dict:
    error, info = await _validate_branch(
        db, ctx, fork_chapter_id, chapter_id, title, chapter_title
    )
    if error:
        return error
    fork = info["fork"]
    title = info["title"]
    chapter_title = info["chapter_title"]
    source_note = "复制起点章纲与正文" if copy_source else "新建空白分支章节"
    preview = {
        "entry_id": fork.id,
        "chapter_id": fork.id,
        "title": title,
        "fork_chapter_id": fork.id,
        "chapter_title": chapter_title,
        "content": content or (fork.content if copy_source else ""),
        "body": "" if copy_source else (body or ""),
        "before": "",
        "after": f"分支「{title}」\n章节「{chapter_title}」\n{source_note}",
        "summary": reason or f"在「{fork.title}」后创建分支「{title}」",
    }
    return ok_result(preview, summary=preview["summary"])


SPECS = [
    ToolSpec(
        name="update_project",
        permission="write",
        description=(
            "修改作品信息：书名 title 与作品资料 info（创意/类型/主题/目标读者/视角/"
            "基调/预计总字数/章节数量/单章字数/创作限制/默认风格等）。"
            "只更新传入字段，保留其余信息；不能修改模型路由配置。"
        ),
        parameters={
            "type": "object",
            "properties": {
                "title": {"type": "string", "description": "新的书名（可选）"},
                "info": {
                    "type": "object",
                    "description": "要合并的作品信息字段对象（可选）",
                },
                **{
                    key: {
                        "type": "integer" if key in NUMERIC_INFO_FIELDS else "string",
                        "description": f"快捷设置作品信息 {key}",
                    }
                    for key in INFO_FIELDS
                },
                "reason": {"type": "string", "description": "修改原因说明"},
            },
            "required": [],
        },
        handler=update_project,
        preview_handler=update_project_preview,
    ),
    ToolSpec(
        name="update_entry",
        permission="write",
        description=(
            "修改条目标题（如修改章节名）、结构化 meta 字段（如人物关系 from/to、"
            "伏笔状态、人物细节）或锁定状态。修改前必须先 read_entry；不用于正文/内容文本"
            "（文本请用 edit_entry_text / write_entry）。"
        ),
        parameters={
            "type": "object",
            "properties": {
                "entry_id": {"type": "string", "description": "条目 ID"},
                "title": {"type": "string", "description": "新的条目标题，如章节名"},
                "meta": {
                    "type": "object",
                    "description": "合并写入 meta 的字段；字段值设为 null 表示删除该键",
                },
                "meta_remove": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "要移除的 meta 键名列表",
                },
                "locked": {"type": "boolean", "description": "锁定或解锁条目"},
                "reason": {"type": "string", "description": "修改原因说明"},
            },
            "required": ["entry_id"],
        },
        handler=update_entry,
        preview_handler=update_entry_preview,
    ),
    ToolSpec(
        name="delete_entry",
        permission="write",
        description=(
            "将条目及其下级条目移入回收站（软删除，不物理删除）。"
            "修改前必须先 read_entry；故事总纲与锁定条目不可删除。"
        ),
        parameters={
            "type": "object",
            "properties": {
                "entry_id": {"type": "string", "description": "条目 ID"},
                "reason": {"type": "string", "description": "删除原因说明"},
            },
            "required": ["entry_id"],
        },
        handler=delete_entry,
        preview_handler=delete_entry_preview,
    ),
    ToolSpec(
        name="restore_entry",
        permission="write",
        description="从回收站恢复已软删除的条目；需先恢复其上级条目。",
        parameters={
            "type": "object",
            "properties": {
                "entry_id": {"type": "string", "description": "已删除条目 ID"},
                "reason": {"type": "string", "description": "恢复原因说明"},
            },
            "required": ["entry_id"],
        },
        handler=restore_entry,
        preview_handler=restore_entry_preview,
    ),
    ToolSpec(
        name="move_entry",
        permission="write",
        description=(
            "移动条目到新父级或调整同级顺序（如章节移入分支、卷内章节排序）。"
            "修改前必须先 read_entry；可用 before_id/after_id 或 1 起始 position 定位。"
        ),
        parameters={
            "type": "object",
            "properties": {
                "entry_id": {"type": "string", "description": "要移动的条目 ID"},
                "parent_id": {
                    "type": "string",
                    "description": "新的父条目 ID（可选，仅大纲条目可变更父级）",
                },
                "before_id": {
                    "type": "string",
                    "description": "移动到该同级条目前面（可选）",
                },
                "after_id": {
                    "type": "string",
                    "description": "移动到该同级条目后面（可选）",
                },
                "position": {
                    "type": "integer",
                    "description": "目标同级位置（1 起始，可选）",
                },
                "reason": {"type": "string", "description": "移动原因说明"},
            },
            "required": ["entry_id"],
        },
        handler=move_entry,
        preview_handler=move_entry_preview,
    ),
    ToolSpec(
        name="create_branch",
        permission="write",
        description=(
            "在指定章节后创建剧情分支，并创建该分支的第一个章节。"
            "分支章节在上下文、时间线账本与续写中互不串线；"
            "后续可在该分支下继续用 create_entry(kind=chapter, parent_id=分支ID) 续写。"
        ),
        parameters={
            "type": "object",
            "properties": {
                "fork_chapter_id": {
                    "type": "string",
                    "description": "分支起点章节 ID",
                },
                "chapter_id": {
                    "type": "string",
                    "description": "fork_chapter_id 的别名",
                },
                "title": {"type": "string", "description": "分支名称"},
                "chapter_title": {
                    "type": "string",
                    "description": "分支第一个章节的标题",
                },
                "content": {"type": "string", "description": "分支章节章纲"},
                "body": {"type": "string", "description": "分支章节初始正文"},
                "copy_source": {
                    "type": "boolean",
                    "description": "是否复制起点章节的章纲与正文作为分支起点",
                },
                "reason": {"type": "string", "description": "创建分支原因说明"},
            },
            "required": ["fork_chapter_id", "title", "chapter_title"],
        },
        handler=create_branch,
        preview_handler=create_branch_preview,
    ),
]
