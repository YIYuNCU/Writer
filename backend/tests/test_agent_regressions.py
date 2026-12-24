"""Regression tests for the review findings fixed after M1-M5.

Each test targets a specific bug: read-scope granularity, timeline/event-line
read enforcement, short-story structure guards, tool availability/cancel
semantics, compaction edge cases, provider thinking round-trips and router
context-limit defaults.
"""

import asyncio
import json
import time

import pytest
from sqlalchemy import select
from test_writer import ok

from app.agent.compact import (
    _fallback_summary,
    _safe_cut,
    _transcript_text,
    compute_fold_watermark,
)
from app.agent.loop import AgentRunner, active_tools_for_mode
from app.agent.prompts import _join_with_budget, build_system_blocks
from app.agent.router import hub
from app.agent.tools import DEFAULT_REGISTRY
from app.agent.types import (
    ToolContext,
    is_event_line_read,
    is_field_read,
    is_meta_read,
    is_timeline_read,
    load_read_state,
    record_read,
    save_read_state,
)
from app.db import (
    AgentMessage,
    AgentSession,
    Entry,
    Project,
    Session,
    fields,
    uid,
    write,
)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def new_ctx(pid, session_id="s-reg", turn_id="t-reg", mode="auto", **kwargs):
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


def make_book(api, title="回归作品", body=None, mode=None):
    info = {"mode": mode} if mode else None
    payload = {"title": title}
    if info:
        payload["info"] = info
    project = ok(api.post("projects", json=payload))
    pid = project["id"]
    entries = ok(api.get("projects/" + pid))["entries"]
    story = next(e for e in entries if e["kind"] == "story")
    chapter = next(e for e in entries if e["kind"] == "chapter")
    if body is not None:
        chapter = ok(
            api.patch(
                "chapters/" + chapter["id"],
                json={"rev": chapter["rev"], "body": body},
            )
        )
    return project, story, chapter


def entry_body(api, entry_id):
    return ok(api.get(f"chapters/{entry_id}"))["body"]


def wait_until(api, sid, statuses, timeout=6.0):
    deadline = time.monotonic() + timeout
    last = None
    while time.monotonic() < deadline:
        last = ok(api.get(f"agent/sessions/{sid}/messages"))
        if last["session"]["status"] in statuses and sid not in hub.running:
            return last
        time.sleep(0.02)
    state = last["session"]["status"] if last else None
    pytest.fail(
        f"session {sid} did not reach {statuses}; status={state}, "
        f"running={sid in hub.running}"
    )


class FakeProvider:
    def __init__(self, turns, *, context=32768, model="fake-model"):
        self.turns = list(turns)
        self.model = model
        self.context = context
        self.s = {"context": context, "model": model}
        self.calls = []

    async def stream_turn(
        self, system_blocks, messages, tools, tool_choice="auto"
    ):
        self.calls.append(
            {
                "system_blocks": list(system_blocks or []),
                "messages": [dict(item) for item in (messages or [])],
                "tools": list(tools or []),
                "tool_choice": tool_choice,
            }
        )
        turn = self.turns.pop(0)
        if hasattr(turn, "__aiter__"):
            async for event in turn:
                yield event
        else:
            for event in turn:
                yield event


def usage_event():
    return {
        "type": "usage",
        "usage": {
            "input_tokens": 10,
            "output_tokens": 5,
            "total_tokens": 15,
            "cache_read_tokens": 0,
            "cache_write_tokens": 0,
            "cache_hit": False,
        },
    }


def tool_turn(calls):
    events = []
    for call in calls:
        args = call.get("arguments", {})
        events.append(
            {
                "type": "tool_call",
                "id": call["id"],
                "name": call["name"],
                "arguments": args,
                "raw_arguments": json.dumps(args, ensure_ascii=False),
                "parse_error": "",
            }
        )
    events.append(usage_event())
    events.append({"type": "done", "finish_reason": "tool_calls"})
    return events


def text_turn(value):
    return [
        {"type": "text_delta", "text": value},
        usage_event(),
        {"type": "done", "finish_reason": "stop"},
    ]


@pytest.fixture
def set_provider():
    old = hub.provider_factory

    def apply(provider):
        hub.provider_factory = lambda profile: provider
        return provider

    yield apply
    hub.provider_factory = old


# ---------------------------------------------------------------------------
# Read scope granularity & persistence
# ---------------------------------------------------------------------------


