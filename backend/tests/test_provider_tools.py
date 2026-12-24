import asyncio
import json
from types import SimpleNamespace

import httpx

from app import providers
from app.providers import Provider, parse_fallback_tool_calls


def make_provider(protocol="openai", **overrides):
    settings = {
        "name": "test",
        "protocol": protocol,
        "base_url": "https://example.test/v1",
        "model": "demo-model",
        "context": 32768,
        "max_tokens": 1024,
        "temperature": 0.2,
        "timeout": 5,
        "retries": 0,
        "concurrency": 1,
        "extra": {},
        "native_json": True,
        "native_tools": True,
    }
    settings.update(overrides)
    profile = SimpleNamespace(settings=settings, has_key=False, id="p1")
    return Provider(profile)


def sse(chunks, done=False):
    text = "".join(
        "data: " + json.dumps(chunk, ensure_ascii=False) + "\n\n"
        for chunk in chunks
    )
    if done:
        text += "data: [DONE]\n\n"
    return text


def collect_turn(
    monkeypatch,
    provider,
    chunks,
    *,
    done=False,
    system_blocks=None,
    messages=None,
    tools=None,
    tool_choice="auto",
):
    captured = {}

    def handler(request):
        captured["url"] = str(request.url)
        captured["body"] = json.loads(request.content.decode("utf-8"))
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            text=sse(chunks, done=done),
        )

    async def main():
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(handler)
        ) as client:
            monkeypatch.setattr(providers, "_shared_client", lambda: client)
            return [
                event
                async for event in provider.stream_turn(
                    system_blocks
                    if system_blocks is not None
                    else [],
                    messages
                    if messages is not None
                    else [{"role": "user", "content": "hi"}],
                    tools if tools is not None else [],
                    tool_choice,
                )
            ]

    events = asyncio.run(main())
    return events, captured


WEATHER_TOOL = {
    "name": "get_weather",
    "description": "查询天气",
    "parameters": {
        "type": "object",
        "properties": {"city": {"type": "string"}},
        "required": ["city"],
    },
}

LOOKUP_TOOL = {
    "name": "lookup",
    "description": "查询资料",
    "parameters": {
        "type": "object",
        "properties": {"q": {"type": "string"}},
        "required": ["q"],
    },
}


