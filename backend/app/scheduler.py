import asyncio
import logging
import time
from collections import Counter
from contextlib import asynccontextmanager

from fastapi import HTTPException
from pydantic import ValidationError
from sqlalchemy import select, update

from . import characters, short
from .agent.router import hub as agent_hub
from .context import (
    SHAPES,
    STRUCTURED,
    Generation,
    Items,
    batch_revise_prompt,
    batch_timeline_prompt,
    build,
    cross_review_prompt,
    parse_chat_reply,
    selection_research_meta,
)
from .db import (
    DATA,
    AgentSession,
    ChapterTimeline,
    CharacterRun,
    Document,
    Draft,
    Entry,
    Memory,
    Profile,
    Project,
    SchedulerSettings,
    Session,
    Step,
    Task,
    Usage,
    check,
    engine,
    get,
    initialize,
    now,
    rows,
    snapshot,
    uid,
    write,
)
from .jsonutil import extract_json
from .launcher import instance
from .library import (
    chapters,
    chapter_path,
    downstream_chapters,
    same_chapter,
)
from .people import Card, Decisions, People
from .proofread import enrich_issues
from .providers import ModelError, Provider, close_http_client
from .splitting import document_digest, finalize_ranges_from_full
from .timeline import (
    bind_events_to_entry,
    format_events,
    normalize_events,
    sync_chapter_world_events,
)


async def record_cross_review(db, t, allowed, reason="", conflicts=None):
    main_id = t.request.get("repair_draft_id", "")
    if not main_id:
        return
    try:
        main = await get(db, Draft, main_id, t.project_id)
    except HTTPException:
        return
    meta = dict(main.meta or {})
    changes = [
        dict(item) if isinstance(item, dict) else item
        for item in (meta.get("other_changes") or [])
    ]
    try:
        index = int(t.request.get("proposal_index", -1))
    except (TypeError, ValueError):
        return
    if not (0 <= index < len(changes)) or not isinstance(changes[index], dict):
        return
    item = dict(changes[index])
    item["status"] = "allowed" if allowed else "denied"
    item["review_reason"] = str(reason or "")
    item["conflicts"] = [str(value) for value in (conflicts or []) if str(value)]
    item["check_task_id"] = t.id
    changes[index] = item
    meta["other_changes"] = changes
    main.meta = meta


async def perform_selection_search(data):
    queries = []
    for value in data.get("queries") or []:
        query = str(value or "").strip()
        if query and query not in queries:
            queries.append(query[:200])
        if len(queries) >= 3:
            break
    result = {"queries": queries, "searches": []}
    if not queries:
        return result

    async def search_one(query):
        try:
            async with snapshot() as db:
                from .websearch import search_web

                found = await search_web(db, query)
        except Exception as exc:  # noqa: BLE001 - search failure should not block editing
            message = (
                str(exc)
                if isinstance(exc, (ModelError, HTTPException))
                else "联网检索失败"
            )
            return {
                "query": query,
                "provider": "",
                "cached": False,
                "results": [],
                "error": message,
            }
        items = []
        for raw in (found.get("results") or [])[:8]:
            if not isinstance(raw, dict):
                continue
            items.append(
                {
                    "title": str(raw.get("title") or "")[:300],
                    "url": str(raw.get("url") or "")[:1000],
                    "snippet": str(raw.get("snippet") or "")[:800],
                    "content": str(raw.get("content") or "")[:1600],
                    "date": str(raw.get("date") or "")[:80],
                    "source": str(raw.get("source") or "")[:40],
                    "site_name": str(raw.get("site_name") or "")[:120],
                }
            )
        return {
            "query": query,
            "provider": str(found.get("provider") or ""),
            "cached": bool(found.get("cached")),
            "results": items,
            "error": "",
        }

    result["searches"] = list(
        await asyncio.gather(*(search_one(query) for query in queries))
    )
    return result


def target_stale(step, target):
    if target.rev == step["rev"]:
        return False
    fp = step.get("fingerprint", "")
    return not fp or target.fingerprint != fp


