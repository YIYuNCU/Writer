import json
import time

import httpx
import pytest
from fastapi.testclient import TestClient

from app.documents import parse
from app.main import app
from app.providers import ModelError, Provider, api_root


def ok(r):
    assert r.is_success, r.text
    return r.json()


def setup(c):
    model = ok(
        c.post(
            "llm/profiles",
            json=dict(
                name="fixture",
                protocol="compatible",
                model="demo",
                base_url="http://localhost/v1",
            ),
        )
    )
    p = ok(c.post("projects", json={"title": "清晨", "info": {"default": model["id"]}}))
    book = "projects/" + p["id"]
    story, chapter = ok(c.get(book))["entries"]
    return book, story, chapter


def wait(c, book):
    for i in range(120):
        data = ok(c.get(book))
        if data["tasks"][-1]["status"] not in ("running", "queued"):
            return data
        time.sleep(0.08)
    pytest.fail("task timeout")


def test_versions(api):
    book, story, ch = setup(api)
    url = "chapters/" + ch["id"]
    ok(api.patch(url, json={"body": "你好", "rev": 1}))
    assert api.patch(url, json={"body": "旧版", "rev": 1}).status_code == 409
    v = ok(api.get(url + "/versions"))[0]
    assert not ok(api.post(f"entries/{ch['id']}/restore/{v['id']}?rev=2"))["body"]


@pytest.mark.parametrize("fmt", ["txt", "md", "docx"])
def test_documents(api, fmt):
    book, story, ch = setup(api)
    body = "问好\n再见"
    ok(api.patch("chapters/" + ch["id"], json={"rev": 1, "body": body}))
    data = api.post(book + "/export?format=" + fmt).content
    parts = parse("file." + fmt, data)
    assert parts[0]["text"] == body
    d = ok(
        api.post(
            "documents/import",
            data={"project_id": ch["project_id"]},
            files={"file": ("book." + fmt, data)},
        )
    )
    ok(api.post("documents/" + d["id"] + "/preserve"))
    target = ok(api.get(book))["entries"][-1]
    url = "chapters/" + target["id"]
    assert api.patch(url, json={"rev": 1, "body": "破坏"}).status_code == 409
    ok(api.patch(url, json={"rev": 1, "body": "问好\n插写\n再见"}))
    backup = api.post(book + "/export?format=writer").content
    new = ok(api.post("backups/import", files={"file": ("book.writer", backup)}))
    assert (
        ok(api.get("projects/" + new["id"]))["entries"][-1]["body"]
        == "问好\n插写\n再见"
    )


def test_batch(api, monkeypatch):
    calls = []

    async def fake(self, prompt, structured):
        calls.append(prompt)
        if "批量写作前规划时间线" in prompt:
            yield (
                json.dumps(
                    {
                        "chapters": [
                            {
                                "title": str(i),
                                "events": [
                                    {
                                        "order": 1,
                                        "time": "第一日",
                                        "event": "事件" + str(i),
                                    }
                                ],
                            }
                            for i in range(1, 10)
                        ]
                    }
                ),
                {},
            )
        elif "提取章节摘要" in prompt:
            yield (
                json.dumps(
                    {
                        "summary": "已见面",
                        "characters": [],
                        "timeline": [],
                        "clues": [],
                        "events": [
                            {
                                "order": 1,
                                "time": "第一日",
                                "event": "已见面",
                            }
                        ],
                    }
                ),
                {},
            )
        elif "对照" in prompt:
            first_review = sum("对照" in c for c in calls) == 1
            yield (
                json.dumps(
                    {
                        "issues": [
                            dict(severity="major", evidence="证据", suggestion="修正")
                        ]
                        if first_review
                        else []
                    }
                ),
                {},
            )
        else:
            yield "雨夜。", {}

    monkeypatch.setattr(Provider, "stream", fake)
    book, root, ch = setup(api)
    ok(api.patch("chapters/" + ch["id"], json={"rev": 1, "content": "初遇"}))
    ids = [ch["id"]] + [
        ok(
            api.post(
                book + "/outline",
                json={
                    "title": str(i),
                    "parent": root["id"],
                    "kind": "chapter",
                    "content": "旅行",
                },
            )
        )["id"]
        for i in range(3, 11)
    ]
    t = ok(
        api.post(
            "generations",
            json=dict(
                project_id=ch["project_id"], kind="write", target=ch["id"], batch=ids
            ),
        )
    )
    data = wait(api, book)
    assert data["tasks"][0]["status"] == "conflict", data["tasks"]
    ok(api.post("tasks/" + t["id"] + "/actions?action=resolve"))
    data = wait(api, book)
    assert len(data["drafts"]) == 9 and "已见面" in calls[3]
    m = data["memory"][0]
    assert api.post("memory-changes/" + m["id"] + "/confirm").status_code == 409
    ok(api.post("drafts/" + m["draft_id"] + "/accept", json={}))
    ok(api.post("memory-changes/" + m["id"] + "/confirm"))
    assert ok(api.get(book))["memory"][0]["status"] == "confirmed"
    for d in data["drafts"][1:]:
        ok(api.post("drafts/" + d["id"] + "/accept", json={}))
    ok(api.patch("chapters/" + ch["id"], json={"rev": 3, "body": "作者修改"}))
    memories = ok(api.get(book))["memory"]
    # Manual edits no longer auto-expire review results; the author decides.
    assert memories and all(m["status"] != "stale" for m in memories)


