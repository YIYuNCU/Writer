import asyncio
import json
import re
import socket
import sqlite3
import time
from collections import Counter

import httpx
import pytest
from test_writer import ok, setup, wait

from app.db import backup_before_upgrade
from app.launcher import bind, instance
from app.people import Person, group_people
from app.providers import ModelError, Provider


def test_launch_and_lock(scratch_dir, monkeypatch):
    with socket.socket() as other:
        other.bind(("127.0.0.1", 0))
        other.listen()
        port = other.getsockname()[1]
        with bind(port) as fallback:
            assert fallback.getsockname()[0] == "127.0.0.1"
            assert fallback.getsockname()[1] != port
    with instance(scratch_dir), pytest.raises(RuntimeError), instance(scratch_dir):
        pass
    with instance(scratch_dir):
        pass
    calls = []

    class Fake(socket.socket):
        def bind(self, addr):
            calls.append(addr[1])
            if addr[1]:
                raise PermissionError
            super().bind(addr)

    monkeypatch.setattr(socket, "socket", Fake)
    with bind(8765) as fallback:
        assert fallback.getsockname()[1] > 0
    assert calls == [*range(8765, 8786), 0]


def test_backup(scratch_dir):
    from contextlib import closing

    with closing(sqlite3.connect(scratch_dir / "writer.db")) as conn:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("create table alembic_version(version_num)")
        conn.execute("insert into alembic_version values ('001')")
        conn.commit()
        backup_before_upgrade(scratch_dir)
        with closing(sqlite3.connect(next(scratch_dir.glob("*before*")))) as backup:
            assert backup.execute(
                "select version_num from alembic_version"
            ).fetchone() == ("001",)


def create(c, kind="character", n=3):
    book, root, ch = setup(c)
    pid = ch["project_id"]
    doc = ok(
        c.post(
            "documents/import",
            data={"project_id": pid},
            files={"file": ("fiction.txt", ("甲" * 5000 * n).encode())},
        )
    )
    task = ok(
        c.post(
            "generations",
            json={
                "project_id": pid,
                "kind": kind,
                "target": root["id"],
                "document": doc["id"],
                "chunks": list(range(n)),
            },
        )
    )
    return book, "tasks/" + task["id"], pid


def number(prompt):
    return int(re.search(r"参考片段 (\d+)", prompt)[1])


def test_parallel_and_retry(api, monkeypatch):
    active = peak = 0
    calls = Counter()

    async def fake(self, prompt, structured):
        nonlocal active, peak
        i = number(prompt)
        calls[i] += 1
        active += 1
        peak = max(peak, active)
        try:
            await asyncio.sleep(0.22 if i % 5 == 1 else 0.12)
            if i == 8 and calls[i] == 1:
                raise ModelError("测试中断")
            yield json.dumps({"items": [{"title": "章纲", "content": str(i)}]}), {}
        finally:
            active -= 1

    monkeypatch.setattr(Provider, "stream", fake)
    assert api.put("settings/scheduler", json={"concurrency": 33}).status_code == 422
    ok(api.put("settings/scheduler", json={"concurrency": 5}))
    book, task, _ = create(api, "extract", 18)
    data = wait(api, book)
    assert data["tasks"][0]["status"] == "failed", data["tasks"]
    assert peak == 5
    ok(api.post(task + "/actions?action=retry"))
    data = wait(api, book)
    assert data["tasks"][0]["status"] == "done", data["tasks"]
    assert data["drafts"][0]["content"].splitlines() == list(map(str, range(1, 19)))
    assert calls[8] == 2 and sum(calls.values()) == 19
    assert ok(api.get(task + "/steps"))[7]["attempts"] == 2
    assert sum(bool(u["error"]) for u in data["usage"]) == 1


