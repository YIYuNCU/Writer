import json
import os

from test_writer import ok, setup, wait

from app.context import Prompt
from app.db import Profile
from app.providers import Provider, normalize_usage


def test_prompt_layout_shares_stable_bible(api):
    book, root, ch = setup(api)
    pid = ch["project_id"]
    ok(api.patch("entries/" + root["id"], json={"rev": 1, "content": "故事核心谜题"}))
    ok(
        api.post(
            book + "/characters",
            json={"kind": "character", "title": "林深", "content": "旧照片修复师"},
        )
    )
    other = ok(
        api.post(
            book + "/outline",
            json={
                "kind": "chapter",
                "title": "第二章",
                "parent": root["id"],
                "content": "第二章大纲",
            },
        )
    )
    first = ok(
        api.post(
            "generations/preview",
            json={
                "project_id": pid,
                "kind": "write",
                "target": ch["id"],
                "instruction": "写第一段",
            },
        )
    )["prompt"]
    second = ok(
        api.post(
            "generations/preview",
            json={
                "project_id": pid,
                "kind": "write",
                "target": other["id"],
                "instruction": "写第二段",
            },
        )
    )["prompt"]
    summary = ok(
        api.post(
            "generations/preview",
            json={"project_id": pid, "kind": "review", "target": ch["id"]},
        )
    )["prompt"]
    assert first.startswith("作品：")
    assert "故事核心谜题" in first and "旧照片修复师" in first
    common = os.path.commonprefix([first, second])
    assert "作品：" in common
    assert "故事核心谜题" in common
    assert "旧照片修复师" in common
    assert "第二章大纲" not in common
    cross_kind = os.path.commonprefix([first, summary])
    assert "故事核心谜题" in cross_kind
    assert "旧照片修复师" in cross_kind


def test_provider_cache_request_shapes():
    base = {
        "name": "x",
        "base_url": "http://localhost/v1",
        "model": "demo",
        "context": 32768,
        "max_tokens": 4096,
        "temperature": 0.8,
        "timeout": 120,
        "retries": 0,
        "concurrency": 1,
        "extra": {},
        "native_json": True,
    }
    prompt = Prompt(
        "BIBLE\n\nRULES\n\nDYNAMIC",
        bible="BIBLE",
        rules="RULES",
        dynamic="DYNAMIC",
        parts=True,
    )
    anthropic = Provider(
        Profile(settings=base | {"protocol": "anthropic"}, has_key=False)
    )
    _, body = anthropic.request(prompt, structured=False)
    assert body["system"][0]["text"] == "BIBLE"
    assert body["system"][0]["cache_control"] == {"type": "ephemeral"}
    assert body["system"][1]["text"] == "RULES"
    assert body["messages"] == [{"role": "user", "content": "DYNAMIC"}]

    openai = Provider(Profile(settings=base | {"protocol": "openai"}, has_key=False))
    _, body = openai.request(prompt)
    assert body["messages"][0] == {"role": "system", "content": "BIBLE\n\nRULES"}
    assert body["messages"][1] == {"role": "user", "content": "DYNAMIC"}

    responses = Provider(
        Profile(settings=base | {"protocol": "responses"}, has_key=False)
    )
    _, body = responses.request(prompt)
    assert body["instructions"] == "BIBLE\n\nRULES"
    assert body["input"] == "DYNAMIC"
    assert body["store"] is False

    gemini = Provider(Profile(settings=base | {"protocol": "gemini"}, has_key=False))
    _, body = gemini.request(prompt)
    assert [p["text"] for p in body["systemInstruction"]["parts"]] == [
        "BIBLE",
        "RULES",
    ]
    assert body["contents"][0]["parts"][0]["text"] == "DYNAMIC"

    compatible = Provider(
        Profile(settings=base | {"protocol": "compatible"}, has_key=False)
    )
    _, body = compatible.request(prompt)
    assert body["messages"] == [
        {"role": "user", "content": "BIBLE\n\nRULES\n\nDYNAMIC"}
    ]
    # Custom legacy prompts keep the old single-user shape everywhere.
    _, body = anthropic.request("legacy prompt")
    assert "system" not in body
    assert body["messages"] == [{"role": "user", "content": "legacy prompt"}]


def test_usage_normalization_and_merge():
    assert normalize_usage(
        {"prompt_tokens": 100, "completion_tokens": 20, "prompt_tokens_details": {"cached_tokens": 60}},
        "openai",
    ) == {
        "input_tokens": 100,
        "output_tokens": 20,
        "total_tokens": 120,
        "cache_read_tokens": 60,
        "cache_write_tokens": 0,
        "cache_hit": True,
    }
    p = Provider.__new__(Provider)
    p.protocol = "anthropic"
    merged = p.merge_usage(
        {},
        {
            "input_tokens": 10,
            "output_tokens": 1,
            "cache_read_input_tokens": 90,
            "cache_creation_input_tokens": 5,
        },
    )
    assert merged["input_tokens"] == 105
    assert merged["cache_read_tokens"] == 90
    assert merged["cache_write_tokens"] == 5
    merged = p.merge_usage(merged, {"output_tokens": 42})
    assert merged["input_tokens"] == 105
    assert merged["output_tokens"] == 42
    assert merged["total_tokens"] == 147
    assert merged["cache_hit"] is True
    chunk = p.parse(
        {"type": "message_delta", "usage": {"output_tokens": 42}, "delta": {"stop_reason": "end_turn"}}
    )
    assert chunk[1] == {"output_tokens": 42}
    assert chunk[2] is True
    gemini = normalize_usage(
        {"promptTokenCount": 50, "candidatesTokenCount": 10, "totalTokenCount": 60, "cachedContentTokenCount": 20},
        "gemini",
    )
    assert gemini["cache_read_tokens"] == 20 and gemini["input_tokens"] == 50


