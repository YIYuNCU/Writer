"""Tests for chapter branching, native agent tools, and timeline sync."""

from test_writer import ok

from app.agent.tools import DEFAULT_REGISTRY
from app.agent.types import ToolContext
from app.db import Entry, Project, Session, rows, write
from app.library import chapter_path
from app.timeline import ledger_for_prompt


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


def seed(api, title="分支与原生工具"):
    book = ok(api.post("projects", json={"title": title, "info": {"genre": "悬疑"}}))
    pid = book["id"]
    entries = ok(api.get(f"projects/{pid}/bootstrap"))["entries"]
    root = next(e for e in entries if e["kind"] == "story")
    first = next(e for e in entries if e["kind"] == "chapter")
    first = ok(
        api.patch(
            f"chapters/{first['id']}",
            json={"rev": first["rev"], "title": "第一章", "body": "第一章正文。"},
        )
    )
    second = ok(
        api.post(
            f"projects/{pid}/outline",
            json={
                "kind": "chapter",
                "title": "第二章",
                "parent": root["id"],
                "content": "第二章章纲",
            },
        )
    )
    second = ok(
        api.patch(
            f"chapters/{second['id']}",
            json={"rev": second["rev"], "body": "第二章正文。"},
        )
    )
    return pid, root, first, second


def test_branch_paths_isolate_context_and_ledger(api):
    pid, root, first, second = seed(api)
    b1 = ok(
        api.post(
            f"projects/{pid}/chapters/{first['id']}/branches",
            json={
                "title": "分支A",
                "chapter_title": "分支A-1",
                "content": "分支A章纲",
            },
        )
    )
    b2 = ok(
        api.post(
            f"projects/{pid}/chapters/{first['id']}/branches",
            json={
                "title": "分支B",
                "chapter_title": "分支B-1",
                "content": "分支B章纲",
            },
        )
    )
    a1 = b1["chapter_id"]
    b1_id = b1["branch_id"]
    b2_id = b2["branch_id"]
    ok(
        api.put(
            f"projects/{pid}/timeline/{a1}",
            json={"events": [{"time": "第一夜", "event": "分支A事件"}]},
        )
    )
    ok(
        api.put(
            f"projects/{pid}/timeline/{b2['chapter_id']}",
            json={"events": [{"time": "第二夜", "event": "分支B事件"}]},
        )
    )
    # Continue branch A with a second chapter.
    a2 = ok(
        api.post(
            f"projects/{pid}/outline",
            json={
                "kind": "chapter",
                "title": "分支A-2",
                "parent": b1_id,
                "content": "分支A第二章",
            },
        )
    )

    async def inspect():
        async with Session() as db:
            entries = await rows(db, Entry, pid)
            by_id = {e.id: e for e in entries}
            path_a2 = [c.id for c in chapter_path(entries, by_id[a2["id"]])]
            path_main2 = [c.id for c in chapter_path(entries, by_id[second["id"]])]
            path_b1 = [c.id for c in chapter_path(entries, by_id[b2["chapter_id"]])]
            ledger_a2 = await ledger_for_prompt(db, entries, a2["id"])
            ledger_main2 = await ledger_for_prompt(db, entries, second["id"])
            return path_a2, path_main2, path_b1, ledger_a2, ledger_main2

    path_a2, path_main2, path_b1, ledger_a2, ledger_main2 = api.portal.call(inspect)
    assert path_a2 == [first["id"], a1]
    assert path_main2 == [first["id"]]
    assert path_b1 == [first["id"]]
    assert "分支A事件" in ledger_a2 and "分支B事件" not in ledger_a2
    assert "分支A事件" not in ledger_main2 and "分支B事件" not in ledger_main2
    assert all(
        item["branch"] == "" for item in ok(api.get(f"projects/{pid}/timeline"))["chapters"]
        if item["chapter_id"] in (first["id"], second["id"])
    )
    listed = ok(api.get(f"projects/{pid}/branches"))
    assert {item["id"] for item in listed} == {b1_id, b2_id}
    assert next(i for i in listed if i["id"] == b1_id)["fork_chapter_id"] == first["id"]

    # Editing branch A-1 marks only its downstream branch chapter stale and
    # invalidates only its timeline, leaving sibling branch B untouched.
    current = ok(api.get(f"chapters/{a1}"))
    ok(
        api.patch(
            f"entries/{a1}",
            json={"rev": current["rev"], "body": "分支A-1改写。"},
        )
    )
    after = {e["id"]: e for e in ok(api.get(f"projects/{pid}/bootstrap"))["entries"]}
    assert after[a2["id"]]["stale"] is True
    assert after[b2["chapter_id"]]["stale"] is False
    assert after[second["id"]]["stale"] is False


