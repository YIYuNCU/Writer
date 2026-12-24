import json

from test_writer import ok, setup, wait

from app.providers import Provider


def test_batch_summary_and_review_accept_rich_model_output(api, monkeypatch):
    calls = []

    async def fake(self, prompt, structured):
        text = str(prompt)
        calls.append(text)
        if "提取章节摘要" in text:
            payload = {
                "summary": "林知夏在走廊失控，三人接力保护。",
                "characters": [
                    {
                        "name": "林知夏",
                        "location": "无障碍卫生间内",
                        "knowledge": ["知道舍友在门外"],
                        "items": ["书包", "补液盐"],
                        "relationship_changes": ["开始接受帮助"],
                    }
                ],
                "timeline": [{"time": "11:32", "event": "收卷铃响"}],
                "clues": [
                    {
                        "type": "物品伏笔",
                        "content": "蓝色紧急呼叫按钮",
                        "status": "埋设",
                    }
                ],
                "events": [
                    {
                        "order": 1,
                        "time": "11:32",
                        "location": "走廊",
                        "characters": ["林知夏"],
                        "event": "收卷铃响",
                        "evidence": "原文",
                        "confidence": "explicit",
                    }
                ],
                "handoff": {
                    "end_time": "11:50",
                    "end_location": "卫生间门外",
                    "present_characters": ["沈知夏"],
                    "open_threads": ["是否去校医院"],
                    "next_hint": "从门内独处写起",
                },
            }
            yield json.dumps(payload, ensure_ascii=False), {}
        elif "对照" in text:
            # Some models return a bare empty array despite the object schema.
            yield "[]", {}
        else:
            yield "正文", {}

    monkeypatch.setattr(Provider, "stream", fake)
    book, _root, ch = setup(api)
    pid = ch["project_id"]
    ok(api.patch("chapters/" + ch["id"], json={"rev": 1, "body": "林知夏在走廊失控。"}))
    ok(
        api.post(
            "generations",
            json={"project_id": pid, "kind": "review", "target": ch["id"]},
        )
    )
    data = wait(api, book)
    task = data["tasks"][-1]
    assert task["status"] == "done", task
    assert not data["usage"] or all(not u["error"] for u in data["usage"])
    review = data["memory"][0]
    assert review["issues"] == []
    details = review["details"]
    assert details["summary"].startswith("林知夏在走廊失控")
    assert details["characters"] == [
        "林知夏：位置：无障碍卫生间内；知道：知道舍友在门外；持有：书包；补液盐；关系变化：开始接受帮助"
    ]
    assert details["timeline"] == ["11:32：收卷铃响"]
    assert details["clues"] == ["物品伏笔：蓝色紧急呼叫按钮（埋设）"]
    assert details["events"][0]["time"] == "11:32"
    assert details["handoff"]["end_location"] == "卫生间门外"
    # Both structured steps succeed on the first attempt.
    assert len(calls) == 2
    steps = ok(api.get(f"tasks/{task['id']}/steps"))
    assert all(s["attempts"] == 1 for s in steps)