async def finish(db, t, step, result, target, position=None):
    kind = step["kind"]
    stale = target_stale(step, target)
    chunks = step["chunks"]

    def draft(content, title="", draft_kind=None, **meta):
        d = Draft(
            id=uid(),
            project_id=t.project_id,
            task_id=t.id,
            target=target.id,
            rev=step["rev"],
            fingerprint=step.get("fingerprint", ""),
            kind=draft_kind or kind,
            content=content,
            stale=stale,
            meta={
                "title": title,
                "instruction": t.request["instruction"],
                "chunks": chunks,
                "source": t.request["document"],
                **meta,
            },
        )
        db.add(d)
        return d.id

    if kind == "selection_research":
        research = dict(t.scratch.get("selection_research") or {})
        if position is not None:
            research[str(position)] = result
        t.scratch = t.scratch | {"selection_research": research}
    elif kind == "summary":
        summaries = dict(t.scratch.get("summaries") or {})
        if position is not None:
            data = result.model_dump()
            data["events"] = normalize_events(data.get("events", []))
            summaries[str(position)] = data
        t.scratch = t.scratch | {"summaries": summaries}
    elif kind == "review":
        candidate = None
        if position is not None and position > 1:
            candidate = (t.scratch.get("candidates") or {}).get(str(position - 2))
        if candidate is None:
            candidate = t.scratch.get("candidate")
        reviewed_body = target.body
        if candidate:
            source_draft = await db.get(Draft, candidate)
            if source_draft and source_draft.target == target.id:
                reviewed_body = source_draft.content
        issues = enrich_issues(reviewed_body, result.model_dump()["issues"])
        summaries = t.scratch.get("summaries") or {}
        summary = (
            summaries.get(str(position - 1))
            if position is not None and position > 0
            else None
        )
        if summary is None:
            summary = t.scratch.get("summary", {})
        memory_id = uid()
        db.add(
            Memory(
                id=memory_id,
                project_id=t.project_id,
                draft_id=candidate or "",
                target=target.id,
                rev=step["rev"],
                fingerprint=step.get("fingerprint", ""),
                details=summary,
                issues=issues,
                status="stale" if stale else "pending",
            )
        )
        major = any(i["severity"] == "major" for i in issues)
        if major:
            t.status = "conflict"
            t.error = "严重冲突，请在审校中核对依据"
            t.scratch = t.scratch | {"conflict_review": memory_id}
        else:
            t.scratch = {
                k: v for k, v in t.scratch.items() if k != "conflict_review"
            }
            if not stale:
                events = normalize_events(
                    summary.get("events", []) if isinstance(summary, dict) else []
                )
                if not events and isinstance(summary, dict):
                    events = normalize_events(
                        [
                            {"event": str(line), "confidence": "inferred"}
                            for line in summary.get("timeline", [])
                            if line
                        ]
                    )
                status = "pending" if candidate else "confirmed"
                if status == "confirmed":
                    events = bind_events_to_entry(events, target)
                    old = await db.scalars(
                        select(ChapterTimeline).where(
                            ChapterTimeline.project_id == t.project_id,
                            ChapterTimeline.chapter_id == target.id,
                            ChapterTimeline.status != "stale",
                        )
                    )
                    for record in old:
                        record.status = "stale"
                db.add(
                    ChapterTimeline(
                        id=uid(),
                        project_id=t.project_id,
                        task_id=t.id,
                        chapter_id=target.id,
                        draft_id=candidate or "",
                        rev=step["rev"],
                        fingerprint=step.get("fingerprint", ""),
                        status=status,
                        events=events,
                    )
                )
                await db.flush()
                if status == "confirmed":
                    await sync_chapter_world_events(db, t.project_id, target, events)
    elif kind == "timeline":
        plans = result.model_dump().get("chapters", [])
        mapping = {}
        for index, chapter_id in enumerate(t.request.get("batch", [])):
            events = (
                normalize_events(plans[index].get("events", []))
                if index < len(plans)
                else []
            )
            mapping[chapter_id] = events
        t.scratch = t.scratch | {"batch_timeline": mapping}
    elif kind in ("revise", "revise_batch"):
        changes = result.model_dump().get("changes", [])
        ids = step.get("scope") or (
            [step["target"]] if kind == "revise" else []
        )
        meta_map = step.get("scope_meta") or {}
        entries = {
            e.id: e
            for e in await db.scalars(
                select(Entry).where(Entry.project_id == t.project_id)
            )
        }
        ordered_chapters = chapters([e for e in entries.values() if not e.deleted])
        seen = set()
        count = 0

        def resolve_chapter(index, title=""):
            if isinstance(index, int) and 1 <= index <= len(ids):
                candidate = ids[index - 1]
                if candidate in entries and entries[candidate].kind == "chapter":
                    return candidate
            if title:
                return next(
                    (
                        cid
                        for cid in ids
                        if cid in entries
                        and entries[cid].kind == "chapter"
                        and entries[cid].title.strip() == title.strip()
                    ),
                    "",
                )
            return ""

        for order, change in enumerate(changes):
            action = change.get("action") or "revise"
            content = (change.get("content") or "").strip()
            if not content:
                continue
            if action in ("insert", "append"):
                anchor_id = (
                    resolve_chapter(change.get("chapter", 0))
                    if action == "insert"
                    else (ids[-1] if ids else "")
                )
                if action == "append" and not anchor_id and ordered_chapters:
                    anchor_id = ordered_chapters[-1].id
                anchor = entries.get(anchor_id)
                if not anchor_id or not anchor or anchor.kind != "chapter":
                    continue
                meta = meta_map.get(anchor_id) or {
                    "rev": anchor.rev,
                    "fingerprint": anchor.fingerprint,
                }
                stale = anchor.fingerprint != meta.get(
                    "fingerprint", anchor.fingerprint
                )
                title = (change.get("title") or "").strip() or "新增章节"
                count += 1
                db.add(
                    Draft(
                        id=uid(),
                        project_id=t.project_id,
                        task_id=t.id,
                        target=anchor_id,
                        rev=meta.get("rev", anchor.rev),
                        fingerprint=meta.get("fingerprint", ""),
                        kind="revise",
                        content=content,
                        stale=stale,
                        meta={
                            "action": action,
                            "insert_after": anchor_id,
                            "insert_order": order,
                            "title": title,
                            "reason": change.get("reason", ""),
                            "instruction": t.request["instruction"],
                            "chunks": [],
                            "source": "",
                            "scope": t.request.get("scope", ""),
                            "batch_revise": kind == "revise_batch"
                            or t.request.get("scope") in ("selected", "all"),
                        },
                    )
                )
                continue
            chapter_id = resolve_chapter(
                change.get("chapter", 0), change.get("title", "")
            )
            if not chapter_id or chapter_id in seen:
                continue
            entry = entries[chapter_id]
            meta = meta_map.get(chapter_id) or {
                "rev": entry.rev,
                "fingerprint": entry.fingerprint,
            }
            stale = entry.fingerprint != meta.get("fingerprint", entry.fingerprint)
            seen.add(chapter_id)
            count += 1
            title = (change.get("title") or "").strip() or entry.title
            db.add(
                Draft(
                    id=uid(),
                    project_id=t.project_id,
                    task_id=t.id,
                    target=chapter_id,
                    rev=meta.get("rev", entry.rev),
                    fingerprint=meta.get("fingerprint", ""),
                    kind="revise",
                    content=content,
                    stale=stale,
                    meta={
                        "action": "revise",
                        "title": title,
                        "reason": change.get("reason", ""),
                        "instruction": t.request["instruction"],
                        "chunks": [],
                        "source": "",
                        "scope": t.request.get("scope", ""),
                        "batch_revise": kind == "revise_batch"
                        or t.request.get("scope") in ("selected", "all"),
                    },
                )
            )
        t.scratch = t.scratch | {"revise_count": count}
    elif "merge" in step:
        chunks = t.scratch.get("chunks", []) + chunks
        title = t.scratch.get("title", result.items[0].title)
        analysis = "\n".join(item.content for item in result.items)
        if kind == "extract" and t.scratch.get("analysis"):
            analysis = t.scratch["analysis"] + "\n" + analysis
        if step["merge"]:
            t.scratch = {"analysis": analysis, "title": title, "chunks": chunks}
        else:
            extra = {}
            if kind == "extract" and t.request.get("document"):
                doc = await db.get(Document, t.request["document"])
                if doc and doc.project_id == t.project_id:
                    valid = [
                        doc.chunks[i]
                        for i in chunks
                        if isinstance(i, int) and 0 <= i < len(doc.chunks)
                    ]
                    if valid:
                        extra["source_chapter"] = valid[0].get("chapter")
            draft(analysis, title, **extra)
            t.scratch = {}
    elif kind == "extract_story":
        parts = result.items
        if len(parts) == 1:
            draft(
                parts[0].content,
                parts[0].title or "原文总纲",
                draft_kind="story",
                extracted=True,
                story_parts=1,
            )
        else:
            content = "\n\n".join(
                f"【{item.title.strip()}】\n{item.content.strip()}" for item in parts
            )
            draft(
                content,
                f"提取总纲 · {len(parts)} 项",
                draft_kind="story",
                extracted=True,
                story_parts=len(parts),
            )
    elif kind == "extract_timeline":
        plans = result.model_dump().get("chapters", [])
        events = normalize_events(
            [event for plan in plans for event in (plan.get("events") or [])]
        )
        doc = await get(db, Document, t.request["document"], t.project_id)
        first = next(
            (doc.chunks[i] for i in chunks if isinstance(i, int) and 0 <= i < len(doc.chunks)),
            {},
        )
        title = first.get("title") or (plans[0].get("title") if plans else "") or "原文"
        text = f"【{title}】\n" + (
            format_events(events) if events else "未提取到时间线事件"
        )
        draft(
            text,
            f"提取时间线 · {title}",
            draft_kind="timeline",
            source_chapter=first.get("chapter"),
            chapter_title=title,
            events=events,
        )
    elif kind == "story":
        # One model response is a single outline. Separate copies remain alternatives.
        parts = result.items
        extracted = t.request.get("mode") == "extract" or t.request.get(
            "kind"
        ) in ("extract_story",)
        meta = {"extracted": True} if extracted else {}
        if len(parts) == 1:
            draft(
                parts[0].content,
                parts[0].title or ("原文总纲" if extracted else ""),
                story_parts=1,
                **meta,
            )
        else:
            content = "\n\n".join(
                f"【{item.title.strip()}】\n{item.content.strip()}" for item in parts
            )
            prefix = "提取总纲" if extracted else "故事总纲"
            draft(
                content,
                f"{prefix} · {len(parts)} 项",
                story_parts=len(parts),
                **meta,
            )
    elif kind == "repair":
        raw_text = result if isinstance(result, str) else str(result or "")
        main_text = raw_text.strip()
        proposals = []
        parsed = extract_json(raw_text) if raw_text.strip() else None
        if isinstance(parsed, dict) and any(
            key in parsed for key in ("current", "other_changes", "changes")
        ):
            current_text = str(parsed.get("current") or parsed.get("content") or "").strip()
            if current_text:
                main_text = current_text
            entries = await rows(db, Entry, t.project_id)
            ordered = chapters(entries)
            current_chapter = next(
                (c for c in ordered if c.id == target.id), target
            )
            allowed_ids = set()
            if getattr(current_chapter, "kind", "") == "chapter":
                allowed_ids = {
                    c.id for c in chapter_path(entries, current_chapter)
                } | {
                    c.id
                    for c in downstream_chapters(
                        entries, current_chapter, include_self=True
                    )
                }
                allowed_ids.discard(target.id)
            changes = parsed.get("other_changes")
            if changes is None:
                changes = parsed.get("changes") if "current" in parsed or "other_changes" in parsed else []
            if not isinstance(changes, list):
                changes = []
            for raw_change in changes:
                if not isinstance(raw_change, dict):
                    continue
                content = str(raw_change.get("content") or "").strip()
                if not content:
                    continue
                reference = raw_change.get("chapter")
                other = None
                try:
                    number = int(reference) - 1
                    if 0 <= number < len(ordered):
                        candidate = ordered[number]
                        if candidate.id in allowed_ids:
                            other = candidate
                except (TypeError, ValueError):
                    other = next(
                        (
                            c
                            for c in ordered
                            if c.id in allowed_ids
                            and (
                                c.title == str(reference or "").strip()
                                or str(c.id) == str(reference or "")
                            )
                        ),
                        None,
                    )
                if not other or other.id == target.id:
                    continue
                if any(p["chapter_id"] == other.id for p in proposals):
                    continue
                proposed_title = (
                    str(raw_change.get("title") or "").strip() or other.title
                )
                if content == (other.body or "").strip().strip() and proposed_title == other.title:
                    continue
                proposals.append(
                    {
                        "chapter_id": other.id,
                        "title": other.title,
                        "proposed_title": proposed_title,
                        "content": content,
                        "reason": str(raw_change.get("reason") or "").strip(),
                        "rev": other.rev,
                        "fingerprint": other.fingerprint,
                        "status": "checking",
                    }
                )
        if not main_text.strip():
            main_text = "(模型仅提交了其他章节修改)"
        extra = {
            "review_id": t.request["review_id"],
            "issue_indices": t.request["issue_indices"],
        }
        draft_id = draft(
            main_text,
            "审校修复稿",
            **extra,
            **({"other_changes": proposals} if proposals else {}),
        )
        if proposals:
            await db.flush()
            main_draft = await db.get(Draft, draft_id)
            book = await db.get(Project, t.project_id)
            profile_id = (
                (book.info.get("routes") or {}).get("review")
                or book.info.get("default")
                if book
                else ""
            )
            for index, proposal in enumerate(proposals):
                if not profile_id:
                    proposal["status"] = "denied"
                    proposal["review_reason"] = "未配置审校模型，无法判断是否允许修改"
                    continue
                check_task_id = uid()
                proposal["check_task_id"] = check_task_id
                db.add(
                    Task(
                        id=check_task_id,
                        project_id=t.project_id,
                        request={
                            "project_id": t.project_id,
                            "kind": "cross_review",
                            "target": proposal["chapter_id"],
                            "proposed_title": proposal["proposed_title"],
                            "proposed_content": proposal["content"],
                            "reason": proposal["reason"],
                            "repair_task_id": t.id,
                            "repair_draft_id": draft_id,
                            "proposal_index": index,
                            "batch": [],
                            "source_chapter_id": target.id,
                            "review_id": t.request.get("review_id", ""),
                            "issue_indices": t.request.get("issue_indices"),
                            "instruction": t.request.get("instruction", ""),
                        },
                        status="queued",
                        steps=[
                            {
                                "kind": "cross_review",
                                "target": proposal["chapter_id"],
                                "rev": proposal["rev"],
                                "fingerprint": proposal["fingerprint"],
                                "profile": profile_id,
                                "chunks": [],
                            }
                        ],
                    )
                )
            if main_draft:
                meta = dict(main_draft.meta or {})
                meta["other_changes"] = proposals
                main_draft.meta = meta
    elif kind == "cross_review":
        data = (
            result.model_dump()
            if hasattr(result, "model_dump")
            else (result or {})
        )
        await record_cross_review(
            db,
            t,
            bool(data.get("allowed")),
            str(data.get("reason") or ""),
            data.get("conflicts") or [],
        )
    elif kind == "chat":
        reply, proposals = parse_chat_reply(result)
        id = draft(
            reply or "（AI 未返回文字回复）",
            "自由对话",
            proposals=proposals,
        )
    elif kind == "edit_selection":
        extra = {}
        research_index = step.get("research")
        if research_index is not None:
            bundle = (t.scratch.get("selection_research") or {}).get(
                str(research_index)
            ) or {}
            extra["web_search"] = selection_research_meta(bundle)
        id = draft(result, **extra)
    elif kind == "event_line":
        written = sum(
            1
            for e in short.get_events(target)
            if e["status"] in short.WRITTEN
        )
        events = [e.model_dump() for e in result.events]
        draft(
            short.render_event_line(events, start=written + 1),
            "事件线",
            events=events,
            written=written,
        )
    elif kind == "write_events":
        body, segments, fallback = short.split_segments(result, step["events"])
        draft(
            body,
            "按事件写作",
            events=list(step["events"]),
            start=step.get("start", 0),
            segments=segments,
            segments_fallback=fallback,
        )
    elif isinstance(result, Items):
        for item in result.items:
            draft(
                item.content,
                item.title,
                draft_kind=step.get("level")
                if kind == "split_outline"
                else None,
            )
    else:
        id = draft(result)
        if kind == "write":
            candidates = dict(t.scratch.get("candidates") or {})
            if position is not None:
                candidates[str(position)] = id
            t.scratch = t.scratch | {
                "candidates": candidates,
                "candidate": id,
            }
    t.partial = ""
    t.cursor += 1
    if stale and t.request["batch"] and kind not in ("revise_batch", "revise"):
        t.status = "conflict"
        t.error = "生成过程中版本发生变化，需重新核对范围"


