import hashlib
import json
import os
import re
import sqlite3
from contextlib import asynccontextmanager, closing
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

from alembic import command
from alembic.config import Config
from fastapi import HTTPException
from sqlalchemy import JSON, event, select, text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

ROOT = Path(__file__).resolve().parents[2]
DATA = Path(os.getenv("WRITER_DATA", ROOT / "data")).resolve()
engine = create_async_engine(
    f"sqlite+aiosqlite:///{DATA.as_posix()}/writer.db", connect_args={"timeout": 15}
)
Session = async_sessionmaker(engine, expire_on_commit=False)


@event.listens_for(engine.sync_engine, "connect")
def configure(connection, record):
    connection.execute("PRAGMA journal_mode=WAL")
    connection.execute("PRAGMA foreign_keys=ON")


def migrate(conn):
    cfg = Config()
    cfg.set_main_option("script_location", str(ROOT / "backend" / "migrations"))
    cfg.attributes["connection"] = conn
    command.upgrade(cfg, "head")


def backup_before_upgrade(directory):
    path = directory / "writer.db"
    if not path.exists() or not path.stat().st_size:
        return
    with closing(sqlite3.connect(path)) as source:
        if not source.execute(
            "SELECT 1 FROM sqlite_master WHERE name='alembic_version'"
        ).fetchone():
            return
        current = source.execute("select version_num from alembic_version").fetchone()
        if current == ("001",):
            backup = directory / f"writer-before-002-{uid()}.db"
            with closing(sqlite3.connect(backup)) as dest:
                source.backup(dest)


async def initialize():
    DATA.mkdir(parents=True, exist_ok=True)
    backup_before_upgrade(DATA)
    async with engine.begin() as conn:
        await conn.execute(text("BEGIN IMMEDIATE"))
        await conn.run_sync(migrate)


@asynccontextmanager
async def snapshot():
    # SQLite does not start a read transaction on SELECT by default. A task
    # and its published drafts/reviews must come from the same commit.
    async with Session() as db:
        await db.execute(text("BEGIN"))
        yield db


@asynccontextmanager
async def write():
    # Serialize read-check-write transactions, never hold a lock during LLM calls.
    async with Session.begin() as db:
        await db.execute(text("BEGIN IMMEDIATE"))
        yield db


def uid():
    return uuid4().hex


def now():
    return datetime.now(timezone.utc).isoformat()


class Base(DeclarativeBase):
    type_annotation_map = {dict: JSON, list: JSON}
    id: Mapped[str] = mapped_column(primary_key=True, default=uid)
    created: Mapped[str] = mapped_column(default=now)


class Project(Base):
    __tablename__ = "projects"
    title: Mapped[str]
    info: Mapped[dict] = mapped_column(default=dict)
    rev: Mapped[int] = mapped_column(default=1)


class Owned(Base):
    __abstract__ = True
    project_id: Mapped[str] = mapped_column(index=True)


class Entry(Owned):
    __tablename__ = "entries"
    kind: Mapped[str]
    parent: Mapped[str] = mapped_column(default="")
    position: Mapped[int] = mapped_column(default=0)
    title: Mapped[str]
    content: Mapped[str] = mapped_column(default="")
    body: Mapped[str] = mapped_column(default="")
    rich: Mapped[dict] = mapped_column(default=dict)
    meta: Mapped[dict] = mapped_column(default=dict)
    locked: Mapped[bool] = mapped_column(default=False)
    stale: Mapped[bool] = mapped_column(default=False)
    deleted: Mapped[bool] = mapped_column(default=False)
    word_count: Mapped[int] = mapped_column(default=0)
    fingerprint: Mapped[str] = mapped_column(default="")
    rev: Mapped[int] = mapped_column(default=1)


class Version(Owned):
    __tablename__ = "content_versions"
    entry_id: Mapped[str] = mapped_column(index=True)
    snapshot: Mapped[dict]