def test_agent_native_project_entry_relation_and_branch_tools(api):
    pid, root, first, second = seed(api)
    ctx = ToolContext(project_id=pid, session_id="s", turn_id="t", mode="auto")

    # update_project: title + info patch, preview must not mutate.
    preview = run_tool(
        api,
        ctx,
        "update_project",
        {"title": "新书名", "info": {"genre": "科幻", "goal": 200000}},
        preview=True,
    )
    assert preview["ok"]
    assert ok(api.get(f"projects/{pid}"))["book"]["title"] != "新书名"
    updated = run_tool(
        api,
        ctx,
        "update_project",
        {"title": "新书名", "info": {"genre": "科幻", "goal": 200000}},
        tx=True,
    )
    assert updated["ok"]
    book = ok(api.get(f"projects/{pid}"))["book"]
    assert book["title"] == "新书名"
    assert book["info"]["genre"] == "科幻"
    assert book["info"]["goal"] == 200000

    # Chapter rename via update_entry (requires read first).
    unread = run_tool(
        api, ctx, "update_entry", {"entry_id": first["id"], "title": "改名"}, tx=True
    )
    assert not unread["ok"]
    run_tool(api, ctx, "read_entry", {"entry_id": first["id"]})
    renamed = run_tool(
        api,
        ctx,
        "update_entry",
        {"entry_id": first["id"], "title": "第一章改"},
        tx=True,
    )
    assert renamed["ok"]
    assert ok(api.get(f"chapters/{first['id']}"))["title"] == "第一章改"

    # Closure/relation creation with validation.
    c1 = run_tool(
        api, ctx, "create_entry", {"kind": "character", "title": "甲"}, tx=True
    )
    c2 = run_tool(
        api, ctx, "create_entry", {"kind": "character", "title": "乙"}, tx=True
    )
    clue = run_tool(
        api,
        ctx,
        "create_entry",
        {"kind": "clue", "title": "旧怀表", "content": "表盖内侧刻着日期"},
        tx=True,
    )
    assert clue["ok"]
    bad_relation = run_tool(
        api,
        ctx,
        "create_entry",
        {
            "kind": "relation",
            "title": "错关系",
            "from_id": c1["data"]["entry_id"],
            "to_id": "missing",
        },
        tx=True,
    )
    assert not bad_relation["ok"]
    relation = run_tool(
        api,
        ctx,
        "create_entry",
        {
            "kind": "relation",
            "title": "对手",
            "from_id": c1["data"]["entry_id"],
            "to_id": c2["data"]["entry_id"],
            "meta": {"note": "互相提防"},
        },
        tx=True,
    )
    assert relation["ok"]
    rel_row = ok(api.get(f"entries/{relation['data']['entry_id']}"))
    assert rel_row["meta"]["from"] == c1["data"]["entry_id"]
    assert rel_row["meta"]["to"] == c2["data"]["entry_id"]
    assert rel_row["meta"]["note"] == "互相提防"

    # Branch via agent + moving chapter into branch.
    branch = run_tool(
        api,
        ctx,
        "create_branch",
        {
            "fork_chapter_id": first["id"],
            "title": "if线",
            "chapter_title": "if线首章",
            "content": "另一条路线",
        },
        tx=True,
    )
    assert branch["ok"]
    chapter_b = run_tool(
        api,
        ctx,
        "create_entry",
        {
            "kind": "chapter",
            "title": "if线二章",
            "branch_id": branch["data"]["branch_id"],
            "content": "继续",
        },
        tx=True,
    )
    assert chapter_b["ok"]
    assert ok(api.get(f"chapters/{chapter_b['data']['entry_id']}"))["parent"] == branch[
        "data"
    ]["branch_id"]

    # delete + restore
    target = clue["data"]["entry_id"]
    run_tool(api, ctx, "read_entry", {"entry_id": target})
    deleted = run_tool(api, ctx, "delete_entry", {"entry_id": target}, tx=True)
    assert deleted["ok"]
    trash = ok(api.get(f"projects/{pid}/trash"))
    assert any(item["id"] == target for item in trash)
    restored = run_tool(api, ctx, "restore_entry", {"entry_id": target}, tx=True)
    assert restored["ok"]
    row = ok(api.get(f"entries/{target}"))
    assert row["deleted"] is False

    # Invalid hierarchy move must return a failed tool result (not wrapped as ok).
    run_tool(api, ctx, "read_entry", {"entry_id": second["id"]})
    scene = run_tool(
        api,
        ctx,
        "create_entry",
        {
            "kind": "scene",
            "title": "场景",
            "parent_id": second["id"],
        },
        tx=True,
    )
    assert scene["ok"]
    bad_move = run_tool(
        api,
        ctx,
        "move_entry",
        {
            "entry_id": second["id"],
            "parent_id": scene["data"]["entry_id"],
        },
        tx=True,
    )
    assert bad_move["ok"] is False
    assert "不能移动" in bad_move["error"] or "大纲层级" in bad_move["error"]
    moved = run_tool(
        api,
        ctx,
        "move_entry",
        {
            "entry_id": second["id"],
            "parent_id": branch["data"]["branch_id"],
        },
        tx=True,
    )
    assert moved["ok"]
    assert ok(api.get(f"chapters/{second['id']}"))["parent"] == branch["data"]["branch_id"]