def test_characters(api, monkeypatch):
    async def fake(self, prompt, structured):
        if "跨片段人物身份判定" in prompt:
            payload = {
                "decisions": [
                    {"ids": [0, 2], "verdict": "same", "reason": "原文明确别名"}
                ]
            }
        elif "整合一名人物" in prompt:
            payload = {"items": [{"name": "林清雪", "content": "剑客，寻找师父"}]}
        else:
            data = [
                [{"name": "林 清雪", "aliases": ["清雪"], "identity": "剑客"}],
                [{"title": "林清雪（女主）", "content": "别名：清雪"}],
                [
                    {"name": "清雪", "content": "寻找师父"},
                    {"name": "大师姐", "content": "身份未知"},
                ],
                [],
            ]
            payload = {"items": data[number(prompt) - 1]}
        yield json.dumps(payload), {}

    monkeypatch.setattr(Provider, "stream", fake)
    book, task, _pid = create(api, n=4)
    data = wait(api, book)
    assert data["tasks"][0]["status"] == "done", data["tasks"]
    assert len(data["drafts"]) == 2
    summary = ok(api.get(task + "/character-groups"))
    grp = summary["groups"][0]
    assert grp["members"] == [0, 1, 2]
    draft = data["drafts"][0]
    assert draft["meta"]["chunks"] == [0, 1, 2]
    assert draft["meta"]["fields"]["别名"] == "清雪"
    url = task + "/character-groups"
    ok(api.patch(url, json={"action": "split", "version": 1, "drafts": [grp["draft"]]}))
    split = ok(api.get(url))["groups"]
    assert len(split) == 4
    ids = [g["draft"] for g in split[:3]]
    ok(api.patch(url, json={"action": "merge", "version": 2, "drafts": ids}))
    draft = ok(api.get(url))["groups"][0]["draft"]
    entry = ok(
        api.post(
            book + "/characters",
            json={
                "kind": "character",
                "title": "林清雪",
                "content": "手写内容",
                "meta": {"年龄": "成年"},
            },
        )
    )
    accept = f"drafts/{draft}/accept"
    args = {"character_id": entry["id"], "character_mode": "merge", "character_rev": 2}
    assert api.post(accept, json=args).status_code == 409
    ok(api.patch("entries/" + entry["id"], json={"rev": 1, "locked": True}))
    assert api.post(accept, json=args).status_code == 409
    ok(api.patch("entries/" + entry["id"], json={"rev": 2, "locked": False}))
    updated = ok(api.post(accept, json=args | {"character_rev": 3}))
    assert (
        updated["id"] == entry["id"]
        and "手写内容" in updated["content"]
        and updated["meta"]["年龄"] == "成年"
    )
    assert updated["meta"]["sources"][0]["chunks"] == [0, 1, 2]
    assert api.post(accept, json=args).status_code == 409
    backup = api.post(book + "/export?format=writer").content
    restored = ok(api.post("backups/import", files={"file": ("test.writer", backup)}))
    clone = ok(api.get("projects/" + restored["id"]))
    assert (
        len(
            ok(api.get("tasks/" + clone["tasks"][0]["id"] + "/character-groups"))[
                "groups"
            ]
        )
        == 2
    )


def test_history(api, monkeypatch):
    async def fake(self, prompt, structured):
        if "整合一名人物" in prompt:
            yield json.dumps({"items": [{"title": "江远", "content": "剑客"}]}), {}
        else:
            yield (
                json.dumps(
                    {
                        "items": [
                            {"title": "江远", "content": "别名：阿远"},
                            {"title": "江远（师弟）", "content": "剑客"},
                        ]
                    }
                ),
                {},
            )

    monkeypatch.setattr(Provider, "stream", fake)
    book, root, ch = setup(api)
    task = ok(
        api.post(
            "generations",
            json={
                "kind": "character",
                "project_id": ch["project_id"],
                "target": root["id"],
            },
        )
    )
    before = wait(api, book)
    url = "tasks/" + task["id"] + "/organize-characters"
    run = ok(api.post(url))
    data = wait(api, book)
    assert api.post(url).status_code == 409
    assert sum(d["status"] == "pending" for d in data["drafts"]) == 1, data["tasks"]
    assert (
        api.post("drafts/" + before["drafts"][0]["id"] + "/accept", json={}).status_code
        == 409
    )
    ok(api.post("tasks/" + run["id"] + "/undo-organization"))
    assert [
        d for d in ok(api.get(book))["drafts"] if d["status"] == "pending"
    ] == before["drafts"]


def test_identity():
    records = [
        {"copy": 0, "person": Person(name=name, gender=gender).model_dump()}
        for name, gender in [
            ("大师姐", "女"),
            ("大师姐", "女"),
            ("白羽", "男"),
            ("白羽", "女"),
        ]
    ]
    assert len(group_people(records)) == 4
    assert (
        len(
            group_people(
                records, [{"ids": [2, 3], "verdict": "same", "reason": "同名"}]
            )
        )
        == 4
    )


def test_style(api, monkeypatch):
    async def fake(self, prompt, structured):
        if "观察，整合" in prompt:
            assert "观察1\n观察2\n观察3" in prompt
            content = "整合"
        else:
            content = "观察" + str(number(prompt))
        yield json.dumps({"items": [{"title": "白描", "content": content}]}), {}

    monkeypatch.setattr(Provider, "stream", fake)
    book, _task, _ = create(api, "style")
    data = wait(api, book)
    assert len(data["drafts"]) == 1 and data["drafts"][0]["content"] == "整合"


