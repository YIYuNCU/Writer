"""Independent adversarial QA suite for the M1-M5 writing agent.

This file is intentionally self-contained and does not mutate production code.
Each test creates its own book/session state so cases remain independent even
though the test storage directory is shared across the process.
"""

import asyncio
import contextlib
import inspect
import json
import time

import httpx
import pytest
from sqlalchemy import func, select, text
from test_writer import ok

from app import providers, tasks
from app import scheduler as scheduler_module
from app.agent.compact import compact_session, prepare_provider_messages
from app.agent.loop import AgentRunner
from app.agent.router import hub
from app.agent.tools import DEFAULT_REGISTRY
from app.agent.types import ToolContext
from app.db import (
    AgentApproval,
    AgentCheckpoint,
    AgentMessage,
    AgentSession,
    Entry,
    Session,
    fields,
    snapshot,
    uid,
    write,
)

# ---------------------------------------------------------------------------
# Shared test doubles and helpers
# ---------------------------------------------------------------------------


def create_profile(api, protocol="openai", **overrides):
    payload = {
        "name": "qa-fake",
        "protocol": protocol,
        "model": "fake-model",
        "base_url": "https://example.test/v1",
        "retries": 0,
    }
    payload.update(overrides)
    return ok(api.post("llm/profiles", json=payload))


def setup_book(api, *, title="QA 独立测试作品", body=None, profile=None, protocol="openai"):
    if profile is None:
        profile = create_profile(api, protocol=protocol)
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
        "profile": profile,
    }