def test_openai_deepseek_thinking_tool_call_request_and_stream(monkeypatch):
    provider = make_provider("openai")
    system_blocks = [{"text": "系统提示", "cache": False}]
    messages = [
        {"role": "user", "content": "上海天气？"},
        {
            "role": "assistant",
            "content": "",
            "reasoning": "需要查天气",
            "tool_calls": [
                {
                    "id": "call_prev",
                    "name": "get_weather",
                    "arguments": {"city": "上海"},
                }
            ],
        },
        {
            "role": "tool",
            "tool_call_id": "call_prev",
            "name": "get_weather",
            "content": "晴 25℃",
        },
    ]

    url, body = provider.build_turn_request(
        system_blocks, messages, [WEATHER_TOOL]
    )
    assert provider.capabilities()["tools"] is True
    assert url == "https://example.test/v1/chat/completions"
    assert body["model"] == "demo-model"
    assert body["stream"] is True
    assert body["stream_options"] == {"include_usage": True}
    assert body["max_completion_tokens"] == 1024
    assert body["tool_choice"] == "auto"
    assert body["tools"] == [
        {
            "type": "function",
            "function": WEATHER_TOOL,
        }
    ]
    assert body["messages"][0] == {"role": "system", "content": "系统提示"}
    assistant = body["messages"][2]
    assert assistant["role"] == "assistant"
    assert assistant["reasoning_content"] == "需要查天气"
    assert assistant["tool_calls"][0]["id"] == "call_prev"
    assert (
        json.loads(assistant["tool_calls"][0]["function"]["arguments"])
        == {"city": "上海"}
    )
    assert body["messages"][3] == {
        "role": "tool",
        "tool_call_id": "call_prev",
        "content": "晴 25℃",
    }

    chunks = [
        {
            "choices": [
                {"delta": {"role": "assistant", "reasoning_content": "先分"}}
            ]
        },
        {"choices": [{"delta": {"reasoning_content": "析"}}]},
        {"choices": [{"delta": {"content": "好的，"}}]},
        {"choices": [{"delta": {"content": "我来查。"}}]},
        {
            "choices": [
                {
                    "delta": {
                        "tool_calls": [
                            {
                                "index": 0,
                                "id": "call_new",
                                "type": "function",
                                "function": {
                                    "name": "get_weather",
                                    "arguments": '{"city":',
                                },
                            }
                        ]
                    }
                }
            ]
        },
        {
            "choices": [
                {
                    "delta": {
                        "tool_calls": [
                            {
                                "index": 0,
                                "function": {"arguments": '"上海"}'},
                            }
                        ]
                    }
                }
            ]
        },
        {
            "choices": [
                {"delta": {}, "finish_reason": "tool_calls"}
            ]
        },
        {
            "choices": [],
            "usage": {
                "prompt_tokens": 12,
                "completion_tokens": 5,
                "total_tokens": 17,
                "prompt_cache_hit_tokens": 4,
            },
        },
    ]
    events, captured = collect_turn(
        monkeypatch,
        provider,
        chunks,
        done=True,
        system_blocks=system_blocks,
        messages=messages,
        tools=[WEATHER_TOOL],
    )
    assert captured["body"]["messages"][2]["reasoning_content"] == "需要查天气"
    assert captured["body"]["tools"][0]["function"]["name"] == "get_weather"

    reasoning = "".join(
        e["text"] for e in events if e["type"] == "reasoning_delta"
    )
    text = "".join(e["text"] for e in events if e["type"] == "text_delta")
    assert reasoning == "先分析"
    assert text == "好的，我来查。"
    calls = [e for e in events if e["type"] == "tool_call"]
    assert len(calls) == 1
    assert calls[0] == {
        "type": "tool_call",
        "id": "call_new",
        "name": "get_weather",
        "arguments": {"city": "上海"},
        "raw_arguments": '{"city":"上海"}',
        "parse_error": "",
    }
    usage = [e for e in events if e["type"] == "usage"]
    assert len(usage) == 1
    assert usage[0]["usage"] == {
        "input_tokens": 12,
        "output_tokens": 5,
        "total_tokens": 17,
        "cache_read_tokens": 4,
        "cache_write_tokens": 0,
        "cache_hit": True,
    }
    assert events[-1] == {"type": "done", "finish_reason": "tool_calls"}


def test_parse_fallback_tool_calls_extracts_fenced_and_multiple_calls():
    text = (
        "我先说明一下。\n"
        "```xml\n"
        '<tool_call>{"name":"lookup","arguments":{"q":"天气"}}</tool_call>\n'
        "```\n"
        '<tool_call>\n```json\n'
        '{"name":"calc","arguments":"{\\"x\\": 1,}"}\n'
        "```\n</tool_call>\n"
        "完成。"
    )
    cleaned, calls = parse_fallback_tool_calls(text)
    assert "我先说明一下。" in cleaned
    assert "完成。" in cleaned
    assert "<tool_call>" not in cleaned
    assert "```" not in cleaned
    assert [call["name"] for call in calls] == ["lookup", "calc"]
    assert calls[0]["arguments"] == {"q": "天气"}
    assert calls[1]["arguments"] == {"x": 1}
    assert all(call["id"].startswith("call_") for call in calls)
    assert all(isinstance(call["raw_arguments"], str) for call in calls)
    assert "parse_error" not in calls[0]

    _, broken = parse_fallback_tool_calls(
        '<tool_call>{"name":"bad","arguments":"{oops"}</tool_call>'
    )
    assert broken[0]["name"] == "bad"
    assert broken[0]["arguments"] == {}
    assert broken[0]["parse_error"] == "参数 JSON 解析失败"


