import json
import time
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from app.agent.prompts import CORE_SYSTEM_PROMPT
from app.agent.tools import DEFAULT_REGISTRY
from app.agent.types import ToolContext
from app.db import Document, Entry, Session, refresh_derived, write
from app.providers import Provider
from app.short import (
    MAX_EVENTS,
    check_run,
    get_events,
    is_short,
    next_index,
    normalize_events,
    render_event_line,
    split_segments,
)


def ok(response):
    assert response.is_success, response.text
    return response.json()


def make_short(api, title="短篇示例"):
    book = ok(api.post("projects", json={"title": title, "info": {"mode": "short"}}))
    workspace = ok(api.get(f"projects/{book['id']}"))
    entries = workspace["entries"]
    story = next(item for item in entries if item["kind"] == "story")
    chapter = next(item for item in entries if item["kind"] == "chapter")
    return book, story, chapter, workspace


def seed_chapter_events(api, chapter_id, events):
    async def run():
        async with write() as db:
            chapter = await db.get(Entry, chapter_id)
            chapter.meta = {"events": events}
            chapter.content = render_event_line(events)
            chapter.rev += 1
            refresh_derived(chapter)
            return chapter.rev

    return api.portal.call(run)


def test_create_short_project_and_mode_rules(api):
    book, story, chapter, workspace = make_short(api, "雨夜")
    assert book["info"]["mode"] == "short"
    assert story["kind"] == "story"
    assert chapter["kind"] == "chapter"
    assert chapter["title"] == "雨夜"
    assert chapter["meta"] == {"events": []}
    assert chapter["content"] == ""
    assert [item["kind"] for item in workspace["entries"]].count("chapter") == 1

    assert api.post(
        "projects", json={"title": "坏模式", "info": {"mode": "movie"}}
    ).status_code == 422

    current = workspace["book"]
    rejected = api.patch(
        f"projects/{book['id']}",
        json={"title": "雨夜", "info": {"mode": "novel"}, "rev": current["rev"]},
    )
    assert rejected.status_code == 422
    assert "创建后不能切换小说模式" in rejected.text
    updated = ok(
        api.patch(
            f"projects/{book['id']}",
            json={
                "title": "雨夜改",
                "info": {"mode": "short", "genre": "悬疑"},
                "rev": current["rev"],
            },
        )
    )
    assert updated["info"]["mode"] == "short"

    novel = ok(api.post("projects", json={"title": "长篇"}))
    novel_workspace = ok(api.get(f"projects/{novel['id']}"))
    novel_chapter = next(
        item
        for item in novel_workspace["entries"]
        if item["kind"] == "chapter"
    )
    assert novel_chapter["title"] == "第一章"
    assert api.patch(
        f"projects/{novel['id']}",
        json={
            "title": "长篇",
            "info": {"mode": "short"},
            "rev": novel_workspace["book"]["rev"],
        },
    ).status_code == 422


def test_short_structure_limits_and_novel_unchanged(api):
    book, story, chapter, _ = make_short(api)
    pid = book["id"]
    cid = chapter["id"]
    for kind in ("chapter", "volume", "branch", "scene"):
        rejected = api.post(
            f"projects/{pid}/outline",
            json={"kind": kind, "title": "非法", "parent": story["id"]},
        )
        assert rejected.status_code == 422
        assert "短篇模式全篇只有一章" in rejected.text

    for path, payload in (
        (
            f"projects/{pid}/chapters/{cid}/branches",
            {"title": "支线", "chapter_title": "支线章"},
        ),
        (
            f"projects/{pid}/branches",
            {"fork_chapter_id": cid, "title": "支线", "chapter_title": "支线章"},
        ),
    ):
        rejected = api.post(path, json=payload)
        assert rejected.status_code == 422
        assert "短篇模式全篇只有一章" in rejected.text

    assert api.delete(f"entries/{cid}").status_code == 422
    rejected = api.patch(
        f"chapters/{cid}",
        json={"rev": chapter["rev"], "content": "直接写的章纲"},
    )
    assert rejected.status_code == 422
    assert "短篇的章纲由事件线生成" in rejected.text
    body_edit = ok(
        api.patch(
            f"chapters/{cid}",
            json={"rev": chapter["rev"], "body": "短篇正文第一段"},
        )
    )
    assert body_edit["body"] == "短篇正文第一段"

    novel = ok(api.post("projects", json={"title": "长篇"}))
    pid2 = novel["id"]
    entries = ok(api.get(f"projects/{pid2}/bootstrap"))["entries"]
    root = next(item for item in entries if item["kind"] == "story")
    first = next(item for item in entries if item["kind"] == "chapter")
    content_edit = ok(
        api.patch(
            f"chapters/{first['id']}",
            json={"rev": first["rev"], "content": "普通章纲"},
        )
    )
    assert content_edit["content"] == "普通章纲"
    second = ok(
        api.post(
            f"projects/{pid2}/outline",
            json={
                "kind": "chapter",
                "title": "第二章",
                "parent": root["id"],
                "content": "第二章纲",
            },
        )
    )
    branch = ok(
        api.post(
            f"projects/{pid2}/chapters/{first['id']}/branches",
            json={"title": "分支", "chapter_title": "分支章"},
        )
    )
    assert branch["branch_id"]
    ok(api.delete(f"entries/{second['id']}"))


def test_document_import_and_merge_rejected_for_short(api):
    book, _, _, _ = make_short(api)
    pid = book["id"]
    rejected = api.post(
        "documents/import",
        data={"project_id": pid},
        files={"file": ("book.txt", "第一章\n内容".encode())},
    )
    assert rejected.status_code == 422

    async def add_document():
        async with write() as db:
            doc = Document(
                project_id=pid,
                name="book.txt",
                chunks=[{"title": "第一章", "chapter": 0, "offset": 0, "text": "内容"}],
                original="内容".encode(),
            )
            db.add(doc)
            await db.flush()
            return doc.id

    doc_id = api.portal.call(add_document)
    rejected = api.post(f"documents/{doc_id}/preserve")
    assert rejected.status_code == 422
    assert "短篇模式不支持合并文档" in rejected.text


