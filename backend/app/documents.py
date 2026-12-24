import base64
import json
import re
from io import BytesIO
from pathlib import Path
from typing import Literal
from urllib.parse import quote
from zipfile import ZipFile

from charset_normalizer import from_bytes
from docx import Document as Word
from fastapi import APIRouter, Form, HTTPException, Response, UploadFile
from fastapi.concurrency import run_in_threadpool
from markdown_it import MarkdownIt
from pydantic import BaseModel, Field
from sqlalchemy import select

from .db import (
    ChapterTimeline,
    CharacterRun,
    Document,
    Draft,
    Entry,
    Memory,
    Project,
    Session,
    Step,
    Task,
    Usage,
    Version,
    check,
    fields,
    get,
    refresh_derived,
    rows,
    snapshot,
    uid,
    write,
)
from .library import New, chapters, create_entry, invalidate, reject_short, to_doc

router = APIRouter()
limit = 32 * 1024 * 1024
heading = re.compile(
    r"^(第[零〇一二两三四五六七八九十百千万0-9]+[卷章节回部].{0,75}|chapter\s+\d+.*|序章|尾声)$",
    re.I,
)


def parse(name, data, mode="auto", pattern="", max_chars=3000):
    suffix = Path(name).suffix.lower()
    check(suffix in {".docx", ".txt", ".md", ".markdown"}, "不支持该文件格式", 422)
    lines = []
    if suffix == ".docx":
        with ZipFile(BytesIO(data)) as z:
            check(
                sum(f.file_size for f in z.infolist()) < limit * 4,
                "解压后文件过大",
                413,
            )
        for p in Word(BytesIO(data)).paragraphs:
            lines.append((p.style.name.startswith("Heading"), p.text))
    else:
        try:
            text = data.decode("utf-8-sig")
        except UnicodeError:
            guess = from_bytes(data).best()
            check(guess is not None, "无法识别编码", 422)
            text = str(guess)
        marks = {}
        if suffix != ".txt":
            tokens = MarkdownIt().parse(text)
            for i, t in enumerate(tokens):
                if t.type == "heading_open":
                    marks[t.map[0]] = tokens[i + 1].content
        for i, s in enumerate(text.splitlines()):
            if i in marks:
                lines.append((True, marks[i]))
            elif suffix == ".txt" and s.startswith("【章节】"):
                lines.append((True, s[4:]))
            else:
                lines.append((False, s))
    groups = []
    if mode == "size":
        paragraphs = [s for _, s in lines]
        pieces = []
        for s in paragraphs:
            if not s.strip():
                pieces.append(s)
            else:
                for k in range(0, len(s), max_chars):
                    pieces.append(s[k : k + max_chars])
        current = []
        size = 0

        def flush():
            nonlocal current, size
            while current and not current[0].strip():
                current.pop(0)
            while current and not current[-1].strip():
                current.pop()
            if any(s.strip() for s in current):
                title = f"第{len(groups) + 1}章"
                if current and heading.match(current[0].strip()):
                    title = current[0].strip()
                    current = current[1:]
                groups.append((title, current))
            current = []
            size = 0

        for piece in pieces:
            if not piece.strip():
                if current:
                    current.append(piece)
                continue
            if current and size + len(piece) > max_chars:
                flush()
            current.append(piece)
            size += len(piece)
        flush()
    else:
        if mode == "regex":
            check(pattern.strip(), "请填写拆分规则", 422)
            try:
                pattern_re = re.compile(pattern)
            except re.error:
                raise HTTPException(422, "拆分规则无效") from None

            def is_title(line, forced):
                return forced or bool(pattern_re.search(line.strip()))

        else:

            def is_title(line, forced):
                return forced or bool(heading.match(line.strip()))

        for forced, s in lines:
            if is_title(s, forced):
                groups.append((s.strip() or "未命名", []))
            else:
                if not groups:
                    if not s.strip():
                        continue
                    groups.append((Path(name).stem, []))
                groups[-1][1].append(s)
    chunks = []
    for chapter, (title, paras) in enumerate(groups):
        text = "\n".join(paras).strip("\n")
        for i in range(0, max(1, len(text)), 5000):
            chunks.append(
                {
                    "title": title,
                    "chapter": chapter,
                    "offset": i,
                    "text": text[i : i + 5000],
                }
            )
    check(bool(chunks), "文件为空", 422)
    return chunks


