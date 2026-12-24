import asyncio
import inspect
import json
import time

import pytest
from sqlalchemy import func, select
from test_writer import ok

from app.agent.router import hub
from app.db import (
    AgentApproval,
    AgentCheckpoint,
    AgentMessage,
    snapshot,
    write,
)


def settings(context=32768):
    return {
        "name": "fake",
        "protocol": "openai",
        "base_url": "https://example.test/v1",
        "model": "fake-model",
        "context": context,
        "max_tokens": 1024,
        "temperature": 0.2,
        "timeout": 5,
        "retries": 0,
        "concurrency": 1,
        "extra": {},
        "native_json": True,
        "native_tools": True,
    }


def usage_event(total=15, input_tokens=10, output_tokens=5):
    return {
        "type": "usage",
        "usage": {
            "input_tokens": input_tokens,
            "output_tokens": output_tokens,
            "total_tokens": total,
            "cache_read_tokens": 0,
            "cache_write_tokens": 0,
            "cache_hit": False,
        },
    }


def text_turn(text_value, reasoning="", with_usage=True):
    events = []
    if reasoning:
        events.append({"type": "reasoning_delta", "text": reasoning})
    events.append({"type": "text_delta", "text": text_value})
    if with_usage:
        events.append(usage_event())
    events.append({"type": "done", "finish_reason": "stop"})
    return events


def tool_turn(calls, reasoning="", with_usage=True):
    events = []
    if reasoning:
        events.append({"type": "reasoning_delta", "text": reasoning})
    for call in calls:
        events.append(
            {
                "type": "tool_call",
                "id": call["id"],
                "name": call["name"],
                "arguments": call.get("arguments", {}),
                "raw_arguments": json.dumps(
                    call.get("arguments", {}), ensure_ascii=False
                ),
                "parse_error": call.get("parse_error", ""),
            }
        )
    if with_usage:
        events.append(usage_event())
    events.append({"type": "done", "finish_reason": "tool_calls"})
    return events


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
        assert self.turns, "FakeProvider received an unexpected call"
        turn = self.turns.pop(0)
        if callable(turn):
            turn = turn(
                system_blocks=system_blocks,
                messages=messages,
                tools=tools,
                tool_choice=tool_choice,
            )
        if inspect.isawaitable(turn):
            turn = await turn
        if hasattr(turn, "__aiter__"):
            async for event in turn:
                yield event
        else:
            for event in turn:
                yield event


@pytest.fixture
def set_provider():
    old = hub.provider_factory

    def apply(provider):
        hub.provider_factory = lambda profile: provider
        return provider

    yield apply
    hub.provider_factory = old


def setup_book(api, *, title="Agent API 测试", body=None):
    profile = ok(
        api.post(
            "llm/profiles",
            json={
                "name": "fake",
                "protocol": "compatible",
                "model": "fake-model",
                "base_url": "http://localhost/v1",
            },
        )
    )
    project = ok(
        api.post(
            "projects",
            json={"title": title, "info": {"default": profile["id"]}},
        )
    )
    pid = project["id"]
    entries = ok(api.get("projects/" + pid))["entries"]
    chapter = next(item for item in entries if item["kind"] == "chapter")
    if body is not None:
        chapter = ok(
            api.patch(
                "chapters/" + chapter["id"],
                json={"rev": chapter["rev"], "body": body},
            )
        )
    return {
        "pid": pid,
        "cid": chapter["id"],
        "chapter": chapter,
        "profile_id": profile["id"],
    }


def create_session(api, ctx, **overrides):
    payload = {
        "title": "测试会话",
        "mode": "auto",
        "active_entry_id": ctx["cid"],
        "profile_id": ctx["profile_id"],
    }
    payload.update(overrides)
    return ok(api.post(f"projects/{ctx['pid']}/agent/sessions", json=payload))


def session_snapshot(api, sid):
    return ok(api.get(f"agent/sessions/{sid}/messages"))


def wait_until(api, sid, statuses, timeout=6.0):
    deadline = time.monotonic() + timeout
    last = None
    while time.monotonic() < deadline:
        last = session_snapshot(api, sid)
        if last["session"]["status"] in statuses and sid not in hub.running:
            return last
        time.sleep(0.02)
    state = last["session"]["status"] if last else None
    pytest.fail(
        f"session {sid} did not reach {statuses}; status={state}, "
        f"running={sid in hub.running}"
    )


