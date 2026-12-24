import json

from test_writer import ok, setup, wait

from app.providers import Provider


def test_edit_selection_unifies_four_selection_tasks(api, monkeypatch):
    prompts = []

    async def fake(self, prompt, structured):
        text = str(prompt)
        prompts.append(text)
        yield "改写后的选区。", {}

    monkeypatch.setattr(Provider, "stream", fake)
    book, _root, ch = setup(api)
    pid = ch["project_id"]
    ok(api.patch("chapters/" + ch["id"], json={"rev": 1, "body": "春风吹过港口。"}))
    expected = {
        "expand": "扩写选区",
        "polish": "润色选区",
        "shorten": "精简选区",
        "rewrite": "按要求改写选区",
    }
    for mode, phrase in expected.items():
        preview = ok(
            api.post(
                "generations/preview",
                json={
                    "project_id": pid,
                    "kind": "edit_selection",
                    "mode": mode,
                    "target": ch["id"],
                    "selection": "春风吹过",
                    "offset": 0,
                    "instruction": "保留意境",
                },
            )
        )
        assert phrase in preview["prompt"]
    # Legacy keys still normalize to the unified request shape.
    legacy = ok(
        api.post(
            "generations/preview",
            json={
                "project_id": pid,
                "kind": "develop",
                "target": ch["id"],
                "selection": "春风吹过",
                "offset": 0,
            },
        )
    )
    assert "扩写选区" in legacy["prompt"]
    ok(
        api.post(
            "generations",
            json={
                "project_id": pid,
                "kind": "edit_selection",
                "mode": "polish",
                "target": ch["id"],
                "selection": "春风吹过",
                "offset": 0,
                "instruction": "保持原意",
            },
        )
    )
    data = wait(api, book)
    task = data["tasks"][-1]
    assert task["request"]["kind"] == "edit_selection"
    draft = next(d for d in data["drafts"] if d["task_id"] == task["id"])
    assert draft["kind"] == "edit_selection"
    saved = ok(
        api.post(
            f"drafts/{draft['id']}/accept",
            json={"mode": "replace", "text": "晚风吹过"},
        )
    )
    assert saved["body"] == "晚风吹过港口。"
    assert api.post(
        "generations/preview",
        json={
            "project_id": pid,
            "kind": "edit_selection",
            "target": ch["id"],
            "offset": 0,
        },
    ).status_code == 422


def test_split_outline_uses_level_and_legacy_aliases(api, monkeypatch):
    prompts = []

    async def fake(self, prompt, structured):
        prompts.append(str(prompt))
        yield json.dumps(
            {"items": [{"title": "新条目", "content": "新内容"}]},
            ensure_ascii=False,
        ), {}

    monkeypatch.setattr(Provider, "stream", fake)
    book, root, ch = setup(api)
    pid = ch["project_id"]
    ok(api.patch("entries/" + ch["id"], json={"rev": 1, "content": "章纲"}))
    # story -> chapter outline
    preview = ok(
        api.post(
            "generations/preview",
            json={
                "project_id": pid,
                "kind": "split_outline",
                "level": "chapter",
                "target": root["id"],
            },
        )
    )
    assert "设计连贯的章纲" in preview["prompt"]
    # legacy volume/chapter/scene keys normalize
    legacy = ok(
        api.post(
            "generations/preview",
            json={"project_id": pid, "kind": "scene", "target": ch["id"]},
        )
    )
    assert "拆分本章场景" in legacy["prompt"]
    # Invalid level for current kind
    assert api.post(
        "generations/preview",
        json={
            "project_id": pid,
            "kind": "split_outline",
            "level": "volume",
            "target": ch["id"],
        },
    ).status_code == 422
    ok(
        api.post(
            "generations",
            json={
                "project_id": pid,
                "kind": "split_outline",
                "level": "chapter",
                "target": root["id"],
            },
        )
    )
    data = wait(api, book)
    task = data["tasks"][-1]
    assert task["request"]["kind"] == "split_outline"
    draft = next(d for d in data["drafts"] if d["task_id"] == task["id"])
    assert draft["kind"] == "chapter"
    saved = ok(api.post(f"drafts/{draft['id']}/accept", json={}))
    assert saved["kind"] == "chapter" and saved["parent"] == root["id"]
    assert saved["title"] == "新条目" and saved["content"] == "新内容"


