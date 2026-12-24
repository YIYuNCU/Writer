from fastapi import HTTPException
from sqlalchemy import select, text
from test_writer import ok

from app.agent.checkpoints import rewind_checkpoint
from app.agent.search import search_entries, sync_entry_fts
from app.agent.tools import DEFAULT_REGISTRY
from app.agent.types import ToolContext
from app.db import (
    AgentCheckpoint,
    ChapterTimeline,
    Entry,
    Memory,
    Session,
    Version,
    count_words,
    fields,
    refresh_derived,
    rows,
    write,
)
from app.paragraphs import has_complete_paragraph_ids


def new_book(api, title="测试作品"):
    project = ok(api.post("projects", json={"title": title}))
    entries = ok(api.get("projects/" + project["id"]))["entries"]
    root = next(e for e in entries if e["kind"] == "story")
    chapter = next(e for e in entries if e["kind"] == "chapter")
    return project["id"], root, chapter


def add_chapter(api, pid, parent, title, content=""):
    return ok(
        api.post(
            f"projects/{pid}/outline",
            json={
                "title": title,
                "kind": "chapter",
                "parent": parent,
                "content": content,
            },
        )
    )


def new_ctx(pid, session_id="s1", turn_id="t1", mode="auto", **kwargs):
    return ToolContext(
        project_id=pid,
        session_id=session_id,
        turn_id=turn_id,
        mode=mode,
        **kwargs,
    )


def run_tool(api, ctx, name, args=None, *, preview=False, tx=False):
    async def run():
        arguments = args or {}
        if tx:
            async with write() as db:
                return await DEFAULT_REGISTRY.execute(
                    db, ctx, name, arguments, preview=preview
                )
        async with Session() as db:
            return await DEFAULT_REGISTRY.execute(
                db, ctx, name, arguments, preview=preview
            )

    return api.portal.call(run)


def db_entry(api, entry_id):
    async def run():
        async with Session() as db:
            entry = await db.get(Entry, entry_id)
            return fields(entry)

    return api.portal.call(run)


def count_entries(api, pid):
    async def run():
        async with Session() as db:
            return len(await rows(db, Entry, pid, include_deleted=True))

    return api.portal.call(run)


def search(api, pid, query):
    async def run():
        async with Session() as db:
            return await search_entries(db, pid, query)

    return api.portal.call(run)


def set_protected(api, entry_id, protected):
    async def run():
        async with write() as db:
            entry = await db.get(Entry, entry_id)
            entry.meta = {"protected": list(protected)}
            refresh_derived(entry)
            await sync_entry_fts(db, entry)

    api.portal.call(run)


def latest_checkpoint(api, session_id, turn_id):
    async def run():
        async with Session() as db:
            checkpoint = await db.scalar(
                select(AgentCheckpoint)
                .where(
                    AgentCheckpoint.session_id == session_id,
                    AgentCheckpoint.turn_id == turn_id,
                )
                .order_by(AgentCheckpoint.created, text("rowid"))
                .limit(1)
            )
            return fields(checkpoint) if checkpoint else None

    return api.portal.call(run)


def chapter_versions(api, pid, entry_id):
    async def run():
        async with Session() as db:
            versions = list(
                await db.scalars(
                    select(Version)
                    .where(
                        Version.project_id == pid,
                        Version.entry_id == entry_id,
                    )
                    .order_by(Version.created, text("rowid"))
                )
            )
            return [fields(item) for item in versions]

    return api.portal.call(run)


def timeline_records(api, pid, chapter_id):
    async def run():
        async with Session() as db:
            records = list(
                await db.scalars(
                    select(ChapterTimeline)
                    .where(
                        ChapterTimeline.project_id == pid,
                        ChapterTimeline.chapter_id == chapter_id,
                    )
                    .order_by(ChapterTimeline.created, text("rowid"))
                )
            )
            return [fields(item) for item in records]

    return api.portal.call(run)