def test_world_timeline_and_chapter_ledger_stay_in_sync(api):
    pid, root, first, second = seed(api)
    ok(
        api.put(
            f"projects/{pid}/timeline/{first['id']}",
            json={
                "events": [
                    {"time": "晨", "location": "码头", "event": "主角抵达码头"},
                    {"time": "昏", "location": "灯塔", "event": "发现灯塔亮起"},
                ]
            },
        )
    )
    world = [
        e for e in ok(api.get(f"projects/{pid}/world")) if e["kind"] == "event"
    ]
    synced = [e for e in world if e["meta"].get("chapter_id") == first["id"]]
    assert len(synced) == 2
    assert synced[0]["content"] == "主角抵达码头"
    assert synced[0]["meta"]["time"] == "晨"

    # Editing a world timeline entry updates the chapter ledger.
    event = ok(api.get(f"entries/{synced[0]['id']}"))
    ok(
        api.patch(
            f"entries/{event['id']}",
            json={
                "rev": event["rev"],
                "content": "主角提前抵达码头",
                "meta": {**event["meta"], "location": "旧码头"},
            },
        )
    )
    ledger = ok(api.get(f"projects/{pid}/timeline"))["chapters"]
    row = next(r for r in ledger if r["chapter_id"] == first["id"])
    assert row["events"][0]["event"] == "主角提前抵达码头"
    assert row["events"][0]["location"] == "旧码头"

    # Deleting a world timeline entry removes that event from the ledger.
    current_world = [
        e for e in ok(api.get(f"projects/{pid}/world")) if e["kind"] == "event"
    ]
    second_event = next(e for e in current_world if e["content"] == "发现灯塔亮起")
    ok(api.delete(f"entries/{second_event['id']}"))
    ledger = ok(api.get(f"projects/{pid}/timeline"))["chapters"]
    row = next(r for r in ledger if r["chapter_id"] == first["id"])
    assert [e["event"] for e in row["events"]] == ["主角提前抵达码头"]

    # Creating a world event bound to a chapter appends to the ledger too.
    created = ok(
        api.post(
            f"projects/{pid}/world",
            json={
                "kind": "event",
                "title": "离开",
                "content": "乘船离开雾港",
                "meta": {"chapter_id": second["id"], "time": "次日"},
            },
        )
    )
    ledger = ok(api.get(f"projects/{pid}/timeline"))["chapters"]
    row = next(r for r in ledger if r["chapter_id"] == second["id"])
    assert [e["event"] for e in row["events"]] == ["乘船离开雾港"]
    assert row["events"][0]["time"] == "次日"
    assert created["kind"] == "event"

    # Mirrored timeline events must not be injected into static lore blocks.
    from app.context import lore_entries

    async def check_lore():
        async with Session() as db:
            all_entries = await rows(db, Entry, pid, include_deleted=True)
            return [
                e.id
                for e in lore_entries(all_entries)
                if e.kind == "event"
            ]

    assert api.portal.call(check_lore) == []
    # Binding an existing standalone world event to a chapter updates ledger
    # without creating a duplicate mirror entry.
    standalone = ok(
        api.post(
            f"projects/{pid}/world",
            json={"kind": "event", "title": "旧事", "content": "船坞旧事"},
        )
    )
    standalone = ok(api.get(f"entries/{standalone['id']}"))
    ok(
        api.patch(
            f"entries/{standalone['id']}",
            json={
                "rev": standalone["rev"],
                "meta": {
                    **standalone["meta"],
                    "chapter_id": second["id"],
                    "time": "深夜",
                },
            },
        )
    )
    world_events = [
        e
        for e in ok(api.get(f"projects/{pid}/world"))
        if e["kind"] == "event" and e["meta"].get("chapter_id") == second["id"]
    ]
    assert len(world_events) == 2
    ledger = ok(api.get(f"projects/{pid}/timeline"))["chapters"]
    row = next(r for r in ledger if r["chapter_id"] == second["id"])
    assert [e["event"] for e in row["events"]] == ["乘船离开雾港", "船坞旧事"]

    # Switching an event's chapter must not overwrite an existing target event
    # at the same old order; it should append and clear stale bindings.
    first_world = [
        e
        for e in ok(api.get(f"projects/{pid}/world"))
        if e["kind"] == "event" and e["meta"].get("chapter_id") == first["id"]
    ][0]
    first_world = ok(api.get(f"entries/{first_world['id']}"))
    switched_meta = {
        **first_world["meta"],
        "chapter_id": second["id"],
    }
    switched_meta.pop("order", None)
    switched_meta.pop("chapter_title", None)
    switched_meta.pop("paragraph_ids", None)
    switched_meta.pop("paragraphs", None)
    ok(
        api.patch(
            f"entries/{first_world['id']}",
            json={"rev": first_world["rev"], "meta": switched_meta},
        )
    )
    ledger = ok(api.get(f"projects/{pid}/timeline"))["chapters"]
    first_row = next(r for r in ledger if r["chapter_id"] == first["id"])
    second_row = next(r for r in ledger if r["chapter_id"] == second["id"])
    assert first_row["events"] == []
    assert [e["event"] for e in second_row["events"]] == [
        "乘船离开雾港",
        "船坞旧事",
        "主角提前抵达码头",
    ]