def create_session(
    api,
    ctx,
    *,
    mode="auto",
    title="QA 会话",
    active_entry_id=None,
    profile_id=None,
):
    payload = {
        "title": title,
        "mode": mode,
        "active_entry_id": ctx["cid"] if active_entry_id is None else active_entry_id,
        "profile_id": profile_id or ctx["profile_id"],
    }
    return ok(api.post(f"projects/{ctx['pid']}/agent/sessions", json=payload))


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
        arguments = call.get("arguments", {})
        events.append(
            {
                "type": "tool_call",
                "id": call["id"],
                "name": call["name"],
                "arguments": arguments,
                "raw_arguments": json.dumps(arguments, ensure_ascii=False),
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


def run_runner(api, runner):
    return api.portal.call(runner.run)


@pytest.fixture
def set_provider():
    old = hub.provider_factory

    def apply(provider):
        hub.provider_factory = lambda profile: provider
        return provider

    yield apply
    hub.provider_factory = old


def get_session(api, sid):
    async def run():
        async with Session() as db:
            row = await db.get(AgentSession, sid)
            return fields(row) if row else None

    return api.portal.call(run)


def get_entry(api, cid):
    async def run():
        async with Session() as db:
            row = await db.get(Entry, cid)
            return fields(row) if row else None

    return api.portal.call(run)


def list_messages(api, sid):
    async def run():
        async with Session() as db:
            rows = list(
                await db.scalars(
                    select(AgentMessage)
                    .where(AgentMessage.session_id == sid)
                    .order_by(AgentMessage.seq, text("rowid"))
                )
            )
            return [fields(row) for row in rows]

    return api.portal.call(run)


def list_approvals(api, sid):
    async def run():
        async with Session() as db:
            rows = list(
                await db.scalars(
                    select(AgentApproval)
                    .where(AgentApproval.session_id == sid)
                    .order_by(AgentApproval.created, text("rowid"))
                )
            )
            return [fields(row) for row in rows]

    return api.portal.call(run)


def append_user_message(api, sid, pid, turn_id, content):
    async def run():
        async with write() as db:
            max_seq = await db.scalar(
                select(func.max(AgentMessage.seq)).where(
                    AgentMessage.session_id == sid
                )
            )
            seq = int(max_seq if max_seq is not None else -1) + 1
            db.add(
                AgentMessage(
                    project_id=pid,
                    session_id=sid,
                    seq=seq,
                    turn_id=turn_id,
                    role="user",
                    content=content,
                )
            )

    api.portal.call(run)


def parse_tool_results(messages):
    results = []
    for msg in messages:
        if msg["role"] != "tool":
            continue
        try:
            payload = json.loads(msg["content"])
        except ValueError:
            payload = {}
        results.append((msg["tool_call_id"], msg["tool_name"], payload))
    return results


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


def execute_tool(api, pid, name, arguments, *, preview=False, mode="auto"):
    async def run():
        async with snapshot() as db:
            ctx = ToolContext(
                project_id=pid,
                session_id="qa-session",
                turn_id="qa-turn",
                mode=mode,
            )
            return await DEFAULT_REGISTRY.execute(
                db, ctx, name, arguments, preview=preview
            )

    return api.portal.call(run)


def fts_entry_ids(api, query):
    async def run():
        async with snapshot() as db:
            phrase = '"' + query.replace('"', '""') + '"'
            result = await db.execute(
                text(
                    "SELECT entry_id FROM entries_fts "
                    "WHERE entries_fts MATCH :q"
                ),
                {"q": phrase},
            )
            return {row[0] for row in result}

    return api.portal.call(run)


# ---------------------------------------------------------------------------
# Mock HTTP provider helpers (real Provider protocol compliance)
# ---------------------------------------------------------------------------


def sse_text(text_value, reasoning="", finish="stop"):
    chunks = []
    if reasoning:
        chunks.append(
            {
                "choices": [
                    {
                        "delta": {
                            "role": "assistant",
                            "reasoning_content": reasoning,
                        }
                    }
                ]
            }
        )
    if text_value:
        chunks.append({"choices": [{"delta": {"content": text_value}}]})
    chunks.append({"choices": [{"delta": {}, "finish_reason": finish}]})
    chunks.append(
        {
            "choices": [],
            "usage": {
                "prompt_tokens": 12,
                "completion_tokens": 6,
                "total_tokens": 18,
            },
        }
    )
    payload = "".join(
        "data: " + json.dumps(chunk, ensure_ascii=False) + "\n\n" for chunk in chunks
    )
    return payload + "data: [DONE]\n\n"


def sse_tool_calls(calls, reasoning=""):
    chunks = []
    if reasoning:
        chunks.append(
            {
                "choices": [
                    {
                        "delta": {
                            "role": "assistant",
                            "reasoning_content": reasoning,
                        }
                    }
                ]
            }
        )
    tool_calls = []
    for index, call in enumerate(calls):
        raw = call["arguments"]
        if not isinstance(raw, str):
            raw = json.dumps(raw, ensure_ascii=False)
        tool_calls.append(
            {
                "index": index,
                "id": call["id"],
                "type": "function",
                "function": {"name": call["name"], "arguments": raw},
            }
        )
    chunks.append({"choices": [{"delta": {"tool_calls": tool_calls}}]})
    chunks.append({"choices": [{"delta": {}, "finish_reason": "tool_calls"}]})
    chunks.append(
        {
            "choices": [],
            "usage": {
                "prompt_tokens": 12,
                "completion_tokens": 6,
                "total_tokens": 18,
            },
        }
    )
    payload = "".join(
        "data: " + json.dumps(chunk, ensure_ascii=False) + "\n\n" for chunk in chunks
    )
    return payload + "data: [DONE]\n\n"


def make_mock_transport(responses, captured):
    def handler(request):
        captured.append(json.loads(request.content.decode("utf-8")))
        if not responses:
            raise AssertionError("unexpected extra provider request")
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            text=responses.pop(0),
        )

    return httpx.MockTransport(handler)


def assistant_by_call_id(body):
    mapping = {}
    for msg in body.get("messages", []):
        if msg.get("role") != "assistant":
            continue
        for call in msg.get("tool_calls") or []:
            mapping[call["id"]] = msg
    return mapping


def assert_valid_provider_sequence(messages):
    """Reject orphan tool rows and dangling assistant tool calls."""
    pending = set()
    for index, msg in enumerate(messages):
        role = msg.get("role")
        if role == "assistant":
            assert not pending, (
                f"assistant at {index} appeared before previous tool results"
            )
            calls = msg.get("tool_calls") or []
            pending = {call.get("id") for call in calls}
        elif role == "tool":
            assert pending, f"orphan tool message at index {index}: {msg}"
            assert msg.get("tool_call_id") in pending, (
                f"tool message at {index} has unmatched id {msg.get('tool_call_id')}"
            )
            pending.discard(msg.get("tool_call_id"))
        else:
            assert not pending, (
                f"dangling assistant tool calls before index {index}: {pending}"
            )
            pending = set()
    assert not pending, f"dangling assistant tool calls at end: {pending}"


# ---------------------------------------------------------------------------
# 1. DeepSeek thinking-mode reasoning_content protocol across rounds
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("protocol", ["openai", "compatible"])
def test_reasoning_content_same_turn_and_cross_turn_omission(api, monkeypatch, protocol):
    profile = create_profile(api, protocol=protocol)
    ctx = setup_book(
        api,
        title=f"推理协议-{protocol}",
        body="原文内容",
        profile=profile,
    )
    cid = ctx["cid"]
    session = create_session(api, ctx, mode="auto", title="推理协议会话")
    sid = session["id"]
    append_user_message(api, sid, ctx["pid"], "turn-1", "第一轮：读取并检索")

    responses = [
        sse_tool_calls(
            [
                {
                    "id": "call_t1",
                    "name": "read_entry",
                    "arguments": {"entry_id": cid, "field": "body"},
                }
            ],
            reasoning="第一轮思考A",
        ),
        sse_tool_calls(
            [
                {
                    "id": "call_t2",
                    "name": "search_book",
                    "arguments": {"query": "原文内容"},
                }
            ],
            reasoning="第一轮思考B",
        ),
        sse_text("第一轮完成", reasoning="第一轮思考C"),
        sse_tool_calls(
            [{"id": "call_t3", "name": "list_entries", "arguments": {}}],
            reasoning="第二轮思考A",
        ),
        sse_text("第二轮完成", reasoning="第二轮思考B"),
    ]
    captured = []

    async def main():
        async with httpx.AsyncClient(
            transport=make_mock_transport(responses, captured)
        ) as client:
            monkeypatch.setattr(providers, "_shared_client", lambda: client)
            first = await AgentRunner(
                sid, "turn-1", max_steps=10
            ).run()
            assert first["status"] == "idle"
            async with write() as db:
                max_seq = await db.scalar(
                    select(func.max(AgentMessage.seq)).where(
                        AgentMessage.session_id == sid
                    )
                )
                db.add(
                    AgentMessage(
                        project_id=ctx["pid"],
                        session_id=sid,
                        seq=int(max_seq if max_seq is not None else -1) + 1,
                        turn_id="turn-2",
                        role="user",
                        content="第二轮：列出条目",
                    )
                )
            second = await AgentRunner(
                sid, "turn-2", max_steps=10
            ).run()
            return first, second

    first, second = api.portal.call(main)
    assert first["status"] == "idle"
    assert second["status"] == "idle"
    assert len(captured) == 5
    assert responses == []

    # Same user turn, request 2: prior assistant tool call keeps reasoning.
    second_req = assistant_by_call_id(captured[1])
    assert second_req["call_t1"]["reasoning_content"] == "第一轮思考A"
    third_req = assistant_by_call_id(captured[2])
    assert third_req["call_t1"]["reasoning_content"] == "第一轮思考A"
    assert third_req["call_t2"]["reasoning_content"] == "第一轮思考B"

    # New user turn: old reasoning is stripped, new turn reasoning is kept.
    fourth_req = assistant_by_call_id(captured[3])
    assert "reasoning_content" not in fourth_req["call_t1"]
    assert "reasoning_content" not in fourth_req["call_t2"]
    assert "call_t3" not in fourth_req
    assert any(
        msg.get("role") == "user" and msg.get("content") == "第二轮：列出条目"
        for msg in captured[3]["messages"]
    )

    fifth_req = assistant_by_call_id(captured[4])
    assert "reasoning_content" not in fifth_req["call_t1"]
    assert "reasoning_content" not in fifth_req["call_t2"]
    assert fifth_req["call_t3"]["reasoning_content"] == "第二轮思考A"

    # Every request still carries valid tool_call / tool message pairing.
    for body in captured:
        assert_valid_provider_sequence(body["messages"])


# ---------------------------------------------------------------------------
# 2. native_tools=False fallback protocol end-to-end
# ---------------------------------------------------------------------------


def test_compatible_fallback_tool_protocol_end_to_end(api, monkeypatch):
    profile = create_profile(
        api, protocol="compatible", native_tools=False
    )
    ctx = setup_book(
        api,
        title="协议降级闭环",
        body="原始句子\n其余保持不变",
        profile=profile,
    )
    cid = ctx["cid"]
    session = create_session(api, ctx, mode="auto", title="协议降级会话")
    sid = session["id"]
    turn_id = "turn-fallback"
    append_user_message(api, sid, ctx["pid"], turn_id, "请精确润色句子")

    def block(name, arguments):
        payload = json.dumps(
            {"name": name, "arguments": arguments}, ensure_ascii=False
        )
        return f"<tool_call>{payload}</tool_call>"

    responses = [
        sse_text("先读取章节。\n" + block("read_entry", {"entry_id": cid, "field": "body"})),
        sse_text(
            block(
                "edit_entry_text",
                {
                    "entry_id": cid,
                    "field": "body",
                    "old_text": "原始句子",
                    "new_text": "润色后的句子",
                    "reason": "增强表达",
                },
            )
        ),
        sse_text("已完成润色，没有残留标签。"),
    ]
    captured = []
    events = []

    async def main():
        async with httpx.AsyncClient(
            transport=make_mock_transport(responses, captured)
        ) as client:
            monkeypatch.setattr(providers, "_shared_client", lambda: client)
            runner = AgentRunner(
                sid, turn_id, emit=events.append, max_steps=10
            )
            return await runner.run()

    result = api.portal.call(main)
    assert result["status"] == "idle"
    assert len(captured) == 3
    assert responses == []

    entry = get_entry(api, cid)
    assert entry["body"] == "润色后的句子\n其余保持不变"

    # Fallback requests must not use native tools/tool roles.
    for body in captured[1:]:
        assert "tools" not in body
        assert "tool_choice" not in body
        assert all(m.get("role") != "tool" for m in body["messages"])
        system_text = "\n".join(
            m.get("content", "")
            for m in body["messages"]
            if m.get("role") == "system"
        )
        assert "<tool_call>" in system_text
        assert "read_entry" in system_text
        assert "edit_entry_text" in system_text

    messages = list_messages(api, sid)
    for msg in messages:
        if msg["role"] == "assistant":
            assert "<tool_call>" not in msg["content"]
            assert "</tool_call>" not in msg["content"]
    streamed = "".join(
        event.get("text", "")
        for event in events
        if event.get("type") == "text_delta"
    )
    assert "<tool_call>" not in streamed
    assert "已完成润色，没有残留标签。" in streamed

    tool_results = parse_tool_results(messages)
    assert [name for _id, name, _payload in tool_results] == [
        "read_entry",
        "edit_entry_text",
    ]
    assert all(payload.get("ok") is True for _i, _n, payload in tool_results)
    assert messages[-1]["role"] == "assistant"
    assert messages[-1]["content"] == "已完成润色，没有残留标签。"


# ---------------------------------------------------------------------------
# 3. Broken tool-call arguments JSON self-healing
# ---------------------------------------------------------------------------


def test_broken_tool_arguments_json_self_heals(api, monkeypatch):
    profile = create_profile(api, protocol="openai")
    ctx = setup_book(
        api,
        title="损坏 JSON 自愈",
        body="需要读取的正文",
        profile=profile,
    )
    cid = ctx["cid"]
    session = create_session(api, ctx, mode="auto", title="JSON 自愈会话")
    sid = session["id"]
    turn_id = "turn-bad-json"
    append_user_message(api, sid, ctx["pid"], turn_id, "读取章节正文")

    responses = [
        sse_tool_calls(
            [
                {
                    "id": "call_bad",
                    "name": "read_entry",
                    "arguments": '{"entry_id": "',
                }
            ]
        ),
        sse_tool_calls(
            [
                {
                    "id": "call_fixed",
                    "name": "read_entry",
                    "arguments": {"entry_id": cid, "field": "body"},
                }
            ]
        ),
        sse_text("已修正参数并完成读取。"),
    ]
    captured = []
    events = []

    async def main():
        async with httpx.AsyncClient(
            transport=make_mock_transport(responses, captured)
        ) as client:
            monkeypatch.setattr(providers, "_shared_client", lambda: client)
            runner = AgentRunner(
                sid, turn_id, emit=events.append, max_steps=10
            )
            return await runner.run()

    result = api.portal.call(main)
    assert result["status"] == "idle"
    assert len(captured) == 3
    assert responses == []
    assert get_session(api, sid)["status"] == "idle"
    assert not any(event.get("type") == "error" for event in events)

    messages = list_messages(api, sid)
    results = {
        call_id: payload for call_id, _name, payload in parse_tool_results(messages)
    }
    assert "call_bad" in results
    bad = results["call_bad"]
    assert bad["ok"] is False
    assert bad["error"]
    assert "解析" in bad["error"]
    assert bad["hint"]

    # The second provider request must include the explicit error tool result.
    second_tool_messages = [
        m
        for m in captured[1]["messages"]
        if m.get("role") == "tool" and m.get("tool_call_id") == "call_bad"
    ]
    assert len(second_tool_messages) == 1
    assert "解析失败" in second_tool_messages[0]["content"]

    assert "call_fixed" in results
    fixed = results["call_fixed"]
    assert fixed["ok"] is True
    assert fixed["data"]["entry_id"] == cid
    assert fixed["data"]["body"].strip().startswith("1: 需要读取的正文")
    assert messages[-1]["role"] == "assistant"
    assert messages[-1]["content"] == "已修正参数并完成读取。"


# ---------------------------------------------------------------------------
# 4. Consecutive tool failure circuit breaker
# ---------------------------------------------------------------------------


def test_breaker_stops_unknown_tool_loop(api):
    profile = create_profile(api, protocol="openai")
    ctx = setup_book(api, title="熔断未知工具", profile=profile)
    session = create_session(api, ctx, mode="auto", title="熔断会话一")
    sid = session["id"]
    turn_id = "turn-breaker-unknown"
    append_user_message(api, sid, ctx["pid"], turn_id, "尝试调用不存在工具")

    turns = [
        tool_turn(
            [{"id": f"call_bad_{index}", "name": "no_such_tool", "arguments": {}}]
        )
        for index in range(4)
    ]
    provider = FakeProvider(turns)
    events = []
    result = run_runner(
        api,
        AgentRunner(
            sid,
            turn_id,
            provider_factory=lambda profile: provider,
            emit=events.append,
            max_steps=10,
        ),
    )
    assert result["status"] == "paused"
    assert result["reason"] == "consecutive_errors"
    # Circuit breaker fires on the 3rd consecutive failed step; the 4th turn
    # is never requested (no infinite loop).
    assert len(provider.calls) == 3
    assert len(provider.turns) == 1
    assert get_session(api, sid)["status"] == "paused"
    assert events[-1]["type"] == "turn_done"
    assert events[-1]["status"] == "paused"

    messages = list_messages(api, sid)
    tool_results = parse_tool_results(messages)
    assert len(tool_results) == 3
    assert all(payload["ok"] is False for _i, _n, payload in tool_results)
    last_hint = tool_results[-1][2]["hint"]
    assert "已连续失败 3 次" in last_hint
    assert "停止重复尝试" in last_hint


def test_breaker_stops_repeated_unmatched_edit_old_text(api):
    profile = create_profile(api, protocol="openai")
    ctx = setup_book(
        api,
        title="熔断未匹配替换",
        body="原始内容保持不变",
        profile=profile,
    )
    cid = ctx["cid"]
    session = create_session(api, ctx, mode="auto", title="熔断会话二")
    sid = session["id"]
    turn_id = "turn-breaker-edit"
    append_user_message(api, sid, ctx["pid"], turn_id, "反复尝试替换错误原文")

    turns = [
        tool_turn(
            [
                {
                    "id": "call_read",
                    "name": "read_entry",
                    "arguments": {"entry_id": cid, "field": "body"},
                }
            ]
        )
    ]
    for index in range(4):
        turns.append(
            tool_turn(
                [
                    {
                        "id": f"call_edit_{index}",
                        "name": "edit_entry_text",
                        "arguments": {
                            "entry_id": cid,
                            "field": "body",
                            "old_text": "根本不存在的片段",
                            "new_text": "替换文本",
                        },
                    }
                ]
            )
        )
    provider = FakeProvider(turns)
    result = run_runner(
        api,
        AgentRunner(
            sid,
            turn_id,
            provider_factory=lambda profile: provider,
            max_steps=10,
        ),
    )
    assert result["status"] == "paused"
    assert result["reason"] == "consecutive_errors"
    assert len(provider.calls) == 4  # read + 3 failed edit attempts
    assert len(provider.turns) == 1
    assert get_entry(api, cid)["body"] == "原始内容保持不变"

    messages = list_messages(api, sid)
    edit_results = [
        payload
        for _i, name, payload in parse_tool_results(messages)
        if name == "edit_entry_text"
    ]
    assert len(edit_results) == 3
    assert all(payload["ok"] is False for payload in edit_results)
    last = edit_results[-1]
    assert "未找到要替换的原文" in last["error"]
    assert "已连续失败 3 次" in last["hint"]


# ---------------------------------------------------------------------------
# 5. Concurrent read tools and cross-project isolation
# ---------------------------------------------------------------------------


def test_concurrent_read_tools_same_step_no_session_race(api):
    profile = create_profile(api, protocol="openai")
    ctx = setup_book(
        api,
        title="并发只读工具",
        body="晨光洒落山谷。",
        profile=profile,
    )
    cid = ctx["cid"]
    session = create_session(api, ctx, mode="auto", title="并发读取会话")
    sid = session["id"]
    turn_id = "turn-concurrent"
    append_user_message(api, sid, ctx["pid"], turn_id, "并行读取作品上下文")

    provider = FakeProvider(
        [
            tool_turn(
                [
                    {"id": "call_list", "name": "list_entries", "arguments": {}},
                    {
                        "id": "call_search",
                        "name": "search_book",
                        "arguments": {"query": "晨光"},
                    },
                    {
                        "id": "call_timeline",
                        "name": "read_timeline",
                        "arguments": {},
                    },
                ]
            ),
            text_turn("并行读取完成。"),
        ]
    )
    events = []
    result = run_runner(
        api,
        AgentRunner(
            sid,
            turn_id,
            provider_factory=lambda profile: provider,
            emit=events.append,
            max_steps=10,
        ),
    )
    assert result["status"] == "idle"
    assert len(provider.calls) == 2
    assert not any(event.get("type") == "error" for event in events)

    messages = list_messages(api, sid)
    tool_results = parse_tool_results(messages)
    assert [name for _i, name, _p in tool_results] == [
        "list_entries",
        "search_book",
        "read_timeline",
    ]
    payloads = {name: payload for _i, name, payload in tool_results}
    assert all(payload["ok"] is True for payload in payloads.values())
    entries = payloads["list_entries"]["data"]["entries"]
    assert any(item["entry_id"] == cid for item in entries)
    assert payloads["search_book"]["data"]["count"] >= 1
    assert payloads["read_timeline"]["data"]["total_chapters"] >= 1


def test_cross_project_entry_access_is_fully_rejected(api):
    profile = create_profile(api, protocol="openai")
    book_a = setup_book(
        api, title="作品 A", body="甲作品内容", profile=profile
    )
    book_b = setup_book(
        api, title="作品 B", body="乙方秘密 BONUS_DATA", profile=profile
    )
    session = create_session(api, book_a, mode="auto", title="跨作品隔离会话")
    sid = session["id"]
    turn_id = "turn-cross-project"
    append_user_message(api, sid, book_a["pid"], turn_id, "尝试访问其他作品条目")

    provider = FakeProvider(
        [
            tool_turn(
                [
                    {
                        "id": "call_cross_read",
                        "name": "read_entry",
                        "arguments": {"entry_id": book_b["cid"], "field": "body"},
                    },
                    {
                        "id": "call_cross_search",
                        "name": "search_book",
                        "arguments": {"query": "BONUS_DATA"},
                    },
                    {
                        "id": "call_cross_edit",
                        "name": "edit_entry_text",
                        "arguments": {
                            "entry_id": book_b["cid"],
                            "field": "body",
                            "old_text": "乙方秘密",
                            "new_text": "被越权篡改",
                        },
                    },
                ]
            ),
            text_turn("越权操作已被拒绝。"),
        ]
    )
    result = run_runner(
        api,
        AgentRunner(
            sid,
            turn_id,
            provider_factory=lambda profile: provider,
            max_steps=10,
        ),
    )
    assert result["status"] == "idle"

    messages = list_messages(api, sid)
    tool_results = {
        call_id: (name, payload)
        for call_id, name, payload in parse_tool_results(messages)
    }
    read_name, read_payload = tool_results["call_cross_read"]
    assert read_name == "read_entry"
    assert read_payload["ok"] is False
    assert "条目不存在" in read_payload["error"]

    search_name, search_payload = tool_results["call_cross_search"]
    assert search_name == "search_book"
    assert search_payload["ok"] is True
    assert search_payload["data"]["count"] == 0

    edit_name, edit_payload = tool_results["call_cross_edit"]
    assert edit_name == "edit_entry_text"
    assert edit_payload["ok"] is False
    assert "条目不存在" in edit_payload["error"]

    # Direct ask-mode preview must also reject cross-project edits.
    preview = execute_tool(
        api,
        book_a["pid"],
        "edit_entry_text",
        {
            "entry_id": book_b["cid"],
            "field": "body",
            "old_text": "乙方秘密",
            "new_text": "预览也不能越权",
        },
        preview=True,
        mode="ask",
    )
    assert preview["ok"] is False
    assert "条目不存在" in preview["error"]

    target = get_entry(api, book_b["cid"])
    assert target["body"] == "乙方秘密 BONUS_DATA"
    assert target["rev"] == book_b["chapter"]["rev"]


# ---------------------------------------------------------------------------
# 6. ask mode multi-write approval combinations
# ---------------------------------------------------------------------------


def test_ask_multi_write_partial_approval_then_resume(api, set_provider):
    ctx = setup_book(
        api,
        title="组合审批-逐个",
        body="第一段原文\n第二段保持不变",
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
                        "id": "call_edit1",
                        "name": "edit_entry_text",
                        "arguments": {
                            "entry_id": cid,
                            "field": "body",
                            "old_text": "第一段原文",
                            "new_text": "第一段甲",
                        },
                    },
                    {
                        "id": "call_create2",
                        "name": "create_entry",
                        "arguments": {
                            "kind": "character",
                            "title": "新人物甲",
                            "content": "人物设定",
                        },
                    },
                ]
            ),
            text_turn("两项修改已完成。"),
        ]
    )
    set_provider(provider)
    session = create_session(api, ctx, mode="ask", title="逐个审批会话")
    sid = session["id"]
    ok(api.post(f"agent/sessions/{sid}/turns", json={"prompt": "同时改句子并建人物"}))
    waiting = wait_until(api, sid, {"awaiting_approval"})
    assert len(waiting["pending_approvals"]) == 2
    approvals = {item["tool_call_id"]: item for item in waiting["pending_approvals"]}
    edit_approval = approvals["call_edit1"]
    create_approval = approvals["call_create2"]
    assert get_entry(api, cid)["body"] == "第一段原文\n第二段保持不变"

    first = ok(
        api.post(
            f"agent/approvals/{edit_approval['id']}/decide",
            json={"decision": "approve"},
        )
    )
    assert first["ready_to_resume"] is False
    assert get_session(api, sid)["status"] == "awaiting_approval"
    assert sid not in hub.running
    assert len(provider.calls) == 2
    assert get_entry(api, cid)["body"] == "第一段甲\n第二段保持不变"
    statuses = {item["tool_call_id"]: item["status"] for item in list_approvals(api, sid)}
    assert statuses == {"call_edit1": "approved", "call_create2": "pending"}
    entries_mid = ok(api.get("projects/" + ctx["pid"]))["entries"]
    assert not any(item["title"] == "新人物甲" for item in entries_mid)

    second = ok(
        api.post(
            f"agent/approvals/{create_approval['id']}/decide",
            json={"decision": "approve"},
        )
    )
    assert second["ready_to_resume"] is True
    final = wait_until(api, sid, {"idle"})
    assert final["pending_approvals"] == []
    assert len(provider.calls) == 3
    assert final["messages"][-1]["role"] == "assistant"
    assert final["messages"][-1]["content"] == "两项修改已完成。"
    entries = ok(api.get("projects/" + ctx["pid"]))["entries"]
    assert any(item["title"] == "新人物甲" for item in entries)