def test_edit_requires_read_line_range_and_append_does_not_grant_new_lines(api):
    project, _, chapter = make_book(api, body="第一行\n第二行\n第三行")
    pid = project["id"]
    cid = chapter["id"]

    # Only line 1 read: editing line 2 must be rejected.
    ctx = new_ctx(pid)
    read = run_tool(
        api, ctx, "read_entry", {"entry_id": cid, "field": "body", "start_line": 1, "end_line": 1}
    )
    assert read["ok"]
    rejected = run_tool(
        api,
        ctx,
        "edit_entry_text",
        {
            "entry_id": cid,
            "field": "body",
            "old_text": "第二行",
            "new_text": "改二",
        },
    )
    assert not rejected["ok"]
    assert "行范围" in rejected["hint"] or "未读取" in rejected["error"]
    assert entry_body(api, cid) == "第一行\n第二行\n第三行"

    ok_edit = run_tool(
        api,
        ctx,
        "edit_entry_text",
        {"entry_id": cid, "field": "body", "old_text": "第一行", "new_text": "改一"},
        tx=True,
    )
    assert ok_edit["ok"], ok_edit
    assert entry_body(api, cid) == "改一\n第二行\n第三行"

    # Out-of-range read must not grant any coverage.
    ctx_out = new_ctx(pid)
    out = run_tool(
        api, ctx_out, "read_entry", {"entry_id": cid, "field": "body", "start_line": 99}
    )
    assert out["ok"]
    rejected = run_tool(
        api,
        ctx_out,
        "edit_entry_text",
        {"entry_id": cid, "field": "body", "old_text": "第二行", "new_text": "二改"},
    )
    assert not rejected["ok"]

    # Append only preserves old-line coverage; newly appended lines are not read.
    ctx2 = new_ctx(pid)
    assert run_tool(api, ctx2, "read_entry", {"entry_id": cid, "field": "body"})["ok"]
    appended = run_tool(
        api,
        ctx2,
        "write_entry",
        {
            "entry_id": cid,
            "field": "body",
            "mode": "append",
            "text": "第四行",
        },
        tx=True,
    )
    assert appended["ok"], appended
    rejected = run_tool(
        api,
        ctx2,
        "edit_entry_text",
        {"entry_id": cid, "field": "body", "old_text": "第四行", "new_text": "四改"},
    )
    assert not rejected["ok"]
    # Full replacement still needs a fresh complete read after append.
    rejected = run_tool(
        api,
        ctx2,
        "write_entry",
        {"entry_id": cid, "field": "body", "mode": "replace", "text": "整段替换"},
    )
    assert not rejected["ok"]
    assert run_tool(api, ctx2, "read_entry", {"entry_id": cid, "field": "body"})["ok"]
    replaced = run_tool(
        api,
        ctx2,
        "write_entry",
        {"entry_id": cid, "field": "body", "mode": "replace", "text": "整段替换"},
        tx=True,
    )
    assert replaced["ok"], replaced
    assert entry_body(api, cid) == "整段替换"


def test_char_truncated_read_is_not_treated_as_full_read(api):
    project, _, chapter = make_book(api, body="原稿")
    pid = project["id"]
    long_text = "\n".join("第%d行内容%s" % (i, "字" * 120) for i in range(1, 120))
    created = ok(
        api.post(
            f"projects/{pid}/characters",
            json={"title": "长资料", "kind": "character", "content": long_text},
        )
    )
    eid = created["id"]
    ctx = new_ctx(pid)
    read = run_tool(api, ctx, "read_entry", {"entry_id": eid, "field": "content"})
    assert read["ok"]
    assert read["data"]["content_char_truncated"] is True
    assert read["data"]["content_truncated"] is True
    assert read["data"].get("content_next_start_line")
    assert not is_field_read(ctx, _DummyEntry(eid, ctx), "content", require_full=True)
    rejected = run_tool(
        api,
        ctx,
        "write_entry",
        {
            "entry_id": eid,
            "field": "content",
            "mode": "replace",
            "text": "新内容",
        },
    )
    assert not rejected["ok"]


class _DummyEntry:
    def __init__(self, entry_id, ctx):
        self.id = entry_id

        self.fingerprint = ctx.read_tracker.get(entry_id, "")
        self.kind = "character"


def test_read_scopes_roundtrip_and_legacy_tracker_compat():
    ctx = ToolContext(project_id="p", session_id="s", turn_id="t", mode="auto")
    record_read(ctx, "e1", "fp1", field="body", start=1, end=2, total_lines=5, meta=True)
    record_read(ctx, "e1", "fp1", timeline=True)
    record_read(ctx, "e2", "fp2", event_line=True)
    meta = {}
    save_read_state(meta, ctx)
    assert meta["read_tracker"] == {"e1": "fp1", "e2": "fp2"}
    assert "e1" in meta["read_scopes"]

    ctx2 = ToolContext(project_id="p", session_id="s", turn_id="t", mode="auto")
    load_read_state(meta, ctx2)
    assert ctx2.read_tracker == {"e1": "fp1", "e2": "fp2"}
    e1 = _FreshEntry("e1", "fp1")
    e2 = _FreshEntry("e2", "fp2")
    assert is_meta_read(ctx2, e1)
    assert is_timeline_read(ctx2, e1)
    assert is_field_read(ctx2, e1, "body", ranges=[(1, 2)])
    assert not is_field_read(ctx2, e1, "body", ranges=[(3, 3)])
    assert is_event_line_read(ctx2, e2)
    assert not is_meta_read(ctx2, e2)

    # Old persisted sessions only have read_tracker strings: treated as legacy full read.
    legacy_ctx = ToolContext(project_id="p", session_id="s", turn_id="t", mode="auto")
    load_read_state({"read_tracker": {"e3": "fp3"}}, legacy_ctx)
    e3 = _FreshEntry("e3", "fp3")
    assert is_meta_read(legacy_ctx, e3)
    assert is_field_read(legacy_ctx, e3, "body", require_full=True)
    assert is_event_line_read(legacy_ctx, e3)