async def finalize_ai_split(db, t, steps):
    doc = await get(db, Document, t.request["document"], t.project_id)
    selected = [spec["chunks"][0] for spec in t.steps]
    rows_by_position = {s.position: s.result for s in steps}
    results = {}
    for position, spec in enumerate(t.steps):
        if spec.get("stage") != "split_chunk":
            continue
        index = spec["chunks"][0]
        results[index] = rows_by_position.get(position) or {}
    chapters, ranges = finalize_ranges_from_full(doc, selected, results)
    check(chapters and ranges, "AI 未能识别有效的章节边界")
    target = await get(db, Entry, t.request["target"], t.project_id)
    content = f"AI 拆分方案：{len(chapters)} 章\n\n" + "\n".join(
        f"{i + 1}. {c['title']}（{len(c['text'])} 字）"
        for i, c in enumerate(chapters)
    )
    db.add(
        Draft(
            id=uid(),
            project_id=t.project_id,
            task_id=t.id,
            target=target.id,
            rev=target.rev,
            fingerprint=target.fingerprint,
            kind="ai_split",
            content=content,
            stale=False,
            meta={
                "title": f"AI 拆分 · {doc.name}",
                "instruction": t.request.get("instruction", ""),
                "chunks": [],
                "source": doc.id,
                "base": document_digest(doc),
                "ranges": ranges,
                "chapters": len(chapters),
            },
        )
    )
    t.scratch = t.scratch | {"split_count": len(chapters)}


