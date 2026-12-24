"""Tests for AI segmented timeline invalidation, prompt cache stability, and token budgeting."""

import json

from sqlalchemy import select, text

from app.agent.checkpoints import rewind_checkpoint
from app.agent.compact import compute_fold_watermark, prepare_provider_messages
from app.agent.loop import AgentRunner, _result_content
from app.agent.prompts import build_system_blocks
from app.agent.tools import DEFAULT_REGISTRY
from app.agent.types import ToolContext
from app.context import batch_revise_prompt, batch_timeline_prompt
from app.db import AgentMessage, AgentSession, Project, Session, write
from app.providers import Provider
from app.textutil import estimate_tokens


def ok(response):
    assert response.status_code == 200, response.text
    return response.json()


def make_profile(protocol="anthropic", model="claude-test", native_tools=True):
    class FakeProfile:
        id = "prof-opt"
        has_key = False

        def __init__(self):
            self.settings = {
                "name": "test",
                "protocol": protocol,
                "base_url": "https://example.test/v1",
                "model": model,
                "context": 32768,
                "max_tokens": 1024,
                "temperature": 0.5,
                "timeout": 30,
                "retries": 0,
                "concurrency": 1,
                "extra": {},
                "native_json": True,
                "native_tools": native_tools,
            }

    return Provider(FakeProfile())


def seed_three_chapters(api):
    book = ok(api.post("projects", json={"title": "时间线优化测试"}))
    pid = book["id"]
    entries = ok(api.get(f"projects/{pid}/bootstrap"))["entries"]
    root = next(e for e in entries if e["kind"] == "story")
    existing = next((e for e in entries if e["kind"] == "chapter"), None)
    chapters = []
    for idx in range(1, 4):
        if idx == 1 and existing is not None:
            ch = existing
            ch = ok(
                api.patch(
                    f"entries/{ch['id']}",
                    json={
                        "rev": ch["rev"],
                        "title": "第1章",
                        "content": "第1章大纲",
                    },
                )
            )
        else:
            ch = ok(
                api.post(
                    f"projects/{pid}/outline",
                    json={
                        "title": f"第{idx}章",
                        "kind": "chapter",
                        "parent": root["id"],
                        "content": f"第{idx}章大纲",
                    },
                )
            )
        ch = ok(
            api.patch(
                f"chapters/{ch['id']}",
                json={"rev": ch["rev"], "body": f"第{idx}章第一段。\n第{idx}章第二段。"},
            )
        )
        ok(
            api.put(
                f"projects/{pid}/timeline/{ch['id']}",
                json={
                    "events": [
                        {"order": 1, "time": f"第{idx}日清晨", "location": "城门", "event": f"事件{idx}A"},
                        {"order": 2, "time": f"第{idx}日傍晚", "location": "灯塔", "event": f"事件{idx}B"},
                        {"order": 3, "time": f"第{idx}日深夜", "location": "客栈", "event": f"事件{idx}C"},
                    ]
                },
            )
        )
        chapters.append(ch)
    return pid, root, chapters


def run_tool(api, ctx, name, arguments=None, *, tx=False, preview=False):
    async def execute():
        if tx:
            async with write() as db:
                return await DEFAULT_REGISTRY.execute(
                    db, ctx, name, arguments or {}, preview=preview
                )
        async with Session() as db:
            return await DEFAULT_REGISTRY.execute(
                db, ctx, name, arguments or {}, preview=preview
            )

    return api.portal.call(execute)


