import json

from sqlalchemy import select, text
from test_writer import ok

from app.agent.loop import (
    AgentRunner,
    active_tools_for_mode,
    decide_approval,
)
from app.agent.tools import DEFAULT_REGISTRY
from app.db import (
    AgentApproval,
    AgentCheckpoint,
    AgentMessage,
    AgentSession,
    Entry,
    Memory,
    Profile,
    Session,
    Usage,
    fields,
    uid,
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
            events = turn(
                system_blocks=system_blocks,
                messages=messages,
                tools=tools,
                tool_choice=tool_choice,
            )
        else:
            events = turn
        for event in events:
            yield event


def create_agent(
    api,
    *,
    mode="auto",
    title="Agent 测试作品",
    body="",
    user_message="请修改章节",
    context=32768,
    turn_id="turn-1",
):
    project = ok(api.post("projects", json={"title": title}))
    pid = project["id"]
    entries = ok(api.get("projects/" + pid))["entries"]
    root = next(item for item in entries if item["kind"] == "story")
    chapter = next(item for item in entries if item["kind"] == "chapter")
    cid = chapter["id"]
    if body:
        chapter = ok(
            api.patch(
                "chapters/" + cid,
                json={"rev": chapter["rev"], "body": body},
            )
        )

    async def seed():
        async with write() as db:
            profile = Profile(
                id=uid(), settings=settings(context), has_key=False
            )
            db.add(profile)
            await db.flush()
            session = AgentSession(
                id=uid(),
                project_id=pid,
                title="测试会话",
                mode=mode,
                status="idle",
                active_entry_id=cid,
                profile_id=profile.id,
            )
            db.add(session)
            await db.flush()
            if user_message is not None:
                db.add(
                    AgentMessage(
                        project_id=pid,
                        session_id=session.id,
                        seq=0,
                        turn_id=turn_id,
                        role="user",
                        content=user_message,
                    )
                )
            return profile.id, session.id

    profile_id, sid = api.portal.call(seed)
    return {
        "pid": pid,
        "root": root,
        "chapter": chapter,
        "cid": cid,
        "sid": sid,
        "profile_id": profile_id,
        "turn_id": turn_id,
    }


def run_runner(api, runner):
    return api.portal.call(runner.run)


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


def list_checkpoints(api, sid, turn_id):
    async def run():
        async with Session() as db:
            rows = list(
                await db.scalars(
                    select(AgentCheckpoint)
                    .where(
                        AgentCheckpoint.session_id == sid,
                        AgentCheckpoint.turn_id == turn_id,
                    )
                    .order_by(AgentCheckpoint.created, text("rowid"))
                )
            )
            return [fields(row) for row in rows]

    return api.portal.call(run)


def list_memories(api, pid):
    async def run():
        async with Session() as db:
            rows = list(
                await db.scalars(
                    select(Memory)
                    .where(Memory.project_id == pid)
                    .order_by(Memory.created, text("rowid"))
                )
            )
            return [fields(row) for row in rows]

    return api.portal.call(run)


def count_usage(api, pid):
    async def run():
        async with Session() as db:
            rows = list(
                await db.scalars(
                    select(Usage).where(Usage.project_id == pid)
                )
            )
            return [fields(row) for row in rows]

    return api.portal.call(run)


def tool_message_results(messages):
    results = []
    for msg in messages:
        if msg["role"] != "tool":
            continue
        try:
            payload = json.loads(msg["content"])
        except ValueError:
            payload = {}
        results.append((msg["tool_name"], payload))
    return results


def test_auto_mode_end_to_end_loop(api):
    ctx = create_agent(
        api,
        mode="auto",
        body="第一段原文\n第二段保持不变",
        user_message="把第一段改得更有画面感并检查。",
        turn_id="turn-auto",
    )
    cid = ctx["cid"]
    sid = ctx["sid"]
    provider = FakeProvider(
        [
            tool_turn(
                [
                    {
                        "id": "call_search",
                        "name": "search_book",
                        "arguments": {"query": "第一段"},
                    }
                ],
                reasoning="先搜索相关条目",
            ),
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
            tool_turn(
                [
                    {
                        "id": "call_lint",
                        "name": "lint_chapter",
                        "arguments": {"entry_id": cid},
                    }
                ]
            ),
            text_turn("已完成修改与检查。", reasoning="汇总结果"),
        ]
    )
    events = []
    runner = AgentRunner(
        sid,
        ctx["turn_id"],
        provider_factory=lambda profile: provider,
        emit=events.append,
        max_steps=10,
    )
    result = run_runner(api, runner)
    assert result["status"] == "idle"
    assert result["turn_id"] == ctx["turn_id"]

    entry = get_entry(api, cid)
    assert entry["body"] == "第一段雨声敲窗\n第二段保持不变"
    assert entry["rev"] > ctx["chapter"]["rev"]

    checkpoints = list_checkpoints(api, sid, ctx["turn_id"])
    assert len(checkpoints) == 1
    snapshot = checkpoints[0]["snapshots"][0]
    assert snapshot["entry_id"] == cid
    assert snapshot["before"]["body"] == "第一段原文\n第二段保持不变"

    types = [event["type"] for event in events]
    assert "reasoning_delta" in types
    assert "text_delta" in types
    assert "tool_start" in types
    assert "tool_result" in types
    assert "entry_updated" in types
    assert types[-1] == "turn_done"
    assert events[-1]["status"] == "idle"
    assert "error" not in types
    assert all(
        event["ok"]
        for event in events
        if event["type"] == "tool_result"
    )
    updated = next(event for event in events if event["type"] == "entry_updated")
    assert updated["entry_id"] == cid
    assert updated["title"] == entry["title"]

    messages = list_messages(api, sid)
    tool_names = [msg["tool_name"] for msg in messages if msg["role"] == "tool"]
    assert tool_names == [
        "search_book",
        "read_entry",
        "edit_entry_text",
        "lint_chapter",
    ]
    assert all(
        payload.get("ok") is True
        for _name, payload in tool_message_results(messages)
    )
    session = get_session(api, sid)
    assert session["status"] == "idle"
    assert session["total_tokens"] > 0
    assert session["meta"]["read_tracker"][cid] == entry["fingerprint"]
    assert len(count_usage(api, ctx["pid"])) == 5


def test_ask_mode_suspend_and_approve_resume(api):
    ctx = create_agent(
        api,
        mode="ask",
        body="第一段原文\n第二段保持不变",
        user_message="把第一段改掉。",
        turn_id="turn-ask",
    )
    cid = ctx["cid"]
    sid = ctx["sid"]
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
    events = []
    runner = AgentRunner(
        sid,
        ctx["turn_id"],
        provider_factory=lambda profile: provider,
        emit=events.append,
        max_steps=10,
    )
    first = run_runner(api, runner)
    assert first["status"] == "awaiting_approval"
    assert first["turn_id"] == ctx["turn_id"]
    assert len(first["approvals"]) == 1

    session = get_session(api, sid)
    assert session["status"] == "awaiting_approval"
    assert get_entry(api, cid)["body"] == "第一段原文\n第二段保持不变"

    approvals = list_approvals(api, sid)
    assert len(approvals) == 1
    approval = approvals[0]
    assert approval["status"] == "pending"
    assert approval["tool_name"] == "edit_entry_text"
    preview = approval["preview"]
    assert preview["before"] == "第一段原文\n第二段保持不变"
    assert preview["after"] == "第一段修改后\n第二段保持不变"
    assert preview["data"]["before"] == preview["before"]
    assert preview["data"]["after"] == preview["after"]
    assert any(event["type"] == "approval_required" for event in events)
    assert not any(
        event["type"] == "tool_result" and event.get("name") == "edit_entry_text"
        for event in events
    )
    # The approval suspended the loop before the final assistant turn ran.
    assert len(provider.turns) == 1

    events.clear()

    async def approve():
        return await decide_approval(
            sid, approval["id"], "approve", emit=events.append
        )

    decision = api.portal.call(approve)
    assert decision["ready_to_resume"] is True
    assert decision["approvals"][0]["status"] == "approved"
    assert get_entry(api, cid)["body"] == "第一段修改后\n第二段保持不变"
    assert list_approvals(api, sid)[0]["status"] == "approved"
    decision_types = [event["type"] for event in events]
    assert "entry_updated" in decision_types
    assert "tool_result" in decision_types
    approval_tool_messages = [
        msg
        for msg in list_messages(api, sid)
        if msg["role"] == "tool" and msg["tool_call_id"] == "call_edit"
    ]
    assert len(approval_tool_messages) == 1
    assert json.loads(approval_tool_messages[0]["content"])["ok"] is True

    resume_events = []
    resumed = AgentRunner(
        sid,
        ctx["turn_id"],
        provider_factory=lambda profile: provider,
        emit=resume_events.append,
        max_steps=10,
    )
    second = run_runner(api, resumed)
    assert second["status"] == "idle"
    assert resume_events[-1]["type"] == "turn_done"
    assert resume_events[-1]["status"] == "idle"
    assert get_session(api, sid)["status"] == "idle"
    assert provider.turns == []


def test_ask_mode_reject_with_note_then_revise(api):
    ctx = create_agent(
        api,
        mode="ask",
        body="第一段对话：你好\n第二段保持不变",
        user_message="改写第一段对话。",
        turn_id="turn-reject",
    )
    cid = ctx["cid"]
    sid = ctx["sid"]

    def final_turn(system_blocks, messages, tools, tool_choice):
        assert any(
            msg.get("role") == "tool"
            and "请保留原对话" in str(msg.get("content") or "")
            for msg in messages
        )
        return text_turn("明白，我会保留原对话。")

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
                            "old_text": "第一段对话：你好",
                            "new_text": "她冷冷地说：走开",
                        },
                    }
                ]
            ),
            final_turn,
        ]
    )
    first_events = []
    first = run_runner(
        api,
        AgentRunner(
            sid,
            ctx["turn_id"],
            provider_factory=lambda profile: provider,
            emit=first_events.append,
            max_steps=10,
        ),
    )
    assert first["status"] == "awaiting_approval"
    approval = list_approvals(api, sid)[0]

    reject_events = []

    async def reject():
        return await decide_approval(
            sid,
            approval["id"],
            "reject",
            note="请保留原对话",
            emit=reject_events.append,
        )

    decision = api.portal.call(reject)
    assert decision["ready_to_resume"] is True
    assert decision["approvals"][0]["status"] == "rejected"
    assert get_entry(api, cid)["body"] == "第一段对话：你好\n第二段保持不变"
    rejected = list_approvals(api, sid)[0]
    assert rejected["status"] == "rejected"
    assert rejected["decision_note"] == "请保留原对话"
    rejection_messages = [
        msg
        for msg in list_messages(api, sid)
        if msg["role"] == "tool" and msg["tool_call_id"] == "call_edit"
    ]
    assert len(rejection_messages) == 1
    assert "请保留原对话" in rejection_messages[0]["content"]
    rejection_payload = json.loads(rejection_messages[0]["content"])
    assert rejection_payload["ok"] is False
    assert rejection_payload["data"]["status"] == "rejected"

    resume_events = []
    second = run_runner(
        api,
        AgentRunner(
            sid,
            ctx["turn_id"],
            provider_factory=lambda profile: provider,
            emit=resume_events.append,
            max_steps=10,
        ),
    )
    assert second["status"] == "idle"
    messages = list_messages(api, sid)
    assert any(
        msg["role"] == "assistant"
        and "保留原对话" in msg["content"]
        for msg in messages
    )
    assert provider.turns == []