def step_row(t, i, legacy=False):
    spec = t.steps[i]
    sequential = (
        legacy or t.request.get("batch") or spec["kind"] in ("summary", "review")
    )
    return Step(
        id=uid(),
        project_id=t.project_id,
        task_id=t.id,
        position=i,
        dependencies=[i - 1] if i and sequential else spec.get("deps", []),
        status="done" if i < t.cursor else "queued",
        partial=t.partial if i == t.cursor else "",
        token="",
        attempts=0,
        error="",
        result={},
    )


async def records(db, t):
    return list(
        await db.scalars(
            select(Step).where(Step.task_id == t.id).order_by(Step.position)
        )
    )


def progress(t, steps):
    counts = Counter(s.status for s in steps)
    active = next((s for s in steps if s.status == "running"), None)
    failed = next((s for s in steps if s.status == "failed"), None)
    view = {k: counts[k] for k in ("done", "running", "queued", "failed")}
    view["stage"] = (
        t.steps[
            (active or failed).position
            if active or failed
            else min(t.cursor, len(t.steps) - 1)
        ].get("stage", "")
        if t.steps
        else ""
    )
    if t.status == "done":
        view["stage"] = "done"
    if t.status == "cancelled":
        view["queued"] = 0
    t.scratch = t.scratch | {"progress": view}
    if active or failed:
        t.partial = (active or failed).partial
    elif t.status == "done":
        t.partial = ""