def test_multi_copy_candidates_stay_with_their_review(api, monkeypatch):
    calls = {"write": 0}

    async def fake(self, prompt, structured):
        text = str(prompt)
        if "依据章纲" in text:
            calls["write"] += 1
            body = "候选甲" if calls["write"] == 1 else "候选乙"
            yield body, {}
        elif "提取章节摘要" in text:
            which = "甲" if "候选甲" in text else "乙"
            yield json.dumps(
                {"summary": "摘要" + which, "characters": [], "timeline": [], "clues": []}
            ), {}
        elif "对照" in text:
            yield json.dumps({"issues": []}), {}
        else:
            yield "其他", {}

    monkeypatch.setattr(Provider, "stream", fake)
    book, _root, ch = setup(api)
    ok(
        api.post(
            "generations",
            json={
                "project_id": ch["project_id"],
                "target": ch["id"],
                "kind": "write",
                "copies": 2,
            },
        )
    )
    data = wait(api, book)
    drafts = {d["id"]: d for d in data["drafts"]}
    reviews = data["memory"]
    assert len(reviews) == 2
    for review in reviews:
        draft = drafts[review["draft_id"]]
        expected = "摘要甲" if "甲" in draft["content"] else "摘要乙"
        assert review["details"]["summary"] == expected
        assert review["fingerprint"]


def test_fingerprints_flag_changes_and_versions(api, monkeypatch):
    async def fake(self, prompt, structured):
        text = str(prompt)
        if "对照" in text:
            yield json.dumps({"issues": []}), {}
        elif "提取章节摘要" in text:
            yield json.dumps(
                {"summary": "摘要", "characters": [], "timeline": [], "clues": []}
            ), {}
        else:
            yield json.dumps(
                {"items": [{"title": "背景设定", "content": "内容"}]}
            ), {}

    monkeypatch.setattr(Provider, "stream", fake)
    book, _root, ch = setup(api)
    ok(
        api.patch(
            "chapters/" + ch["id"],
            json={"rev": 1, "body": "第一版正文"},
        )
    )
    body = ok(api.get("chapters/" + ch["id"]))
    assert body["fingerprint"] and body["word_count"] == 5
    before = len(ok(api.get(f"chapters/{ch['id']}/versions")))
    # Rapid autosaves inside the coalescing window do not create extra snapshots.
    ok(
        api.patch(
            "chapters/" + ch["id"],
            json={"rev": 2, "body": "第一版正文续"},
        )
    )
    assert len(ok(api.get(f"chapters/{ch['id']}/versions"))) == before
    fp = ok(api.get("chapters/" + ch["id"]))["fingerprint"]
    flags_before = len(ok(api.get(f"chapters/{ch['id']}/versions")))
    locked = ok(
        api.patch("entries/" + ch["id"], json={"rev": 3, "locked": True})
    )
    ok(api.patch("entries/" + ch["id"], json={"rev": locked["rev"], "locked": False}))
    current = ok(api.get("chapters/" + ch["id"]))
    assert current["fingerprint"] == fp
    assert len(ok(api.get(f"chapters/{ch['id']}/versions"))) == flags_before
    # A review survives flag toggles; manual text edits do not automatically
    # expire the review result, but it is no longer current for the new text.
    ok(
        api.post(
            "generations",
            json={
                "project_id": ch["project_id"],
                "target": ch["id"],
                "kind": "review",
            },
        )
    )
    reviewed = wait(api, book)
    review = reviewed["memory"][0]
    assert review["fingerprint"] == fp
    initial_status = review["status"]
    ip = ok(api.get("chapters/" + ch["id"]))
    locked = ok(
        api.patch(
            "entries/" + ch["id"], json={"rev": ip["rev"], "locked": True}
        )
    )
    data = ok(api.get(book))
    assert data["memory"][0].get("usable_rev") == locked["rev"]
    unlocked = ok(
        api.patch(
            "entries/" + ch["id"], json={"rev": locked["rev"], "locked": False}
        )
    )
    changed = ok(
        api.patch(
            "entries/" + ch["id"],
            json={"rev": unlocked["rev"], "body": "真正改动后的正文"},
        )
    )
    assert changed["fingerprint"] != fp
    data = ok(api.get(book))
    assert data["memory"][0]["status"] == initial_status
    assert "usable_rev" not in data["memory"][0]