class _FreshEntry:
    def __init__(self, entry_id, fingerprint, kind="character"):
        self.id = entry_id
        self.fingerprint = fingerprint
        self.kind = kind


# ---------------------------------------------------------------------------
# Timeline / event-line enforcement
# ---------------------------------------------------------------------------


def test_update_timeline_requires_reading_target_chapter(api):
    project, story, chapter = make_book(api, body="开头。")
    pid = project["id"]
    cid = chapter["id"]
    second = ok(
        api.post(
            f"projects/{pid}/outline",
            json={
                "title": "第二章",
                "kind": "chapter",
                "parent": story["id"],
                "content": "",
            },
        )
    )
    ctx = new_ctx(pid)
    rejected = run_tool(
        api,
        ctx,
        "update_timeline",
        {
            "chapter_id": cid,
            "mode": "replace",
            "events": [{"time": "清晨", "event": "出发"}],
        },
        tx=True,
    )
    assert not rejected["ok"]
    assert "read_timeline" in rejected["hint"] or "未读取" in rejected["error"]

    # Invalid explicit range must error rather than silently swap.
    bad = run_tool(
        api, ctx, "read_timeline", {"start_chapter": 2, "end_chapter": 1}
    )
    assert not bad["ok"]
    assert "结束章节不能小于起始章节" in bad["error"]
    assert second["id"]

    # Compact mode no longer duplicates text; non-compact keeps it.
    read = run_tool(api, ctx, "read_timeline", {"chapter_id": cid})
    assert read["ok"]
    assert "text" not in read["data"]["chapters"][0]
    full = run_tool(
        api, ctx, "read_timeline", {"chapter_id": cid, "compact": False}
    )
    assert full["ok"]
    assert "text" in full["data"]["chapters"][0]

    # Out-of-range end marks truncated instead of silently narrowing.
    beyond = run_tool(
        api, ctx, "read_timeline", {"start_chapter": 1, "end_chapter": 99}
    )
    assert beyond["ok"]
    assert beyond["data"]["truncated"] is True
    assert beyond["data"]["total_chapters"] == 2

    saved = run_tool(
        api,
        ctx,
        "update_timeline",
        {
            "chapter_id": cid,
            "mode": "replace",
            "events": [{"time": "清晨", "event": "出发"}],
        },
        tx=True,
    )
    assert saved["ok"], saved

    # World timeline mirror entry is created but hidden from list_entries.
    listed = run_tool(api, ctx, "list_entries", {"kind": "event"})
    assert listed["ok"]
    assert listed["data"]["count"] == 0
    searched = run_tool(api, ctx, "search_book", {"query": "出发"})
    assert searched["ok"]
    assert searched["data"]["count"] >= 1
    # Valid causal boundary still works; later chapter events are filtered.
    bounded = run_tool(
        api,
        ctx,
        "search_book",
        {"query": "出发", "before_chapter_id": second["id"]},
    )
    assert bounded["ok"]
    assert bounded["data"]["count"] >= 1

    # Invalid before_chapter_id fails closed instead of returning unfiltered hits.
    bad_search = run_tool(
        api,
        ctx,
        "search_book",
        {"query": "出发", "before_chapter_id": "missing-chapter"},
    )
    assert not bad_search["ok"]
    assert "章节" in bad_search["error"]


def test_short_event_line_read_scope_isolation_and_preview_text(api):
    project, _, chapter = make_book(
        api, title="短篇回归", body="短篇正文第一段。", mode="short"
    )
    pid = project["id"]
    cid = chapter["id"]

    # read_event_line does not authorize body editing, and read_entry does not
    # authorize event-line updates.
    ctx = new_ctx(pid)
    assert run_tool(api, ctx, "read_event_line")["ok"]
    body_rejected = run_tool(
        api,
        ctx,
        "edit_entry_text",
        {
            "entry_id": cid,
            "field": "body",
            "old_text": "短篇正文第一段。",
            "new_text": "改过",
        },
    )
    assert not body_rejected["ok"]

    ctx2 = new_ctx(pid)
    assert run_tool(api, ctx2, "read_entry", {"entry_id": cid, "field": "body"})["ok"]
    rejected = run_tool(
        api,
        ctx2,
        "update_event_line",
        {"events": [{"title": "开端", "summary": "起"}]},
        tx=True,
    )
    assert not rejected["ok"]

    events = [{"title": "开端", "summary": "起"}, {"title": "转折", "summary": "变"}]
    preview = run_tool(
        api, ctx, "update_event_line", {"events": events}, preview=True
    )
    assert preview["ok"], preview
    assert isinstance(preview["data"]["before"], str)
    assert isinstance(preview["data"]["after"], str)
    assert "开端" in preview["data"]["after"]
    assert preview["data"]["before_events"] == []
    assert len(preview["data"]["after_events"]) == 2

    # Event-line-only structure changes still work after read_event_line.
    saved = run_tool(api, ctx, "update_event_line", {"events": events}, tx=True)
    assert saved["ok"], saved
    assert run_tool(api, ctx, "read_event_line")["ok"]
    preview2 = run_tool(
        api,
        ctx,
        "update_event_line",
        {"events": [{"title": "新开端", "summary": "起"}]},
        preview=True,
    )
    assert preview2["ok"]
    assert "开端" in preview2["data"]["before"]