async def register(db, t, legacy=False):
    steps = [step_row(t, i, legacy) for i in range(len(t.steps))]
    db.add_all(steps)
    if not legacy and t.steps and t.steps[0].get("stage") == "extract":
        db.add(CharacterRun(task_id=t.id, project_id=t.project_id))
    progress(t, steps)
    return steps


async def control(db, t, action):
    steps = await records(db, t) or await register(db, t, legacy=True)
    for s in steps:
        if s.status == "running" or (
            s.status == "failed" and action in ("retry", "resume")
        ):
            s.status = "queued"
            s.token = s.error = ""
        if action == "cancel" and s.status != "done":
            s.status = "cancelled"
    if action == "cancel":
        await characters.release(db, t)
    progress(t, steps)


async def settle(db, t, steps):
    # Publish only the contiguous prefix. Out-of-order results are durable immediately.
    while (
        t.cursor < len(steps)
        and steps[t.cursor].status == "done"
        and t.status == "running"
    ):
        s = steps[t.cursor]
        spec = t.steps[t.cursor]
        if spec.get("stage") in (
            "observe",
            "observe_story",
            "split_chunk",
            "extract",
            "identify",
            "integrate",
        ):
            t.cursor += 1
            continue
        if spec["kind"] == "selection_research":
            result = dict(s.result or {})
        else:
            schema = STRUCTURED.get(spec["kind"])
            result = (
                schema.model_validate(s.result)
                if schema
                else s.result["text"]
            )
        target = await get(db, Entry, spec["target"], t.project_id)
        if spec["kind"] in ("review", "repair") and await same_chapter(
            db, target, spec["rev"], spec.get("fingerprint", "")
        ):
            spec = spec | {"rev": target.rev}
        await finish(db, t, spec, result, target, t.cursor)
    if t.status == "running" and t.cursor == len(steps):
        if t.steps[-1].get("stage") in ("extract", "identify", "integrate"):
            extra = await characters.advance(db, t, steps)
            t.steps = t.steps + extra
            for i in range(len(steps), len(t.steps)):
                row = step_row(t, i)
                steps.append(row)
                db.add(row)
        if t.steps and t.steps[-1].get("finalize"):
            await finalize_ai_split(db, t, steps)
        if t.cursor == len(steps):
            t.status = "done"
    if any(s.status == "failed" for s in steps) and not any(
        s.status == "running" for s in steps
    ):
        t.status = "failed"
        t.error = next(s.error for s in steps if s.status == "failed")
    progress(t, steps)