def test_short_state_and_put_events(api):
    book, _, chapter, _ = make_short(api)
    pid = book["id"]
    cid = chapter["id"]
    state = ok(api.get(f"projects/{pid}/short/state"))
    assert state == {
        "chapter_id": cid,
        "rev": chapter["rev"],
        "events": [],
        "next_index": 0,
        "written": 0,
        "total": 0,
        "words": 0,
    }

    novel = ok(api.post("projects", json={"title": "长篇"}))
    assert api.get(f"projects/{novel['id']}/short/state").status_code == 422
    assert api.put(
        f"projects/{novel['id']}/short/events",
        json={"rev": 1, "events": [{"title": "甲"}]},
    ).status_code == 422

    submitted = [
        {
            "title": " 开端 ",
            "summary": " 主角登场 ",
            "time": " 清晨 ",
            "location": " 小镇 ",
            "characters": [" 甲 ", "乙", " "],
            "beat": " 建置 ",
            "target_words": 300,
            "status": "written",
            "paragraph_ids": ["forged"],
        },
        {"title": "转折", "summary": "冲突升级", "target_words": 500},
    ]
    saved = ok(
        api.put(
            f"projects/{pid}/short/events",
            json={"rev": state["rev"], "events": submitted},
        )
    )
    assert saved["rev"] == state["rev"] + 1
    assert saved["total"] == 2
    assert saved["next_index"] == 0
    assert saved["written"] == 0
    assert saved["words"] == 0
    first, second = saved["events"]
    assert len(first["id"]) == 8
    int(first["id"], 16)
    assert first["id"] != second["id"]
    assert first["title"] == "开端"
    assert first["summary"] == "主角登场"
    assert first["time"] == "清晨"
    assert first["location"] == "小镇"
    assert first["characters"] == ["甲", "乙"]
    assert first["beat"] == "建置"
    assert first["target_words"] == 300
    assert first["status"] == "planned"
    assert first["paragraph_ids"] == []
    assert second["status"] == "planned"
    assert second["paragraph_ids"] == []
    chapter_view = ok(api.get(f"chapters/{cid}"))
    assert chapter_view["content"] == render_event_line(saved["events"])
    assert ok(api.get(f"chapters/{cid}/versions"))

    conflict = api.put(
        f"projects/{pid}/short/events",
        json={"rev": state["rev"], "events": submitted},
    )
    assert conflict.status_code == 409

    reordered = ok(
        api.put(
            f"projects/{pid}/short/events",
            json={
                "rev": saved["rev"],
                "events": [
                    {
                        "id": second["id"],
                        "title": "转折二",
                        "summary": "冲突再升级",
                        "target_words": 500,
                    },
                    {
                        "id": first["id"],
                        "title": first["title"],
                        "summary": first["summary"],
                        "time": first["time"],
                        "location": first["location"],
                        "characters": first["characters"],
                        "beat": first["beat"],
                        "target_words": first["target_words"],
                    },
                    {"title": "收束", "summary": "结局"},
                ],
            },
        )
    )
    assert [event["title"] for event in reordered["events"]] == [
        "转折二",
        "开端",
        "收束",
    ]
    assert reordered["events"][0]["id"] == second["id"]
    assert reordered["events"][1]["id"] == first["id"]
    assert len(reordered["events"][2]["id"]) == 8
    assert ok(api.get(f"chapters/{cid}"))["content"] == render_event_line(
        reordered["events"]
    )

    rev = reordered["rev"]
    for bad_events in (
        [],
        [{"title": "长" * 81, "summary": "x"}],
        [{"title": "标题", "summary": "长" * 1001}],
        [{"title": f"事件{i}", "summary": ""} for i in range(MAX_EVENTS + 1)],
        [{"title": "  ", "summary": "x"}],
    ):
        rejected = api.put(
            f"projects/{pid}/short/events",
            json={"rev": rev, "events": bad_events},
        )
        assert rejected.status_code == 422
        assert rejected.text != ""


def test_put_events_written_prefix_rules(api):
    book, _, chapter, _ = make_short(api)
    pid = book["id"]
    cid = chapter["id"]
    written_one = {
        "id": "11111111",
        "title": "已写一",
        "summary": "前情",
        "time": "夜",
        "location": "城",
        "characters": ["甲"],
        "beat": "起",
        "target_words": 100,
        "status": "written",
        "paragraph_ids": ["p_one"],
    }
    written_two = {
        "id": "22222222",
        "title": "已写二",
        "summary": "承接",
        "time": "次日",
        "location": "城",
        "characters": ["甲", "乙"],
        "beat": "转",
        "target_words": 200,
        "status": "written",
        "paragraph_ids": ["p_two"],
    }
    seed_chapter_events(api, cid, [written_one, written_two])
    state = ok(api.get(f"projects/{pid}/short/state"))
    assert state["next_index"] == 2
    assert state["written"] == 2
    assert state["total"] == 2
    rev = state["rev"]
    new_event = {"title": "新事件", "summary": "后续"}

    for bad in (
        [new_event],
        [written_two, written_one],
        [new_event, written_one, written_two],
        [new_event, written_two],
    ):
        rejected = api.put(
            f"projects/{pid}/short/events",
            json={"rev": rev, "events": bad},
        )
        assert rejected.status_code == 422
        assert "已写事件不能删除或后移" in rejected.text

    edited = ok(
        api.put(
            f"projects/{pid}/short/events",
            json={
                "rev": rev,
                "events": [
                    {
                        **written_one,
                        "title": "已写一（改）",
                        "status": "planned",
                        "paragraph_ids": [],
                    },
                    {
                        **written_two,
                        "status": "planned",
                        "paragraph_ids": ["forged"],
                    },
                    new_event,
                ],
            },
        )
    )
    assert [event["status"] for event in edited["events"]] == [
        "stale",
        "written",
        "planned",
    ]
    assert edited["events"][0]["paragraph_ids"] == ["p_one"]
    assert edited["events"][1]["paragraph_ids"] == ["p_two"]
    assert edited["events"][2]["status"] == "planned"
    assert edited["written"] == 2
    assert edited["next_index"] == 2
    content = ok(api.get(f"chapters/{cid}"))["content"]
    assert content == render_event_line(edited["events"])
    assert "[需复核]" in content

    dropped_stale = api.put(
        f"projects/{pid}/short/events",
        json={
            "rev": edited["rev"],
            "events": [written_two, new_event],
        },
    )
    assert dropped_stale.status_code == 422
    assert "已写事件不能删除或后移" in dropped_stale.text