def test_race(api, monkeypatch):
    async def fake(self, prompt, structured):
        yield "候选", {}

    monkeypatch.setattr(Provider, "stream", fake)
    book, root, ch = setup(api)
    ok(
        api.post(
            "generations",
            json=dict(project_id=ch["project_id"], kind="continue", target=ch["id"]),
        )
    )
    ok(api.patch("chapters/" + ch["id"], json={"rev": 1, "body": "手稿"}))
    data = wait(api, book)
    d = data["drafts"][0]
    assert (
        api.post(
            "drafts/" + d["id"] + "/accept", json={"mode": "append", "reviewed": True}
        ).status_code
        == 409
    )
    assert ok(api.get("chapters/" + ch["id"]))["body"] == "手稿"


def test_chunk_resume(monkeypatch):
    import asyncio
    import re

    calls = []

    async def fake(self, prompt, structured):
        chunk = int(re.search(r"参考片段 (\d+)", str(prompt))[1])
        calls.append(chunk)
        if chunk == 2:
            yield "中断前的片段", {}
            await asyncio.sleep(10)
        yield (
            json.dumps(
                {"items": [{"title": "章纲", "content": "分析" + str(chunk)}]}
            ),
            {},
        )

    monkeypatch.setattr(Provider, "stream", fake)
    with TestClient(app, base_url="http://testserver/api/v1/") as c:
        book, root, ch = setup(c)
        pid = ch["project_id"]
        doc = ok(
            c.post(
                "documents/import",
                data={"project_id": pid},
                files={"file": ("long.txt", ("甲" * 6000).encode())},
            )
        )
        t = ok(
            c.post(
                "generations",
                json=dict(
                    project_id=pid,
                    kind="extract",
                    document=doc["id"],
                    chunks=[0, 1],
                    target=root["id"],
                ),
            )
        )
        for _ in range(160):
            if 2 in calls and ok(c.get(book))["tasks"][0]["cursor"] == 1:
                break
            time.sleep(0.05)
    with TestClient(app, base_url="http://testserver/api/v1/") as c:
        old = ok(c.get(book))["tasks"][0]
        assert old["status"] == "paused" and old["cursor"] == 1
        assert old["partial"] == "中断前的片段"
        ok(c.post("tasks/" + t["id"] + "/actions?action=resume"))
        data = wait(c, book)
        assert len(calls) == 3 and data["drafts"][0]["content"] == "分析1\n分析2"
        assert data["drafts"][0]["meta"]["chunks"] == [0, 1]