def test_short_structure_guards_and_preview_validation(api):
    project, _, chapter = make_book(api, title="短篇守卫", body="正文。", mode="short")
    pid = project["id"]
    cid = chapter["id"]
    ctx = new_ctx(pid)
    assert run_tool(api, ctx, "read_entry", {"entry_id": cid, "field": "body"})["ok"]

    # update_entry cannot smuggle meta.events past event-line rules.
    for preview in (True, False):
        res = run_tool(
            api,
            ctx,
            "update_entry",
            {
                "entry_id": cid,
                "meta": {
                    "events": [
                        {
                            "id": "x",
                            "title": "hack",
                            "status": "written",
                            "paragraph_ids": ["p"],
                        }
                    ]
                },
            },
            preview=preview,
            tx=not preview,
        )
        assert not res["ok"]
        assert "短篇的事件线请通过事件线接口" in res["error"]

    # Short projects cannot create structural kinds.
    for kind in ("volume", "chapter", "branch", "scene"):
        res = run_tool(
            api,
            ctx,
            "create_entry",
            {"kind": kind, "title": "非法结构"},
            tx=True,
        )
        assert not res["ok"], kind
        preview_res = run_tool(
            api,
            ctx,
            "create_entry",
            {"kind": kind, "title": "非法结构"},
            preview=True,
        )
        assert not preview_res["ok"], kind

    # create_branch preview and execute share the short-project guard.
    branch_preview = run_tool(
        api,
        ctx,
        "create_branch",
        {
            "fork_chapter_id": cid,
            "title": "分支",
            "chapter_title": "分支章",
        },
        preview=True,
    )
    assert not branch_preview["ok"]
    assert "短篇模式全篇只有一章" in branch_preview["error"]
    branch_exec = run_tool(
        api,
        ctx,
        "create_branch",
        {
            "fork_chapter_id": cid,
            "title": "分支",
            "chapter_title": "分支章",
        },
        tx=True,
    )
    assert not branch_exec["ok"]

    # restore_entry_preview validates state just like restore_entry.
    restore_preview = run_tool(
        api, ctx, "restore_entry", {"entry_id": cid}, preview=True
    )
    assert not restore_preview["ok"]
    assert "条目未删除" in restore_preview["error"]

    # move_entry_preview validates missing target like move_entry.
    move_preview = run_tool(
        api,
        ctx,
        "move_entry",
        {"entry_id": "missing-entry", "position": 1},
        preview=True,
    )
    assert not move_preview["ok"]
    assert "条目不存在" in move_preview["error"]


# ---------------------------------------------------------------------------
# Non-plan submit_plan rejection
# ---------------------------------------------------------------------------


def test_non_plan_modes_hide_and_reject_submit_plan(api):
    for mode in ("ask", "auto"):
        names = {
            item["name"] for item in active_tools_for_mode(DEFAULT_REGISTRY, mode)
        }
        assert "submit_plan" not in names
    assert "submit_plan" in {
        item["name"] for item in active_tools_for_mode(DEFAULT_REGISTRY, "plan")
    }

    from test_agent_loop import create_agent

    ctx = create_agent(
        api,
        mode="auto",
        body="原文一段。",
        user_message="请直接修改。",
        turn_id="turn-submit-plan-auto",
    )
    sid = ctx["sid"]
    provider = FakeProvider(
        [
            tool_turn(
                [
                    {
                        "id": "call_plan",
                        "name": "submit_plan",
                        "arguments": {"summary": "悄悄计划", "steps": ["x"]},
                    }
                ]
            ),
            text_turn("已直接处理。"),
        ]
    )
    result = api.portal.call(
        AgentRunner(
            sid,
            ctx["turn_id"],
            provider_factory=lambda profile: provider,
            max_steps=10,
        ).run
    )
    assert result["status"] == "idle"

    async def load_messages():
        async with Session() as db:
            rows = await db.scalars(
                select(AgentMessage)
                .where(AgentMessage.session_id == sid)
                .order_by(AgentMessage.seq)
            )
            return [fields(row) for row in rows]

    messages = api.portal.call(load_messages)
    assert not [m for m in messages if m["role"] == "plan"]
    tool_results = [
        json.loads(m["content"])
        for m in messages
        if m["role"] == "tool" and m["tool_call_id"] == "call_plan"
    ]
    assert tool_results and tool_results[0]["ok"] is False
    assert "当前模式不支持提交计划" in tool_results[0]["error"]