def test_is_short_and_get_events():
    assert is_short(SimpleNamespace(info={"mode": "short"}))
    assert not is_short(SimpleNamespace(info={"mode": "novel"}))
    assert not is_short(SimpleNamespace(info=None))
    assert not is_short(SimpleNamespace(info=["short"]))
    assert not is_short(SimpleNamespace())

    chapter = SimpleNamespace(
        meta={
            "events": [
                {
                    "id": "abcdef12",
                    "title": " 标题 ",
                    "summary": " 摘要 ",
                    "time": "晨",
                    "location": "镇",
                    "characters": ["甲"],
                    "beat": "起",
                    "target_words": 100,
                    "status": "written",
                    "paragraph_ids": ["p1"],
                }
            ]
        }
    )
    events = get_events(chapter)
    assert events[0]["id"] == "abcdef12"
    assert events[0]["title"] == "标题"
    assert events[0]["summary"] == "摘要"
    assert events[0]["status"] == "written"
    assert events[0]["paragraph_ids"] == ["p1"]
    assert get_events(SimpleNamespace(meta={"events": []})) == []
    assert get_events(SimpleNamespace(meta={})) == []


def test_normalize_events_fields_ids_and_inheritance():
    events = normalize_events(
        [
            {
                "title": " 开端 ",
                "summary": " 经过 ",
                "time": " 清晨 ",
                "location": " 小镇 ",
                "characters": [" 甲 ", "", "乙"],
                "beat": " 建置 ",
                "target_words": None,
                "status": "written",
                "paragraph_ids": ["forged"],
            },
            {"title": "发展", "summary": ""},
        ]
    )
    assert len(events) == 2
    assert events[0]["title"] == "开端"
    assert events[0]["summary"] == "经过"
    assert events[0]["time"] == "清晨"
    assert events[0]["location"] == "小镇"
    assert events[0]["characters"] == ["甲", "乙"]
    assert events[0]["beat"] == "建置"
    assert events[0]["target_words"] == 0
    assert events[0]["status"] == "planned"
    assert events[0]["paragraph_ids"] == []
    assert both_hex8(event["id"] for event in events)
    assert events[0]["id"] != events[1]["id"]

    previous = [
        {
            "id": "aaaaaaaa",
            "title": "已写",
            "summary": "内容",
            "time": "",
            "location": "",
            "characters": [],
            "beat": "",
            "target_words": 0,
            "status": "written",
            "paragraph_ids": ["p1", "p2"],
        },
        {
            "id": "bbbbbbbb",
            "title": "需复核",
            "summary": "旧",
            "time": "",
            "location": "",
            "characters": [],
            "beat": "",
            "target_words": 0,
            "status": "stale",
            "paragraph_ids": ["p3"],
        },
    ]
    kept = normalize_events(
        [
            {
                "id": "aaaaaaaa",
                "title": "已写",
                "summary": "内容",
                "status": "planned",
                "paragraph_ids": [],
            },
            {
                "id": "bbbbbbbb",
                "title": "需复核",
                "summary": "旧",
            },
            {"title": "新的", "summary": ""},
        ],
        previous,
    )
    assert [event["status"] for event in kept] == ["written", "stale", "planned"]
    assert kept[0]["paragraph_ids"] == ["p1", "p2"]
    assert kept[1]["paragraph_ids"] == ["p3"]
    assert kept[2]["id"] not in {"aaaaaaaa", "bbbbbbbb"}

    title_changed = normalize_events(
        [
            {**previous[0], "title": "改标题"},
            previous[1],
        ],
        previous,
    )
    assert title_changed[0]["status"] == "stale"
    summary_changed = normalize_events(
        [
            previous[0],
            {**previous[1], "summary": "新摘要"},
        ],
        previous,
    )
    assert summary_changed[1]["status"] == "stale"

    for bad in (
        [previous[1]],
        [previous[1], previous[0]],
        [{"title": "新", "summary": ""}, previous[0], previous[1]],
    ):
        with pytest.raises(HTTPException) as error:
            normalize_events(bad, previous)
        assert error.value.status_code == 422
        assert error.value.detail == "已写事件不能删除或后移"


def both_hex8(values):
    values = list(values)
    return all(
        len(value) == 8 and all(ch in "0123456789abcdef" for ch in value)
        for value in values
    )


def test_normalize_events_limits_and_shape():
    assert normalize_events([]) == []
    assert len(normalize_events([{"title": "长" * 80} for _ in range(MAX_EVENTS)])) == 80
    with pytest.raises(HTTPException) as error:
        normalize_events([{"title": f"e{i}"} for i in range(MAX_EVENTS + 1)])
    assert error.value.status_code == 422
    with pytest.raises(HTTPException) as error:
        normalize_events([{"title": "长" * 81}])
    assert error.value.status_code == 422
    assert "80" in error.value.detail
    accepted = normalize_events([{"title": "题", "summary": "摘" * 1000}])
    assert len(accepted[0]["summary"]) == 1000
    with pytest.raises(HTTPException) as error:
        normalize_events([{"title": "题", "summary": "摘" * 1001}])
    assert error.value.status_code == 422
    assert "1000" in error.value.detail
    for bad in (
        [{"title": "   "}],
        [{"title": "题", "target_words": -1}],
        ["不是对象"],
    ):
        with pytest.raises(HTTPException) as error:
            normalize_events(bad)
        assert error.value.status_code == 422
    with pytest.raises(HTTPException) as error:
        normalize_events("not a list")
    assert error.value.status_code == 422
    with pytest.raises(HTTPException) as error:
        normalize_events(
            [
                {"id": "aaaaaaaa", "title": "一"},
                {"id": "aaaaaaaa", "title": "二"},
            ],
            [
                {
                    "id": "aaaaaaaa",
                    "title": "一",
                    "summary": "",
                    "status": "planned",
                    "paragraph_ids": [],
                }
            ],
        )
    assert error.value.status_code == 422


def test_render_event_line():
    events = [
        {
            "title": "开端",
            "summary": "主角登场",
            "time": "清晨",
            "location": "小镇",
            "characters": ["甲", "乙"],
            "beat": "建置",
            "status": "written",
        },
        {
            "title": "转折",
            "summary": "",
            "time": "",
            "location": "",
            "characters": [],
            "beat": "冲突",
            "status": "planned",
        },
        {
            "title": "结局",
            "summary": "收束",
            "time": "",
            "location": "",
            "characters": [],
            "beat": "",
            "status": "stale",
        },
    ]
    assert render_event_line(events) == (
        "1. [已写] 开端（清晨｜小镇｜甲、乙）：主角登场 ｜ 作用：建置\n"
        "2. [待写] 转折 ｜ 作用：冲突\n"
        "3. [需复核] 结局：收束"
    )
    assert render_event_line([]) == ""
    assert render_event_line([{"title": "仅标题", "status": "planned"}]) == (
        "1. [待写] 仅标题"
    )