def test_two_tasks_and_service_cap(api, monkeypatch):
    calls = []
    peak = active = 0

    async def fake(self, prompt, structured):
        nonlocal peak, active
        active += 1
        peak = max(peak, active)
        calls.append("A" if "请求 A" in prompt else "B")
        await asyncio.sleep(0.14)
        active -= 1
        yield "候选", {}

    monkeypatch.setattr(Provider, "stream", fake)
    book, _root, ch = setup(api)
    pid = ch["project_id"]
    profile = ok(api.get("llm/profiles"))[-1]
    ok(
        api.post(
            "llm/profiles?id=" + profile["id"],
            json=profile["settings"] | {"concurrency": 2},
        )
    )
    for name in ["A", "B"]:
        ok(
            api.post(
                "generations",
                json={
                    "kind": "continue",
                    "target": ch["id"],
                    "project_id": pid,
                    "copies": 5,
                    "instruction": "请求 " + name,
                },
            )
        )
    for _ in range(120):
        data = ok(api.get(book))
        if all(t["status"] == "done" for t in data["tasks"]):
            break
        time.sleep(0.05)
    assert len(data["drafts"]) == 10 and peak == 2
    assert calls.index("B") < 5


def test_pause_resume_cancel(api, monkeypatch):
    started = []

    async def fake(self, prompt, structured):
        started.append(prompt)
        if len(started) != 2:
            try:
                await asyncio.sleep(8)
            except asyncio.CancelledError:
                pass
            yield "旧输出", {}
        else:
            yield "新输出", {}

    monkeypatch.setattr(Provider, "stream", fake)
    book, _root, ch = setup(api)
    for n in [1, 3]:
        t = ok(
            api.post(
                "generations",
                json={
                    "project_id": ch["project_id"],
                    "target": ch["id"],
                    "kind": "continue",
                },
            )
        )
        path = "tasks/" + t["id"] + "/actions?action="
        for _ in range(100):
            if len(started) >= n:
                break
            time.sleep(0.025)
        assert len(started) == n
        if n == 1:
            ok(api.post(path + "pause"))
            ok(api.post(path + "resume"))
            wait(api, book)
        else:
            ok(api.post(path + "cancel"))
    time.sleep(0.4)
    assert [d["content"] for d in ok(api.get(book))["drafts"]] == ["新输出"]


def test_backoff(api, monkeypatch):
    calls = []

    async def fake(self, request):
        calls.append(time.monotonic())
        if len(calls) == 1:
            return httpx.Response(429)
        return httpx.Response(
            200,
            text='data: {"choices":[{"delta":{"content":"ok"},"finish_reason":"stop"}]}\n\n',
        )

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", fake)
    book, _root, ch = setup(api)
    ok(
        api.post(
            "generations",
            json={
                "kind": "continue",
                "project_id": ch["project_id"],
                "target": ch["id"],
            },
        )
    )
    data = wait(api, book)
    assert len(calls) == 2 and calls[1] - calls[0] >= 1
    assert "429" in data["usage"][0]["error"] and data["drafts"][0]["content"] == "ok"


def test_legacy_import(api, monkeypatch):
    book, root, ch = setup(api)
    backup = api.post(book + "/export?format=writer").json()
    for table in ("character_runs", "task_steps"):
        backup.pop(table)
    spec = {
        "kind": "extract",
        "target": root["id"],
        "rev": root["rev"],
        "profile": backup["book"]["info"]["default"],
    }
    backup["generation_tasks"].append(
        {
            "id": "old",
            "project_id": ch["project_id"],
            "status": "running",
            "cursor": 1,
            "steps": [
                spec | {"chunks": [0], "merge": True},
                spec | {"chunks": [], "merge": False},
            ],
            "scratch": {"analysis": "前半", "title": "原章", "chunks": [0]},
            "request": {
                "project_id": ch["project_id"],
                "kind": "extract",
                "target": root["id"],
                "instruction": "",
                "document": "",
                "batch": [],
            },
        }
    )

    async def fake(self, prompt, structured):
        yield json.dumps({"items": [{"title": "旧文", "content": "后半"}]}), {}

    monkeypatch.setattr(Provider, "stream", fake)
    project = ok(
        api.post(
            "backups/import",
            files={"file": ("old.writer", json.dumps(backup).encode())},
        )
    )
    path = "projects/" + project["id"]
    t = ok(api.get(path))["tasks"][0]
    assert t["status"] == "paused"
    ok(api.post("tasks/" + t["id"] + "/actions?action=resume"))
    data = wait(api, path)
    assert len(data["usage"]) == 1 and data["drafts"][0]["content"] == "前半\n后半"


