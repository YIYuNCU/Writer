"""Tests for stable backend paragraph IDs and paragraph-bound timeline events."""

import json

from sqlalchemy import text

from app.agent.loop import AUDIT_SYSTEM_PROMPT
from app.agent.prompts import CORE_SYSTEM_PROMPT, subagent_system_blocks
from app.agent.tools import DEFAULT_REGISTRY
from app.agent.types import ToolContext
from app.context import (
    DESCRIPTIONS,
    DYNAMIC_TEMPLATE,
    SHAPES,
    batch_timeline_prompt,
)
from app.db import Session, write
from app.paragraphs import extract_paragraphs, has_complete_paragraph_ids
from app.timeline import format_events, format_paragraph_numbers


def ok(response):
    assert response.status_code == 200, response.text
    return response.json()


def run_tool(api, ctx, name, arguments=None, *, tx=False, preview=False):
    async def execute():
        if tx:
            async with write() as db:
                return await DEFAULT_REGISTRY.execute(
                    db, ctx, name, arguments or {}, preview=preview
                )
        async with Session() as db:
            return await DEFAULT_REGISTRY.execute(
                db, ctx, name, arguments or {}, preview=preview
            )

    return api.portal.call(execute)


def seed_chapter(api, body: str, title: str = "第一章"):
    book = ok(api.post("projects", json={"title": "段落与时间线测试"}))
    pid = book["id"]
    entries = ok(api.get(f"projects/{pid}/bootstrap"))["entries"]
    ch = next(e for e in entries if e["kind"] == "chapter")
    ch = ok(
        api.patch(
            f"chapters/{ch['id']}",
            json={"rev": ch["rev"], "title": title, "body": body},
        )
    )
    return pid, ch


def test_paragraph_ids_unique_and_stable_on_edit_delete_insert(api):
    pid, ch = seed_chapter(api, "第一段原话。\n第二段原话。\n第三段原话。")
    assert has_complete_paragraph_ids(ch["rich"], ch["body"])
    initial_paras = extract_paragraphs(ch["rich"], ch["body"], entry_id=ch["id"])
    assert len(initial_paras) == 3
    p1_id, p2_id, p3_id = [p["id"] for p in initial_paras]
    assert len({p1_id, p2_id, p3_id}) == 3

    # 1) Modifying text inside paragraph 2 (body-only PATCH) keeps ALL paragraph IDs unchanged.
    ch = ok(
        api.patch(
            f"chapters/{ch['id']}",
            json={
                "rev": ch["rev"],
                "body": "第一段原话。\n第二段已经改写了许多细节。\n第三段原话。",
            },
        )
    )
    after_edit = extract_paragraphs(ch["rich"], ch["body"], entry_id=ch["id"])
    assert [p["id"] for p in after_edit] == [p1_id, p2_id, p3_id]

    # 2) Deleting paragraph 2 keeps p1_id and p3_id intact.
    ch = ok(
        api.patch(
            f"chapters/{ch['id']}",
            json={"rev": ch["rev"], "body": "第一段原话。\n第三段原话。"},
        )
    )
    after_delete = extract_paragraphs(ch["rich"], ch["body"], entry_id=ch["id"])
    assert [p["id"] for p in after_delete] == [p1_id, p3_id]

    # 3) Inserting a new paragraph between 1 and 3 mints a brand-new ID (never reusing p2_id).
    ch = ok(
        api.patch(
            f"chapters/{ch['id']}",
            json={
                "rev": ch["rev"],
                "body": "第一段原话。\n全新插入的段落。\n第三段原话。",
            },
        )
    )
    after_insert = extract_paragraphs(ch["rich"], ch["body"], entry_id=ch["id"])
    assert after_insert[0]["id"] == p1_id
    assert after_insert[2]["id"] == p3_id
    new_mid_id = after_insert[1]["id"]
    assert new_mid_id not in {p1_id, p2_id, p3_id}

    # 4) Rich PATCH with duplicate IDs (simulating split/paste) preserves original and deduplicates.
    dup_rich = {
        "type": "doc",
        "content": [
            {
                "type": "paragraph",
                "attrs": {"id": p1_id},
                "content": [{"type": "text", "text": "第一段原话。"}],
            },
            {
                "type": "paragraph",
                "attrs": {"id": p1_id},
                "content": [{"type": "text", "text": "拆出来的新段。"}],
            },
            {
                "type": "paragraph",
                "attrs": {"id": new_mid_id},
                "content": [{"type": "text", "text": "全新插入的段落。"}],
            },
            {
                "type": "paragraph",
                "attrs": {"id": p3_id},
                "content": [{"type": "text", "text": "第三段原话。"}],
            },
        ],
    }
    ch = ok(
        api.patch(
            f"chapters/{ch['id']}",
            json={
                "rev": ch["rev"],
                "body": "第一段原话。\n拆出来的新段。\n全新插入的段落。\n第三段原话。",
                "rich": dup_rich,
            },
        )
    )
    after_dup = extract_paragraphs(ch["rich"], ch["body"], entry_id=ch["id"])
    assert after_dup[0]["id"] == p1_id
    assert after_dup[1]["id"] not in {p1_id, p2_id, new_mid_id, p3_id}
    assert after_dup[2]["id"] == new_mid_id
    assert after_dup[3]["id"] == p3_id
    assert len({p["id"] for p in after_dup}) == 4