def seed_session_children(api, pid, sid):
    async def run():
        async with write() as db:
            db.add(
                AgentMessage(
                    project_id=pid,
                    session_id=sid,
                    seq=0,
                    turn_id="seed-turn",
                    role="user",
                    content="seed",
                )
            )
            db.add(
                AgentApproval(
                    project_id=pid,
                    session_id=sid,
                    turn_id="seed-turn",
                    tool_call_id="seed-call",
                    tool_name="edit_entry_text",
                    arguments={},
                    preview={},
                )
            )
            db.add(
                AgentCheckpoint(
                    project_id=pid,
                    session_id=sid,
                    turn_id="seed-turn",
                    snapshots=[],
                    timeline_snapshots=[],
                )
            )

    api.portal.call(run)


def child_counts(api, sid):
    async def run():
        async with snapshot() as db:
            return {
                "approvals": await db.scalar(
                    select(func.count())
                    .select_from(AgentApproval)
                    .where(AgentApproval.session_id == sid)
                ),
                "checkpoints": await db.scalar(
                    select(func.count())
                    .select_from(AgentCheckpoint)
                    .where(AgentCheckpoint.session_id == sid)
                ),
                "messages": await db.scalar(
                    select(func.count())
                    .select_from(AgentMessage)
                    .where(AgentMessage.session_id == sid)
                ),
            }

    return api.portal.call(run)


def seed_history(api, pid, sid, count=12):
    async def run():
        async with write() as db:
            for index in range(count):
                role = "user" if index % 2 == 0 else "assistant"
                db.add(
                    AgentMessage(
                        project_id=pid,
                        session_id=sid,
                        seq=index,
                        turn_id=f"old-{index // 2}",
                        role=role,
                        content=f"历史消息 {index}：" + "旧内容" * 200,
                    )
                )

    api.portal.call(run)


def test_session_crud(api):
    ctx = setup_book(api)
    base = f"projects/{ctx['pid']}/agent/sessions"
    first = ok(
        api.post(
            base,
            json={
                "title": "会话 A",
                "mode": "ask",
                "active_entry_id": ctx["cid"],
                "profile_id": ctx["profile_id"],
            },
        )
    )
    second = ok(
        api.post(
            base,
            json={
                "title": "会话 B",
                "mode": "auto",
                "profile_id": ctx["profile_id"],
            },
        )
    )
    listed = ok(api.get(base))
    assert {item["id"] for item in listed} >= {first["id"], second["id"]}
    assert next(item for item in listed if item["id"] == first["id"])[
        "active_entry_id"
    ] == ctx["cid"]

    patched = ok(
        api.patch(
            f"agent/sessions/{first['id']}",
            json={"title": "重命名会话", "mode": "auto"},
        )
    )
    assert patched["title"] == "重命名会话"
    assert patched["mode"] == "auto"

    archived = ok(
        api.patch(
            f"agent/sessions/{first['id']}", json={"archived": True}
        )
    )
    assert archived["archived"] is True
    default_ids = {item["id"] for item in ok(api.get(base))}
    assert first["id"] not in default_ids
    assert second["id"] in default_ids
    all_ids = {
        item["id"]
        for item in ok(api.get(base, params={"include_archived": True}))
    }
    assert {first["id"], second["id"]} <= all_ids

    seed_session_children(api, ctx["pid"], first["id"])
    removed = ok(api.delete(f"agent/sessions/{first['id']}"))
    assert removed == {"ok": True}
    assert api.get(f"agent/sessions/{first['id']}/messages").status_code == 404
    assert child_counts(api, first["id"]) == {
        "approvals": 0,
        "checkpoints": 0,
        "messages": 0,
    }
    remaining_ids = {
        item["id"]
        for item in ok(api.get(base, params={"include_archived": True}))
    }
    assert first["id"] not in remaining_ids


