import json

import pytest
from test_writer import ok, setup, wait

from app import library
from app.db import Draft, Task, write
from app.providers import Provider


@pytest.fixture
def model(monkeypatch):
    calls = []

    async def fake(self, prompt, structured):
        calls.append(prompt)
        if "设计一份完整总纲" in prompt:
            result = {
                "items": [
                    {"title": k, "content": "第" + str(i) + "部分"}
                    for i, k in enumerate(
                        [
                            "背景设定",
                            "主题表达",
                            "核心冲突",
                            "主线剧情",
                            "支线设计",
                            "卷纲与分幕",
                            "高潮设计",
                            "结局设计",
                            "续写接口与伏笔回收",
                        ],
                        1,
                    )
                ]
            }
        elif "提取章节" in prompt:
            result = {
                "summary": "见面时间不一致",
                "characters": ["沈青在灯塔"],
                "timeline": ["傍晚"],
                "clues": [],
            }
        elif "对照" in prompt:
            result = {
                "issues": [
                    {
                        "severity": "major",
                        "evidence": "昨日已经离开",
                        "suggestion": "改成今日归来",
                    },
                    {
                        "severity": "minor",
                        "evidence": "雨已经停了",
                        "suggestion": "删掉雨伞",
                    },
                ]
            }
        elif "依据章纲" in prompt:
            result = "尚未采纳的正文，昨日已经离开。"
        else:
            result = "今日归来。灯塔下，雨已经停了。"
        yield json.dumps(result, ensure_ascii=False) if structured else result, {}

    monkeypatch.setattr(Provider, "stream", fake)
    return calls


def review_chapter(api, kind="review", upstream=False):
    book, root, chapter = setup(api)
    original = "已保存的手稿，昨日已经离开。"
    ok(api.patch("chapters/" + chapter["id"], json={"rev": 1, "body": original}))
    if upstream:
        ok(api.patch("entries/" + root["id"], json={"rev": 1, "content": "新总纲"}))
    request = {
        "project_id": chapter["project_id"],
        "target": chapter["id"],
        "kind": kind,
    }
    ok(api.post("generations", json=request))
    data = wait(api, book)
    review = data["memory"][0]
    return book, request | {"kind": "repair", "review_id": review["id"]}, original, data


@pytest.mark.parametrize("kind", ["review", "write"])
def test_repair_reviewed_version_and_only_selected_issues(api, model, kind):
    book, request, original, data = review_chapter(api, kind)
    if kind == "review":
        ok(api.post("memory-changes/" + request["review_id"] + "/confirm"))
    request.update(issue_indices=[0], instruction="维持短句")
    prompt = ok(api.post("generations/preview", json=request))["prompt"]
    assert (
        "昨日已经离开" in prompt
        and "改成今日归来" in prompt
        and "删掉雨伞" not in prompt
    )
    assert "维持短句" in prompt and "沈青在灯塔" in prompt
    assert (original in prompt) == (kind == "review")
    assert ("尚未采纳的正文" in prompt) == (kind == "write")
    ok(api.post("generations", json=request))
    result = wait(api, book)
    assert prompt == model[-1]
    assert ok(api.get("chapters/" + request["target"]))["body"] == original
    draft = result["drafts"][-1]
    assert (
        draft["kind"] == "repair" and draft["meta"]["review_id"] == request["review_id"]
    )
    url = "drafts/" + draft["id"] + "/accept"
    assert api.post(url, json={"mode": "append"}).status_code == 422
    saved = ok(api.post(url, json={}))
    assert saved["body"] == "今日归来。灯塔下，雨已经停了。" and saved["rev"] == 3
    data = ok(api.get(book))
    assert data["memory"][0]["status"] == "stale"
    if kind == "write":
        assert data["drafts"][0]["status"] == "superseded"
        assert data["tasks"][0]["status"] == "conflict"
    assert api.post("generations", json=request).status_code == 409