def test_compatible_fallback_xml_tool_calls(monkeypatch):
    provider = make_provider("compatible", native_tools=False)
    assert provider.capabilities()["tools"] is False
    system_blocks = [{"text": "你是写作助手", "cache": False}]
    messages = [
        {"role": "user", "content": "查一下"},
        {
            "role": "assistant",
            "content": "",
            "reasoning": "旧思考",
            "tool_calls": [
                {
                    "id": "call_old",
                    "name": "lookup",
                    "arguments": {"q": "旧"},
                }
            ],
        },
        {
            "role": "tool",
            "tool_call_id": "call_old",
            "name": "lookup",
            "content": "旧结果",
        },
        {"role": "user", "content": "再查"},
    ]

    url, body = provider.build_turn_request(
        system_blocks, messages, [LOOKUP_TOOL]
    )
    assert url == "https://example.test/v1/chat/completions"
    assert body["max_tokens"] == 1024
    assert "tools" not in body
    assert "tool_choice" not in body
    assert body["messages"][0]["role"] == "system"
    system = body["messages"][0]["content"]
    assert "lookup" in system
    assert "<tool_call>" in system
    assert '"q"' in system
    assert all(m["role"] != "tool" for m in body["messages"])
    assert all("tool_calls" not in m for m in body["messages"])
    assert body["messages"][2]["role"] == "assistant"
    assert "<tool_call>" in body["messages"][2]["content"]
    assert body["messages"][3]["role"] == "user"
    assert "旧结果" in body["messages"][3]["content"]

    chunks = [
        {"choices": [{"delta": {"content": "先看看\n<tool_"}}]},
        {
            "choices": [
                {
                    "delta": {
                        "content": 'call>{"name":"lookup","arguments":{"q":"天气"}}'
                    }
                }
            ]
        },
        {
            "choices": [
                {
                    "delta": {
                        "content": '</tool_call>\n完毕'
                    }
                }
            ]
        },
        {"choices": [{"delta": {}, "finish_reason": "stop"}]},
    ]
    events, captured = collect_turn(
        monkeypatch,
        provider,
        chunks,
        done=True,
        system_blocks=system_blocks,
        messages=messages,
        tools=[LOOKUP_TOOL],
    )
    assert "tools" not in captured["body"]
    text = "".join(e["text"] for e in events if e["type"] == "text_delta")
    assert "先看看" in text and "完毕" in text
    assert "<tool_call>" not in text
    calls = [e for e in events if e["type"] == "tool_call"]
    assert len(calls) == 1
    assert calls[0]["name"] == "lookup"
    assert calls[0]["arguments"] == {"q": "天气"}
    assert calls[0]["parse_error"] == ""
    assert calls[0]["id"].startswith("call_")
    assert events[-1] == {"type": "done", "finish_reason": "stop"}