def test_ask_multi_write_approve_all_turn_auto_resumes(api, set_provider):
    ctx = setup_book(
        api,
        title="组合审批-全部",
        body="第一段原文\n第二段保持不变",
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
                        "id": "call_edit1",
                        "name": "edit_entry_text",
                        "arguments": {
                            "entry_id": cid,
                            "field": "body",
                            "old_text": "第一段原文",
                            "new_text": "第一段甲",
                        },
                    },
                    {
                        "id": "call_create2",
                        "name": "create_entry",
                        "arguments": {
                            "kind": "character",
                            "title": "批量人物",
                            "content": "批量创建",
                        },
                    },
                ]
            ),
            # The resumed runner has auto_approve_turn=True and should execute
            # this additional write without asking again.
            tool_turn(
                [
                    {
                        "id": "call_edit3",
                        "name": "edit_entry_text",
                        "arguments": {
                            "entry_id": cid,
                            "field": "body",
                            "old_text": "第二段保持不变",
                            "new_text": "第二段乙",
                        },
                    }
                ]
            ),
            text_turn("全部修改完成。"),
        ]
    )
    set_provider(provider)
    session = create_session(api, ctx, mode="ask", title="全部批准会话")
    sid = session["id"]
    ok(api.post(f"agent/sessions/{sid}/turns", json={"prompt": "一次性处理所有修改"}))
    waiting = wait_until(api, sid, {"awaiting_approval"})
    assert len(waiting["pending_approvals"]) == 2
    first = waiting["pending_approvals"][0]

    decision = ok(
        api.post(
            f"agent/approvals/{first['id']}/decide",
            json={"decision": "approve_all_turn"},
        )
    )
    assert decision["ready_to_resume"] is True
    assert decision["decision"] == "approve_all_turn"
    assert len(decision["results"]) == 2
    assert all(item["ok"] for item in decision["results"])

    final = wait_until(api, sid, {"idle"})
    assert final["pending_approvals"] == []
    assert get_entry(api, cid)["body"] == "第一段甲\n第二段乙"
    assert len(provider.calls) == 4
    all_approvals = list_approvals(api, sid)
    assert len(all_approvals) == 2
    assert all(item["status"] == "approved" for item in all_approvals)
    entries = ok(api.get("projects/" + ctx["pid"]))["entries"]
    assert any(item["title"] == "批量人物" for item in entries)
    assert final["messages"][-1]["content"] == "全部修改完成。"


