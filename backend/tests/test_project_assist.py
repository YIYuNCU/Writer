import json

from test_writer import ok

from app.assist import build_assist_prompt, normalize_assist_result
from app.providers import ModelError, Provider


def make_profile(api, model="demo"):
    return ok(
        api.post(
            "llm/profiles",
            json={
                "name": "assist-" + model,
                "protocol": "compatible",
                "model": model,
                "base_url": "http://localhost/v1",
            },
        )
    )


def test_normalize_assist_result_strips_marks_and_deduplicates():
    result = normalize_assist_result(
        {
            "reply": "  推荐这个方向  ",
            "title": "《雾港来信》",
            "genre": "悬疑小说",
            "title_options": ["灯塔未眠", "雾港来信", "雾港来信", {"title": "旧船坞"}],
            "genre_options": ["都市奇幻", "悬疑小说", "悬疑小说"],
        }
    )
    assert result is not None
    assert result.reply == "推荐这个方向"
    assert result.title == "雾港来信"
    assert result.title_options == ["雾港来信", "灯塔未眠", "旧船坞"]
    assert result.genre_options == ["悬疑小说", "都市奇幻"]


def test_normalize_assist_result_prefers_first_option_and_rejects_empty():
    result = normalize_assist_result(
        {"title_options": ["纸上星光", "纸上星光"], "genre_options": ["奇幻"]}
    )
    assert result.title == "纸上星光"
    assert result.genre == "奇幻"
    assert result.reply
    assert normalize_assist_result({"foo": "bar"}) is None
    assert normalize_assist_result("text") is None


def test_assist_prompt_contains_form_and_history():
    from app.assist import ProjectAssistRequest

    prompt = build_assist_prompt(
        ProjectAssistRequest(
            title="旧名",
            idea="灯塔与来信",
            genre="悬疑",
            messages=[
                {"role": "user", "content": "想写一个海边故事"},
                {"role": "assistant", "content": "可以考虑迷雾氛围"},
                {"role": "user", "content": "书名再文艺一点"},
            ],
        )
    )
    assert "旧名" in prompt
    assert "灯塔与来信" in prompt
    assert "作者：书名再文艺一点" in prompt
    assert "AI助手：可以考虑迷雾氛围" in prompt
    assert "title_options" in prompt
    assert "合法 JSON" in prompt


def test_project_assist_multiturn(api, monkeypatch):
    profile = make_profile(api)
    calls = []

    async def fake_stream(self, prompt, structured=False):
        calls.append((prompt, structured))
        yield (
            (
                '{"reply":"更适合文艺悬疑，你也可以试试更冷峻的方向。",'
                '"title":"《雾港来信》","genre":"悬疑小说",'
                '"title_options":["灯塔未眠","雾港来信","雾港来信"],'
                '"genre_options":["都市奇幻","悬疑小说"]}'
            ),
            {},
        )
        yield (
            "",
            {"prompt_tokens": 12, "completion_tokens": 8, "total_tokens": 20},
        )

    monkeypatch.setattr(Provider, "stream", fake_stream)
    result = ok(
        api.post(
            "projects/assist",
            json={
                "profile_id": profile["id"],
                "title": "",
                "info": {"idea": "停用灯塔亮起，主角收到旧信。"},
                "messages": [
                    {"role": "user", "content": "想写海边悬疑故事"},
                    {"role": "assistant", "content": "要多长的篇幅？"},
                    {"role": "user", "content": "书名文艺一点"},
                ],
            },
        )
    )
    assert result["title"] == "雾港来信"
    assert result["genre"] == "悬疑小说"
    assert result["title_options"] == ["雾港来信", "灯塔未眠"]
    assert result["genre_options"] == ["悬疑小说", "都市奇幻"]
    assert "更冷峻" in result["reply"]
    assert result["model"] == "demo"
    assert result["usage"]["total_tokens"] == 20
    assert len(calls) == 1
    prompt, structured = calls[0]
    assert structured is True
    assert "停用灯塔亮起，主角收到旧信。" in prompt
    assert "作者：书名文艺一点" in prompt
    assert "AI助手：要多长的篇幅？" in prompt


def test_project_assist_retries_invalid_output(api, monkeypatch):
    profile = make_profile(api, "retry-model")
    calls = []

    async def fake_stream(self, prompt, structured=False):
        calls.append(prompt)
        if len(calls) == 1:
            yield "这不是 JSON", {}
        else:
            yield (
                json.dumps(
                    {
                        "reply": "已调整",
                        "title": "纸上星光",
                        "genre": "成长小说",
                        "title_options": ["纸上星光"],
                        "genre_options": ["成长小说"],
                    },
                    ensure_ascii=False,
                ),
                {},
            )

    monkeypatch.setattr(Provider, "stream", fake_stream)
    result = ok(
        api.post(
            "projects/assist",
            json={
                "profile_id": profile["id"],
                "messages": [{"role": "user", "content": "给我一个书名"}],
            },
        )
    )
    assert result["title"] == "纸上星光"
    assert result["genre"] == "成长小说"
    assert len(calls) == 2
    assert "上次输出格式无效" in calls[1]


def test_project_assist_errors(api, monkeypatch):
    profile = make_profile(api, "error-model")
    assert (
        api.post(
            "projects/assist",
            json={"profile_id": "missing", "messages": [{"role": "user", "content": "hi"}]},
        ).status_code
        == 404
    )
    assert (
        api.post("projects/assist", json={"messages": []}).status_code == 422
    )
    assert (
        api.post(
            "projects/assist",
            json={"messages": [{"role": "user", "content": "   "}]},
        ).status_code
        == 422
    )

    async def failing_stream(self, prompt, structured=False):
        if False:
            yield "", {}
        raise ModelError("模型服务不可用")

    monkeypatch.setattr(Provider, "stream", failing_stream)
    response = api.post(
        "projects/assist",
        json={
            "profile_id": profile["id"],
            "messages": [{"role": "user", "content": "hi"}],
        },
    )
    assert response.status_code == 502
    assert "模型服务不可用" in response.json()["detail"]