def test_edit_and_reorder_do_not_cascade_destroy_downstream_timelines(api):
    pid, _root, chapters = seed_three_chapters(api)
    ch1, ch2, ch3 = chapters

    # 1) Manual edit on chapter 1 only invalidates chapter 1's own timeline,
    # never cascading to chapter 2 or chapter 3.
    cur1 = ok(api.get(f"chapters/{ch1['id']}"))
    ok(
        api.patch(
            f"entries/{ch1['id']}",
            json={"rev": cur1["rev"], "body": "第一章修改后正文。"},
        )
    )
    ledger = ok(api.get(f"projects/{pid}/timeline"))["chapters"]
    by_id = {row["chapter_id"]: row for row in ledger}
    assert by_id[ch1["id"]]["status"] == ""
    assert by_id[ch2["id"]]["status"] == "confirmed"
    assert len(by_id[ch2["id"]]["events"]) == 3
    assert by_id[ch3["id"]]["status"] == "confirmed"
    assert len(by_id[ch3["id"]]["events"]) == 3

    # 2) Agent edit_entry_text preserves even the edited chapter's timeline so
    # AI can selectively remove/upsert/invalidate segments without re-reading.
    ctx = ToolContext(project_id=pid, session_id="s-tl", turn_id="t-tl", mode="auto")
    read = run_tool(api, ctx, "read_entry", {"entry_id": ch2["id"], "field": "body"})
    assert read["ok"]
    edited = run_tool(
        api,
        ctx,
        "edit_entry_text",
        {
            "entry_id": ch2["id"],
            "field": "body",
            "old_text": "第2章第一段。",
            "new_text": "第2章润色后的第一段。",
        },
        tx=True,
    )
    assert edited["ok"]
    assert edited["data"]["existing_timeline_count"] == 3
    ledger = ok(api.get(f"projects/{pid}/timeline"))["chapters"]
    by_id = {row["chapter_id"]: row for row in ledger}
    assert by_id[ch2["id"]]["status"] == "confirmed"
    assert len(by_id[ch2["id"]]["events"]) == 3
    assert by_id[ch3["id"]]["status"] == "confirmed"

    # 3) Reordering chapters does not wipe confirmed timelines.
    ok(api.post(f"projects/{pid}/reorder", json=[ch2["id"], ch1["id"], ch3["id"]]))
    ledger = ok(api.get(f"projects/{pid}/timeline"))["chapters"]
    by_id = {row["chapter_id"]: row for row in ledger}
    assert by_id[ch2["id"]]["status"] == "confirmed"
    assert by_id[ch3["id"]]["status"] == "confirmed"


