import json
import time

import pytest

from test_writer import ok, setup, wait

from app.context import CHAT_ACTION_NAMES
from app.providers import Provider


def wait_tasks(api, book, ids):
    for _ in range(160):
        data = ok(api.get(book))
        by_id = {task["id"]: task for task in data["tasks"]}
        if all(by_id.get(task_id, {}).get("status") not in ("queued", "running") for task_id in ids):
            return data
        time.sleep(0.08)
    pytest.fail("task timeout")


def test_chat_can_propose_all_actions_and_waits_for_confirmation(api, monkeypatch):
    prompts = []

    async def fake(self, prompt, structured):
        text = str(prompt)
        if "自由对话可用功能" in text:
            prompts.append(text)
            yield json.dumps(
                {
                    "reply": "我可以润色当前选区并续写下一句，需要你确认后执行。",
                    "proposals": [
                        {
                            "action": "develop",
                            "instruction": "润色这个开头",
                            "reason": "选区表达可以更自然",
                            "mode": "polish",
                        },
                        {
                            "action": "continue",
                            "target": "1",
                            "instruction": "自然续写下一句",
                            "reason": "用户希望继续往下写",
                        },
                    ],
                },
                ensure_ascii=False,
            ), {}
        elif "润色选区" in text:
            yield "春风吹过港口，波光轻晃。", {}
        else:
            yield "续写的新段落。", {}

    monkeypatch.setattr(Provider, "stream", fake)
    book, _root, ch = setup(api)
    pid = ch["project_id"]
    ok(
        api.patch(
            "chapters/" + ch["id"],
            json={"rev": 1, "body": "春风吹过港口。"},
        )
    )
    request = {
        "project_id": pid,
        "kind": "chat",
        "target": ch["id"],
        "selection": "春风吹过",
        "offset": 0,
        "instruction": "请帮我润色选区并续写下一段",
    }
    preview = ok(api.post("generations/preview", json=request))
    assert "自由对话可用功能" in preview["prompt"]
    assert "必须" in preview["prompt"] and "确认" in preview["prompt"]
    for action in CHAT_ACTION_NAMES:
        assert f"- {action}：" in preview["prompt"]
    ok(api.post("generations", json=request))
    data = wait(api, book)
    chat_task = data["tasks"][-1]
    assert chat_task["request"]["kind"] == "chat"
    assert len(data["tasks"]) == 1
    draft = next(d for d in data["drafts"] if d["task_id"] == chat_task["id"])
    assert draft["kind"] == "chat"
    assert draft["content"] == "我可以润色当前选区并续写下一句，需要你确认后执行。"
    proposals = draft["meta"]["proposals"]
    assert [p["action"] for p in proposals] == ["edit_selection", "continue"]
    assert proposals[0]["mode"] == "polish"
    assert proposals[1]["target"] == "1"
    assert all(p["status"] == "proposed" for p in proposals)

    # Nothing is executed until the user confirms.
    first = ok(
        api.post(f"drafts/{draft['id']}/chat-actions", json={"indices": [0]})
    )
    assert len(first["tasks"]) == 1
    assert first["tasks"][0]["request"]["kind"] == "edit_selection"
    assert first["tasks"][0]["request"]["target"] == ch["id"]
    assert first["tasks"][0]["request"]["mode"] == "polish"
    assert first["tasks"][0]["request"]["selection"] == "春风吹过"
    assert first["tasks"][0]["request"]["offset"] == 0
    assert first["tasks"][0]["request"]["instruction"] == "润色这个开头"
    first_props = first["draft"]["meta"]["proposals"]
    assert first_props[0]["status"] == "queued"
    assert first_props[1]["status"] == "proposed"
    wait_tasks(api, book, [first["tasks"][0]["id"]])

    # The same proposal cannot be executed twice.
    repeated = api.post(
        f"drafts/{draft['id']}/chat-actions", json={"indices": [0]}
    )
    assert repeated.status_code == 409

    second = ok(
        api.post(f"drafts/{draft['id']}/chat-actions", json={"indices": [1]})
    )
    assert len(second["tasks"]) == 1
    assert second["tasks"][0]["request"]["kind"] == "continue"
    assert second["tasks"][0]["request"]["target"] == ch["id"]
    assert second["tasks"][0]["request"]["instruction"] == "自然续写下一句"
    wait_tasks(api, book, [second["tasks"][0]["id"]])
    final = ok(api.get(book))
    assert len(final["tasks"]) == 3
    assert all(
        p["status"] == "queued"
        for p in next(d for d in final["drafts"] if d["id"] == draft["id"])["meta"]["proposals"]
    )
    assert any(
        d["kind"] == "edit_selection" and d["task_id"] == first["tasks"][0]["id"]
        for d in final["drafts"]
    )


def test_chat_plain_text_stays_compatible_and_bad_proposal_is_rejected(api, monkeypatch):
    first_reply = True

    async def fake(self, prompt, structured):
        nonlocal first_reply
        if first_reply:
            first_reply = False
            yield "只是普通回答，没有建议功能。", {}
        else:
            yield json.dumps(
                {
                    "reply": "需要先选择正文才能编辑选区。",
                    "proposals": [
                        {
                            "action": "edit_selection",
                            "instruction": "改写选区",
                        }
                    ],
                },
                ensure_ascii=False,
            ), {}

    monkeypatch.setattr(Provider, "stream", fake)
    book, _root, ch = setup(api)
    pid = ch["project_id"]
    ok(api.patch("chapters/" + ch["id"], json={"rev": 1, "body": "原文内容。"}))
    plain = {
        "project_id": pid,
        "kind": "chat",
        "target": ch["id"],
        "instruction": "随便聊聊",
    }
    ok(api.post("generations", json=plain))
    data = wait(api, book)
    draft = next(
        d for d in data["drafts"] if d["task_id"] == data["tasks"][-1]["id"]
    )
    assert draft["content"] == "只是普通回答，没有建议功能。"
    assert draft["meta"]["proposals"] == []

    ok(
        api.post(
            "generations",
            json={
                **plain,
                "instruction": "帮我改写选区",
            },
        )
    )
    data = wait(api, book)
    draft = next(
        d for d in data["drafts"] if d["task_id"] == data["tasks"][-1]["id"]
    )
    assert draft["meta"]["proposals"][0]["action"] == "edit_selection"
    before = len(data["tasks"])
    rejected = api.post(
        f"drafts/{draft['id']}/chat-actions", json={"indices": [0]}
    )
    assert rejected.status_code == 422
    assert "选区" in rejected.json()["detail"]
    after = ok(api.get(book))
    assert len(after["tasks"]) == before
    still = next(d for d in after["drafts"] if d["id"] == draft["id"])
    assert still["meta"]["proposals"][0]["status"] == "proposed"