def test_repair_checks_source_and_revision(api, model):
    book, request, _, _ = review_chapter(api)
    _other, _root, ch = setup(api)
    assert (
        api.post(
            "generations",
            json=request | {"target": ch["id"], "project_id": ch["project_id"]},
        ).status_code
        == 404
    )
    for invalid in [[], [-1], [3]]:
        assert (
            api.post(
                "generations", json=request | {"issue_indices": invalid}
            ).status_code
            == 422
        )
    ok(api.post("generations", json=request))
    draft = wait(api, book)["drafts"][-1]
    assert "删掉雨伞" in model[-1] and "改成今日归来" in model[-1]
    ok(api.patch("chapters/" + request["target"], json={"rev": 2, "body": "新手稿"}))
    assert (
        api.post(
            "drafts/" + draft["id"] + "/accept", json={"reviewed": True}
        ).status_code
        == 409
    )
    assert api.post("generations/preview", json=request).status_code == 409
    assert ok(api.get("chapters/" + request["target"]))["body"] == "新手稿"


def test_repair_after_original_acceptance(api, model):
    book, request, _, data = review_chapter(api, "write")
    ok(api.post("drafts/" + data["drafts"][0]["id"] + "/accept", json={}))
    ok(api.post("generations", json=request))
    draft = wait(api, book)["drafts"][-1]
    assert "尚未采纳的正文" in model[-1]
    new = ok(api.post("drafts/" + draft["id"] + "/accept", json={"mode": "new"}))
    assert new["id"] != request["target"]
    assert (
        ok(api.get("chapters/" + request["target"]))["body"]
        == data["drafts"][0]["content"]
    )


def test_story_sections_are_one_draft_per_copy(api, model):
    book, root, ch = setup(api)
    ok(
        api.post(
            "generations",
            json={
                "project_id": ch["project_id"],
                "target": root["id"],
                "kind": "story",
                "copies": 2,
            },
        )
    )
    data = wait(api, book)
    assert len(data["drafts"]) == 2
    first, second = data["drafts"]
    assert first["meta"]["story_parts"] == 9
    assert first["content"].startswith("【背景设定】\n第1部分\n\n【主题表达】")
    assert first["content"].endswith("【续写接口与伏笔回收】\n第9部分")
    url = "drafts/" + first["id"] + "/accept"
    assert (
        api.post(url, json={"story_ids": [first["id"], second["id"]]}).status_code
        == 422
    )
    saved = ok(api.post(url, json={}))
    assert saved["content"] == first["content"] and saved["rev"] == 2
    assert (
        api.post(
            "drafts/" + second["id"] + "/accept", json={"reviewed": True}
        ).status_code
        == 409
    )


def test_legacy_story_append_is_atomic(api):
    book, root, _ch = setup(api)
    backup = api.post(book + "/export?format=writer").json()
    backup["generation_tasks"] = [
        {
            "id": "task",
            "request": {"kind": "story", "copies": 1},
            "steps": [],
            "status": "done",
        }
    ]
    backup["drafts"] = [
        {
            "id": str(i),
            "created": "2026-01-01T00:00:00+00:00",
            "task_id": "task",
            "kind": "story",
            "meta": {"title": k},
            "rev": 1,
            "target": root["id"],
            "content": k + "正文",
        }
        for i, k in enumerate(["背景", "冲突", "结局"])
    ]
    restored = ok(
        api.post(
            "backups/import",
            files={"file": ("old.writer", json.dumps(backup).encode())},
        )
    )
    path = "projects/" + restored["id"]
    first, second, third = ok(api.get(path))["drafts"]
    saved = ok(api.post("drafts/" + first["id"] + "/accept", json={}))
    url = "drafts/" + second["id"] + "/accept"
    args = {
        "mode": "append",
        "reviewed": True,
        "target_rev": saved["rev"],
        "story_ids": [third["id"], second["id"]],
    }
    assert api.post(url, json=args | {"target_rev": 1}).status_code == 409
    assert (
        api.post(
            url, json=args | {"story_ids": [first["id"], second["id"]]}
        ).status_code
        == 409
    )
    assert [d["status"] for d in ok(api.get(path))["drafts"]] == [
        "accepted",
        "pending",
        "pending",
    ]
    result = ok(api.post(url, json=args))
    assert result["content"] == "背景正文\n\n【冲突】\n冲突正文\n\n【结局】\n结局正文"
    assert result["rev"] == 3
    assert all(d["status"] == "accepted" for d in ok(api.get(path))["drafts"])
    assert api.post(url, json=args).status_code == 409