# ---------------------------------------------------------------------------
# Streaming cancellation
# ---------------------------------------------------------------------------


def test_stop_session_cancels_hanging_stream_and_releases_hub(api, set_provider):
    profile = ok(
        api.post(
            "llm/profiles",
            json={
                "name": "cancel-prof",
                "protocol": "openai",
                "base_url": "https://example.test/v1",
                "model": "fake-model",
                "retries": 0,
            },
        )
    )
    project = ok(
        api.post(
            "projects",
            json={
                "title": "取消流式作品",
                "info": {"default": profile["id"]},
            },
        )
    )
    pid = project["id"]
    entries = ok(api.get("projects/" + pid))["entries"]
    cid = next(e for e in entries if e["kind"] == "chapter")["id"]
    session = ok(
        api.post(
            f"projects/{pid}/agent/sessions",
            json={
                "title": "取消流式会话",
                "mode": "auto",
                "profile_id": profile["id"],
                "active_entry_id": cid,
            },
        )
    )
    sid = session["id"]

    state = {"started": False, "calls": 0}

    class HangingProvider:
        def __init__(self):
            self.model = "fake-model"
            self.context = 32768
            self.s = {"context": 32768, "model": "fake-model"}

        async def stream_turn(
            self, system_blocks, messages, tools, tool_choice="auto"
        ):
            state["calls"] += 1
            if state["calls"] == 1:
                state["started"] = True
                yield {"type": "text_delta", "text": "开始输出"}
                await asyncio.Event().wait()
            else:
                yield {"type": "text_delta", "text": "恢复后完成"}
                yield usage_event()
                yield {"type": "done", "finish_reason": "stop"}

    set_provider(HangingProvider())
    ok(api.post(f"agent/sessions/{sid}/turns", json={"prompt": "开始长输出"}))

    deadline = time.monotonic() + 5.0
    while not state["started"] and time.monotonic() < deadline:
        time.sleep(0.02)
    assert state["started"], "streaming turn never started"

    stopped = ok(api.post(f"agent/sessions/{sid}/stop"))
    assert stopped["status"] == "cancelled"
    assert sid not in hub.running
    after_stop = ok(api.get(f"agent/sessions/{sid}/messages"))
    assert after_stop["session"]["status"] == "cancelled"

    resumed = ok(api.post(f"agent/sessions/{sid}/turns", json={"prompt": "继续"}))
    assert resumed["status"] == "running"
    finished = wait_until(api, sid, {"idle"})
    assert finished["messages"][-1]["content"] == "恢复后完成"


# ---------------------------------------------------------------------------
# Compaction / prompts / router defaults
# ---------------------------------------------------------------------------


def _msg(seq, role, content, *, turn_id="t1", tool_name="", tool_calls=None, meta=None):
    return AgentMessage(
        id=f"m{seq}-{uid()[:6]}",
        project_id="p1",
        session_id="s1",
        seq=seq,
        turn_id=turn_id,
        role=role,
        content=content,
        tool_name=tool_name,
        tool_calls=tool_calls,
        meta=meta,
    )


def test_compact_watermark_ignores_summary_and_transcript_keeps_context():
    old_tool = _msg(2, "tool", "x" * 800, turn_id="old-turn", tool_name="read_entry")
    messages = [
        _msg(1, "user", "旧请求", turn_id="old-turn"),
        old_tool,
        _msg(3, "user", "新请求", turn_id="new-turn"),
        _msg(4, "assistant", "新回复", turn_id="new-turn"),
        _msg(
            5,
            "system_summary",
            "较早摘要",
            turn_id="summary-turn",
        ),
    ]
    assert compute_fold_watermark(messages, keep_recent_turns=1) == 2

    user_msg = _msg(
        6,
        "user",
        "请修改",
        turn_id="t2",
        meta={"context_note": "当前打开条目：entry_id=abc"},
    )
    write_msg = _msg(
        7,
        "tool",
        json.dumps(
            {
                "ok": True,
                "data": {"entry_id": "ch-1"},
                "summary": "已移动章节",
            },
            ensure_ascii=False,
        ),
        turn_id="t2",
        tool_name="move_entry",
    )
    transcript = _transcript_text([user_msg, write_msg])
    assert "当前打开条目：entry_id=abc" in transcript
    summary = _fallback_summary([user_msg, write_msg], "budget")
    assert "move_entry" in summary
    assert "ch-1" in summary

    # Never cut only previous summary rows into the compacted head.
    rows = [
        _msg(1, "system_summary", "旧摘要", turn_id="s"),
        _msg(2, "user", "新问题", turn_id="t2"),
        _msg(3, "assistant", "回答", turn_id="t2"),
    ]
    cut = _safe_cut(rows, keep_tail=2)
    assert not all(m.role == "system_summary" for m in rows[:cut])