def test_anthropic_cache_tool_blocks_and_input_json_stream(monkeypatch):
    provider = make_provider("anthropic")
    system_blocks = [
        {"text": "系统A", "cache": True},
        {"text": "系统B", "cache": False},
    ]
    messages = [
        {"role": "user", "content": "查天气"},
        {
            "role": "assistant",
            "content": "我来查",
            "reasoning": "想",
            "tool_calls": [
                {
                    "id": "toolu_1",
                    "name": "lookup",
                    "arguments": {"q": "北京"},
                }
            ],
        },
        {
            "role": "tool",
            "tool_call_id": "toolu_1",
            "name": "lookup",
            "content": "晴",
        },
        {
            "role": "tool",
            "tool_call_id": "toolu_2",
            "name": "lookup",
            "content": "风",
        },
    ]

    url, body = provider.build_turn_request(
        system_blocks, messages, [LOOKUP_TOOL]
    )
    assert url == "https://example.test/v1/messages"
    assert body["max_tokens"] == 1024
    assert body["stream"] is True
    assert body["system"] == [
        {
            "type": "text",
            "text": "系统A",
            "cache_control": {"type": "ephemeral"},
        },
        {"type": "text", "text": "系统B"},
    ]
    assert body["tools"][0]["name"] == "lookup"
    assert body["tools"][0]["input_schema"] == LOOKUP_TOOL["parameters"]
    assert body["tools"][-1]["cache_control"] == {"type": "ephemeral"}
    assert body["messages"][0] == {"role": "user", "content": "查天气"}
    assistant = body["messages"][1]
    assert assistant["role"] == "assistant"
    assert {"type": "text", "text": "我来查"} in assistant["content"]
    assert {
        "type": "tool_use",
        "id": "toolu_1",
        "name": "lookup",
        "input": {"q": "北京"},
    } in assistant["content"]
    assert len(body["messages"]) == 3
    assert body["messages"][2] == {
        "role": "user",
        "content": [
            {
                "type": "tool_result",
                "tool_use_id": "toolu_1",
                "content": "晴",
            },
            {
                "type": "tool_result",
                "tool_use_id": "toolu_2",
                "content": "风",
            },
        ],
    }

    chunks = [
        {
            "type": "message_start",
            "message": {
                "usage": {
                    "input_tokens": 10,
                    "cache_read_input_tokens": 4,
                    "cache_creation_input_tokens": 2,
                    "output_tokens": 1,
                }
            },
        },
        {
            "type": "content_block_start",
            "index": 0,
            "content_block": {"type": "thinking", "thinking": ""},
        },
        {
            "type": "content_block_delta",
            "index": 0,
            "delta": {"type": "thinking_delta", "thinking": "先思考"},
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
            "delta": {"type": "text_delta", "text": "北京"},
        },
        {
            "type": "content_block_delta",
            "index": 1,
            "delta": {"type": "text_delta", "text": "晴"},
        },
        {"type": "content_block_stop", "index": 1},
        {
            "type": "content_block_start",
            "index": 2,
            "content_block": {
                "type": "tool_use",
                "id": "toolu_9",
                "name": "lookup",
                "input": {},
            },
        },
        {
            "type": "content_block_delta",
            "index": 2,
            "delta": {
                "type": "input_json_delta",
                "partial_json": '{"q":',
            },
        },
        {
            "type": "content_block_delta",
            "index": 2,
            "delta": {
                "type": "input_json_delta",
                "partial_json": '"x"}',
            },
        },
        {"type": "content_block_stop", "index": 2},
        {
            "type": "message_delta",
            "delta": {"stop_reason": "tool_use"},
            "usage": {"output_tokens": 12},
        },
        {"type": "message_stop"},
    ]
    events, _ = collect_turn(
        monkeypatch,
        provider,
        chunks,
        system_blocks=system_blocks,
        messages=messages,
        tools=[LOOKUP_TOOL],
    )
    reasoning = "".join(
        e["text"] for e in events if e["type"] == "reasoning_delta"
    )
    text = "".join(e["text"] for e in events if e["type"] == "text_delta")
    assert reasoning == "先思考"
    assert text == "北京晴"
    calls = [e for e in events if e["type"] == "tool_call"]
    assert calls == [
        {
            "type": "tool_call",
            "id": "toolu_9",
            "name": "lookup",
            "arguments": {"q": "x"},
            "raw_arguments": '{"q":"x"}',
            "parse_error": "",
        }
    ]
    usage = next(e for e in events if e["type"] == "usage")["usage"]
    assert usage == {
        "input_tokens": 16,
        "output_tokens": 12,
        "total_tokens": 28,
        "cache_read_tokens": 4,
        "cache_write_tokens": 2,
        "cache_hit": True,
    }
    assert events[-1] == {"type": "done", "finish_reason": "tool_use"}