def test_auto_turn_messages_and_rewind(api, set_provider):
    ctx = setup_book(
        api, body="第一段原文\n第二段保持不变", title="自动模式接口测试"
    )
    cid = ctx["cid"]
    provider = FakeProvider(
        [
            tool_turn(
                [
                    {
                        "id": "call_read",
                        "name": "read_entry",
                        "arguments": {"entry_id": cid, "field": "body"},
                    }
                ]
            ),
            tool_turn(
                [
                    {
                        "id": "call_edit",
                        "name": "edit_entry_text",
                        "arguments": {
                            "entry_id": cid,
                            "field": "body",
                            "old_text": "第一段原文",
                            "new_text": "第一段雨声敲窗",
                            "reason": "增强画面感",
                        },
                    }
                ]
            ),
            text_turn("已完成修改。"),
        ]
    )
    set_provider(provider)
    session = ok(
        api.post(
            f"projects/{ctx['pid']}/agent/sessions",
            json={
                "mode": "auto",
                "active_entry_id": cid,
                "profile_id": ctx["profile_id"],
            },
        )
    )
    sid = session["id"]
    assert session["title"] == "新会话"
    prompt = "把第一段改得更有画面感并保持第二段不变"
    started = ok(
        api.post(
            f"agent/sessions/{sid}/turns",
            json={"prompt": prompt},
        )
    )
    assert started["status"] == "running"
    assert started["turn_id"]
    assert started["session"]["status"] == "running"
    assert started["session"]["title"] == prompt.strip()[:24]
    assert started["session"]["turn_count"] == 1
    assert started["session"]["mode"] == "auto"

    data = wait_until(api, sid, {"idle"})
    assert data["session"]["status"] == "idle"
    assert data["pending_approvals"] == []
    messages = data["messages"]
    assert messages[0]["role"] == "user"
    assert messages[0]["content"] == prompt
    assert messages[0]["turn_id"] == started["turn_id"]
    assert any(
        item["role"] == "tool" and item["tool_name"] == "read_entry"
        for item in messages
    )
    assert any(
        item["role"] == "tool" and item["tool_name"] == "edit_entry_text"
        for item in messages
    )
    assert messages[-1]["role"] == "assistant"
    assert messages[-1]["content"] == "已完成修改。"
    assert all("compacted" in item for item in messages)

    entry = ok(api.get("chapters/" + cid))
    assert entry["body"] == "第一段雨声敲窗\n第二段保持不变"

    checkpoints = data["checkpoints"]
    assert len(checkpoints) >= 1
    checkpoint = checkpoints[0]
    assert checkpoint["restored"] is False
    rewound = ok(api.post(f"agent/checkpoints/{checkpoint['id']}/rewind"))
    assert rewound["ok"] is True
    assert rewound["checkpoint_id"] == checkpoint["id"]
    assert any(
        item["entry_id"] == cid and item["action"] == "restored"
        for item in rewound["restored_entries"]
    )
    entry = ok(api.get("chapters/" + cid))
    assert entry["body"] == "第一段原文\n第二段保持不变"
    assert (
        api.post(f"agent/checkpoints/{checkpoint['id']}/rewind").status_code
        == 409
    )
    after = session_snapshot(api, sid)
    assert next(
        item for item in after["checkpoints"] if item["id"] == checkpoint["id"]
    )["restored"] is True


def test_ask_mode_approve_resumes_turn(api, set_provider):
    ctx = setup_book(
        api, body="第一段原文\n第二段保持不变", title="审批通过测试"
    )
    cid = ctx["cid"]
    provider = FakeProvider(
        [
            tool_turn(
                [
                    {
                        "id": "call_read",
                        "name": "read_entry",
                        "arguments": {"entry_id": cid, "field": "body"},
                    }
                ]
            ),
            tool_turn(
                [
                    {
                        "id": "call_edit",
                        "name": "edit_entry_text",
                        "arguments": {
                            "entry_id": cid,
                            "field": "body",
                            "old_text": "第一段原文",
                            "new_text": "第一段修改后",
                        },
                    }
                ]
            ),
            text_turn("已按批准完成修改。"),
        ]
    )
    set_provider(provider)
    session = create_session(api, ctx, mode="ask", title="确认会话")
    sid = session["id"]
    started = ok(
        api.post(
            f"agent/sessions/{sid}/turns",
            json={"prompt": "把第一段改掉。"},
        )
    )
    data = wait_until(api, sid, {"awaiting_approval"})
    assert data["session"]["status"] == "awaiting_approval"
    assert len(data["pending_approvals"]) == 1
    approval = data["pending_approvals"][0]
    assert approval["tool_name"] == "edit_entry_text"
    assert approval["status"] == "pending"
    assert approval["preview"]["after"] == "第一段修改后\n第二段保持不变"
    assert ok(api.get("chapters/" + cid))["body"] == (
        "第一段原文\n第二段保持不变"
    )

    blocked_turn = api.post(
        f"agent/sessions/{sid}/turns", json={"prompt": "再来一次"}
    )
    assert blocked_turn.status_code == 409
    assert blocked_turn.json()["detail"] == "当前会话正在执行或等待审批"
    blocked_continue = api.post(
        f"agent/sessions/{sid}/continue", json={"extra_steps": 1}
    )
    assert blocked_continue.status_code == 409

    decision = ok(
        api.post(
            f"agent/approvals/{approval['id']}/decide",
            json={"decision": "approve"},
        )
    )
    assert decision["ok"] is True
    assert decision["ready_to_resume"] is True
    assert decision["decision"] == "approve"
    assert decision["results"] and decision["results"][0]["ok"] is True

    final = wait_until(api, sid, {"idle"})
    assert final["pending_approvals"] == []
    assert ok(api.get("chapters/" + cid))["body"] == (
        "第一段修改后\n第二段保持不变"
    )
    edit_messages = [
        item
        for item in final["messages"]
        if item["role"] == "tool" and item["tool_call_id"] == "call_edit"
    ]
    assert len(edit_messages) == 1
    assert json.loads(edit_messages[0]["content"])["ok"] is True
    assert final["messages"][-1]["role"] == "assistant"
    assert final["messages"][-1]["content"] == "已按批准完成修改。"
    assert final["messages"][-1]["turn_id"] == started["turn_id"]
    again = api.post(
        f"agent/approvals/{approval['id']}/decide",
        json={"decision": "approve"},
    )
    assert again.status_code == 409