def test_assistant_thinking_blocks_survive_provider_conversion():
    from app.agent.compact import message_to_provider_dict

    msg = _msg(
        9,
        "assistant",
        "正文",
        tool_calls=[{"id": "c1", "name": "lookup", "arguments": {"q": "x"}}],
        meta={
            "thinking_blocks": [
                {"type": "thinking", "thinking": "推理", "signature": "sig-1"},
                {"type": "thinking", "thinking": "无签名"},
            ]
        },
    )
    item = message_to_provider_dict(msg, include_reasoning=True)
    assert item["thinking_blocks"] == [
        {"type": "thinking", "thinking": "推理", "signature": "sig-1"}
    ]
    hidden = message_to_provider_dict(msg, include_reasoning=False)
    assert "thinking_blocks" not in hidden


def test_prompt_budget_notices_and_style_entry_ids(api):
    joined = _join_with_budget(["甲" * 80, "乙" * 80], 140)
    assert "已截断" in joined or "省略" in joined
    assert "因摘要预算省略后续" in joined

    project = ok(api.post("projects", json={"title": "提示词测试"}))
    pid = project["id"]

    async def seed_and_build():
        async with write() as db:
            style = Entry(
                id=uid(),
                project_id=pid,
                kind="style",
                title="冷峻短句",
                content="短句为主。",
                position=1,
            )
            db.add(style)
            await db.flush()
            project_row = await db.get(Project, pid)
            session = AgentSession(
                id=uid(),
                project_id=pid,
                title="提示词会话",
                mode="auto",
                status="idle",
            )
            blocks = await build_system_blocks(
                db, project_row, session, include_dynamic=False
            )
            return style.id, blocks

    style_id, blocks = api.portal.call(seed_and_build)
    joined_text = "\n".join(block["text"] for block in blocks)
    assert style_id in joined_text
    assert "冷峻短句" in joined_text


def test_context_limit_reset_uses_profile_default(api):
    profile = ok(
        api.post(
            "llm/profiles",
            json={
                "name": "default-ctx-prof",
                "protocol": "openai",
                "base_url": "https://example.test/v1",
                "model": "gpt-5",
                "context": 65536,
            },
        )
    )
    project = ok(api.post("projects", json={"title": "默认上下文"}))
    created = ok(
        api.post(
            f"projects/{project['id']}/agent/sessions",
            json={
                "title": "自定义上下文",
                "mode": "ask",
                "profile_id": profile["id"],
                "context_limit": 131072,
            },
        )
    )
    sid = created["id"]
    reset = ok(api.patch(f"agent/sessions/{sid}", json={"context_limit": 0}))
    assert reset["context_limit"] == 0
    detail = ok(api.get(f"agent/sessions/{sid}/messages"))
    assert detail["stats"]["context_limit"] == 65536
    assert detail["stats"]["compact_threshold"] == int(65536 * 0.8)


# ---------------------------------------------------------------------------
# Provider thinking/signature round-trip
# ---------------------------------------------------------------------------


def test_anthropic_thinking_signature_roundtrip(monkeypatch):
    from test_provider_tools import collect_turn, make_provider

    provider = make_provider("anthropic")
    messages = [
        {"role": "user", "content": "查一下"},
        {
            "role": "assistant",
            "content": "我来查",
            "thinking_blocks": [
                {"type": "thinking", "thinking": "先想", "signature": "sig-1"}
            ],
            "tool_calls": [
                {"id": "toolu_1", "name": "lookup", "arguments": {"q": "x"}}
            ],
        },
        {"role": "tool", "tool_call_id": "toolu_1", "name": "lookup", "content": "结果"},
    ]
    chunks = [
        {
            "type": "content_block_start",
            "index": 0,
            "content_block": {"type": "thinking", "thinking": ""},
        },
        {
            "type": "content_block_delta",
            "index": 0,
            "delta": {"type": "thinking_delta", "thinking": "再想"},
        },
        {
            "type": "content_block_delta",
            "index": 0,
            "delta": {"type": "signature_delta", "signature": "sig-2"},
        },
        {"type": "content_block_stop", "index": 0},
        {
            "type": "content_block_start",
            "index": 1,
            "content_block": {"type": "text", "text": ""},
        },
        {
            "type": "content_block_delta",
            "index": 1,
            "delta": {"type": "text_delta", "text": "好了"},
        },
        {"type": "content_block_stop", "index": 1},
        {"type": "message_delta", "delta": {"stop_reason": "end_turn"}},
        {"type": "message_stop"},
    ]
    events, captured = collect_turn(
        monkeypatch, provider, chunks, messages=messages, tools=[]
    )
    assistant = captured["body"]["messages"][1]
    assert {
        "type": "thinking",
        "thinking": "先想",
        "signature": "sig-1",
    } in assistant["content"]
    blocks = [e["block"] for e in events if e["type"] == "thinking_block"]
    assert blocks == [
        {"type": "thinking", "thinking": "再想", "signature": "sig-2"}
    ]