def test_migration_backfills_matching_fingerprints(scratch_dir):
    from alembic import command
    from alembic.config import Config
    from sqlalchemy import create_engine, text

    from app.db import ROOT, fingerprint_values, migrate

    engine = create_engine("sqlite:///" + (scratch_dir / "writer.db").as_posix())
    try:
        with engine.begin() as conn:
            cfg = Config()
            cfg.set_main_option("script_location", str(ROOT / "backend" / "migrations"))
            cfg.attributes["connection"] = conn
            command.upgrade(cfg, "002")
            entry = {
                "kind": "chapter",
                "parent": "",
                "position": 1,
                "title": "第一章",
                "content": "大纲",
                "body": "正文内容",
                "rich": {"type": "doc", "content": []},
                "meta": {"links": []},
                "locked": False,
                "stale": False,
                "rev": 2,
            }
            snapshot = entry | {"rev": 1, "id": "e1", "project_id": "p1", "created": "now"}
            draft_fp = fingerprint_values(entry)
            conn.execute(
                text("insert into projects values ('p1','now','书','{}',1)")
            )
            conn.execute(
                text(
                    "insert into entries (id,created,project_id,kind,parent,position,title,content,body,rich,meta,locked,stale,rev) "
                    "values ('e1','now','p1',:kind,:parent,:position,:title,:content,:body,:rich,:meta,:locked,:stale,:rev)"
                ),
                entry | {"rich": json.dumps(entry["rich"]), "meta": json.dumps(entry["meta"])},
            )
            conn.execute(
                text(
                    "insert into content_versions values ('v1','now','p1','e1',:snap)"
                ),
                {"snap": json.dumps(snapshot, ensure_ascii=False)},
            )
            conn.execute(
                text(
                    "insert into generation_tasks values ('t1','now','p1',:req,'done','',1,'[]','','{}')"
                ),
                {"req": "{}"},
            )
            conn.execute(
                text(
                    "insert into drafts (id,created,project_id,task_id,target,rev,kind,content,meta,status,stale) "
                    "values ('d1','now','p1','t1','e1',1,'write','候选','{}','pending',0)"
                )
            )
        with engine.begin() as conn:
            migrate(conn)
            entry_row = conn.execute(text("select fingerprint, word_count, deleted from entries")).one()
            assert entry_row[1] == 4 and entry_row[2] == 0
            assert entry_row[0] == draft_fp
            draft_row = conn.execute(text("select fingerprint from drafts")).one()
            assert draft_row[0] == draft_fp
            assert conn.scalar(text("select version_num from alembic_version")) == "006"
    finally:
        engine.dispose()


def test_revise_existing_chapter_outline(api, monkeypatch):
    prompts = []

    async def fake(self, prompt, structured):
        prompts.append(str(prompt))
        yield json.dumps(
            {
                "changes": [
                    {
                        "action": "revise",
                        "chapter": 1,
                        "title": "第一章 夜航",
                        "reason": "调整抵达时间",
                        "content": "修改后的章纲：夜晚抵达港口。",
                    }
                ]
            },
            ensure_ascii=False,
        ), {}

    monkeypatch.setattr(Provider, "stream", fake)
    book, root, ch = setup(api)
    pid = ch["project_id"]
    ok(
        api.patch(
            "entries/" + ch["id"],
            json={"rev": 1, "content": "原始章纲：傍晚抵达港口", "body": "已有正文"},
        )
    )
    before_count = len(ok(api.get(book))["entries"])
    preview = ok(
        api.post(
            "generations/preview",
            json={
                "project_id": pid,
                "kind": "revise",
                "target": ch["id"],
                "instruction": "把抵达时间改成夜晚",
            },
        )
    )
    assert "原始章纲：傍晚抵达港口" in preview["prompt"]
    assert "已有正文" in preview["prompt"]
    assert "把抵达时间改成夜晚" in preview["prompt"]
    assert api.post(
        "generations/preview",
        json={
            "project_id": pid,
            "kind": "revise",
            "target": ch["id"],
            "chunks": [0],
        },
    ).status_code == 422
    assert api.post(
        "generations/preview",
        json={"project_id": pid, "kind": "revise", "target": root["id"]},
    ).status_code == 422
    ok(
        api.post(
            "generations",
            json={
                "project_id": pid,
                "kind": "revise",
                "target": ch["id"],
                "instruction": "把抵达时间改成夜晚",
            },
        )
    )
    data = wait(api, book)
    draft = data["drafts"][-1]
    assert draft["kind"] == "revise" and draft["target"] == ch["id"]
    assert "把抵达时间改成夜晚" in prompts[-1]
    accepted = ok(
        api.post("drafts/" + draft["id"] + "/accept", json={"mode": "replace"})
    )
    assert accepted["id"] == ch["id"]
    assert accepted["title"] == "第一章 夜航"
    assert accepted["content"] == "修改后的章纲：夜晚抵达港口。"
    assert accepted["body"] == "已有正文"
    assert len(ok(api.get(book))["entries"]) == before_count


