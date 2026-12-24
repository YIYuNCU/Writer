from sqlalchemy import func, select, text
from test_writer import ok

from app.agent.search import search_entries
from app.db import (
    AgentApproval,
    AgentCheckpoint,
    AgentMessage,
    AgentSession,
    Entry,
    Project,
    Session,
    write,
)


def new_book(api, title="测试作品"):
    project = ok(api.post("projects", json={"title": title}))
    entries = ok(api.get("projects/" + project["id"]))["entries"]
    root = next(e for e in entries if e["kind"] == "story")
    chapter = next(e for e in entries if e["kind"] == "chapter")
    return project["id"], root, chapter


def add_chapter(api, pid, parent, title, content="", body=""):
    chapter = ok(
        api.post(
            f"projects/{pid}/outline",
            json={"title": title, "kind": "chapter", "parent": parent, "content": content},
        )
    )
    if body:
        chapter = ok(
            api.patch(
                "chapters/" + chapter["id"],
                json={"rev": chapter["rev"], "body": body},
            )
        )
    return chapter


def search(api, pid, query, **kwargs):
    async def run():
        async with Session() as db:
            return await search_entries(db, pid, query, **kwargs)

    return api.portal.call(run)


def test_fts_long_and_short_queries(api):
    pid, root, chapter = new_book(api, "灯塔")
    chapter = ok(
        api.patch(
            "chapters/" + chapter["id"],
            json={
                "rev": chapter["rev"],
                "body": "雾从海面升起。\n顾北辰在旧灯塔里找到密信。\n林深站在门口。",
            },
        )
    )
    second = add_chapter(
        api,
        pid,
        root["id"],
        "第二章 回声",
        content="林深与顾北辰的对峙，隐藏着旧灯塔的真相。",
    )
    character = ok(
        api.post(
            f"projects/{pid}/characters",
            json={"title": "顾北辰", "kind": "character", "content": "灯塔守望者"},
        )
    )

    async def fts_count():
        async with Session() as db:
            return await db.scalar(
                text("SELECT COUNT(*) FROM entries_fts WHERE project_id = :pid"),
                {"pid": pid},
            )

    assert api.portal.call(fts_count) >= 4

    long_hits = search(api, pid, "旧灯塔里")
    hit = next(r for r in long_hits if r["entry_id"] == chapter["id"])
    assert hit["kind"] == "chapter"
    assert hit["matches"][0]["field"] == "body"
    assert hit["matches"][0]["line"] == 2
    assert "旧灯塔里" in hit["matches"][0]["snippet"]

    short_hits = search(api, pid, "林深")
    body_hit = next(r for r in short_hits if r["entry_id"] == chapter["id"])
    assert any(
        m["field"] == "body" and m["line"] == 3 and "林深" in m["snippet"]
        for m in body_hit["matches"]
    )
    assert any(r["entry_id"] == second["id"] for r in short_hits)

    name_hits = search(api, pid, "顾北辰")
    char_hit = next(r for r in name_hits if r["entry_id"] == character["id"])
    assert any(
        m["field"] == "title" and m["line"] == 1 and "顾北辰" in m["snippet"]
        for m in char_hit["matches"]
    )
    assert any(r["entry_id"] == chapter["id"] for r in name_hits)


def test_edit_delete_and_restore_update_fts(api):
    pid, _root, chapter = new_book(api, "修改同步")
    chapter = ok(
        api.patch(
            "chapters/" + chapter["id"],
            json={"rev": chapter["rev"], "body": "古旧的青铜钥匙藏在钟楼。"},
        )
    )
    hits = search(api, pid, "青铜钥匙")
    assert hits and hits[0]["entry_id"] == chapter["id"]
    assert hits[0]["matches"][0]["field"] == "body"
    assert hits[0]["matches"][0]["line"] == 1

    chapter = ok(
        api.patch(
            "chapters/" + chapter["id"],
            json={"rev": chapter["rev"], "body": "崭新的银色怀表放在抽屉。"},
        )
    )
    assert search(api, pid, "青铜钥匙") == []
    hits = search(api, pid, "银色怀表")
    assert hits and hits[0]["entry_id"] == chapter["id"]

    ok(api.delete("entries/" + chapter["id"]))
    assert search(api, pid, "银色怀表") == []

    ok(api.post("entries/" + chapter["id"] + "/restore"))
    hits = search(api, pid, "银色怀表")
    assert hits and hits[0]["entry_id"] == chapter["id"]


