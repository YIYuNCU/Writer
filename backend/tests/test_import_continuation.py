import json
import time

from test_writer import ok, setup, wait

from app.providers import Provider


def test_document_resplit_modes(api):
    _book, _root, ch = setup(api)
    pid = ch["project_id"]
    text = "===== 第一节 =====\n内容一\n===== 第二节 =====\n内容二"
    doc = ok(
        api.post(
            "documents/import",
            data={"project_id": pid},
            files={"file": ("marked.txt", text.encode())},
        )
    )
    assert len({c["chapter"] for c in doc["chunks"]}) == 1
    options = {"mode": "regex", "pattern": r"^=====.*=====$"}
    preview = ok(api.post(f"documents/{doc['id']}/split/preview", json=options))
    assert [c["title"] for c in preview["chapters"]] == [
        "===== 第一节 =====",
        "===== 第二节 =====",
    ]
    # Preview must not mutate the stored document.
    unchanged = ok(api.get(f"documents/{doc['id']}"))
    assert len({c["chapter"] for c in unchanged["chunks"]}) == 1
    applied = ok(api.post(f"documents/{doc['id']}/split", json=options))
    assert [c["title"] for c in applied["chapters"]] == [
        "===== 第一节 =====",
        "===== 第二节 =====",
    ]
    stored = ok(api.get(f"documents/{doc['id']}"))
    assert len({c["chapter"] for c in stored["chunks"]}) == 2
    assert api.post(
        f"documents/{doc['id']}/split/preview",
        json={"mode": "regex", "pattern": "("},
    ).status_code == 422

    long_doc = ok(
        api.post(
            "documents/import",
            data={"project_id": pid},
            files={"file": ("long.txt", ("甲" * 600).encode())},
        )
    )
    sized = ok(
        api.post(
            f"documents/{long_doc['id']}/split",
            json={"mode": "size", "max_chars": 200},
        )
    )
    assert len(sized["chapters"]) == 3
    assert all(c["chars"] == 200 for c in sized["chapters"])
    assert "".join(c["text"] for c in sized["chunks"]) == "甲" * 600


def test_resplit_marks_referenced_entries_stale(api):
    book, _root, ch = setup(api)
    pid = ch["project_id"]
    doc = ok(
        api.post(
            "documents/import",
            data={"project_id": pid},
            files={"file": ("story.txt", ("第一段\n" * 200).encode())},
        )
    )
    volume = ok(api.post(f"documents/{doc['id']}/preserve"))
    chapter = next(
        e for e in ok(api.get(book))["entries"] if e["parent"] == volume["id"]
    )
    assert chapter["stale"] is False
    ok(
        api.post(
            f"documents/{doc['id']}/split",
            json={"mode": "size", "max_chars": 100},
        )
    )
    refreshed = ok(api.get("entries/" + chapter["id"]))
    assert refreshed["stale"] is True


def test_extract_story_from_document_map_reduce(api, monkeypatch):
    prompts = []

    async def fake(self, prompt, structured):
        text = str(prompt)
        prompts.append(text)
        if "整合为一份完整的全书总纲" in text:
            yield json.dumps(
                {
                    "items": [
                        {"title": "背景设定", "content": "雾港与旧灯塔"},
                        {"title": "主线剧情", "content": "追查十年前的信"},
                    ]
                },
                ensure_ascii=False,
            ), {}
        else:
            index = "一" if "参考片段 1" in text else "二"
            yield json.dumps(
                {"items": [{"title": "要点", "content": "片段要点" + index}]},
                ensure_ascii=False,
            ), {}

    monkeypatch.setattr(Provider, "stream", fake)
    book, root, ch = setup(api)
    pid = ch["project_id"]
    doc = ok(
        api.post(
            "documents/import",
            data={"project_id": pid},
            files={"file": ("book.txt", ("甲" * 10000).encode())},
        )
    )
    request = {
        "project_id": pid,
        "kind": "extract_story",
        "target": root["id"],
        "document": doc["id"],
        "chunks": [0, 1],
    }
    preview = ok(api.post("generations/preview", json=request))
    assert "参考片段" in preview["prompt"]
    ok(api.post("generations", json=request))
    data = wait(api, book)
    task = data["tasks"][-1]
    assert task["status"] == "done", task
    steps = ok(api.get(f"tasks/{task['id']}/steps"))
    assert [s["stage"] for s in steps] == [
        "observe_story",
        "observe_story",
        "synthesize_story",
    ]
    synth = next(p for p in prompts if "整合为一份完整的全书总纲" in p)
    assert "片段要点一" in synth and "片段要点二" in synth
    draft = data["drafts"][-1]
    assert draft["kind"] == "story" and draft["meta"]["extracted"] is True
    assert "【背景设定】\n雾港与旧灯塔" in draft["content"]
    accepted = ok(
        api.post(f"drafts/{draft['id']}/accept", json={"mode": "replace"})
    )
    assert "追查十年前的信" in accepted["content"]