def test_next_index_and_check_run():
    assert next_index([]) == 0
    events = [
        {"id": "a", "status": "written"},
        {"id": "b", "status": "stale"},
        {"id": "c", "status": "planned"},
        {"id": "d", "status": "planned"},
    ]
    assert next_index(events) == 2
    assert next_index(events[:2]) == 2

    assert check_run(events, ["c", "d"]) == [events[2], events[3]]
    assert check_run(events, ["c"]) == [events[2]]
    for ids in ([], ["c", "c"], ["a"], ["d"], ["c", "d", "a"], ["d", "c"]):
        with pytest.raises(HTTPException) as error:
            check_run(events, ids)
        assert error.value.status_code == 422
    with pytest.raises(HTTPException) as error:
        check_run(events[:2], ["a"])
    assert error.value.status_code == 422


def test_split_segments_cases():
    body, segments, fallback = split_segments(
        "【事件1】\n第一段\n第二段\n\n【事件2】\n第三段", ["e1", "e2"]
    )
    assert fallback is False
    assert "【事件" not in body
    assert body == "第一段\n第二段\n第三段"
    assert segments == [
        {"event_id": "e1", "paragraphs": 2},
        {"event_id": "e2", "paragraphs": 1},
    ]

    body, segments, fallback = split_segments(
        "  【事件１】  \n甲\n\n乙\n　【事件２】\n丙", ["e1", "e2"]
    )
    assert fallback is False
    assert body == "甲\n乙\n丙"
    assert segments == [
        {"event_id": "e1", "paragraphs": 2},
        {"event_id": "e2", "paragraphs": 1},
    ]

    body, segments, fallback = split_segments("【事件1】\n甲\n乙", ["e1", "e2"])
    assert fallback is True
    assert body == "甲\n乙"
    assert segments == [
        {"event_id": "e1", "paragraphs": 2},
        {"event_id": "e2", "paragraphs": 2},
    ]

    body, segments, fallback = split_segments(
        "【事件2】\n甲\n【事件1】\n乙", ["e1", "e2"]
    )
    assert fallback is True
    assert body == "甲\n乙"
    assert segments == [
        {"event_id": "e1", "paragraphs": 2},
        {"event_id": "e2", "paragraphs": 2},
    ]

    body, segments, fallback = split_segments("第一段\n\n第二段", ["only"])
    assert fallback is False
    assert body == "第一段\n第二段"
    assert segments == [{"event_id": "only", "paragraphs": 2}]

    body, segments, fallback = split_segments("【事件１】\n唯一段落", ["only"])
    assert fallback is False
    assert body == "唯一段落"
    assert segments == [{"event_id": "only", "paragraphs": 1}]

    body, segments, fallback = split_segments(
        "【事件1】\n\n【事件2】\n乙", ["e1", "e2"]
    )
    assert fallback is True
    assert body == "乙"
    assert segments == [
        {"event_id": "e1", "paragraphs": 1},
        {"event_id": "e2", "paragraphs": 1},
    ]

    body, segments, fallback = split_segments(
        "【事件3】\n甲\n乙", ["e1", "e2"]
    )
    assert fallback is True
    assert body == "甲\n乙"
    assert segments == [
        {"event_id": "e1", "paragraphs": 2},
        {"event_id": "e2", "paragraphs": 2},
    ]

    body, segments, fallback = split_segments("", ["only"])
    assert fallback is False
    assert body == ""
    assert segments == [{"event_id": "only", "paragraphs": 0}]


def make_model(api, **extra):
    payload = dict(
        name="fixture",
        protocol="compatible",
        model="demo",
        base_url="http://localhost/v1",
    )
    payload.update(extra)
    return ok(api.post("llm/profiles", json=payload))


def make_short_with_model(api, title="短篇", **profile):
    model = make_model(api, **profile)
    book = ok(
        api.post(
            "projects",
            json={"title": title, "info": {"mode": "short", "default": model["id"]}},
        )
    )
    workspace = ok(api.get(f"projects/{book['id']}"))
    story = next(e for e in workspace["entries"] if e["kind"] == "story")
    chapter = next(e for e in workspace["entries"] if e["kind"] == "chapter")
    return book, story, chapter


def wait_generation(api, pid):
    for _ in range(200):
        data = ok(api.get(f"projects/{pid}"))
        if data["tasks"] and data["tasks"][-1]["status"] not in ("queued", "running"):
            return data
        time.sleep(0.05)
    pytest.fail("task timeout")


def pending_draft(data, kind):
    matches = [
        d for d in data["drafts"] if d["kind"] == kind and d["status"] == "pending"
    ]
    assert matches, f"no pending {kind} draft: {data['drafts']}"
    return matches[-1]


def test_short_rejects_forbidden_generations(api):
    book, story, chapter = make_short_with_model(api)
    pid = book["id"]
    for kind in (
        "write",
        "revise",
        "split_outline",
        "extract",
        "extract_timeline",
        "ai_split",
        "timeline",
        "expand",
    ):
        rejected = api.post(
            "generations",
            json={"project_id": pid, "kind": kind, "target": chapter["id"]},
        )
        assert rejected.status_code == 422, (kind, rejected.text)
        assert "短篇模式请使用事件线与按事件写作" in rejected.text

    novel = ok(
        api.post(
            "projects",
            json={
                "title": "长篇",
                "info": {"default": make_model(api)["id"]},
            },
        )
    )
    nbook = ok(api.get(f"projects/{novel['id']}"))
    nchapter = next(e for e in nbook["entries"] if e["kind"] == "chapter")
    rejected = api.post(
        "generations",
        json={
            "project_id": novel["id"],
            "kind": "event_line",
            "target": nchapter["id"],
        },
    )
    assert rejected.status_code == 422
    assert "仅短篇作品支持事件线与按事件写作" in rejected.text
    for payload in (
        {"copies": 2},
        {"batch": [chapter["id"]]},
        {"selection": "text"},
        {"offset": 0},
        {"document": "doc"},
        {"chunks": [0]},
    ):
        rejected = api.post(
            "generations",
            json={
                "project_id": pid,
                "kind": "event_line",
                "target": chapter["id"],
                **payload,
            },
        )
        assert rejected.status_code == 422, (payload, rejected.text)
    rejected = api.post(
        "generations",
        json={
            "project_id": pid,
            "kind": "write_events",
            "target": chapter["id"],
            "events": ["missing"],
        },
    )
    assert rejected.status_code == 422
    rejected = api.post(
        "generations",
        json={
            "project_id": pid,
            "kind": "write",
            "target": chapter["id"],
            "events": ["x"],
        },
    )
    assert rejected.status_code == 422