def test_search_respects_causal_boundary_and_kind(api):
    pid, root, first = new_book(api, "因果边界")
    first = ok(
        api.patch(
            "chapters/" + first["id"],
            json={"rev": first["rev"], "body": "第一章出现青铜钥匙。"},
        )
    )
    second = add_chapter(api, pid, root["id"], "第二章", body="第二章发现银色怀表。")
    third = add_chapter(api, pid, root["id"], "第三章", body="第三章揭示翡翠面具。")
    fourth = add_chapter(api, pid, root["id"], "第四章", body="第四章揭开终局真相。")
    scene = ok(
        api.post(
            f"projects/{pid}/outline",
            json={
                "title": "石室",
                "kind": "scene",
                "parent": third["id"],
                "content": "石室密道中传来钟声。",
            },
        )
    )
    ok(
        api.post(
            f"projects/{pid}/characters",
            json={"title": "苏青禾", "kind": "character", "content": "主角的师父"},
        )
    )
    ok(
        api.post(
            f"projects/{pid}/world",
            json={"title": "云隐城", "kind": "place", "content": "群山中的古城"},
        )
    )

    before = third["id"]
    assert search(api, pid, "青铜钥匙", before_chapter_id=before)[0]["entry_id"] == first["id"]
    assert search(api, pid, "银色怀表", before_chapter_id=before)[0]["entry_id"] == second["id"]
    assert search(api, pid, "翡翠面具", before_chapter_id=before) == []
    assert search(api, pid, "终局真相", before_chapter_id=before) == []
    assert search(api, pid, "石室密道", before_chapter_id=before) == []
    assert search(api, pid, "苏青禾", before_chapter_id=before)
    assert search(api, pid, "云隐城", before_chapter_id=before)

    assert search(api, pid, "翡翠面具")[0]["entry_id"] == third["id"]
    assert search(api, pid, "终局真相")[0]["entry_id"] == fourth["id"]
    assert search(api, pid, "石室密道")[0]["entry_id"] == scene["id"]

    assert search(api, pid, "苏青禾", kind="characters")
    assert search(api, pid, "苏青禾", kind="world") == []
    assert search(api, pid, "云隐城", kind="world")
    assert search(api, pid, "青铜钥匙", kind="outline")[0]["entry_id"] == first["id"]
    assert search(api, pid, "青铜钥匙", kind="chapter")[0]["entry_id"] == first["id"]


def test_remove_book_cleans_agent_records_and_fts(api):
    pid, _root, _chapter = new_book(api, "删除作品")

    async def seed():
        async with write() as db:
            session = AgentSession(project_id=pid, title="会话")
            db.add(session)
            await db.flush()
            db.add(
                AgentMessage(
                    project_id=pid,
                    session_id=session.id,
                    role="user",
                    content="你好",
                )
            )
            db.add(
                AgentApproval(
                    project_id=pid,
                    session_id=session.id,
                    turn_id="turn-1",
                    tool_call_id="call-1",
                    tool_name="edit_entry",
                )
            )
            db.add(
                AgentCheckpoint(
                    project_id=pid,
                    session_id=session.id,
                    turn_id="turn-1",
                    label="before-edit",
                )
            )

    api.portal.call(seed)

    ok(api.delete("projects/" + pid))
    assert api.get("projects/" + pid).status_code == 404

    async def leftovers():
        async with Session() as db:
            counts = {}
            for model in (
                Project,
                Entry,
                AgentSession,
                AgentMessage,
                AgentApproval,
                AgentCheckpoint,
            ):
                column = model.id if model is Project else model.project_id
                counts[model.__name__] = await db.scalar(
                    select(func.count()).select_from(model).where(column == pid)
                )
            counts["entries_fts"] = await db.scalar(
                text("SELECT COUNT(*) FROM entries_fts WHERE project_id = :pid"),
                {"pid": pid},
            )
            return counts

    counts = api.portal.call(leftovers)
    assert all(value == 0 for value in counts.values()), counts