def test_extract_timeline_accepts_into_matching_chapters(api, monkeypatch):
    prompts = []

    async def fake(self, prompt, structured):
        text = str(prompt)
        prompts.append(text)
        if "按原文顺序提取章纲" in text:
            name = "第一章 雾" if "第一章 雾" in text else "第二章 雨"
            yield json.dumps(
                {"items": [{"title": name, "content": name + "章纲"}]},
                ensure_ascii=False,
            ), {}
        elif "提取结构化时间线" in text:
            first = "第一章 雾" in text
            name = "第一章 雾" if first else "第二章 雨"
            yield json.dumps(
                {
                    "chapters": [
                        {
                            "title": name,
                            "events": [
                                {
                                    "order": 1,
                                    "time": "第一日清晨" if first else "第一日傍晚",
                                    "location": "港口" if first else "灯塔",
                                    "characters": ["林深"],
                                    "event": "抵达港口" if first else "发现灯光",
                                    "evidence": "原文",
                                    "confidence": "explicit",
                                }
                            ],
                        }
                    ]
                },
                ensure_ascii=False,
            ), {}
        else:
            yield json.dumps({"items": []}), {}

    monkeypatch.setattr(Provider, "stream", fake)
    book, root, ch = setup(api)
    pid = ch["project_id"]
    raw = "第一章 雾\n林深抵达港口。\n第二章 雨\n他在灯塔发现灯光。"
    doc = ok(
        api.post(
            "documents/import",
            data={"project_id": pid},
            files={"file": ("novel.txt", raw.encode())},
        )
    )
    volume = ok(api.post(f"documents/{doc['id']}/preserve"))
    entries_before = ok(api.get(book))["entries"]
    chapters = [
        e for e in entries_before if e["kind"] == "chapter" and e["parent"] == volume["id"]
    ]
    assert len(chapters) == 2

    # Extracting chapter outlines updates the preserved source chapters in place.
    ok(
        api.post(
            "generations",
            json={
                "project_id": pid,
                "kind": "extract",
                "target": volume["id"],
                "document": doc["id"],
                "chunks": [0, 1],
            },
        )
    )
    outline_data = wait(api, book)
    outlines = sorted(
        [d for d in outline_data["drafts"] if d["kind"] == "extract"],
        key=lambda d: d["meta"].get("source_chapter", -1),
    )
    assert len(outlines) == 2
    assert [d["meta"]["source_chapter"] for d in outlines] == [0, 1]
    for draft in outlines:
        ok(api.post(f"drafts/{draft['id']}/accept", json={"mode": "replace"}))
    after_outline = ok(api.get(book))["entries"]
    assert len(
        [e for e in after_outline if e["kind"] == "chapter" and e["parent"] == volume["id"]]
    ) == 2
    updated = {e["id"]: e for e in after_outline}
    assert "章纲" in updated[chapters[0]["id"]]["content"]
    assert updated[chapters[0]["id"]]["body"].startswith("林深抵达港口")

    ok(
        api.post(
            "generations",
            json={
                "project_id": pid,
                "kind": "extract_timeline",
                "target": root["id"],
                "document": doc["id"],
                "chunks": [0, 1],
            },
        )
    )
    timeline_data = wait(api, book)
    task = timeline_data["tasks"][-1]
    assert task["status"] == "done", task
    timeline_drafts = [
        d for d in timeline_data["drafts"] if d["kind"] == "timeline"
    ]
    assert len(timeline_drafts) == 2
    assert {d["meta"]["source_chapter"] for d in timeline_drafts} == {0, 1}
    assert any("提取结构化时间线" in p for p in prompts)
    for draft in sorted(timeline_drafts, key=lambda d: d["meta"]["source_chapter"]):
        saved = ok(
            api.post(f"drafts/{draft['id']}/accept", json={"mode": "replace"})
        )
        assert saved["kind"] == "chapter"
    ledger = ok(api.get(f"projects/{pid}/timeline"))["chapters"]
    by_chapter = {c["chapter_id"]: c for c in ledger}
    first = by_chapter[chapters[0]["id"]]
    second = by_chapter[chapters[1]["id"]]
    assert first["status"] == "confirmed" and first["events"][0]["time"] == "第一日清晨"
    assert second["status"] == "confirmed" and second["events"][0]["event"] == "发现灯光"