def test_conflict_review_metadata_and_resolve(api, monkeypatch):
    async def fake(self, prompt, structured):
        text = str(prompt)
        if "提取章节摘要" in text:
            yield json.dumps(
                {"summary": "摘要", "characters": [], "timeline": [], "clues": []}
            ), {}
        elif "对照" in text:
            yield json.dumps(
                {
                    "issues": [
                        {
                            "severity": "major",
                            "evidence": "时间矛盾",
                            "suggestion": "改成夜晚",
                        }
                    ]
                }
            ), {}
        else:
            yield "正文", {}

    monkeypatch.setattr(Provider, "stream", fake)
    book, _root, ch = setup(api)
    ok(
        api.post(
            "generations",
            json={
                "project_id": ch["project_id"],
                "target": ch["id"],
                "kind": "review",
            },
        )
    )
    data = wait(api, book)
    task = data["tasks"][0]
    review = data["memory"][0]
    assert task["status"] == "conflict"
    assert task["conflict_review"] == review["id"]
    resolved = ok(api.post(f"tasks/{task['id']}/actions?action=resolve"))
    assert resolved["status"] == "done"
    assert resolved["conflict_review"] == ""


def test_timeline_ledger_flows_into_next_chapter_prompt(api, monkeypatch):
    prompts = []

    async def fake(self, prompt, structured):
        text = str(prompt)
        prompts.append(text)
        if "提取章节摘要" in text:
            time = (
                "第二日傍晚"
                if "待分析正文：第二章正文" in text
                else "第一日清晨"
            )
            yield json.dumps(
                {
                    "summary": "摘要",
                    "characters": [],
                    "timeline": [time],
                    "clues": [],
                    "events": [
                        {
                            "order": 1,
                            "time": time,
                            "location": "港口",
                            "characters": ["林深"],
                            "event": "抵达港口",
                            "evidence": "正文",
                        }
                    ],
                }
            ), {}
        elif "对照" in text:
            yield json.dumps({"issues": []}), {}
        elif "依据章纲" in text:
            yield "第二章正文", {}
        else:
            yield "其他", {}

    monkeypatch.setattr(Provider, "stream", fake)
    book, root, ch = setup(api)
    pid = ch["project_id"]
    ok(api.patch("entries/" + ch["id"], json={"rev": 1, "body": "第一章正文"}))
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
            json={"project_id": pid, "kind": "review", "target": ch["id"]},
        )
    )
    data = wait(api, book)
    assert data["tasks"][-1]["status"] == "done"
    ledger = ok(api.get(book + "/timeline"))["chapters"]
    first = next(c for c in ledger if c["chapter_id"] == ch["id"])
    assert first["status"] == "confirmed"
    assert first["events"][0]["time"] == "第一日清晨"
    assert first["events"][0]["characters"] == ["林深"]

    preview = ok(
        api.post(
            "generations/preview",
            json={"project_id": pid, "kind": "write", "target": ch2["id"]},
        )
    )["prompt"]
    assert "时间线账本" in preview
    assert "第一日清晨" in preview
    assert "抵达港口" in preview

    ok(
        api.post(
            "generations",
            json={"project_id": pid, "kind": "write", "target": ch2["id"]},
        )
    )
    written = wait(api, book)
    draft = next(d for d in written["drafts"] if d["kind"] == "write")
    ledger = ok(api.get(book + "/timeline"))["chapters"]
    second = next(c for c in ledger if c["chapter_id"] == ch2["id"])
    assert second["status"] == "pending"
    assert second["events"][0]["time"] == "第二日傍晚"
    ok(api.post("drafts/" + draft["id"] + "/accept", json={}))
    ledger = ok(api.get(book + "/timeline"))["chapters"]
    second = next(c for c in ledger if c["chapter_id"] == ch2["id"])
    assert second["status"] == "confirmed"

    # Manual ledger correction is used by subsequent prompts.
    ok(
        api.put(
            book + "/timeline/" + ch2["id"],
            json={
                "events": [
                    {
                        "order": 1,
                        "time": "第三日夜晚",
                        "event": "修正后的事件",
                        "location": "灯塔",
                    }
                ]
            },
        )
    )
    preview2 = ok(
        api.post(
            "generations/preview",
            json={"project_id": pid, "kind": "revise", "target": ch2["id"]},
        )
    )["prompt"]
    assert "第三日夜晚" in preview2 and "修正后的事件" in preview2
    # Editing the chapter body marks its ledger record stale.
    current = ok(api.get("chapters/" + ch2["id"]))
    ok(
        api.patch(
            "entries/" + ch2["id"],
            json={"rev": current["rev"], "body": "修改后的第二章"},
        )
    )
    ledger = ok(api.get(book + "/timeline"))["chapters"]
    second = next(c for c in ledger if c["chapter_id"] == ch2["id"])
    assert second["status"] == "" and second["events"] == []