def test_event_line_generation_accept_prefix_and_change(api, monkeypatch):
    calls = []

    async def fake(self, prompt, structured):
        calls.append((str(prompt), structured))
        yield json.dumps(
            {
                "events": [
                    {
                        "title": "相遇",
                        "summary": "两人在渡口相遇",
                        "time": "",
                        "location": "渡口",
                        "characters": "甲、乙",
                        "beat": "开端",
                        "target_words": "300",
                    },
                    {
                        "title": "冲突",
                        "summary": "误会升级",
                        "characters": ["甲"],
                        "target_words": 500,
                    },
                ]
            },
            ensure_ascii=False,
        ), {}

    monkeypatch.setattr(Provider, "stream", fake)
    book, _, chapter = make_short_with_model(api)
    pid = book["id"]
    cid = chapter["id"]
    ok(
        api.post(
            "generations",
            json={"project_id": pid, "kind": "event_line", "target": cid},
        )
    )
    data = wait_generation(api, pid)
    assert data["tasks"][-1]["status"] == "done"
    draft = pending_draft(data, "event_line")
    assert draft["content"].startswith(
        "1. [待写] 相遇（渡口｜甲、乙）：两人在渡口相遇 ｜ 作用：开端"
    )
    assert draft["content"].split("\n")[1].startswith("2. [待写] 冲突")
    assert draft["meta"]["written"] == 0
    events = draft["meta"]["events"]
    assert [e["title"] for e in events] == ["相遇", "冲突"]
    assert events[0]["characters"] == ["甲", "乙"]
    assert events[0]["target_words"] == 300
    assert events[1]["target_words"] == 500
    assert all("id" not in e and "status" not in e for e in events)
    prompt, structured = calls[-1]
    assert structured is True
    assert "只输出从第 W+1 个事件开始的后续事件" in prompt
    assert "已写事件：无（W=0，请输出完整事件线）" in prompt
    assert "当前未写事件：无" in prompt
    assert "已有正文：无" in prompt

    accepted = ok(api.post(f"drafts/{draft['id']}/accept", json={"mode": "replace"}))
    assert accepted["id"] == cid
    state = ok(api.get(f"projects/{pid}/short/state"))
    assert [e["title"] for e in state["events"]] == ["相遇", "冲突"]
    assert [e["status"] for e in state["events"]] == ["planned", "planned"]
    assert ok(api.get(f"chapters/{cid}"))["content"] == render_event_line(
        state["events"]
    )

    written = {
        "id": "abcd1234",
        "title": "旧事",
        "summary": "已经写成正文",
        "time": "去年",
        "location": "城",
        "characters": ["甲"],
        "beat": "前情",
        "target_words": 200,
        "status": "written",
        "paragraph_ids": ["p_old"],
    }
    seed_chapter_events(api, cid, [written])

    async def fake_follow(self, prompt, structured):
        calls.append((str(prompt), structured))
        yield json.dumps(
            {"events": [{"title": "后续", "summary": "继续发展", "target_words": 400}]},
            ensure_ascii=False,
        ), {}

    monkeypatch.setattr(Provider, "stream", fake_follow)
    ok(
        api.post(
            "generations",
            json={"project_id": pid, "kind": "event_line", "target": cid},
        )
    )
    data = wait_generation(api, pid)
    draft2 = pending_draft(data, "event_line")
    assert draft2["meta"]["written"] == 1
    assert draft2["content"].startswith("2. [待写] 后续")
    prompt = calls[-1][0]
    assert "已写事件（不可改动，仅供衔接，编号从 1 起）" in prompt
    assert "1. [已写] 旧事" in prompt
    assert "第 2 个事件" in prompt
    ok(api.post(f"drafts/{draft2['id']}/accept", json={"mode": "replace"}))
    state = ok(api.get(f"projects/{pid}/short/state"))
    assert len(state["events"]) == 2
    assert state["events"][0]["id"] == "abcd1234"
    assert state["events"][0]["status"] == "written"
    assert state["events"][0]["paragraph_ids"] == ["p_old"]
    assert state["events"][1]["title"] == "后续"
    assert state["written"] == 1 and state["next_index"] == 1

    ok(
        api.post(
            "generations",
            json={"project_id": pid, "kind": "event_line", "target": cid},
        )
    )
    data = wait_generation(api, pid)
    draft3 = pending_draft(data, "event_line")
    assert draft3["meta"]["written"] == 1
    seed_chapter_events(
        api,
        cid,
        [
            written,
            {
                "id": state["events"][1]["id"],
                "title": "后续",
                "summary": "继续发展",
                "status": "written",
                "paragraph_ids": ["p_new"],
            },
        ],
    )
    rejected = api.post(
        f"drafts/{draft3['id']}/accept", json={"mode": "replace"}
    )
    assert rejected.status_code == 409
    assert "事件线已变化，请重新生成" in rejected.text