def test_read_tools(api):
    pid, root, chapter = new_book(api, "读取工具")
    body = "第一行\n第二行\n第三行"
    chapter = ok(
        api.patch(
            "chapters/" + chapter["id"],
            json={"rev": chapter["rev"], "body": body},
        )
    )
    character = ok(
        api.post(
            f"projects/{pid}/characters",
            json={"title": "林深", "kind": "character", "content": "守夜人"},
        )
    )
    ctx = new_ctx(pid)

    listed = run_tool(api, ctx, "list_entries")
    assert listed["ok"]
    by_id = {item["entry_id"]: item for item in listed["data"]["entries"]}
    assert by_id[root["id"]]["kind"] == "story"
    assert by_id[chapter["id"]]["has_body"] is True
    assert by_id[character["id"]]["title"] == "林深"
    assert by_id[character["id"]]["has_body"] is False
    assert by_id[character["id"]]["locked"] is False
    # Tree order: the root story precedes its chapter.
    ids = [item["entry_id"] for item in listed["data"]["entries"]]
    assert ids.index(root["id"]) < ids.index(chapter["id"])

    only_chars = run_tool(api, ctx, "list_entries", {"kind": "characters"})
    assert [i["entry_id"] for i in only_chars["data"]["entries"]] == [
        character["id"]
    ]

    read = run_tool(
        api, ctx, "read_entry", {"entry_id": chapter["id"], "field": "body"}
    )
    assert read["ok"]
    assert read["data"]["body"] == "1: 第一行\n2: 第二行\n3: 第三行"
    assert read["data"]["body_total_lines"] == 3
    assert read["data"]["truncated"] is False
    row = db_entry(api, chapter["id"])
    assert ctx.read_tracker[chapter["id"]] == row["fingerprint"]

    read_all = run_tool(api, ctx, "read_entry", {"entry_id": chapter["id"]})
    assert read_all["ok"]
    assert "body" in read_all["data"] and "content" in read_all["data"]

    partial = run_tool(
        api,
        ctx,
        "read_entry",
        {
            "entry_id": chapter["id"],
            "field": "body",
            "start_line": 2,
            "end_line": 2,
        },
    )
    assert partial["data"]["body"] == "2: 第二行"
    assert partial["data"]["truncated"] is True

    long_body = "\n".join(f"第{i}段" for i in range(1, 211))
    chapter = ok(
        api.patch(
            "chapters/" + chapter["id"],
            json={"rev": chapter["rev"], "body": long_body},
        )
    )
    clipped = run_tool(
        api, ctx, "read_entry", {"entry_id": chapter["id"], "field": "body"}
    )
    assert clipped["ok"]
    assert clipped["data"]["body_total_lines"] == 210
    assert clipped["data"]["body_truncated"] is True
    assert clipped["data"]["truncated"] is True
    shown_lines = clipped["data"]["body"].split("\n")
    assert len(shown_lines) == 200
    assert shown_lines[-1] == "200: 第200段"

    found = run_tool(api, ctx, "search_book", {"query": "守夜人"})
    assert found["ok"]
    assert any(
        item["entry_id"] == character["id"]
        for item in found["data"]["results"]
    )

    async def seed_memory():
        async with write() as db:
            current = await db.get(Entry, chapter["id"])
            db.add(
                Memory(
                    project_id=pid,
                    draft_id="",
                    target=chapter["id"],
                    rev=current.rev,
                    details={"summary": "节奏偏慢"},
                    issues=[
                        {"type": "pacing", "detail": "拖沓"},
                        {
                            "type": "other",
                            "detail": "已解决",
                            "resolved": True,
                        },
                    ],
                    status="pending",
                    fingerprint=current.fingerprint,
                )
            )

    api.portal.call(seed_memory)
    reviews = run_tool(api, ctx, "read_reviews", {"entry_id": chapter["id"]})
    assert reviews["ok"]
    assert reviews["data"]["found"] is True
    assert reviews["data"]["summary"] == "节奏偏慢"
    assert reviews["data"]["unresolved_count"] == 1
    assert len(reviews["data"]["unresolved_issues"]) == 1
    none = run_tool(api, ctx, "read_reviews", {"entry_id": character["id"]})
    assert none["ok"] and none["data"]["found"] is False

    updated = run_tool(
        api,
        ctx,
        "update_timeline",
        {
            "chapter_id": chapter["id"],
            "events": [
                {
                    "time": "清晨",
                    "event": "林深入城",
                    "characters": "林深",
                }
            ],
        },
        tx=True,
    )
    assert updated["ok"]
    ledger = run_tool(api, ctx, "read_timeline")
    assert ledger["ok"]
    assert ledger["data"]["total_chapters"] == 1
    assert ledger["data"]["chapters"][0]["events"][0]["event"] == "林深入城"
    assert ledger["data"]["chapters"][0]["events"][0]["event"] == "林深入城"
    out_of_range = run_tool(
        api, ctx, "read_timeline", {"start_chapter": 2, "end_chapter": 3}
    )
    assert out_of_range["data"]["chapters"] == []


