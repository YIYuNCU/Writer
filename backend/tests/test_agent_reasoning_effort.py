"""Tests for configurable reasoning effort across protocols and Agent endpoints."""

from app.agent.loop import AgentRunner
from app.db import AgentMessage, write
from app.providers import Provider


def ok(response):
    assert response.status_code == 200, response.text
    return response.json()


def make_provider(
    protocol: str,
    *,
    model: str = "test-model",
    base_url: str = "https://example.test/v1",
    max_tokens: int = 2048,
    temperature: float = 0.7,
    extra: dict | None = None,
):
    class FakeProfile:
        id = "prof-effort"
        has_key = False

        def __init__(self):
            self.settings = {
                "name": "effort-test",
                "protocol": protocol,
                "base_url": base_url,
                "model": model,
                "context": 32768,
                "max_tokens": max_tokens,
                "temperature": temperature,
                "timeout": 30,
                "retries": 0,
                "concurrency": 1,
                "extra": dict(extra or {}),
                "native_json": True,
                "native_tools": True,
            }

    return Provider(FakeProfile())


def test_build_turn_request_reasoning_effort_across_all_protocols():
    sys_blocks = [{"text": "系统提示", "cache": True}]
    msgs = [{"role": "user", "content": "你好"}]

    # 1) Default ("") omits reasoning/thinking overrides on every protocol.
    for proto in ("openai", "compatible", "responses", "anthropic", "gemini"):
        provider = make_provider(proto)
        _url, body = provider.build_turn_request(sys_blocks, msgs, [], reasoning_effort="")
        assert "reasoning_effort" not in body
        assert "reasoning" not in body
        assert "thinking" not in body
        assert "thinkingConfig" not in (body.get("generationConfig") or {})

    # 2) OpenAI Chat Completions
    openai_p = make_provider("openai", model="o3-mini")
    _u, body_high = openai_p.build_turn_request(sys_blocks, msgs, [], reasoning_effort="high")
    assert body_high["reasoning_effort"] == "high"
    _u, body_none = openai_p.build_turn_request(sys_blocks, msgs, [], reasoning_effort="none")
    assert body_none["reasoning_effort"] == "none"

    # 3) Compatible: generic gateway vs DeepSeek vs MiMo
    compat_generic = make_provider("compatible", model="gpt-5-mini", base_url="https://openrouter.ai/api/v1")
    _u, body_c = compat_generic.build_turn_request(sys_blocks, msgs, [], reasoning_effort="medium")
    assert body_c["reasoning_effort"] == "medium"

    compat_ds = make_provider("compatible", model="deepseek-chat", base_url="https://api.deepseek.com/v1")
    _u, body_ds_on = compat_ds.build_turn_request(sys_blocks, msgs, [], reasoning_effort="high")
    assert body_ds_on["thinking"] == {"type": "enabled"}
    assert "reasoning_effort" not in body_ds_on
    _u, body_ds_off = compat_ds.build_turn_request(sys_blocks, msgs, [], reasoning_effort="none")
    assert body_ds_off["thinking"] == {"type": "disabled"}

    compat_mimo = make_provider("compatible", model="mimo-v2.5-pro", base_url="https://api.xiaomimimo.com/v1")
    _u, body_mimo_on = compat_mimo.build_turn_request(sys_blocks, msgs, [], reasoning_effort="low")
    assert body_mimo_on["thinking"] == {"type": "enabled"}
    assert body_mimo_on["reasoning_effort"] == "low"
    _u, body_mimo_off = compat_mimo.build_turn_request(sys_blocks, msgs, [], reasoning_effort="none")
    assert body_mimo_off["thinking"] == {"type": "disabled"}

    # 4) OpenAI Responses API
    resp_p = make_provider("responses", model="gpt-5")
    _u, body_r = resp_p.build_turn_request(sys_blocks, msgs, [], reasoning_effort="high")
    assert body_r["reasoning"] == {"effort": "high"}

    # 5) Anthropic Messages API: budget mapping, max_tokens bump, temperature guard
    anth_p = make_provider("anthropic", model="claude-sonnet-4", max_tokens=2048, temperature=0.7)
    _u, body_a_high = anth_p.build_turn_request(sys_blocks, msgs, [], reasoning_effort="high")
    assert body_a_high["thinking"] == {"type": "enabled", "budget_tokens": 10240}
    assert body_a_high["max_tokens"] > 10240
    assert "temperature" not in body_a_high

    _u, body_a_off = anth_p.build_turn_request(sys_blocks, msgs, [], reasoning_effort="none")
    assert body_a_off["thinking"] == {"type": "disabled"}
    assert body_a_off["temperature"] == 0.7

    # 6) Gemini GenerateContent API
    gem_p = make_provider("gemini", model="gemini-2.5-pro")
    _u, body_g_med = gem_p.build_turn_request(sys_blocks, msgs, [], reasoning_effort="medium")
    assert body_g_med["generationConfig"]["thinkingConfig"] == {
        "thinkingBudget": 4096,
        "includeThoughts": True,
    }
    _u, body_g_off = gem_p.build_turn_request(sys_blocks, msgs, [], reasoning_effort="none")
    assert body_g_off["generationConfig"]["thinkingConfig"] == {"thinkingBudget": 0}


