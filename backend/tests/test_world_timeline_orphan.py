from app.db import Entry, refresh_derived, uid, write
from app.timeline import WORLD_EVENT_SOURCE


def test_workspace_survives_orphan_world_event(api):
    pid = api.post("projects", json={"title": "孤儿事件"}).json()["id"]

    async def seed():
        async with write() as db:
            entry = Entry(
                id=uid(),
                project_id=pid,
                kind="event",
                title="孤儿",
                content="对应章节不存在",
                meta={"source": WORLD_EVENT_SOURCE, "chapter_id": "missing"},
            )
            refresh_derived(entry)
            db.add(entry)
            return entry.id

    event_id = api.portal.call(seed)
    response = api.get(f"projects/{pid}")
    assert response.status_code == 200, response.text
    assert event_id not in {e["id"] for e in response.json()["entries"]}
