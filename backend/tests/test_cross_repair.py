import json
import time

from test_writer import ok, setup, wait

from app.providers import Provider


def wait_for(api, book, predicate, limit=240):
    data = None
    for _ in range(limit):
        data = ok(api.get(book))
        if predicate(data):
            return data
        time.sleep(0.05)
    raise AssertionError(f"condition timeout: {data}")


def setup_cross_case(api, allowed=True):
    async def fake(self, prompt, structured):
        text = str(prompt)
        if "跨章修改前置一致性审校" in text:
            yield json.dumps(
                {
                    "allowed": allowed,
                    "reason": "改动会与上一章已确认时间线衔接" if allowed else "上一章已被审校确认，不能覆盖",
                    "conflicts": [] if allowed else ["上一章正文已确认"],
                },
                ensure_ascii=False,
            ), {}
        elif "本次选中的审校问题" in text:
            yield json.dumps(
                {
                    "current": "当前章节修复后的正文。",
                    "other_changes": [
                        {
                            "chapter": 1,
                            "title": "第一章 改标题",
                            "content": "上一章修改后的正文。",
                            "reason": "同步修复时间线",
                        }
                    ],
                },
                ensure_ascii=False,
            ), {}
        elif "提取章节摘要" in text:
            yield json.dumps(
                {
                    "summary": "摘要",
                    "characters": [],
                    "timeline": [],
                    "clues": [],
                    "events": [],
                }
            ), {}
        elif "对照" in text:
            yield json.dumps(
                {
                    "issues": [
                        {
                            "severity": "minor",
                            "paragraph": 1,
                            "evidence": "当前正文",
                            "suggestion": "上一章应修改",
                        }
                    ]
                },
                ensure_ascii=False,
            ), {}
        else:
            yield "其他", {}

    return fake


def test_cross_chapter_repair_checks_other_review_and_rereviews_modified(api, monkeypatch):
    prompts = []

    async def fake(self, prompt, structured):
        prompts.append(str(prompt))
        async for item in setup_cross_case(api, True)(self, prompt, structured):
            yield item

    monkeypatch.setattr(Provider, "stream", fake)
    book, root, ch1 = setup(api)
    pid = ch1["project_id"]
    ok(
        api.patch(
            "entries/" + ch1["id"],
            json={"rev": 1, "title": "第一章 原题", "content": "章纲一", "body": "旧正文。"},
        )
    )
    ch2 = ok(
        api.post(
            book + "/outline",
            json={
                "kind": "chapter",
                "title": "第二章",
                "parent": root["id"],
                "content": "章纲二",
            },
        )
    )
    ok(
        api.patch(
            "entries/" + ch2["id"],
            json={"rev": 1, "body": "当前正文。"},
        )
    )
    ok(
        api.post(
            "generations",
            json={"project_id": pid, "kind": "review", "target": ch2["id"]},
        )
    )
    reviewed = wait(api, book)
    review = reviewed["memory"][-1]
    ok(
        api.post(
            "generations",
            json={
                "project_id": pid,
                "kind": "repair",
                "target": ch2["id"],
                "review_id": review["id"],
            },
        )
    )
    data = wait_for(
        api,
        book,
        lambda d: any(
            draft["kind"] == "repair"
            and draft["meta"].get("other_changes")
            and draft["meta"]["other_changes"][0].get("status") == "allowed"
            for draft in d["drafts"]
        ),
    )
    assert any("跨章修改前置一致性审校" in p for p in prompts)
    assert any("旧正文。" in p for p in prompts)
    draft = next(
        d for d in reversed(data["drafts"]) if d["kind"] == "repair"
    )
    proposal = draft["meta"]["other_changes"][0]
    assert proposal["title"] == "第一章 原题"
    assert proposal["proposed_title"] == "第一章 改标题"
    assert proposal["status"] == "allowed"
    cross_tasks = [
        t for t in data["tasks"] if t["request"].get("kind") == "cross_review"
    ]
    assert len(cross_tasks) == 1 and cross_tasks[0]["status"] == "done"
    accepted = ok(api.post(f"drafts/{draft['id']}/accept", json={}))
    assert accepted["body"] == "当前章节修复后的正文。"
    assert set(accepted["modified_chapter_ids"]) == {ch1["id"], ch2["id"]}
    assert len(accepted["review_task_ids"]) == 2
    first = ok(api.get("chapters/" + ch1["id"]))
    assert first["title"] == "第一章 改标题"
    assert first["body"] == "上一章修改后的正文。"
    assert first["content"] == "章纲一"
    second = ok(api.get("chapters/" + ch2["id"]))
    assert second["body"] == "当前章节修复后的正文。"
    after = wait_for(
        api,
        book,
        lambda d: all(
            t["status"] not in ("queued", "running")
            for t in d["tasks"]
            if t["id"] in set(accepted["review_task_ids"])
        ),
    )
    review_targets = {
        t["request"]["target"]
        for t in after["tasks"]
        if t["id"] in set(accepted["review_task_ids"])
    }
    assert review_targets == {ch1["id"], ch2["id"]}
    assert all(
        t["status"] == "done"
        for t in after["tasks"]
        if t["id"] in set(accepted["review_task_ids"])
    )


def test_cross_chapter_repair_skips_denied_other_chapter(api, monkeypatch):
    async def fake(self, prompt, structured):
        async for item in setup_cross_case(api, False)(self, prompt, structured):
            yield item

    monkeypatch.setattr(Provider, "stream", fake)
    book, root, ch1 = setup(api)
    pid = ch1["project_id"]
    ok(
        api.patch(
            "entries/" + ch1["id"],
            json={"rev": 1, "content": "章纲一", "body": "旧正文。"},
        )
    )
    ch2 = ok(
        api.post(
            book + "/outline",
            json={
                "kind": "chapter",
                "title": "第二章",
                "parent": root["id"],
                "content": "章纲二",
            },
        )
    )
    ok(api.patch("entries/" + ch2["id"], json={"rev": 1, "body": "当前正文。"}))
    ok(
        api.post(
            "generations",
            json={"project_id": pid, "kind": "review", "target": ch2["id"]},
        )
    )
    reviewed = wait(api, book)
    review = reviewed["memory"][-1]
    ok(
        api.post(
            "generations",
            json={
                "project_id": pid,
                "kind": "repair",
                "target": ch2["id"],
                "review_id": review["id"],
            },
        )
    )
    data = wait_for(
        api,
        book,
        lambda d: any(
            draft["kind"] == "repair"
            and draft["meta"].get("other_changes")
            and draft["meta"]["other_changes"][0].get("status") == "denied"
            for draft in d["drafts"]
        ),
    )
    draft = next(d for d in reversed(data["drafts"]) if d["kind"] == "repair")
    assert "不能覆盖" in draft["meta"]["other_changes"][0]["review_reason"]
    accepted = ok(api.post(f"drafts/{draft['id']}/accept", json={}))
    assert accepted["body"] == "当前章节修复后的正文。"
    assert accepted["modified_chapter_ids"] == [ch2["id"]]
    assert len(accepted["review_task_ids"]) == 1
    first = ok(api.get("chapters/" + ch1["id"]))
    assert first["body"] == "旧正文。"
    assert first["title"] == "第一章"
