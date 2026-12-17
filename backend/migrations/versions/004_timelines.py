import sqlalchemy as sa
from alembic import op

revision = "004"
down_revision = "003"


def upgrade():
    op.create_table(
        "chapter_timelines",
        sa.Column("id", sa.String, primary_key=True),
        sa.Column("created", sa.String, nullable=False),
        sa.Column(
            "project_id",
            sa.String,
            sa.ForeignKey("projects.id"),
            nullable=False,
            index=True,
        ),
        sa.Column("task_id", sa.String, nullable=False, server_default=""),
        sa.Column("chapter_id", sa.String, nullable=False, index=True),
        sa.Column("draft_id", sa.String, nullable=False, server_default=""),
        sa.Column("rev", sa.Integer, nullable=False, server_default="0"),
        sa.Column("fingerprint", sa.String, nullable=False, server_default=""),
        sa.Column("status", sa.String, nullable=False, server_default="pending"),
        sa.Column("events", sa.JSON, nullable=False),
    )
    op.create_index(
        "ix_chapter_timelines_project_chapter",
        "chapter_timelines",
        ["project_id", "chapter_id"],
    )


def downgrade():
    op.drop_index(
        "ix_chapter_timelines_project_chapter", table_name="chapter_timelines"
    )
    op.drop_table("chapter_timelines")
