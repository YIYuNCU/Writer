from sqlalchemy import select, text
from sqlalchemy.exc import OperationalError

from ..db import Entry

SNIPPET_MAX = 160
MAX_MATCHES = 3

INSERT_FTS = text(
    "INSERT INTO entries_fts(entry_id, project_id, kind, title, content, body) "
    "VALUES (:entry_id, :project_id, :kind, :title, :content, :body)"
)


async def _insert_entry(db, entry):
    await db.execute(
        INSERT_FTS,
        {
            "entry_id": entry.id,
            "project_id": entry.project_id,
            "kind": entry.kind,
            "title": entry.title or "",
            "content": entry.content or "",
            "body": entry.body or "",
        },
    )


async def sync_entry_fts(db, entry):
    await db.execute(
        text("DELETE FROM entries_fts WHERE entry_id = :id"), {"id": entry.id}
    )
    if not entry.deleted:
        await _insert_entry(db, entry)


async def delete_project_fts(db, project_id):
    await db.execute(
        text("DELETE FROM entries_fts WHERE project_id = :pid"), {"pid": project_id}
    )


async def rebuild_fts(db, project_id: str | None = None):
    if project_id is None:
        await db.execute(text("DELETE FROM entries_fts"))
        query = select(Entry).where(Entry.deleted.is_(False))
    else:
        await delete_project_fts(db, project_id)
        query = select(Entry).where(
            Entry.project_id == project_id, Entry.deleted.is_(False)
        )
    entries = await db.scalars(query.order_by(Entry.created, text("rowid")))
    for entry in entries:
        await _insert_entry(db, entry)


async def ensure_fts_populated(db, project_id: str):
    existing = await db.scalar(
        text("SELECT 1 FROM entries_fts WHERE project_id = :pid LIMIT 1"),
        {"pid": project_id},
    )
    if existing:
        return
    has_entries = await db.scalar(
        text(
            "SELECT 1 FROM entries WHERE project_id = :pid AND deleted = 0 LIMIT 1"
        ),
        {"pid": project_id},
    )
    if has_entries:
        await rebuild_fts(db, project_id)


def _snippet(line, start, query_len):
    if len(line) <= SNIPPET_MAX:
        return line.strip()
    window = SNIPPET_MAX - 2
    left = max(0, start - max(window - query_len, 20) // 2)
    right = min(len(line), left + window)
    if right - left < window:
        left = max(0, right - window)
    snippet = line[left:right]
    if left > 0:
        snippet = "…" + snippet
    if right < len(line):
        snippet += "…"
    return snippet.strip()


def _collect_matches(entry, query_lower):
    matches = []
    for field in ("title", "content", "body"):
        value = getattr(entry, field) or ""
        if not value:
            continue
        lines = value.splitlines() or [value]
        for lineno, line in enumerate(lines, 1):
            index = line.lower().find(query_lower)
            if index < 0:
                continue
            matches.append(
                {
                    "field": field,
                    "line": lineno,
                    "snippet": _snippet(line, index, len(query_lower)),
                }
            )
            if len(matches) >= MAX_MATCHES:
                return matches
    return matches


def _eligible_entries(entries, kind, before_chapter_id):
    from ..library import GROUPS, chapters, chapter_path

    filtered = list(entries)
    if before_chapter_id:
        ordered = chapters(entries)
        current = next(
            (c for c in ordered if c.id == before_chapter_id),
            None,
        )
        if current is None:
            return []
        if current is not None:
            allowed = {c.id for c in chapter_path(entries, current)}
            blocked_chapters = {c.id for c in ordered if c.id not in allowed}
            blocked = blocked_chapters | {
                e.id
                for e in entries
                if e.kind == "scene" and e.parent in blocked_chapters
            }
            for item in entries:
                if (
                    item.kind == "event"
                    and isinstance(item.meta, dict)
                    and item.meta.get("source") == "timeline_ledger"
                    and item.meta.get("chapter_id") not in allowed
                ):
                    blocked.add(item.id)
            filtered = [e for e in filtered if e.id not in blocked]
    kind = (kind or "").strip()
    if kind:
        allowed = GROUPS.get(kind, {kind})
        filtered = [e for e in filtered if e.kind in allowed]
    return filtered


async def search_entries(
    db,
    project_id: str,
    query: str,
    kind: str = "",
    before_chapter_id: str = "",
    limit: int = 10,
) -> list[dict]:
    from ..db import rows

    query = (query or "").strip()
    if not query or limit <= 0:
        return []
    await ensure_fts_populated(db, project_id)
    entries = await rows(db, Entry, project_id)
    eligible = _eligible_entries(entries, kind, before_chapter_id)
    query_lower = query.lower()

    found_ids = set()
    fallback = True
    if len(query) >= 3:
        phrase = '"' + query.replace('"', '""') + '"'
        try:
            result = await db.execute(
                text(
                    "SELECT entry_id FROM entries_fts "
                    "WHERE entries_fts MATCH :query AND project_id = :pid"
                ),
                {"query": phrase, "pid": project_id},
            )
            found_ids = {row[0] for row in result}
            if found_ids:
                fallback = False
        except OperationalError:
            found_ids = set()
            fallback = True

    scan = eligible if fallback else [e for e in eligible if e.id in found_ids]
    results = []
    for entry in scan:
        matches = _collect_matches(entry, query_lower)
        if matches:
            results.append(
                {
                    "entry_id": entry.id,
                    "kind": entry.kind,
                    "title": entry.title,
                    "matches": matches,
                }
            )
            if len(results) >= limit:
                return results

    if not results and not fallback:
        # FTS may be stale or unable to tokenize the query; fall back to a full scan.
        for entry in eligible:
            matches = _collect_matches(entry, query_lower)
            if matches:
                results.append(
                    {
                        "entry_id": entry.id,
                        "kind": entry.kind,
                        "title": entry.title,
                        "matches": matches,
                    }
                )
                if len(results) >= limit:
                    return results
    return results