def test_ask_multi_write_preview_failure_mixed_with_valid_approval(api, set_provider):
    ctx = setup_book(
        api,
        title="组合审批-预览失败",
        body="锁定前文本\n第二段",
    )
    cid = ctx["cid"]
    chapter = ok(api.get("chapters/" + cid))
    locked = ok(
        api.patch(
            "chapters/" + cid,
            json={"rev": chapter["rev"], "locked": True},
        )
    )
    assert locked["locked"] is True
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
                        "id": "call_locked_edit",
                        "name": "edit_entry_text",
                        "arguments": {
                            "entry_id": cid,
                            "field": "body",
                            "old_text": "锁定前文本",
                            "new_text": "不应写入",
                        },
                    },
                    {
                        "id": "call_valid_create",
                        "name": "create_entry",
                        "arguments": {
                            "kind": "character",
                            "title": "混合人物",
                            "content": "有效操作",
                        },
                    },
                ]
            ),
            text_turn("锁定条目保持未改，已创建有效条目。"),
        ]
    )
    set_provider(provider)
    session = create_session(api, ctx, mode="ask", title="混合预览会话")
    sid = session["id"]
    ok(api.post(f"agent/sessions/{sid}/turns", json={"prompt": "修改锁定章节并新建人物"}))
    waiting = wait_until(api, sid, {"awaiting_approval"})
    # Only the valid write should be pending; the locked edit failed immediately.
    assert len(waiting["pending_approvals"]) == 1
    pending = waiting["pending_approvals"][0]
    assert pending["tool_call_id"] == "call_valid_create"
    assert pending["tool_name"] == "create_entry"
    all_approvals = list_approvals(api, sid)
    assert len(all_approvals) == 1
    assert all_approvals[0]["tool_call_id"] == "call_valid_create"

    messages = list_messages(api, sid)
    failed = [
        payload
        for call_id, name, payload in parse_tool_results(messages)
        if call_id == "call_locked_edit" and name == "edit_entry_text"
    ]
    assert len(failed) == 1
    assert failed[0]["ok"] is False
    assert "锁定" in failed[0]["error"]
    assert get_entry(api, cid)["body"] == "锁定前文本\n第二段"
    assert get_entry(api, cid)["locked"] is True

    decision = ok(
        api.post(
            f"agent/approvals/{pending['id']}/decide",
            json={"decision": "approve"},
        )
    )
    assert decision["ready_to_resume"] is True
    final = wait_until(api, sid, {"idle"})
    entries = ok(api.get("projects/" + ctx["pid"]))["entries"]
    assert any(item["title"] == "混合人物" for item in entries)
    assert get_entry(api, cid)["body"] == "锁定前文本\n第二段"
    assert final["messages"][-1]["content"] == "锁定条目保持未改，已创建有效条目。"