def error_text(exc):
    if isinstance(exc, HTTPException):
        return str(exc.detail)
    if isinstance(exc, ModelError):
        return str(exc)
    logging.getLogger(__name__).exception("Writer step failed")
    return "任务执行异常：" + type(exc).__name__


async def request(db, t, row):
    spec = t.steps[row.position]
    stage = spec.get("stage")
    if spec["kind"] == "cross_review":
        profile = await get(db, Profile, spec["profile"])
        prompt = await cross_review_prompt(db, t.request, spec)
        return prompt, profile, STRUCTURED["cross_review"]
    if spec["kind"] == "timeline":
        profile = await get(db, Profile, spec["profile"])
        prompt = await batch_timeline_prompt(db, t.request)
        return prompt, profile, STRUCTURED["timeline"]
    if spec["kind"] == "revise_batch" or (
        spec["kind"] == "revise"
        and t.request.get("scope") in ("selected", "all")
    ):
        profile = await get(db, Profile, spec["profile"])
        prompt = await batch_revise_prompt(db, t.request, spec)
        return prompt, profile, STRUCTURED["revise"]
    if stage == "synthesize_story":
        profile = await get(db, Profile, spec["profile"])
        limit = characters.budget(profile)
        parts = [
            s.result for s in await records(db, t) if s.position in row.dependencies
        ]
        prefix = (
            "仅依据下列各片段提取的要点，整合为一份完整的全书总纲。不要复述原文，不要编造片段中不存在的信息。"
            '仅输出合法 JSON，格式：{"items":[{"title":"部分标题","content":"具体内容"}]}。\n'
        )
        if t.request.get("instruction"):
            prefix += "本次要求：" + t.request["instruction"] + "\n"
        size = (limit - len(prefix.encode())) // max(1, len(parts)) - 1
        check(size >= 64, "请提高模型上下文容量或减少原文片段", 422)
        return (
            prefix
            + "\n".join(
                characters.clip(
                    " ".join(
                        f"{item.get('title', '')}：{item.get('content', '')}"
                        for item in r.get("items", [])
                    ),
                    size,
                )
                for r in parts
            ),
            profile,
            Items,
        )
    if stage in ("identify", "integrate", "synthesize"):
        profile = await get(db, Profile, spec["profile"])
        limit = characters.budget(profile)
        if stage == "synthesize":
            parts = [
                s.result for s in await records(db, t) if s.position in row.dependencies
            ]
            prefix = '仅依据各片段的观察，整合为一张完整风格卡。不要复述原文。仅输出 JSON {"items":[{"title":"风格","content":"综合分析"}]}。\n'
            size = (limit - len(prefix.encode())) // len(parts) - 1
            check(size >= 32, "请提高模型上下文容量或减少风格片段", 422)
            return (
                prefix
                + "\n".join(
                    characters.clip(" ".join(i["content"] for i in r["items"]), size)
                    for r in parts
                ),
                profile,
                Items,
            )
        check(len(spec["prompt"].encode()) <= limit, "请提高模型上下文容量", 422)
        return spec["prompt"], profile, Decisions if stage == "identify" else Card
    prompt, profile = await build(db, Generation(**t.request), spec, t, row.position)
    return (
        prompt,
        profile,
        People if stage == "extract" else STRUCTURED.get(spec["kind"]),
    )