def test_project_update_checkpoint_rewind_and_cache_stable(api):
    from sqlalchemy import select

    from app.agent.checkpoints import rewind_checkpoint
    from app.agent.prompts import build_system_blocks
    from app.db import AgentCheckpoint, AgentSession

    pid, _root, _first, _second = seed(api, "缓存稳定")
    ctx = ToolContext(project_id=pid, session_id="project-s", turn_id="project-t", mode="auto")

    async def blocks_before():
        async with Session() as db:
            project = await db.get(Project, pid)
            session = AgentSession(
                id="project-s",
                project_id=pid,
                title="t",
                mode="auto",
            )
            blocks = await build_system_blocks(db, project, session)
            return [b["text"] for b in blocks]

    before_blocks = api.portal.call(blocks_before)
    updated = run_tool(
        api,
        ctx,
        "update_project",
        {"title": "更新后书名", "info": {"theme": "记忆"}},
        tx=True,
    )
    assert updated["ok"]
    after_blocks = api.portal.call(blocks_before)
    assert before_blocks == after_blocks
    assert "更新后书名" not in after_blocks[0]

    async def rewind():
        async with write() as db:
            checkpoint = await db.scalar(
                select(AgentCheckpoint).where(
                    AgentCheckpoint.session_id == "project-s",
                    AgentCheckpoint.turn_id == "project-t",
                )
            )
            assert checkpoint is not None
            return await rewind_checkpoint(db, checkpoint.id)

    result = api.portal.call(rewind)
    assert result["restored_projects"][0]["action"] == "restored"
    book = ok(api.get(f"projects/{pid}"))["book"]
    assert book["title"] == "缓存稳定"
    assert book["info"].get("theme") is None