def test_legacy_chapter_without_rich_ids_hydrates_deterministically(api):
    _pid, ch = seed_chapter(api, "旧第一段\n旧第二段")

    # Simulate a legacy row stored before paragraph IDs existed (rich={}).
    async def strip_rich():
        async with write() as db:
            await db.execute(
                text("UPDATE entries SET rich = '{}' WHERE id = :id"),
                {"id": ch["id"]},
            )

    api.portal.call(strip_rich)

    read1 = ok(api.get(f"chapters/{ch['id']}"))
    read2 = ok(api.get(f"chapters/{ch['id']}"))
    ids1 = [p["attrs"]["id"] for p in read1["rich"]["content"]]
    ids2 = [p["attrs"]["id"] for p in read2["rich"]["content"]]
    assert len(ids1) == 2 and len(set(ids1)) == 2
    assert ids1 == ids2

    # Editing paragraph 1 persists its hydrated ID rather than regenerating a different one.
    patched = ok(
        api.patch(
            f"chapters/{ch['id']}",
            json={"rev": read1["rev"], "body": "旧第一段改写\n旧第二段"},
        )
    )
    ids3 = [p["attrs"]["id"] for p in patched["rich"]["content"]]
    assert ids3 == ids1


def test_timeline_events_bind_to_paragraphs_and_survive_edits(api):
    pid, ch = seed_chapter(
        api,
        "林渊推开院门，雪落满阶。\n他在廊下听见屋里的咳嗽声。\n老人端着油灯走了出来。\n两人围炉坐下，话起旧事。",
    )
    paras = extract_paragraphs(ch["rich"], ch["body"], entry_id=ch["id"])
    p1, p2, p3, p4 = [p["id"] for p in paras]

    # Bind event 1 by 1-based `paragraphs` ([2, 3]) and event 2 directly by `paragraph_ids` ([p4]).
    ok(
        api.put(
            f"projects/{pid}/timeline/{ch['id']}",
            json={
                "events": [
                    {
                        "order": 1,
                        "time": "第一日入夜",
                        "location": "小院廊下",
                        "characters": ["林渊", "老人"],
                        "event": "廊下听咳，老人提灯相迎",
                        "paragraphs": [2, 3],
                    },
                    {
                        "order": 2,
                        "time": "同夜稍后",
                        "location": "堂屋",
                        "characters": ["林渊", "老人"],
                        "event": "围炉夜话",
                        "paragraph_ids": [p4],
                    },
                ]
            },
        )
    )

    ledger = ok(api.get(f"projects/{pid}/timeline"))["chapters"]
    row = ledger[0]
    assert len(row["paragraphs"]) == 4
    assert row["paragraphs"][1]["id"] == p2
    ev1, ev2 = row["events"]
    assert ev1["paragraph_ids"] == [p2, p3]
    assert ev1["paragraphs"] == [2, 3]
    assert ev2["paragraph_ids"] == [p4]
    assert ev2["paragraphs"] == [4]
    assert "段落：第2、3段" in format_events(row["events"])
    assert format_paragraph_numbers([2, 3, 4]) == "第2-4段"

    # Now use Agent edit_entry_text (which preserves timeline) to:
    # (a) insert a new paragraph before paragraph 1, AND
    # (b) edit text inside paragraph 2 (now paragraph 3).
    ctx = ToolContext(project_id=pid, session_id="s-bind", turn_id="t-bind", mode="auto")
    read_res = run_tool(api, ctx, "read_entry", {"entry_id": ch["id"], "field": "body"})
    assert read_res["ok"]
    assert [p["id"] for p in read_res["data"]["body_paragraphs"]] == [p1, p2, p3, p4]

    edit_res = run_tool(
        api,
        ctx,
        "edit_entry_text",
        {
            "entry_id": ch["id"],
            "field": "body",
            "old_text": "林渊推开院门，雪落满阶。\n他在廊下听见屋里的咳嗽声。",
            "new_text": "风雪正紧。\n林渊推开院门，雪落满阶。\n他在廊下驻足，听见屋里断续的咳嗽声。",
        },
        tx=True,
    )
    assert edit_res["ok"]

    # After inserting 1 paragraph at the top & editing p2 in place:
    # p2 is now paragraph 3, p3 is paragraph 4, p4 is paragraph 5!
    tl = run_tool(api, ctx, "read_timeline", {"chapter_id": ch["id"]})
    assert tl["ok"]
    events = tl["data"]["chapters"][0]["events"]
    assert events[0]["paragraph_ids"] == [p2, p3]
    assert events[0]["paragraphs"] == [3, 4]
    assert events[1]["paragraph_ids"] == [p4]
    assert events[1]["paragraphs"] == [5]

    # Upsert updating event 1's event wording without overriding paragraph_ids preserves its binding!
    up = run_tool(
        api,
        ctx,
        "update_timeline",
        {
            "chapter_id": ch["id"],
            "mode": "upsert",
            "events": [
                {
                    "order": 1,
                    "time": "第一日初夜",
                    "location": "小院廊下",
                    "event": "廊下驻足听咳，老人提灯相迎",
                }
            ],
        },
        tx=True,
    )
    assert up["ok"]
    tl_after_up = run_tool(api, ctx, "read_timeline", {"chapter_id": ch["id"]})
    assert tl_after_up["data"]["chapters"][0]["events"][0]["paragraph_ids"] == [p2, p3]
    assert tl_after_up["data"]["chapters"][0]["events"][0]["paragraphs"] == [3, 4]

    # Deleting paragraph p3 keeps p2 bound and reports p3 in missing_paragraph_ids.
    del_res = run_tool(
        api,
        ctx,
        "edit_entry_text",
        {
            "entry_id": ch["id"],
            "field": "body",
            "old_text": "\n老人端着油灯走了出来。",
            "new_text": "",
        },
        tx=True,
    )
    assert del_res["ok"]
    tl_after_del = run_tool(api, ctx, "read_timeline", {"chapter_id": ch["id"]})
    ev1_del = tl_after_del["data"]["chapters"][0]["events"][0]
    assert ev1_del["paragraph_ids"] == [p2, p3]
    assert ev1_del["paragraphs"] == [3]
    assert ev1_del["missing_paragraph_ids"] == [p3]