def test_agent_session_and_runner_propagate_reasoning_effort(api):
    book = ok(api.post("projects", json={"title": "思考强度测试"}))
    pid = book["id"]
    prof = ok(
        api.post(
            "llm/profiles",
            json={
                "name": "effort-prof",
                "protocol": "openai",
                "base_url": "https://example.test/v1",
                "model": "gpt-5",
            },
        )
    )

    # Create session with reasoning_effort="low"
    created = ok(
        api.post(
            f"projects/{pid}/agent/sessions",
            json={
                "title": "深度思考会话",
                "mode": "ask",
                "profile_id": prof["id"],
                "reasoning_effort": "low",
            },
        )
    )
    sid = created["id"]
    assert created["reasoning_effort"] == "low"
    assert created["meta"]["reasoning_effort"] == "low"

    # Update session reasoning_effort to "high"
    updated = ok(
        api.patch(
            f"agent/sessions/{sid}",
            json={"reasoning_effort": "high"},
        )
    )
    assert updated["reasoning_effort"] == "high"

    # Messages endpoint exposes reasoning_effort on session
    detail = ok(api.get(f"agent/sessions/{sid}/messages"))
    assert detail["session"]["reasoning_effort"] == "high"

    # AgentRunner passes reasoning_effort into provider.stream_turn
    received = []

    class EffortCaptureProvider:
        model = "gpt-5"

        def __init__(self):
            self.s = {"context": 32768, "model": "gpt-5"}

        async def stream_turn(
            self,
            system_blocks,
            messages,
            tools,
            tool_choice="auto",
            reasoning_effort="",
        ):
            received.append(reasoning_effort)
            yield {"type": "text_delta", "text": "思考完成。"}
            yield {"type": "done", "finish_reason": "stop"}

    async def run_turn():
        async with write() as db:
            db.add(
                AgentMessage(
                    project_id=pid,
                    session_id=sid,
                    seq=0,
                    turn_id="turn-effort-1",
                    role="user",
                    content="请分析节奏",
                )
            )
        runner = AgentRunner(
            sid,
            "turn-effort-1",
            provider_factory=lambda _p: EffortCaptureProvider(),
            max_steps=3,
        )
        return await runner.run()

    res = api.portal.call(run_turn)
    assert res["status"] == "idle"
    assert received == ["high"]

    # Clearing reasoning_effort back to default ("") removes the override.
    cleared = ok(
        api.patch(
            f"agent/sessions/{sid}",
            json={"reasoning_effort": ""},
        )
    )
    assert cleared["reasoning_effort"] == ""
    assert "reasoning_effort" not in cleared["meta"]