def test_repair_allowed_when_upstream_invalidates_unchanged_pending_draft(
    api, monkeypatch
):
    async def fake(self, prompt, structured):
        text = str(prompt)
        if "批量写作前规划时间线" in text:
            yield json.dumps(
                {
                    "chapters": [
                        {"title": "第一章", "events": []},
                        {"title": "第二章", "events": []},
                    ]
                }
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
                            "evidence": "细节问题",
                            "suggestion": "建议修改",
                        }
                    ]
                },
                ensure_ascii=False,
            ), {}
        elif "依据章纲" in text:
            yield ("正文二" if "第二章章纲" in text else "正文一"), {}
        else:
            yield "其他", {}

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
    ok(
        api.post(
            "generations",
            json={
                "project_id": pid,
                "kind": "write",
                "target": ch1["id"],
                "batch": [ch1["id"], ch2["id"]],
            },
        )
    )
    data = wait(api, book)
    task = data["tasks"][-1]
    assert task["status"] == "done", task
    ch2_draft = next(
        d
        for d in data["drafts"]
        if d["kind"] == "write" and d["target"] == ch2["id"]
    )
    ch2_review = next(m for m in data["memory"] if m["target"] == ch2["id"])
    assert ch2_review["draft_id"] == ch2_draft["id"]
    ch1_draft = next(
        d
        for d in data["drafts"]
        if d["kind"] == "write" and d["target"] == ch1["id"]
    )
    # Re-writing chapter 1 through AI acceptance invalidates downstream records.
    ok(
        api.post(
            f"drafts/{ch1_draft['id']}/accept",
            json={"mode": "replace", "text": "作者改写后的第一章"},
        )
    )
    state = ok(api.get(book))
    draft = next(d for d in state["drafts"] if d["id"] == ch2_draft["id"])
    review = next(m for m in state["memory"] if m["id"] == ch2_review["id"])
    chapter = next(e for e in state["entries"] if e["id"] == ch2["id"])
    assert draft["stale"] is True and review["status"] == "stale"
    assert draft["fingerprint"] == chapter["fingerprint"]
    assert review["fingerprint"] == chapter["fingerprint"]
    preview = ok(
        api.post(
            "generations/preview",
            json={
                "project_id": pid,
                "kind": "repair",
                "target": ch2["id"],
                "review_id": review["id"],
                "issue_indices": [0],
            },
        )
    )
    assert "正文二" in preview["prompt"]
    assert "建议修改" in preview["prompt"]


def test_manual_repair_resolves_issues_and_updates_review_version(api, monkeypatch):
    async def fake(self, prompt, structured):
        if "提取章节摘要" in prompt:
            yield json.dumps(
                {
                    "summary": "摘要",
                    "characters": [],
                    "timeline": [],
                    "clues": [],
                }
            ), {}
        elif "对照" in prompt:
            yield json.dumps(
                {
                    "issues": [
                        {
                            "severity": "major",
                            "paragraph": 2,
                            "evidence": "第二段时间矛盾",
                            "suggestion": "改为傍晚",
                        },
                        {
                            "severity": "minor",
                            "paragraph": 0,
                            "evidence": "章纲细节",
                            "suggestion": "调整顺序",
                        },
                    ]
                },
                ensure_ascii=False,
            ), {}
        else:
            yield "其他", {}

    monkeypatch.setattr(Provider, "stream", fake)
    book, _root, ch = setup(api)
    pid = ch["project_id"]
    ok(api.patch("chapters/" + ch["id"], json={"rev": 1, "body": "第一段。\n第二段。"}))
    ok(
        api.post(
            "generations",
            json={"project_id": pid, "kind": "review", "target": ch["id"]},
        )
    )
    data = wait(api, book)
    review = data["memory"][-1]
    assert review["issues"][0]["paragraph"] == 2
    # Manual editing does not automatically expire the review result.
    chapter = ok(api.get("chapters/" + ch["id"]))
    ok(
        api.patch(
            "chapters/" + ch["id"],
            json={"rev": chapter["rev"], "body": "第一段。\n傍晚第二段。"},
        )
    )
    shown = next(m for m in ok(api.get(book))["memory"] if m["id"] == review["id"])
    assert shown["status"] == review["status"]
    chapter = ok(api.get("chapters/" + ch["id"]))
    partial = ok(
        api.post(
            f"memory-changes/{review['id']}/manual-repair",
            json={"indices": [0]},
        )
    )
    assert partial["status"] == "pending"
    assert partial["issues"][0]["resolved"] is True
    assert partial["issues"][0]["manual"] is True
    assert partial["issues"][1].get("resolved") is not True
    assert partial["rev"] == chapter["rev"]
    assert partial["fingerprint"] == chapter["fingerprint"]
    # Resolved issues are excluded from AI repair selection.
    assert api.post(
        "generations/preview",
        json={
            "project_id": pid,
            "kind": "repair",
            "target": ch["id"],
            "review_id": review["id"],
            "issue_indices": [0],
        },
    ).status_code == 422
    done = ok(
        api.post(f"memory-changes/{review['id']}/manual-repair", json={})
    )
    assert done["status"] == "confirmed"
    assert all(item.get("resolved") for item in done["issues"])
    assert api.post(
        f"memory-changes/{review['id']}/manual-repair", json={}
    ).status_code == 422