def test_batch_plans_timeline_before_writing(api, monkeypatch):
    prompts = []

    async def fake(self, prompt, structured):
        text = str(prompt)
        prompts.append(text)
        if "批量写作前规划时间线" in text:
            yield json.dumps(
                {
                    "chapters": [
                        {
                            "title": "第一章",
                            "events": [
                                {
                                    "order": 1,
                                    "time": "第一日清晨",
                                    "event": "事件一",
                                }
                            ],
                        },
                        {
                            "title": "第二章",
                            "events": [
                                {
                                    "order": 1,
                                    "time": "第一日傍晚",
                                    "event": "事件二",
                                }
                            ],
                        },
                    ]
                }
            ), {}
        elif "本章预定时间线（写作时必须遵循" in text:
            yield ("第一章正文" if "第一章章纲" in text else "第二章正文"), {}
        elif "提取章节摘要" in text:
            second = "待分析正文：第二章正文" in text
            time = "第一日傍晚" if second else "第一日清晨"
            event = "事件二" if second else "事件一"
            yield json.dumps(
                {
                    "summary": "摘要",
                    "characters": [],
                    "timeline": [time],
                    "clues": [],
                    "events": [
                        {"order": 1, "time": time, "event": event, "confidence": "explicit"}
                    ],
                }
            ), {}
        elif "对照" in text:
            yield json.dumps({"issues": []}), {}
        else:
            yield "其他", {}

    monkeypatch.setattr(Provider, "stream", fake)
    book, root, ch = setup(api)
    pid = ch["project_id"]
    ok(api.patch("entries/" + ch["id"], json={"rev": 1, "content": "第一章章纲"}))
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
    preview = ok(
        api.post(
            "generations/preview",
            json={
                "project_id": pid,
                "kind": "write",
                "target": ch["id"],
                "batch": [ch["id"], ch2["id"]],
            },
        )
    )
    assert "批量写作前规划时间线" in preview["prompt"]
    assert "第一章章纲" in preview["prompt"] and "第二章章纲" in preview["prompt"]
    task = ok(
        api.post(
            "generations",
            json={
                "project_id": pid,
                "kind": "write",
                "target": ch["id"],
                "batch": [ch["id"], ch2["id"]],
            },
        )
    )
    data = wait(api, book)
    assert data["tasks"][-1]["status"] == "done", data["tasks"][-1]
    steps = ok(api.get(f"tasks/{task['id']}/steps"))
    assert steps[0]["kind"] == "timeline" and steps[0]["stage"] == "plan"
    assert task["id"] == data["tasks"][-1]["id"]
    plan = data["tasks"][-1]["timeline_plan"]
    assert plan[ch["id"]][0]["event"] == "事件一"
    assert plan[ch2["id"]][0]["event"] == "事件二"
    write_prompts = [
        p for p in prompts if "本章预定时间线（写作时必须遵循" in p
    ]
    assert len(write_prompts) == 2
    first_write = next(p for p in write_prompts if "第一章章纲" in p)
    second_write = next(p for p in write_prompts if "第二章章纲" in p)
    assert "本章预定时间线" in first_write and "事件一" in first_write
    assert "本章预定时间线" in second_write and "事件二" in second_write
    assert "事件一" in second_write  # previous chapter pending timeline is in the ledger
    ledger = ok(api.get(book + "/timeline"))["chapters"]
    first = next(c for c in ledger if c["chapter_id"] == ch["id"])
    second = next(c for c in ledger if c["chapter_id"] == ch2["id"])
    assert first["status"] == "pending" and second["status"] == "pending"
    drafts = sorted(
        [d for d in data["drafts"] if d["kind"] == "write"],
        key=lambda d: d["created"],
    )
    for draft in drafts:
        ok(api.post("drafts/" + draft["id"] + "/accept", json={}))
    ledger = ok(api.get(book + "/timeline"))["chapters"]
    assert all(c["status"] == "confirmed" for c in ledger)