def test_agent_custom_context_limit_and_80_percent_compact_threshold(api):
    book = ok(api.post("projects", json={"title": "上下文与压缩线测试"}))
    pid = book["id"]
    prof = ok(
        api.post(
            "llm/profiles",
            json={
                "name": "ctx-prof",
                "protocol": "openai",
                "base_url": "https://example.test/v1",
                "model": "gpt-5",
                "context": 32768,
            },
        )
    )

    # Reject invalid custom context_limit between 1 and 1023
    bad = api.post(
        f"projects/{pid}/agent/sessions",
        json={"title": "非法上下文", "profile_id": prof["id"], "context_limit": 500},
    )
    assert bad.status_code == 422

    # Create session with custom context_limit=131072; default compact_ratio is 0.8
    created = ok(
        api.post(
            f"projects/{pid}/agent/sessions",
            json={
                "title": "自定义上下文会话",
                "mode": "ask",
                "profile_id": prof["id"],
                "context_limit": 131072,
            },
        )
    )
    sid = created["id"]
    assert created["context_limit"] == 131072
    assert created["compact_ratio"] == 0.8

    detail = ok(api.get(f"agent/sessions/{sid}/messages"))
    assert detail["stats"]["context_limit"] == 131072
    assert detail["stats"]["compact_ratio"] == 0.8
    assert detail["stats"]["compact_threshold"] == int(131072 * 0.8)

    # Reset back to 0 (model default -> 32768)
    reset = ok(api.patch(f"agent/sessions/{sid}", json={"context_limit": 0}))
    assert reset["context_limit"] == 0
    detail_reset = ok(api.get(f"agent/sessions/{sid}/messages"))
    assert detail_reset["stats"]["context_limit"] == 32768
    assert detail_reset["stats"]["compact_threshold"] == int(32768 * 0.8)

    # Seed ~1500 tokens of history so we can verify:
    # - with context_limit=2048 (80% = 1638): tokens (~1550) is ~75% (>72%, <80%) -> NO compact!
    # - with context_limit=1600 (80% = 1280): tokens (~1550) > 1280 -> COMPACTS!
    async def seed_history():
        async with write() as db:
            for idx in range(10):
                db.add(
                    AgentMessage(
                        project_id=pid,
                        session_id=sid,
                        seq=idx,
                        turn_id=f"old-{idx // 2}",
                        role="user" if idx % 2 == 0 else "assistant",
                        content=f"消息 {idx}：" + "测" * 100,
                    )
                )
            db.add(
                AgentMessage(
                    project_id=pid,
                    session_id=sid,
                    seq=10,
                    turn_id="turn-ctx-check",
                    role="user",
                    content="检查压缩阈值",
                )
            )

    api.portal.call(seed_history)

    # Check exact estimated tokens first
    detail_seeded = ok(api.get(f"agent/sessions/{sid}/messages"))
    cur_tokens = detail_seeded["stats"]["context_tokens"]
    # Pick a limit where cur_tokens is ~76% (>72% old threshold, <80% new threshold)
    limit_no_compact = max(1024, int(cur_tokens / 0.76))
    ok(api.patch(f"agent/sessions/{sid}", json={"context_limit": limit_no_compact}))

    class StubProvider:
        model = "gpt-5"

        def __init__(self):
            self.s = {"context": 32768, "model": "gpt-5"}
            self.calls = 0

        async def stream_turn(self, system_blocks, messages, tools, tool_choice="auto"):
            self.calls += 1
            yield {"type": "text_delta", "text": "正常回复"}
            yield {"type": "done", "finish_reason": "stop"}

    events_no_compact = []
    stub1 = StubProvider()
    res1 = api.portal.call(
        lambda: AgentRunner(
            sid,
            "turn-ctx-check",
            provider_factory=lambda _p: stub1,
            emit=events_no_compact.append,
            max_steps=2,
        ).run()
    )
    assert res1["status"] == "idle"
    assert not any(ev.get("type") == "compact_boundary" for ev in events_no_compact)
    assert stub1.calls == 1

    # Now lower custom context_limit so cur_tokens exceeds 80% (e.g., ~85%)
    limit_compact = max(1024, int(cur_tokens / 0.86))
    ok(api.patch(f"agent/sessions/{sid}", json={"context_limit": limit_compact}))

    events_compact = []
    stub2 = StubProvider()
    res2 = api.portal.call(
        lambda: AgentRunner(
            sid,
            "turn-ctx-check-2",
            provider_factory=lambda _p: stub2,
            emit=events_compact.append,
            max_steps=2,
        ).run()
    )
    assert res2["status"] == "idle"
    boundaries = [ev for ev in events_compact if ev.get("type") == "compact_boundary"]
    assert len(boundaries) == 1
    assert boundaries[0]["stats"]["context_limit"] == limit_compact
    assert boundaries[0]["stats"]["compact_ratio"] == 0.8
    assert stub2.calls == 2  # 1 compact summary + 1 normal turn