def decode(schema, partial, spec):
    if not schema:
        return {"text": partial}
    parsed = extract_json(partial)
    if parsed is None:
        raise ValueError("无效 JSON")
    data = schema.model_validate(parsed).model_dump()
    if schema is Decisions:
        for decision in data["decisions"]:
            ids = decision["ids"]
            if len(set(ids)) != len(ids) or not set(ids) <= set(spec["ids"]):
                raise ValueError("无效人物编号")
    return data


async def perform(task_id, row_id, token, prepare=None):
    # WAL read snapshots allow independent prompt builds to run concurrently;
    # do not serialize every step on a global preparation lock.
    async with snapshot() as db:
        t = await get(db, Task, task_id)
        row = await get(db, Step, row_id)
        if row.token != token:
            return
        spec = t.steps[row.position]
        prompt, profile, schema = await request(db, t, row)
    provider = Provider(profile)

    async def log(error):
        nonlocal start
        async with write() as db:
            step = await get(db, Step, row_id)
            valid = step.token == token
            if valid:
                step.partial = partial
                step.attempts += 1
            db.add(
                Usage(
                    project_id=t.project_id,
                    task_id=t.id,
                    model=provider.model,
                    tokens=tokens,
                    elapsed=int((time.monotonic() - start) * 1000),
                    position=row.position,
                    error=error,
                )
            )
        if not valid:
            raise asyncio.CancelledError
        start = time.monotonic()

    for attempt in range(2):
        start = last = time.monotonic()
        partial = ""
        tokens = {}
        provider.on_retry = log
        try:
            async for delta, usage in provider.stream(prompt, schema is not None):
                partial += delta
                if usage:
                    tokens = provider.merge_usage(tokens, usage)
                if time.monotonic() - last > 0.18:
                    async with write() as db:
                        step = await get(db, Step, row_id)
                        if step.token != token:
                            return
                        step.partial = partial
                        task = await get(db, Task, t.id)
                        task.partial = partial
                    last = time.monotonic()
            try:
                data = decode(schema, partial, spec)
            except (ValidationError, ValueError):
                if attempt:
                    raise ModelError("结构化结果无效，请检查输出或重试") from None
                await log("结构化结果无效，正在重试")
                shape = SHAPES.get(schema) if schema else ""
                if shape:
                    prompt += (
                        "\n上次格式错误。只输出符合以下结构的合法 JSON 对象，"
                        "不要输出数组、Markdown 或解释：" + shape
                    )
                else:
                    prompt += (
                        "\n上次格式错误。严格遵守 JSON 字段类型与结构，不要加入 Markdown。"
                    )
                continue
            if spec["kind"] == "selection_research":
                data = await perform_selection_search(data)
        except asyncio.CancelledError:
            await log("已中断")
            raise
        except Exception as exc:
            await log(error_text(exc))
            raise
        await log("")
        async with write() as db:
            step = await get(db, Step, row_id)
            if step.token != token:
                return
            step.status = "done"
            step.result = data
            step.partial = step.token = ""
            task = await get(db, Task, t.id)
            await settle(db, task, await records(db, task))
        return


async def execute(task_id, row_id, token, prepare):
    try:
        await perform(task_id, row_id, token, prepare)
    except Exception as exc:  # noqa: BLE001 - isolate a single failed model request
        async with write() as db:
            row = await get(db, Step, row_id)
            if row.token != token:
                return
            row.status = "failed"
            row.error = error_text(exc)
            row.token = ""
            t = await get(db, Task, task_id)
            if t.request.get("kind") == "cross_review":
                await record_cross_review(
                    db, t, False, row.error or "跨章修改一致性审校失败", []
                )
            steps = await records(db, t)
            if not any(s.status == "running" for s in steps):
                t.status, t.error = "failed", row.error
            progress(t, steps)


async def limit(db):
    config = await db.get(SchedulerSettings, 1)
    return config.concurrency if config else 5