def test_batch_revise_outlines_ai_selects_chapters(api, monkeypatch):
    prompts = []

    async def fake(self, prompt, structured):
        text = str(prompt)
        prompts.append(text)
        if "批量修改章节" in text:
            if "无需修改" in text:
                yield json.dumps({"changes": []}), {}
            else:
                yield json.dumps(
                    {
                        "changes": [
                            {
                                "chapter": 1,
                                "title": "第一章",
                                "reason": "时间线与第二章冲突",
                                "content": "第一章修改后章纲",
                            },
                            {
                                "chapter": 3,
                                "title": "第三章",
                                "reason": "统一夜晚时间",
                                "content": "第三章修改后章纲",
                            },
                            {
                                "chapter": 9,
                                "title": "不存在",
                                "reason": "无效序号",
                                "content": "应被忽略",
                            },
                        ]
                    },
                    ensure_ascii=False,
                ), {}
        else:
            yield "其他", {}

    monkeypatch.setattr(Provider, "stream", fake)
    book, root, ch = setup(api)
    pid = ch["project_id"]
    ok(api.patch("entries/" + ch["id"], json={"rev": 1, "content": "第一章原章纲"}))
    ch2 = ok(
        api.post(
            book + "/outline",
            json={
                "kind": "chapter",
                "title": "第二章",
                "parent": root["id"],
                "content": "第二章原章纲",
            },
        )
    )
    ch3 = ok(
        api.post(
            book + "/outline",
            json={
                "kind": "chapter",
                "title": "第三章",
                "parent": root["id"],
                "content": "第三章原章纲",
            },
        )
    )
    preview = ok(
        api.post(
            "generations/preview",
            json={
                "project_id": pid,
                "kind": "revise_batch",
                "target": root["id"],
                "instruction": "统一夜晚时间线",
            },
        )
    )
    assert "批量修改章节" in preview["prompt"]
    assert "第一章原章纲" in preview["prompt"]
    assert "第二章原章纲" in preview["prompt"]
    assert "第三章原章纲" in preview["prompt"]
    assert "统一夜晚时间线" in preview["prompt"]
    assert "第1章" in preview["prompt"]
    ok(
        api.post(
            "generations",
            json={
                "project_id": pid,
                "kind": "revise_batch",
                "target": root["id"],
                "instruction": "统一夜晚时间线",
            },
        )
    )
    data = wait(api, book)
    assert data["tasks"][-1]["status"] == "done", data["tasks"][-1]
    assert data["tasks"][-1]["revise_count"] == 2
    drafts = [d for d in data["drafts"] if d["kind"] == "revise"]
    assert len(drafts) == 2
    by_target = {d["target"]: d for d in drafts}
    assert set(by_target) == {ch["id"], ch3["id"]}
    assert by_target[ch["id"]]["meta"]["reason"] == "时间线与第二章冲突"
    assert by_target[ch3["id"]]["content"] == "第三章修改后章纲"
    assert ch2["id"] not in by_target
    # Accepting one revised outline from the batch must not stale the others.
    saved1 = ok(
        api.post(
            "drafts/" + by_target[ch["id"]]["id"] + "/accept",
            json={"mode": "replace", "text": "第一章修改后章纲"},
        )
    )
    assert saved1["content"] == "第一章修改后章纲"
    assert ok(api.get("drafts/" + by_target[ch3["id"]]["id"]))["stale"] is False
    saved3 = ok(
        api.post(
            "drafts/" + by_target[ch3["id"]]["id"] + "/accept",
            json={"mode": "replace", "text": "第三章修改后章纲"},
        )
    )
    assert saved3["content"] == "第三章修改后章纲"
    assert ok(api.get("chapters/" + ch2["id"]))["content"] == "第二章原章纲"
    # AI may decide no chapter needs changes.
    ok(
        api.post(
            "generations",
            json={
                "project_id": pid,
                "kind": "revise_batch",
                "target": root["id"],
                "instruction": "无需修改",
            },
        )
    )
    data2 = wait(api, book)
    assert data2["tasks"][-1]["status"] == "done"
    assert data2["tasks"][-1]["revise_count"] == 0
    assert len([d for d in data2["drafts"] if d["kind"] == "revise"]) == 2


def test_token_estimation_and_lenient_json():
    from app.context import estimate_tokens
    from app.jsonutil import extract_json

    chinese = "汉" * 100
    assert 90 <= estimate_tokens(chinese) <= 120
    assert estimate_tokens(chinese) < len(chinese.encode()) // 2
    english = "a" * 100
    assert 25 <= estimate_tokens(english) <= 45
    assert estimate_tokens(english) < len(english.encode()) // 2
    assert extract_json('```json\n{"a": 1,}\n```') == {"a": 1}
    assert extract_json('前缀 {"items":[{"x":1},],} 后缀') == {
        "items": [{"x": 1}]
    }
    assert extract_json("not json") is None


def test_fenced_structured_json_avoids_retry(api, monkeypatch):
    calls = 0

    async def fake(self, prompt, structured):
        nonlocal calls
        calls += 1
        yield '```json\n{"items":[{"title":"背景","content":"内容"},],}\n```', {}

    monkeypatch.setattr(Provider, "stream", fake)
    book, root, _ch = setup(api)
    ok(
        api.post(
            "generations",
            json={
                "project_id": root["project_id"],
                "kind": "story",
                "target": root["id"],
            },
        )
    )
    data = wait(api, book)
    assert data["tasks"][-1]["status"] == "done"
    assert data["drafts"][-1]["content"] == "内容"
    assert calls == 1


def test_shared_http_client_is_reused(api, monkeypatch):
    import httpx
    from app import providers

    async def upstream(self, request):
        return httpx.Response(
            200,
            text='data: {"choices":[{"delta":{"content":"OK"},"finish_reason":"stop"}]}\n\ndata: [DONE]\n\n',
        )

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", upstream)
    profile = ok(
        api.post(
            "llm/profiles",
            json={
                "name": "pool",
                "protocol": "compatible",
                "model": "demo",
                "base_url": "http://localhost/v1",
            },
        )
    )
    path = "llm/profiles/" + profile["id"] + "/test"
    assert ok(api.post(path)) == {"ok": True}
    first = providers._http_client
    assert first is not None
    assert ok(api.post(path)) == {"ok": True}
    assert providers._http_client is first