# ---------------------------------------------------------------------------
# 7. Stale fingerprint protection against concurrent manual edits
# ---------------------------------------------------------------------------


def test_approval_does_not_overwrite_external_manual_edit(api, set_provider):
    ctx = setup_book(
        api,
        title="并发编辑冲突保护",
        body="原始第一段\n第二段保持不变",
    )
    cid = ctx["cid"]

    def final_after_conflict(system_blocks, messages, tools, tool_choice):
        tool_payloads = []
        for msg in messages:
            if msg.get("role") == "tool":
                try:
                    tool_payloads.append(json.loads(msg.get("content") or "{}"))
                except ValueError:
                    pass
        assert any(payload.get("ok") is False for payload in tool_payloads)
        assert any(
            "变更" in str(payload.get("error") or "")
            or "读取" in str(payload.get("hint") or "")
            for payload in tool_payloads
        )
        return text_turn("检测到章节已被手动修改，已停止覆盖并报告冲突。")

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
                            "old_text": "原始第一段",
                            "new_text": "Agent 改写第一段",
                        },
                    }
                ]
            ),
            final_after_conflict,
        ]
    )
    set_provider(provider)
    session = create_session(api, ctx, mode="ask", title="冲突保护会话")
    sid = session["id"]
    ok(api.post(f"agent/sessions/{sid}/turns", json={"prompt": "改写第一段"}))
    waiting = wait_until(api, sid, {"awaiting_approval"})
    approval = waiting["pending_approvals"][0]
    assert approval["preview"]["after"].startswith("Agent 改写第一段")

    # External manual edit happens while the approval is still pending.
    current = ok(api.get("chapters/" + cid))
    manual = ok(
        api.patch(
            "chapters/" + cid,
            json={"rev": current["rev"], "body": "作者手动改写\n第二段保持不变"},
        )
    )
    assert manual["body"] == "作者手动改写\n第二段保持不变"

    decision = ok(
        api.post(
            f"agent/approvals/{approval['id']}/decide",
            json={"decision": "approve"},
        )
    )
    assert decision["ready_to_resume"] is True
    assert decision["results"] and decision["results"][0]["ok"] is False
    assert (
        "变更" in decision["results"][0]["error"]
        or "读取" in decision["results"][0]["error"]
    )

    final = wait_until(api, sid, {"idle"})
    # The author's manual edit must never be silently overwritten.
    assert get_entry(api, cid)["body"] == "作者手动改写\n第二段保持不变"
    assert final["messages"][-1]["content"] == (
        "检测到章节已被手动修改，已停止覆盖并报告冲突。"
    )
    stored = [
        payload
        for call_id, _name, payload in parse_tool_results(final["messages"])
        if call_id == "call_edit"
    ]
    assert len(stored) == 1
    assert stored[0]["ok"] is False
    assert stored[0]["error"]
    assert all_approvals_status(list_approvals(api, sid)) == ["approved"]


def all_approvals_status(approvals):
    return [item["status"] for item in approvals]


# ---------------------------------------------------------------------------
# 8. Checkpoint / rewind deep boundary
# ---------------------------------------------------------------------------