class SplitOptions(BaseModel):
    mode: Literal["auto", "regex", "size"] = "auto"
    pattern: str = Field("", max_length=200)
    max_chars: int = Field(3000, ge=100, le=100000)


def split_summary(chunks):
    result = []
    for chunk in chunks:
        if not result or result[-1]["chapter"] != chunk["chapter"]:
            result.append(
                {
                    "chapter": chunk["chapter"],
                    "title": chunk["title"],
                    "chars": 0,
                    "chunks": 0,
                }
            )
        result[-1]["chars"] += len(chunk["text"])
        result[-1]["chunks"] += 1
    return result


@router.post("/documents/import")
async def upload(file: UploadFile, project_id: str = Form()):
    data = await file.read(limit + 1)
    check(len(data) <= limit, "文件超过 32 MB", 413)
    try:
        chunks = await run_in_threadpool(parse, file.filename, data)
    except HTTPException:
        raise
    except Exception:
        raise HTTPException(422, "文件损坏或格式不正确")
    async with write() as db:
        reject_short(await get(db, Project, project_id), "短篇模式不支持导入文档")
        doc = Document(
            id=uid(),
            project_id=project_id,
            name=file.filename,
            chunks=chunks,
            original=data,
        )
        db.add(doc)
        return {"id": doc.id, "name": doc.name, "chunks": chunks}


async def replace_document_chunks(db, doc, chunks):
    doc.chunks = chunks
    entries = await rows(db, Entry, doc.project_id)
    affected = set()
    for entry in entries:
        meta = entry.meta or {}
        sources = {meta.get("source")} | {
            ref.get("source")
            for ref in meta.get("sources", [])
            if isinstance(ref, dict)
        }
        if doc.id in sources:
            entry.stale = True
            affected.add(entry.id)
    if affected:
        await invalidate(db, doc.project_id, affected)
    for draft in await rows(db, Draft, doc.project_id):
        if draft.status == "pending" and (draft.meta or {}).get("source") == doc.id:
            draft.stale = True
    return {
        "id": doc.id,
        "name": doc.name,
        "chunks": chunks,
        "chapters": split_summary(chunks),
    }


@router.post("/documents/{id}/split/preview")
async def preview_split(id: str, options: SplitOptions):
    async with Session() as db:
        doc = await get(db, Document, id)
        try:
            chunks = await run_in_threadpool(
                parse,
                doc.name,
                doc.original,
                options.mode,
                options.pattern,
                options.max_chars,
            )
        except HTTPException:
            raise
        except Exception:
            raise HTTPException(422, "文件损坏或格式不正确")
        return {"chapters": split_summary(chunks), "total_chunks": len(chunks)}


@router.post("/documents/{id}/split")
async def resplit(id: str, options: SplitOptions):
    async with write() as db:
        doc = await get(db, Document, id)
        try:
            chunks = await run_in_threadpool(
                parse,
                doc.name,
                doc.original,
                options.mode,
                options.pattern,
                options.max_chars,
            )
        except HTTPException:
            raise
        except Exception:
            raise HTTPException(422, "文件损坏或格式不正确")
        return await replace_document_chunks(db, doc, chunks)


@router.get("/documents/{id}")
async def document(id: str, download: bool = False):
    async with Session() as db:
        d = await get(db, Document, id)
        if download:
            return attachment(d.name, d.original)
        return {"id": id, "name": d.name, "chunks": d.chunks}