def test_gemini_function_declarations_and_thought_stream(monkeypatch):
    provider = make_provider("gemini", model="models/gemini-2.5-pro")
    system_blocks = [{"text": "系统A"}, {"text": "系统B"}]
    messages = [
        {"role": "user", "content": "查询"},
        {
            "role": "assistant",
            "content": "我来查",
            "tool_calls": [
                {
                    "id": "call_1",
                    "name": "lookup",
                    "arguments": {"q": "x"},
                }
            ],
        },
        {
            "role": "tool",
            "tool_call_id": "call_1",
            "name": "lookup",
            "content": "结果一",
        },
        {
            "role": "tool",
            "tool_call_id": "call_2",
            "name": "lookup",
            "content": "结果二",
        },
    ]

    url, body = provider.build_turn_request(
        system_blocks, messages, [LOOKUP_TOOL]
    )
    assert (
        url
        == "https://example.test/v1/models/gemini-2.5-pro:streamGenerateContent?alt=sse"
    )
    assert body["systemInstruction"] == {
        "parts": [{"text": "系统A"}, {"text": "系统B"}]
    }
    declarations = body["tools"][0]["functionDeclarations"]
    assert declarations == [
        {
            "name": "lookup",
            "description": "查询资料",
            "parameters": LOOKUP_TOOL["parameters"],
        }
    ]
    assert body["contents"][0] == {
        "role": "user",
        "parts": [{"text": "查询"}],
    }
    assert body["contents"][1] == {
        "role": "model",
        "parts": [
            {"text": "我来查"},
            {
                "functionCall": {
                    "name": "lookup",
                    "args": {"q": "x"},
                }
            },
        ],
    }
    assert body["contents"][2] == {
        "role": "user",
        "parts": [
            {
                "functionResponse": {
                    "name": "lookup",
                    "response": {"result": "结果一"},
                }
            },
            {
                "functionResponse": {
                    "name": "lookup",
                    "response": {"result": "结果二"},
                }
            },
        ],
    }
    assert body["generationConfig"] == {
        "temperature": 0.2,
        "maxOutputTokens": 1024,
    }

    chunks = [
        {
            "candidates": [
                {
                    "content": {
                        "parts": [{"thought": True, "text": "思考中"}]
                    }
                }
            ]
        },
        {
            "candidates": [
                {"content": {"parts": [{"text": "答案"}]}}
            ]
        },
        {
            "candidates": [
                {
                    "content": {
                        "parts": [
                            {
                                "functionCall": {
                                    "name": "lookup",
                                    "args": {"q": "x"},
                                }
                            }
                        ]
                    }
                }
            ]
        },
        {
            "candidates": [{"finishReason": "STOP"}],
            "usageMetadata": {
                "promptTokenCount": 5,
                "candidatesTokenCount": 3,
                "totalTokenCount": 8,
                "cachedContentTokenCount": 2,
            },
        },
    ]
    events, _ = collect_turn(
        monkeypatch,
        provider,
        chunks,
        system_blocks=system_blocks,
        messages=messages,
        tools=[LOOKUP_TOOL],
    )
    assert "".join(
        e["text"] for e in events if e["type"] == "reasoning_delta"
    ) == "思考中"
    assert "".join(
        e["text"] for e in events if e["type"] == "text_delta"
    ) == "答案"
    calls = [e for e in events if e["type"] == "tool_call"]
    assert len(calls) == 1
    assert calls[0]["id"].startswith("call_")
    assert calls[0]["name"] == "lookup"
    assert calls[0]["arguments"] == {"q": "x"}
    assert calls[0]["parse_error"] == ""
    usage = next(e for e in events if e["type"] == "usage")["usage"]
    assert usage == {
        "input_tokens": 5,
        "output_tokens": 3,
        "total_tokens": 8,
        "cache_read_tokens": 2,
        "cache_write_tokens": 0,
        "cache_hit": True,
    }
    assert events[-1] == {"type": "done", "finish_reason": "STOP"}