def test_ai_repair_clears_manual_review_markers(api, monkeypatch):
    async def fake(self, prompt, structured):
        if "提取章节摘要" in prompt:
            yield json.dumps(
                {
                    "summary": "摘要",
                    "characters": [],
                    "timeline": [],
                    "clues": [],
                }
            ), {}
        elif "修复本章正文" in prompt:
            yield "AI 修复后的正文。", {}
        elif "对照" in prompt:
            yield json.dumps(
                {
                    "issues": [
                        {
                            "severity": "major",
                            "paragraph": 1,
                            "evidence": "问题一",
                            "suggestion": "建议一",
                        },
                        {
                            "severity": "minor",
                            "paragraph": 2,
                            "evidence": "问题二",
                            "suggestion": "建议二",
                        },
                    ]
                },
                ensure_ascii=False,
            ), {}
        else:
            yield "其他", {}

    monkeypatch.setattr(Provider, "stream", fake)
    book, _root, ch = setup(api)
    pid = ch["project_id"]
    ok(
        api.patch(
            "chapters/" + ch["id"],
            json={"rev": 1, "body": "第一段。\n第二段。"},
        )
    )
    ok(
        api.post(
            "generations",
            json={"project_id": pid, "kind": "review", "target": ch["id"]},
        )
    )
    data = wait(api, book)
    review = data["memory"][-1]
    # One issue is manually repaired; the other remains for AI repair.
    ok(
        api.post(
            f"memory-changes/{review['id']}/manual-repair",
            json={"indices": [0]},
        )
    )
    ok(
        api.post(
            "generations",
            json={
                "project_id": pid,
                "kind": "repair",
                "target": ch["id"],
                "review_id": review["id"],
                "issue_indices": [1],
            },
        )
    )
    repaired = wait(api, book)
    draft = next(
        d
        for d in reversed(repaired["drafts"])
        if d["kind"] == "repair" and d["status"] == "pending"
    )
    saved = ok(api.post(f"drafts/{draft['id']}/accept", json={}))
    assert saved["body"] == "AI 修复后的正文。"
    state = ok(api.get(book))
    cleared = next(m for m in state["memory"] if m["id"] == review["id"])
    assert cleared["status"] == "stale"
    assert len(cleared["issues"]) == 2
    assert all(item.get("cleared") is True for item in cleared["issues"])
    assert all(item.get("cleared_by") == "ai_repair" for item in cleared["issues"])


def test_review_accepts_single_issue_object_and_severity_synonyms(api, monkeypatch):
    async def fake(self, prompt, structured):
        if "提取章节摘要" in prompt:
            yield json.dumps(
                {
                    "summary": "摘要",
                    "characters": [],
                    "timeline": [],
                    "clues": [],
                }
            ), {}
        elif "对照" in prompt:
            yield json.dumps(
                {
                    "severity": "严重",
                    "evidence": "时间矛盾",
                    "suggestion": "改为傍晚",
                },
                ensure_ascii=False,
            ), {}
        else:
            yield "其他", {}

    monkeypatch.setattr(Provider, "stream", fake)
    book, _root, ch = setup(api)
    ok(api.patch("chapters/" + ch["id"], json={"rev": 1, "body": "正文"}))
    ok(
        api.post(
            "generations",
            json={
                "project_id": ch["project_id"],
                "kind": "review",
                "target": ch["id"],
            },
        )
    )
    data = wait(api, book)
    memory = data["memory"][-1]
    assert memory["issues"] == [
        {
            "severity": "major",
            "paragraph": 1,
            "evidence": "时间矛盾",
            "suggestion": "改为傍晚",
            "anchor": "正文",
        }
    ]