def test_edit_entry_text_guards(api):
    pid, root, chapter = new_book(api, "编辑护栏")
    original = (
        "第一段原文。\n"
        "第二段重复的词语重复的词语重复的词语。\n"
        "第三段保持不动。"
    )
    chapter = ok(
        api.patch(
            "chapters/" + chapter["id"],
            json={"rev": chapter["rev"], "body": original},
        )
    )
    cid = chapter["id"]
    ctx = new_ctx(pid, turn_id="turn-edit")

    # 1) Read-before-edit.
    blocked = run_tool(
        api,
        ctx,
        "edit_entry_text",
        {
            "entry_id": cid,
            "field": "body",
            "old_text": "第一段原文",
            "new_text": "第一段新文",
        },
        tx=True,
    )
    assert not blocked["ok"]
    assert "未读取" in blocked["error"]

    # 2) External change after read invalidates the fingerprint.
    read = run_tool(api, ctx, "read_entry", {"entry_id": cid, "field": "body"})
    assert read["ok"]
    chapter = ok(
        api.patch(
            "chapters/" + cid,
            json={
                "rev": chapter["rev"],
                "body": (
                    "第一段外部修改。\n"
                    "第二段重复的词语重复的词语重复的词语。\n"
                    "第三段保持不动。"
                ),
            },
        )
    )
    stale = run_tool(
        api,
        ctx,
        "edit_entry_text",
        {
            "entry_id": cid,
            "field": "body",
            "old_text": "第一段外部修改",
            "new_text": "第一段定稿",
        },
        tx=True,
    )
    assert not stale["ok"]
    assert "未读取或已变更" in stale["error"]

    # 3) Locked entries reject edits.
    run_tool(api, ctx, "read_entry", {"entry_id": cid, "field": "body"})
    chapter = ok(
        api.patch(
            "chapters/" + cid,
            json={"rev": chapter["rev"], "locked": True},
        )
    )
    locked = run_tool(
        api,
        ctx,
        "edit_entry_text",
        {
            "entry_id": cid,
            "field": "body",
            "old_text": "第一段外部修改",
            "new_text": "第一段定稿",
        },
        tx=True,
    )
    assert not locked["ok"]
    assert "锁定" in locked["error"]
    chapter = ok(
        api.patch(
            "chapters/" + cid,
            json={"rev": chapter["rev"], "locked": False},
        )
    )

    # Field validation.
    wrong_field = run_tool(
        api,
        ctx,
        "edit_entry_text",
        {
            "entry_id": cid,
            "field": "title",
            "old_text": "第一段外部修改",
            "new_text": "x",
        },
        tx=True,
    )
    assert not wrong_field["ok"]

    # 4) Zero matches and ambiguous matches.
    run_tool(api, ctx, "read_entry", {"entry_id": cid, "field": "body"})
    missing = run_tool(
        api,
        ctx,
        "edit_entry_text",
        {
            "entry_id": cid,
            "field": "body",
            "old_text": "根本不存在的句子",
            "new_text": "新句",
        },
        tx=True,
    )
    assert not missing["ok"]
    assert "未找到" in missing["error"]

    ambiguous = run_tool(
        api,
        ctx,
        "edit_entry_text",
        {
            "entry_id": cid,
            "field": "body",
            "old_text": "重复的词语",
            "new_text": "唯一词",
        },
        tx=True,
    )
    assert not ambiguous["ok"]
    assert "3" in ambiguous["error"]

    preview = run_tool(
        api,
        ctx,
        "edit_entry_text",
        {
            "entry_id": cid,
            "field": "body",
            "old_text": "重复的词语",
            "new_text": "唯一词",
            "replace_all": True,
        },
        preview=True,
    )
    assert preview["ok"]
    assert preview["data"]["before"].count("重复的词语") == 3
    assert preview["data"]["after"].count("唯一词") == 3
    assert db_entry(api, cid)["body"] == original.replace(
        "第一段原文", "第一段外部修改"
    )

    replaced_all = run_tool(
        api,
        ctx,
        "edit_entry_text",
        {
            "entry_id": cid,
            "field": "body",
            "old_text": "重复的词语",
            "new_text": "唯一词",
            "replace_all": True,
        },
        tx=True,
    )
    assert replaced_all["ok"]
    assert replaced_all["data"]["replacements"] == 3
    row = db_entry(api, cid)
    assert row["body"].count("重复的词语") == 0
    assert row["body"].count("唯一词") == 3
    assert has_complete_paragraph_ids(row["rich"], row["body"])
    assert row["word_count"] == count_words(row["body"])

    # 5) Protected source paragraphs cannot be altered or dropped.
    protected_chapter = add_chapter(api, pid, root["id"], "原稿章节")
    protected_chapter = ok(
        api.patch(
            "chapters/" + protected_chapter["id"],
            json={
                "rev": protected_chapter["rev"],
                "body": "原稿第一段\n作者新增段\n原稿第三段",
            },
        )
    )
    pcid = protected_chapter["id"]
    set_protected(api, pcid, ["原稿第一段", "原稿第三段"])
    read_protected = run_tool(
        api, ctx, "read_entry", {"entry_id": pcid, "field": "body"}
    )
    assert read_protected["ok"]
    violation = run_tool(
        api,
        ctx,
        "edit_entry_text",
        {
            "entry_id": pcid,
            "field": "body",
            "old_text": "原稿第一段",
            "new_text": "改写后的第一段",
        },
        tx=True,
    )
    assert not violation["ok"]
    assert "原稿" in violation["error"] or "锁定" in violation["error"]
    assert db_entry(api, pcid)["body"] == "原稿第一段\n作者新增段\n原稿第三段"

    keep_protected = run_tool(
        api,
        ctx,
        "edit_entry_text",
        {
            "entry_id": pcid,
            "field": "body",
            "old_text": "作者新增段",
            "new_text": "作者新增段\n补写一段",
            "reason": "增补过渡",
        },
        tx=True,
    )
    assert keep_protected["ok"]
    assert (
        db_entry(api, pcid)["body"]
        == "原稿第一段\n作者新增段\n补写一段\n原稿第三段"
    )

    # 6) Normal unique replacement keeps rich/word_count/FTS in sync.
    read_again = run_tool(
        api, ctx, "read_entry", {"entry_id": cid, "field": "body"}
    )
    assert read_again["ok"]
    final = run_tool(
        api,
        ctx,
        "edit_entry_text",
        {
            "entry_id": cid,
            "field": "body",
            "old_text": "第一段外部修改",
            "new_text": "第一段最终定稿",
            "reason": "润色开头",
        },
        tx=True,
    )
    assert final["ok"]
    assert final["data"]["line_start"] == 1
    assert final["data"]["line_end"] == 1
    row = db_entry(api, cid)
    assert row["body"].startswith("第一段最终定稿。")
    assert has_complete_paragraph_ids(row["rich"], row["body"])
    assert row["word_count"] == count_words(row["body"])
    assert ctx.read_tracker[cid] == row["fingerprint"]
    assert any(
        item["entry_id"] == cid for item in ctx.updated_entries
    )
    assert any(hit["entry_id"] == cid for hit in search(api, pid, "最终定稿"))
    assert all(
        hit["entry_id"] != cid for hit in search(api, pid, "外部修改")
    )