def test_ai_segmented_timeline_remove_upsert_invalidate_and_rewind(api):
    pid, _root, chapters = seed_three_chapters(api)
    _ch1, ch2, ch3 = chapters

    async def make_session():
        async with write() as db:
            sess = AgentSession(
                id="sess-seg",
                project_id=pid,
                title="分段销毁",
                mode="auto",
            )
            db.add(sess)
            return sess.id

    sid = api.portal.call(make_session)
    ctx = ToolContext(project_id=pid, session_id=sid, turn_id="t-seg-1", mode="auto")

    # Single-chapter compact read avoids reading whole book & drops top-level text dup.
    single = run_tool(api, ctx, "read_timeline", {"chapter_id": ch2["id"]})
    assert single["ok"]
    assert "text" not in single["data"]
    assert len(single["data"]["chapters"]) == 1
    ev0 = single["data"]["chapters"][0]["events"][0]
    assert ev0["event"] == "事件2A"
    assert "relative" not in ev0 and "elapsed" not in ev0 and "evidence" not in ev0

    # mode="remove" by order removes only event #2 and re-sequences remaining.
    removed = run_tool(
        api,
        ctx,
        "update_timeline",
        {"chapter_id": ch2["id"], "mode": "remove", "remove_orders": [2], "reason": "删灯塔戏"},
        tx=True,
    )
    assert removed["ok"]
    assert removed["data"]["removed_count"] == 1
    assert removed["data"]["count"] == 2
    assert "事件2B" not in removed["data"]["text"]
    assert "事件2A" in removed["data"]["text"] and "事件2C" in removed["data"]["text"]

    # mode="upsert" updates order 1 and appends a new event without touching order 2.
    upserted = run_tool(
        api,
        ctx,
        "update_timeline",
        {
            "chapter_id": ch2["id"],
            "mode": "upsert",
            "events": [
                {"order": 1, "time": "第2日正午", "event": "事件2A改"},
                {"time": "第2日黎明", "event": "事件2D新增"},
            ],
        },
        tx=True,
    )
    assert upserted["ok"]
    assert upserted["data"]["count"] == 3
    after_ch2 = run_tool(api, ctx, "read_timeline", {"chapter_id": ch2["id"]})
    assert [e["event"] for e in after_ch2["data"]["chapters"][0]["events"]] == [
        "事件2A改",
        "事件2C",
        "事件2D新增",
    ]

    # mode="invalidate" selectively invalidates ONLY ch2; ch3 stays confirmed.
    ctx2 = ToolContext(project_id=pid, session_id=sid, turn_id="t-seg-2", mode="auto")
    assert run_tool(api, ctx2, "read_timeline", {"chapter_id": ch2["id"]})["ok"]
    inv_preview = run_tool(
        api,
        ctx2,
        "update_timeline",
        {"mode": "invalidate", "chapter_ids": [ch2["id"]], "reason": "重整第二章"},
        preview=True,
    )
    assert inv_preview["ok"]
    assert "第2章" in inv_preview["data"]["title"]

    inv = run_tool(
        api,
        ctx2,
        "update_timeline",
        {"mode": "invalidate", "chapter_ids": [ch2["id"]], "reason": "重整第二章"},
        tx=True,
    )
    assert inv["ok"]
    assert inv["data"]["invalidated_chapter_ids"] == [ch2["id"]]

    ledger = ok(api.get(f"projects/{pid}/timeline"))["chapters"]
    by_id = {row["chapter_id"]: row for row in ledger}
    assert by_id[ch2["id"]]["status"] == ""
    assert by_id[ch3["id"]]["status"] == "confirmed"

    # Rewinding the checkpoint restores ch2's timeline cleanly.
    async def rewind_latest():
        from app.db import AgentCheckpoint

        async with write() as db:
            cp = await db.scalar(
                select(AgentCheckpoint)
                .where(
                    AgentCheckpoint.session_id == sid,
                    AgentCheckpoint.turn_id == "t-seg-2",
                )
                .order_by(AgentCheckpoint.created.desc(), text("rowid desc"))
                .limit(1)
            )
            assert cp is not None
            return await rewind_checkpoint(db, cp.id)

    api.portal.call(rewind_latest)
    restored = ok(api.get(f"projects/{pid}/timeline"))["chapters"]
    by_id = {row["chapter_id"]: row for row in restored}
    assert by_id[ch2["id"]]["status"] == "confirmed"
    assert len(by_id[ch2["id"]]["events"]) == 3