def test_gemini_thought_signature_roundtrip(monkeypatch):
    from test_provider_tools import collect_turn, make_provider

    provider = make_provider("gemini", model="models/gemini-2.5-pro")
    messages = [
        {"role": "user", "content": "查一下"},
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [
                {
                    "id": "call_1",
                    "name": "lookup",
                    "arguments": {"q": "x"},
                    "thought_signature": "gem-sig-1",
                }
            ],
        },
        {"role": "tool", "tool_call_id": "call_1", "name": "lookup", "content": "结果"},
    ]
    chunks = [
        {
            "candidates": [
                {
                    "content": {
                        "parts": [
                            {
                                "functionCall": {
                                    "name": "lookup",
                                    "args": {"q": "y"},
                                },
                                "thoughtSignature": "gem-sig-2",
                            }
                        ]
                    }
                }
            ]
        },
        {"candidates": [{"finishReason": "STOP"}]},
    ]
    events, captured = collect_turn(
        monkeypatch, provider, chunks, messages=messages, tools=[]
    )
    assistant_parts = captured["body"]["contents"][1]["parts"]
    assert assistant_parts[0]["functionCall"]["name"] == "lookup"
    assert assistant_parts[0]["thoughtSignature"] == "gem-sig-1"
    calls = [e for e in events if e["type"] == "tool_call"]
    assert calls and calls[0]["thought_signature"] == "gem-sig-2"


def test_stop_during_tool_execution_reconciles_dangling_tool_calls(
    api, set_provider, monkeypatch
):
    profile = ok(
        api.post(
            "llm/profiles",
            json={
                "name": "cancel-tool-prof",
                "protocol": "openai",
                "base_url": "https://example.test/v1",
                "model": "fake-model",
                "retries": 0,
            },
        )
    )
    project = ok(
        api.post(
            "projects",
            json={
                "title": "工具阶段取消作品",
                "info": {"default": profile["id"]},
            },
        )
    )
    pid = project["id"]
    entries = ok(api.get("projects/" + pid))["entries"]
    cid = next(e for e in entries if e["kind"] == "chapter")["id"]
    session = ok(
        api.post(
            f"projects/{pid}/agent/sessions",
            json={
                "title": "工具取消会话",
                "mode": "auto",
                "profile_id": profile["id"],
                "active_entry_id": cid,
            },
        )
    )
    sid = session["id"]

    state = {"tool_started": False, "second_messages": []}
    spec = DEFAULT_REGISTRY.get("read_project")

    async def hanging_read_project(db, ctx):
        state["tool_started"] = True
        await asyncio.Event().wait()

    monkeypatch.setattr(spec, "handler", hanging_read_project)

    class TwoTurnProvider:
        def __init__(self):
            self.model = "fake-model"
            self.context = 32768
            self.s = {"context": 32768, "model": "fake-model"}
            self.calls = 0

        async def stream_turn(
            self, system_blocks, messages, tools, tool_choice="auto"
        ):
            self.calls += 1
            if self.calls == 1:
                for ev in tool_turn(
                    [
                        {"id": "call_hang_1", "name": "read_project", "arguments": {}},
                        {"id": "call_hang_2", "name": "list_entries", "arguments": {}},
                    ]
                ):
                    yield ev
            else:
                state["second_messages"] = [dict(m) for m in messages]
                for ev in text_turn("新轮次成功"):
                    yield ev

    set_provider(TwoTurnProvider())
    ok(api.post(f"agent/sessions/{sid}/turns", json={"prompt": "查一下作品"}))

    deadline = time.monotonic() + 5.0
    while not state["tool_started"] and time.monotonic() < deadline:
        time.sleep(0.02)
    assert state["tool_started"], "tool never started"

    stopped = ok(api.post(f"agent/sessions/{sid}/stop"))
    assert stopped["status"] == "cancelled"
    assert sid not in hub.running
    after_stop = ok(api.get(f"agent/sessions/{sid}/messages"))
    assert after_stop["session"]["status"] == "cancelled"
    tool_ids = [
        m["tool_call_id"] for m in after_stop["messages"] if m["role"] == "tool"
    ]
    assert tool_ids == ["call_hang_1", "call_hang_2"]

    resumed = ok(api.post(f"agent/sessions/{sid}/turns", json={"prompt": "继续下一轮"}))
    assert resumed["status"] == "running"
    finished = wait_until(api, sid, {"idle"})
    assert finished["messages"][-1]["content"] == "新轮次成功"
    roles = [m["role"] for m in state["second_messages"]]
    assert roles == ["user", "assistant", "tool", "tool", "user"]
    assert [
        m["tool_call_id"]
        for m in state["second_messages"]
        if m["role"] == "tool"
    ] == ["call_hang_1", "call_hang_2"]