class Document(Owned):
    __tablename__ = "documents"
    name: Mapped[str]
    chunks: Mapped[list]
    original: Mapped[bytes]


class Profile(Base):
    __tablename__ = "llm_profiles"
    settings: Mapped[dict]
    has_key: Mapped[bool] = mapped_column(default=False)


class Task(Owned):
    __tablename__ = "generation_tasks"
    request: Mapped[dict]
    status: Mapped[str] = mapped_column(default="queued")
    error: Mapped[str] = mapped_column(default="")
    cursor: Mapped[int] = mapped_column(default=0)
    steps: Mapped[list]
    partial: Mapped[str] = mapped_column(default="")
    scratch: Mapped[dict] = mapped_column(default=dict)
    archived: Mapped[bool] = mapped_column(default=False)


class SchedulerSettings(Base):
    __tablename__ = "scheduler_settings"
    id: Mapped[int] = mapped_column(primary_key=True)
    concurrency: Mapped[int]
    created = None


class SearchSettings(Base):
    __tablename__ = "search_settings"
    id: Mapped[int] = mapped_column(primary_key=True)
    settings: Mapped[dict] = mapped_column(default=dict)
    has_key: Mapped[dict] = mapped_column(default=dict)
    created = None


class Step(Owned):
    __tablename__ = "task_steps"
    task_id: Mapped[str]
    position: Mapped[int]
    dependencies: Mapped[list]
    status: Mapped[str] = mapped_column(default="queued")
    token: Mapped[str] = mapped_column(default="")
    attempts: Mapped[int] = mapped_column(default=0)
    partial: Mapped[str] = mapped_column(default="")
    result: Mapped[dict] = mapped_column(default=dict)
    error: Mapped[str] = mapped_column(default="")


class CharacterRun(Owned):
    __tablename__ = "character_runs"
    task_id: Mapped[str]
    origin: Mapped[str] = mapped_column(default="")
    people: Mapped[list] = mapped_column(default=list)
    groups: Mapped[list] = mapped_column(default=list)
    version: Mapped[int] = mapped_column(default=1)
    phase: Mapped[str] = mapped_column(default="extract")


class Draft(Owned):
    __tablename__ = "drafts"
    task_id: Mapped[str] = mapped_column(index=True)
    target: Mapped[str]
    rev: Mapped[int]
    kind: Mapped[str]
    content: Mapped[str]
    meta: Mapped[dict] = mapped_column(default=dict)
    status: Mapped[str] = mapped_column(default="pending")
    stale: Mapped[bool] = mapped_column(default=False)
    fingerprint: Mapped[str] = mapped_column(default="")


class Memory(Owned):
    __tablename__ = "memory_changes"
    draft_id: Mapped[str]
    target: Mapped[str]
    rev: Mapped[int]
    details: Mapped[dict]
    issues: Mapped[list]
    status: Mapped[str] = mapped_column(default="pending")
    fingerprint: Mapped[str] = mapped_column(default="")


class ChapterTimeline(Owned):
    __tablename__ = "chapter_timelines"
    task_id: Mapped[str] = mapped_column(default="")
    chapter_id: Mapped[str] = mapped_column(index=True)
    draft_id: Mapped[str] = mapped_column(default="")
    rev: Mapped[int] = mapped_column(default=0)
    fingerprint: Mapped[str] = mapped_column(default="")
    status: Mapped[str] = mapped_column(default="pending")
    events: Mapped[list] = mapped_column(default=list)


class Usage(Owned):
    __tablename__ = "usage_records"
    task_id: Mapped[str]
    model: Mapped[str]
    tokens: Mapped[dict]
    elapsed: Mapped[int]
    position: Mapped[int] = mapped_column(default=-1)
    error: Mapped[str] = mapped_column(default="")