def test_ask_mode_reject_resumes_turn(api, set_provider):
    ctx = setup_book(
        api, body="第一段原文\n第二段保持不变", title="审批拒绝测试"
    )
    cid = ctx["cid"]
    provider = FakeProvider(
        [
            tool_turn(
                [
                    {
                        "id": "call_read",
                        "name": "read_entry",
                        "arguments": {"entry_id": cid, "field": "body"},
                    }
                ]
            ),
            tool_turn(
                [
                    {
                        "id": "call_edit",
                        "name": "edit_entry_text",
                        "arguments": {
                            "entry_id": cid,
                            "field": "body",
                            "old_text": "第一段原文",
                            "new_text": "第一段修改后",
                        },
                    }
                ]
            ),
            text_turn("明白，将保留原文。"),
        ]
    )
    set_provider(provider)
    session = create_session(api, ctx, mode="ask", title="拒绝会话")
    sid = session["id"]
    ok(
        api.post(
            f"agent/sessions/{sid}/turns",
            json={"prompt": "改写第一段。"},
        )
    )
    data = wait_until(api, sid, {"awaiting_approval"})
    approval = data["pending_approvals"][0]
    decision = ok(
        api.post(
            f"agent/approvals/{approval['id']}/decide",
            json={"decision": "reject", "note": "请保留原对话"},
        )
    )
    assert decision["ready_to_resume"] is True
    assert decision["decision"] == "reject"
    assert decision["results"] and decision["results"][0]["ok"] is False
    assert decision["results"][0]["data"]["status"] == "rejected"

    final = wait_until(api, sid, {"idle"})
    assert final["pending_approvals"] == []
    assert ok(api.get("chapters/" + cid))["body"] == (
        "第一段原文\n第二段保持不变"
    )
    edit_messages = [
        item
        for item in final["messages"]
        if item["role"] == "tool" and item["tool_call_id"] == "call_edit"
    ]
    assert len(edit_messages) == 1
    payload = json.loads(edit_messages[0]["content"])
    assert payload["ok"] is False
    assert payload["data"]["status"] == "rejected"
    assert final["messages"][-1]["role"] == "assistant"
    assert final["messages"][-1]["content"] == "明白，将保留原文。"


def test_stop_running_turn_and_conflict_guards(api, set_provider):
    ctx = setup_book(api, title="停止测试")

    async def slow_turn(**kwargs):
        await asyncio.sleep(0.15)
        for event in tool_turn(
            [
                {
                    "id": "call_slow_read",
                    "name": "read_entry",
                    "arguments": {"entry_id": ctx["cid"], "field": "body"},
                }
            ]
        ):
            yield event

    provider = FakeProvider([slow_turn])
    set_provider(provider)
    session = create_session(api, ctx)
    sid = session["id"]
    started = ok(
        api.post(
            f"agent/sessions/{sid}/turns",
            json={"prompt": "慢速任务", "max_steps": 3},
        )
    )
    assert started["status"] == "running"
    conflict_turn = api.post(
        f"agent/sessions/{sid}/turns", json={"prompt": "并发任务"}
    )
    assert conflict_turn.status_code == 409
    assert conflict_turn.json()["detail"] == "当前会话正在执行或等待审批"
    assert (
        api.post(
            f"agent/sessions/{sid}/continue", json={"extra_steps": 1}
        ).status_code
        == 409
    )
    assert api.post(f"agent/sessions/{sid}/compact").status_code == 409

    stopped = ok(api.post(f"agent/sessions/{sid}/stop"))
    assert stopped == {"ok": True, "status": "cancelled"}
    data = wait_until(api, sid, {"cancelled"})
    assert data["session"]["status"] == "cancelled"
    assert data["messages"][0]["content"] == "慢速任务"


