import json

from test_writer import ok, setup, wait

from app import websearch
from app.providers import ModelError, Provider


def selection_request(pid, chapter_id, **extra):
    return {
        "project_id": pid,
        "kind": "edit_selection",
        "mode": "rewrite",
        "target": chapter_id,
        "selection": "指示剂",
        "offset": 5,
        "instruction": "核实现实中的酸碱指示剂知识",
        "web_search": True,
        **extra,
    }


def test_edit_selection_web_search_tool(api, monkeypatch):
    prompts = []
    calls = []

    async def fake(self, prompt, structured):
        text = str(prompt)
        if structured:
            prompts.append(("research", text))
            yield json.dumps(
                {"queries": ["酸碱滴定 指示剂", "酚酞变色范围"]},
                ensure_ascii=False,
            ), {}
        else:
            prompts.append(("edit", text))
            yield "酚酞指示剂", {}

    async def fake_search(db, query, provider=""):
        calls.append(query)
        return {
            "provider": "fake",
            "query": query,
            "results": [
                {
                    "title": "酸碱指示剂",
                    "url": "https://example.com/indicator",
                    "snippet": f"{query}：酚酞在 pH 8.2–10.0 变色",
                    "content": "详细说明见教材。",
                    "source": "fake",
                    "site_name": "example.com",
                },
                {
                    "title": "酸碱指示剂（重复结果）",
                    "url": "https://example.com/indicator",
                    "snippet": "重复链接应去重",
                },
            ],
        }

    monkeypatch.setattr(Provider, "stream", fake)
    monkeypatch.setattr(websearch, "search_web", fake_search)
    book, _root, ch = setup(api)
    pid = ch["project_id"]
    ok(
        api.patch(
            "chapters/" + ch["id"],
            json={"rev": 1, "body": "实验里加入指示剂后变色。"},
        )
    )
    preview = ok(
        api.post(
            "generations/preview",
            json=selection_request(pid, ch["id"]),
        )
    )
    assert preview["steps"][0]["kind"] == "selection_research"
    assert preview["steps"][1]["kind"] == "edit_selection"
    assert "联网检索准备" in preview["prompt"]
    assert calls == []
    ok(api.post("generations", json=selection_request(pid, ch["id"])))
    data = wait(api, book)
    task = data["tasks"][-1]
    assert task["status"] == "done"
    assert sorted(calls) == sorted(["酸碱滴定 指示剂", "酚酞变色范围"])
    assert any(kind == "research" for kind, _ in prompts)
    edit_prompt = next(text for kind, text in prompts if kind == "edit")
    assert "联网检索资料" in edit_prompt
    assert "https://example.com/indicator" in edit_prompt
    assert "酚酞在 pH 8.2–10.0 变色" in edit_prompt
    draft = next(d for d in data["drafts"] if d["task_id"] == task["id"])
    assert draft["kind"] == "edit_selection"
    meta = draft["meta"]["web_search"]
    assert meta["queries"] == ["酸碱滴定 指示剂", "酚酞变色范围"]
    assert meta["providers"] == ["fake"]
    assert meta["errors"] == []
    assert len(meta["sources"]) == 1
    assert meta["sources"][0]["url"] == "https://example.com/indicator"
    assert meta["result_count"] == 1
    saved = ok(
        api.post(
            f"drafts/{draft['id']}/accept",
            json={"mode": "replace"},
        )
    )
    assert saved["body"] == "实验里加入酚酞指示剂后变色。"


def test_edit_selection_web_search_skips_and_degrades_gracefully(api, monkeypatch):
    calls = []
    prompts = []
    queries = []

    async def fake(self, prompt, structured):
        text = str(prompt)
        if structured:
            yield json.dumps({"queries": queries}, ensure_ascii=False), {}
        else:
            prompts.append(text)
            yield "改写正文", {}

    async def fake_search(db, query, provider=""):
        calls.append(query)
        raise ModelError("搜索服务不可用")

    monkeypatch.setattr(Provider, "stream", fake)
    monkeypatch.setattr(websearch, "search_web", fake_search)
    book, _root, ch = setup(api)
    pid = ch["project_id"]
    ok(
        api.patch(
            "chapters/" + ch["id"],
            json={"rev": 1, "body": "实验里加入指示剂后变色。"},
        )
    )
    # AI decides no web lookup is needed.
    ok(api.post("generations", json=selection_request(pid, ch["id"])))
    data = wait(api, book)
    task = data["tasks"][-1]
    draft = next(d for d in data["drafts"] if d["task_id"] == task["id"])
    assert calls == []
    assert draft["meta"]["web_search"]["queries"] == []
    assert "无需联网检索" in prompts[-1]
    # A failed search does not fail the edit; the warning is disclosed.
    queries[:] = ["容易被写错的专业术语"]
    ok(api.post("generations", json=selection_request(pid, ch["id"])))
    data = wait(api, book)
    task = data["tasks"][-1]
    assert task["status"] == "done"
    draft = next(d for d in data["drafts"] if d["task_id"] == task["id"])
    assert calls == ["容易被写错的专业术语"]
    assert draft["meta"]["web_search"]["errors"]
    assert "搜索服务不可用" in prompts[-1]
    assert "未检索到可用资料" in prompts[-1]


def test_web_search_only_supported_for_edit_selection(api):
    book, root, _ch = setup(api)
    pid = book.split("/")[-1]
    response = api.post(
        "generations/preview",
        json={
            "project_id": pid,
            "kind": "split_outline",
            "level": "chapter",
            "target": root["id"],
            "web_search": True,
        },
    )
    assert response.status_code == 422