def test_ai_split_generates_candidate_and_preserves_text(api, monkeypatch):
    prompts = []

    async def fake(self, prompt, structured):
        text = str(prompt)
        prompts.append(text)
        if "第 1/2 个片段" in text:
            yield json.dumps(
                {
                    "continues_previous": False,
                    "chapters": [{"title": "第一章 开端", "anchor": "开头锚点"}],
                },
                ensure_ascii=False,
            ), {}
        else:
            yield json.dumps(
                {
                    "continues_previous": True,
                    "chapters": [{"title": "第二章 转折", "anchor": "中段过渡。"}],
                },
                ensure_ascii=False,
            ), {}

    monkeypatch.setattr(Provider, "stream", fake)
    book, _root, ch = setup(api)
    pid = ch["project_id"]
    first = "开头锚点。" + "甲" * (5000 - len("开头锚点。"))
    raw = first + "\n中段过渡。\n" + "乙" * 120
    doc = ok(
        api.post(
            "documents/import",
            data={"project_id": pid},
            files={"file": ("long.txt", raw.encode())},
        )
    )
    assert len(doc["chunks"]) == 2
    request = {
        "project_id": pid,
        "kind": "ai_split",
        "target": ch["id"],
        "document": doc["id"],
        "chunks": [0, 1],
    }
    preview = ok(api.post("generations/preview", json=request))
    assert "AI 拆分章节" in preview["prompt"]
    assert "第 1/2 个片段" in preview["prompt"]
    ok(api.post("generations", json=request))
    data = wait(api, book)
    task = data["tasks"][-1]
    assert task["status"] == "done", task
    assert task["split_count"] == 2
    steps = ok(api.get(f"tasks/{task['id']}/steps"))
    assert [s["stage"] for s in steps] == ["split_chunk", "split_chunk"]
    assert any("第 2/2 个片段" in p for p in prompts)
    draft = data["drafts"][-1]
    assert draft["kind"] == "ai_split"
    assert draft["meta"]["chapters"] == 2
    assert [r["title"] for r in draft["meta"]["ranges"]] == [
        "第一章 开端",
        "第二章 转折",
    ]
    assert "AI 拆分方案：2 章" in draft["content"]
    saved = ok(api.post(f"drafts/{draft['id']}/accept", json={"mode": "replace"}))
    assert [c["title"] for c in saved["chapters"]] == ["第一章 开端", "第二章 转折"]
    project = ok(api.get(book))
    volumes = [
        e
        for e in project["entries"]
        if e["kind"] == "volume" and e["meta"].get("source") == doc["id"]
    ]
    assert len(volumes) == 1
    volume = volumes[0]
    merged = [
        e
        for e in project["entries"]
        if e["kind"] == "chapter" and e["parent"] == volume["id"]
    ]
    assert [c["title"] for c in merged] == ["第一章 开端", "第二章 转折"]
    assert merged[0]["body"].startswith("开头锚点。")
    assert merged[1]["body"].startswith("中段过渡。")
    assert merged[0]["meta"]["source_chapter"] == 0
    assert merged[1]["meta"]["source_chapter"] == 1
    assert any("开头锚点。" in line for line in merged[0]["meta"]["protected"])
    assert saved["volume_id"] == volume["id"]
    same = ok(api.post(f"documents/{doc['id']}/preserve"))
    assert same["id"] == volume["id"]
    assert (
        len(
            [
                e
                for e in ok(api.get(book))["entries"]
                if e["kind"] == "chapter" and e["parent"] == volume["id"]
            ]
        )
        == 2
    )
    stored = ok(api.get(f"documents/{doc['id']}"))
    grouped = {}
    order = []
    for chunk in stored["chunks"]:
        if chunk["chapter"] not in grouped:
            grouped[chunk["chapter"]] = []
            order.append(chunk["chapter"])
        grouped[chunk["chapter"]].append(chunk["text"])
    restored = "\n".join("".join(grouped[chapter]) for chapter in order)
    assert restored == raw.replace("\n", "\n")
    assert api.post("generations/preview", json=request | {"chunks": [0]}).status_code == 422