def test_system_blocks_and_prefix_stay_cache_stable_across_edits(api):
    pid, _root, chapters = seed_three_chapters(api)
    ch1 = chapters[0]

    # Create a fake profile and session via API so router freezes context_note on user msg.
    prof = ok(
        api.post(
            "llm/profiles",
            json={
                "name": "cache-test",
                "protocol": "openai",
                "base_url": "https://example.test/v1",
                "model": "gpt-test",
            },
        )
    )
    session = ok(
        api.post(
            f"projects/{pid}/agent/sessions",
            json={
                "title": "缓存稳定性",
                "mode": "auto",
                "profile_id": prof["id"],
                "active_entry_id": ch1["id"],
            },
        )
    )
    sid = session["id"]

    # System blocks have ONLY stable cache=True blocks (no volatile rev/word_count).
    async def check_system_blocks():
        async with Session() as db:
            proj = await db.get(Project, pid)
            sess = await db.get(AgentSession, sid)
            blocks = await build_system_blocks(db, proj, sess)
            return blocks

    blocks_before = api.portal.call(check_system_blocks)
    assert len(blocks_before) == 2
    assert all(b["cache"] is True for b in blocks_before)
    assert "rev:" not in blocks_before[0]["text"]

    # Seed user message with frozen context_note, run 2-step edit turn, verify
    # system_blocks AND message[0] are byte-identical before and after edit!
    captured = []

    class CaptureProvider:
        model = "gpt-test"

        def __init__(self):
            self.s = {"context": 32768, "model": "gpt-test"}
            self.step = 0

        async def stream_turn(self, system_blocks, messages, tools, tool_choice="auto"):
            captured.append(
                {
                    "system_blocks": json.loads(json.dumps(system_blocks, ensure_ascii=False)),
                    "messages": json.loads(json.dumps(messages, ensure_ascii=False)),
                }
            )
            self.step += 1
            if self.step == 1:
                yield {
                    "type": "tool_call",
                    "id": "c1",
                    "name": "read_entry",
                    "arguments": {"entry_id": ch1["id"], "field": "body"},
                }
                yield {"type": "done", "finish_reason": "tool_calls"}
            elif self.step == 2:
                yield {
                    "type": "tool_call",
                    "id": "c2",
                    "name": "edit_entry_text",
                    "arguments": {
                        "entry_id": ch1["id"],
                        "field": "body",
                        "old_text": "第1章第一段。",
                        "new_text": "第1章全新改写的第一段内容更长了一些。",
                    },
                }
                yield {"type": "done", "finish_reason": "tool_calls"}
            else:
                yield {"type": "text_delta", "text": "已修改完成。"}
                yield {"type": "done", "finish_reason": "stop"}

    async def run_edit_turn():
        from app.agent.prompts import build_turn_context_note

        async with write() as db:
            note = await build_turn_context_note(
                db, pid, active_entry_id=ch1["id"], selection="第1章第一段。", offset=0
            )
            db.add(
                AgentMessage(
                    project_id=pid,
                    session_id=sid,
                    seq=0,
                    turn_id="turn-cache-1",
                    role="user",
                    content="改写第一段",
                    meta={"context_note": note},
                )
            )
        runner = AgentRunner(
            sid,
            "turn-cache-1",
            provider_factory=lambda _p: CaptureProvider(),
            max_steps=5,
        )
        return await runner.run()

    res = api.portal.call(run_edit_turn)
    assert res["status"] == "idle"
    assert len(captured) == 3
    # System blocks MUST remain byte-for-byte identical even after edit increments rev/word_count!
    assert captured[0]["system_blocks"] == captured[1]["system_blocks"] == captured[2]["system_blocks"]
    # Prefix messages MUST remain append-only & byte-identical across steps!
    assert captured[0]["messages"][0] == captured[1]["messages"][0] == captured[2]["messages"][0]
    assert captured[1]["messages"][:3] == captured[2]["messages"][:3]


def test_sticky_fold_watermark_avoids_per_turn_cache_busting():
    # Build 6 turns each with a large (>400 chars) tool output.
    msgs = []
    seq = 0
    for turn_idx in range(1, 7):
        tid = f"turn-{turn_idx}"
        msgs.append(
            AgentMessage(
                id=f"u-{turn_idx}",
                project_id="p",
                session_id="s",
                seq=seq,
                turn_id=tid,
                role="user",
                content=f"用户消息 {turn_idx}",
            )
        )
        seq += 1
        msgs.append(
            AgentMessage(
                id=f"a-{turn_idx}",
                project_id="p",
                session_id="s",
                seq=seq,
                turn_id=tid,
                role="assistant",
                content="",
                tool_calls=[{"id": f"c-{turn_idx}", "name": "read_entry", "arguments": {}}],
            )
        )
        seq += 1
        msgs.append(
            AgentMessage(
                id=f"t-{turn_idx}",
                project_id="p",
                session_id="s",
                seq=seq,
                turn_id=tid,
                role="tool",
                tool_call_id=f"c-{turn_idx}",
                tool_name="read_entry",
                content="正文内容" * 200,
            )
        )
        seq += 1

    # Default prepare_provider_messages MUST NOT fold older turns automatically
    # (otherwise every turn > 4 mutates history and busts prefix cache).
    turn5_msgs, folded5 = prepare_provider_messages(msgs[:15])
    turn6_msgs, folded6 = prepare_provider_messages(msgs)
    assert folded5 is False and folded6 is False
    # Prefix of turn 6 matches turn 5 byte-for-byte (only reasoning stripped on turn boundary, none here).
    assert turn6_msgs[:15] == turn5_msgs

    # Advancing sticky watermark folds older turns ONCE and stays stable for later turns.
    watermark = compute_fold_watermark(msgs, keep_recent_turns=2)
    assert watermark is not None
    folded_turn6, was_folded = prepare_provider_messages(msgs, fold_until_seq=watermark)
    assert was_folded is True
    assert "[已折叠旧工具结果: read_entry" in folded_turn6[2]["content"]
    # Recent turns stay intact.
    assert "正文内容" in folded_turn6[-1]["content"]

    # Adding turn 7 with the SAME sticky watermark keeps the folded prefix 100% immutable!
    msgs_turn7 = msgs + [
        AgentMessage(
            id="u-7",
            project_id="p",
            session_id="s",
            seq=seq,
            turn_id="turn-7",
            role="user",
            content="用户消息 7",
        )
    ]
    folded_turn7, _ = prepare_provider_messages(msgs_turn7, fold_until_seq=watermark)
    assert folded_turn7[: len(folded_turn6)] == folded_turn6