class AgentSession(Owned):
    __tablename__ = "agent_sessions"
    title: Mapped[str] = mapped_column(default="新会话")
    mode: Mapped[str] = mapped_column(default="ask")
    status: Mapped[str] = mapped_column(default="idle")
    active_entry_id: Mapped[str] = mapped_column(default="")
    profile_id: Mapped[str] = mapped_column(default="")
    total_tokens: Mapped[int] = mapped_column(default=0)
    turn_count: Mapped[int] = mapped_column(default=0)
    meta: Mapped[dict] = mapped_column(default=dict)
    updated: Mapped[str] = mapped_column(default=now)
    archived: Mapped[bool] = mapped_column(default=False)


class AgentMessage(Owned):
    __tablename__ = "agent_messages"
    session_id: Mapped[str] = mapped_column(index=True)
    seq: Mapped[int] = mapped_column(default=0)
    turn_id: Mapped[str] = mapped_column(default="", index=True)
    role: Mapped[str]
    content: Mapped[str] = mapped_column(default="")
    reasoning: Mapped[str] = mapped_column(default="")
    tool_calls: Mapped[list] = mapped_column(default=list)
    tool_call_id: Mapped[str] = mapped_column(default="")
    tool_name: Mapped[str] = mapped_column(default="")
    meta: Mapped[dict] = mapped_column(default=dict)
    compacted: Mapped[bool] = mapped_column(default=False)


class AgentApproval(Owned):
    __tablename__ = "agent_approvals"
    session_id: Mapped[str] = mapped_column(index=True)
    turn_id: Mapped[str] = mapped_column(index=True)
    tool_call_id: Mapped[str]
    tool_name: Mapped[str]
    arguments: Mapped[dict] = mapped_column(default=dict)
    preview: Mapped[dict] = mapped_column(default=dict)
    status: Mapped[str] = mapped_column(default="pending")
    decision_note: Mapped[str] = mapped_column(default="")


class AgentCheckpoint(Owned):
    __tablename__ = "agent_checkpoints"
    session_id: Mapped[str] = mapped_column(index=True)
    turn_id: Mapped[str] = mapped_column(index=True)
    label: Mapped[str] = mapped_column(default="")
    snapshots: Mapped[list] = mapped_column(default=list)
    timeline_snapshots: Mapped[list] = mapped_column(default=list)
    restored: Mapped[bool] = mapped_column(default=False)


FINGERPRINT_EXCLUDE = {
    "id",
    "project_id",
    "created",
    "rev",
    "locked",
    "stale",
    "deleted",
    "word_count",
    "fingerprint",
}


def canonical(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def fingerprint_values(values):
    """Stable hash of semantic fields, ignoring edit flags and derived counters."""
    data = {k: v for k, v in values.items() if k not in FINGERPRINT_EXCLUDE}
    return hashlib.sha256(canonical(data).encode("utf-8")).hexdigest()


def fingerprint(row):
    return fingerprint_values(fields(row))


def count_words(text):
    return len(re.sub(r"\s", "", text or ""))


def refresh_derived(row):
    row.word_count = count_words(row.body)
    row.fingerprint = fingerprint(row)
    return row


async def get(db, cls, id, pid=None, allow_deleted=False):
    row = await db.get(cls, id)
    if (
        not row
        or (pid and row.project_id != pid)
        or (isinstance(row, Entry) and row.deleted and not allow_deleted)
    ):
        raise HTTPException(404, "记录不存在")
    return row


def project_rows(cls, pid, include_deleted=False):
    # SQLite timestamps can tie within a batch. Preserve insertion order even
    # when an IN filter makes SQLite read drafts via the random UUID index.
    query = select(cls).where(cls.project_id == pid)
    if cls is Entry and not include_deleted:
        query = query.where(Entry.deleted.is_(False))
    return query.order_by(cls.created, text("rowid"))


async def rows(db, cls, pid, include_deleted=False):
    return list(
        await db.scalars(project_rows(cls, pid, include_deleted=include_deleted))
    )


def check(condition, msg="内容已更改，请刷新并核对版本", code=409):
    if not condition:
        raise HTTPException(code, msg)


def fields(row):
    return {c.name: getattr(row, c.name) for c in row.__table__.columns}