def test_write_create_timeline_and_previews(api):
    pid, root, chapter = new_book(api, "写入预览")
    cid = chapter["id"]
    ctx = new_ctx(pid, turn_id="turn-write")
    before_count = count_entries(api, pid)

    preview_write = run_tool(
        api,
        ctx,
        "write_entry",
        {
            "entry_id": cid,
            "field": "body",
            "mode": "replace",
            "text": "第一章正文\n第二段内容",
        },
        preview=True,
    )
    assert preview_write["ok"]
    assert preview_write["data"]["before"] == ""
    assert preview_write["data"]["after"] == "第一章正文\n第二段内容"
    row = db_entry(api, cid)
    assert row["body"] == "" and row["rev"] == chapter["rev"]

    # Blank chapter drafting may skip read-before-edit.
    written = run_tool(
        api,
        ctx,
        "write_entry",
        {
            "entry_id": cid,
            "field": "body",
            "mode": "replace",
            "text": "第一章正文\n第二段内容",
        },
        tx=True,
    )
    assert written["ok"]
    row = db_entry(api, cid)
    assert row["body"] == "第一章正文\n第二段内容"
    assert has_complete_paragraph_ids(row["rich"], row["body"])
    assert row["word_count"] == count_words(row["body"])
    assert ctx.read_tracker[cid] == row["fingerprint"]

    # Non-empty replace requires a fresh read.
    fresh = new_ctx(pid, turn_id="turn-write-2")
    unread_replace = run_tool(
        api,
        fresh,
        "write_entry",
        {
            "entry_id": cid,
            "field": "body",
            "mode": "replace",
            "text": "直接覆盖",
        },
        tx=True,
    )
    assert not unread_replace["ok"]
    preview_unread = run_tool(
        api,
        fresh,
        "write_entry",
        {
            "entry_id": cid,
            "field": "body",
            "mode": "replace",
            "text": "直接覆盖",
        },
        preview=True,
    )
    assert not preview_unread["ok"]

    # Appending works without read and preview leaves DB untouched.
    preview_append = run_tool(
        api,
        fresh,
        "write_entry",
        {
            "entry_id": cid,
            "field": "body",
            "mode": "append",
            "text": "第三段追加",
        },
        preview=True,
    )
    assert preview_append["ok"]
    assert preview_append["data"]["after"] == "第一章正文\n第二段内容\n第三段追加"
    assert db_entry(api, cid)["body"] == "第一章正文\n第二段内容"
    appended = run_tool(
        api,
        fresh,
        "write_entry",
        {
            "entry_id": cid,
            "field": "body",
            "mode": "append",
            "text": "第三段追加",
        },
        tx=True,
    )
    assert appended["ok"]
    assert db_entry(api, cid)["body"] == "第一章正文\n第二段内容\n第三段追加"

    # create_entry previews never mutate the workspace.
    preview_create = run_tool(
        api,
        fresh,
        "create_entry",
        {"kind": "character", "title": "苏青禾", "content": "师父"},
        preview=True,
    )
    assert preview_create["ok"]
    assert preview_create["data"]["title"] == "苏青禾"
    assert count_entries(api, pid) == before_count

    invalid_kind = run_tool(
        api,
        fresh,
        "create_entry",
        {"kind": "story", "title": "非法根"},
        tx=True,
    )
    assert not invalid_kind["ok"]
    assert count_entries(api, pid) == before_count

    invalid_parent = run_tool(
        api,
        fresh,
        "create_entry",
        {"kind": "scene", "title": "错挂场景", "parent_id": root["id"]},
        tx=True,
    )
    assert not invalid_parent["ok"]
    assert count_entries(api, pid) == before_count

    volume = run_tool(
        api,
        fresh,
        "create_entry",
        {"kind": "volume", "title": "第一卷"},
        tx=True,
    )
    assert volume["ok"]
    assert volume["data"]["parent"] == root["id"]

    new_chapter = run_tool(
        api,
        fresh,
        "create_entry",
        {
            "kind": "chapter",
            "title": "第二章",
            "body": "第二章正文\n第二段冲突",
        },
        tx=True,
    )
    assert new_chapter["ok"]
    new_cid = new_chapter["data"]["entry_id"]
    assert new_chapter["data"]["parent"] == root["id"]
    row = db_entry(api, new_cid)
    assert row["body"] == "第二章正文\n第二段冲突"
    assert has_complete_paragraph_ids(row["rich"], row["body"])
    assert row["word_count"] == count_words(row["body"])
    assert fresh.read_tracker[new_cid] == row["fingerprint"]
    assert any(item["entry_id"] == new_cid for item in fresh.updated_entries)
    assert any(hit["entry_id"] == new_cid for hit in search(api, pid, "第二段冲突"))

    character = run_tool(
        api,
        fresh,
        "create_entry",
        {"kind": "character", "title": "苏青禾", "content": "师父"},
        tx=True,
    )
    assert character["ok"]

    # Timeline previews and actual update.
    read_tl = run_tool(api, fresh, "read_timeline", {"chapter_id": cid})
    assert read_tl["ok"]
    events_a = [
        {"time": "清晨", "event": "主角出发"},
        {"time": "傍晚", "event": "抵达古镇"},
    ]
    preview_tl = run_tool(
        api,
        fresh,
        "update_timeline",
        {"chapter_id": cid, "events": events_a},
        preview=True,
    )
    assert preview_tl["ok"]
    assert preview_tl["data"]["before"] == ""
    assert "主角出发" in preview_tl["data"]["after"]
    assert "抵达古镇" in preview_tl["data"]["after"]
    assert timeline_records(api, pid, cid) == []

    saved_tl = run_tool(
        api,
        fresh,
        "update_timeline",
        {"chapter_id": cid, "events": events_a},
        tx=True,
    )
    assert saved_tl["ok"]
    assert saved_tl["data"]["status"] == "confirmed"
    assert saved_tl["data"]["count"] == 2
    records = timeline_records(api, pid, cid)
    assert len(records) == 1
    assert records[0]["status"] == "confirmed"
    assert [e["event"] for e in records[0]["events"]] == [
        "主角出发",
        "抵达古镇",
    ]

    events_b = [{"time": "夜晚", "event": "新的计划"}]
    preview_tl_2 = run_tool(
        api,
        fresh,
        "update_timeline",
        {"chapter_id": cid, "events": events_b},
        preview=True,
    )
    assert preview_tl_2["ok"]
    assert "主角出发" in preview_tl_2["data"]["before"]
    assert "新的计划" in preview_tl_2["data"]["after"]
    assert [e["event"] for e in timeline_records(api, pid, cid)[0]["events"]] == [
        "主角出发",
        "抵达古镇",
    ]

    saved_tl_2 = run_tool(
        api,
        fresh,
        "update_timeline",
        {"chapter_id": cid, "events": events_b},
        tx=True,
    )
    assert saved_tl_2["ok"]
    records = timeline_records(api, pid, cid)
    assert len(records) == 1
    assert [e["event"] for e in records[0]["events"]] == ["新的计划"]

    not_chapter = run_tool(
        api,
        fresh,
        "update_timeline",
        {
            "chapter_id": character["data"]["entry_id"],
            "events": events_a,
        },
        tx=True,
    )
    assert not not_chapter["ok"]
    assert "章节" in not_chapter["error"]

    locked_chapter = ok(
        api.patch(
            "chapters/" + cid,
            json={
                "rev": db_entry(api, cid)["rev"],
                "locked": True,
            },
        )
    )
    assert locked_chapter["locked"] is True
    locked_tl = run_tool(
        api,
        fresh,
        "update_timeline",
        {"chapter_id": cid, "events": events_a},
        tx=True,
    )
    assert not locked_tl["ok"]
    assert "锁定" in locked_tl["error"]