def test_plan_mode_rejects_write_and_submits_plan(api):
    ctx = create_agent(
        api,
        mode="plan",
        body="第一段原文",
        user_message="先给我一个修改方案。",
        turn_id="turn-plan",
    )
    cid = ctx["cid"]
    sid = ctx["sid"]
    provider = FakeProvider(
        [
            tool_turn(
                [
                    {
                        "id": "call_edit",
                        "name": "edit_entry_text",
                        "arguments": {
                            "entry_id": cid,
                            "field": "body",
                            "old_text": "第一段原文",
                            "new_text": "不该被写入",
                        },
                    }
                ]
            ),
            tool_turn(
                [
                    {
                        "id": "call_plan",
                        "name": "submit_plan",
                        "arguments": {
                            "summary": "修订第一章",
                            "steps": ["核对动机", "补写冲突"],
                            "target_entry_ids": [cid],
                        },
                    }
                ]
            ),
        ]
    )
    events = []
    result = run_runner(
        api,
        AgentRunner(
            sid,
            ctx["turn_id"],
            provider_factory=lambda profile: provider,
            emit=events.append,
            max_steps=10,
        ),
    )
    assert result["status"] == "idle"
    assert result["plan"]["summary"] == "修订第一章"
    assert get_entry(api, cid)["body"] == "第一段原文"

    first_tools = {
        item["name"] for item in provider.calls[0]["tools"]
    }
    assert "submit_plan" in first_tools
    assert "read_entry" in first_tools
    assert "edit_entry_text" not in first_tools
    assert not any(
        item["name"] in ("edit_entry_text", "write_entry")
        for item in active_tools_for_mode(DEFAULT_REGISTRY, "plan")
    )
    assert any(
        item["name"] == "edit_entry_text"
        for item in active_tools_for_mode(DEFAULT_REGISTRY, "auto")
    )

    messages = list_messages(api, sid)
    plan_messages = [msg for msg in messages if msg["role"] == "plan"]
    assert len(plan_messages) == 1
    assert "修订第一章" in plan_messages[0]["content"]
    assert "核对动机" in plan_messages[0]["content"]
    rejected = [
        json.loads(msg["content"])
        for msg in messages
        if msg["role"] == "tool" and msg["tool_call_id"] == "call_edit"
    ]
    assert rejected and rejected[0]["ok"] is False
    assert "规划模式" in rejected[0]["error"]
    session = get_session(api, sid)
    assert session["status"] == "idle"
    assert session["meta"]["last_plan"]["summary"] == "修订第一章"

    event_types = [event["type"] for event in events]
    assert "plan_ready" in event_types
    assert events[-1]["type"] == "turn_done"
    assert events[-1]["status"] == "idle"