def test_reference(api, monkeypatch):
    async def fake(self, prompt, structured):
        assert "原著角色" in prompt
        yield json.dumps({"items": [{"title": "白描", "content": "简短、克制。"}]}), {}

    monkeypatch.setattr(Provider, "stream", fake)
    book, root, ch = setup(api)
    pid = ch["project_id"]
    doc = ok(
        api.post(
            "documents/import",
            data={"project_id": pid},
            files={"file": ("original.txt", "原著角色的故事。".encode())},
        )
    )
    ok(
        api.post(
            "generations",
            json=dict(
                project_id=pid,
                kind="style",
                document=doc["id"],
                chunks=[0],
                target=ch["id"],
            ),
        )
    )
    d = wait(api, book)["drafts"][0]
    card = ok(api.post("drafts/" + d["id"] + "/accept", json={}))
    prompt = ok(
        api.post(
            "generations/preview",
            json=dict(project_id=pid, kind="write", style=card["id"], target=ch["id"]),
        )
    )["prompt"]
    assert "原著角色" not in prompt and "简短、克制" in prompt
    ok(
        api.post(
            "prompts",
            json=dict(
                project_id=pid, kind="write", content="写作 {{ user_instruction }}"
            ),
        )
    )
    assert (
        ok(
            api.post(
                "generations/preview",
                json=dict(
                    project_id=pid, kind="write", instruction="短句", target=ch["id"]
                ),
            )
        )["prompt"]
        == "写作 短句"
    )


@pytest.mark.parametrize("bad", ["json", "stream"])
def test_failures(api, monkeypatch, bad):
    async def fake(self, prompt, structured):
        yield "部分内容", {}
        if bad == "stream":
            raise ModelError("中断")

    monkeypatch.setattr(Provider, "stream", fake)
    book, root, ch = setup(api)
    ok(
        api.post(
            "generations",
            json=dict(project_id=ch["project_id"], kind="story", target=root["id"]),
        )
    )
    data = wait(api, book)
    assert not data["drafts"] and data["tasks"][0]["partial"] == "部分内容"
    assert len(data["usage"]) == (2 if bad == "json" else 1)


@pytest.mark.parametrize(
    "protocol,event",
    [
        ("anthropic", {"type": "content_block_delta", "delta": {"text": "A"}}),
        ("openai", {"choices": [{"delta": {"content": "A"}}]}),
        ("responses", {"type": "response.output_text.delta", "delta": "A"}),
        ("gemini", {"candidates": [{"content": {"parts": [{"text": "A"}]}}]}),
    ],
)
def test_protocol(protocol, event):
    p = Provider.__new__(Provider)
    p.protocol = protocol
    assert p.parse(event)[0] == "A"


def test_official_https(api, monkeypatch):
    from app.db import Profile

    original = "http://api.deepseek.com/v1"
    expected = "https://api.deepseek.com/v1"
    settings = dict(
        name="fixture", protocol="compatible", model="demo", base_url=original
    )
    old = Provider(Profile(settings=settings, has_key=False))
    assert old.base == expected
    assert api_root("http://127.0.0.1:11434/v1/") == "http://127.0.0.1:11434/v1"
    assert (
        api_root("http://api.deepseek.com.example/v1")
        == "http://api.deepseek.com.example/v1"
    )

    async def upstream(self, request):
        assert str(request.url).startswith(expected + "/")
        if request.method == "GET":
            return httpx.Response(200, json={"data": [{"id": "demo"}]})
        return httpx.Response(
            200,
            text='data: {"choices":[{"delta":{"content":"OK"}}]}\n\ndata: [DONE]\n\n',
        )

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", upstream)
    p = ok(api.post("llm/profiles", json=settings))
    assert p["settings"]["base_url"] == expected
    path = "llm/profiles/" + p["id"]
    assert ok(api.post(path + "/models")) == ["demo"]
    assert ok(api.post(path + "/test")) == {"ok": True}


@pytest.mark.parametrize("status", [302, 401])
def test_upstream_status(api, monkeypatch, status):
    calls = []

    async def upstream(self, request):
        calls.append(request.url.path)
        return httpx.Response(
            status, headers={"Location": "https://example.org/private"}, text="private"
        )

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", upstream)
    p = ok(
        api.post(
            "llm/profiles",
            json=dict(
                name="fixture",
                protocol="compatible",
                model="demo",
                base_url="http://localhost/v1",
            ),
        )
    )
    for action in ["models", "test"]:
        r = api.post(f"llm/profiles/{p['id']}/{action}")
        assert r.status_code == 502
        assert str(status) in r.json()["detail"] and "private" not in r.text
    assert calls == ["/v1/models", "/v1/chat/completions"]