def test_compact_endpoint_manual_and_skipped(api, set_provider):
    ctx = setup_book(api, title="压缩接口测试")
    provider = FakeProvider([text_turn("较早对话摘要：继续润色第一章。")])
    set_provider(provider)
    session = create_session(api, ctx)
    sid = session["id"]
    seed_history(api, ctx["pid"], sid, 12)

    compacted = ok(api.post(f"agent/sessions/{sid}/compact"))
    assert compacted["ok"] is True
    assert "skipped" not in compacted
    assert compacted["summary_message_id"]
    assert compacted["covers_until_seq"] >= 0
    assert compacted["saved_tokens"] > 0
    assert len(provider.calls) == 1
    assert provider.calls[0]["tool_choice"] == "none"
    assert provider.calls[0]["tools"] == []

    data = session_snapshot(api, sid)
    summaries = [
        item for item in data["messages"] if item["role"] == "system_summary"
    ]
    assert len(summaries) == 1
    assert summaries[0]["content"] == "较早对话摘要：继续润色第一章。"
    assert summaries[0]["meta"]["compact_boundary"] is True
    assert summaries[0]["meta"]["reason"] == "manual"
    assert any(item["compacted"] for item in data["messages"])

    small = create_session(api, ctx, title="短会话")
    small_sid = small["id"]
    seed_history(api, ctx["pid"], small_sid, 2)
    skipped = ok(api.post(f"agent/sessions/{small_sid}/compact"))
    assert skipped == {"ok": True, "skipped": True, "saved_tokens": 0}
    assert len(provider.calls) == 1


def test_continue_paused_turn(api, set_provider):
    ctx = setup_book(api, title="继续执行接口测试")
    cid = ctx["cid"]
    provider = FakeProvider(
        [
            tool_turn(
                [
                    {
                        "id": "call_read",
                        "name": "read_entry",
                        "arguments": {"entry_id": cid, "field": "body"},
                    }
                ]
            ),
            text_turn("继续完成。"),
        ]
    )
    set_provider(provider)
    session = create_session(api, ctx)
    sid = session["id"]
    started = ok(
        api.post(
            f"agent/sessions/{sid}/turns",
            json={"prompt": "先读取再继续", "max_steps": 1},
        )
    )
    paused = wait_until(api, sid, {"paused"})
    assert paused["session"]["status"] == "paused"
    assert any(
        item["role"] == "tool" and item["tool_name"] == "read_entry"
        for item in paused["messages"]
    )

    continued = ok(
        api.post(
            f"agent/sessions/{sid}/continue", json={"extra_steps": 2}
        )
    )
    assert continued["status"] == "running"
    assert continued["turn_id"] == started["turn_id"]
    final = wait_until(api, sid, {"idle"})
    assert final["messages"][-1]["role"] == "assistant"
    assert final["messages"][-1]["content"] == "继续完成。"
    assert final["messages"][-1]["turn_id"] == started["turn_id"]


def test_events_sse_connected_and_turn_events(api, set_provider):
    ctx = setup_book(api, title="SSE 测试")
    provider = FakeProvider([text_turn("流式完成测试")])
    set_provider(provider)
    session = create_session(api, ctx)
    sid = session["id"]

    with api.stream("GET", f"agent/sessions/{sid}/events") as response:
        assert response.status_code == 200
        assert response.headers["content-type"].startswith("text/event-stream")
        assert response.headers.get("cache-control") == "no-cache"
        lines = response.iter_lines()

        def next_event():
            for line in lines:
                if line.startswith("data: "):
                    return json.loads(line[6:])
            return None

        connected = next_event()
        assert connected == {
            "type": "connected",
            "session_id": sid,
            "status": "idle",
        }
        ok(api.post(f"agent/sessions/{sid}/turns", json={"prompt": "流式测试"}))
        received = []
        deadline = time.monotonic() + 6.0
        while time.monotonic() < deadline:
            event = next_event()
            assert event is not None
            received.append(event)
            if event.get("type") == "turn_done":
                break
        assert any(
            item.get("type") == "text_delta"
            and item.get("text") == "流式完成测试"
            for item in received
        )
        assert received[-1]["type"] == "turn_done"
        assert received[-1]["status"] == "idle"

    assert not hub.subscribers.get(sid)
