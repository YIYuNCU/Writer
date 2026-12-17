import hashlib
import json
import re

import sqlalchemy as sa
from alembic import op

revision = "003"
down_revision = "002"

EXCLUDE = {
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


def fp(values):
    data = {k: v for k, v in dict(values).items() if k not in EXCLUDE}
    for key in ("rich", "meta"):
        if isinstance(data.get(key), str):
            try:
                data[key] = json.loads(data[key])
            except ValueError:
                pass
    raw = json.dumps(data, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def words(text):
    return len(re.sub(r"\s", "", text or ""))


def upgrade():
    op.add_column(
        "entries",
        sa.Column("fingerprint", sa.String, nullable=False, server_default=""),
    )
    op.add_column(
        "entries",
        sa.Column("word_count", sa.Integer, nullable=False, server_default="0"),
    )
    op.add_column(
        "entries",
        sa.Column("deleted", sa.Boolean, nullable=False, server_default=sa.text("0")),
    )
    op.add_column(
        "drafts",
        sa.Column("fingerprint", sa.String, nullable=False, server_default=""),
    )
    op.add_column(
        "memory_changes",
        sa.Column("fingerprint", sa.String, nullable=False, server_default=""),
    )
    op.add_column(
        "generation_tasks",
        sa.Column("archived", sa.Boolean, nullable=False, server_default=sa.text("0")),
    )
    op.create_index(
        "ix_entries_project_parent_position",
        "entries",
        ["project_id", "parent", "position"],
    )
    op.create_index(
        "ix_drafts_project_target", "drafts", ["project_id", "target"]
    )
    op.create_index(
        "ix_memory_project_target",
        "memory_changes",
        ["project_id", "target"],
    )
    op.create_index(
        "ix_usage_project_task", "usage_records", ["project_id", "task_id"]
    )

    bind = op.get_bind()
    entries = bind.execute(sa.text("select * from entries")).mappings().all()
    snapshots = {}
    for row in bind.execute(sa.text("select * from content_versions")).mappings():
        snap = row["snapshot"]
        if isinstance(snap, str):
            try:
                snap = json.loads(snap)
            except ValueError:
                continue
        key = (row["entry_id"], snap.get("rev"))
        snapshots[key] = snap
    entry_fp = {}
    entry_rev = {}
    for row in entries:
        digest = fp(row)
        entry_fp[row["id"]] = digest
        entry_rev[row["id"]] = row["rev"]
        bind.execute(
            sa.text(
                "update entries set fingerprint=:f, word_count=:w, deleted=0 where id=:id"
            ),
            {"f": digest, "w": words(row["body"]), "id": row["id"]},
        )
    for table in ("drafts", "memory_changes"):
        for row in bind.execute(sa.text(f"select * from {table}")).mappings():
            snap = snapshots.get((row["target"], row["rev"]))
            if snap:
                digest = fp(snap)
            elif row["rev"] == entry_rev.get(row["target"]):
                digest = entry_fp.get(row["target"], "")
            else:
                digest = ""
            bind.execute(
                sa.text(f"update {table} set fingerprint=:f where id=:id"),
                {"f": digest, "id": row["id"]},
            )
    for row in bind.execute(
        sa.text("select id, scratch from generation_tasks")
    ).mappings():
        scratch = row["scratch"]
        if isinstance(scratch, str):
            try:
                scratch = json.loads(scratch)
            except ValueError:
                scratch = {}
        if isinstance(scratch, dict) and "progress" not in scratch and scratch:
            # Preserve existing scratch; archived defaults to false.
            pass


def downgrade():
    op.drop_index("ix_usage_project_task", table_name="usage_records")
    op.drop_index("ix_memory_project_target", table_name="memory_changes")
    op.drop_index("ix_drafts_project_target", table_name="drafts")
    op.drop_index("ix_entries_project_parent_position", table_name="entries")
    op.drop_column("generation_tasks", "archived")
    op.drop_column("memory_changes", "fingerprint")
    op.drop_column("drafts", "fingerprint")
    op.drop_column("entries", "deleted")
    op.drop_column("entries", "word_count")
    op.drop_column("entries", "fingerprint")