def test_workspace_reads_task_and_drafts_from_same_commit(api, monkeypatch):
    book, root, _chapter = setup(api)
    original_rows = library.rows

    async def complete_mid_read(db, cls, pid):
        result = await original_rows(db, cls, pid)
        if cls is Draft:
            async with write() as writer:
                task = Task(
                    project_id=pid, request={"kind": "story"}, steps=[], status="done"
                )
                writer.add(task)
                await writer.flush()
                writer.add(
                    Draft(
                        project_id=pid,
                        task_id=task.id,
                        target=root["id"],
                        kind="story",
                        rev=1,
                        content="总纲",
                        meta={},
                    )
                )
        return result

    with monkeypatch.context() as patch:
        patch.setattr(library, "rows", complete_mid_read)
        before = ok(api.get(book))
    assert not before["tasks"] and not before["drafts"]
    after = ok(api.get(book))
    assert after["drafts"][0]["task_id"] == after["tasks"][0]["id"]


@pytest.mark.parametrize("kind", ["review", "write"])
def test_repair_after_marking_chapter_reviewed(api, model, kind):
    book, request, _, data = review_chapter(api, kind, upstream=True)
    url = "chapters/" + request["target"]
    assert ok(api.get(url))["stale"]
    assert data["tasks"][-1]["status"] == "conflict"
    ok(api.patch(url, json={"rev": 2, "stale": False}))
    review = ok(api.get(book))["memory"][0]
    assert review["rev"] == 2 and review["usable_rev"] == 3
    if kind == "review":
        ok(api.post("memory-changes/" + review["id"] + "/confirm"))
    else:
        assert (
            api.post("memory-changes/" + review["id"] + "/confirm").status_code == 409
        )
    prompt = ok(api.post("generations/preview", json=request))["prompt"]
    assert ("尚未采纳的正文" in prompt) == (kind == "write")
    ok(api.post("generations", json=request))
    draft = wait(api, book)["drafts"][-1]
    assert draft["kind"] == "repair" and draft["rev"] == 3
    accept = "drafts/" + draft["id"] + "/accept"
    ok(api.patch(url, json={"rev": 3, "locked": True}))
    assert api.post(accept, json={}).status_code == 409
    ok(api.patch(url, json={"rev": 4, "locked": False}))
    assert ok(api.get(book))["drafts"][-1]["usable_rev"] == 5
    assert ok(api.post(accept, json={}))["body"] == draft["content"]


def test_flag_change_cannot_reactivate_invalidated_review(api, model):
    book, request, _, _ = review_chapter(api)
    url = "chapters/" + request["target"]
    current = ok(api.get(url))
    ok(api.patch(url, json={"rev": current["rev"], "body": "审校后改掉正文"}))
    current = ok(api.get(url))
    ok(api.patch(url, json={"rev": current["rev"], "stale": False}))
    review = ok(api.get(book))["memory"][0]
    assert review["status"] == "pending" and "usable_rev" not in review
    assert api.post("generations", json=request).status_code == 409
    assert api.post("memory-changes/" + review["id"] + "/confirm").status_code == 409


def test_manual_upstream_edit_keeps_downstream_review_usable(api, model):
    book, request, _, _ = review_chapter(api)
    root = ok(api.get(book))["entries"][0]
    ok(
        api.patch(
            "entries/" + root["id"],
            json={"rev": root["rev"], "content": "作者手动修改总纲"},
        )
    )
    chapter = ok(api.get("chapters/" + request["target"]))
    assert chapter["stale"] is True
    review = ok(api.get(book))["memory"][0]
    assert review["status"] == "pending"
    assert api.post("generations/preview", json=request).status_code == 200