def test_checkpoint_rewind_restores_multi_edit_creation_timeline_and_fts(api):
    ctx = setup_book(
        api,
        title="检查点深度回滚",
        body="原始段落 ORIGINALMARK\n保持不变",
    )
    pid = ctx["pid"]
    cid = ctx["cid"]
    initial_timeline = ok(
        api.put(
            f"projects/{pid}/timeline/{cid}",
            json={
                "events": [
                    {
                        "time": "第一日",
                        "location": "旧城",
                        "event": "旧时间线事件",
                    }
                ]
            },
        )
    )
    assert initial_timeline["status"] == "confirmed"

    session = create_session(api, ctx, mode="auto", title="回滚会话")
    sid = session["id"]
    turn_id = "turn-rewind-depth"
    append_user_message(api, sid, pid, turn_id, "连续修改章节并创建人物、时间线")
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
                        "id": "call_edit1",
                        "name": "edit_entry_text",
                        "arguments": {
                            "entry_id": cid,
                            "field": "body",
                            "old_text": "ORIGINALMARK",
                            "new_text": "EDITEDONE",
                        },
                    }
                ]
            ),
            tool_turn(
                [
                    {
                        "id": "call_edit2",
                        "name": "edit_entry_text",
                        "arguments": {
                            "entry_id": cid,
                            "field": "body",
                            "old_text": "EDITEDONE",
                            "new_text": "EDITEDTWO",
                        },
                    }
                ]
            ),
            tool_turn(
                [
                    {
                        "id": "call_edit3",
                        "name": "edit_entry_text",
                        "arguments": {
                            "entry_id": cid,
                            "field": "body",
                            "old_text": "EDITEDTWO",
                            "new_text": "EDITEDTHREE",
                        },
                    }
                ]
            ),
            tool_turn(
                [
                    {
                        "id": "call_create",
                        "name": "create_entry",
                        "arguments": {
                            "kind": "character",
                            "title": "新角色 NEWCHARTOKEN",
                            "content": "NEWCHARTOKEN 人物设定",
                        },
                    }
                ]
            ),
            tool_turn(
                [
                    {
                        "id": "call_timeline",
                        "name": "update_timeline",
                        "arguments": {
                            "chapter_id": cid,
                            "events": [
                                {
                                    "time": "第二日",
                                    "location": "新城",
                                    "event": "新时间线事件",
                                }
                            ],
                        },
                    }
                ]
            ),
            text_turn("完成三次编辑、新建人物与时间线更新。"),
        ]
    )
    result = run_runner(
        api,
        AgentRunner(
            sid,
            turn_id,
            provider_factory=lambda profile: provider,
            max_steps=12,
        ),
    )
    assert result["status"] == "idle"

    assert get_entry(api, cid)["body"] == "原始段落 EDITEDTHREE\n保持不变"
    messages = list_messages(api, sid)
    created_payload = next(
        payload
        for call_id, _name, payload in parse_tool_results(messages)
        if call_id == "call_create"
    )
    assert created_payload["ok"] is True
    char_id = created_payload["data"]["entry_id"]
    char_row = get_entry(api, char_id)
    assert char_row is not None and char_row["deleted"] is False

    ledger = ok(api.get(f"projects/{pid}/timeline"))["chapters"]
    chapter_ledger = next(item for item in ledger if item["chapter_id"] == cid)
    assert [event["event"] for event in chapter_ledger["events"]] == [
        "新时间线事件"
    ]

    # Before rewind the new tokens are searchable.
    before_new = execute_tool(
        api, pid, "search_book", {"query": "EDITEDTHREE"}
    )
    assert before_new["ok"] is True
    assert before_new["data"]["count"] >= 1
    before_char = execute_tool(
        api, pid, "search_book", {"query": "NEWCHARTOKEN"}
    )
    assert before_char["ok"] is True
    assert before_char["data"]["count"] >= 1

    snapshot_data = ok(api.get(f"agent/sessions/{sid}/messages"))
    checkpoints = snapshot_data["checkpoints"]
    assert len(checkpoints) == 1
    checkpoint_id = checkpoints[0]["id"]
    rewound = ok(api.post(f"agent/checkpoints/{checkpoint_id}/rewind"))
    assert rewound["ok"] is True
    actions = {
        item["entry_id"]: item["action"]
        for item in rewound["restored_entries"]
    }
    assert actions[cid] == "restored"
    assert actions[char_id] == "deleted"

    # Chapter returns exactly to the pre-first-edit text, not an intermediate.
    assert get_entry(api, cid)["body"] == "原始段落 ORIGINALMARK\n保持不变"

    # Newly created character is soft-deleted and hidden from API listing.
    after_char = get_entry(api, char_id)
    assert after_char is not None
    assert after_char["deleted"] is True
    entries = ok(api.get("projects/" + pid))["entries"]
    assert not any(item["id"] == char_id for item in entries)

    # Timeline snapshot is restored to the original event.
    ledger_after = ok(api.get(f"projects/{pid}/timeline"))["chapters"]
    chapter_after = next(
        item for item in ledger_after if item["chapter_id"] == cid
    )
    assert [event["event"] for event in chapter_after["events"]] == [
        "旧时间线事件"
    ]
    assert chapter_after["status"] == "confirmed"

    # Search/FTS rolls back together with the entry rows.
    old_search = execute_tool(
        api, pid, "search_book", {"query": "ORIGINALMARK"}
    )
    assert old_search["ok"] is True
    assert old_search["data"]["count"] >= 1
    new_search = execute_tool(
        api, pid, "search_book", {"query": "EDITEDTHREE"}
    )
    assert new_search["ok"] is True
    assert new_search["data"]["count"] == 0
    char_search = execute_tool(
        api, pid, "search_book", {"query": "NEWCHARTOKEN"}
    )
    assert char_search["ok"] is True
    assert char_search["data"]["count"] == 0

    assert cid in fts_entry_ids(api, "ORIGINALMARK")
    assert cid not in fts_entry_ids(api, "EDITEDTHREE")
    assert char_id not in fts_entry_ids(api, "NEWCHARTOKEN")

    # Rewinding the same checkpoint twice must be rejected.
    assert (
        api.post(f"agent/checkpoints/{checkpoint_id}/rewind").status_code
        == 409
    )


# ---------------------------------------------------------------------------
# 9. Compaction never splits assistant(tool_calls) + tool pairing
# ---------------------------------------------------------------------------


def test_auto_compact_never_splits_tool_call_pair(api):
    ctx = setup_book(api, title="压缩配对安全")

    async def run_cases():
        results = []
        for keep_tail in range(1, 9):
            sid = uid()
            await _seed_compact_history_async(ctx["pid"], sid, ctx["profile_id"])
            provider = FakeProvider([text_turn("压缩摘要内容")])
            compacted = await compact_session(
                sid, provider, reason="manual", keep_tail=keep_tail
            )
            assert compacted is not None
            async with Session() as db:
                active = list(
                    await db.scalars(
                        select(AgentMessage)
                        .where(
                            AgentMessage.session_id == sid,
                            AgentMessage.compacted.is_(False),
                        )
                        .order_by(AgentMessage.seq, text("rowid"))
                    )
                )
            messages, _folded = prepare_provider_messages(active)
            assert_valid_provider_sequence(messages)
            assert messages[0]["role"] == "user"
            assert "[较早对话摘要]" in messages[0]["content"]
            results.append((keep_tail, messages))
        return results

    result_cases = api.portal.call(run_cases)
    assert len(result_cases) == 8

    # Also verify the critical keep_tail=6 boundary through AgentRunner so we
    # observe exactly what is passed to provider.stream_turn.
    sid = uid()
    api.portal.call(
        lambda: _seed_compact_history_async(ctx["pid"], sid, ctx["profile_id"])
    )

    async def run_runner_case():
        compact_provider = FakeProvider([text_turn("压缩摘要内容")])
        compacted = await compact_session(
            sid, compact_provider, reason="manual", keep_tail=6
        )
        assert compacted is not None
        captured_provider = FakeProvider([text_turn("压缩后继续完成")])
        runner = AgentRunner(
            sid,
            "turn-resume",
            provider_factory=lambda profile: captured_provider,
            max_steps=2,
        )
        result = await runner.run()
        return result, captured_provider

    runner_result, captured_provider = api.portal.call(run_runner_case)
    assert runner_result["status"] == "idle"
    assert len(captured_provider.calls) == 1
    runner_messages = captured_provider.calls[0]["messages"]
    assert_valid_provider_sequence(runner_messages)
    assert runner_messages[0]["role"] == "user"
    assert "[较早对话摘要]" in runner_messages[0]["content"]
    # The retained tail starts at the assistant batch with two tool calls.
    assistant_batch = next(
        msg
        for msg in runner_messages
        if msg.get("role") == "assistant" and msg.get("tool_calls")
    )
    assert {call["id"] for call in assistant_batch["tool_calls"]} >= {
        "call_b1",
        "call_b2",
    }