def test_review_carries_lore_and_research_materials(api, monkeypatch):
    prompts = []

    async def fake(self, prompt, structured):
        text = str(prompt)
        prompts.append(text)
        if "提取章节摘要" in text:
            yield json.dumps(
                {"summary": "摘要", "characters": [], "timeline": [], "clues": []}
            ), {}
        elif "对照" in text:
            yield json.dumps({"issues": []}), {}
        else:
            yield "其他", {}

    monkeypatch.setattr(Provider, "stream", fake)
    book, _root, ch = setup(api)
    pid = ch["project_id"]
    rule = ok(
        api.post(
            book + "/world",
            json={
                "kind": "rule",
                "title": "世界规则",
                "content": "灯塔的光只能在雾夜被看见",
            },
        )
    )
    research = ok(
        api.post(
            book + "/world",
            json={
                "kind": "term",
                "title": "宋代科举",
                "content": "解试、省试、殿试三级考试",
                "meta": {
                    "research": True,
                    "sources": [
                        {"title": "科举考据", "url": "https://example.com/keju"}
                    ],
                },
            },
        )
    )
    ok(
        api.patch("entries/" + ch["id"], json={"rev": 1, "body": "正文内容"})
    )
    ok(
        api.post(
            "generations",
            json={"project_id": pid, "kind": "review", "target": ch["id"]},
        )
    )
    wait(api, book)
    auto = next(p for p in prompts if "对照" in p)
    assert "审校依据资料" in auto
    assert "判断情节、人物行为与设定" in auto
    assert "灯塔的光只能在雾夜被看见" in auto
    assert "解试、省试、殿试三级考试" in auto
    assert "https://example.com/keju" in auto
    assert "判断依据" in auto
    prompts.clear()
    ok(
        api.post(
            "generations",
            json={
                "project_id": pid,
                "kind": "review",
                "target": ch["id"],
                "materials": [rule["id"]],
            },
        )
    )
    wait(api, book)
    selected = next(p for p in prompts if "对照" in p)
    assert "本次指定携带的审校依据资料" in selected
    assert "世界规则：灯塔的光只能在雾夜被看见" in selected
    # Selected materials are the focus; other research source links are not
    # injected into the focus block.
    assert "联网来源：" not in selected
    assert api.post(
        "generations/preview",
        json={
            "project_id": pid,
            "kind": "review",
            "target": ch["id"],
            "materials": ["missing"],
        },
    ).status_code == 422
    assert research["id"]