def test_responses_function_call_output_and_argument_stream(monkeypatch):
    provider = make_provider("responses")
    system_blocks = [{"text": "系统A"}, {"text": "系统B"}]
    messages = [
        {"role": "user", "content": "查询"},
        {
            "role": "assistant",
            "content": "我来查",
            "tool_calls": [
                {
                    "id": "call_1",
                    "name": "lookup",
                    "arguments": {"q": "x"},
                }
            ],
        },
        {
            "role": "tool",
            "tool_call_id": "call_1",
            "name": "lookup",
            "content": "结果",
        },
    ]

    url, body = provider.build_turn_request(
        system_blocks, messages, [LOOKUP_TOOL]
    )
    assert url == "https://example.test/v1/responses"
    assert body["instructions"] == "系统A\n\n系统B"
    assert body["tools"] == [
        {
            "type": "function",
            "name": "lookup",
            "description": "查询资料",
            "parameters": LOOKUP_TOOL["parameters"],
        }
    ]
    assert body["max_output_tokens"] == 1024
    assert body["stream"] is True
    assert body["input"] == [
        {"role": "user", "content": "查询"},
        {"role": "assistant", "content": "我来查"},
        {
            "type": "function_call",
            "call_id": "call_1",
            "name": "lookup",
            "arguments": json.dumps({"q": "x"}, ensure_ascii=False),
        },
        {
            "type": "function_call_output",
            "call_id": "call_1",
            "output": "结果",
        },
    ]

    chunks = [
        {"type": "response.reasoning_text.delta", "delta": "想"},
        {"type": "response.output_text.delta", "delta": "正文"},
        {
            "type": "response.output_item.added",
            "output_index": 1,
            "item": {
                "type": "function_call",
                "id": "fc_1",
                "call_id": "call_x",
                "name": "lookup",
                "arguments": "",
            },
        },
        {
            "type": "response.function_call_arguments.delta",
            "item_id": "fc_1",
            "output_index": 1,
            "delta": '{"q":',
        },
        {
            "type": "response.function_call_arguments.delta",
            "item_id": "fc_1",
            "output_index": 1,
            "delta": '"y"}',
        },
        {
            "type": "response.output_item.done",
            "output_index": 1,
            "item": {
                "type": "function_call",
                "id": "fc_1",
                "call_id": "call_x",
                "name": "lookup",
                "arguments": '{"q":"y"}',
            },
        },
        {
            "type": "response.completed",
            "response": {
                "status": "completed",
                "usage": {
                    "input_tokens": 9,
                    "output_tokens": 4,
                    "total_tokens": 13,
                    "input_tokens_details": {"cached_tokens": 2},
                },
            },
        },
    ]
    events, _ = collect_turn(
        monkeypatch,
        provider,
        chunks,
        system_blocks=system_blocks,
        messages=messages,
        tools=[LOOKUP_TOOL],
    )
    assert "".join(
        e["text"] for e in events if e["type"] == "reasoning_delta"
    ) == "想"
    assert "".join(
        e["text"] for e in events if e["type"] == "text_delta"
    ) == "正文"
    calls = [e for e in events if e["type"] == "tool_call"]
    assert calls == [
        {
            "type": "tool_call",
            "id": "call_x",
            "name": "lookup",
            "arguments": {"q": "y"},
            "raw_arguments": '{"q":"y"}',
            "parse_error": "",
        }
    ]
    usage = next(e for e in events if e["type"] == "usage")["usage"]
    assert usage == {
        "input_tokens": 9,
        "output_tokens": 4,
        "total_tokens": 13,
        "cache_read_tokens": 2,
        "cache_write_tokens": 0,
        "cache_hit": True,
    }
    assert events[-1] == {"type": "done", "finish_reason": "stop"}


def test_broken_tool_arguments_json_yields_parse_error_event(monkeypatch):
    provider = make_provider("openai")
    chunks = [
        {
            "choices": [
                {
                    "delta": {
                        "tool_calls": [
                            {
                                "index": 0,
                                "id": "call_bad",
                                "type": "function",
                                "function": {
                                    "name": "lookup",
                                    "arguments": '{"q":',
                                },
                            }
                        ]
                    }
                }
            ]
        },
        {
            "choices": [
                {
                    "delta": {
                        "tool_calls": [
                            {
                                "index": 0,
                                "function": {"arguments": "broken"},
                            }
                        ]
                    }
                }
            ]
        },
        {
            "choices": [
                {"delta": {}, "finish_reason": "tool_calls"}
            ]
        },
    ]
    events, _ = collect_turn(
        monkeypatch,
        provider,
        chunks,
        done=True,
        tools=[LOOKUP_TOOL],
    )
    calls = [e for e in events if e["type"] == "tool_call"]
    assert len(calls) == 1
    assert calls[0]["id"] == "call_bad"
    assert calls[0]["name"] == "lookup"
    assert calls[0]["arguments"] == {}
    assert calls[0]["parse_error"] == "参数 JSON 解析失败"
    assert calls[0]["raw_arguments"] == '{"q":broken'
    assert events[-1] == {"type": "done", "finish_reason": "tool_calls"}