def test_write_events_generation_accept_and_validation(api, monkeypatch):
    calls = []

    async def fake(self, prompt, structured):
        calls.append((str(prompt), structured))
        yield "【事件1】\n第一段。\n第二段。\n\n【事件2】\n第三段。", {}

    monkeypatch.setattr(Provider, "stream", fake)
    book, _, chapter = make_short_with_model(api)
    pid = book["id"]
    cid = chapter["id"]
    state = ok(
        api.put(
            f"projects/{pid}/short/events",
            json={
                "rev": chapter["rev"],
                "events": [
                    {"title": "一", "summary": "甲", "time": "晨", "target_words": 100},
                    {"title": "二", "summary": "乙", "characters": ["甲"], "target_words": 200},
                    {"title": "三", "summary": "丙", "target_words": 300},
                ],
            },
        )
    )
    e1, e2, e3 = state["events"]

    bad = api.post(
        "generations",
        json={
            "project_id": pid,
            "kind": "write_events",
            "target": cid,
            "events": [e2["id"]],
        },
    )
    assert bad.status_code == 422
    bad = api.post(
        "generations",
        json={
            "project_id": pid,
            "kind": "write_events",
            "target": cid,
            "events": [e1["id"], e1["id"]],
        },
    )
    assert bad.status_code == 422
    bad = api.post(
        "generations",
        json={
            "project_id": pid,
            "kind": "write_events",
            "target": cid,
            "events": ["missing"],
        },
    )
    assert bad.status_code == 422
    bad = api.post(
        "generations",
        json={
            "project_id": pid,
            "kind": "write_events",
            "target": cid,
            "events": [e1["id"]],
            "copies": 2,
        },
    )
    assert bad.status_code == 422

    ok(
        api.post(
            "generations",
            json={
                "project_id": pid,
                "kind": "write_events",
                "target": cid,
                "events": [e1["id"], e2["id"]],
                "instruction": "写得克制",
            },
        )
    )
    data = wait_generation(api, pid)
    assert data["tasks"][-1]["status"] == "done"
    draft = pending_draft(data, "write_events")
    assert draft["content"] == "第一段。\n第二段。\n第三段。"
    assert draft["meta"]["events"] == [e1["id"], e2["id"]]
    assert draft["meta"]["start"] == 0
    assert draft["meta"]["segments"] == [
        {"event_id": e1["id"], "paragraphs": 2},
        {"event_id": e2["id"], "paragraphs": 1},
    ]
    assert draft["meta"]["segments_fallback"] is False
    prompt, structured = calls[-1]
    assert structured is False
    assert "完整事件线" in prompt
    assert "[本次]" in prompt and "[待写]" in prompt
    assert "【事件1】" in prompt
    assert "本次要写的事件" in prompt
    assert "target_words" in prompt
    assert "已有正文：无" in prompt
    assert "写得克制" in prompt

    accepted = ok(api.post(f"drafts/{draft['id']}/accept", json={"mode": "append"}))
    assert accepted["id"] == cid
    chapter_view = ok(api.get(f"chapters/{cid}"))
    assert chapter_view["body"] == "第一段。\n第二段。\n第三段。"
    state = ok(api.get(f"projects/{pid}/short/state"))
    assert [e["status"] for e in state["events"]] == ["written", "written", "planned"]
    assert [e["id"] for e in state["events"]] == [e1["id"], e2["id"], e3["id"]]
    assert len(state["events"][0]["paragraph_ids"]) == 2
    assert len(state["events"][1]["paragraph_ids"]) == 1
    all_ids = (
        state["events"][0]["paragraph_ids"] + state["events"][1]["paragraph_ids"]
    )
    assert len(set(all_ids)) == 3
    assert ok(api.get(f"chapters/{cid}"))["content"] == render_event_line(
        state["events"]
    )
    timeline = ok(api.get(f"projects/{pid}/timeline"))
    assert len(timeline["chapters"]) == 1
    ledger_events = timeline["chapters"][0]["events"]
    assert len(ledger_events) == 2
    assert ledger_events[0]["event"] == "一：甲"
    assert ledger_events[1]["event"] == "二：乙"
    assert ledger_events[0]["paragraph_ids"] == state["events"][0]["paragraph_ids"]
    assert ledger_events[1]["paragraph_ids"] == state["events"][1]["paragraph_ids"]

    async def fake_next(self, prompt, structured):
        calls.append((str(prompt), structured))
        yield "【事件1】\n第四段。", {}

    monkeypatch.setattr(Provider, "stream", fake_next)
    ok(
        api.post(
            "generations",
            json={
                "project_id": pid,
                "kind": "write_events",
                "target": cid,
                "events": [e3["id"]],
            },
        )
    )
    data = wait_generation(api, pid)
    draft2 = pending_draft(data, "write_events")
    prompt = calls[-1][0]
    assert "[已写]" in prompt and "[本次]" in prompt
    assert "已有正文（全文" in prompt
    assert "第一段。\n第二段。\n第三段。" in prompt
    rejected = api.post(f"drafts/{draft2['id']}/accept", json={"mode": "insert"})
    assert rejected.status_code == 422
    assert "按事件写作只能追加到正文末尾" in rejected.text
    ok(api.post(f"drafts/{draft2['id']}/accept", json={"mode": "append"}))
    chapter_view = ok(api.get(f"chapters/{cid}"))
    assert chapter_view["body"] == "第一段。\n第二段。\n第三段。\n第四段。"
    state = ok(api.get(f"projects/{pid}/short/state"))
    assert state["written"] == 3 and state["next_index"] == 3
    assert [len(e["paragraph_ids"]) for e in state["events"]] == [2, 1, 1]
    assert len(ok(api.get(f"projects/{pid}/timeline"))["chapters"][0]["events"]) == 3

    novel = ok(
        api.post(
            "projects",
            json={
                "title": "长篇",
                "info": {"default": make_model(api)["id"]},
            },
        )
    )
    nbook = ok(api.get(f"projects/{novel['id']}"))
    nchapter = next(e for e in nbook["entries"] if e["kind"] == "chapter")
    rejected = api.post(
        "generations",
        json={
            "project_id": novel["id"],
            "kind": "write_events",
            "target": nchapter["id"],
            "events": ["x"],
        },
    )
    assert rejected.status_code == 422