def test_anthropic_history_cache_breakpoint_and_result_size_cap():
    provider = make_profile(protocol="anthropic")
    system_blocks = [
        {"text": "核心系统提示", "cache": True},
        {"text": "模式提示", "cache": True},
    ]
    messages = [
        {"role": "user", "content": "请审校这一章：" + "小说正文" * 400},
        {
            "role": "assistant",
            "content": "我来查",
            "tool_calls": [{"id": "tu_1", "name": "read_entry", "arguments": {}}],
        },
        {
            "role": "tool",
            "tool_call_id": "tu_1",
            "name": "read_entry",
            "content": "读取结果" * 100,
        },
    ]
    _url, body = provider.build_turn_request(
        system_blocks, messages, [{"name": "read_entry", "description": "读", "parameters": {}}]
    )
    # Only the LAST cacheable system block gets cache_control (saves breakpoints).
    assert "cache_control" not in body["system"][0]
    assert body["system"][1]["cache_control"] == {"type": "ephemeral"}
    # Tools + conversation tail both get ephemeral cache breakpoints.
    assert body["tools"][-1]["cache_control"] == {"type": "ephemeral"}
    assert body["messages"][-1]["content"][-1]["cache_control"] == {"type": "ephemeral"}

    # _result_content strips empty error/hint on ok=True and hard-caps huge payloads as valid JSON.
    small = json.loads(
        _result_content({"ok": True, "data": {"x": 1}, "error": "", "hint": "", "summary": "ok"})
    )
    assert "error" not in small and "hint" not in small

    huge = _result_content(
        {
            "ok": True,
            "data": {"items": [{"id": f"e{i}", "title": "很长的标题" * 20} for i in range(400)]},
            "error": "",
            "hint": "",
            "summary": "共 400 个条目",
        }
    )
    assert len(huge) <= 12500
    parsed = json.loads(huge)
    assert parsed["ok"] is True and parsed["truncated"] is True
    assert estimate_tokens(huge) < 8000


def test_batch_timeline_and_revise_prompts_split_cacheable_bible(api):
    pid, _root, chapters = seed_three_chapters(api)

    async def build_prompts():
        async with Session() as db:
            tl = await batch_timeline_prompt(
                db,
                {
                    "project_id": pid,
                    "kind": "write",
                    "target": chapters[0]["id"],
                    "batch": [c["id"] for c in chapters],
                },
            )
            rv = await batch_revise_prompt(
                db,
                {
                    "project_id": pid,
                    "kind": "revise",
                    "target": chapters[0]["id"],
                    "scope": "all",
                },
                {"scope": [c["id"] for c in chapters]},
            )
            return tl, rv

    tl, rv = api.portal.call(build_prompts)
    assert tl.parts is True and tl.bible and tl.rules and tl.dynamic
    assert rv.parts is True and rv.bible and rv.rules and rv.dynamic
    assert "批量写作前规划时间线" in str(tl)
    assert "批量修改章节" in str(rv)