def test_layered_auto_compact_preserves_old_messages(api):
    ctx = create_agent(
        api,
        mode="auto",
        title="压缩测试",
        body="第一章正文",
        user_message=None,
        context=1024,
        turn_id="turn-compact",
    )
    sid = ctx["sid"]
    pid = ctx["pid"]

    async def seed_history():
        async with write() as db:
            seq = 0
            for index in range(12):
                role = "user" if index % 2 == 0 else "assistant"
                db.add(
                    AgentMessage(
                        project_id=pid,
                        session_id=sid,
                        seq=seq,
                        turn_id=f"old-{index // 2}",
                        role=role,
                        content=f"历史消息 {index}：" + "旧内容" * 400,
                    )
                )
                seq += 1
            db.add(
                AgentMessage(
                    project_id=pid,
                    session_id=sid,
                    seq=seq,
                    turn_id=ctx["turn_id"],
                    role="user",
                    content="请继续完成第一章的润色。",
                )
            )

    api.portal.call(seed_history)
    before_messages = list_messages(api, sid)
    assert len(before_messages) == 13

    provider = FakeProvider(
        [
            [
                {"type": "text_delta", "text": "较早对话摘要：目标是润色第一章。"},
                usage_event(20, 15, 5),
                {"type": "done", "finish_reason": "stop"},
            ],
            text_turn("继续完成润色。"),
        ],
        context=1024,
    )
    events = []
    result = run_runner(
        api,
        AgentRunner(
            sid,
            ctx["turn_id"],
            provider_factory=lambda profile: provider,
            emit=events.append,
            max_steps=5,
        ),
    )
    assert result["status"] == "idle"
    compact_events = [
        event for event in events if event["type"] == "compact_boundary"
    ]
    assert len(compact_events) == 1
    boundary = compact_events[0]
    assert boundary["covers_until_seq"] >= 0
    assert "summary_message_id" in boundary
    assert len(provider.calls) == 2
    # First provider call was the compaction summary request.
    assert provider.calls[0]["tools"] == []
    assert provider.calls[0]["tool_choice"] == "none"
    assert "[较早对话摘要]" in provider.calls[1]["messages"][0]["content"]

    messages = list_messages(api, sid)
    assert len(messages) == len(before_messages) + 2
    before_ids = {msg["id"] for msg in before_messages}
    assert before_ids <= {msg["id"] for msg in messages}
    summaries = [msg for msg in messages if msg["role"] == "system_summary"]
    assert len(summaries) == 1
    summary = summaries[0]
    assert summary["meta"]["compact_boundary"] is True
    assert summary["meta"]["reason"] == "auto"
    assert summary["meta"]["covers_until_seq"] == boundary["covers_until_seq"]
    assert "较早对话摘要" in summary["content"]
    compacted = [msg for msg in messages if msg["compacted"]]
    assert compacted
    assert all(msg["id"] in before_ids for msg in compacted)
    assert len(compacted) < len(before_messages)
    tail_rows = [
        msg
        for msg in messages
        if msg["role"] != "system_summary" and msg["role"] != "assistant"
        and msg["turn_id"] == ctx["turn_id"]
    ]
    assert tail_rows and not tail_rows[-1]["compacted"]
    assert get_session(api, sid)["status"] == "idle"