def test_timeline_prompts_bind_paragraphs_and_never_quote_forbidden_examples(api):
    pid, ch = seed_chapter(api, "第一段内容。\n第二段内容。")

    async def build_bt():
        async with Session() as db:
            return await batch_timeline_prompt(
                db,
                {
                    "project_id": pid,
                    "kind": "write",
                    "target": ch["id"],
                    "batch": [ch["id"]],
                },
            )

    bt_prompt = str(api.portal.call(build_bt))
    critic_text = "\n".join(
        block["text"] for block in subagent_system_blocks("critic", "测试书")
    )

    all_prompt_texts = "\n".join(
        [
            DESCRIPTIONS["write"],
            DESCRIPTIONS["continue"],
            DESCRIPTIONS["summary"],
            DESCRIPTIONS["extract_timeline"],
            DESCRIPTIONS["review"],
            DYNAMIC_TEMPLATE,
            CORE_SYSTEM_PROMPT,
            AUDIT_SYSTEM_PROMPT,
            critic_text,
            bt_prompt,
            json.dumps(list(SHAPES.values()), ensure_ascii=False),
        ]
    )

    # Confirm paragraph binding & natural/subjective time principles are present.
    assert "paragraph_ids" in DESCRIPTIONS["summary"]
    assert "paragraph_ids" in CORE_SYSTEM_PROMPT
    assert "模糊" in DESCRIPTIONS["write"]
    assert "感官" in DESCRIPTIONS["write"]
    assert "模糊" in DESCRIPTIONS["review"]
    assert "感官" in DESCRIPTIONS["review"]
    assert "感官" in AUDIT_SYSTEM_PROMPT

    # Strictly forbid quoting the user's concrete phrasing examples to avoid anchoring models.
    for forbidden in ("等了一会", "三五分钟", "过了一个世纪"):
        assert forbidden not in all_prompt_texts