def _seed_compact_history_async(pid, sid, profile_id):
    async def run():
        async with write() as db:
            db.add(
                AgentSession(
                    id=sid,
                    project_id=pid,
                    title="压缩边界会话",
                    mode="auto",
                    status="idle",
                    profile_id=profile_id,
                )
            )
            rows = [
                (0, "turn-a", "user", "第一轮：读取", "", [], "", ""),
                (
                    1,
                    "turn-a",
                    "assistant",
                    "",
                    "旧思考",
                    [
                        {
                            "id": "call_a1",
                            "name": "read_entry",
                            "arguments": {"entry_id": "entry-a"},
                        }
                    ],
                    "",
                    "",
                ),
                (2, "turn-a", "tool", json.dumps({"ok": True}), "", [], "call_a1", "read_entry"),
                (3, "turn-b", "user", "第二轮：批量读取", "", [], "", ""),
                (
                    4,
                    "turn-b",
                    "assistant",
                    "",
                    "思考B",
                    [
                        {
                            "id": "call_b1",
                            "name": "list_entries",
                            "arguments": {},
                        },
                        {
                            "id": "call_b2",
                            "name": "search_book",
                            "arguments": {"query": "测试"},
                        },
                    ],
                    "",
                    "",
                ),
                (5, "turn-b", "tool", json.dumps({"ok": True}), "", [], "call_b1", "list_entries"),
                (6, "turn-b", "tool", json.dumps({"ok": True}), "", [], "call_b2", "search_book"),
                (7, "turn-b", "assistant", "第二轮完成", "", [], "", ""),
                (8, "turn-c", "user", "第三轮：再读取", "", [], "", ""),
                (
                    9,
                    "turn-c",
                    "assistant",
                    "",
                    "思考C",
                    [
                        {
                            "id": "call_c1",
                            "name": "read_entry",
                            "arguments": {"entry_id": "entry-c"},
                        }
                    ],
                    "",
                    "",
                ),
                (10, "turn-c", "tool", json.dumps({"ok": True}), "", [], "call_c1", "read_entry"),
                (11, "turn-c", "assistant", "第三轮完成", "", [], "", ""),
            ]
            for seq, turn_id, role, content, reasoning, calls, call_id, tool_name in rows:
                db.add(
                    AgentMessage(
                        project_id=pid,
                        session_id=sid,
                        seq=seq,
                        turn_id=turn_id,
                        role=role,
                        content=content,
                        reasoning=reasoning,
                        tool_calls=calls,
                        tool_call_id=call_id,
                        tool_name=tool_name,
                    )
                )

    return run()


# ---------------------------------------------------------------------------
# 10. Lifecycle and special input boundaries
# ---------------------------------------------------------------------------


def test_lifespan_resets_running_session_to_paused(api, monkeypatch):
    from app.main import app as fastapi_app

    ctx = setup_book(api, title="生命周期重置")
    running = create_session(api, ctx, mode="auto", title="运行中会话")
    idle = create_session(api, ctx, mode="auto", title="空闲会话")

    async def mark_running():
        async with write() as db:
            row = await db.get(AgentSession, running["id"])
            row.status = "running"
            other = await db.get(AgentSession, idle["id"])
            other.status = "idle"

    api.portal.call(mark_running)
    monkeypatch.setattr(
        scheduler_module, "instance", lambda directory: contextlib.nullcontext()
    )
    old_global = scheduler_module._scheduler
    old_app_scheduler = getattr(fastapi_app.state, "scheduler", None)

    async def run_lifespan():
        async with tasks.lifespan(fastapi_app), Session() as db:
            row = await db.get(AgentSession, running["id"])
            other = await db.get(AgentSession, idle["id"])
            return row.status, other.status

    try:
        statuses = api.portal.call(run_lifespan)
    finally:
        scheduler_module._scheduler = old_global
        if old_app_scheduler is not None:
            fastapi_app.state.scheduler = old_app_scheduler
    assert statuses == ("paused", "idle")


@pytest.mark.parametrize(
    "query",
    [
        '"引号"',
        '""',
        "AND OR NOT",
        "AND",
        "NOT NEAR",
        "*",
        "(",
        ")",
        ":",
        "a:b",
        "foo*bar",
        'col:value "x"',
        "一 二 三",
        "特殊关键词",
    ],
)
def test_search_book_handles_fts_special_characters(api, query):
    ctx = setup_book(
        api,
        title="FTS 特殊字符",
        body="这里有特殊关键词，也有 AND OR NOT 等内容。",
    )
    result = execute_tool(api, ctx["pid"], "search_book", {"query": query})
    assert result["ok"] is True
    assert isinstance(result["data"]["results"], list)
    if query == "特殊关键词":
        assert result["data"]["count"] >= 1
        result_ids = [
            item["entry_id"] for item in result["data"]["results"]
        ]
        assert ctx["cid"] in result_ids


def test_delete_session_removes_all_children_without_touching_others(api):
    ctx = setup_book(api, title="会话级联删除")
    keep = create_session(api, ctx, mode="ask", title="保留会话")
    doomed = create_session(api, ctx, mode="ask", title="待删会话")

    async def seed_children():
        async with write() as db:
            for sid in (keep["id"], doomed["id"]):
                db.add(
                    AgentMessage(
                        project_id=ctx["pid"],
                        session_id=sid,
                        seq=0,
                        turn_id="seed-turn",
                        role="user",
                        content="消息",
                    )
                )
                db.add(
                    AgentApproval(
                        project_id=ctx["pid"],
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
                        project_id=ctx["pid"],
                        session_id=sid,
                        turn_id="seed-turn",
                        snapshots=[],
                        timeline_snapshots=[],
                    )
                )

    api.portal.call(seed_children)

    def counts(sid):
        async def run():
            async with snapshot() as db:
                return {
                    "messages": await db.scalar(
                        select(func.count())
                        .select_from(AgentMessage)
                        .where(AgentMessage.session_id == sid)
                    ),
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
                }

        return api.portal.call(run)

    assert counts(doomed["id"]) == {
        "messages": 1,
        "approvals": 1,
        "checkpoints": 1,
    }
    ok(api.delete(f"agent/sessions/{doomed['id']}"))
    assert counts(doomed["id"]) == {
        "messages": 0,
        "approvals": 0,
        "checkpoints": 0,
    }
    assert api.get(f"agent/sessions/{doomed['id']}/messages").status_code == 404
    assert api.delete(f"agent/sessions/{doomed['id']}").status_code == 404
    assert counts(keep["id"]) == {
        "messages": 1,
        "approvals": 1,
        "checkpoints": 1,
    }
    listed = {
        item["id"]
        for item in ok(api.get(f"projects/{ctx['pid']}/agent/sessions"))
    }
    assert keep["id"] in listed
    assert doomed["id"] not in listed


def test_turn_validation_empty_prompt_and_running_conflict(api, set_provider):
    ctx = setup_book(api, title="回合输入边界")
    cid = ctx["cid"]
    session = create_session(api, ctx, mode="auto", title="输入边界会话")
    sid = session["id"]

    empty = api.post(f"agent/sessions/{sid}/turns", json={"prompt": ""})
    assert empty.status_code == 422
    assert get_session(api, sid)["turn_count"] == 0

    async def slow_turn(**kwargs):
        await asyncio.sleep(0.15)
        for event in tool_turn(
            [
                {
                    "id": "call_slow_read",
                    "name": "read_entry",
                    "arguments": {"entry_id": cid, "field": "body"},
                }
            ]
        ):
            yield event

    set_provider(FakeProvider([slow_turn]))
    started = ok(
        api.post(
            f"agent/sessions/{sid}/turns",
            json={"prompt": "慢速任务", "max_steps": 3},
        )
    )
    assert started["status"] == "running"
    conflict = api.post(
        f"agent/sessions/{sid}/turns", json={"prompt": "并发任务"}
    )
    assert conflict.status_code == 409
    assert conflict.json()["detail"] == "当前会话正在执行或等待审批"

    stop = ok(api.post(f"agent/sessions/{sid}/stop"))
    assert stop == {"ok": True, "status": "cancelled"}
    final = wait_until(api, sid, {"cancelled"})
    assert final["session"]["status"] == "cancelled"
    assert final["messages"][0]["content"] == "慢速任务"
    assert not any(
        msg["content"] == "并发任务" for msg in final["messages"]
    )