def test_ai_split_rejects_stale_document_on_accept(api, monkeypatch):
    async def fake(self, prompt, structured):
        yield json.dumps(
            {
                "continues_previous": False,
                "chapters": [{"title": "第一章", "anchor": "原文开头"}],
            },
            ensure_ascii=False,
        ), {}

    monkeypatch.setattr(Provider, "stream", fake)
    book, _root, ch = setup(api)
    pid = ch["project_id"]
    doc = ok(
        api.post(
            "documents/import",
            data={"project_id": pid},
            files={"file": ("book.txt", ("原文开头。\n" + "字" * 300).encode())},
        )
    )
    request = {
        "project_id": pid,
        "kind": "ai_split",
        "target": ch["id"],
        "document": doc["id"],
        "chunks": [0],
    }
    ok(api.post("generations", json=request))
    data = wait(api, book)
    draft = data["drafts"][-1]
    ok(
        api.post(
            f"documents/{doc['id']}/split",
            json={"mode": "size", "max_chars": 100},
        )
    )
    assert api.post(
        f"drafts/{draft['id']}/accept", json={"mode": "replace"}
    ).status_code == 409


def test_expand_extracted_chapter_outline_uses_source(api, monkeypatch):
    prompts = []

    async def fake(self, prompt, structured):
        prompts.append(str(prompt))
        yield json.dumps(
            {
                "items": [
                    {"title": "章纲", "content": "拓展后的详细章纲：补充分场与动机。"}
                ]
            },
            ensure_ascii=False,
        ), {}

    monkeypatch.setattr(Provider, "stream", fake)
    book, root, ch = setup(api)
    pid = ch["project_id"]
    raw = "第一章 雾\n林深在雾夜抵达港口，收到一封旧信。"
    doc = ok(
        api.post(
            "documents/import",
            data={"project_id": pid},
            files={"file": ("novel.txt", raw.encode())},
        )
    )
    volume = ok(api.post(f"documents/{doc['id']}/preserve"))
    chapter = next(
        e for e in ok(api.get(book))["entries"] if e["parent"] == volume["id"]
    )
    ok(
        api.patch(
            "entries/" + chapter["id"],
            json={"rev": chapter["rev"], "content": "初始章纲：抵达港口。"},
        )
    )
    request = {
        "project_id": pid,
        "kind": "expand",
        "target": chapter["id"],
    }
    preview = ok(api.post("generations/preview", json=request))
    assert "初始章纲：抵达港口。" in preview["prompt"]
    assert "林深在雾夜抵达港口" in preview["prompt"]
    assert "深化当前设定、章节或大纲" in preview["prompt"]
    legacy = ok(
        api.post(
            "generations/preview",
            json={"project_id": pid, "kind": "expand_outline", "target": root["id"]},
        )
    )
    assert "深化当前设定、章节或大纲" in legacy["prompt"]
    ok(api.post("generations", json=request))
    data = wait(api, book)
    draft = data["drafts"][-1]
    assert draft["kind"] == "expand"
    saved = ok(
        api.post(
            f"drafts/{draft['id']}/accept",
            json={"mode": "replace", "text": draft["content"]},
        )
    )
    assert "拓展后的详细章纲" in saved["content"]
    assert "林深在雾夜抵达港口" in saved["body"]
    assert time.monotonic() > 0