def test_lint_and_audit_and_meta_tools(api):
    pid, _root, chapter = new_book(api, "文本检查")
    long_line = "长" * 405
    short_lines = [f"短段{i}。" for i in range(1, 7)]
    repeat_line = (
        "战斗开始" + "幽光闪烁" * 6 + "然后众人继续前进迎接新的挑战"
    )
    ai_line_1 = "他嘴角勾起一抹冷笑，深吸一口气，心中暗道竟然如此。"
    ai_line_2 = "她嘴角勾起一抹笑意，空气仿佛凝固。"
    protected_line = "原稿必须保留的段落"
    body = "\n".join(
        [long_line, *short_lines, repeat_line, ai_line_1, ai_line_2, protected_line]
    )
    chapter = ok(
        api.patch(
            "chapters/" + chapter["id"],
            json={"rev": chapter["rev"], "body": body},
        )
    )
    cid = chapter["id"]
    set_protected(api, cid, [protected_line])
    ctx = new_ctx(pid)

    result = run_tool(api, ctx, "lint_chapter", {"entry_id": cid})
    assert result["ok"]
    data = result["data"]
    assert data["long_paragraphs"] == [{"line": 1, "length": 405}]
    runs = data["short_paragraph_runs"]
    assert runs and runs[0]["start"] == 2 and runs[0]["end"] == 7
    assert runs[0]["count"] == 6
    tells = {hit["phrase"]: hit for hit in data["ai_tells"]}
    assert tells["嘴角勾起一抹"]["count"] == 2
    assert tells["嘴角勾起一抹"]["lines"] == [9, 10]
    assert tells["深吸一口气"]["count"] == 1
    assert tells["空气仿佛凝固"]["lines"] == [10]
    assert tells["竟然如此"]["lines"] == [9]
    assert any(
        item["phrase"] == "幽光闪烁" and item["count"] == 6
        for item in data["repeated_phrases"]
    )
    assert data["protected_ok"] is True
    assert data["protected_missing"] == []
    assert data["has_timeline"] is False
    assert data["word_count"] == count_words(body)

    run_tool(api, ctx, "read_timeline", {"chapter_id": cid})
    run_tool(
        api,
        ctx,
        "update_timeline",
        {"chapter_id": cid, "events": [{"time": "夜", "event": "秘密揭晓"}]},
        tx=True,
    )
    has_tl = run_tool(api, ctx, "lint_chapter", {"entry_id": cid})
    assert has_tl["data"]["has_timeline"] is True

    set_protected(api, cid, ["不存在的段落"])
    missing_protected = run_tool(api, ctx, "lint_chapter", {"entry_id": cid})
    assert missing_protected["data"]["protected_ok"] is False
    assert missing_protected["data"]["protected_missing"] == ["不存在的段落"]

    degraded = run_tool(
        api,
        ctx,
        "run_consistency_audit",
        {"entry_id": cid, "focus": "节奏"},
    )
    assert degraded["ok"]
    assert degraded["data"]["degraded"] is True
    assert degraded["data"]["lint"]["entry_id"] == cid

    calls = []

    async def fake_audit(tool_ctx, entry_id, focus):
        calls.append((entry_id, focus))
        return "一致性问题：无"

    injected = new_ctx(pid, audit_runner=fake_audit)
    audited = run_tool(
        api,
        injected,
        "run_consistency_audit",
        {"entry_id": cid, "focus": "人物"},
    )
    assert audited["ok"]
    assert audited["data"]["result"] == "一致性问题：无"
    assert calls == [(cid, "人物")]

    no_runner = run_tool(
        api,
        ctx,
        "spawn_subagent",
        {"role": "researcher", "task": "查资料"},
    )
    assert not no_runner["ok"]
    assert "未挂载" in no_runner["error"]

    bad_role = run_tool(
        api,
        ctx,
        "spawn_subagent",
        {"role": "writer", "task": "查资料"},
    )
    assert not bad_role["ok"]

    sub_calls = []

    async def fake_subagent(tool_ctx, role, task, steps):
        sub_calls.append((role, task, steps))
        return "资料汇总：古城位于群山之中"

    with_runner = new_ctx(pid, subagent_runner=fake_subagent)
    spawned = run_tool(
        api,
        with_runner,
        "spawn_subagent",
        {"role": "researcher", "task": "查古城资料", "max_steps": 99},
    )
    assert spawned["ok"]
    assert spawned["data"]["max_steps"] == 8
    assert spawned["data"]["result"] == "资料汇总：古城位于群山之中"
    assert sub_calls == [("researcher", "查古城资料", 8)]

    plan = run_tool(
        api,
        ctx,
        "submit_plan",
        {
            "summary": "修订第一章",
            "steps": ["检查动机", "补写冲突"],
            "target_entry_ids": [cid],
        },
    )
    assert plan["ok"]
    assert plan["data"]["summary"] == "修订第一章"
    assert plan["data"]["steps"] == ["检查动机", "补写冲突"]
    assert plan["data"]["target_entry_ids"] == [cid]
    empty_plan = run_tool(
        api, ctx, "submit_plan", {"summary": "", "steps": ["x"]}
    )
    assert not empty_plan["ok"]
    no_steps = run_tool(
        api, ctx, "submit_plan", {"summary": "计划", "steps": []}
    )
    assert not no_steps["ok"]

    # Registry schema export splits tools by permission.
    read_names = {s["function"]["name"] for s in DEFAULT_REGISTRY.schemas(permission="read")}
    write_names = {s["function"]["name"] for s in DEFAULT_REGISTRY.schemas(permission="write")}
    plan_names = {s["function"]["name"] for s in DEFAULT_REGISTRY.schemas(permission="plan")}
    assert len(read_names) == 11
    assert write_names == {
        "edit_entry_text",
        "write_entry",
        "create_entry",
        "update_timeline",
        "update_event_line",
        "update_project",
        "update_entry",
        "delete_entry",
        "restore_entry",
        "move_entry",
        "create_branch",
    }
    assert plan_names == {"submit_plan"}
    allowed = DEFAULT_REGISTRY.schemas(allowed={"list_entries", "submit_plan"})
    assert [s["function"]["name"] for s in allowed] == [
        "list_entries",
        "submit_plan",
    ]
    for schema in DEFAULT_REGISTRY.schemas():
        assert "anyOf" not in str(schema["function"]["parameters"])
        assert "oneOf" not in str(schema["function"]["parameters"])


