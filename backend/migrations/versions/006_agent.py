import sqlalchemy as sa
from alembic import op

revision = "006"
down_revision = "005"


def upgrade():
    op.create_table(
        "agent_sessions",
        sa.Column("id", sa.String, primary_key=True),
        sa.Column("created", sa.String, nullable=False),
        sa.Column(
            "project_id",
            sa.String,
            sa.ForeignKey("projects.id"),
            nullable=False,
            index=True,
        ),
        sa.Column("title", sa.String, nullable=False, server_default="新会话"),
        sa.Column("mode", sa.String, nullable=False, server_default="ask"),
        sa.Column("status", sa.String, nullable=False, server_default="idle"),
        sa.Column("active_entry_id", sa.String, nullable=False, server_default=""),
        sa.Column("profile_id", sa.String, nullable=False, server_default=""),
        sa.Column("total_tokens", sa.Integer, nullable=False, server_default="0"),
        sa.Column("turn_count", sa.Integer, nullable=False, server_default="0"),
        sa.Column("meta", sa.JSON, nullable=False, server_default="{}"),
        sa.Column("updated", sa.String, nullable=False, server_default=""),
        sa.Column(
            "archived", sa.Boolean, nullable=False, server_default=sa.text("0")
        ),
    )
    op.create_table(
        "agent_messages",
        sa.Column("id", sa.String, primary_key=True),
        sa.Column("created", sa.String, nullable=False),
        sa.Column(
            "project_id",
            sa.String,
            sa.ForeignKey("projects.id"),
            nullable=False,
            index=True,
        ),
        sa.Column("session_id", sa.String, nullable=False, index=True),
        sa.Column("seq", sa.Integer, nullable=False, server_default="0"),
        sa.Column("turn_id", sa.String, nullable=False, server_default="", index=True),
        sa.Column("role", sa.String, nullable=False),
        sa.Column("content", sa.String, nullable=False, server_default=""),
        sa.Column("reasoning", sa.String, nullable=False, server_default=""),
        sa.Column("tool_calls", sa.JSON, nullable=False, server_default="[]"),
        sa.Column("tool_call_id", sa.String, nullable=False, server_default=""),
        sa.Column("tool_name", sa.String, nullable=False, server_default=""),
        sa.Column("meta", sa.JSON, nullable=False, server_default="{}"),
        sa.Column(
            "compacted", sa.Boolean, nullable=False, server_default=sa.text("0")
        ),
    )
    op.create_table(
        "agent_approvals",
        sa.Column("id", sa.String, primary_key=True),
        sa.Column("created", sa.String, nullable=False),
        sa.Column(
            "project_id",
            sa.String,
            sa.ForeignKey("projects.id"),
            nullable=False,
            index=True,
        ),
        sa.Column("session_id", sa.String, nullable=False, index=True),
        sa.Column("turn_id", sa.String, nullable=False, index=True),
        sa.Column("tool_call_id", sa.String, nullable=False),
        sa.Column("tool_name", sa.String, nullable=False),
        sa.Column("arguments", sa.JSON, nullable=False, server_default="{}"),
        sa.Column("preview", sa.JSON, nullable=False, server_default="{}"),
        sa.Column("status", sa.String, nullable=False, server_default="pending"),
        sa.Column("decision_note", sa.String, nullable=False, server_default=""),
    )
    op.create_table(
        "agent_checkpoints",
        sa.Column("id", sa.String, primary_key=True),
        sa.Column("created", sa.String, nullable=False),
        sa.Column(
            "project_id",
            sa.String,
            sa.ForeignKey("projects.id"),
            nullable=False,
            index=True,
        ),
        sa.Column("session_id", sa.String, nullable=False, index=True),
        sa.Column("turn_id", sa.String, nullable=False, index=True),
        sa.Column("label", sa.String, nullable=False, server_default=""),
        sa.Column("snapshots", sa.JSON, nullable=False, server_default="[]"),
        sa.Column("timeline_snapshots", sa.JSON, nullable=False, server_default="[]"),
        sa.Column(
            "restored", sa.Boolean, nullable=False, server_default=sa.text("0")
        ),
    )
    op.execute(
        """
        CREATE VIRTUAL TABLE IF NOT EXISTS entries_fts USING fts5(
            entry_id UNINDEXED,
            project_id UNINDEXED,
            kind UNINDEXED,
            title,
            content,
            body,
            tokenize = 'trigram'
        )
        """
    )


def downgrade():
    op.execute("DROP TABLE IF EXISTS entries_fts")
    op.drop_table("agent_checkpoints")
    op.drop_table("agent_approvals")
    op.drop_table("agent_messages")
    op.drop_table("agent_sessions")