def test_write_events_fallback_author_edit_and_conflict(api, monkeypatch):
    book, _, chapter = make_short_with_model(api)
    pid = book["id"]
    cid = chapter["id"]
    state = ok(
        api.put(
            f"projects/{pid}/short/events",
            json={
                "rev": chapter["rev"],
                "events": [
                    {"title": f"事件{i}", "summary": f"经过{i}"}
                    for i in range(1, 5)
                ],
            },
        )
    )
    e1, e2, e3, e4 = state["events"]

    async def fake(self, prompt, structured):
        yield "无标记一\n\n无标记二", {}

    monkeypatch.setattr(Provider, "stream", fake)
    ok(
        api.post(
            "generations",
            json={
                "project_id": pid,
                "kind": "write_events",
                "target": cid,
                "events": [e1["id"], e2["id"]],
            },
        )
    )
    data = wait_generation(api, pid)
    draft = pending_draft(data, "write_events")
    assert draft["meta"]["segments_fallback"] is True
    assert draft["meta"]["segments"] == [
        {"event_id": e1["id"], "paragraphs": 2},
        {"event_id": e2["id"], "paragraphs": 2},
    ]
    assert draft["content"] == "无标记一\n无标记二"
    ok(api.post(f"drafts/{draft['id']}/accept", json={"mode": "append"}))
    state = ok(api.get(f"projects/{pid}/short/state"))
    first_ids = state["events"][0]["paragraph_ids"]
    second_ids = state["events"][1]["paragraph_ids"]
    assert len(first_ids) == 2
    assert first_ids == second_ids
    assert ok(api.get(f"chapters/{cid}"))["body"] == "无标记一\n无标记二"

    async def fake_edit(self, prompt, structured):
        yield "【事件1】\n模型段落一\n模型段落二", {}

    monkeypatch.setattr(Provider, "stream", fake_edit)
    ok(
        api.post(
            "generations",
            json={
                "project_id": pid,
                "kind": "write_events",
                "target": cid,
                "events": [e3["id"]],
            },
        )
    )
    data = wait_generation(api, pid)
    draft2 = pending_draft(data, "write_events")
    assert draft2["meta"]["segments_fallback"] is False
    assert draft2["content"] == "模型段落一\n模型段落二"
    ok(
        api.post(
            f"drafts/{draft2['id']}/accept",
            json={"mode": "append", "text": "作者改一\n作者改二"},
        )
    )
    chapter_view = ok(api.get(f"chapters/{cid}"))
    assert chapter_view["body"] == "无标记一\n无标记二\n作者改一\n作者改二"
    state = ok(api.get(f"projects/{pid}/short/state"))
    assert len(state["events"][2]["paragraph_ids"]) == 2
    assert ok(api.get(f"projects/{pid}/timeline"))["chapters"][0]["events"][2][
        "event"
    ] == "事件3：经过3"

    ok(
        api.post(
            "generations",
            json={
                "project_id": pid,
                "kind": "write_events",
                "target": cid,
                "events": [e4["id"]],
            },
        )
    )
    first = pending_draft(wait_generation(api, pid), "write_events")
    ok(
        api.post(
            "generations",
            json={
                "project_id": pid,
                "kind": "write_events",
                "target": cid,
                "events": [e4["id"]],
            },
        )
    )
    second = pending_draft(wait_generation(api, pid), "write_events")
    ok(api.post(f"drafts/{first['id']}/accept", json={"mode": "append"}))
    before = ok(api.get(f"chapters/{cid}"))["body"]
    rejected = api.post(
        f"drafts/{second['id']}/accept",
        json={"mode": "append", "reviewed": True},
    )
    assert rejected.status_code == 409
    assert "事件线已变化，请重新生成" in rejected.text
    assert ok(api.get(f"chapters/{cid}"))["body"] == before


def test_write_events_prompt_trims_long_body_to_tail(api, monkeypatch):
    calls = []

    async def fake(self, prompt, structured):
        calls.append(str(prompt))
        yield "新正文", {}

    monkeypatch.setattr(Provider, "stream", fake)
    book, _, chapter = make_short_with_model(api, context=8192, max_tokens=1024)
    pid = book["id"]
    cid = chapter["id"]
    body = "【开头标记】" + "甲" * 4000 + "【结尾标记】"
    chapter = ok(
        api.patch(f"chapters/{cid}", json={"rev": chapter["rev"], "body": body})
    )
    state = ok(
        api.put(
            f"projects/{pid}/short/events",
            json={
                "rev": chapter["rev"],
                "events": [{"title": "长事件", "summary": "承接长文"}],
            },
        )
    )
    ok(
        api.post(
            "generations",
            json={
                "project_id": pid,
                "kind": "write_events",
                "target": cid,
                "events": [state["events"][0]["id"]],
            },
        )
    )
    data = wait_generation(api, pid)
    assert data["tasks"][-1]["status"] == "done"
    prompt = calls[-1]
    assert "已有正文（前文过长已省略" in prompt
    assert "末尾 3000 字" in prompt
    assert "【结尾标记】" in prompt
    assert "【开头标记】" not in prompt
    assert "已有正文（全文" not in prompt


def agent_run(api, ctx, name, args=None, preview=False, tx=False):
    async def run():
        arguments = args or {}
        if tx:
            async with write() as db:
                return await DEFAULT_REGISTRY.execute(
                    db, ctx, name, arguments, preview=preview
                )
        async with Session() as db:
            return await DEFAULT_REGISTRY.execute(
                db, ctx, name, arguments, preview=preview
            )

    return api.portal.call(run)


def test_agent_event_line_tools_and_short_structure(api):
    novel = ok(api.post("projects", json={"title": "长篇"}))
    nctx = ToolContext(project_id=novel["id"], session_id="s1", turn_id="t1", mode="auto")
    rejected = agent_run(api, nctx, "read_event_line")
    assert not rejected["ok"] and "不是短篇模式" in rejected["error"]

    book, _, chapter, _ = make_short(api)
    pid = book["id"]
    cid = chapter["id"]
    ctx = ToolContext(project_id=pid, session_id="s1", turn_id="t1", mode="auto")
    rejected = agent_run(
        api,
        ctx,
        "create_entry",
        {"kind": "chapter", "title": "新章"},
        tx=True,
    )
    assert not rejected["ok"]
    assert "短篇模式全篇只有一章" in rejected["error"]

    read = agent_run(api, ctx, "read_event_line")
    assert read["ok"], read
    assert read["data"]["chapter_id"] == cid
    assert read["data"]["events"] == []
    assert read["data"]["next_index"] == 0
    assert read["data"]["rev"] == chapter["rev"]
    assert ctx.read_tracker[cid] == chapter["fingerprint"]

    fresh = ToolContext(project_id=pid, session_id="s1", turn_id="t2", mode="auto")
    events = [{"title": "开端", "summary": "起"}, {"title": "转折", "summary": "变"}]
    rejected = agent_run(api, fresh, "update_event_line", {"events": events}, tx=True)
    assert not rejected["ok"]
    assert "未读取" in rejected["error"]
    assert ok(api.get(f"projects/{pid}/short/state"))["total"] == 0

    read = agent_run(api, fresh, "read_event_line")
    assert read["ok"]
    preview = agent_run(
        api, fresh, "update_event_line", {"events": events}, preview=True
    )
    assert preview["ok"], preview
    assert len(preview["data"]["added"]) == 2
    assert preview["data"]["modified"] == []
    assert preview["data"]["removed"] == []
    assert preview["data"]["total"] == 2
    assert ok(api.get(f"projects/{pid}/short/state"))["total"] == 0

    saved = agent_run(api, fresh, "update_event_line", {"events": events}, tx=True)
    assert saved["ok"], saved
    assert saved["data"]["total"] == 2
    assert saved["data"]["added"] == 2
    state = ok(api.get(f"projects/{pid}/short/state"))
    assert [e["title"] for e in state["events"]] == ["开端", "转折"]
    assert saved["data"]["rev"] == state["rev"]

    read = agent_run(api, fresh, "read_event_line")
    assert read["ok"]
    a, b = read["data"]["events"]
    preview = agent_run(
        api,
        fresh,
        "update_event_line",
        {
            "events": [
                {**a, "title": "开端改"},
                {"title": "新事件", "summary": "新"},
            ]
        },
        preview=True,
    )
    assert preview["ok"], preview
    assert len(preview["data"]["modified"]) == 1
    assert preview["data"]["modified"][0]["id"] == a["id"]
    assert len(preview["data"]["added"]) == 1
    assert [e["id"] for e in preview["data"]["removed"]] == [b["id"]]

    executed = agent_run(
        api,
        fresh,
        "update_event_line",
        {
            "events": [
                {**a, "title": "开端改"},
                {"title": "新事件", "summary": "新"},
            ]
        },
        tx=True,
    )
    assert executed["ok"], executed
    assert executed["data"]["modified"] == 1
    assert executed["data"]["added"] == 1
    assert executed["data"]["removed"] == 1
    state = ok(api.get(f"projects/{pid}/short/state"))
    assert [e["title"] for e in state["events"]] == ["开端改", "新事件"]
    assert ok(api.get(f"chapters/{cid}"))["content"] == render_event_line(
        state["events"]
    )

    assert "read_event_line" in CORE_SYSTEM_PROMPT
    assert "update_event_line" in CORE_SYSTEM_PROMPT
    assert "不要直接编辑章纲" in CORE_SYSTEM_PROMPT
    assert "事件线" in CORE_SYSTEM_PROMPT


