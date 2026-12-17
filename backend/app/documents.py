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
from .library import New, chapters, create_entry, to_doc

router = APIRouter()
limit = 32 * 1024 * 1024
heading = re.compile(
    r"^(第[零〇一二两三四五六七八九十百千万0-9]+[卷章节回部].{0,75}|chapter\s+\d+.*|序章|尾声)$",
    re.I,
)


def parse(name, data):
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
                lines.append((bool(heading.match(s.strip())), s))
    groups = []
    for is_title, s in lines:
        if is_title:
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
        await get(db, Project, project_id)
        doc = Document(
            id=uid(),
            project_id=project_id,
            name=file.filename,
            chunks=chunks,
            original=data,
        )
        db.add(doc)
        return {"id": doc.id, "name": doc.name, "chunks": chunks}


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


@router.post("/documents/{id}/preserve")
async def protect(id: str):
    async with write() as db:
        doc = await get(db, Document, id)
        entries = await rows(db, Entry, doc.project_id)
        story = next(e for e in entries if e.kind == "story")
        volume = await create_entry(
            db, doc.project_id, New(kind="volume", parent=story.id, title=doc.name)
        )
        from itertools import groupby

        for n, chunks in groupby(doc.chunks, key=lambda c: c["chapter"]):
            parts = list(chunks)
            body = "".join(p["text"] for p in parts)
            e = await create_entry(
                db,
                doc.project_id,
                New(
                    kind="chapter",
                    title=parts[0]["title"],
                    parent=volume.id,
                    meta={
                        "protected": [s for s in body.split("\n") if s],
                        "source": id,
                        "chapter": n,
                    },
                ),
            )
            e.body = body
            e.rich = to_doc(body)
            refresh_derived(e)
        return volume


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
        items = chapters(await rows(db, Entry, pid))
        if format == "docx":
            doc = Word()
            for item in items:
                doc.add_heading(item.title, level=1)
                for s in item.body.split("\n"):
                    doc.add_paragraph(s)
            stream = BytesIO()
            doc.save(stream)
            return attachment(name, stream.getvalue())
        prefix = "## " if format == "md" else "【章节】"
        return attachment(
            name, "\n\n".join(prefix + e.title + "\n\n" + e.body for e in items)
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