def test_append_trailing_newline_and_line_clipped_read_scope(api):
    project, _, chapter = make_book(api, body="第一行\n")
    pid = project["id"]
    cid = chapter["id"]

    # Trailing newline: appending lands on line 2, which must NOT be marked read.
    ctx = new_ctx(pid)
    assert run_tool(api, ctx, "read_entry", {"entry_id": cid, "field": "body"})["ok"]
    appended = run_tool(
        api,
        ctx,
        "write_entry",
        {"entry_id": cid, "field": "body", "mode": "append", "text": "追加的第二行"},
        tx=True,
    )
    assert appended["ok"], appended
    assert entry_body(api, cid) == "第一行\n追加的第二行"
    assert ctx.read_scopes[cid]["fields"]["body"]["total_lines"] == 2

    bad_edit = run_tool(
        api,
        ctx,
        "edit_entry_text",
        {
            "entry_id": cid,
            "field": "body",
            "old_text": "追加的第二行",
            "new_text": "偷偷修改",
        },
        tx=True,
    )
    assert not bad_edit["ok"]
    assert entry_body(api, cid) == "第一行\n追加的第二行"

    ok_old_line = run_tool(
        api,
        ctx,
        "edit_entry_text",
        {"entry_id": cid, "field": "body", "old_text": "第一行", "new_text": "改第一行"},
        tx=True,
    )
    assert ok_old_line["ok"], ok_old_line

    # Single super-long line clipped by char budget must NOT grant line coverage.
    long_line = "前" * 6500 + "隐藏尾部标记"
    project2, _, chapter2 = make_book(api, title="超长单行作品", body=long_line)
    ctx2 = new_ctx(project2["id"])
    clipped = run_tool(
        api, ctx2, "read_entry", {"entry_id": chapter2["id"], "field": "body"}
    )
    assert clipped["ok"]
    assert clipped["data"]["body_char_truncated"] is True
    assert "隐藏尾部标记" not in clipped["data"]["body"]
    edit_clipped = run_tool(
        api,
        ctx2,
        "edit_entry_text",
        {
            "entry_id": chapter2["id"],
            "field": "body",
            "old_text": "隐藏尾部标记",
            "new_text": "篡改尾部",
        },
        tx=True,
    )
    assert not edit_clipped["ok"]
    assert entry_body(api, chapter2["id"]) == long_line


def test_subagent_preserves_thinking_blocks_and_isolates_read_scopes(api):
    from app.agent.loop import run_subagent

    project, _, chapter = make_book(api, title="子智能体测试", body="正文第一段")
    pid = project["id"]
    cid = chapter["id"]
    parent_ctx = new_ctx(pid)

    provider = FakeProvider(
        [
            [
                {"type": "reasoning_delta", "text": "先读取章节"},
                {
                    "type": "thinking_block",
                    "block": {
                        "type": "thinking",
                        "thinking": "先读取章节",
                        "signature": "sub-sig-1",
                    },
                },
                {
                    "type": "tool_call",
                    "id": "sub_call_1",
                    "name": "read_entry",
                    "arguments": {"entry_id": cid, "field": "body"},
                    "raw_arguments": json.dumps(
                        {"entry_id": cid, "field": "body"}, ensure_ascii=False
                    ),
                    "parse_error": "",
                },
                usage_event(),
                {"type": "done", "finish_reason": "tool_calls"},
            ],
            text_turn("子智能体汇报完毕"),
        ]
    )

    result = api.portal.call(
        lambda: run_subagent(
            parent_ctx,
            "researcher",
            "核查第一章",
            4,
            provider=provider,
            registry=DEFAULT_REGISTRY,
        )
    )
    assert result["ok"], result
    assert len(provider.calls) == 2
    second_msgs = provider.calls[1]["messages"]
    assistant = next(m for m in second_msgs if m["role"] == "assistant")
    assert assistant.get("thinking_blocks") == [
        {"type": "thinking", "thinking": "先读取章节", "signature": "sub-sig-1"}
    ]
    # Subagent reads must not leak into parent_ctx read_scopes/read_tracker.
    assert cid not in parent_ctx.read_scopes
    assert cid not in parent_ctx.read_tracker


def test_update_event_line_clears_stale_content_scope(api):
    project, _, chapter = make_book(api, title="短篇清理内容范围", mode="short")
    pid = project["id"]
    cid = chapter["id"]
    ctx = new_ctx(pid)

    assert run_tool(api, ctx, "read_entry", {"entry_id": cid, "field": "all"})["ok"]
    assert run_tool(api, ctx, "read_event_line", {})["ok"]
    assert "content" in ctx.read_scopes[cid]["fields"]

    updated = run_tool(
        api,
        ctx,
        "update_event_line",
        {
            "events": [
                {"title": "雨夜开场", "summary": "主角推门进入旧书店"},
            ],
            "reason": "建立事件线",
        },
        tx=True,
    )
    assert updated["ok"], updated
    assert ctx.read_scopes[cid]["event_line"] is True
    assert "content" not in ctx.read_scopes[cid]["fields"]
    assert "body" in ctx.read_scopes[cid]["fields"]
