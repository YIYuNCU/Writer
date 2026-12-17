import asyncio
import logging
import time
from collections import Counter
from contextlib import asynccontextmanager

from fastapi import HTTPException
from pydantic import ValidationError
from sqlalchemy import select, update

from . import characters
from .context import (
    STRUCTURED,
    Generation,
    Items,
    batch_revise_prompt,
    batch_timeline_prompt,
    build,
)
from .db import (
    DATA,
    ChapterTimeline,
    CharacterRun,
    Draft,
    Entry,
    Memory,
    Profile,
    SchedulerSettings,
    Session,
    Step,
    Task,
    Usage,
    check,
    engine,
    get,
    initialize,
    snapshot,
    uid,
    write,
)
from .jsonutil import extract_json
from .launcher import instance
from .library import same_chapter
from .people import Card, Decisions, People
from .providers import ModelError, Provider, close_http_client
from .timeline import normalize_events


def target_stale(step, target):
    if target.rev == step["rev"]:
        return False
    fp = step.get("fingerprint", "")
    return not fp or target.fingerprint != fp


async def finish(db, t, step, result, target, position=None):
    kind = step["kind"]
    stale = target_stale(step, target)
    chunks = step["chunks"]

    def draft(content, title="", **meta):
        d = Draft(
            id=uid(),
            project_id=t.project_id,
            task_id=t.id,
            target=target.id,
            rev=step["rev"],
            fingerprint=step.get("fingerprint", ""),
            kind=kind,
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

    if kind == "summary":
        summaries = dict(t.scratch.get("summaries") or {})
        if position is not None:
            data = result.model_dump()
            data["events"] = normalize_events(data.get("events", []))
            summaries[str(position)] = data
        t.scratch = t.scratch | {"summaries": summaries}
    elif kind == "review":
        issues = result.model_dump()["issues"]
        summaries = t.scratch.get("summaries") or {}
        summary = (
            summaries.get(str(position - 1))
            if position is not None and position > 0
            else None
        )
        if summary is None:
            summary = t.scratch.get("summary", {})
        candidates = t.scratch.get("candidates") or {}
        candidate = None
        if position is not None and position > 1:
            candidate = candidates.get(str(position - 2))
        if candidate is None:
            candidate = t.scratch.get("candidate")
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
    elif kind == "revise_batch":
        changes = result.model_dump().get("changes", [])
        ids = step.get("scope") or []
        meta_map = step.get("scope_meta") or {}
        entries = {
            e.id: e
            for e in await db.scalars(
                select(Entry).where(Entry.project_id == t.project_id)
            )
        }
        seen = set()
        count = 0
        for change in changes:
            index = change.get("chapter", 0)
            chapter_id = (
                ids[index - 1]
                if isinstance(index, int) and 1 <= index <= len(ids)
                else ""
            )
            if not chapter_id or chapter_id not in entries:
                title = (change.get("title") or "").strip()
                chapter_id = next(
                    (
                        cid
                        for cid in ids
                        if cid in entries and entries[cid].title == title
                    ),
                    "",
                )
            if not chapter_id or chapter_id in seen:
                continue
            content = (change.get("content") or "").strip()
            if not content:
                continue
            entry = entries[chapter_id]
            meta = meta_map.get(chapter_id) or {
                "rev": entry.rev,
                "fingerprint": entry.fingerprint,
            }
            stale = entry.fingerprint != meta.get("fingerprint", entry.fingerprint)
            seen.add(chapter_id)
            count += 1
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
                        "title": (change.get("title") or entry.title).strip()
                        or entry.title,
                        "reason": change.get("reason", ""),
                        "instruction": t.request["instruction"],
                        "chunks": [],
                        "source": "",
                        "batch_revise": True,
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
            draft(analysis, title)
            t.scratch = {}
    elif kind == "story":
        # One model response is a single outline. Separate copies remain alternatives.
        parts = result.items
        if len(parts) == 1:
            draft(parts[0].content, parts[0].title, story_parts=1)
        else:
            content = "\n\n".join(
                f"【{item.title.strip()}】\n{item.content.strip()}" for item in parts
            )
            draft(content, f"故事总纲 · {len(parts)} 项", story_parts=len(parts))
    elif kind == "repair":
        draft(
            result,
            "审校修复稿",
            review_id=t.request["review_id"],
            issue_indices=t.request["issue_indices"],
        )
    elif isinstance(result, Items):
        for item in result.items:
            draft(item.content, item.title)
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
    if stale and t.request["batch"] and kind != "revise_batch":
        t.status = "conflict"
        t.error = "生成过程中版本发生变化，需重新核对范围"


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
        if spec.get("stage") in ("observe", "extract", "identify", "integrate"):
            t.cursor += 1
            continue
        schema = STRUCTURED.get(spec["kind"])
        result = schema.model_validate(s.result) if schema else s.result["text"]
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
    if spec["kind"] == "timeline":
        profile = await get(db, Profile, spec["profile"])
        prompt = await batch_timeline_prompt(db, t.request)
        return prompt, profile, STRUCTURED["timeline"]
    if spec["kind"] == "revise_batch":
        profile = await get(db, Profile, spec["profile"])
        prompt = await batch_revise_prompt(db, t.request, spec)
        return prompt, profile, STRUCTURED["revise_batch"]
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
                prompt += (
                    "\n上次格式错误。严格遵守 JSON 字段类型与结构，不要加入 Markdown。"
                )
                continue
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
            await close_http_client()
            await engine.dispose()