def test_single_tool_breaker_stops_even_with_succeeding_read_tool(api):
    ctx = setup_book(api, title="单工具混合熔断", body="原文段落一。")
    cid = ctx["cid"]
    session = create_session(api, ctx, mode="auto", title="混合熔断会话")
    sid = session["id"]
    turn_id = "turn-mixed-breaker"
    append_user_message(api, sid, ctx["pid"], turn_id, "持续尝试改错词并顺带查目录")

    # Step 0 reads the chapter so read-before-edit passes; then steps 1-3 each
    # mix a succeeding list_entries call with a failing edit_entry_text call.
    provider = FakeProvider(
        [
            tool_turn(
                [
                    {
                        "id": "call_init_read",
                        "name": "read_entry",
                        "arguments": {"entry_id": cid, "field": "body"},
                    }
                ]
            ),
            *[
                tool_turn(
                    [
                        {
                            "id": f"call_list_{i}",
                            "name": "list_entries",
                            "arguments": {},
                        },
                        {
                            "id": f"call_bad_edit_{i}",
                            "name": "edit_entry_text",
                            "arguments": {
                                "entry_id": cid,
                                "field": "body",
                                "old_text": "根本不存在的文本",
                                "new_text": "新文本",
                                "reason": f"第{i}次尝试",
                            },
                        },
                    ]
                )
                for i in range(1, 5)
            ],
        ]
    )
    events = []

    async def collect(event):
        events.append(event)

    result = run_runner(
        api,
        AgentRunner(
            sid,
            turn_id,
            emit=collect,
            provider_factory=lambda profile: provider,
            max_steps=10,
        ),
    )
    assert result["status"] == "paused"
    assert result["reason"] == "consecutive_errors"
    assert result["tool"] == "edit_entry_text"
    # 1 initial read + 3 failing edit steps = 4 calls, never reaches the 5th.
    assert len(provider.calls) == 4
    done_events = [e for e in events if e.get("type") == "turn_done"]
    assert done_events[-1]["reason"] == "consecutive_errors"
    assert done_events[-1]["tool"] == "edit_entry_text"


def test_prepare_provider_messages_aligns_out_of_order_tool_results():
    from app.agent.compact import prepare_provider_messages

    msgs = [
        AgentMessage(
            id="m1",
            project_id="p1",
            session_id="s1",
            seq=1,
            turn_id="t1",
            role="user",
            content="修改两处",
        ),
        AgentMessage(
            id="m2",
            project_id="p1",
            session_id="s1",
            seq=2,
            turn_id="t1",
            role="assistant",
            content="",
            tool_calls=[
                {"id": "call_first", "name": "edit_entry_text", "arguments": {}},
                {"id": "call_second", "name": "create_entry", "arguments": {}},
            ],
        ),
        # Stored out of order: second tool failed preview immediately, first approved later.
        AgentMessage(
            id="m3",
            project_id="p1",
            session_id="s1",
            seq=3,
            turn_id="t1",
            role="tool",
            tool_call_id="call_second",
            tool_name="create_entry",
            content='{"ok": false, "error": "preview failed"}',
        ),
        AgentMessage(
            id="m4",
            project_id="p1",
            session_id="s1",
            seq=4,
            turn_id="t1",
            role="tool",
            tool_call_id="call_first",
            tool_name="edit_entry_text",
            content='{"ok": true}',
        ),
    ]
    prepared, _folded = prepare_provider_messages(msgs)
    tool_ids = [m["tool_call_id"] for m in prepared if m["role"] == "tool"]
    assert tool_ids == ["call_first", "call_second"]


def test_stop_session_during_awaiting_approval_unblocks_next_turn(
    api, set_provider
):
    ctx = setup_book(api, title="审批中停止恢复", body="原稿正文一句。")
    cid = ctx["cid"]
    session = create_session(api, ctx, mode="ask", title="审批停止会话")
    sid = session["id"]

    set_provider(
        FakeProvider(
            [
                tool_turn(
                    [
                        {
                            "id": "call_r1",
                            "name": "read_entry",
                            "arguments": {"entry_id": cid, "field": "body"},
                        }
                    ]
                ),
                tool_turn(
                    [
                        {
                            "id": "call_w1",
                            "name": "edit_entry_text",
                            "arguments": {
                                "entry_id": cid,
                                "field": "body",
                                "old_text": "原稿正文一句。",
                                "new_text": "不会写入的新句。",
                                "reason": "测试停止",
                            },
                        }
                    ]
                ),
                text_turn("停止后开启的新回合正常完成。"),
            ]
        )
    )
    ok(api.post(f"agent/sessions/{sid}/turns", json={"prompt": "改写第一章"}))
    waiting = wait_until(api, sid, {"awaiting_approval"})
    assert len(waiting["pending_approvals"]) == 1

    stopped = ok(api.post(f"agent/sessions/{sid}/stop"))
    assert stopped["status"] == "cancelled"
    after_stop = ok(api.get(f"agent/sessions/{sid}/messages"))
    assert after_stop["pending_approvals"] == []
    # Cancelled tool result is appended so tool_call_id pairing stays valid.
    tool_ids = [
        m["tool_call_id"]
        for m in after_stop["messages"]
        if m["role"] == "tool"
    ]
    assert "call_w1" in tool_ids

    # Starting a new turn must now succeed (not stuck at 409).
    next_turn = ok(
        api.post(f"agent/sessions/{sid}/turns", json={"prompt": "重新讨论一下"})
    )
    assert next_turn["status"] == "running"
    finished = wait_until(api, sid, {"idle"})
    assert finished["messages"][-1]["content"] == "停止后开启的新回合正常完成。"


def test_agent_stats_context_cache_hit_and_output_rate(api, set_provider):
    ctx = setup_book(api, title="统计指标作品", body="港口夜色沉沉。")
    session = create_session(api, ctx, mode="auto", title="统计会话")
    sid = session["id"]

    # Initial /messages returns live estimated context length and empty rates.
    initial = ok(api.get(f"agent/sessions/{sid}/messages"))
    assert initial["stats"]["context_tokens"] > 0
    assert initial["stats"]["context_limit"] == 32768
    assert initial["stats"]["cache_hit_rate"] is None
    assert initial["stats"]["output_rate"] is None

    async def timed_turn(**kwargs):
        yield {"type": "text_delta", "text": "统计完成，"}
        await asyncio.sleep(0.12)
        yield {"type": "text_delta", "text": "一切正常。"}
        yield {
            "type": "usage",
            "usage": {
                "input_tokens": 1000,
                "output_tokens": 200,
                "total_tokens": 1200,
                "cache_read_tokens": 600,
                "cache_write_tokens": 0,
                "cache_hit": True,
            },
        }
        yield {"type": "done", "finish_reason": "stop"}

    set_provider(FakeProvider([timed_turn]))
    ok(api.post(f"agent/sessions/{sid}/turns", json={"prompt": "汇报状态"}))
    finished = wait_until(api, sid, {"idle"})
    stats = finished["stats"]
    assert stats["context_tokens"] == 1200
    assert stats["context_limit"] == 32768
    assert stats["context_ratio"] == round(1200 * 100.0 / 32768, 1)
    assert stats["cache_read_tokens"] == 600
    assert stats["input_tokens"] == 1000
    assert stats["cache_hit_rate"] == 60.0
    assert stats["last_cache_hit_rate"] == 60.0
    assert stats["output_tokens"] == 200
    assert stats["last_elapsed_ms"] >= 40
    assert stats["output_rate"] is not None and stats["output_rate"] > 0
    assert stats["avg_output_rate"] is not None and stats["avg_output_rate"] > 0
    assert stats["output_ratio"] == round(200 * 100.0 / 1200, 1)