@router.delete("/documents/{id}")
async def remove_document(id: str):
    async with write() as db:
        doc = await get(db, Document, id)
        entries = await rows(db, Entry, doc.project_id, include_deleted=True)
        for e in entries:
            meta = e.meta or {}
            sources = {meta.get("source")} | {
                ref.get("source") for ref in meta.get("sources", [])
            }
            check(
                id not in sources,
                f"原稿仍被《{e.title}》引用，不能删除",
            )
        await db.delete(doc)
        return {"ok": True}


def document_chapters(chunks):
    from itertools import groupby

    result = []
    for chapter_no, group in groupby(chunks, key=lambda c: c["chapter"]):
        parts = list(group)
        body = "".join(p.get("text", "") for p in parts)
        title = (parts[0].get("title") or "").strip() or "未命名章节"
        result.append((chapter_no, title, body))
    return result


async def merge_document_into_project(db, doc):
    """Create or synchronize project volume/chapters from current document chunks."""
    reject_short(await get(db, Project, doc.project_id), "短篇模式不支持合并文档")
    entries = await rows(db, Entry, doc.project_id)
    story = next(e for e in entries if e.kind == "story")
    ordered = chapters(entries)
    existing = [
        e
        for e in ordered
        if (e.meta or {}).get("source") == doc.id
        and "protected" in (e.meta or {})
    ]
    volume = None
    if existing:
        volume = next(
            (
                e
                for e in entries
                if e.id == existing[0].parent and e.kind in ("volume", "story")
            ),
            None,
        )
        if volume is None or volume.kind != "volume":
            volume = None
    if volume is None:
        volume = await create_entry(
            db,
            doc.project_id,
            New(kind="volume", parent=story.id, title=doc.name, meta={"source": doc.id}),
        )
        existing = []
    prior = list(existing)
    data = document_chapters(doc.chunks)
    changed = set()
    for index, (chapter_no, title, body) in enumerate(data):
        protected = [line for line in body.split("\n") if line]
        meta_updates = {
            "protected": protected,
            "source": doc.id,
            "chapter": chapter_no,
            "source_chapter": chapter_no,
        }
        if index < len(prior):
            entry = prior[index]
            meta = dict(entry.meta or {})
            meta.update(meta_updates)
            if entry.title != title or entry.body != body or entry.meta != meta:
                entry.title = title
                entry.body = body
                entry.meta = meta
                entry.rich = to_doc(body)
                entry.stale = False
                entry.rev += 1
                refresh_derived(entry)
                changed.add(entry.id)
            else:
                entry.stale = False
        else:
            entry = await create_entry(
                db,
                doc.project_id,
                New(
                    kind="chapter",
                    title=title,
                    parent=volume.id,
                    meta=dict(meta_updates),
                ),
            )
            entry.body = body
            entry.rich = to_doc(body)
            refresh_derived(entry)
    for extra in prior[len(data) :]:
        if not extra.deleted:
            extra.deleted = True
            extra.rev += 1
            refresh_derived(extra)
            changed.add(extra.id)
    if changed:
        await invalidate(db, doc.project_id, changed)
    return volume


@router.post("/documents/{id}/preserve")
async def protect(id: str):
    async with write() as db:
        doc = await get(db, Document, id)
        return await merge_document_into_project(db, doc)


def attachment(name, data):
    return Response(
        data,
        media_type="application/octet-stream",
        headers={
            "Content-Disposition": "attachment; filename*=UTF-8''"
            + quote(name, safe="")
        },
    )


TABLES = [
    Entry,
    Version,
    Document,
    Task,
    Draft,
    Memory,
    ChapterTimeline,
    Usage,
    Step,
    CharacterRun,
]