def test_upgrade_old_schema(scratch_dir):
    from alembic import command
    from alembic.config import Config
    from sqlalchemy import create_engine, text

    from app.db import ROOT, migrate

    engine = create_engine("sqlite:///" + (scratch_dir / "writer.db").as_posix())
    try:
        with engine.begin() as conn:
            cfg = Config()
            cfg.set_main_option("script_location", str(ROOT / "backend" / "migrations"))
            cfg.attributes["connection"] = conn
            command.upgrade(cfg, "001")
            conn.execute(
                text("insert into projects values ('project','today','原作','{}',1)")
            )
            conn.execute(
                text(
                    "insert into usage_records values ('usage','today','project','task','model','{}',100)"
                )
            )
        backup_before_upgrade(scratch_dir)
        with engine.begin() as conn:
            migrate(conn)
            assert (
                conn.scalar(text("select version_num from alembic_version"))
                == "006"
            )
            assert conn.scalar(text("select title from projects")) == "原作"
            assert conn.execute(
                text("select elapsed,error,position from usage_records")
            ).one() == (100, "", -1)
        assert len(list(scratch_dir.glob("*before*"))) == 1
    finally:
        engine.dispose()


def test_118_legacy_candidates(api, monkeypatch):
    book, root, ch = setup(api)
    backup = api.post(book + "/export?format=writer").json()
    for table in ("character_runs", "task_steps"):
        backup.pop(table)
    pid = ch["project_id"]
    backup["generation_tasks"].append(
        {
            "id": "old",
            "project_id": pid,
            "status": "done",
            "cursor": 18,
            "steps": [
                {"kind": "character", "target": root["id"], "chunks": [i]}
                for i in range(18)
            ],
            "request": {"project_id": pid, "kind": "character", "target": root["id"]},
        }
    )
    for i in range(118):
        n = i % 42
        backup["drafts"].append(
            {
                "id": f"old-{i}",
                "task_id": "old",
                "project_id": pid,
                "kind": "character",
                "target": root["id"],
                "rev": 1,
                "content": f"别名：小{n}\n身份：学员\n经历：第{i}条记录",
                "meta": {"title": f"角色{n}", "chunks": [i % 18], "source": ""},
            }
        )
    project = ok(
        api.post(
            "backups/import",
            files={"file": ("history.writer", json.dumps(backup).encode())},
        )
    )
    path = "projects/" + project["id"]
    original = ok(api.get(path))["tasks"][0]
    calls = []

    async def fake(self, prompt, structured):
        calls.append(prompt)
        if "跨片段人物身份判定" in prompt:
            yield '{"decisions":[]}', {}
        else:
            label = re.search("角色[0-9]+", prompt)[0]
            yield json.dumps({"items": [{"name": label, "content": "完整经历"}]}), {}

    monkeypatch.setattr(Provider, "stream", fake)
    task = ok(api.post("tasks/" + original["id"] + "/organize-characters"))
    data = wait(api, path)
    assert data["tasks"][-1]["status"] == "done", data["tasks"][-1]
    assert sum(d["status"] == "pending" for d in data["drafts"]) == 42
    assert sum(d["status"] == "organizing" for d in data["drafts"]) == 118
    assert not any("参考片段" in p for p in calls)
    ok(api.post("tasks/" + task["id"] + "/undo-organization"))
    assert sum(d["status"] == "pending" for d in ok(api.get(path))["drafts"]) == 118


def test_cross_window_and_uncertainty():
    from itertools import combinations

    from app.characters import identity_specs
    from app.db import CharacterRun

    people = [
        {
            "person": Person(name=f"旅客{i}", content="背景" * 400).model_dump(),
            "copy": 0,
        }
        for i in range(6)
    ]
    run = CharacterRun(people=people, groups=group_people(people))
    specs = list(identity_specs(run, 2800))
    assert len(specs) > 1 and all(len(s["prompt"].encode()) <= 2800 for s in specs)
    assert {pair for s in specs for pair in combinations(s["ids"], 2)} == set(
        combinations(range(6), 2)
    )
    decisions = [
        {"ids": [0, 1], "verdict": "same", "reason": "又名"},
        {"ids": [1, 2], "verdict": "same", "reason": "化名"},
        {"ids": [0, 2], "verdict": "possible", "reason": "推测"},
    ]
    groups = group_people(people, decisions)
    assert groups[0]["members"] == [0, 1] and groups[0]["warnings"]