def test_story_design_and_extraction_share_story_kind(api, monkeypatch):
    prompts = []

    async def fake(self, prompt, structured):
        text = str(prompt)
        prompts.append(text)
        if "整合为一份完整的全书总纲" in text:
            yield json.dumps(
                {"items": [{"title": "主线", "content": "雾港追查"}]},
                ensure_ascii=False,
            ), {}
        elif "参考片段" in text:
            yield json.dumps(
                {"items": [{"title": "要点", "content": "片段要点"}]},
                ensure_ascii=False,
            ), {}
        else:
            yield json.dumps(
                {"items": [{"title": "背景", "content": "海港"}]},
                ensure_ascii=False,
            ), {}

    monkeypatch.setattr(Provider, "stream", fake)
    book, root, ch = setup(api)
    pid = ch["project_id"]
    creative = ok(
        api.post(
            "generations/preview",
            json={"project_id": pid, "kind": "story", "target": root["id"]},
        )
    )
    assert "设计一份完整总纲" in creative["prompt"]
    doc = ok(
        api.post(
            "documents/import",
            data={"project_id": pid},
            files={"file": ("book.txt", ("原文" * 3000).encode())},
        )
    )
    request = {
        "project_id": pid,
        "kind": "story",
        "mode": "extract",
        "target": root["id"],
        "document": doc["id"],
        "chunks": [0, 1],
    }
    preview = ok(api.post("generations/preview", json=request))
    assert "依据原文提取完整总纲" in preview["prompt"]
    ok(api.post("generations", json=request))
    data = wait(api, book)
    task = data["tasks"][-1]
    assert task["status"] == "done", task
    assert task["request"]["kind"] == "story" and task["request"]["mode"] == "extract"
    draft = next(d for d in data["drafts"] if d["task_id"] == task["id"])
    assert draft["kind"] == "story" and draft["meta"]["extracted"] is True
    assert any("参考片段" in p for p in prompts)


def test_revise_scope_selected_and_all(api, monkeypatch):
    prompts = []

    async def fake(self, prompt, structured):
        prompts.append(str(prompt))
        yield json.dumps({"changes": []}), {}

    monkeypatch.setattr(Provider, "stream", fake)
    book, root, ch1 = setup(api)
    pid = ch1["project_id"]
    ok(api.patch("entries/" + ch1["id"], json={"rev": 1, "content": "第一章章纲"}))
    ch2 = ok(
        api.post(
            book + "/outline",
            json={
                "kind": "chapter",
                "title": "第二章",
                "parent": root["id"],
                "content": "第二章章纲",
            },
        )
    )
    # current scope only includes the selected chapter
    preview = ok(
        api.post(
            "generations/preview",
            json={
                "project_id": pid,
                "kind": "revise",
                "scope": "current",
                "target": ch1["id"],
                "instruction": "精简",
            },
        )
    )
    assert "第一章章纲" in preview["prompt"]
    assert "第二章章纲" not in preview["prompt"]
    # selected scope uses only requested chapters
    preview = ok(
        api.post(
            "generations/preview",
            json={
                "project_id": pid,
                "kind": "revise",
                "scope": "selected",
                "target": ch1["id"],
                "batch": [ch2["id"]],
                "instruction": "精简",
            },
        )
    )
    assert "第二章章纲" in preview["prompt"]
    assert "第一章章纲" not in preview["prompt"]
    # legacy revise_batch maps to revise scope=all
    preview = ok(
        api.post(
            "generations/preview",
            json={
                "project_id": pid,
                "kind": "revise_batch",
                "target": root["id"],
                "instruction": "精简",
            },
        )
    )
    assert "第一章章纲" in preview["prompt"]
    assert "第二章章纲" in preview["prompt"]
    assert api.post(
        "generations/preview",
        json={
            "project_id": pid,
            "kind": "revise",
            "scope": "current",
            "target": root["id"],
        },
    ).status_code == 422