def test_short_patch_meta_protected_and_write_events_accept_mode(api, monkeypatch):
    book, _, chapter = make_short_with_model(api)
    pid = book["id"]
    cid = chapter["id"]
    state = ok(
        api.put(
            f"projects/{pid}/short/events",
            json={
                "rev": chapter["rev"],
                "events": [
                    {"title": "原事件", "summary": "原摘要"},
                    {"title": "第二事件", "summary": "摘要"},
                ],
            },
        )
    )
    rev = state["rev"]
    rejected = api.patch(
        f"chapters/{cid}",
        json={
            "rev": rev,
            "meta": {
                "events": [
                    {
                        "id": "x",
                        "title": "hack",
                        "status": "written",
                        "paragraph_ids": ["p"],
                    }
                ]
            },
        },
    )
    assert rejected.status_code == 422
    assert "事件线请通过事件线接口或 update_event_line 更新" in rejected.text
    current = ok(api.get(f"projects/{pid}/short/state"))
    assert current["events"][0]["title"] == "原事件"
    assert current["events"][0]["status"] == "planned"
    rejected = api.patch(
        f"chapters/{cid}", json={"rev": rev, "meta": {"note": "x"}}
    )
    assert rejected.status_code == 422
    ok(
        api.patch(
            f"chapters/{cid}",
            json={
                "rev": rev,
                "meta": {**(chapter.get("meta") or {}), "events": state["events"], "note": "x"},
            },
        )
    )
    assert ok(api.get(f"projects/{pid}/short/state"))["total"] == 2

    async def fake(self, prompt, structured):
        yield "【事件1】\n正文一段。", {}

    monkeypatch.setattr(Provider, "stream", fake)
    state = ok(api.get(f"projects/{pid}/short/state"))
    ok(
        api.post(
            "generations",
            json={
                "project_id": pid,
                "kind": "write_events",
                "target": cid,
                "events": [state["events"][0]["id"]],
            },
        )
    )
    draft = pending_draft(wait_generation(api, pid), "write_events")
    rejected = api.post(f"drafts/{draft['id']}/accept", json={"mode": "replace"})
    assert rejected.status_code == 422
    assert "按事件写作只能追加到正文末尾" in rejected.text
    ok(api.post(f"drafts/{draft['id']}/accept", json={}))
    state = ok(api.get(f"projects/{pid}/short/state"))
    assert state["events"][0]["status"] == "written"
    assert ok(api.get(f"chapters/{cid}"))["body"] == "正文一段。"


def test_short_agent_structure_guards_and_event_line_goal(api, monkeypatch):
    book, _, chapter = make_short_with_model(api, title="守卫短篇")
    pid = book["id"]
    cid = chapter["id"]
    workspace = ok(api.get(f"projects/{pid}"))
    ok(
        api.patch(
            f"projects/{pid}",
            json={
                "title": "守卫短篇",
                "info": {**workspace["book"]["info"], "mode": "short", "goal": 12000},
                "rev": workspace["book"]["rev"],
            },
        )
    )

    ctx = ToolContext(project_id=pid, session_id="s-guard", turn_id="t-guard", mode="auto")
    assert agent_run(api, ctx, "read_event_line")["ok"]

    empty_preview = agent_run(
        api, ctx, "update_event_line", {"events": []}, preview=True
    )
    assert not empty_preview["ok"]
    assert "事件线不能为空" in empty_preview["error"]

    for bad_info in ({"mode": "novel"}, {"mode": None}, {"mode": "invalid"}):
        res = agent_run(
            api, ctx, "update_project", {"info": bad_info}, tx=True
        )
        assert not res["ok"]
    same_mode = agent_run(
        api,
        ctx,
        "update_project",
        {"info": {"mode": "short", "genre": "科幻"}},
        tx=True,
    )
    assert same_mode["ok"], same_mode
    assert same_mode["data"]["info"]["mode"] == "short"

    del_preview = agent_run(
        api, ctx, "delete_entry", {"entry_id": cid}, preview=True
    )
    assert not del_preview["ok"]
    assert "短篇模式必须保留唯一章节" in del_preview["error"]
    del_exec = agent_run(api, ctx, "delete_entry", {"entry_id": cid}, tx=True)
    assert not del_exec["ok"]
    assert "短篇模式必须保留唯一章节" in del_exec["error"]

    captured = []

    async def fake(self, prompt, structured):
        captured.append(prompt)
        yield (
            json.dumps(
                {"events": [{"title": "起", "summary": "开端", "target_words": 500}]},
                ensure_ascii=False,
            ),
            {},
        )

    monkeypatch.setattr(Provider, "stream", fake)
    ok(
        api.post(
            "generations",
            json={"project_id": pid, "kind": "event_line", "target": cid},
        )
    )
    wait_generation(api, pid)
    assert captured and "整部短篇约 12000 字" in captured[-1]