@router.post("/projects/{pid}/export")
async def export(pid: str, format: Literal["txt", "md", "docx", "writer"]):
    async with snapshot() as db:
        p = await get(db, Project, pid)
        name = p.title + "." + format
        if format == "writer":
            data = {"version": 1, "book": fields(p)}
            for cls in TABLES:
                data[cls.__tablename__] = [
                    fields(r)
                    for r in await rows(
                        db, cls, pid, include_deleted=cls is Entry
                    )
                ]
            for doc in data["documents"]:
                doc["original"] = base64.b64encode(doc["original"]).decode()
            return attachment(name, json.dumps(data, ensure_ascii=False))
        all_entries = await rows(db, Entry, pid)
        items = chapters(all_entries)
        by_id = {e.id: e for e in all_entries}

        def export_title(item):
            parent = by_id.get(item.parent)
            if parent is not None and parent.kind == "branch":
                return f"【分支：{parent.title}】{item.title}"
            return item.title

        if format == "docx":
            doc = Word()
            for item in items:
                doc.add_heading(export_title(item), level=1)
                for s in item.body.split("\n"):
                    doc.add_paragraph(s)
            stream = BytesIO()
            doc.save(stream)
            return attachment(name, stream.getvalue())
        prefix = "## " if format == "md" else "【章节】"
        return attachment(
            name,
            "\n\n".join(
                prefix + export_title(e) + "\n\n" + e.body for e in items
            ),
        )


@router.post("/backups/import")
async def recover(file: UploadFile):
    try:
        raw = await file.read(128 * 1024 * 1024 + 1)
        check(len(raw) <= 128 * 1024 * 1024, "备份文件超过 128 MB", 413)
        data = json.loads(raw)
        check(
            isinstance(data, dict) and data.get("version") == 1,
            "备份格式不支持",
            422,
        )
        # Remap foreign keys, including nested references inside snapshots and tasks.
        ids = {data["book"]["id"]: uid()}
        for cls in TABLES:
            for item in data.get(cls.__tablename__, []) or []:
                check(isinstance(item, dict) and "id" in item, "备份内容不完整", 422)
                ids[item["id"]] = uid()

        def remap(v):
            if isinstance(v, list):
                return [remap(i) for i in v]
            if isinstance(v, dict):
                return {ids.get(k, k): remap(i) for k, i in v.items()}
            return ids.get(v, v) if isinstance(v, str) else v

        async with write() as db:
            p = Project(**remap(data["book"]))
            p.title += "（恢复）"
            db.add(p)
            await db.flush()
            created_entries = []
            for cls in TABLES:
                for n, item in enumerate(data.get(cls.__tablename__, []) or []):
                    item = remap(item)
                    item["project_id"] = p.id
                    if cls == Document:
                        item["original"] = base64.b64decode(item["original"])
                    if cls == Entry:
                        item.setdefault("deleted", False)
                        item.setdefault("fingerprint", "")
                        item.setdefault("word_count", 0)
                    if cls in (Draft, Memory):
                        item.setdefault("fingerprint", "")
                    if cls == Task:
                        item.setdefault("archived", False)
                    if cls == ChapterTimeline:
                        item.setdefault("task_id", "")
                        item.setdefault("draft_id", "")
                        item.setdefault("events", [])
                    if cls == Step and item["status"] == "running":
                        item.update(status="queued", token="")
                    if cls == Task and item["status"] in ("running", "queued"):
                        item["status"] = "paused"
                        progress = item.get("scratch", {}).get("progress")
                        if progress:
                            progress["queued"] += progress["running"]
                            progress["running"] = 0
                    row = cls(**item)
                    db.add(row)
                    if cls == Entry:
                        created_entries.append(row)
                await db.flush()
            by_id = {e.id: e for e in created_entries}
            for e in created_entries:
                refresh_derived(e)
            drafts = (await db.scalars(select(Draft).where(Draft.project_id == p.id))).all()
            for d in drafts:
                target = by_id.get(d.target)
                if target and not d.fingerprint and d.rev == target.rev:
                    d.fingerprint = target.fingerprint
            memories = (
                await db.scalars(select(Memory).where(Memory.project_id == p.id))
            ).all()
            for m in memories:
                target = by_id.get(m.target)
                if target and not m.fingerprint and m.rev == target.rev:
                    m.fingerprint = target.fingerprint
            return p
    except HTTPException:
        raise
    except Exception:
        raise HTTPException(422, "无法读取作品备份")