def test_subagent_and_consistency_audit_isolated(api):
    ctx = create_agent(
        api,
        mode="auto",
        title="子 Agent 测试",
        body="古城位于群山之中。",
        user_message="调研古城并审校第一章。",
        turn_id="turn-sub",
    )
    cid = ctx["cid"]
    sid = ctx["sid"]
    pid = ctx["pid"]
    audit_payload = {
        "summary": "未发现明显冲突",
        "issues": [
            {
                "severity": "minor",
                "paragraph": 1,
                "evidence": "古城位于群山之中",
                "suggestion": "可补充古城的具体地理位置",
            }
        ],
    }
    provider = FakeProvider(
        [
            tool_turn(
                [
                    {
                        "id": "call_spawn",
                        "name": "spawn_subagent",
                        "arguments": {
                            "role": "researcher",
                            "task": "核实古城位置设定",
                            "max_steps": 3,
                        },
                    }
                ]
            ),
            tool_turn(
                [
                    {
                        "id": "call_sub_search",
                        "name": "search_book",
                        "arguments": {"query": "古城"},
                    }
                ]
            ),
            text_turn(
                f"报告：古城位于群山之中（条目 {cid} 第 1 行）。"
            ),
            tool_turn(
                [
                    {
                        "id": "call_audit",
                        "name": "run_consistency_audit",
                        "arguments": {"entry_id": cid, "focus": "人物"},
                    }
                ]
            ),
            text_turn(json.dumps(audit_payload, ensure_ascii=False)),
            text_turn("已完成调研与一致性审校。"),
        ]
    )
    events = []
    result = run_runner(
        api,
        AgentRunner(
            sid,
            ctx["turn_id"],
            provider_factory=lambda profile: provider,
            emit=events.append,
            max_steps=10,
        ),
    )
    assert result["status"] == "idle"
    assert provider.turns == []
    assert len(provider.calls) == 6

    # Subagent only sees its role's read-only whitelist.
    sub_tools = {item["name"] for item in provider.calls[1]["tools"]}
    assert sub_tools
    assert sub_tools <= {
        "list_entries",
        "read_entry",
        "search_book",
        "read_timeline",
        "web_search",
    }
    assert "edit_entry_text" not in sub_tools
    # Audit uses a short no-tools context.
    assert provider.calls[4]["tools"] == []
    assert provider.calls[4]["tool_choice"] == "none"

    messages = list_messages(api, sid)
    main_tool_names = [
        msg["tool_name"] for msg in messages if msg["role"] == "tool"
    ]
    assert main_tool_names == ["spawn_subagent", "run_consistency_audit"]
    assert "search_book" not in main_tool_names
    assistant_messages = [
        msg for msg in messages if msg["role"] == "assistant"
    ]
    assert len(assistant_messages) == 3
    assert all(
        "古城位于群山之中" not in (msg["content"] or "")
        for msg in messages
        if msg["role"] == "assistant"
    )
    tool_payloads = {
        msg["tool_name"]: json.loads(msg["content"])
        for msg in messages
        if msg["role"] == "tool"
    }
    spawn_data = tool_payloads["spawn_subagent"]["data"]
    assert spawn_data["role"] == "researcher"
    assert "古城" in spawn_data["report"]
    assert spawn_data["steps"] == 2
    assert spawn_data["tokens"] > 0

    audit_data = tool_payloads["run_consistency_audit"]["data"]
    assert audit_data["summary"] == "未发现明显冲突"
    assert audit_data["issues"]
    assert audit_data["issues"][0]["paragraph"] == 1
    assert audit_data["issues"][0]["anchor"] == "古城位于群山之中。"
    assert audit_data["lint"]["entry_id"] == cid
    memories = list_memories(api, pid)
    assert len(memories) == 1
    memory = memories[0]
    assert memory["id"] == audit_data["memory_id"]
    assert memory["status"] == "pending"
    assert memory["target"] == cid
    assert memory["details"]["summary"] == "未发现明显冲突"
    assert memory["issues"][0]["evidence"] == "古城位于群山之中"

    # Subagent usage was accumulated into the Usage table too.
    usage_rows = count_usage(api, pid)
    assert len(usage_rows) >= 6
    assert all(row["tokens"]["total_tokens"] > 0 for row in usage_rows)
    assert get_session(api, sid)["status"] == "idle"
