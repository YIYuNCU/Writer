import json

from test_writer import ok, setup, wait

from app.providers import Provider


def test_batch_revise_titles_inserts_and_appends_chapters(api, monkeypatch):
    async def fake(self, prompt, structured):
        text = str(prompt)
        if "批量修改章节" in text:
            yield json.dumps(
                {
                    "changes": [
                        {
                            "action": "revise",
                            "chapter": 1,
                            "title": "第一章 新标题",
                            "reason": "修改标题与章纲",
                            "content": "修改章纲一",
                        },
                        {
                            "action": "insert",
                            "chapter": 1,
                            "title": "插入章",
                            "reason": "扩张章节",
                            "content": "插入章纲",
                        },
                        {
                            "action": "append",
                            "title": "末尾新增章",
                            "reason": "补足结尾",
                            "content": "新增章纲",
                        },
                    ]
                },
                ensure_ascii=False,
            ), {}
        else:
            yield "其他", {}

    monkeypatch.setattr(Provider, "stream", fake)
    book, root, ch1 = setup(api)
    pid = ch1["project_id"]
    ok(api.patch("entries/" + ch1["id"], json={"rev": 1, "content": "原章纲一"}))
    ch2 = ok(
        api.post(
            book + "/outline",
            json={
                "kind": "chapter",
                "title": "第二章 原",
                "parent": root["id"],
                "content": "原章纲二",
            },
        )
    )
    ok(
        api.post(
            "generations",
            json={
                "project_id": pid,
                "kind": "revise_batch",
                "target": root["id"],
                "instruction": "修改标题并扩充章节",
            },
        )
    )
    data = wait(api, book)
    task = data["tasks"][-1]
    assert task["status"] == "done", task
    assert task["revise_count"] == 3
    drafts = [d for d in data["drafts"] if d["task_id"] == task["id"]]
    assert {d["meta"]["action"] for d in drafts} == {
        "revise",
        "insert",
        "append",
    }
    by_action = {d["meta"]["action"]: d for d in drafts}
    revised = ok(api.post(f"drafts/{by_action['revise']['id']}/accept", json={}))
    assert revised["id"] == ch1["id"]
    assert revised["title"] == "第一章 新标题"
    assert revised["content"] == "修改章纲一"
    inserted = ok(api.post(f"drafts/{by_action['insert']['id']}/accept", json={}))
    assert inserted["id"] not in {ch1["id"], ch2["id"]}
    assert inserted["title"] == "插入章"
    assert inserted["content"] == "插入章纲"
    appended = ok(api.post(f"drafts/{by_action['append']['id']}/accept", json={}))
    assert appended["id"] not in {ch1["id"], ch2["id"], inserted["id"]}
    assert appended["title"] == "末尾新增章"
    entries = ok(api.get(book))["entries"]
    ordered = sorted(
        [
            e
            for e in entries
            if e["kind"] == "chapter" and e["parent"] == root["id"]
        ],
        key=lambda e: e["position"],
    )
    assert [e["title"] for e in ordered] == [
        "第一章 新标题",
        "插入章",
        "第二章 原",
        "末尾新增章",
    ]
    assert [e["content"] for e in ordered] == [
        "修改章纲一",
        "插入章纲",
        "原章纲二",
        "新增章纲",
    ]


def test_single_revise_can_insert_new_chapter(api, monkeypatch):
    async def fake(self, prompt, structured):
        if "修改当前章节" in prompt:
            yield json.dumps(
                {
                    "changes": [
                        {
                            "action": "revise",
                            "chapter": 1,
                            "title": "第一章 改名",
                            "reason": "调整",
                            "content": "新章纲",
                        },
                        {
                            "action": "insert",
                            "chapter": 1,
                            "title": "第一章番外",
                            "reason": "补充",
                            "content": "番外章纲",
                        },
                    ]
                },
                ensure_ascii=False,
            ), {}
        else:
            yield "其他", {}

    monkeypatch.setattr(Provider, "stream", fake)
    book, root, ch = setup(api)
    ok(api.patch("entries/" + ch["id"], json={"rev": 1, "content": "原章纲"}))
    ok(
        api.post(
            "generations",
            json={
                "project_id": ch["project_id"],
                "kind": "revise",
                "target": ch["id"],
                "instruction": "改名并插入番外",
            },
        )
    )
    data = wait(api, book)
    drafts = [d for d in data["drafts"] if d["kind"] == "revise"]
    assert len(drafts) == 2
    for draft in drafts:
        ok(api.post(f"drafts/{draft['id']}/accept", json={}))
    entries = ok(api.get(book))["entries"]
    ordered = sorted(
        [
            e
            for e in entries
            if e["kind"] == "chapter" and e["parent"] == root["id"]
        ],
        key=lambda e: e["position"],
    )
    assert [e["title"] for e in ordered] == ["第一章 改名", "第一章番外"]
    assert [e["content"] for e in ordered] == ["新章纲", "番外章纲"]


def test_review_enriches_issue_paragraph_and_anchor(api, monkeypatch):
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
                            "severity": "minor",
                            "paragraph": 1,
                            "evidence": "第二段提到灯塔的光",
                            "suggestion": "核对灯光设定",
                        }
                    ]
                },
                ensure_ascii=False,
            ), {}
        else:
            yield "其他", {}

    monkeypatch.setattr(Provider, "stream", fake)
    book, _root, ch = setup(api)
    ok(
        api.patch(
            "chapters/" + ch["id"],
            json={"rev": 1, "body": "第一段。\n第二段提到灯塔的光。\n第三段。"},
        )
    )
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
    review = data["memory"][-1]
    assert review["issues"][0]["paragraph"] == 2
    assert review["issues"][0]["anchor"] == "第二段提到灯塔的光。"