_scheduler = None


def wake_up():
    if _scheduler is not None:
        _scheduler.wake.set()


class Scheduler:
    def __init__(self):
        self.jobs = {}
        self.last = None
        self.wake = asyncio.Event()
        self.stop = False

    async def dispatch(self):
        for token, (job, _) in list(self.jobs.items()):
            if job.done():
                del self.jobs[token]
                if not job.cancelled():
                    job.result()
        async with Session() as db:
            if self.jobs:
                valid = set(
                    await db.scalars(select(Step.token).where(Step.status == "running"))
                )
                for token, (job, _) in self.jobs.items():
                    if token not in valid and not job.cancelling():
                        job.cancel()
            if not await db.scalar(
                select(Task.id)
                .where(
                    (Task.status == "queued")
                    | (
                        (Task.status == "running")
                        & select(Step.id)
                        .where(Step.task_id == Task.id, Step.status == "queued")
                        .exists()
                    )
                )
                .limit(1)
            ):
                return
            slots = await limit(db) - len(self.jobs)
            if slots <= 0:
                return
        claims = []
        used = Counter(p for _, p in self.jobs.values())
        async with write() as db:
            tasks = list(
                await db.scalars(
                    select(Task)
                    .where(Task.status.in_(["queued", "running"]))
                    .order_by(Task.created)
                )
            )
            offset = next((i + 1 for i, t in enumerate(tasks) if t.id == self.last), 0)
            tasks = tasks[offset:] + tasks[:offset]
            # Preload all step rows in one query instead of N+1 per task.
            loaded = {}
            if tasks:
                rows_by_task = await db.scalars(
                    select(Step)
                    .where(Step.task_id.in_([t.id for t in tasks]))
                    .order_by(Step.task_id, Step.position)
                )
                for row in rows_by_task:
                    loaded.setdefault(row.task_id, []).append(row)
            ready = {}
            for t in tasks:
                steps = loaded.get(t.id)
                if not steps:
                    steps = await register(db, t, legacy=True)
                if any(s.status == "failed" for s in steps):
                    continue
                ready[t.id] = steps
            profiles = {
                p.id: p.settings.get("concurrency", 5)
                for p in await db.scalars(select(Profile))
            }
            while len(claims) < slots:
                before = len(claims)
                for t in tasks:
                    steps = ready.get(t.id, [])
                    for s in steps:
                        if s.status != "queued" or not all(
                            steps[i].status == "done" for i in s.dependencies
                        ):
                            continue
                        spec = t.steps[s.position]
                        if (
                            spec["kind"] in ("summary", "review")
                            and t.cursor != s.position
                        ):
                            continue
                        pid = spec["profile"]
                        if used[pid] >= profiles.get(pid, 5):
                            continue
                        s.token = uid()
                        s.status = t.status = "running"
                        s.partial = ""
                        used[pid] += 1
                        self.last = t.id
                        claims.append((t.id, s.id, s.token, pid))
                        progress(t, steps)
                        break
                    if len(claims) == slots:
                        break
                if len(claims) == before:
                    break
        for task, row, token, pid in claims:
            job = asyncio.create_task(execute(task, row, token, None))
            job.add_done_callback(lambda _: self.wake.set())
            self.jobs[token] = (job, pid)

    async def run(self):
        while not self.stop:
            self.wake.clear()
            try:
                await self.dispatch()
            except Exception:
                logging.getLogger(__name__).exception("调度失败，稍后重试")
            try:
                await asyncio.wait_for(self.wake.wait(), 0.16)
            except TimeoutError:
                pass
        jobs = [job for job, _ in self.jobs.values()]
        if jobs:
            _, pending = await asyncio.wait(jobs, timeout=0.5)
            for job in pending:
                job.cancel()
            await asyncio.gather(*jobs, return_exceptions=True)


@asynccontextmanager
async def lifespan(app):
    with instance(DATA):
        await initialize()
        async with write() as db:
            await db.execute(
                update(Step)
                .where(Step.status == "running")
                .values(status="queued", token="")
            )
            await db.execute(
                update(AgentSession)
                .where(AgentSession.status == "running")
                .values(status="paused", updated=now())
            )
            for t in await db.scalars(
                select(Task).where(Task.status.in_(["queued", "running"]))
            ):
                t.status = "paused"
                t.error = "上次运行中断"
                steps = await records(db, t) or await register(db, t, legacy=True)
                t.partial = next((s.partial for s in steps if s.partial), t.partial)
                progress(t, steps)
        scheduler = Scheduler()
        app.state.scheduler = scheduler
        global _scheduler
        _scheduler = scheduler
        runner = asyncio.create_task(scheduler.run())
        try:
            yield
        finally:
            scheduler.stop = True
            scheduler.wake.set()
            await runner
            _scheduler = None
            await agent_hub.shutdown_all()
            await close_http_client()
            await engine.dispose()