def test_progressive_timeline_ledger_compression():
    from app.context import estimate_tokens
    from app.timeline import render_ledger_blocks

    blocks = [
        (
            f"第{i}章",
            [
                {
                    "order": j,
                    "time": f"第{i}日{j}时",
                    "location": "港口",
                    "characters": ["林深"],
                    "event": f"事件{i}-{j}",
                    "evidence": "原文依据" + "长" * 20,
                    "confidence": "explicit",
                }
                for j in range(1, 5)
            ],
        )
        for i in range(1, 9)
    ]
    full = render_ledger_blocks(blocks)
    assert "【第1章】" in full and "事件1-1" in full
    assert "依据：" in full and "依据：" in render_ledger_blocks(blocks, max_tokens=99999)
    tight = render_ledger_blocks(blocks, max_tokens=260)
    assert estimate_tokens(tight) <= 260
    assert "【第8章】" in tight and "事件8-4" in tight
    assert "依据：" not in tight
    assert len(tight) < len(full)
    # A moderate budget keeps recent chapters full while compressing old ones.
    moderate_budget = max(260, estimate_tokens(full) // 2)
    moderate = render_ledger_blocks(blocks, max_tokens=moderate_budget)
    assert estimate_tokens(moderate) <= moderate_budget
    assert "【第8章】" in moderate
    assert "事件8-4" in moderate
    assert "（已压缩" in moderate


def test_handoff_and_layered_history_context(api, monkeypatch):
    prompts = []

    async def fake(self, prompt, structured):
        text = str(prompt)
        prompts.append(text)
        if "提取章节摘要" in text:
            import re

            match = re.search(r"待分析正文：正文(\d+)", text)
            index = match[1] if match else "1"
            yield json.dumps(
                {
                    "summary": "摘要" + index,
                    "characters": ["人物状态" + index],
                    "timeline": ["第一日"],
                    "clues": ["线索" + index],
                    "events": [],
                    "handoff": {
                        "end_time": "第一日夜晚",
                        "end_location": "港口" + index,
                        "present_characters": ["林深"],
                        "open_threads": ["未解之谜" + index],
                        "next_hint": "下一章入口" + index,
                    },
                },
                ensure_ascii=False,
            ), {}
        elif "对照" in text:
            yield json.dumps({"issues": []}), {}
        else:
            yield "其他", {}

    monkeypatch.setattr(Provider, "stream", fake)
    book, root, ch1 = setup(api)
    pid = ch1["project_id"]
    chapters = [ch1]
    for n in range(2, 7):
        chapters.append(
            ok(
                api.post(
                    book + "/outline",
                    json={
                        "kind": "chapter",
                        "title": f"第{n}章",
                        "parent": root["id"],
                        "content": f"第{n}章章纲",
                    },
                )
            )
        )
    for index, chapter in enumerate(chapters[:5], 1):
        current = ok(api.get("chapters/" + chapter["id"]))
        ok(
            api.patch(
                "entries/" + chapter["id"],
                json={"rev": current["rev"], "body": f"正文{index}"},
            )
        )
        ok(
            api.post(
                "generations",
                json={
                    "project_id": pid,
                    "kind": "review",
                    "target": chapter["id"],
                },
            )
        )
        data = wait(api, book)
        review = next(
            m
            for m in reversed(data["memory"])
            if m["target"] == chapter["id"] and m["status"] == "pending"
        )
        ok(api.post("memory-changes/" + review["id"] + "/confirm"))
    preview = ok(
        api.post(
            "generations/preview",
            json={
                "project_id": pid,
                "kind": "write",
                "target": chapters[5]["id"],
            },
        )
    )["prompt"]
    assert "上一章交接" in preview
    assert "下一章入口：下一章入口5" in preview
    assert "未结线索：未解之谜5" in preview
    assert "地点：港口5" in preview
    assert "在场人物：林深" in preview
    # Older chapters are compacted to frozen summary + clues; recent chapters
    # keep richer character state details.
    assert "摘要1" in preview and "线索1" in preview
    assert "人物状态1" not in preview
    assert "摘要2" in preview and "人物状态2" not in preview
    assert "人物状态5" in preview and "线索5" in preview
    assert "人物状态4" in preview


def test_bootstrap_ai_state_and_lifecycle(api, monkeypatch):
    book, root, ch = setup(api)
    pid = ch["project_id"]
    ok(api.patch("chapters/" + ch["id"], json={"rev": 1, "body": "一二三四"}))
    boot = ok(api.get(book + "/bootstrap"))
    entry = next(e for e in boot["entries"] if e["id"] == ch["id"])
    assert entry["body"] == "" and entry["rich"] == {}
    assert entry["word_count"] == 4
    full = ok(api.get("entries/" + ch["id"]))
    assert full["body"] == "一二三四" and full["rich"]["type"] == "doc"
    state = ok(api.get(book + "/ai-state"))
    assert "usage" not in state and "usage_summary" in state
    assert "entries" not in state

    # Soft delete / trash / restore
    ok(api.delete("entries/" + ch["id"]))
    assert api.get("chapters/" + ch["id"]).status_code == 404
    trash = ok(api.get(book + "/trash"))
    assert any(item["id"] == ch["id"] for item in trash)
    ok(api.post("entries/" + ch["id"] + "/restore"))
    assert ok(api.get("chapters/" + ch["id"]))["body"] == "一二三四"
    assert api.delete("entries/" + root["id"]).status_code == 422

    # Draft discard / restore
    async def fake(self, prompt, structured):
        yield "候选正文", {}

    monkeypatch.setattr(Provider, "stream", fake)
    ok(
        api.post(
            "generations",
            json={
                "project_id": pid,
                "target": ch["id"],
                "kind": "continue",
            },
        )
    )
    data = wait(api, book)
    draft = data["drafts"][0]
    ok(api.post("drafts/" + draft["id"] + "/accept", json={"mode": "discard"}))
    state = ok(api.get(book + "/ai-state"))
    assert not any(d["status"] == "pending" for d in state["drafts"])
    ok(api.post("drafts/" + draft["id"] + "/restore"))
    assert ok(api.get("drafts/" + draft["id"]))["status"] == "pending"

    # Task archive and usage cleanup
    task_id = data["tasks"][0]["id"]
    archived = ok(api.post(f"tasks/{task_id}/archive?archived=true"))
    assert archived["archived"] is True
    usage = ok(api.get(f"tasks/{task_id}/usage"))
    assert len(usage) == 1
    ok(api.delete(book + "/usage"))
    assert ok(api.get(f"tasks/{task_id}/usage")) == []

    # Referenced service cannot be deleted; unreferenced service can.
    profile = ok(api.get("llm/profiles"))[-1]
    assert api.delete("llm/profiles/" + profile["id"]).status_code == 409
    ok(api.patch("projects/" + pid, json={"title": "清晨2", "info": {}, "rev": 1}))
    ok(api.delete("llm/profiles/" + profile["id"]))
    assert api.get("llm/profiles").status_code == 200
    # Document delete respects entry references.
    doc = ok(
        api.post(
            "documents/import",
            data={"project_id": pid},
            files={"file": ("a.txt", "原稿正文".encode())},
        )
    )
    ok(api.delete("documents/" + doc["id"]))
    assert api.get("documents/" + doc["id"]).status_code == 404
    # Deleting the project removes owned data.
    ok(api.delete("projects/" + pid))
    assert api.get("projects/" + pid).status_code == 404