def test_atomic_rewind(api):
    pid, _root, chapter = new_book(api, "回滚测试")
    cid = chapter["id"]
    original = "原始第一段\n原始第二段"
    chapter = ok(
        api.patch(
            "chapters/" + cid,
            json={"rev": chapter["rev"], "body": original},
        )
    )
    initial_events = [
        {"time": "辰时", "event": "初始事件", "location": "城门"}
    ]
    ok(
        api.put(
            f"projects/{pid}/timeline/{cid}",
            json={"events": initial_events},
        )
    )
    ctx = new_ctx(pid, session_id="session-rewind", turn_id="turn-rewind")

    read = run_tool(api, ctx, "read_entry", {"entry_id": cid, "field": "body"})
    assert read["ok"]

    first = run_tool(
        api,
        ctx,
        "edit_entry_text",
        {
            "entry_id": cid,
            "field": "body",
            "old_text": "原始第一段",
            "new_text": "改一",
        },
        tx=True,
    )
    assert first["ok"]
    second = run_tool(
        api,
        ctx,
        "edit_entry_text",
        {
            "entry_id": cid,
            "field": "body",
            "old_text": "原始第二段",
            "new_text": "改二",
        },
        tx=True,
    )
    assert second["ok"]

    created = run_tool(
        api,
        ctx,
        "create_entry",
        {"kind": "character", "title": "新角色", "content": "临时资料"},
        tx=True,
    )
    assert created["ok"]
    character_id = created["data"]["entry_id"]

    timeline_update = run_tool(
        api,
        ctx,
        "update_timeline",
        {
            "chapter_id": cid,
            "events": [{"time": "午时", "event": "修改后事件"}],
        },
        tx=True,
    )
    assert timeline_update["ok"]

    # Confirm all mutations happened before rewind.
    assert db_entry(api, cid)["body"] == "改一\n改二"
    assert db_entry(api, character_id)["deleted"] is False
    ledger = ok(api.get(f"projects/{pid}/timeline"))["chapters"]
    assert ledger[0]["events"][0]["event"] == "修改后事件"

    checkpoint = latest_checkpoint(api, "session-rewind", "turn-rewind")
    assert checkpoint is not None
    snapshot_ids = {item["entry_id"] for item in checkpoint["snapshots"]}
    assert snapshot_ids == {cid, character_id}
    chapter_snap = next(
        item for item in checkpoint["snapshots"] if item["entry_id"] == cid
    )
    assert chapter_snap["before"]["body"] == original
    assert any(
        item["chapter_id"] == cid for item in checkpoint["timeline_snapshots"]
    )
    assert checkpoint["restored"] is False

    versions_before = chapter_versions(api, pid, cid)

    async def do_rewind():
        async with write() as db:
            return await rewind_checkpoint(db, checkpoint["id"], pid)

    result = api.portal.call(do_rewind)
    assert result["ok"] is True
    assert result["checkpoint_id"] == checkpoint["id"]
    actions = {item["entry_id"]: item["action"] for item in result["restored_entries"]}
    assert actions[cid] == "restored"
    assert actions[character_id] == "deleted"

    # Existing chapter returns to the state before the first mutation.
    row = db_entry(api, cid)
    assert row["body"] == original
    assert has_complete_paragraph_ids(row["rich"], original)
    assert row["word_count"] == count_words(original)
    assert row["fingerprint"] == fields_from_refresh(row)
    assert any(hit["entry_id"] == cid for hit in search(api, pid, "原始第一段"))
    assert all(hit["entry_id"] != cid for hit in search(api, pid, "改一"))

    # Rewind leaves a Version backup of the modified state.
    versions_after = chapter_versions(api, pid, cid)
    assert len(versions_after) == len(versions_before) + 1
    assert any(
        item["snapshot"]["body"] == "改一\n改二" for item in versions_after
    )

    # Newly created entry is soft-deleted and removed from search.
    character_row = db_entry(api, character_id)
    assert character_row["deleted"] is True
    assert all(hit["entry_id"] != character_id for hit in search(api, pid, "新角色"))

    # Timeline returns to its pre-turn state and new records are removed.
    records = timeline_records(api, pid, cid)
    assert len(records) == 1
    assert records[0]["status"] == "confirmed"
    assert [e["event"] for e in records[0]["events"]] == ["初始事件"]
    ledger = ok(api.get(f"projects/{pid}/timeline"))["chapters"]
    assert ledger[0]["events"][0]["event"] == "初始事件"
    assert ledger[0]["status"] == "confirmed"

    async def rewind_again():
        async with write() as db:
            return await rewind_checkpoint(db, checkpoint["id"], pid)

    try:
        api.portal.call(rewind_again)
    except HTTPException as exc:
        assert exc.status_code == 409
    else:
        raise AssertionError("second rewind must be rejected")


def fields_from_refresh(row):
    """Recompute the expected fingerprint for a stored row dict."""
    from app.db import fingerprint_values

    return fingerprint_values(row)
